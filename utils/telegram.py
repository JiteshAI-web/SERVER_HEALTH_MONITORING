"""Minimal Telegram transport with bounded retries and server-directed backoff."""
import math
import random

import httpx


class TelegramClient:
    def __init__(self, token, chat_id, transport=None):
        self.endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
        self.document_endpoint = self.endpoint.removesuffix("sendMessage") + "sendDocument"
        self.chat_id = chat_id
        self.client = httpx.Client(timeout=5, transport=transport)
        # HTTPX INFO logs include the request URL, which contains the token.

    def send(self, message, stop, *, parse_mode=None):
        payload = {"chat_id": self.chat_id, "text": message}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        return self._send(self.endpoint, stop, json=payload)

    def send_report(self, pdf, stop):
        return self._send(self.document_endpoint, stop, data={"chat_id": self.chat_id},
                          files={"document": ("server-health.pdf", pdf, "application/pdf")})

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
