"""Private fleet dashboard for the PostgreSQL event store."""
import argparse
import base64
import binascii
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
from threading import Lock
from time import monotonic

from dotenv import dotenv_values

from dashboard.data import FleetStore
from models import ROOT, load_settings

WEB = Path(__file__).with_name("web")
ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}


def authenticate(header, accounts):
    if not header or not header.startswith("Basic "):
        return None
    try:
        pair = base64.b64decode(header[6:], validate=True).decode("utf-8")
    except (ValueError, binascii.Error):
        return None
    for role, username, password in accounts:
        if hmac.compare_digest(pair.encode(), f"{username}:{password}".encode()):
            return role
    return None


class FleetCache:
    def __init__(self, store, stale_after):
        self.store = store
        self.stale_after = stale_after
        self.lock = Lock()
        self.until = 0

    def read(self):
        with self.lock:
            if monotonic() >= self.until:
                self.payload = self.store.read(self.stale_after)
                self.until = monotonic() + 2
            return self.payload

    def rename(self, server_id, name):
        with self.lock:
            saved = self.store.rename(server_id, name)
            self.until = 0
            return saved


def handler(fleet, accounts):
    class DashboardHandler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(10)
            super().setup()

        def reply(self, status, body, content_type="application/json", *, challenge=False):
            self.send_response(status)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            if challenge:
                self.send_header("WWW-Authenticate", 'Basic realm="Fleet Health", charset="UTF-8"')
            self.end_headers()
            self.wfile.write(body)

        def jsonify(self, status, data, **kwargs):
            self.reply(status, json.dumps(data, ensure_ascii=False).encode(), **kwargs)

        def role(self):
            role = authenticate(self.headers.get("Authorization"), accounts)
            if role is None:
                self.jsonify(HTTPStatus.UNAUTHORIZED, {"error": "Sign in to view the fleet."}, challenge=True)
            return role

        def do_GET(self):
            role = self.role()
            if role is None:
                return
            if self.path in ASSETS:
                filename, content_type = ASSETS[self.path]
                self.reply(HTTPStatus.OK, (WEB / filename).read_bytes(), content_type)
            elif self.path == "/api/fleet":
                try:
                    self.jsonify(HTTPStatus.OK, {**fleet.read(), "can_edit": role == "admin"})
                except (RuntimeError, ValueError):
                    self.jsonify(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Fleet database unavailable."})
            else:
                self.jsonify(HTTPStatus.NOT_FOUND, {"error": "Page not found."})

        def do_POST(self):
            role = self.role()
            if role is None:
                return
            if self.path != "/api/rename":
                self.jsonify(HTTPStatus.NOT_FOUND, {"error": "Action not found."})
                return
            if role != "admin":
                self.jsonify(HTTPStatus.FORBIDDEN, {"error": "Administrator access required."})
                return
            if self.headers.get_content_type() != "application/json" or self.headers.get("Sec-Fetch-Site") == "cross-site":
                self.jsonify(HTTPStatus.BAD_REQUEST, {"error": "Invalid request."})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 1 <= size <= 2048:
                    raise ValueError("Invalid request size.")
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict) or not all(isinstance(data.get(key), str) for key in ("id", "name")):
                    raise ValueError("Server ID and name are required.")
                if not fleet.rename(data["id"], data["name"]):
                    self.jsonify(HTTPStatus.NOT_FOUND, {"error": "Server not found."})
                    return
                self.jsonify(HTTPStatus.OK, {"name": data["name"].strip()})
            except (ValueError, UnicodeError):
                self.jsonify(HTTPStatus.BAD_REQUEST, {"error": "Enter a name of 1–80 printable characters."})
            except RuntimeError:
                self.jsonify(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Unable to save the name. Check database access."})

    return DashboardHandler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--settings", type=Path, default=ROOT / "config/settings.yaml")
    parser.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1", "::1"])
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--stale-seconds", type=int, default=45)
    parser.add_argument("--init-db", action="store_true", help="Create the alias table and dashboard index, then exit")
    parser.add_argument("--check-db", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or args.stale_seconds < 10:
        parser.error("Use a valid port and a stale threshold of at least 10 seconds.")
    try:
        config = load_settings(args.settings, args.env_file, telegram_off=True, database_off=True)
        if not all((config.db_host, config.db_name, config.db_user)):
            raise ValueError("Configure DB_HOST, DB_NAME and DB_USER in the dashboard environment.")
        store = FleetStore(config)
        if args.init_db:
            if not store.initialize():
                raise RuntimeError("Database setup failed. Check connectivity and schema privileges.")
            print("Dashboard schema ready.")
            return 0
        if args.check_db:
            store.check_read_access()
            fleet = store.read(args.stale_seconds)
            print(f"Dashboard database verified ({len(fleet['servers'])} servers).")
            return 0
        env = {**dotenv_values(args.env_file), **os.environ}
        admin = env.get("DASHBOARD_ADMIN_PASSWORD") or ""
        viewer = env.get("DASHBOARD_VIEWER_PASSWORD") or ""
        if not admin or not viewer or admin == viewer:
            raise ValueError("Set distinct DASHBOARD_ADMIN_PASSWORD and DASHBOARD_VIEWER_PASSWORD values.")
        accounts = (("admin", "admin", admin), ("viewer", "viewer", viewer))
        if args.host == "::1":
            import socket
            server_type = type("IPv6DashboardServer", (ThreadingHTTPServer,), {"address_family": socket.AF_INET6})
        else:
            server_type = ThreadingHTTPServer
        with server_type((args.host, args.port), handler(FleetCache(store, args.stale_seconds), accounts)) as server:
            print(f"Fleet dashboard listening on port {args.port} (loopback only).", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        # Validation errors can include config inputs. Do not print them.
        from pydantic import ValidationError
        print("Invalid dashboard settings." if isinstance(error, ValidationError) else str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
