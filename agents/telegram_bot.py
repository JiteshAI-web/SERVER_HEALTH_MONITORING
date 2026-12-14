"""Interactive Telegram bot handler for report downloads, log inspection, and live refresh."""
from datetime import datetime, timezone
import hashlib
import logging
import re
from threading import Event, Thread
import time

import httpx

from agents.health_report import (
    _compute_assessment,
    build_status_caption,
    format_a4_report,
    format_health_report,
    format_report_card,
)
from utils.log_inspector import build_full_log_bundle, format_failure_logs_telegram, summarize_logs
from utils.report_image import render_a4_pdf, render_report_image
from utils.telegram import TelegramClient, TelegramConflictError


def server_token(server_id, server_name=""):
    """Short deterministic identifier within Telegram's 64-byte callback_data limit."""
    raw = f"{server_id}:{server_name}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def report_keyboard(token):
    return {
        "inline_keyboard": [
            [
                {"text": "📄 Download PDF Report", "callback_data": f"pdf:{token}"},
                {"text": "📋 View Failure Logs", "callback_data": f"logs:{token}"},
            ],
            [
                {"text": "🔄 Refresh Status", "callback_data": f"refresh:{token}"},
            ],
        ]
    }


def logs_keyboard(token):
    return {
        "inline_keyboard": [
            [
                {"text": "📥 Download Full Logs (.txt)", "callback_data": f"fulllogs:{token}"},
                {"text": "📄 Download PDF Report", "callback_data": f"pdf:{token}"},
            ],
            [
                {"text": "🔄 Refresh Status", "callback_data": f"refresh:{token}"},
            ],
        ]
    }


def _safe_filename(name):
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "server").strip()).strip("-.")
    return cleaned or "server"


