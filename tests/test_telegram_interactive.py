from datetime import datetime, timezone
import json
from threading import Event

import httpx

from agents import notification
from agents.health_report import (
    _compute_assessment,
    build_status_caption,
    format_a4_report,
    format_report_card,
)
from agents.telegram_bot import (
    TelegramBotListener,
    report_keyboard,
    server_token,
)
from models import Settings
from utils.live_state import LiveHealthStore
from utils.log_inspector import (
    build_full_log_bundle,
    format_failure_logs_telegram,
    summarize_logs,
)
from utils.logger import EventLogs
from utils.report_image import render_a4_pdf, render_report_image
from utils.telegram import TelegramClient, TelegramConflictError


def _sample_inputs():
    ts = datetime(2026, 12, 14, 6, 22, 28, tzinfo=timezone.utc)
    values = {"utilization_pct": 5.6, "temperature_c": 40.0, "normalized_load": 0.18}
    readings = {
        "components": [
            {"domain": "RAM", "name": "system-memory", "state": "HEALTHY",
             "summary": "Available RAM: 74.1%",
             "metrics": {"memory_available_pct": 74.1, "swap_used_pct": 0.0}},
            {"domain": "GPU", "name": "hardware", "state": "UNKNOWN",
             "summary": "No supported GPU sensor exposed to this system."},
        ],
        "network": [
            {"domain": "NET", "name": "Internet", "state": "HEALTHY",
             "summary": "Reachable | 2/2 probes reached",
             "metrics": {"internet_reachable": 1},
             "details": {"internet_probes": [{"reachable": 1}, {"reachable": 1}]}},
            {"domain": "NET", "name": "host", "state": "HEALTHY",
             "summary": "Gateway: 192.168.1.1",
             "details": {"routes": [{"gateway": "192.168.1.1", "interface": "enp2s0", "family": 4}],
                         "dns_servers": ["127.0.0.53"]}},
            {"domain": "NET", "name": "LAN enp2s0", "state": "HEALTHY",
             "summary": "Link: up | IP: 192.168.1.124",
             "metrics": {"link_up": 1},
             "details": {"addresses": [{"address": "192.168.1.124"}]}},
        ],
        "storage": [
            {"name": "sda", "device": "/dev/sda", "media": "HDD", "state": "CRITICAL",
             "smart": "PASS", "temperature": "42°C", "reason": "Offline uncorrectable sectors detected"},
        ],
        "filesystems": {
            "mounts": [
                {"mount": "/", "source": "/dev/sda2", "media": "HDD", "filesystem": "ext4",
                 "used_bytes": int(42.03 * 2**30), "available_bytes": int(391.07 * 2**30),
                 "total_bytes": int(433.10 * 2**30), "used_pct": 9.7, "state": "HEALTHY"},
            ],
        },
        "database": {"state": "HEALTHY", "query_ok": 1, "query_round_trip_ms": 84},
    }
    incidents = [
        {"domain": "Storage", "resource": "sda", "rule_id": "DISK-002", "severity": "CRITICAL",
         "explanation": "ATA offline uncorrectable sector count is above 0.",
         "action": "Schedule SMART diagnostics and replace drive."},
    ]
    return ts, values, readings, incidents


def test_visual_card_and_a4_pdf_contain_accurate_fields():
    settings = Settings(
        server_id="srv-1",
        server_name="bfl-server3",
        server_group="Production",
        project_name="Telegram Accounting Bot",
        report_timezone="Asia/Kolkata",
    )
    ts, values, readings, incidents = _sample_inputs()
    assessment = _compute_assessment("HEALTHY", values, incidents=incidents, **readings)
    assert assessment["overall"] == "CRITICAL"
    assert assessment["counts"]["total"] == 5
    assert assessment["counts"]["healthy"] == 4
    assert assessment["counts"]["critical"] == 1

    card_html = format_report_card(settings, "HEALTHY", ts, values, incidents=incidents, **readings)
    for expected in (
        "SERVER HEALTH REPORT", "bfl-server3", "Telegram Accounting Bot",
        "14 Dec 2026", "11:52:28 AM IST", "5.60%", "40.00 °C",
        "25.9%", "74.1%", "0.0%", "Internet: Reachable (2/2 probes)",
        "LAN (enp2s0): UP", "192.168.1.124", "192.168.1.1", "127.0.0.53",
        "sda (HDD)", "9.7% used", "84 ms", "DISK-002",
    ):
        assert expected in card_html

    a4_html = format_a4_report(settings, "HEALTHY", ts, values, incidents=incidents, **readings)
    assert "@page { size: A4;" in a4_html
    assert "DISK-002" in a4_html
    assert "Schedule SMART diagnostics" in a4_html

    png = render_report_image(card_html)
    pdf = render_a4_pdf(a4_html)
    assert png.startswith(b"\x89PNG")
    assert pdf.startswith(b"%PDF-")


