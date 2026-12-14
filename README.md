# CPU Health Agent

This lightweight Ubuntu agent samples CPU and kernel metrics, detects sustained abnormal behavior, and records evidence and preventive maintenance recommendations. Its purpose is to catch overload, thermal risk, contention, throttling and exposed hardware errors before they degrade service. Operators retain control of all maintenance actions.


## Install project and VM monitoring on Ubuntu

Use Ubuntu with Python 3.12 or newer, systemd and an existing project service.
From the running project's folder, invoke the installer by its path in the
monitoring checkout. Substitute your PostgreSQL database name and systemd unit.

```bash
/path/to/cpu-health-agent/scripts/setup-project-monitoring.sh \
  Accounting YOUR_DATABASE_NAME --service accounting-bot.service --storage
/path/to/cpu-health-agent/scripts/setup-project-monitoring.sh --status
```

Use `-` in place of the database name to skip PostgreSQL. Omit `--storage` if
you only need mounted filesystem capacity. Setup installs dependencies and
Chromium, prompts for applicable credentials, and starts monitoring. Its
configuration lives at `/etc/cpu-health-agent/agent.env`. The startup PDF is
saved at `/var/lib/cpu-health-agent/server-health.pdf`. When Telegram is enabled,
the agent sends a formatted text summary followed by the PDF file.

The project card checks the named systemd service. The database card verifies
a read-only PostgreSQL query. These checks cover service and database
availability. Project workflows need their own application-level checks.
Virtual disks without SMART passthrough still report filesystem capacity.



### Name each deployment and configure outage alerts

Edit `/etc/cpu-health-agent/agent.env` for an installed VM. For a local run,
edit `.env` in the monitoring checkout.

```dotenv
SERVER_NAME=accounting-vm-01
PROJECT_NAME=Telegram Accounting Bot
REPORT_TIMEZONE=Asia/Kolkata
TELEGRAM_INCIDENT_IMAGES=true
```

Restart `cpu-health-agent` and, if enabled, `cpu-health-storage` to load the
updated names. The startup report and incident image use these values. When
delivery is available, the notification worker sends the incident text first
and follows with a PDF. An Internet outage detected by the
affected agent is queued locally until delivery is possible.

For a VM outage, configure `cpu-health-availability` on a separate Ubuntu VM
with independent power and a working Telegram route. Follow the observer setup
in [Fleet deployment](docs/FLEET_DEPLOYMENT.md), set the target's name and
`project_name`, and use a service port that is expected to respond. The
example target configuration uses a five-second probe interval and three
failures before sending an alert. A failed probe identifies the unavailable
endpoint. Confirm power or UPS faults from the hypervisor, BMC, or UPS telemetry.

## Quick start

Use Python 3.12 or newer. On an Ubuntu server where you have approval to install packages:

```bash
sudo apt install python3-venv lm-sensors
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python main.py --samples 4 --no-telegram
.venv/bin/python main.py --mode simulation
.venv/bin/python -m pytest -q
```

Run continuously with `.venv/bin/python main.py --no-telegram`. Press Ctrl+C to stop. The default interval is five seconds. The initial sample waits one interval for CPU utilization and process baselines. `--samples N` limits the number of observations. Use `--logs-dir`, `--settings`, `--rules` and `--env-file` to select alternate paths. Simulation advances a deterministic five-second clock and writes to `logs/simulation/` by default.

## Architecture and agent roles

The agent uses an observe, analyze, decide and verify loop. Deterministic rules keep every alert traceable to a comparison and its supporting readings. The architecture and state graph are in [ARCHITECTURE.md](docs/ARCHITECTURE.md).

| Component | Responsibility |
| --- | --- |
| Perception | Collect validated Linux CPU observations and availability reasons |
| Analysis | Compute rolling means, historical baselines, temperature trends and counter rates |
| Reasoning | Evaluate typed YAML comparisons and track duration and hysteresis |
| Decision | Apply severity and priority to the finite state machine |
| Maintenance | Produce evidence-backed recommendations for each rule activation |
| Notification | Format and asynchronously deliver Telegram events |
| Verification | Confirm stable observations and restart verification when readings are missing or abnormal |
| Memory | Retain recent samples in a bounded deque and persist evidence to rotating logs |
| Orchestrator | Schedule observations and coordinate agents, shutdown and error reporting |

