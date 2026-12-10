import json
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agents.notification import NotificationAgent
from collectors import storage as smart
from models import Settings
from rules.schema import load_rules
from storage import CHANNELS, DriveMonitor, DriveTarget, StorageConfig, validate_rules
from utils.logger import EventLogs

ROOT = Path(__file__).resolve().parents[1]
DISK = DriveTarget(name="disk-a", device="/dev/disk/by-id/ata-test")


def ata(passed=True, reallocated=0, pending=0, offline=0, serial="test-disk"):
    return {
        "device": {"protocol": "ATA"},
        "serial_number": serial,
        "smart_status": {"passed": passed},
        "temperature": {"current": 36},
        "ata_smart_attributes": {"table": [
            {"id": index, "name": name, "raw": {"value": value}}
            for index, name, value in [
                (5, "Reallocated_Sector_Ct", reallocated),
                (197, "Current_Pending_Sector", pending),
                (198, "Offline_Uncorrectable", offline),
            ]
        ]},
    }


def nvme(warning=0, used=4, errors=0, spare=100):
    return {"device": {"protocol": "NVMe"}, "nvme_smart_health_information_log": {
        "critical_warning": warning, "percentage_used": used, "media_errors": errors,
        "available_spare": spare, "available_spare_threshold": 10, "temperature": 32,
    }}


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def monitor(tmp_path):
    settings = Settings(server_id="test", server_name="Test VM", monitor_interval_seconds=60)
    knowledge = load_rules(ROOT / "config/storage_rules.yaml")
    validate_rules(knowledge)
    logs = EventLogs(tmp_path, settings, channels=CHANNELS)
    try:
        yield DriveMonitor(DISK, knowledge, settings, logs, NotificationAgent(settings, logs, simulate=True))
    finally:
        logs.close()


def test_read_only_smartctl_command(monkeypatch):
    monkeypatch.setattr(smart.shutil, "which", lambda _: "/usr/sbin/smartctl")
    monkeypatch.setattr(smart.Path, "stat", lambda _: type("Info", (), {"st_mode": stat.S_IFBLK})())

    def mock_run(command, **kwargs):
        assert command == ["/usr/sbin/smartctl", "--json", "--health", "--attributes", DISK.device]
        assert kwargs["timeout"] == 3
        return subprocess.CompletedProcess(command, 8, json.dumps(ata(passed=False)).encode())

    monkeypatch.setattr(smart.subprocess, "run", mock_run)
    assert smart.collect(DISK, 3).metrics["smart_passed"] == 0


@pytest.mark.parametrize("status, value", [(0, 1), (2, None), (4, None), (8, 0), (16, 0), (64, 1), (-9, None)])
def test_smartctl_exit_status_is_bitmask(status, value):
    assert smart.parse_smart(ata(), status).metrics["smart_passed"] == value


def test_unknown_vendor_ata_attribute_is_not_mistaken_for_sectors():
    payload = ata()
    payload["ata_smart_attributes"]["table"][1]["name"] = "Vendor_Specific"
    reading = smart.parse_smart(payload, 0)
    assert reading.metrics["pending_sectors"] is None
    assert "pending_sectors" in reading.unavailable


def test_ata_warning_critical_and_verified_recovery(monitor):
    stamp = datetime.now(timezone.utc)
    assert monitor.observe(smart.parse_smart(ata(), 0), 0, stamp) == "HEALTHY"
    assert monitor.observe(smart.parse_smart(ata(pending=1), 0), 60, stamp) == "WARNING"
    assert monitor.observe(smart.parse_smart(ata(pending=1, offline=2), 0), 120, stamp) == "CRITICAL"
    assert monitor.observe(smart.parse_smart(ata(pending=1), 0), 180, stamp) == "WARNING"
    assert monitor.observe(smart.parse_smart(ata(), 0), 240, stamp) == "RECOVERY"
    assert monitor.observe(smart.DriveReading().explain_missing("offline"), 300, stamp) == "RECOVERY"
    for now, expected in [(360, "RECOVERY"), (420, "RECOVERY"), (480, "HEALTHY")]:
        assert monitor.observe(smart.parse_smart(ata(), 0), now, stamp) == expected
    notices = records(monitor.logs.path("notifications"))
    assert [row["severity"] for row in notices] == [None, "WARNING", "CRITICAL", "WARNING", None]
    assert "SMART: PASS" in notices[0]["result"]["message"]
    assert "Temperature: 36°C" in notices[0]["result"]["message"]
    assert all("Drive: disk-a" in row["result"]["message"] for row in notices)
    assert "STORAGE HEALTH CRITICAL" in notices[2]["result"]["message"]
    assert "Rule: DISK-002" in notices[2]["result"]["message"]
    assert "STORAGE RECOVERY VERIFIED" in notices[-1]["result"]["message"]