def test_log_inspector_summarizes_failures_and_builds_full_bundle(tmp_path):
    settings = Settings(server_id="srv-1", server_name="vm-local", report_timezone="UTC")
    logs = EventLogs(tmp_path, settings)
    try:
        logs.emit("incidents", "incident_opened", {
            "rule_id": "CPU-002", "severity": "CRITICAL",
            "explanation": "CPU utilization exceeded 95%.",
            "recommended_action": "Inspect top processes.",
        }, severity="CRITICAL")
        logs.emit("state_transitions", "health_state_changed", {
            "previous": "HEALTHY", "state": "CRITICAL", "reason": "confirmed critical condition CPU-002",
        }, severity="CRITICAL")
        logs.emit("errors", "agent_error", {
            "operation": "collection", "exception": "OSError", "message": "sensor read failed",
        }, severity="ERROR")
    finally:
        logs.close()

    storage_dir = tmp_path / "storage"
    storage_dir.mkdir()
    slogs = EventLogs(storage_dir, settings, channels=("storage_incidents", "storage_decisions", "notifications"))
    try:
        slogs.emit("storage_incidents", "storage_incident_opened", {
            "rule_id": "DISK-002", "severity": "CRITICAL",
            "explanation": "Offline uncorrectable sectors.",
        }, observations={"drive": "sda"}, severity="CRITICAL")
    finally:
        slogs.close()

    summary = summarize_logs(tmp_path, settings)
    assert summary["total_incidents"] == 2
    assert summary["total_errors"] == 1
    assert any(item["rule_id"] == "DISK-002" for item in summary["incidents"])
    assert any(tr["previous"] == "HEALTHY" and tr["state"] == "CRITICAL" for tr in summary["transitions"])

    tg_text = format_failure_logs_telegram(summary, settings)
    assert "CPU-002" in tg_text and "DISK-002" in tg_text
    assert "sensor read failed" in tg_text
    assert "HEALTHY → CRITICAL" in tg_text

    bundle = build_full_log_bundle(tmp_path, settings)
    assert "FULL LOG EXPORT" in bundle
    assert "incidents.jsonl" in bundle
    assert "storage/storage_incidents.jsonl" in bundle


def test_notification_agent_sends_photo_with_keyboard_and_writes_a4_pdf(tmp_path, monkeypatch):
    calls = []
    done = Event()

    class Transport:
        def __init__(self, *_args):
            pass

        def send_photo(self, image, stop, *, caption=None, parse_mode=None, reply_markup=None):
            calls.append(("photo", image, caption, parse_mode, reply_markup))
            return {"delivery": "sent"}

        def send(self, message, stop, *, parse_mode=None, reply_markup=None):
            calls.append(("text", message, parse_mode, reply_markup))
            return {"delivery": "sent"}

        def close(self):
            pass

    class Logs:
        def emit(self, channel, event, result, **kwargs):
            if result.get("format") == "startup_photo" and result.get("delivery") == "sent":
                done.set()

    monkeypatch.setattr(notification, "TelegramClient", Transport)
    monkeypatch.setattr(notification, "render_report_image", lambda _html: b"png-bytes")
    monkeypatch.setattr(notification, "render_a4_pdf", lambda _html: b"a4-pdf-bytes")

    settings = Settings(telegram_enabled=True, telegram_bot_token="123:fake", telegram_chat_id="-1001")
    agent = notification.NotificationAgent(settings, Logs(), simulate=False)
    pdf_path = tmp_path / "server-health.pdf"
    kb = report_keyboard("abc123")
    try:
        agent.submit(
            "startup", "fallback text", None, {}, parse_mode="HTML",
            report_html="<main>card</main>", report_caption="<b>Caption</b>",
            reply_markup=kb, report_a4_html="<html>a4</html>", report_pdf=pdf_path,
        )
        assert done.wait(3)
    finally:
        agent.close()

    assert len(calls) == 1
    assert calls[0][0] == "photo"
    assert calls[0][1] == b"png-bytes"
    assert calls[0][2] == "<b>Caption</b>"
    assert calls[0][4] == kb
    assert pdf_path.read_bytes() == b"a4-pdf-bytes"


