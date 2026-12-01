import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from agents.notification import NotificationAgent
from collectors import components as hw
from components import CHANNELS, ComponentMonitor, load_component_rules
from models import Observation, Settings
from utils.logger import EventLogs

ROOT = Path(__file__).resolve().parents[1]


def files(root, values):
    for name, value in values.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(value))


def test_gpu_and_psu_sysfs_collectors(tmp_path):
    gpu = tmp_path / "class/drm/card0/device"
    files(gpu, {"gpu_busy_percent": 42, "mem_info_vram_used": 512, "mem_info_vram_total": 1024,
                "hwmon/hwmon0/temp1_input": 72000, "hwmon/hwmon0/temp2_input": 81000})
    psu = tmp_path / "class/hwmon/hwmon2"
    files(psu, {"name": "test-pmbus", "in1_crit_alarm": 1, "fan1_alarm": 0,
                "temp1_input": 54000, "power1_input": 125_000_000})
    assert [item.domain for item in hw.discover(tmp_path)] == ["RAM", "GPU"]
    _, card, supply = hw.discover(tmp_path, ("test-pmbus",))
    collector = hw.ComponentCollector()
    assert collector.read(card)[0] == {
        "gpu_temperature_c": 81.0, "gpu_utilization_pct": 42, "vram_used_pct": 50.0, "telemetry": 1,
    }
    assert collector.read(supply)[0] == {
        "critical_alarm": 1, "warning_alarm": 0, "psu_temperature_c": 54.0,
        "psu_power_w": 125.0, "telemetry": 1,
    }


def test_gpu_without_driver_fields_is_unknown(tmp_path):
    collector = hw.ComponentCollector()
    values, reasons = collector.read(hw.Resource("GPU", "card0", tmp_path))
    assert all(value is None for value in values.values())
    assert set(values) == set(reasons)


def test_ram_warning_critical_and_recovery(tmp_path):
    settings = Settings(server_id="fixture", monitor_interval_seconds=5)
    rules = load_component_rules(ROOT / "config/component_rules.yaml")
    logs = EventLogs(tmp_path, settings, channels=CHANNELS)
    monitor = ComponentMonitor(hw.Resource("RAM", "system-memory"), rules["RAM"], settings, logs,
                               NotificationAgent(settings, logs, simulate=True))
    stamp = datetime.now(timezone.utc)

    def tick(seconds, available):
        return monitor.observe(Observation(timestamp=stamp, metrics={"memory_available_pct": available}), seconds)

    try:
        for seconds in range(0, 65, 5):
            state = tick(seconds, 14)
        assert state == "WARNING"
        for seconds in range(65, 100, 5):
            state = tick(seconds, 4)
        assert state == "CRITICAL"
        for seconds in range(100, 225, 5):
            state = tick(seconds, 30)
        assert state == "HEALTHY"
        notices = [json.loads(line) for line in logs.path("notifications").read_text().splitlines()]
        assert [row["severity"] for row in notices] == ["WARNING", "CRITICAL", None]
        assert "RAM HEALTH CRITICAL" in notices[1]["result"]["message"]
    finally:
        logs.close()


def test_combined_cli_logs_components(tmp_path):
    result = subprocess.run(
        [sys.executable, str(ROOT / "main.py"), "--components", "--samples", "1", "--no-telegram", "--no-database",
         "--logs-dir", str(tmp_path)],
        env={**os.environ, "MONITOR_INTERVAL_SECONDS": "0.25"},
        capture_output=True, text=True, timeout=10, check=True,
    )
    assert "RAM system-memory" in result.stdout
    assert "CPU=" in result.stdout
    startup = json.loads((tmp_path / "notifications.jsonl").read_text().splitlines()[0])
    assert startup["result"]["delivery"] == "disabled"
    components = startup["supporting_observations"]["components"]
    assert {item["domain"] for item in components} == {"RAM", "GPU", "PSU"}
    assert (tmp_path / "components/component_metrics.jsonl").exists()


def test_distinct_gpu_and_psu_critical_alerts(tmp_path):
    settings = Settings(server_id="fixture", monitor_interval_seconds=5)
    rules = load_component_rules(ROOT / "config/component_rules.yaml")
    logs = EventLogs(tmp_path, settings, channels=CHANNELS)
    notice = NotificationAgent(settings, logs, simulate=True)
    gpu = ComponentMonitor(hw.Resource("GPU", "card0"), rules["GPU"], settings, logs, notice)
    psu = ComponentMonitor(hw.Resource("PSU", "supply-1"), rules["PSU"], settings, logs, notice)
    stamp = datetime.now(timezone.utc)
    try:
        for seconds in (0, 5, 10, 15):
            result = gpu.observe(Observation(timestamp=stamp, metrics={"telemetry": 1,
                                                                      "gpu_temperature_c": 92}), seconds)
        assert result == "CRITICAL"
        assert psu.observe(Observation(timestamp=stamp, metrics={"telemetry": 1, "critical_alarm": 1}),
                           15) == "CRITICAL"
        alerts = [json.loads(line) for line in logs.path("notifications").read_text().splitlines()]
        assert [row["severity"] for row in alerts] == ["CRITICAL", "CRITICAL"]
        assert "GPU HEALTH CRITICAL" in alerts[0]["result"]["message"]
        assert "PSU HEALTH CRITICAL" in alerts[1]["result"]["message"]
    finally:
        logs.close()