def test_nvme_wear_spare_and_critical_health(monitor):
    stamp = datetime.now(timezone.utc)
    reading = smart.parse_smart(nvme(used=91, errors=2), 0)
    assert monitor.observe(reading, 0, stamp) == "WARNING"
    reading = smart.parse_smart(nvme(warning=1, used=91, errors=2, spare=8), 8)
    assert reading.metrics["nvme_spare_below_threshold"] == 1
    assert monitor.observe(reading, 60, stamp) == "CRITICAL"
    assert [row["severity"] for row in records(monitor.logs.path("notifications"))] == [
        "WARNING", "WARNING", "CRITICAL", "CRITICAL",
    ]


def test_missing_telemetry_alert_and_replacement(monitor):
    stamp = datetime.now(timezone.utc)
    unavailable = smart.DriveReading().explain_missing("Permission denied")
    for now in (0, 60):
        assert monitor.observe(unavailable, now, stamp) == "INITIALIZING"
    assert monitor.observe(unavailable, 120, stamp) == "UNKNOWN"
    assert monitor.observe(smart.parse_smart(ata(passed=False), 8), 180, stamp) == "CRITICAL"
    assert monitor.observe(unavailable, 240, stamp) == "CRITICAL"
    assert monitor.observe(smart.parse_smart(ata(serial="new"), 0), 300, stamp) == "HEALTHY"
    incidents = records(monitor.logs.path("storage_incidents"))
    assert [row["event_type"] for row in incidents] == [
        "storage_data_unavailable", "storage_incident_opened", "storage_drive_replaced",
    ]
    assert "Permission denied" in records(monitor.logs.path("notifications"))[0]["result"]["message"]


def test_each_drive_has_independent_state(monitor):
    other = DriveMonitor(DriveTarget(name="disk-b", device="/dev/sdz"), monitor.knowledge,
                         monitor.settings, monitor.logs, monitor.notifier)
    stamp = datetime.now(timezone.utc)
    assert monitor.observe(smart.parse_smart(ata(passed=False), 8), 0, stamp) == "CRITICAL"
    assert other.observe(smart.parse_smart(ata(), 0), 0, stamp) == "HEALTHY"


def test_validate_config_paths_and_rule_namespace():
    with pytest.raises(ValueError):
        DriveTarget(name="escape", device="/dev/../tmp/not-a-drive")
    with pytest.raises(ValueError):
        StorageConfig(targets=[DISK, DISK])
    with pytest.raises(ValueError):
        validate_rules(load_rules(ROOT / "config/rules.yaml"))


def test_main_prints_cpu_and_storage(tmp_path):
    import os
    import sys

    inventory = tmp_path / "targets.yaml"
    inventory.write_text("targets: [{name: test-ssd, device: /dev/test-drive-absent, media: SSD}]\n")
    command = [sys.executable, str(ROOT / "main.py"), "--storage", "--storage-targets", str(inventory),
               "--no-telegram", "--no-database", "--samples", "1", "--logs-dir", str(tmp_path / "logs")]
    result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=10,
                            env={**os.environ, "MONITOR_INTERVAL_SECONDS": "0.2"})
    assert "CPU=" in result.stdout
    assert "STORAGE SSD test-ssd" in result.stdout
    assert "SMART=unavailable" in result.stdout
    assert (tmp_path / "logs/storage/storage_metrics.jsonl").exists()