def test_telegram_client_conflict_and_photo_upload():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path.endswith("/getUpdates"):
            return httpx.Response(409, json={"ok": False, "description": "Conflict"})
        return httpx.Response(200, json={"ok": True})

    client = TelegramClient("123:fake", "-1001", transport=httpx.MockTransport(handler))
    try:
        res = client.send_photo(b"png", Event(), caption="cap", parse_mode="HTML",
                                reply_markup=report_keyboard("tok"))
        assert res["delivery"] == "sent"
        try:
            client.get_updates(offset=1, timeout=1)
            assert False, "Expected TelegramConflictError"
        except TelegramConflictError:
            pass
    finally:
        client.close()
    assert any(path.endswith("/sendPhoto") for path in seen)


def test_interactive_bot_handles_pdf_logs_fulllogs_and_refresh(tmp_path, monkeypatch):
    from agents import telegram_bot

    requests = []

    def handler(request):
        requests.append((request.url.path, request.read()))
        return httpx.Response(200, json={"ok": True})

    settings = Settings(
        server_id="srv-xyz", server_name="bfl-server3", server_group="Production",
        telegram_enabled=True, telegram_bot_token="123:fake", telegram_chat_id="-1006035032285",
    )
    logs = EventLogs(tmp_path, settings)
    logs.emit("incidents", "incident_opened", {
        "rule_id": "CPU-001", "severity": "WARNING", "explanation": "High CPU load",
    }, severity="WARNING")

    ts, values, readings, incidents = _sample_inputs()
    monkeypatch.setattr(telegram_bot, "render_a4_pdf", lambda _html: b"%PDF-mock")
    monkeypatch.setattr(telegram_bot, "render_report_image", lambda _html: b"\x89PNG-mock")

    listener = TelegramBotListener(
        settings, logs,
        lambda: {"state": "HEALTHY", "timestamp": ts, "values": values,
                 "readings": readings, "incidents": incidents},
        transport=httpx.MockTransport(handler),
    )
    tok = server_token(settings.server_id, settings.server_name)

    try:
        # Wrong chat or wrong server token must be ignored
        assert listener.handle_update({
            "callback_query": {"id": "1", "data": f"pdf:{tok}", "message": {"chat": {"id": -999}}}
        }) is False
        assert listener.handle_update({
            "callback_query": {"id": "2", "data": "pdf:other", "message": {"chat": {"id": -1006035032285}}}
        }) is False

        # Valid clicks
        for idx, action in enumerate(("pdf", "logs", "fulllogs", "refresh"), start=10):
            handled = listener.handle_update({
                "callback_query": {
                    "id": str(idx),
                    "data": f"{action}:{tok}",
                    "message": {"chat": {"id": -1006035032285}},
                }
            })
            assert handled is True

        # Slash command targeting another server ignored, targeting this server handled
        now_ts = int(datetime.now(timezone.utc).timestamp())
        assert listener.handle_update({
            "message": {"date": now_ts, "text": "/status other-vm", "chat": {"id": -1006035032285}}
        }) is False
        assert listener.handle_update({
            "message": {"date": now_ts, "text": "/status bfl-server3", "chat": {"id": -1006035032285}}
        }) is True
        assert listener.handle_update({
            "message": {"date": now_ts, "text": "/logs full", "chat": {"id": -1006035032285}}
        }) is True
    finally:
        listener.close()
        logs.close()

    endpoints = [path.rsplit("/", 1)[-1] for path, _ in requests]
    assert endpoints.count("answerCallbackQuery") == 4
    assert endpoints.count("sendDocument") == 3  # A4 PDF + full logs button and command
    assert endpoints.count("sendMessage") == 1   # failure logs summary
    assert endpoints.count("sendPhoto") == 2     # refresh button + /status command