def test_psu_temperature_alone_does_not_establish_health(tmp_path):
    files(tmp_path, {"temp1_input": 42000, "power1_input": 125_000_000})
    values, reasons = hw.ComponentCollector().read(hw.Resource("PSU", "fixture", tmp_path))
    assert values["psu_temperature_c"] == 42.0
    assert values["psu_power_w"] == 125.0
    assert values["telemetry"] is None
    assert "alarm" in reasons["telemetry"]


def test_missing_psu_alarm_preserves_unknown_even_with_other_zero_flags(tmp_path):
    files(tmp_path, {"in1_crit_alarm": 0, "in2_crit_alarm": 0, "fan1_alarm": 0})
    monitor = hw.ComponentCollector()
    resource = hw.Resource("PSU", "fixture", tmp_path)
    assert monitor.read(resource)[0]["telemetry"] == 1
    (tmp_path / "in1_crit_alarm").unlink()
    values, _ = monitor.read(resource)
    assert values["critical_alarm"] is None
    assert values["telemetry"] is None
    files(tmp_path, {"in2_crit_alarm": 1})
    assert monitor.read(resource)[0]["critical_alarm"] == 1


def test_required_psu_unavailable_alert_is_distinct_from_fault(tmp_path):
    settings = Settings(server_id="fixture", monitor_interval_seconds=5, psu_required=True)
    rules = load_component_rules(ROOT / "config/component_rules.yaml")
    logs = EventLogs(tmp_path, settings, channels=CHANNELS)
    resource = hw.Resource("PSU", "hardware")
    values, reasons = hw.ComponentCollector().read(resource)
    stamp = datetime.now(timezone.utc)
    monitor = ComponentMonitor(resource, rules["PSU"], settings, logs,
                               NotificationAgent(settings, logs, simulate=True))
    try:
        for seconds in (0, 5, 10, 15):
            state = monitor.observe(Observation(timestamp=stamp, metrics=values, unavailable=reasons), seconds)
        assert state == "UNKNOWN"
        notices = [json.loads(line) for line in logs.path("notifications").read_text().splitlines()]
        assert len(notices) == 1
        assert notices[0]["severity"] == "UNKNOWN"
        assert "PSU HEALTH DATA UNAVAILABLE" in notices[0]["result"]["message"]
    finally:
        logs.close()


def test_ipmi_recognizes_explicit_health_and_preserves_missing_slots():
    from collectors.psu_ipmi import parse_sensors

    baseline = set()
    good = "PS1 Status | 50h | ok | 10.1 | Presence detected"
    other = "PS2 Status | 51h | ok | 10.2 | Presence detected"
    assert parse_sensors(good + "\n" + other, baseline) == {
        "critical_alarm": 0, "warning_alarm": 0, "telemetry": 1,
    }
    assert parse_sensors(good, baseline)["telemetry"] is None
    bad = other + ", Failure detected"
    values = parse_sensors(bad, baseline)
    assert values["critical_alarm"] == 1
    assert values["telemetry"] is None
    assert parse_sensors(good + "\n" + other + ", Predictive failure", baseline)["warning_alarm"] == 1
    assert parse_sensors(other + ", AC lost or out-of-range", baseline)["critical_alarm"] == 1
    assert parse_sensors(other + ", AC out-of-range, but present", baseline)["warning_alarm"] == 1


def test_ipmi_unrecognized_or_no_reading_is_not_healthy():
    from collectors.psu_ipmi import parse_sensors

    for row in ("PS1 | 50h | ok | 10.1 |", "PS1 | 50h | ns | 10.1 | Presence detected",
                "PS1 | 50h | ok | 10.1 | Presence detected, vendor status unknown"):
        assert parse_sensors(row, set())["telemetry"] is None


def test_local_ipmi_is_read_only(monkeypatch):
    from collectors import psu_ipmi

    monkeypatch.setattr(psu_ipmi, "available", lambda: True)
    monkeypatch.setattr(psu_ipmi.shutil, "which", lambda _: "/usr/bin/ipmitool")

    def mock_run(command, **kwargs):
        assert command == ["/usr/bin/ipmitool", "-I", "open", "sdr", "type", "Power Supply"]
        return subprocess.CompletedProcess(command, 0, "PS1 | 50h | ok | 10.1 | Presence detected")

    monkeypatch.setattr(psu_ipmi.subprocess, "run", mock_run)
    assert psu_ipmi.LocalPowerSupplies().read()[0]["telemetry"] == 1