| Tool | Purpose |
| --- | --- |
| Python and Pydantic | Collector execution and data validation |
| psutil | CPU times, frequencies, process usage, CPU counts, load and boot time |
| Linux procfs, sysfs, hwmon and lm-sensors | CPU identity, temperature, throttling and error indicators |
| PyYAML | Safely parse configuration and the rule knowledge base |
| transitions | FSM implementation used when installed |
| deque and Python logging | Bounded memory and persistent structured events |
| HTTPX and python-dotenv | Telegram transport and local environment configuration |
| Pytest and stress-ng | Automated checks and optional controlled load testing |
| systemd | Continuous foreground service with automatic restart and boot startup |

## Observations

| Data | Sources and interpretation |
| --- | --- |
| CPU identity, topology, hostname and virtualization | `/proc/cpuinfo`, psutil, system hostname and `systemd-detect-virt` |
| Overall and per-logical-CPU utilization | Consecutive CPU time snapshots from psutil and logical CPU IDs from `/proc/stat` |
| CPU user, system, idle, I/O wait and steal | Raw CPU seconds plus interval percentages. I/O wait and steal reflect Linux accounting |
| Package and core temperatures | Readable CPU-backed hwmon channels, psutil, lm-sensors when available, and recognized thermal zones |
| Current, minimum and maximum frequency | psutil. Zero-valued frequency fields are treated as unavailable |
| Load averages | Linux 1, 5 and 15-minute load. Normalized load divides the one-minute average by online logical CPUs |
| Context switches and interrupts | Kernel cumulative counters via psutil, converted to rates per second |
| Thermal throttling | Kernel sysfs package and core counters, deduplicated by topology |
| Hardware error indicators | Readable EDAC corrected and uncorrected counters by memory controller |
| Top processes | Interval CPU percentages for accessible processes. A multi-threaded process can exceed 100% |
| Uptime | Current observation time minus Linux boot time |

Unsupported inputs are recorded as JSON `null` with a reason. Counter resets, gaps and source changes invalidate the affected difference. The thermal rule input is the hottest readable CPU channel.

## Rule configuration and FSM

Edit [rules.yaml](config/rules.yaml) and restart the agent. For each rule, choose its measurement, comparison, duration, severity, priority and explicit clear condition. Tune both activation and clear thresholds against the processor specification and the site's workload. The included thresholds are demonstration defaults. Review simulated decisions and real baseline logs before using thresholds operationally.

Defaults cover sustained utilization, thermal limits, combined temperature and load, normalized load, I/O wait, CPU steal, throttling, rising thermal risk, frequency under load and EDAC error increases. CPU-013 detects missing required data after three intervals. CPU-014 verifies 120 seconds of stability. An active critical rule takes precedence over warnings and a data-failure state. Rules and recovery semantics are in [RULE_ENGINE.md](docs/RULE_ENGINE.md).

The agent starts in INITIALIZING. The first valid observation can establish HEALTHY. Confirmed abnormal conditions enter WARNING or CRITICAL. Repeated loss of required data can enter UNKNOWN. The agent verifies clear conditions in RECOVERY before returning to HEALTHY.

## Log storage

Real monitoring defaults to `logs/`. The installed service uses `/var/lib/cpu-health-agent/`. Each record contains a UTC timestamp, server identity and group, UUID event ID, event type, severity field, observations and result. Channels are opened as events occur.

| File | Events |
| --- | --- |
| `cpu_metrics.jsonl` | Observations, null reasons and computed metrics |
| `rule_evaluations.jsonl` | Per-rule results and data availability |
| `agent_decisions.jsonl` | Startup, shutdown and state decisions |
| `state_transitions.jsonl` | Changes in FSM state |
| `incidents.jsonl` | Rule activations |
| `maintenance.jsonl` | Recommendations linked to incident IDs |
| `notifications.jsonl` | Delivery, suppression, simulation and errors |
| `recovery.jsonl` | Verification checks and confirmed recovery |
| `errors.log` | Structured collection and orchestration errors |