def test_live_health_store_tracks_latest_snapshot():
    store = LiveHealthStore()
    ts = datetime.now(timezone.utc)
    store.update_cpu(
        state="WARNING", timestamp=ts, values={"utilization_pct": 85.0},
        active_rules=[{"rule_id": "CPU-001", "severity": "WARNING", "explanation": "High CPU"}],
    )
    store.update_domain(
        "storage", [{"name": "sda", "state": "CRITICAL"}],
        active_incidents=[{"domain": "Storage", "resource": "sda", "rule_id": "DISK-001", "severity": "CRITICAL"}],
    )
    snap = store.snapshot()
    assert snap["cpu"]["state"] == "WARNING"
    assert snap["domains"]["storage"][0]["name"] == "sda"
    assert [item["rule_id"] for item in snap["incidents"]] == ["DISK-001", "CPU-001"]


def test_storage_report_json_propagates_disk_rule_reason_and_dedups_bind_mounts(tmp_path, monkeypatch):
    import storage as storage_mod
    from collectors.storage import DriveReading
    from agents.filesystem import FilesystemRules, load_filesystem_rules
    from models import Observation, ROOT
    from orchestrator import Orchestrator
    from rules.schema import load_rules

    settings = Settings(server_id="srv-1", server_name="bfl-server3")
    disk_cfg = storage_mod.StorageConfig(
        interval_seconds=60, timeout_seconds=5,
        targets=[storage_mod.DriveTarget(name="sda", device="/dev/sda", media="HDD")],
    )
    reading = DriveReading(
        metrics={
            "smart_passed": 1, "temperature_c": 41, "offline_uncorrectable": 3,
            "pending_sectors": 0, "reallocated_sectors": 0,
            "nvme_spare_below_threshold": None, "nvme_critical_warning": None,
            "nvme_percentage_used": None, "nvme_media_errors": None,
            "nvme_available_spare_pct": None, "nvme_spare_threshold_pct": None,
        },
    )
    monkeypatch.setattr(storage_mod, "collect", lambda *_args, **_kw: reading)

    slogs_dir = tmp_path / "storage"
    slogs_dir.mkdir()
    slogs = EventLogs(slogs_dir, settings, channels=storage_mod.CHANNELS)
    report_json = tmp_path / "report.json"
    try:
        storage_mod.run(
            disk_cfg, load_rules(ROOT / "config/storage_rules.yaml"), settings, slogs,
            Event(), samples=1, report_path=report_json,
        )
    finally:
        slogs.close()

    saved = json.loads(report_json.read_text())
    assert saved["drives"][0]["state"] == "CRITICAL"
    assert saved["drives"][0]["smart"] == "PASS"
    assert "DISK-002" in saved["drives"][0]["reason"]
    assert "offline_uncorrectable=3" in saved["drives"][0]["reason"]
    assert saved["incidents"][0]["rule_id"] == "DISK-002"

    cpu_dir = tmp_path / "cpu"
    cpu_dir.mkdir()
    ologs = EventLogs(cpu_dir, settings, channels=("cpu_metrics", "rule_evaluations", "agent_decisions",
                                                   "state_transitions", "incidents", "maintenance",
                                                   "notifications", "recovery", "errors",
                                                   "filesystem_metrics", "filesystem_decisions",
                                                   "filesystem_incidents"))
    try:
        orch = Orchestrator(
            settings, load_rules(ROOT / "config/rules.yaml"), ologs, simulate=True,
            filesystem_rules=load_filesystem_rules(ROOT / "config/filesystem_rules.yaml"),
            storage_report=report_json,
        )
        stamp = datetime.now(timezone.utc)
        obs = Observation(
            timestamp=stamp,
            metrics={"utilization_pct": 5.4, "temperature_c": 39.0, "normalized_load": 0.08},
            details={"filesystems": {
                "sampled_at": stamp.isoformat(),
                "mounts": [
                    {"mount": "/", "source": "/dev/sda2", "filesystem": "ext4", "media": "HDD",
                     "total_bytes": 100, "used_bytes": 10, "available_bytes": 90, "used_pct": 10.0},
                    {"mount": "/var/lib/cpu-health-agent", "source": "/dev/sda2", "filesystem": "ext4",
                     "media": "HDD", "total_bytes": 100, "used_bytes": 10, "available_bytes": 90, "used_pct": 10.0},
                ],
            }},
        )
        orch.tick(obs, 0)
        snap = orch.live_report_snapshot()
        assert [m["mount"] for m in snap["readings"]["filesystems"]["mounts"]] == ["/"]
        assert snap["incidents"][0]["rule_id"] == "DISK-002"
        assert "offline_uncorrectable=3" in snap["incidents"][0]["explanation"]
    finally:
        ologs.close()


