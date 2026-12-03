"""Copy only shared PostgreSQL settings over SSH to installed monitoring VMs."""
import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile

from dotenv import dotenv_values
from dotenv.parser import parse_stream

KEYS = ("DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD", "DB_SSLMODE",
        "DB_SSLROOTCERT", "DB_AUTO_CREATE", "DB_ENABLED")
REQUIRED = {"DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD"}
CONFIG = Path("/etc/cpu-health-agent")
RELEASE = "/opt/cpu-health-agent/current"


def validate(values):
    if not isinstance(values, dict) or values.keys() - set(KEYS) or not REQUIRED <= values.keys():
        raise ValueError("Required database settings are missing.")
    if any(not isinstance(value, str) or any(character in value for character in ("\n", "\r", "\x00"))
           or "${" in value for value in values.values()):
        raise ValueError("Database settings must resolve to single-line literal values.")
    if not all(values[key] for key in REQUIRED):
        raise ValueError("Required database settings are empty.")
    if not values.get("DB_PORT", "5432").isdigit() or not 1 <= int(values.get("DB_PORT", "5432")) <= 65535:
        raise ValueError("Invalid database port.")
    return {**values, "DB_ENABLED": "true"}


def replace_settings(file, values):
    info = file.stat()
    with file.open(encoding="utf-8") as stream:
        parts = list(parse_stream(stream))
    if any(part.error for part in parts):
        raise ValueError("Destination environment has invalid syntax.")
    remaining = "".join(part.original.string for part in parts if part.key not in values)
    if remaining and not remaining.endswith("\n"):
        remaining += "\n"
    def quote(value):
        return "'" + value.replace(chr(92), chr(92) * 2).replace("'", chr(92) + "'") + "'"

    replacement = None
    try:
        with NamedTemporaryFile(dir=file.parent, prefix=".db-env-", delete=False, mode="w",
                                encoding="utf-8") as stream:
            replacement = Path(stream.name)
            os.fchown(stream.fileno(), info.st_uid, info.st_gid)
            os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode) & 0o640)
            stream.write(remaining)
            stream.writelines(f"{key}={quote(value)}\n" for key, value in values.items())
            stream.flush()
            os.fsync(stream.fileno())
        replacement.replace(file)
    finally:
        if replacement is not None:
            replacement.unlink(missing_ok=True)


def apply_remote(dashboard, restart):
    if os.geteuid() != 0:
        raise ValueError("Remote configuration requires administrator privileges.")
    values = validate(json.load(sys.stdin))
    file = CONFIG / ("dashboard.env" if dashboard else "agent.env")
    if file.is_symlink() or not file.is_file():
        raise ValueError("Install the agent and create its environment file first.")
    replace_settings(file, values)
    if restart:
        services = (["cpu-health-dashboard.service"] if dashboard else
                    ["cpu-health-agent.service", "cpu-health-storage.service", "cpu-health-availability.service"])
        subprocess.run(["systemctl", "try-restart", *services], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("hosts", nargs="*", help="Known SSH destinations, such as admin@vm-01")
    parser.add_argument("--env-file", type=Path, default=Path(__file__).resolve().parents[1] / ".env")
    parser.add_argument("--dashboard", action="store_true", help="Update the separate dashboard environment")
    parser.add_argument("--restart", action="store_true", help="Restart services already running after copying")
    parser.add_argument("--apply-stdin", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.apply_stdin:
            apply_remote(args.dashboard, args.restart)
            return 0
        if not args.hosts or any(not re.fullmatch(r"(?:[A-Za-z0-9_.-]+@)?[A-Za-z0-9][A-Za-z0-9_.:-]*", host)
                                 for host in args.hosts):
            parser.error("Provide explicit SSH destinations.")
        source = dotenv_values(args.env_file)
        values = validate({key: source[key] for key in KEYS if source.get(key) is not None})
        remote = ["sudo", "-n", f"{RELEASE}/.venv/bin/python", f"{RELEASE}/scripts/rollout-db.py", "--apply-stdin"]
        if args.dashboard:
            remote.append("--dashboard")
        if args.restart:
            remote.append("--restart")
        failed = []
        for host in dict.fromkeys(args.hosts):
            command = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                       "-o", "ConnectTimeout=8", "--", host, *remote]
            try:
                result = subprocess.run(command, input=json.dumps(values), text=True, timeout=90, check=False)
                success = result.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                success = False
            if success:
                print(f"{host}: updated")
            else:
                failed.append(host)
                print(f"{host}: rollout failed", file=sys.stderr)
        return int(bool(failed))
    except (OSError, ValueError, subprocess.CalledProcessError):
        print("Database rollout failed. Verify source settings, remote permissions and service status.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
