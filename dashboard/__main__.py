"""Flask application and command-line entry point for the private fleet dashboard."""
import argparse
import hmac
import json
import os
from pathlib import Path
import sys

from dotenv import dotenv_values
from flask import Flask, jsonify, request, send_from_directory
from waitress import serve

from dashboard.data import FleetStore
from models import ROOT, load_settings

WEB = Path(__file__).with_name("web")


def authenticate(header, accounts):
    """Return the role for a valid HTTP Basic Authorization header."""
    if not header or not header.startswith("Basic "):
        return None
    from base64 import b64decode
    import binascii
    try:
        pair = b64decode(header[6:], validate=True).decode("utf-8")
    except (ValueError, binascii.Error):
        return None
    candidate = pair.encode()
    for role, username, password in accounts:
        if hmac.compare_digest(candidate, f"{username}:{password}".encode()):
            return role
    return None


class FleetCache:
    """Share a short-lived fleet snapshot across concurrent requests."""
    def __init__(self, store, stale_after):
        from threading import Lock
        from time import monotonic
        self.store = store
        self.stale_after = stale_after
        self.lock = Lock()
        self._monotonic = monotonic
        self.until = 0
        self.payload = None

    def read(self):
        with self.lock:
            if self._monotonic() >= self.until:
                self.payload = self.store.read(self.stale_after)
                self.until = self._monotonic() + 2
            return self.payload

    def rename(self, server_id, name):
        with self.lock:
            saved = self.store.rename(server_id, name)
            self.until = 0
            return saved


def create_app(fleet, accounts):
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 2048

    @app.before_request
    def require_login():
        role = authenticate(request.headers.get("Authorization"), accounts)
        if role is None:
            response = jsonify(error="Sign in to view the fleet.")
            response.status_code = 401
            response.headers["WWW-Authenticate"] = 'Basic realm="Fleet Health", charset="UTF-8"'
            return response
        request.dashboard_role = role

    @app.after_request
    def security_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        return response

    @app.get("/")
    def index():
        return send_from_directory(WEB, "index.html")

    @app.get("/app.js")
    def javascript():
        return send_from_directory(WEB, "app.js", mimetype="text/javascript")

    @app.get("/style.css")
    def stylesheet():
        return send_from_directory(WEB, "style.css", mimetype="text/css")

    @app.get("/api/fleet")
    def get_fleet():
        try:
            return jsonify(**fleet.read(), can_edit=request.dashboard_role == "admin")
        except (RuntimeError, ValueError):
            return jsonify(error="Fleet database unavailable."), 503

    @app.post("/api/rename")
    def rename():
        if request.dashboard_role != "admin":
            return jsonify(error="Administrator access required."), 403
        if not request.is_json or request.headers.get("Sec-Fetch-Site") == "cross-site":
            return jsonify(error="Invalid request."), 400
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not all(isinstance(data.get(key), str) for key in ("id", "name")):
            return jsonify(error="Server ID and name are required."), 400
        try:
            if not fleet.rename(data["id"], data["name"]):
                return jsonify(error="Server not found."), 404
            return jsonify(name=data["name"].strip())
        except ValueError:
            return jsonify(error="Enter a name of 1–80 printable characters."), 400
        except RuntimeError:
            return jsonify(error="Unable to save the name. Check database access."), 503

    return app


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
        admin, viewer = env.get("DASHBOARD_ADMIN_PASSWORD") or "", env.get("DASHBOARD_VIEWER_PASSWORD") or ""
        if not admin or not viewer or admin == viewer:
            raise ValueError("Set distinct DASHBOARD_ADMIN_PASSWORD and DASHBOARD_VIEWER_PASSWORD values.")
        accounts = (("admin", "admin", admin), ("viewer", "viewer", viewer))
        print(f"Fleet dashboard listening on {args.host}:{args.port}.", flush=True)
        serve(create_app(FleetCache(store, args.stale_seconds), accounts),
              host=args.host, port=args.port, threads=8)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        from pydantic import ValidationError
        print("Invalid dashboard settings." if isinstance(error, ValidationError) else str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
