#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo to uninstall the system service." >&2
    exit 1
fi
for service in cpu-health-dashboard.service cpu-health-storage.service cpu-health-availability.service cpu-health-agent.service; do
    unit="/etc/systemd/system/$service"
    if [[ -f $unit ]]; then
        systemctl disable --now "$service"
        rm -- "$unit"
    fi
done
systemctl daemon-reload
if [[ -d /opt/cpu-health-agent ]]; then
    exec 9>/opt/cpu-health-agent/.deploy.lock
    flock 9
    rm -rf -- /opt/cpu-health-agent/current /opt/cpu-health-agent/releases
fi
echo "Preserved configuration, credentials, server identity, logs and service account."
