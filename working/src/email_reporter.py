"""Optional, rate-limited email reports for test/operations notifications.

Disabled by default. Configure SMTP credentials only through environment
variables; never commit them. Report bodies are redacted and size-limited.
"""
from __future__ import annotations

import asyncio
import os
import re
import smtplib
import time
from email.message import EmailMessage

_SECRET = re.compile(r"(?i)(token|secret|password|api[_-]?key)(\s*[:=]\s*)([^\s,;]+)")
_AUTH = re.compile(r"(?im)(authorization[ \t]*[:=][ \t]*)[^\r\n]+")
_URL_QUERY = re.compile(r"(https?://[^\s?]+)\?[^\s]+")


def redact(value: str, limit: int = 20000) -> str:
    text = _AUTH.sub(r"\1[REDACTED]", str(value or ""))
    text = _SECRET.sub(r"\1\2[REDACTED]", text)
    text = _URL_QUERY.sub(r"\1?[REDACTED]", text)
    return text[:limit]


class EmailReporter:
    def __init__(self, *, enabled=None, host=None, port=None, username=None,
                 password=None, sender=None, recipient=None, use_tls=None,
                 cooldown_seconds=900):
        self.enabled = (os.getenv("YOMIAGE_EMAIL_REPORTS_ENABLED", "false").lower() == "true"
                        if enabled is None else bool(enabled))
        self.host = host or os.getenv("YOMIAGE_SMTP_HOST", "")
        self.port = int(port or os.getenv("YOMIAGE_SMTP_PORT", "587"))
        self.username = username or os.getenv("YOMIAGE_SMTP_USERNAME", "")
        self.password = password or os.getenv("YOMIAGE_SMTP_PASSWORD", "")
        self.sender = sender or os.getenv("YOMIAGE_EMAIL_FROM", self.username)
        self.recipient = recipient or os.getenv("YOMIAGE_EMAIL_TO", "")
        self.use_tls = (os.getenv("YOMIAGE_SMTP_TLS", "true").lower() == "true"
                        if use_tls is None else bool(use_tls))
        self.cooldown_seconds = max(1, int(cooldown_seconds))
        self._last_sent: dict[str, float] = {}

    @property
    def configured(self) -> bool:
        return bool(self.enabled and self.host and self.sender and self.recipient)

    def build_message(self, subject: str, body: str) -> EmailMessage:
        message = EmailMessage()
        message["From"] = self.sender
        message["To"] = self.recipient
        message["Subject"] = redact(subject, 180).replace("\n", " ")
        message.set_content(redact(body))
        return message

    def send_sync(self, subject: str, body: str, *, key: str | None = None) -> bool:
        if not self.configured:
            return False
        now = time.monotonic()
        cooldown_key = key or subject
        if now - self._last_sent.get(cooldown_key, -1e18) < self.cooldown_seconds:
            return False
        message = self.build_message(subject, body)
        with smtplib.SMTP(self.host, self.port, timeout=15) as smtp:
            if self.use_tls:
                smtp.starttls()
            if self.username:
                smtp.login(self.username, self.password)
            smtp.send_message(message)
        self._last_sent[cooldown_key] = now
        return True

    async def send(self, subject: str, body: str, *, key: str | None = None) -> bool:
        return await asyncio.to_thread(self.send_sync, subject, body, key=key)
