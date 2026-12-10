# Deploy CPU and VM availability monitoring

Run the CPU agent on **each monitored Ubuntu VM**. Run the availability observer on **a separate Ubuntu VM** that can reach the target VMs over their private network and can reach Telegram. Choose an observer outside the failure domain you want to detect when practical.

| Event | Component that reports it |
| --- | --- |
| CPU warning, critical condition, monitoring data failure, or verified CPU recovery | CPU agent on the affected VM |
| VM endpoint unreachable or reachable again | Availability observer on a separate machine |

A TCP check shows whether an endpoint is reachable from the observer. A stopped VM, service outage, firewall rule or routing failure can all make it unreachable. Check the hypervisor or cloud console to confirm power state. A reachable TCP port confirms connectivity to that service. Private access from the observer is sufficient.

## CPU pilot on each VM

Use Python 3.12+ and a venv. The following commands have Telegram disabled:

```bash
sudo apt install python3-venv
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python main.py --check-config --no-telegram
.venv/bin/python main.py --samples 4 --no-telegram
.venv/bin/python main.py --mode simulation
.venv/bin/python -m pytest -q
```

Review the detected metrics in `logs/cpu_metrics.jsonl`. VMs may hide temperature, frequency, throttling or EDAC counters. The default required metrics are utilization and normalized load. Missing optional readings appear as null with a reason. Check the pilot on each VM type before rollout.

| Default rule | Alert |
| --- | --- |
| CPU utilization at least 80% for 60 seconds | WARNING |
| CPU utilization at least 95% for 120 seconds | CRITICAL |
| Hottest CPU channel at least 75°C for 30 seconds | WARNING |
| Hottest CPU channel at least 85°C for 15 seconds | CRITICAL |
| New corrected or uncorrected EDAC error, when exposed | WARNING or CRITICAL respectively |
| Stable valid readings after active conditions clear for 120 seconds | Verified recovery |

During a sustained 97% load, a warning can arrive at 60 seconds, followed by critical at 120 seconds. Every event includes the server identity, rule, evidence and action. Tune limits for the processor and workload in `config/rules.yaml` for local runs or `/etc/cpu-health-agent/rules.yaml` for the service.

When approved to install the service on a target VM:

```bash
sudo ./scripts/install.sh
sudoedit /etc/cpu-health-agent/agent.env
sudo systemctl restart cpu-health-agent
systemctl status cpu-health-agent
journalctl -u cpu-health-agent -n 30
```

Set `SERVER_NAME` and `SERVER_GROUP` per VM. Leave `SERVER_ID` blank for a persistent generated ID. Enable Telegram with the group's actual chat ID and a private bot token when ready for delivery. An enabled restart can send a startup alert.

## Set up the separate observer

On the observer, copy the project source and install it using the same Ubuntu prerequisites:

```bash
sudo ./scripts/install.sh --observer-only
sudo env PLAYWRIGHT_BROWSERS_PATH=/opt/cpu-health-agent/browsers \
  /opt/cpu-health-agent/current/.venv/bin/python -m playwright install --with-deps chromium
sudo install -m 0640 -o root -g cpu-health-agent \
  config/availability.example.yaml /etc/cpu-health-agent/availability.yaml
sudoedit /etc/cpu-health-agent/availability.yaml
```

Replace the example address with the monitored VM's private IP. Add a named target per VM. Pick a TCP port for an existing service expected to stay up, such as SSH port 22 when allowed from the observer. The observer opens and closes the connection without authenticating.

First run a bounded check with Telegram disabled:

```bash
sudo -u cpu-health-agent /opt/cpu-health-agent/current/.venv/bin/python \
  /opt/cpu-health-agent/current/availability.py \
  --targets /etc/cpu-health-agent/availability.yaml \
  --settings /etc/cpu-health-agent/settings.yaml \
  --env-file /etc/cpu-health-agent/agent.env \
  --logs-dir "$(sudo -u cpu-health-agent mktemp -d /tmp/cpu-availability.XXXXXX)" \
  --no-telegram --samples 3
```

After confirming that the endpoints are reachable, set the observer name, Telegram credentials and enablement in its own environment file. Enable the observer service once approved:

```bash
sudoedit /etc/cpu-health-agent/agent.env
sudo systemctl enable --now cpu-health-availability
systemctl status cpu-health-availability
journalctl -u cpu-health-availability -n 30
```

Logs are in `/var/lib/cpu-health-availability/`. The example configuration uses one round every five seconds, a critical alert after three consecutive failures, and recovery after two consecutive successes. An ongoing outage produces one event per observer run. Repeated alerts of the same kind for a VM use the configured Telegram cooldown. Socket permission or local resource errors are logged as observer probe errors. The observer also needs independent availability for alerts to continue. Make sure outbound HTTPS to Telegram works from the observer and from each CPU agent expected to send alerts.

Use `sudo ./scripts/update.sh` to update deployed code. It validates saved configuration and restarts the units already running. Use `sudo systemctl stop cpu-health-availability` to stop the observer.

## Local Telegram startup and automatic storage startup

From the project directory, run `python3 main.py --storage` to send one combined CPU and storage startup message when Telegram is enabled in the local `.env`. CPU and drive incident messages arrive separately. Use `--no-telegram` for passive checks.

On deployed guests, `sudo ./scripts/install.sh` enables the CPU service at boot. On a host with SMART access, install smartmontools, configure the stable drive paths, and run `sudo ./scripts/enable-storage.sh`. The script validates configuration and reads each drive once before enabling the storage service. Installed CPU and storage services send their own startup messages to the same group. See [storage setup](STORAGE_MONITORING.md).
