"""Asynchronous, bounded Telegram delivery and event formatting."""
import logging
import queue
from threading import Event, Thread
from time import monotonic

from utils.report_image import render_report_image, render_report_pdf, send_incident_pdf
from utils.telegram import TelegramClient


STATE_ICONS = {
    "HEALTHY": "🟢", "WARNING": "🟠", "CRITICAL": "🔴",
    "UNKNOWN": "⚪", "INITIALIZING": "⚪", "RECOVERY": "🔵",
}


def format_alert(settings, title, state, timestamp, values, plan=None):
    def reading(key, unit):
        value = values.get(key)
        return f"{value:.1f}{unit}" if value is not None else "unavailable"

    text = (
        f"{title}\n\nServer: {settings.server_name} ({settings.server_group})\n"
        f"Server ID: {settings.server_id}\n\nCPU STATUS\nCPU Utilization: {reading('utilization_pct', '%')}\n"
        f"CPU Temperature: {reading('temperature_c', '°C')}\nState: {state} {STATE_ICONS.get(state, '')}\n"
    )
    if plan:
        text += (
            f"\nRULE & ACTION\nRule: {plan['rule_id']}\nDuration: {plan['duration_seconds']:.1f} seconds\n"
            f"Agent Analysis: {plan['explanation']}\nRecommended Action: {plan['recommended_action']}\n"
        )
    stamp = f"Timestamp: {settings.report_time(timestamp).isoformat()}"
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

    def submit(self, key, message, severity, evidence, *,
               parse_mode=None, report_html=None, report_image=None, report_pdf=None):
        if self.simulate:
            self.record(key, severity, evidence, delivery="simulated", message=message)
            return
        if not self.thread:
            if report_html and report_image:
                report_image.write_bytes(render_report_image(report_html))
            if report_html and report_pdf:
                report_pdf.write_bytes(render_report_pdf(report_html))
            preview = {"message": message, "parse_mode": parse_mode} if parse_mode else {}
            self.record(key, severity, evidence, delivery="disabled", **preview)
            return
        now = monotonic()
        if key in self.last and now - self.last[key] < self.settings.telegram_alert_cooldown_seconds:
            self.record(key, severity, evidence, delivery="suppressed", reason="cooldown")
            return
        try:
            self.pending.put_nowait((key, message, severity, evidence, parse_mode, report_html, report_image, report_pdf))
            self.last[key] = now
            self.record(key, severity, evidence, delivery="queued")
        except queue.Full:
            self.record(key, severity, evidence, delivery="dropped", reason="delivery queue full")

    def deliver(self):
        try:
            while not self.stop.is_set():
                try:
                    key, message, severity, evidence, parse_mode, report_html, report_image, report_pdf = self.pending.get(timeout=0.25)
                except queue.Empty:
                    continue
                try:
                    result = self.transport.send(message, self.stop, parse_mode=parse_mode)
                except Exception as error:
                    result = {"delivery": "failed", "reason": type(error).__name__}
                self.record(key, severity, evidence, format="text", **result)
                if self.stop.wait(result.get("backoff_seconds", 0)):
                    break
                if report_html:
                    try:
                        pdf = render_report_pdf(report_html)
                        if report_pdf:
                            report_pdf.write_bytes(pdf)
                        card = self.transport.send_report(pdf, self.stop)
                    except Exception as error:
                        card = {"delivery": "pdf_error", "reason": type(error).__name__}
                        detail = (str(error) if isinstance(error, FileNotFoundError)
                                  and str(error).startswith("Chromium is missing.") else type(error).__name__)
                        logging.getLogger(__name__).warning("Startup PDF failed: %s", detail)
                    self.record(key, severity, evidence, format="startup_pdf", **card)
                    if report_image:
                        try:
                            report_image.write_bytes(render_report_image(report_html))
                        except Exception as error:
                            logging.getLogger(__name__).warning("Startup PNG export failed: %s", type(error).__name__)
                    self.stop.wait(card.get("backoff_seconds", 0))
                elif self.settings.telegram_incident_images and result.get("delivery") == "sent":
                    card = send_incident_pdf(self.transport, self.stop, self.settings, message, severity, evidence)
                    if card:
                        self.record(key, severity, evidence, format="incident_pdf", **card)
        finally:
            self.transport.close()
            while True:
                try:
                    key, _, severity, evidence, _, _, _, _ = self.pending.get_nowait()
                except queue.Empty:
                    break
                self.record(key, severity, evidence, delivery="cancelled", reason="agent shutdown")

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()
