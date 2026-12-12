#!/usr/bin/env bash
set -euo pipefail
umask 022
source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
base=/opt/cpu-health-agent
services=(cpu-health-agent.service cpu-health-availability.service cpu-health-storage.service cpu-health-dashboard.service)
running=()

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo to update the system service." >&2
    exit 1
fi
if [[ ! -r /etc/cpu-health-agent/agent.env ]]; then
    echo "Run scripts/install.sh for initial setup." >&2
    exit 1
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else "Python 3.12 or newer is required")'
install -d -m 0755 "$base" "$base/releases"
exec 9>"$base/.deploy.lock"
flock 9
release="$(mktemp -d "$base/releases/release.XXXXXXXX")"
previous="$(readlink "$base/current" || true)"
linked=false
cleanup() {
    if [[ $linked == false ]]; then
        rm -rf -- "$release"
    fi
    rm -f -- "$base/.current-new"
}
trap cleanup EXIT
chmod 0755 "$release"
install -m 0644 "$source_dir"/{main.py,availability.py,storage.py,components.py,network.py,models.py,orchestrator.py,requirements.txt} "$release/"
install -d "$release/database"
install -m 0644 "$source_dir/database/"*.sql "$release/database/"
install -d "$release/scripts"
install -m 0644 "$source_dir/scripts/rollout-db.py" "$release/scripts/"
install -d "$release/dashboard/web"
install -m 0644 "$source_dir/dashboard/"*.py "$release/dashboard/"
install -m 0644 "$source_dir/dashboard/web/"* "$release/dashboard/web/"
for package in agents collectors rules fsm utils; do
    install -d "$release/$package"
    install -m 0644 "$source_dir/$package/"*.py "$release/$package/"
done
python3 -m venv "$release/.venv"
"$release/.venv/bin/python" -m pip install --disable-pip-version-check -r "$release/requirements.txt"
# Setup creates this shared browser directory on deployments with PDF support.
# Match Chromium to the staged Playwright release before switching services.
if [[ -d "$base/browsers" ]]; then
    PLAYWRIGHT_BROWSERS_PATH="$base/browsers" PLAYWRIGHT_SKIP_BROWSER_GC=1 \
        "$release/.venv/bin/python" -m playwright install chromium
fi
conf=/etc/cpu-health-agent
for name in network.yaml network_rules.yaml filesystem_rules.yaml app_db_rules.yaml project_rules.yaml; do
    if [[ ! -e "$conf/$name" ]]; then
        install -m 0640 -o root -g cpu-health-agent "$source_dir/config/$name" "$conf/$name"
    fi
done
if [[ ! -e "$conf/component_rules.yaml" ]]; then
    install -m 0640 -o root -g cpu-health-agent "$source_dir/config/component_rules.yaml" "$conf/component_rules.yaml"
fi
"$release/.venv/bin/python" -B "$release/main.py" --check-config \
    --settings "$conf/settings.yaml" --rules "$conf/rules.yaml" --env-file "$conf/agent.env" \
    --component-rules "$conf/component_rules.yaml" --filesystem-rules "$conf/filesystem_rules.yaml" \
    --network-config "$conf/network.yaml" --network-rules "$conf/network_rules.yaml" \
    --app-db-rules "$conf/app_db_rules.yaml" --project-rules "$conf/project_rules.yaml"
if [[ -e "$conf/availability.yaml" ]]; then
    "$release/.venv/bin/python" -B "$release/availability.py" --check-config \
        --settings "$conf/settings.yaml" --targets "$conf/availability.yaml" --env-file "$conf/agent.env"
fi
if [[ ! -e "$conf/storage_rules.yaml" ]]; then
    install -m 0640 -o root -g cpu-health-agent "$source_dir/config/storage_rules.yaml" "$conf/storage_rules.yaml"
fi
if [[ -e "$conf/storage.yaml" ]]; then
    "$release/.venv/bin/python" -B "$release/storage.py" --check-config \
        --settings "$conf/settings.yaml" --targets "$conf/storage.yaml" \
        --rules "$conf/storage_rules.yaml" --env-file "$conf/agent.env"
fi
for service in "${services[@]}"; do
    if systemctl is-active --quiet "$service"; then
        running+=("$service")
    fi
    install -m 0644 "$source_dir/systemd/$service" "/etc/systemd/system/$service"
done
systemctl daemon-reload
ln -s "$release" "$base/.current-new"
mv -Tf "$base/.current-new" "$base/current"
linked=true
if (( ${#running[@]} )) && ! systemctl restart "${running[@]}"; then
    if [[ -n $previous ]]; then
        ln -s "$previous" "$base/.current-new"
        mv -Tf "$base/.current-new" "$base/current"
        linked=false
        systemctl restart "${running[@]}" || true
    fi
    exit 1
fi
# Keep the current and preceding release available for rollback.
for old in "$base/releases/"release.*; do
    if [[ -d $old && $old != "$release" && $old != "$previous" ]]; then
        rm -rf -- "$old"
    fi
done
