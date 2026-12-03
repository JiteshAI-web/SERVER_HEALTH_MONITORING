#!/usr/bin/env bash
set -euo pipefail
umask 027

project="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
config=/etc/cpu-health-agent
release=/opt/cpu-health-agent/current
service=cpu-health-agent
source_env="$project/.env"
options=()
if [[ $# -gt 0 ]]; then
    if [[ $# -ne 1 || $1 != --no-telegram ]]; then
        echo "Usage: $0 [--no-telegram]"
        exit 2
    fi
    options+=(--no-telegram)
fi

if [[ "$EUID" != 0 ]]; then
    echo "Run this script with sudo."
    exit 1
fi
if [[ ! -r "$source_env" ]] || ! command -v psql >/dev/null; then
    echo "Create the project .env and install postgresql-client before running this script."
    exit 1
fi

"$project/scripts/install.sh" --observer-only
cd "$release"
python="$release/.venv/bin/python"
staged="$(mktemp "$config/.agent-env.XXXXXX")"
trap 'rm -f -- "$staged"' EXIT
chown root:"$service" "$staged"
chmod 0640 "$staged"

"$python" -m utils.vm_config --settings "$config/settings.yaml" --env "$staged" \
    --source "$source_env" --deployed "$config/agent.env" \
    --local-id "$project/logs/server-id" --service-id "/var/lib/$service/server-id" "${options[@]}"

runuser -u "$service" -- "$python" -m utils.vm_config --settings "$config/settings.yaml" --env "$staged" "${options[@]}"
runuser -u "$service" -- "$python" "$release/main.py" --check-config \
    --env-file "$staged" --settings "$config/settings.yaml" --rules "$config/rules.yaml" \
    --component-rules "$config/component_rules.yaml" --filesystem-rules "$config/filesystem_rules.yaml" \
    --network-config "$config/network.yaml" --network-rules "$config/network_rules.yaml"

mv -fT -- "$staged" "$config/agent.env"
if systemctl is-active --quiet "$service"; then
    systemctl enable "$service"
    systemctl restart "$service"
else
    systemctl enable --now "$service"
fi
systemctl --no-pager status "$service"
