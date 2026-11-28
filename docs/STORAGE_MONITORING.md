# HDD and SSD health monitoring

The storage agent polls read-only SMART information from explicitly configured drives. It handles ATA HDDs, SATA SSDs, NVMe SSDs, and supported device passthrough. Each drive has its own rule timers, health state and recovery verification. The CPU, VM availability and storage services can use the same Telegram group.

## Run locally with CPU monitoring

From the project directory, run:

```bash
python3 main.py --storage --samples 4 --no-telegram
```

This shows CPU and storage lines in one terminal. The command uses `config/storage.yaml` when present and otherwise discovers whole drives with `lsblk`. Use `--storage-targets PATH` to select a specific inventory. Storage polls immediately and then every 60 seconds by default. A four-sample CPU check usually shows one round of storage readings. Omit `--samples 4` for continuous output. Press Ctrl+C to stop both monitors. To send alerts, configure `TELEGRAM_ENABLED=true`, the bot token and the group chat ID in `.env`, then run `python3 main.py --storage`. In combined mode, the CPU startup message includes a Storage Status section once the first drive checks complete. Drive warning, critical and recovery events still send separately. Enable only one storage monitor per host to avoid duplicate alerts.

If the foreground process reports permission denied, use an authorized sudo session for a short local test:

```bash
sudo -v
python3 main.py --storage --storage-sudo --samples 4 --no-telegram
```

The agent runs as your normal user. Only the SMART queries use sudo. Run the commands in the same terminal. Sudo authorization can expire, so use the installed storage service for continuous monitoring. A VM without SMART passthrough still needs physical drive monitoring on its storage host.

## Default rules

| Rule | Evidence | Event |
| --- | --- | --- |
| DISK-001 | SMART health verdict failed, ATA pre-failure threshold reached, or nonzero NVMe critical warning | CRITICAL |
| DISK-002 | Offline uncorrectable ATA sectors reported | CRITICAL |
| DISK-003 | ATA sectors pending remap | WARNING |
| DISK-004 | ATA reallocated sectors or blocks reported | WARNING |
| DISK-005 | NVMe media or data integrity errors recorded | WARNING |
| DISK-006 | NVMe endurance use at least 90% | WARNING |
| DISK-007 | Available NVMe spare below the drive's reported threshold | CRITICAL |
| DISK-090 | Required SMART health data unavailable for three consecutive intervals | UNKNOWN and a Telegram data-unavailable alert |
| DISK-091 | Valid readings satisfy the clear conditions for 120 seconds | Recovery verified |

The defaults poll every 60 seconds. Critical rules take precedence over warnings. Each incident alert includes the server, drive, rule, evidence and recommended action. If Telegram is enabled, the standalone storage service reports each drive’s first status at startup. A drive that already has an active failure rule sends the incident alert. If the first sample is unavailable, the status includes the reason, and the first valid sample can send a follow-up. Existing ATA reallocation or NVMe media counts can trigger on the first sample because these are cumulative indicators. They may persist for the lifetime of the drive. Attribute names, values and applicable thresholds vary by vendor. Tune [the storage rules](../config/storage_rules.yaml) on the target system.

## Deploy to an Ubuntu host with direct drive access

Install only on hosts approved for service setup. If the CPU agent is already installed, update it with the latest source:

```bash
sudo apt install smartmontools
sudo ./scripts/update.sh
```

For a fresh installation first install the project with `sudo ./scripts/install.sh` following the prerequisites in [Fleet deployment](FLEET_DEPLOYMENT.md). Storage is a separate unit and is enabled after its configuration is ready.

List the whole drives and their stable identifiers:

```bash
lsblk -d -o NAME,TYPE,ROTA,TRAN,MODEL
ls -l /dev/disk/by-id/
```

Copy the template if the target configuration does not exist, then edit it:

```bash
sudo install -m 0640 -o root -g cpu-health-agent \
  config/storage.example.yaml /etc/cpu-health-agent/storage.yaml
sudoedit /etc/cpu-health-agent/storage.yaml
```

List each whole drive using its stable `/dev/disk/by-id/...` path. Use a separate name per drive. Start with `device_type: auto`. For a supported SATA USB bridge that needs ATA passthrough, `sat` is available. Use device types appropriate to the actual drive and its controller.

### Verify disk access before enabling Telegram alerts

```bash
sudo /opt/cpu-health-agent/current/.venv/bin/python \
  /opt/cpu-health-agent/current/storage.py \
  --targets /etc/cpu-health-agent/storage.yaml --probe
```

`--probe` reads each configured drive once and prints the verdict without creating logs or sending Telegram messages. `SMART=PASS` and `SMART=FAIL` both prove the device returned data. `SMART=unavailable` returns exit code 3 and includes the reason.

If the normal user gets `Permission denied` and the privileged probe reads SMART, use the installed storage service for disk monitoring. You can run the CPU agent in the foreground with `python3 main.py` while the storage service runs in the background. Both use the same Telegram group if configured with the same bot and chat ID. Keep storage alerts enabled in only one process per host. Keep the existing device permissions and group memberships.

If the privileged probe still fails, confirm the device path and SMART passthrough on the hypervisor or physical storage server. Run the CPU agent on each guest VM and the SMART monitor on the machines that can actually access the physical drives. A guest's virtual disk is monitored by the underlying storage host for physical hardware failure.

With the same bot credentials and chat ID in `/etc/cpu-health-agent/agent.env`, start storage monitoring:

```bash
sudo ./scripts/enable-storage.sh
journalctl -u cpu-health-storage -n 30
sudo systemctl stop cpu-health-storage
```

The enable script validates the installed configuration and checks SMART access before starting or enabling the service. The disk service runs with elevated permissions because SMART passthrough often requires them. CPU and availability keep their separate non-root units. The storage service queries health and attributes and never starts a SMART self-test. Polling can wake a sleeping drive. Adjust the interval for drives intended to stay idle. Readable SMART is usually available on the hypervisor or physical host. A guest commonly sees only its virtual disk and cannot inspect the underlying HDD or SSD. USB bridges and RAID controllers can also hide health telemetry. A missing device node or unsupported telemetry generates an availability alert with the reason and does not confirm physical failure. SMART indicators can flag reported degradation. Some failures occur with no advance SMART warning.

Logs go to `/var/lib/cpu-health-storage/` for the installed service. Inspect `storage_metrics.jsonl`, `storage_decisions.jsonl`, `storage_incidents.jsonl` and `notifications.jsonl`. For local runs the default is `logs/storage/`.

## Validation performed

The test suite covers read-only smartctl arguments, exit flags, unsupported fields, ATA warning and critical transitions, NVMe warnings, per-drive isolation, monitoring data loss, verified recovery and drive replacement. Fixtures model SMART output and do not generate hardware activity. The workspace exposed two SATA SSD models through Linux block topology, while the raw device nodes and smartctl binary were unavailable. The passive run against both configured devices produced data-unavailable events. Actual SMART reads and the systemd deployment need validation on the target host.

[Official smartctl manual source](https://github.com/smartmontools/smartmontools/blob/master/smartmontools/smartctl.8.in)