def test_startup_unavailable_then_first_valid_snapshot(monitor):
    stamp = datetime.now(timezone.utc)
    unavailable = smart.DriveReading().explain_missing("No device access")
    monitor.observe(unavailable, 0, stamp)
    monitor.observe(unavailable, 60, stamp)
    monitor.observe(smart.parse_smart(ata(), 0), 120, stamp)
    monitor.observe(smart.parse_smart(ata(), 0), 180, stamp)
    messages = [row["result"]["message"] for row in records(monitor.logs.path("notifications"))]
    assert len(messages) == 2
    assert "STORAGE MONITOR STARTED" in messages[0]
    assert "SMART: unavailable" in messages[0] and "No device access" in messages[0]
    assert "STORAGE FIRST VALID READING" in messages[1] and "SMART: PASS" in messages[1]


def test_permission_error_explains_host_prerequisite():
    reading = smart.parse_smart({"smartctl": {"messages": [
        {"severity": "error", "string": "Smartctl open device failed: Permission denied"},
    ]}}, 2)
    assert reading.metrics["smart_passed"] is None
    assert "installed storage service" in reading.unavailable["smart_passed"]


@pytest.mark.parametrize("passed, expected", [(True, 0), (False, 0), (None, 3)])
def test_probe_distinguishes_access_from_drive_health(monkeypatch, capsys, passed, expected):
    import storage

    reading = smart.DriveReading().explain_missing("Permission denied") if passed is None else (
        smart.parse_smart(ata(passed=passed), 0 if passed else 8))
    monkeypatch.setattr(storage, "collect", lambda *_: reading)
    assert storage.probe_drives(StorageConfig(targets=[DISK])) == expected
    stdout = capsys.readouterr().out
    assert f"SMART={ {True: 'PASS', False: 'FAIL', None: 'unavailable'}[passed]}" in stdout


def test_combined_startup_uses_first_cpu_and_storage_readings(tmp_path):
    from concurrent.futures import Future

    from models import Observation
    from orchestrator import Orchestrator

    settings = Settings(server_id="test", server_name="Test VM")
    logs = EventLogs(tmp_path, settings)
    snapshot = Future()
    cpu = Orchestrator(settings, load_rules(ROOT / "config/rules.yaml"), logs, simulate=True,
                       storage_snapshot=snapshot)
    reading = Observation(timestamp=datetime.now(timezone.utc),
                          metrics={"utilization_pct": 2.9, "temperature_c": 55, "normalized_load": 0.1})
    try:
        cpu.tick(reading, 0)
        assert not logs.path("notifications").exists()
        snapshot.set_result([
            {"name": "sda", "media": "SSD", "state": "HEALTHY", "smart": "PASS",
             "temperature": "36°C", "reason": None},
            {"name": "sdb", "media": "SSD", "state": "INITIALIZING", "smart": "unavailable",
             "temperature": "unavailable", "reason": "Permission denied"},
        ])
        cpu.tick(reading, 5)
        cpu.tick(reading, 10)
        notices = records(logs.path("notifications"))
        assert len(notices) == 1
        message = notices[0]["result"]["message"]
        assert "CPU Utilization: 2.9%" in message
        assert "<b>SSD / HDD</b>" in message
        assert "🟢 <b>HEALTHY</b> · sda (SSD)\nSMART: PASS · Temp: 36°C" in message
        assert "⚪ <b>UNKNOWN</b> · sdb (SSD)" in message and "Permission denied" in message
    finally:
        logs.close()


def test_local_sudo_is_limited_to_read_only_smartctl(monkeypatch):
    monkeypatch.setattr(smart.Path, "is_file", lambda _: True)
    monkeypatch.setattr(smart.Path, "stat", lambda _: type("Info", (), {"st_mode": stat.S_IFBLK})())

    def mock_run(command, **kwargs):
        assert command == ["/usr/bin/sudo", "-n", "--", "/usr/sbin/smartctl", "--json",
                           "--health", "--attributes", DISK.device]
        return subprocess.CompletedProcess(command, 0, json.dumps(ata()).encode())

    monkeypatch.setattr(smart.subprocess, "run", mock_run)
    assert smart.collect(DISK, 3, use_sudo=True).metrics["smart_passed"] == 1
