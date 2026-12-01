"""Asynchronous, bounded Telegram delivery and event formatting."""
import logging
import queue
import socket
from datetime import timezone
from threading import Event, Thread
from time import monotonic
from textwrap import shorten

from utils.telegram import TelegramClient


STATE_ICONS = {
    "HEALTHY": "🟢", "WARNING": "🟠", "CRITICAL": "🔴",
    "UNKNOWN": "⚪", "INITIALIZING": "⚪", "RECOVERY": "🔵",
}


def format_alert(settings, title, state, timestamp, values, plan=None, *, storage=None, components=None):
    def reading(key, unit):
        value = values.get(key)
        return f"{value:.1f}{unit}" if value is not None else "unavailable"

    startup = title == "CPU HEALTH AGENT STARTED"
    heading = "🖥️  SERVER HEALTH REPORT" if startup else title
    host = socket.gethostname() if startup else ""
    host_line = f"Host: {host}\n" if host and host != settings.server_name else ""
    text = (
        f"{heading}\n\nServer: {settings.server_name} ({settings.server_group})\n"
        f"{host_line}Server ID: {settings.server_id}\n\nCPU STATUS\nCPU Utilization: {reading('utilization_pct', '%')}\n"
        f"CPU Temperature: {reading('temperature_c', '°C')}\nState: {state} {STATE_ICONS.get(state, '')}\n"
    )
    if plan:
        text += (
            f"\nRULE & ACTION\nRule: {plan['rule_id']}\nDuration: {plan['duration_seconds']:.1f} seconds\n"
            f"Agent Analysis: {plan['explanation']}\nRecommended Action: {plan['recommended_action']}\n"
        )
    if components is not None:
        text += "\nCOMPONENT STATUS\n"
        labels = {"RAM": "Memory", "GPU": "Graphics", "PSU": "Power supply"}
        for entry in components:
            icon = STATE_ICONS.get(entry["state"], "")
            label = labels.get(entry["domain"], entry["domain"])
            if entry["domain"] == "GPU":
                label += f" ({entry['name']})"
            elif entry["domain"] == "PSU" and entry["name"] != "hardware":
                label += f" ({entry['name']})"
            line = f"{icon} {label} — {entry['state']}\n{entry['summary']}\n\n"
            if len(text) + len(line) > (1300 if storage is not None else 1850):
                text += "Additional components are listed in the component logs.\n"
                break
            text += line
    if storage is not None:
        storage_lines = ["", "STORAGE STATUS"]
        for drive in storage:
            drive_state = "UNKNOWN" if drive["state"] == "INITIALIZING" and drive["smart"] == "unavailable" else drive["state"]
            icon = STATE_ICONS.get(drive_state, "")
            line = (f"{icon} {drive['name']} ({drive['media']}) — {drive_state}\n"
                    f"SMART: {drive['smart']}  |  Temperature: {drive['temperature']}")
            if drive["reason"]:
                line += "\nReason: " + shorten(drive["reason"], width=130, placeholder="…")
            if len(text) + sum(len(item) + 1 for item in storage_lines) + len(line) > 1850:
                storage_lines.append("Additional drives are listed in the storage logs.")
                break
            storage_lines.append(line + "\n")
        text = text.rstrip() + "\n" + "\n".join(storage_lines) + "\n"
    if components is not None and storage is None:
        text += "\n"
    if startup:
        stamp = f"Checked: {timestamp.astimezone(timezone.utc):%d %b %Y · %H:%M:%S UTC}"
    else:
        stamp = f"Timestamp: {timestamp.isoformat()}"
    return text[:2000 - len(stamp)] + stamp


class NotificationAgent:
    def __init__(self, settings, logs, simulate):
        self.settings = settings
        self.logs = logs
        self.simulate = simulate
        self.pending = queue.Queue(maxsize=64)
        self.stop = Event()
        self.last = {}
        self.thread = None
        if settings.telegram_enabled and not simulate:
            for name in ("httpx", "httpcore"):
                logging.getLogger(name).setLevel(logging.WARNING)
            self.transport = TelegramClient(settings.telegram_bot_token.get_secret_value(),
                                            settings.telegram_chat_id)
            self.thread = Thread(target=self.deliver, name="telegram", daemon=True)
            self.thread.start()

    def record(self, key, severity, evidence, **result):
        self.logs.emit("notifications", "telegram_delivery", {"alert_key": key, **result},
                       severity=severity, observations=evidence)

    def submit(self, key, message, severity, evidence):
        if self.simulate:
            self.record(key, severity, evidence, delivery="simulated", message=message)
            return
        if not self.thread:
            self.record(key, severity, evidence, delivery="disabled")
            return
        now = monotonic()
        if key in self.last and now - self.last[key] < self.settings.telegram_alert_cooldown_seconds:
            self.record(key, severity, evidence, delivery="suppressed", reason="cooldown")
            return
        try:
            self.pending.put_nowait((key, message, severity, evidence))
            self.last[key] = now
            self.record(key, severity, evidence, delivery="queued")
        except queue.Full:
            self.record(key, severity, evidence, delivery="dropped", reason="delivery queue full")

    def deliver(self):
        try:
            while not self.stop.is_set():
                try:
                    key, message, severity, evidence = self.pending.get(timeout=0.25)
                except queue.Empty:
                    continue
                try:
                    result = self.transport.send(message, self.stop)
                except Exception as error:
                    result = {"delivery": "failed", "reason": type(error).__name__}
                self.record(key, severity, evidence, **result)
                self.stop.wait(result.get("backoff_seconds", 0))
        finally:
            self.transport.close()
            while True:
                try:
                    key, _, severity, evidence = self.pending.get_nowait()
                except queue.Empty:
                    break
                self.record(key, severity, evidence, delivery="cancelled", reason="agent shutdown")

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()