def test_notification_agent_defers_transient_failure_and_resends_when_restored(tmp_path, monkeypatch):
    sent = []
    restored_event = Event()
    online = Event()

    class FlakyTransport:
        def __init__(self, *_args):
            pass

        def send(self, message, stop, *, parse_mode=None):
            if not online.is_set():
                return {"delivery": "failed", "reason": "ConnectError"}
            sent.append(message)
            restored_event.set()
            return {"delivery": "sent"}

        def close(self):
            pass

    monkeypatch.setattr(notification, "TelegramClient", FlakyTransport)
    settings = Settings(
        server_id="srv-1", telegram_enabled=True, telegram_bot_token="123:fake",
        telegram_chat_id="-1001", telegram_incident_images=False,
    )
    logs = EventLogs(tmp_path, settings)
    agent = notification.NotificationAgent(settings, logs, simulate=False, retry_seconds=0.1)
    try:
        agent.submit("activate:CPU-002", "CPU CRITICAL", "CRITICAL", {})
        # Give worker a moment to hit ConnectError and defer to telegram-outbox
        for _ in range(30):
            if list((tmp_path / "telegram-outbox").glob("*.json")):
                break
            Event().wait(0.05)
        assert list((tmp_path / "telegram-outbox").glob("*.json"))
        online.set()
        assert restored_event.wait(3)
        assert sent == ["CPU CRITICAL"]
        assert not list((tmp_path / "telegram-outbox").glob("*.json"))
    finally:
        agent.close()
        logs.close()


def test_resource_monitor_notifies_downgrade_and_recovery(tmp_path):
    from agents.resource_monitor import ResourceMonitor
    from collectors.components import Resource
    from components import CHANNELS, load_component_rules
    from models import Observation, ROOT

    settings = Settings(server_id="fixture", monitor_interval_seconds=5)
    rules = load_component_rules(ROOT / "config/component_rules.yaml")
    logs = EventLogs(tmp_path, settings, channels=CHANNELS)
    monitor = ResourceMonitor(
        Resource("RAM", "system-memory"), rules["RAM"], settings, logs,
        notification.NotificationAgent(settings, logs, simulate=True),
    )
    stamp = datetime.now(timezone.utc)

    def tick(sec, avail):
        return monitor.observe(Observation(timestamp=stamp, metrics={"memory_available_pct": avail}), sec)

    try:
        # Enter CRITICAL via RAM-002 (<= 5% for 30s), while RAM-001 (<= 15% for 60s) also activates
        for sec in range(0, 65, 5):
            st = tick(sec, 4.0)
        assert st == "CRITICAL"
        # Improve to 12% (> 10% clears RAM-002, still <= 15% keeps RAM-001 -> WARNING downgrade)
        st = tick(65, 12.0)
        assert st == "WARNING"
        # Recover above 20% for 120s -> HEALTHY
        for sec in range(70, 200, 5):
            st = tick(sec, 35.0)
        assert st == "HEALTHY"
        notices = [json.loads(line) for line in logs.path("notifications").read_text().splitlines()]
        assert [row["result"]["alert_key"] for row in notices] == [
            "RAM:system-memory:RAM-002",
            "RAM:system-memory:downgrade:RAM-001",
            "RAM:system-memory:RAM-091",
        ]
        assert "RECOVERY VERIFIED" in notices[2]["result"]["message"]
    finally:
        logs.close()


