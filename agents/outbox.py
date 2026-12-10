"""Persistent Telegram outbox for Internet outage and recovery events."""
import json
import logging
from threading import Event, Thread
from time import time_ns
from uuid import uuid4

from utils.report_image import send_incident_image
from utils.telegram import TelegramClient


class InternetOutbox:
    def __init__(self, settings, logs, *, retry_seconds=15):
        self.directory = logs.directory / "internet-outbox"
        self.logs = logs
        self.settings = settings
        self.retry_seconds = retry_seconds
        self.stop = Event()
        self.ready = Event()
        self.thread = None
        if settings.telegram_enabled:
            self.directory.mkdir(mode=0o700, exist_ok=True)
            for name in ("httpx", "httpcore"):
                logging.getLogger(name).setLevel(logging.WARNING)
            self.transport = TelegramClient(settings.telegram_bot_token.get_secret_value(),
                                            settings.telegram_chat_id)
            self.thread = Thread(target=self.deliver, name="internet-outbox", daemon=True)
            self.thread.start()

    def record(self, row, **result):
        self.logs.emit("notifications", "telegram_delivery", {"alert_key": row["key"], **result},
                       severity=row["severity"], observations=row["evidence"])

    def submit(self, key, message, severity, evidence):
        row = {"key": key, "message": message, "severity": severity, "evidence": evidence}
        if not self.thread:
            self.record(row, delivery="disabled")
            return
        if len(list(self.directory.glob("*.json"))) >= 256:
            self.record(row, delivery="dropped", reason="Internet outbox full")
            return
        entry = self.directory / f"{time_ns():020d}-{uuid4().hex}.json"
        temporary = entry.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(row, ensure_ascii=False), encoding="utf-8")
            temporary.replace(entry)
        except OSError:
            self.record(row, delivery="failed", reason="could not save Internet outbox event")
            return
        finally:
            temporary.unlink(missing_ok=True)
        self.record(row, delivery="queued", durable=True)
        self.ready.set()

    def deliver(self):
        try:
            while not self.stop.is_set():
                self.ready.clear()
                entry = min(self.directory.glob("*.json"), default=None)
                if entry is None:
                    self.ready.wait(1)
                    continue
                try:
                    row = json.loads(entry.read_text(encoding="utf-8"))
                    if (not isinstance(row, dict) or set(row) != {"key", "message", "severity", "evidence"}
                            or not isinstance(row["message"], str)):
                        raise ValueError("Invalid Internet outbox entry")
                except (OSError, ValueError):
                    try:
                        entry.rename(entry.with_suffix(".invalid"))
                    except OSError:
                        self.stop.wait(self.retry_seconds)
                    continue
                try:
                    result = self.transport.send(row["message"], self.stop)
                except Exception as error:
                    result = {"delivery": "failed", "reason": type(error).__name__}
                if result.get("delivery") == "sent":
                    self.record(row, **result)
                    entry.unlink(missing_ok=True)
                    if self.settings.telegram_incident_images and not self.stop.is_set():
                        card = send_incident_image(self.transport, self.stop, self.settings,
                                                   row["message"], row["severity"], row["evidence"])
                        if card:
                            self.record(row, format="incident_image", **card)
                elif not self.stop.is_set():
                    self.record(row, **{**result, "delivery": "deferred"})
                    self.stop.wait(max(self.retry_seconds, result.get("backoff_seconds", 0)))
        finally:
            self.transport.close()

    def close(self):
        self.stop.set()
        self.ready.set()
        if self.thread:
            self.thread.join()
