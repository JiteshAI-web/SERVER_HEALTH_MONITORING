import csv
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from collectors import network as collector
from models import Settings
from network import NetworkConfig, Target
from utils import database
from utils.logger import EventLogs

ROOT = Path(__file__).resolve().parents[1]


def test_default_route_decoding(tmp_path):
    directory = tmp_path / "net"
    directory.mkdir()
    (directory / "route").write_text(
        "Iface Destination Gateway Flags RefCnt Use Metric Mask\neth0 00000000 0101A8C0 0003 0 0 100 00000000\n")
    assert collector.read_default_routes(tmp_path) == [
        {"interface": "eth0", "gateway": "192.168.1.1", "family": 4},
    ]


def test_dhcp_lease_source(tmp_path, monkeypatch):
    sys_path = tmp_path / "sys/class/net/eth0"
    sys_path.mkdir(parents=True)
    (sys_path / "ifindex").write_text("2")
    runtime = tmp_path / "run/systemd/netif/leases"
    runtime.mkdir(parents=True)
    (runtime / "2").write_text("ADDRESS=192.0.2.21\nSERVER_ADDRESS=192.0.2.2\n")
    result, details = collector.dhcp_lease("eth0", tmp_path / "sys", tmp_path / "run")
    assert result == 1 and details["server_identifier"] == "192.0.2.2"


@pytest.mark.parametrize("address,method,port", [("224.0.0.3", "icmp", None),
                                                  ("192.0.2.1", "tcp", None),
                                                  ("192.0.2.1", "icmp", 80)])
def test_explicit_target_validation(address, method, port):
    with pytest.raises(ValueError):
        Target(name="router", role="router", address=address, method=method, port=port)
    with pytest.raises(ValueError):
        NetworkConfig(interfaces=["../escape"])


def test_nft_read_only_inspection(monkeypatch):
    def response(argv):
        assert argv == ["nft", "-j", "list", "ruleset"]
        return subprocess.CompletedProcess(argv, 0, '{"nftables":[{"chain":{"family":"inet",'
                                                  '"type":"filter","hook":"input"}}]}')
    monkeypatch.setattr(collector, "command", response)
    assert collector.firewall_input_hook() == 1
    monkeypatch.setattr(collector, "command", lambda _: None)
    assert collector.firewall_input_hook() is None


def test_combined_cli_sends_separate_reports_without_external_calls(tmp_path):
    cfg = tmp_path / "network.yaml"
    cfg.write_text("internet_targets: []\n")
    out = subprocess.run([sys.executable, str(ROOT / "main.py"), "--network", "--samples", "1",
                          "--network-config", str(cfg), "--no-telegram", "--no-database",
                          "--logs-dir", str(tmp_path / "logs")],
                         env={**os.environ, "MONITOR_INTERVAL_SECONDS": "0.25"},
                         capture_output=True, text=True, check=True, timeout=10)
    assert "NETWORK host" in out.stdout and "CPU=" in out.stdout
    cpu_report = json.loads((tmp_path / "logs/notifications.jsonl").read_text().splitlines()[0])
    net_report = json.loads((tmp_path / "logs/network/notifications.jsonl").read_text().splitlines()[0])
    assert cpu_report["result"]["alert_key"] == "startup"
    assert "network" not in cpu_report["supporting_observations"]
    assert net_report["result"]["alert_key"] == "network:startup"
    assert net_report["supporting_observations"]["network"][0]["domain"] == "NET"


def db_event():
    return {"event_id": str(uuid4()), "timestamp": "2026-11-30T00:00:00+00:00", "server_id": "test",
            "server_name": 'VM ,"α"', "server_group": "dev", "severity": None, "event_type": "metric",
            "supporting_observations": {"domain": "GPU", "resource": "card0", "temperature": 55},
            "result": {"valid": True}}


def test_postgresql_payload_preserves_nested_data():
    event = db_event()
    payload = database.copy_payload([("component_metrics", event)])
    data = payload.removeprefix(database.INSERT).removesuffix(database.FINISH)
    row = next(csv.reader(io.StringIO(data)))
    assert row[2:8] == ["test", 'VM ,"α"', "dev", "GPU", "card0", "component_metrics"]
    assert json.loads(row[10]) == event["supporting_observations"]
    assert "ON CONFLICT (event_id) DO NOTHING" in payload


def test_database_writer_and_jsonl_remain_independent(tmp_path, monkeypatch):
    payloads = []

    def record(cfg, binary, sql):
        payloads.append(sql)
        return True

    monkeypatch.setattr(database, "run_psql", record)
    cfg = Settings(db_enabled=True, db_host="db.example", db_name="health", db_user="writer",
                   server_id="one", server_name="vm")
    logs = EventLogs(tmp_path, cfg)
    event = logs.emit("cpu_metrics", "cpu_observation", {"temperature": 54})
    logs.close()
    assert payloads[0] == database.SCHEMA
    assert event["event_id"] in payloads[1]
    assert json.loads(logs.path("cpu_metrics").read_text()) == event


def test_existing_logs_can_be_replayed_idempotently(tmp_path, monkeypatch):
    event = db_event()
    (tmp_path / "component_metrics.jsonl").write_text(json.dumps(event) + "\ninvalid\n")
    payloads = []
    monkeypatch.setattr(database, "run_psql", lambda _, __, sql: payloads.append(sql) or True)
    assert database.replay_directory(Settings(), tmp_path) == (1, 1)
    assert event["event_id"] in payloads[-1] and "ON CONFLICT" in payloads[-1]


