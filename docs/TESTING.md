# Testing and validation

## Automated tests

Run from the project directory:

```bash
python3 -m pytest -q
python3 main.py --mode simulation
python3 main.py --samples 4 --no-telegram
```

On 2026-11-26, all 17 Pytest cases passed under Python 3.14.4. They cover typed condition validation, rule duration and hysteresis, gaps, counter resets, state precedence, missing data and stable recovery, log rotation and history restoration, Telegram formatting and rate-limit handling through an in-process HTTPX mock, cooldown, and the simulation CLI. Shell syntax and Python compilation checks passed.

The simulation wrote 123 observations and visited:

```text
INITIALIZING → HEALTHY → UNKNOWN → RECOVERY → HEALTHY → WARNING
→ RECOVERY → WARNING → CRITICAL → RECOVERY → HEALTHY
```

It generated eight incident activations, two verified recoveries, and ten simulated notification events, including early thermal risk. Both recovery verifications recorded 120 seconds of stability. The simulation used its own logs and made zero Telegram requests.

## Actual passive Linux test

Ubuntu 26.04.1 LTS on `cloudstack-mgmt` exposed an Intel Core i7-7700K, four physical cores and eight logical CPUs. The environment reported `container-other`. The four observations below were collected at the default five-second interval.

| UTC time on 2026-11-26 | CPU utilization | Hottest CPU reading | State |
| --- | ---: | ---: | --- |
| 09:13:11 | 6.1% | 57.0 °C | HEALTHY |
| 09:13:16 | 7.1% | 68.0 °C | HEALTHY |
| 09:13:21 | 12.9% | 51.0 °C | HEALTHY |
| 09:13:26 | 24.2% | 53.0 °C | HEALTHY |

The final reading included 3,113.6 MHz current frequency, 800 MHz minimum, 4,500 MHz maximum, load averages of 1.140, 1.352 and 0.959, about 16,726 context switches per second and 8,983 interrupts per second. The kernel exposed all eight logical CPU percentages, the Intel package and four per-core hwmon channels, the `x86_pkg_temp` thermal zone and thermal throttling counters. Corrected and uncorrected EDAC counters were null with the reason `no readable kernel counter`.

One terminal line:

```text
2026-11-26T09:13:26.498102+00:00 cloudstack-mgmt HEALTHY      CPU=24.2% temp=53.0°C load/core=0.1 rules=—
```

The Python environment already supplied psutil 7.1.0, PyYAML 6.0.3, Pydantic 2.14.1, HTTPX 0.28.1, python-dotenv 1.2.4 and Pytest 9.1.1. Package downloads could not resolve PyPI or the Ubuntu archive. The `transitions` package and lm-sensors binary were unavailable. The live and simulation runs used the built-in state graph and Linux hwmon readings. No system service was installed or started. The systemd verifier exited with permission errors for its credential sockets in this environment. Service deployment remains unverified. No stress load or live Telegram notification was sent.

## Optional supervised load test

Use a dedicated test host or VM and get authorization for the CPU load first. Confirm cooling and observe the real agent in one terminal. On a suitable Ubuntu target, install stress-ng and run a bounded test in a second terminal:

```bash
sudo apt install stress-ng
stress-ng --cpu 1 --cpu-load 50 --timeout 20s --metrics-brief
```

This is sufficient to check that the agent responds to a modest load change. The default overload rule requires a longer and broader load. Use simulation to verify that rule and the thermal warning paths. Stop the load with Ctrl+C if the readings or workload require it. Monitor the logs through recovery.