Files rotate at 5 MB per channel with five backups by default, for approximately 270 MB across all nine channels per mode. Archives older than the configured 30-day retention are pruned by file modification time at startup and during operation. Rotation may remove older data sooner. Recent observations from the same server, hostname and boot can seed historical statistics on restart. Rule timers and recovery verification start fresh. The agent holds an exclusive lock on its log directory.

## Telegram

Copy the template and restrict access to the private configuration:

```bash
install -m 0600 .env.example .env
editor .env
```

Create a bot in Telegram via BotFather and give it access to the destination chat. Set `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` and `TELEGRAM_ENABLED=true` after approving delivery. A Telegram-enabled real instance sends its startup alert with the first valid observation and evaluated state. Warning, critical, early thermal risk, hardware errors, monitoring data failure and verified recovery generate alert events. Per-event cooldown defaults to 300 seconds. An asynchronous worker uses a bounded queue, up to three attempts and Telegram's rate-limit hints. Process environment values override `.env`, which overrides YAML. Use `--no-telegram` for a passive real check. Simulation always records formatted messages locally.

## Multi-server systemd deployment

Copy this source tree to each Ubuntu server or VM and use the same commands. Start with a blank SERVER_ID for a generated persistent UUID, or assign a different explicit ID to each server. Do not copy another server's runtime data directory when provisioning. Set `SERVER_NAME` and `SERVER_GROUP` separately on each node.

```bash
sudo apt install python3-venv lm-sensors
sudo ./scripts/install.sh
sudoedit /etc/cpu-health-agent/agent.env
sudo systemctl restart cpu-health-agent
systemctl status cpu-health-agent
journalctl -u cpu-health-agent -f
sudo systemctl stop cpu-health-agent
sudo systemctl start cpu-health-agent
```

Installation creates and enables the non-root service. The first start uses Telegram-disabled defaults. Settings and rules live in `/etc/cpu-health-agent/`. The service keeps writable runtime data in `/var/lib/cpu-health-agent/`. `sudo ./scripts/update.sh` stages code and dependencies in a new release, preserves administrator configuration and restarts a running service. Compare updated default rules against deployed rules when upgrading. `sudo ./scripts/uninstall.sh` removes the service and deployed releases while preserving configuration, identity and logs.

## VM availability

On a separate observer VM, [configure the availability monitor](docs/FLEET_DEPLOYMENT.md) with the private IP and expected TCP port of each target. It sends a critical connectivity alert after three consecutive failed probes and a recovery event after two successful probes. The availability observer and the per-VM CPU agents can send to the same Telegram group.

## RAM, graphics and power supply monitoring

Run `python3 main.py --components --no-telegram` to add RAM, GPU and PSU status to the CPU output. Add `--storage` for drives. For VM deployment, the installed CPU service enables the extra collectors when `COMPONENTS_ENABLED=true`. See the [component monitoring guide](docs/COMPONENT_MONITORING.md) for the data sources, rules and hardware access requirements.

## HDD and SSD monitoring

The storage agent uses read-only `smartctl` queries and evaluates each drive independently. It polls once at startup and every **60 seconds** by default. Run CPU and storage together with `python3 main.py --storage`. If your user cannot read SMART, run `sudo -v` in the same terminal and add `--storage-sudo`. Add `--samples 4 --no-telegram` for a short local check without sending messages. For continuous deployment, see the [storage setup guide](docs/STORAGE_MONITORING.md).

### Storage parameters

| Parameter | Source and meaning |
| --- | --- |
| SMART health verdict | `smart_passed` is 1 for pass, 0 for fail, or null when unavailable. A failing SMART verdict, a current ATA pre-failure threshold flag, or a nonzero NVMe critical warning can produce a fail verdict. |
| Drive temperature | `temperature_c` in °C when exposed. It appears in startup status and logs. The default storage rules do not alert on temperature. |
| Reallocated sectors or blocks | `reallocated_sectors` is the raw value of recognized ATA SMART attribute 5. |
| Pending sectors | `pending_sectors` is the raw value of recognized ATA attribute 197. It indicates unstable sectors awaiting remapping. |
| Offline uncorrectable sectors | `offline_uncorrectable` is the raw value of recognized ATA attribute 198. |
| NVMe critical warning | `nvme_critical_warning` is the warning bitmask from the NVMe health log. A nonzero value contributes to the failed health verdict above. |
| NVMe endurance use | `nvme_percentage_used` is the drive's estimate of endurance consumed, in percent. |
| NVMe media errors | `nvme_media_errors` is the cumulative count of reported media or data integrity errors. |
| NVMe available spare | `nvme_available_spare_pct` and `nvme_spare_threshold_pct` are the drive's reported percentages. The agent derives `nvme_spare_below_threshold` when both values are usable. |

