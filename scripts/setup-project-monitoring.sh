#!/usr/bin/env bash
set -euo pipefail

source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ $# == 1 && $1 == --status ]]; then
    systemctl show cpu-health-agent.service cpu-health-storage.service \
        --property=Id,ActiveState,SubState
    sudo journalctl -u cpu-health-agent.service -n 60 --no-pager
    sudo journalctl -u cpu-health-storage.service -n 15 --no-pager
    if sudo test -f /var/lib/cpu-health-agent/server-health.pdf; then
        sudo stat --format='Report: %n (%s bytes, updated %y)' /var/lib/cpu-health-agent/server-health.pdf
    else
        echo 'Startup PDF is not present. Check the health-agent journal for rendering errors.'
    fi
    exit
fi

usage() {
    echo 'Usage: scripts/setup-project-monitoring.sh PROJECT_GROUP POSTGRES_DATABASE [--service NAME.service] [--storage]'
    echo '       Use - as POSTGRES_DATABASE when the project has no PostgreSQL check.'
    echo '       scripts/setup-project-monitoring.sh --status'
}
if [[ $# == 1 && $1 == --help ]]; then
    usage
    exit 0
fi
if [[ $# -lt 2 || -z $1 || -z $2 ]]; then
    usage >&2
    exit 2
fi
project=$1
database=$2
shift 2
project_service=""
storage=false
while (($#)); do
    case "$1" in
        --service)
            if [[ $# -lt 2 || ! $2 =~ ^[A-Za-z0-9_.@-]+\.service$ ]]; then
                echo 'Provide an existing systemd service name after --service.' >&2
                exit 2
            fi
            project_service=$2
            shift
            ;;
        --storage) storage=true ;;
        *) usage >&2; exit 2 ;;
    esac
    shift
done
if [[ ! -t 0 ]]; then
    echo 'Run setup in an interactive terminal to enter credentials.' >&2
    exit 2
fi
if [[ -n $project_service ]] &&
    [[ $(systemctl show --property=LoadState --value -- "$project_service") != loaded ]]; then
    echo "Project service is not loaded: $project_service" >&2
    exit 2
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else "Python 3.12 or newer is required")'
packages=(python3-venv)
if [[ $database != - ]]; then packages+=(postgresql-client); fi
if [[ $storage == true ]]; then packages+=(smartmontools); fi
sudo apt-get update
sudo apt-get install -y "${packages[@]}"
sudo "$source_dir/scripts/install.sh" --observer-only
release=/opt/cpu-health-agent/current
config=/etc/cpu-health-agent
sudo env PLAYWRIGHT_BROWSERS_PATH=/opt/cpu-health-agent/browsers \
    "$release/.venv/bin/python" -m playwright install --with-deps chromium
sudo "$release/.venv/bin/python" - "$config" "$release" "$project" "$database" "$project_service" "$storage" <<'PY'
from getpass import getpass
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from dotenv import dotenv_values, set_key

config, release = map(Path, sys.argv[1:3])
sys.path.insert(0, str(release))
from agents import database_health, project_health
from models import load_settings
from storage import load_config
import yaml

env_file = config / "agent.env"
existing = dotenv_values(env_file, interpolate=False)
database_enabled = sys.argv[4] != "-"
with open("/dev/tty") as terminal:
    password = (getpass("Application PostgreSQL password (blank keeps the saved value): ")
                if database_enabled else "")
    token = getpass("Monitoring Telegram bot token (blank keeps the saved value): ")
    print("Operations Telegram chat ID (blank keeps the saved value): ", end="", flush=True)
    chat = terminal.readline().strip()

updates = {
    "SERVER_GROUP": sys.argv[3],
    "PROJECT_NAME": existing.get("PROJECT_NAME") or sys.argv[3],
    "APP_DB_NAME": sys.argv[4] if database_enabled else existing.get("APP_DB_NAME") or "",
    "APP_DB_ENABLED": "true" if database_enabled else "false",
    "PROJECT_SERVICE": sys.argv[5] or existing.get("PROJECT_SERVICE") or "",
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
        settings = load_settings(config / "settings.yaml", staged, False)
        if settings.app_db_enabled:
            database_health.load_knowledge(config / "app_db_rules.yaml")
        if settings.project_service:
            project_health.load_knowledge(config / "project_rules.yaml")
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
inventory = config / "storage.yaml"
if sys.argv[6] == "true" and not inventory.exists():
    try:
        inventory_data = load_config(inventory, discover_if_missing=True)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"SMART inventory unavailable: {error}", file=sys.stderr)
    else:
        with open(inventory, "x", opener=lambda path, flags: os.open(path, flags, 0o640)) as stream:
            yaml.safe_dump(inventory_data.model_dump(), stream, sort_keys=False)
        os.chown(inventory, original.st_uid, original.st_gid)
if updates["TELEGRAM_ENABLED"] == "false":
    print("Telegram is disabled. Reports are available in the journal and local JSONL.")
PY

if [[ $storage == true ]] && sudo test -r "$config/storage.yaml"; then
    sudo "$source_dir/scripts/enable-storage.sh"
fi
sudo systemctl restart cpu-health-agent.service
sudo systemctl enable cpu-health-agent.service
systemctl status cpu-health-agent.service --no-pager
echo 'Startup report path: /var/lib/cpu-health-agent/server-health.pdf'
