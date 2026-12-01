# Reusable hardware health monitoring

Use the common observation format and rule engine for CPU, HDD/SSD, RAM, GPU and power supplies (SMPS/PSU). Storage and the new component adapters share the per-resource state, rule validation and recovery coordinator in `agents/resource.py`. CPU uses the same rule and FSM layers with CPU-specific analysis. New collectors live under `collectors/`. Each resource has independent health state and timers. Device discovery runs at startup.

## Local test

```bash
cd ~/cpu-health-agent
sudo -v
python3 main.py --components --storage --storage-sudo --samples 4 --no-telegram
```

`--storage-sudo` is for local SMART access and uses existing sudo authorization. It can be omitted where SMART works without it. Omit `--storage` to check only CPU, RAM, GPU and PSU. Omit `--samples` for continuous operation and `--no-telegram` when ready for real delivery. The startup message includes the enabled hardware sections. Warnings, critical conditions and verified recovery use separate events.

## Sources and default rules

| Component | Readings | Default alerts |
| --- | --- | --- |
| RAM | Available and total memory, available percentage, swap occupancy, accessible EDAC counter changes | Warning at ≤15% available for 60 seconds. Critical at ≤5% for 30 seconds. Warning for swap ≥80% for 120 seconds. Existing CPU hardware rules alert on EDAC changes. |
| GPU | DRM device hwmon temperatures, GPU busy percentage and VRAM use where the Linux driver exposes them | Warning at ≥80°C for 30 seconds, critical at ≥90°C for 15 seconds, and VRAM warning at ≥95% for 60 seconds. |
| PSU | Supported PMBus hwmon alarm/fault flags, temperature and the first power channel when available, or local IPMI Power Supply states | Immediate critical alert for a critical alarm or fault. Immediate warning for a standard driver alarm. |
| HDD and SSD | SMART verdict, ATA media counters, NVMe wear, media errors and spare capacity | [Storage rules and setup](STORAGE_MONITORING.md). |

RAM and GPU thresholds are configurable in `config/component_rules.yaml`. Each rule has a separate clear condition. The default verified recovery period is 120 seconds. Missing observations cannot confirm recovery. GPU or PSU sensors absent at startup are shown as UNKNOWN in the startup summary. After a resource has supplied valid readings, sustained loss of its required telemetry sends a data-unavailable event. Component logs are under `logs/components/` locally.

A GPU visible to a VM may expose only some fields. This collector uses Linux DRM and hwmon, with AMD-style busy and VRAM interfaces when present. It does not poll NVIDIA's userspace utility. PSU telemetry requires a readable Linux PMBus alarm interface or a local IPMI management controller. An ordinary uninstrumented PSU cannot provide these readings. Known PSU drivers are recognized by default. If you have positively identified another hwmon interface as a PSU, set `PSU_HWMON_NAMES` to its exact driver name or a comma-separated list. Generic motherboard, CPU and GPU hwmon devices are excluded from PSU discovery by default. [Linux hwmon interface](https://docs.kernel.org/hwmon/sysfs-interface.html) · [Linux PMBus documentation](https://docs.kernel.org/hwmon/pmbus.html)

## Interpret PSU readings

A PSU is eligible for HEALTHY when its exposed alarm channels can be read and no rule is active. Temperature or watts alone cannot establish PSU health. A readable asserted driver fault or critical alarm triggers CRITICAL on that sample. After an alarm clears, the same resource must produce valid clear readings for the recovery window. A previously readable alarm that disappears prevents verified recovery.

If a server is expected to expose PSU alarms, set `PSU_REQUIRED=true` in its environment. After three unavailable samples the agent sends a **PSU HEALTH DATA UNAVAILABLE** alert. Leave this off on guests without PSU access. On a new hardware platform, validate the host's exact sensors and compare them with its management controller or vendor diagnostics before relying on the alert. Set `PSU_SOURCE=auto` to prefer supported Linux hwmon and fall back to local IPMI. Select `PSU_SOURCE=ipmi` to use only local IPMI, or `PSU_SOURCE=hwmon` to use only Linux sensors. The local IPMI collector uses read-only `ipmitool -I open sdr type 'Power Supply'`. A present supply with a recognized, readable status is eligible for HEALTHY or its asserted alarm level. An explicit failure or AC loss triggers CRITICAL. Predictive failure, configuration problems and AC out-of-range with input still present trigger WARNING. Missing, unreadable or unrecognized sensor states cannot establish healthy operation. This query supplies discrete status and may leave temperature and power unavailable.

On a server with a management controller, validate the query as the account that will run the service. The host must expose a local IPMI device to that account. An administrator can provide device access according to the site's policy. A BMC reachable only over a remote management network can send its own alerts. [IPMI tool manual](https://github.com/ipmitool/ipmitool/blob/master/doc/ipmitool.1.in)

## Automatic startup on Ubuntu VMs

Install with `sudo ./scripts/install.sh` on a new VM. On an existing deployment run `sudo ./scripts/update.sh`. Then set `COMPONENTS_ENABLED=true` in `/etc/cpu-health-agent/agent.env` and run:

```bash
sudo systemctl restart cpu-health-agent
sudo journalctl -u cpu-health-agent -n 30
```

The non-root CPU service starts RAM, GPU and PSU adapters alongside CPU and reads rules from `/etc/cpu-health-agent/component_rules.yaml`. The component interval is controlled by `COMPONENT_INTERVAL_SECONDS` and defaults to five seconds. When deployed, configure SMART through the separate privileged storage unit on the physical host or a VM with working passthrough. In typical VMs, RAM is directly observable while physical GPUs, PSUs and disks must be monitored on a host that exposes them. Network monitoring remains out of scope for this implementation.