Unsupported or unreadable parameters are logged as `null` with a reason. ATA attribute meanings can vary by vendor. A VM without SMART passthrough needs physical drive monitoring on the storage host or hypervisor.

### Default storage rules

The rules in [storage_rules.yaml](config/storage_rules.yaml) use the following thresholds. DISK-001 through DISK-007 can activate on the **first matching poll**. Critical rules take precedence over warnings, and a higher numeric priority ranks first within the same severity.

| Rule | Alert | Activates when | Clears or completes when |
| --- | --- | --- | --- |
| DISK-001 | **CRITICAL** | SMART health verdict is **FAIL** | SMART health verdict returns **PASS** |
| DISK-002 | **CRITICAL** | ATA offline uncorrectable count is greater than 0 | Count is 0 |
| DISK-003 | **WARNING** | ATA pending sector count is greater than 0 | Count is 0 |
| DISK-004 | **WARNING** | ATA reallocated sector or block count is greater than 0 | Count is 0 |
| DISK-005 | **WARNING** | NVMe media or data integrity error count is greater than 0 | Count is 0 |
| DISK-006 | **WARNING** | NVMe endurance use is **90% or higher** | Endurance use drops **below 85%** |
| DISK-007 | **CRITICAL** | NVMe available spare drops below the drive's reported threshold | Available spare meets or exceeds that threshold |
| DISK-090 | **DATA UNAVAILABLE** | The required SMART health verdict is missing for **3 intervals** | A valid verdict resumes monitoring. Recovery is checked separately. |
| DISK-091 | **RECOVERY VERIFIED** | Active conditions have cleared and valid readings remain stable for **120 seconds** | The agent returns the drive to **HEALTHY** |

Reallocation and media error counts are cumulative. A drive can trigger a warning on its first poll because of previously recorded errors. Review its history and vendor guidance. Missing data cannot confirm recovery. The combined Telegram startup message shows each drive's first reading. Warning, critical, and verified-recovery messages are separate and include the server, drive, and rule.

## Network health monitoring

The network module runs independently via `network.py` or alongside the other agents via `main.py --network`. It uses the same per-resource rule timers, severity precedence, recovery checks, and Telegram delivery. Telegram receives a separate **Network Health Report** at startup. The hardware startup report remains separate. Incident messages identify the server and affected interface or configured endpoint.

| Area | Parameters and checks |
| --- | --- |
| LAN interfaces | Administrative and carrier/link state, link speed, duplex, MTU, IP addresses and masks, RX/TX bytes, errors, drops, derived rates and estimated link utilization |
| Host routing and DNS | IPv4 and IPv6 default routes from procfs, gateway and interface, and configured name servers from `/etc/resolv.conf` |
| Router, switch, firewall and LAN services | Latency and reachability to administrator-configured IPs using a single ICMP echo or TCP connection to the configured port |
| DHCP | On configured DHCP interfaces, the readable IPv4 lease address, backend, server identifier when exposed, and whether the lease address matches the interface |
| Local firewall | Optional read-only check for an nftables input filter hook. Requires permission to list the local ruleset. |

Edit [network.yaml](config/network.yaml) with the interfaces and endpoints that belong to your deployment. `interfaces` can be empty to select a default-route adapter or a visible active adapter. List any DHCP-dependent interfaces in `dhcp_interfaces`. Enable `require_default_route` only where a default route is expected. Enable `check_local_firewall` only where nftables input filtering is expected. The default inventory sends no router, switch, firewall or LAN endpoint probes until you configure targets. The separate `internet_targets` list enables the public Internet checks below.

