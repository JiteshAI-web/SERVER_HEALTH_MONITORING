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
