#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo to verify disk access and enable the installed storage service." >&2
    exit 1
fi

release=/opt/cpu-health-agent/current
conf=/etc/cpu-health-agent
if [[ ! -x "$release/.venv/bin/python" || ! -r "$release/storage.py" ]]; then
    echo "Install or update the CPU health agent first." >&2
    exit 2
fi
if [[ ! -r "$conf/storage.yaml" ]]; then
    echo "Configure the drive inventory in $conf/storage.yaml before enabling the service." >&2
    exit 2
fi

"$release/.venv/bin/python" "$release/storage.py" --check-config \
    --targets "$conf/storage.yaml" --rules "$conf/storage_rules.yaml" \
    --settings "$conf/settings.yaml" --env-file "$conf/agent.env"
probe_status=0
"$release/.venv/bin/python" "$release/storage.py" --probe --targets "$conf/storage.yaml" || probe_status=$?
if [[ $probe_status == 3 ]]; then
    echo "Some drives do not expose SMART. The service will report their readings as unavailable." >&2
elif [[ $probe_status != 0 ]]; then
    exit "$probe_status"
fi
systemctl enable --now cpu-health-storage.service
