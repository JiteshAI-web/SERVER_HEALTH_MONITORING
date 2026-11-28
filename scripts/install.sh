#!/usr/bin/env bash
set -euo pipefail
umask 022
source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
service=cpu-health-agent
config=/etc/cpu-health-agent

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo to install and enable the system service." >&2
    exit 1
fi
if [[ $# -gt 1 || ($# -eq 1 && $1 != --observer-only) ]]; then
    echo "Usage: scripts/install.sh [--observer-only]" >&2
    exit 2
fi
if ! getent passwd "$service" >/dev/null; then
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$service"
fi

install -d -o root -g "$service" -m 0750 "$config"
for name in settings.yaml rules.yaml storage_rules.yaml; do
    if [[ ! -e "$config/$name" ]]; then
        install -o root -g "$service" -m 0640 "$source_dir/config/$name" "$config/$name"
    fi
done
if [[ ! -e "$config/agent.env" ]]; then
    # A blank name resolves to this server's hostname, and its ID is created on startup.
    install -o root -g "$service" -m 0640 /dev/null "$config/agent.env"
    sed 's/^SERVER_NAME=.*/SERVER_NAME=/' "$source_dir/.env.example" > "$config/agent.env"
fi

"$source_dir/scripts/update.sh"
if [[ $# -eq 0 ]]; then
    systemctl enable --now "$service.service"
fi