class TelegramBotListener:
    """Poll Telegram updates and respond to inline buttons and status commands."""

    def __init__(self, settings, logs, snapshot_provider, *, transport=None, poll_timeout=20):
        self.settings = settings
        self.logs = logs
        self.snapshot_provider = snapshot_provider
        self.poll_timeout = poll_timeout
        self.token = server_token(settings.server_id, settings.server_name)
        self.chat_id = str(settings.telegram_chat_id).strip()
        self.stop = Event()
        self.offset = None
        self.started_epoch = time.time()
        self.client = None
        self.thread = None
        if settings.telegram_enabled and settings.telegram_interactive:
            for name in ("httpx", "httpcore"):
                logging.getLogger(name).setLevel(logging.WARNING)
            self.client = TelegramClient(
                settings.telegram_bot_token.get_secret_value(),
                self.chat_id,
                transport=transport,
            )

    def start(self):
        if self.client and self.thread is None:
            self.thread = Thread(target=self.run, name="telegram-bot", daemon=True)
            self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=5)
        if self.client:
            self.client.close()

    def run(self):
        while not self.stop.is_set():
            try:
                updates = self.client.get_updates(offset=self.offset, timeout=self.poll_timeout)
                for update in updates:
                    if isinstance(update, dict) and "update_id" in update:
                        self.offset = update["update_id"] + 1
                    try:
                        self.handle_update(update)
                    except Exception as error:
                        self._log_error("telegram_update", error)
            except TelegramConflictError:
                self.stop.wait(15)
            except (httpx.HTTPError, ValueError):
                self.stop.wait(5)
            except Exception as error:
                self._log_error("telegram_poll", error)
                self.stop.wait(5)

    def _log_error(self, operation, error):
        try:
            self.logs.emit("errors", "agent_error", {
                "operation": operation,
                "exception": type(error).__name__,
                "message": str(error),
            }, severity="ERROR")
        except Exception:
            pass

    def _record_delivery(self, key, **result):
        try:
            self.logs.emit("notifications", "telegram_delivery", {"alert_key": key, **result})
        except Exception:
            pass

    def handle_update(self, update):
        if not isinstance(update, dict):
            return False
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            return self._handle_callback(callback)
        message = update.get("message")
        if isinstance(message, dict):
            return self._handle_message(message)
        return False

    def _handle_callback(self, callback):
        msg = callback.get("message") or {}
        chat = msg.get("chat") or {}
        if str(chat.get("id", "")).strip() != self.chat_id:
            return False
        data = str(callback.get("data") or "")
        action, sep, target = data.partition(":")
        if not sep or target != self.token:
            return False
        cq_id = callback.get("id")
        if action == "pdf":
            if cq_id:
                self.client.answer_callback_query(cq_id, text="Generating A4 Server Health PDF...")
            self._send_a4_pdf()
            return True
        if action == "logs":
            if cq_id:
                self.client.answer_callback_query(cq_id, text="Inspecting server logs...")
            self._send_failure_logs()
            return True
        if action == "fulllogs":
            if cq_id:
                self.client.answer_callback_query(cq_id, text="Exporting full log bundle...")
            self._send_full_logs()
            return True
        if action == "refresh":
            if cq_id:
                self.client.answer_callback_query(cq_id, text="Refreshing live server status...")
            self._send_refreshed_status()
            return True
        return False

    def _handle_message(self, message):
        chat = message.get("chat") or {}
        if str(chat.get("id", "")).strip() != self.chat_id:
            return False
        msg_date = message.get("date")
        if isinstance(msg_date, (int, float)) and msg_date < self.started_epoch - 5:
            return False
        text = str(message.get("text") or "").strip()
        if not text.startswith("/"):
            return False
        parts = text.split()
        cmd = parts[0].split("@", 1)[0].lower()
        arguments = parts[1:]
        full_logs = cmd == "/logs" and bool(arguments) and arguments[0].lower() == "full"
        if full_logs:
            arguments = arguments[1:]
        target_arg = arguments[0].strip() if arguments else ""
        if target_arg and target_arg.lower() not in {"all", self.settings.server_name.lower()}:
            return False
        if cmd in {"/status", "/health"}:
            self._send_refreshed_status()
            return True
        if cmd in {"/report", "/pdf"}:
            self._send_a4_pdf()
            return True
        if cmd == "/logs":
            if full_logs:
                self._send_full_logs()
            else:
                self._send_failure_logs()
            return True
        return False

    def _build_snapshot(self):
        snap = self.snapshot_provider()
        if snap is None:
            return {
                "state": "UNKNOWN",
                "timestamp": datetime.now(timezone.utc),
                "values": {},
                "readings": {},
                "incidents": [],
            }
        return snap

    def _send_a4_pdf(self):
        snap = self._build_snapshot()
        stamp = snap["timestamp"]
        readings = snap["readings"]
        summary = summarize_logs(self.logs.directory, self.settings)
        html = format_a4_report(
            self.settings, snap["state"], stamp, snap["values"],
            incidents=snap.get("incidents"), log_summary=summary,
            report_type="On-Demand A4 Server Report", **readings,
        )
        pdf = render_a4_pdf(html)
        assessment = _compute_assessment(
            snap["state"], snap["values"], incidents=snap.get("incidents"), **readings,
        )
        local_stamp = self.settings.report_time(stamp)
        filename = f"server-health-{_safe_filename(self.settings.server_name)}-{local_stamp:%Y%m%d-%H%M%S}.pdf"
        caption = f"📄 A4 Server Health Report · {self.settings.server_name} · {assessment['overall']}"
        result = self.client.send_report(pdf, self.stop, filename=filename, caption=caption)
        self._record_delivery("interactive:pdf", format="a4_pdf", **result)

    def _send_failure_logs(self):
        summary = summarize_logs(self.logs.directory, self.settings)
        text = format_failure_logs_telegram(summary, self.settings)
        result = self.client.send(text, self.stop, parse_mode="HTML", reply_markup=logs_keyboard(self.token))
        self._record_delivery("interactive:logs", format="logs_summary", **result)

    def _send_full_logs(self):
        bundle = build_full_log_bundle(self.logs.directory, self.settings)
        local_stamp = self.settings.report_time(datetime.now(timezone.utc))
        filename = f"server-logs-{_safe_filename(self.settings.server_name)}-{local_stamp:%Y%m%d-%H%M%S}.txt"
        caption = f"📥 Full server logs · {self.settings.server_name}"
        result = self.client.send_report(
            bundle.encode("utf-8"), self.stop, filename=filename, caption=caption, content_type="text/plain",
        )
        self._record_delivery("interactive:fulllogs", format="full_logs_txt", **result)

    def _send_refreshed_status(self):
        snap = self._build_snapshot()
        stamp = snap["timestamp"]
        readings = snap["readings"]
        incidents = snap.get("incidents")
        card_html = format_report_card(
            self.settings, snap["state"], stamp, snap["values"],
            incidents=incidents, report_type="Live Status Snapshot", **readings,
        )
        caption = build_status_caption(
            self.settings, snap["state"], stamp,
            incidents=incidents, report_type="Live Status Snapshot", **readings,
        )
        keyboard = report_keyboard(self.token)
        try:
            image = render_report_image(card_html)
            result = self.client.send_photo(
                image, self.stop, caption=caption, parse_mode="HTML", reply_markup=keyboard,
            )
            self._record_delivery("interactive:refresh", format="status_photo", **result)
            if result.get("delivery") == "sent":
                return
        except Exception as error:
            self._log_error("refresh_photo", error)
        fallback = format_health_report(self.settings, snap["state"], stamp, snap["values"], **readings)
        result = self.client.send(fallback, self.stop, parse_mode="HTML", reply_markup=keyboard)
        self._record_delivery("interactive:refresh", format="status_text_fallback", **result)
