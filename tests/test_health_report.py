from datetime import datetime, timezone
import json
from threading import Event

import httpx

from agents.health_report import format_health_report
from models import Settings
from utils.telegram import TelegramClient


def test_health_report_escapes_labels_prioritizes_faults_and_sends_one_message():
    network = [
        {"state": "HEALTHY", "name": f"LAN {index}", "summary": "Link up"}
        for index in range(12)
    ]
    network.append({"state": "CRITICAL", "name": "Gateway <edge>", "summary": "TCP & ICMP failed"})
    disks = [
        {"state": "HEALTHY", "name": f"disk-{index}", "media": "SSD", "smart": "PASS",
         "temperature": "35°C", "reason": None}
        for index in range(12)
    ]
    disks.append({"state": "INITIALIZING", "name": "HDD <backup>", "media": "HDD",
                  "smart": "unavailable", "temperature": "unavailable", "reason": "Permission denied"})
    message = format_health_report(
        Settings(server_name="Accounting <pilot>"), "HEALTHY", datetime.now(timezone.utc),
        {"utilization_pct": 24, "temperature_c": 51},
        components=[{"state": "HEALTHY", "name": "system-memory", "domain": "RAM",
                     "summary": "Available RAM: 42%"}],
        network=network, storage=disks,
        database={"state": "HEALTHY", "query_ok": 1, "query_round_trip_ms": 23},
    )
    assert "Accounting &lt;pilot&gt;" in message
    assert "Gateway &lt;edge&gt;" in message and "TCP &amp; ICMP failed" in message
    assert "HDD &lt;backup&gt;" in message and "Permission denied" in message
    assert message.count("+9 more in local logs") == 2
    assert all(f"<b>{title}</b>" in message for title in ("CPU", "RAM", "Network", "SSD / HDD"))

    assert "<b>Internal database</b> · 🟢 <b>HEALTHY</b>\nQuery passed · 23 ms" in message

    requests = []

    def capture(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    client = TelegramClient("123:fake", "42", transport=httpx.MockTransport(capture))
    try:
        assert client.send(message, Event(), parse_mode="HTML")["delivery"] == "sent"
    finally:
        client.close()
    assert requests == [{"chat_id": "42", "text": message, "parse_mode": "HTML"}]


def test_report_card_preserves_measurements_and_escapes_untrusted_labels():
    from agents.health_report import format_report_card

    report = format_report_card(
        Settings(server_name="VM <test>"), "HEALTHY", datetime.now(timezone.utc),
        {"utilization_pct": 7.83, "temperature_c": 63.25},
        storage=[{"name": "sda", "media": "SSD", "state": "UNKNOWN", "smart": "unavailable",
                  "temperature": "unavailable", "reason": "Permission denied. Run sudo -v and add --storage-sudo."}],
        database={"state": "HEALTHY", "query_ok": 1, "query_round_trip_ms": 23.7},
    )
    assert "VM &lt;test&gt;" in report
    assert "7.83%" in report and "63.25 °C" in report and "23.7 ms" in report
    assert "Permission denied. Run sudo -v and add --storage-sudo." in report


def test_telegram_report_uses_lossless_document_upload():
    def capture(request):
        assert request.url.path.endswith("/sendDocument")
        assert "multipart/form-data" in request.headers["content-type"]
        assert b'server-health.pdf' in request.read()
        return httpx.Response(200, json={"ok": True})

    client = TelegramClient("123:fake", "42", transport=httpx.MockTransport(capture))
    try:
        assert client.send_report(b"sample-pdf", Event())["delivery"] == "sent"
    finally:
        client.close()


def test_storage_card_shows_mount_capacity_even_without_smart_access():
    from agents.health_report import format_report_card

    report = format_report_card(
        Settings(server_name="Accounting"), "HEALTHY", datetime.now(timezone.utc), {},
        storage=[{"name": "sda", "media": "SSD", "state": "INITIALIZING", "smart": "unavailable",
                  "temperature": "unavailable", "reason": "Permission denied"}],
        filesystems={"mounts": [
            {"mount": "/data", "source": "/dev/sda2", "media": "SSD", "filesystem": "ext4",
             "used_bytes": 30 * 2**30, "available_bytes": 68 * 2**30, "total_bytes": 100 * 2**30,
             "used_pct": 30.6},
            {"mount": "/restricted", "source": "/dev/sdb1", "media": "SSD", "filesystem": "ext4",
             "used_pct": None, "reason": "Filesystem capacity could not be read."},
        ]},
    )
    assert "<strong>/data</strong>" in report and "/dev/sda2" in report
    assert "<span>Used</span><strong>30.00 GiB</strong>" in report
    assert "<span>Available</span><strong>68.00 GiB</strong>" in report
    assert "<span>Total</span><strong>100.00 GiB</strong>" in report
    assert "30.6% used" in report and "width:30.6%" in report
    assert "Filesystem capacity could not be read." in report
    assert "SMART: unavailable" in report and "Permission denied" in report


def test_observer_incident_uses_target_identity_and_preserves_evidence(monkeypatch):
    from utils import report_image

    settings = Settings(server_name="Observer", project_name="Observer service")
    document = report_image.format_incident_card(
        settings, "VM ENDPOINT UNREACHABLE\nProbe: timed out <edge>\nCause: Unconfirmed.",
        "CRITICAL", {"target_server_name": "Accounting VM", "project_name": "Accounting bot"},
    )
    assert "Accounting VM · Accounting bot" in document
    assert "Observer service" not in document
    assert "timed out &lt;edge&gt;" in document and "Unconfirmed." in document

    def fail_render(_document):
        raise RuntimeError("browser unavailable")

    monkeypatch.setattr(report_image, "render_report_pdf", fail_render)
    assert report_image.send_incident_pdf(
        None, Event(), settings, "DRIVE FAILURE\nDevice: sda", "CRITICAL", {},
    ) == {"delivery": "pdf_error", "reason": "RuntimeError"}


def test_startup_delivers_text_and_saves_and_uploads_the_same_pdf(tmp_path, monkeypatch):
    from agents import notification

    sent = []
    recorded = Event()

    class Transport:
        def __init__(self, *_args):
            pass

        def send(self, message, stop, *, parse_mode=None):
            sent.append((message, parse_mode))
            return {"delivery": "sent"}

        def send_report(self, image, stop):
            sent.append(image)
            return {"delivery": "sent"}

        def close(self):
            pass

    class Logs:
        def emit(self, channel, event, result, **kwargs):
            if result.get("format") == "startup_pdf":
                recorded.set()

    monkeypatch.setattr(notification, "TelegramClient", Transport)
    monkeypatch.setattr(notification, "render_report_pdf", lambda _document: b"report pdf")
    settings = Settings(telegram_enabled=True, telegram_bot_token="123:fake", telegram_chat_id="1")
    agent = notification.NotificationAgent(settings, Logs(), simulate=False)
    output = tmp_path / "report.pdf"
    try:
        agent.submit("startup", "<b>Health report</b>", None, {}, parse_mode="HTML",
                     report_html="<main>Health report</main>", report_pdf=output)
        assert recorded.wait(3)
        assert sent == [("<b>Health report</b>", "HTML"), b"report pdf"]
        assert output.read_bytes() == sent[-1]
    finally:
        agent.close()


def test_report_formats_the_same_snapshot_in_the_configured_timezone():
    from agents.health_report import format_report_card

    settings = Settings(report_timezone="Asia/Kolkata")
    timestamp = datetime(2026, 12, 12, 11, 38, 20, tzinfo=timezone.utc)
    assert "12 Dec 2026, 05:08:20 PM IST" in format_health_report(settings, "HEALTHY", timestamp, {})
    assert "12 Dec 2026 · 05:08:20 PM IST" in format_report_card(settings, "HEALTHY", timestamp, {})
    assert timestamp.isoformat() == "2026-12-12T11:38:20+00:00"


def test_unified_reports_send_one_failure_and_one_recovery_card(tmp_path):
    from datetime import timedelta
    from pathlib import Path
    from models import Observation
    from orchestrator import Orchestrator
    from rules.schema import load_rules
    from utils.logger import EventLogs

    settings = Settings(
        server_name="bfl-server3",
        server_id="Bfl_Accountingbot001",
        project_name="Telegram Accounting Bot",
        report_timezone="Asia/Kolkata",
        telegram_enabled=False,
        telegram_unified_reports=True,
    )
    knowledge = load_rules(Path("config/rules.yaml"))
    logs = EventLogs(tmp_path, settings)
    submitted = []
    try:
        orch = Orchestrator(settings, knowledge, logs, simulate=False, report_image=tmp_path / "card.png")
        orch.notifications.submit = lambda key, message, severity, evidence, **kwargs: submitted.append(
            (key, severity, kwargs.get("report_html") or message)
        )
        t0 = datetime(2026, 12, 18, 13, 52, 0, tzinfo=timezone.utc)
        def make_obs(offset):
            return Observation(
                timestamp=t0 + timedelta(seconds=offset),
                metrics={"utilization_pct": 10.0, "temperature_c": 38.0, "normalized_load": 0.2,
                         "iowait_pct": 1.0, "steal_pct": 0.0},
            )
        # Healthy startup
        orch.live_state.update_domain("database", {"state": "HEALTHY", "query_ok": 1, "query_round_trip_ms": 12.0},
                                     active_incidents=[])
        orch.tick(make_obs(0), 0.0)
        assert [row[0] for row in submitted] == ["startup"]

        # DB failure -> should send ONE unified_failure card
        orch.live_state.update_domain("database", {"state": "CRITICAL", "query_ok": 0, "query_round_trip_ms": None,
                                                  "reason": "Query failed"},
                                     active_incidents=[{"domain": "DB", "resource": "Bfl_ocr", "rule_id": "DB-002",
                                                        "severity": "CRITICAL",
                                                        "explanation": "Database health check failed."}])
        orch.tick(make_obs(5), 5.0)
        orch.tick(make_obs(10), 10.0)  # second tick with same failure should NOT re-send
        assert [row[0] for row in submitted] == ["startup", "unified_failure"]
        assert submitted[1][1] == "CRITICAL"
        assert "Failure Alert · Internal Database" in submitted[1][2]
        assert "DB-002" in submitted[1][2]

        # DB restored -> should send ONE unified_recovery card
        orch.live_state.update_domain("database", {"state": "HEALTHY", "query_ok": 1, "query_round_trip_ms": 10.0},
                                     active_incidents=[])
        orch.tick(make_obs(15), 15.0)
        orch.tick(make_obs(20), 20.0)
        assert [row[0] for row in submitted] == ["startup", "unified_failure", "unified_recovery"]
        assert "Restored · Internal Database" in submitted[2][2]
        assert "System Restored" in submitted[2][2]
    finally:
        logs.close()


def test_storage_suppresses_startup_and_alerts_in_unified_mode(tmp_path):
    from pathlib import Path
    import storage
    from collectors import storage as smart
    from rules.schema import load_rules
    from utils.logger import EventLogs

    settings = Settings(server_name="bfl-server3", server_id="s1", telegram_enabled=False)
    logs = EventLogs(tmp_path, settings, channels=storage.CHANNELS)
    sent = []
    class FakeNotifier:
        def submit(self, *args, **kwargs):
            sent.append(args)
    try:
        monitor = storage.DriveMonitor(
            storage.DriveTarget(name="sda", device="/dev/sda", media="HDD"),
            load_rules(Path("config/storage_rules.yaml")),
            settings, logs, FakeNotifier(), combined_startup=True, suppress_alerts=True,
        )
        reading = smart.DriveReading(metrics={"smart_passed": 1, "temperature_c": 36.0})
        monitor.observe(reading, 0.0, datetime.now(timezone.utc))
        assert sent == []
    finally:
        logs.close()
