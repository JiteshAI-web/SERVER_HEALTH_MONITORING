#!/usr/bin/env bash
set -euo pipefail

source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ $# == 1 && $1 == --status ]]; then
    systemctl show cpu-health-agent.service cpu-health-storage.service \
        --property=Id,ActiveState,SubState
    sudo journalctl -u cpu-health-agent.service -n 60 --no-pager
    sudo journalctl -u cpu-health-storage.service -n 15 --no-pager
    exit
fi

if [[ $# -lt 2 || $# -gt 3 || -z $1 || -z $2 || (${3:-} != "" && ${3:-} != --storage) ]]; then
    echo 'Usage: scripts/setup-project-monitoring.sh PROJECT_GROUP POSTGRES_DATABASE [--storage]' >&2
    echo '       scripts/setup-project-monitoring.sh --status' >&2
    exit 2
fi
if [[ ! -t 0 ]]; then
    echo 'Run setup in an interactive terminal to enter credentials.' >&2
    exit 2
fi
if ! command -v psql >/dev/null; then
    echo 'Install postgresql-client before running setup.' >&2
    exit 2
fi

sudo "$source_dir/scripts/install.sh" --observer-only
release=/opt/cpu-health-agent/current
config=/etc/cpu-health-agent
sudo "$release/.venv/bin/python" - "$config" "$release" "$1" "$2" <<'PY'
from getpass import getpass
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from dotenv import dotenv_values, set_key

config, release = map(Path, sys.argv[1:3])
sys.path.insert(0, str(release))
from agents.database_health import load_knowledge
from models import load_settings

env_file = config / "agent.env"
existing = dotenv_values(env_file, interpolate=False)
with open("/dev/tty") as terminal:
    password = getpass("Application PostgreSQL password (blank keeps the saved value): ")
    token = getpass("Monitoring Telegram bot token (blank keeps the saved value): ")
    print("Operations Telegram chat ID (blank keeps the saved value): ", end="", flush=True)
    chat = terminal.readline().strip()

updates = {
    "SERVER_GROUP": sys.argv[3],
    "APP_DB_NAME": sys.argv[4],
    "APP_DB_ENABLED": "true",
    "COMPONENTS_ENABLED": "true",
    "NETWORK_ENABLED": "true",
    "APP_DB_PASSWORD": password or existing.get("APP_DB_PASSWORD") or "",
    "TELEGRAM_BOT_TOKEN": token or existing.get("TELEGRAM_BOT_TOKEN") or "",
    "TELEGRAM_CHAT_ID": chat or existing.get("TELEGRAM_CHAT_ID") or "",
}
updates["TELEGRAM_ENABLED"] = "true" if updates["TELEGRAM_BOT_TOKEN"] and updates["TELEGRAM_CHAT_ID"] else "false"
with TemporaryDirectory(prefix=".setup-", dir=config) as staging:
    staged = Path(staging) / "agent.env"
    shutil.copyfile(env_file, staged)
    staged.chmod(0o600)
    for key, value in updates.items():
        set_key(staged, key, value)
    try:
        load_settings(config / "settings.yaml", staged, False)
        load_knowledge(config / "app_db_rules.yaml")
    except ValueError as error:
        if hasattr(error, "errors"):
            for detail in error.errors(include_url=False, include_context=False, include_input=False):
                print(f"Invalid settings: {detail['msg']}", file=sys.stderr)
        else:
            print("Invalid settings file.", file=sys.stderr)
        raise SystemExit(2) from None
    original = env_file.stat()
    os.chown(staged, original.st_uid, original.st_gid)
    staged.chmod(0o640)
    staged.replace(env_file)
if updates["TELEGRAM_ENABLED"] == "false":
    print("Telegram is disabled. Reports are available in the journal and local JSONL.")
PY

sudo systemctl enable cpu-health-agent.service
sudo systemctl restart cpu-health-agent.service
if [[ ${3:-} == --storage ]]; then
    sudo "$source_dir/scripts/enable-storage.sh"
fi
systemctl status cpu-health-agent.service --no-pager