def test_endpoint_warning_critical_recovery(tmp_path):
    from datetime import datetime, timezone

    from agents.notification import NotificationAgent
    from agents.resource_monitor import ResourceMonitor
    from collectors.components import Resource
    from models import Observation
    from network import CHANNELS, load_config

    _, rules = load_config(ROOT / "config/network.yaml", ROOT / "config/network_rules.yaml")
    cfg = Settings(server_id="test", monitor_interval_seconds=5)
    logs = EventLogs(tmp_path, cfg, channels=CHANNELS)
    monitor = ResourceMonitor(Resource("NET", "router primary"), rules, cfg, logs,
                              NotificationAgent(cfg, logs, simulate=True), prefix="network")
    stamp = datetime.now(timezone.utc)

    def tick(now, reachable):
        return monitor.observe(Observation(timestamp=stamp, metrics={"telemetry": 1,
                                                                      "network_reachable": reachable}), now)

    try:
        assert tick(0, 1) == "HEALTHY"
        for second in range(5, 30, 5):
            state = tick(second, 0)
        assert state == "WARNING"
        for second in range(30, 50, 5):
            state = tick(second, 0)
        assert state == "CRITICAL"
        for second in range(50, 85, 5):
            state = tick(second, 1)
        assert state == "HEALTHY"
        alerts = [json.loads(line) for line in logs.path("notifications").read_text().splitlines()]
        assert [row["severity"] for row in alerts] == ["WARNING", "CRITICAL", None]
        assert "NETWORK HEALTH CRITICAL" in alerts[1]["result"]["message"]
    finally:
        logs.close()


def test_copy_payload_disallows_multiline_scalar_fields():
    event = db_event()
    event["server_name"] = "first\n\\.\nlast"
    payload = database.copy_payload([("component_metrics", event)])
    data = payload.removeprefix(database.INSERT).removesuffix(database.FINISH)
    assert len(data.splitlines()) == 1


@pytest.mark.parametrize("states, result", [([1, 0], 1), ([0, 0], 0), ([None, 0], None), ([None, None], None)])
def test_internet_requires_all_probes_to_fail(states, result):
    from network import internet_reading

    metrics = internet_reading([{"reachable": state} for state in states])
    assert metrics["internet_reachable"] == result


def test_internet_outage_and_restore_have_distinct_titles(tmp_path):
    from datetime import datetime, timezone

    from agents.notification import NotificationAgent
    from agents.resource_monitor import ResourceMonitor
    from collectors.components import Resource
    from models import Observation
    from network import CHANNELS, load_config

    _, rules = load_config(ROOT / "config/network.yaml", ROOT / "config/network_rules.yaml")
    cfg = Settings(server_id="example", monitor_interval_seconds=5)
    logs = EventLogs(tmp_path, cfg, channels=CHANNELS)
    monitor = ResourceMonitor(Resource("NET", "Internet"), rules, cfg, logs,
                              NotificationAgent(cfg, logs, simulate=True), prefix="network",
                              alert_titles={"CRITICAL": "🔴 INTERNET DOWN",
                                            "RECOVERY VERIFIED": "🟢 INTERNET RESTORED"})
    stamp = datetime.now(timezone.utc)

    def tick(now, reachable):
        return monitor.observe(Observation(timestamp=stamp, metrics={"telemetry": 1,
                                                                      "internet_reachable": reachable}), now)

    try:
        for now in (0, 5, 10):
            assert tick(now, 0) == "HEALTHY"
        assert tick(15, 0) == "CRITICAL"
        assert tick(20, 0) == "CRITICAL"
        for now in range(25, 55, 5):
            assert tick(now, 1) == "RECOVERY"
        assert tick(55, 1) == "HEALTHY"
        notices = [json.loads(line)["result"]["message"] for line in
                   logs.path("notifications").read_text().splitlines()]
        assert [message.splitlines()[0] for message in notices] == [
            "🔴 INTERNET DOWN", "🟢 INTERNET RESTORED",
        ]
    finally:
        logs.close()


def test_outbox_recovers_saved_event_after_restart(tmp_path, monkeypatch):
    from threading import Event
    from agents import outbox
    from network import CHANNELS

    failed = Event()
    sent = Event()
    notifications = []

    class FailingTransport:
        def __init__(self, *_):
            pass

        def send(self, message, stop):
            failed.set()
            return {"delivery": "failed", "reason": "ConnectError"}

        def close(self):
            pass

    class WorkingTransport(FailingTransport):
        def send(self, message, stop):
            notifications.append(message)
            sent.set()
            return {"delivery": "sent"}

    cfg = Settings(server_id="example", telegram_enabled=True,
                   telegram_bot_token="123:test", telegram_chat_id="-1")
    logs = EventLogs(tmp_path, cfg, channels=CHANNELS)
    monkeypatch.setattr(outbox, "TelegramClient", FailingTransport)
    first = outbox.InternetOutbox(cfg, logs)
    try:
        first.submit("NET-013", "INTERNET DOWN", "CRITICAL", {"domain": "NET"})
        assert failed.wait(3)
    finally:
        first.close()
    assert list((tmp_path / "internet-outbox").glob("*.json"))

    monkeypatch.setattr(outbox, "TelegramClient", WorkingTransport)
    second = outbox.InternetOutbox(cfg, logs)
    try:
        assert sent.wait(3)
    finally:
        second.close()
        logs.close()
    assert notifications == ["INTERNET DOWN"]
    assert not list((tmp_path / "internet-outbox").glob("*.json"))