| Default rule | Behavior |
| --- | --- |
| LAN link down | WARNING after 10 seconds and CRITICAL after 30 seconds |
| Configured endpoint unreachable | WARNING after 20 seconds and CRITICAL after 40 seconds |
| Interface errors or drops | WARNING after 30 seconds at ≥1 error/s or ≥10 drops/s in either direction |
| Probe latency or link saturation | WARNING at ≥100 ms for 30 seconds or ≥85% link utilization for 60 seconds |
| All Internet probes fail | **INTERNET DOWN** after 15 seconds |
| Required route missing | CRITICAL after 20 seconds |
| DHCP address missing or mismatched, or expected nftables input hook absent | WARNING after 15 seconds |
| Required observations unavailable | Data-unavailable alert after three intervals |
| Recovery | Verified after 30 seconds of valid, stable clear readings |

The complete thresholds, clear conditions and actions are in [network_rules.yaml](config/network_rules.yaml). A failed endpoint check describes reachability from the observer. It cannot establish whether a network device has lost power, a firewall rule blocked traffic, or a specific port or upstream service failed. Switch port counters, router tables beyond the host, and firewall policy correctness require a separate authenticated management source. The local DHCP check uses lease evidence and does not transmit DHCP discovery. The configured DNS server list describes configuration and does not test DNS resolution. Missing or inaccessible fields remain unavailable.

### Run locally

```bash
# Network only, without writing to PostgreSQL or sending Telegram alerts
python3 network.py --samples 2 --no-telegram --no-database

# Combined report with PostgreSQL and Telegram enabled by .env
sudo -v
python3 main.py --network --components --storage --storage-sudo
```

Use `--no-telegram --no-database` to disable delivery and database writes. This still runs configured probes. To run a passive-only check, set both `targets: []` and `internet_targets: []` in the test inventory. Network logs are under `logs/network/`.

### Internet outage alerts

With network monitoring enabled, the defaults use two independent outbound TCP checks, Cloudflare `1.1.1.1:443` and Google Public DNS `8.8.8.8:53`. One reachable target is enough to keep the Internet resource reachable. All probes must fail continuously for 15 seconds to trigger **INTERNET DOWN**. A probe the observer could not execute is treated as unavailable. When a target becomes reachable again, **INTERNET RESTORED** follows 30 seconds of stable readings. Choose targets and ports allowed by your VM's egress policy. Set `internet_targets: []` on intentionally isolated hosts. [Cloudflare DNS over HTTPS](https://developers.cloudflare.com/1.1.1.1/encryption/dns-over-https/) · [Google Public DNS](https://developers.google.com/speed/public-dns/docs/using)

If Telegram is reachable when the rule activates, it receives the alert then. If the outage also cuts access to Telegram, the agent records the outage immediately and keeps the alert in a local outbox. It retries delivery in order, including after a process restart. Expect the outage alert to arrive after connectivity returns in that case. For real-time alerts when the monitored VM cannot reach Telegram, use an observer with an independent Internet connection and a separate way to check that site or VM.

### Deploy on project VMs

Install `python3-venv`, `iproute2`, and `postgresql-client` on Ubuntu. Install `iputils-ping` for ICMP or `nftables` for the optional firewall check. Run `sudo ./scripts/install.sh` on a new VM or `sudo ./scripts/update.sh` on an existing installation. Set `NETWORK_ENABLED=true` and, if wanted, `COMPONENTS_ENABLED=true` in `/etc/cpu-health-agent/agent.env`. Configure the per-VM inventory in `/etc/cpu-health-agent/network.yaml`, keep each VM's persistent ID distinct and restart with `sudo systemctl restart cpu-health-agent`. For SMART on physical storage hosts, enable the separate storage service. An external observer still handles alerts when a VM itself is unreachable.

## PostgreSQL event storage

The agent uses `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER` and `DB_PASSWORD` from `.env` locally or `/etc/cpu-health-agent/agent.env` under systemd. Complete connection settings enable PostgreSQL automatically unless `DB_ENABLED=false`. The environment template defaults to disabled, so set `DB_ENABLED=true` when provisioning from it. The PostgreSQL client (`psql`) must be installed. For a verified TLS deployment set `DB_SSLMODE=verify-full` and set `DB_SSLROOTCERT` to the readable CA certificate when needed.

