"""Minimal Telegram transport with bounded retries, media upload, and update polling."""
import json
import math
import random

import httpx


class TelegramConflictError(RuntimeError):
    """Raised when another poller is already calling getUpdates for this bot token."""


class TelegramClient:
    def __init__(self, token, chat_id, transport=None):
        base = f"https://api.telegram.org/bot{token}/"
        self.base = base
        self.endpoint = base + "sendMessage"
        self.photo_endpoint = base + "sendPhoto"
        self.document_endpoint = base + "sendDocument"
        self.updates_endpoint = base + "getUpdates"
        self.callback_endpoint = base + "answerCallbackQuery"
        self.chat_id = chat_id
        self.client = httpx.Client(timeout=10, transport=transport)
        self.poll_client = httpx.Client(timeout=30, transport=transport)
        # HTTPX INFO logs include the request URL, which contains the token.

    def send(self, message, stop, *, parse_mode=None, reply_markup=None):
        payload = {"chat_id": self.chat_id, "text": message}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._send(self.endpoint, stop, json=payload)

    def send_photo(self, image, stop, *, caption=None, parse_mode=None, reply_markup=None,
                   filename="server-health.png"):
        data = {"chat_id": self.chat_id}
        if caption:
            data["caption"] = caption
        if parse_mode:
            data["parse_mode"] = parse_mode
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup)
        return self._send(
            self.photo_endpoint, stop, data=data,
            files={"photo": (filename, image, "image/png")},
        )

    def send_report(self, pdf, stop, *, filename="server-health.pdf", caption=None, parse_mode=None,
                    content_type="application/pdf"):
        data = {"chat_id": self.chat_id}
        if caption:
            data["caption"] = caption
        if parse_mode:
            data["parse_mode"] = parse_mode
        return self._send(
            self.document_endpoint, stop, data=data,
            files={"document": (filename, pdf, content_type)},
        )

    def get_updates(self, offset=None, *, timeout=20, allowed_updates=("callback_query", "message")):
        payload = {"timeout": timeout, "allowed_updates": list(allowed_updates)}
        if offset is not None:
            payload["offset"] = offset
        response = self.poll_client.post(self.updates_endpoint, json=payload)
        if response.status_code == 409:
            raise TelegramConflictError("Another Telegram poller is active")
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict) or not body.get("ok"):
            return []
        result = body.get("result")
        return result if isinstance(result, list) else []

    def answer_callback_query(self, callback_query_id, *, text=None, show_alert=False):
        payload = {"callback_query_id": callback_query_id, "show_alert": show_alert}
        if text:
            payload["text"] = text[:200]
        try:
            self.client.post(self.callback_endpoint, json=payload)
        except httpx.HTTPError:
            pass

    def _send(self, endpoint, stop, **payload):
        for attempt in range(1, 4):
            try:
                response = self.client.post(endpoint, **payload)
                status = response.status_code
                try:
                    parsed = response.json()
                    body = parsed if isinstance(parsed, dict) else {}
                except ValueError:
                    body = {}
                if response.is_success and body.get("ok") is True:
                    return {"delivery": "sent", "attempts": attempt}
                parameters = body.get("parameters")
                retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
                retry_after = retry_after or response.headers.get("Retry-After")
                retryable = status in {408, 429} or status >= 500
                reason = f"HTTP {status}"
            except httpx.HTTPError as error:
                status, retryable, retry_after, reason = None, True, None, type(error).__name__
            delay = 2 ** (attempt - 1) + random.random()
            if status == 429:
                try:
                    requested = float(retry_after)
                    if math.isfinite(requested):
                        delay = max(delay, requested)
                except (TypeError, ValueError):
                    pass
            if not retryable or attempt == 3:
                return {"delivery": "failed", "attempts": attempt, "reason": reason,
                        "backoff_seconds": delay if status == 429 else 0}
            if stop.wait(delay):
                return {"delivery": "cancelled", "attempts": attempt, "reason": reason}
        raise AssertionError("retry loop exhausted")

    def close(self):
        self.client.close()
        self.poll_client.close()