The database table `public.agent_health_events` uses a unique event UUID and indexed observation time, server identity and domain. It stores CPU, GPU, RAM, PSU, storage, network and availability observations plus rule decisions and notification outcomes. Complete readings and availability reasons are retained in JSONB. Combined monitoring uses a shared background writer. Rotating JSONL remains available independently of the database, and the agent does not send simulation events to PostgreSQL.

```bash
python3 main.py --check-database --no-telegram
python3 main.py --replay-database logs --no-telegram
```

The first command checks login without writing events. The second imports existing real logs and can be rerun without duplicating event UUIDs. If the database role cannot create tables and indexes, apply [schema.sql](database/schema.sql) using an authorized database account and set `DB_AUTO_CREATE=false`. The writer role needs INSERT access, schema access, and permission to create temporary tables. Set retention and backups in PostgreSQL according to your deployment. JSONL rotation continues to use its configured local limits. Database failures or a full queue leave a copy in JSONL for replay while that file is retained. [PostgreSQL psql documentation](https://www.postgresql.org/docs/current/app-psql.html)

## Testing, troubleshooting and limits

See [TESTING.md](docs/TESTING.md) for actual passive hardware results, automated checks and optional supervised load testing.

- If a VM or container hides a sensor, inspect `supporting_observations.unavailable` and check the corresponding interface as the service user. Only explicitly required metrics drive data availability state.
- If rate metrics are null after startup, check the next observation. Repeated counter regressions, changing topology and delayed ticks can prevent usable differences.
- If Telegram fails, inspect `notifications.jsonl` for rate limits or HTTP status. Verify the destination, bot access and HTTPS connectivity. Keep credentials private.
- If a second instance fails to start, check whether another process holds the chosen log directory.
- Guest or container metrics describe the kernel interfaces exposed to the process. Host CPU metrics and a restricted process list can coexist. CPU frequency can reflect the kernel's reported policy or instantaneous reading.
- EDAC checks cover only accessible kernel counters. They are not a substitute for BMC records, machine-check diagnostics or hardware-specific telemetry.
- Sustained findings are threshold observations, not failure predictions. Intervals between samples are unobserved, and an abrupt restart resets incident timers, delivery cooldowns and recovery progress.
- If the `transitions` package is unavailable, the same explicit state graph runs through the built-in FSM backend. The startup event records the selected backend.

Future collectors can extend the observation contract for application health and authenticated network-device telemetry. Each domain can use its own rules, FSM and verification interval.

## System diagrams

### 1. Overall system architecture

```mermaid
flowchart LR
    Linux["Ubuntu CPU and kernel interfaces"] --> Agent["CPU health agent"]
    Config["YAML rules and environment settings"] --> Agent
    Agent --> Logs["Rotating local JSON Lines"]
    Agent --> Console["Live terminal or journal"]
    Agent --> Telegram["Optional Telegram Bot API"]
    Telegram --> Operator["Server operator"]
    Logs --> Operator
```

## 2. Agentic architecture

```mermaid
flowchart TD
    Orchestrator --> Perception --> Analysis --> Reasoning --> Decision
    Analysis <--> Memory["Observation deque"]
    Decision <--> Verification
    Decision --> Planning["Maintenance planning"]
    Planning --> Notification
    Orchestrator --> History["Structured events"]
    Notification --> History
```

Collectors are independent of rules and notifications. Analysis produces a named metric mapping. The reasoning layer evaluates that mapping and keeps rule duration and latch state. The decision layer ranks active rules and delegates stability checks to the verifier. The asynchronous notification worker owns HTTP requests and can retry without blocking sampling.

## 4. FSM state transitions

```mermaid
stateDiagram-v2
    [*] --> INITIALIZING
    INITIALIZING --> HEALTHY
    INITIALIZING --> WARNING
    INITIALIZING --> CRITICAL
    INITIALIZING --> UNKNOWN
    HEALTHY --> WARNING
    HEALTHY --> CRITICAL
    HEALTHY --> UNKNOWN
    WARNING --> CRITICAL
    WARNING --> UNKNOWN
    WARNING --> RECOVERY
    CRITICAL --> WARNING
    CRITICAL --> UNKNOWN
    CRITICAL --> RECOVERY
    UNKNOWN --> WARNING
    UNKNOWN --> CRITICAL
    UNKNOWN --> RECOVERY
    RECOVERY --> WARNING
    RECOVERY --> CRITICAL
    RECOVERY --> UNKNOWN
    RECOVERY --> HEALTHY
```

State retention is implicit. Missing data preserves an active critical rule until valid clear evidence is available. During recovery, missing required metrics or missing inputs from a previously activated rule suspend verification and reset its timer.

## 5. System execution workflow

```mermaid
flowchart TD
    Wait["Wait for next sample"] --> Collect["Collect hardware data"]
    Collect --> Validate["Validate observation and availability"]
    Validate --> Analyze["Update historical analysis"]
    Analyze --> Evaluate["Evaluate rules"]
    Evaluate --> Decide["Rank severity and verify stability"]
    Decide --> Plan["Plan maintenance on activation"]
    Plan --> Record["Record observations, decisions and recovery"]
    Record --> Notify["Queue eligible notifications"]
    Notify --> Wait
    Collect -->|Collection failure| Missing["Log error and evaluate missing data"]
    Missing --> Validate
```

## 6. Telegram notification workflow

```mermaid
flowchart TD
    Event["Alert event"] --> Enabled{"Real mode and delivery enabled?"}
    Enabled -->|No| Local["Log simulation or disabled delivery"]
    Enabled -->|Yes| Cooldown{"Cooldown elapsed?"}
    Cooldown -->|No| Suppress["Log suppression"]
    Cooldown -->|Yes| Queue["Enqueue without blocking"]
    Queue -->|Full| Drop["Log queue overflow"]
    Queue --> Worker["HTTPX delivery worker"]
    Worker --> Result{"Telegram accepted the alert?"}
    Result -->|Yes| Delivered["Log delivery"]
    Result -->|Transient failure with attempts left| Backoff["Wait for backoff or retry_after"]
    Backoff --> Worker
    Result -->|Permanent failure or attempts exhausted| Failed["Log failure"]
```

## 7. Proactive maintenance feedback loop

```mermaid
flowchart LR
    Observe["Observe CPU behavior"] --> Detect["Detect sustained anomaly"]
    Detect --> Recommend["Record evidence and recommended action"]
    Recommend --> Operator["Operator investigates and decides on maintenance"]
    Operator --> Verify["Agent continues sampling and verifies stability"]
    Verify --> Observe
```

### 3. Rule-based reasoning engine

```mermaid
flowchart LR
    YAML["Validated YAML condition tree"] --> Evaluate["Compare named metrics"]
    Metrics["Current values and availability"] --> Evaluate
    Evaluate --> Combine["Combine true, false and unknown"]
    Combine --> Timer["Track uninterrupted match duration"]
    Combine --> Clear["Check explicit clear conditions"]
    Timer --> Active["Update active rules"]
    Clear --> Active
    Active --> Priority["Rank by severity, priority and ID"]
```

## Official references

- [Python logging handlers](https://docs.python.org/3/library/logging.handlers.html)
- [psutil API documentation](https://psutil.readthedocs.io/stable/index.html)
- [Linux hwmon sysfs interface](https://docs.kernel.org/hwmon/sysfs-interface.html)
- [Linux EDAC documentation](https://docs.kernel.org/driver-api/edac.html)
- [transitions documentation](https://github.com/pytransitions/transitions)
- [PyYAML documentation](https://pyyaml.org/wiki/PyYAMLDocumentation)
- [Telegram Bot API](https://core.telegram.org/bots/api)
- [systemd service units](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)

## Fleet dashboard

The private Flask fleet dashboard uses the same PostgreSQL event store as the agents and runs under the threaded Waitress WSGI server. It shows server availability, rule health, CPU, RAM, network, graphics visibility, and recent incidents. Admins can rename servers by persistent ID. Executives can sign in with the read-only viewer account. A short shared cache reduces repeated PostgreSQL queries while the dashboard refreshes. The [dashboard deployment guide](docs/DASHBOARD_DEPLOYMENT.md) covers the database VM, dashboard VM, per-VM agents, and independent observer.
