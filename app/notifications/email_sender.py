"""Email transport. Uses the standard library (smtplib in a worker thread), so
there is no extra dependency. Swap in an API-based provider by implementing
``EmailSender.send``."""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from email.message import EmailMessage
from typing import Protocol

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger(__name__)


class EmailSendError(Exception):
    """Delivery failed; ``permanent`` errors (e.g. invalid address) are not retried."""

    def __init__(self, message: str, *, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent


class EmailSender(Protocol):
    async def send(self, message: EmailMessage) -> None: ...


class ConsoleEmailSender:
    """Development fallback: logs the email instead of sending it."""

    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []

    async def send(self, message: EmailMessage) -> None:
        self.sent.append(message)
        log.info("email (console mode, not sent)", extra={"to": message["To"], "subject": message["Subject"]})


class SmtpEmailSender:
    def __init__(self, host: str, port: int, *, username: str | None, password: str | None,
                 security: str, timeout: float = 20.0) -> None:
        self.host, self.port, self.username, self.password = host, port, username, password
        self.security, self.timeout = security, timeout

    def _send_sync(self, message: EmailMessage) -> None:
        context = ssl.create_default_context()
        cls = smtplib.SMTP_SSL if self.security == "ssl" else smtplib.SMTP
        kwargs = {"context": context} if self.security == "ssl" else {}
        with cls(self.host, self.port, timeout=self.timeout, **kwargs) as smtp:
            if self.security == "starttls":
                smtp.starttls(context=context)
            if self.username:
                smtp.login(self.username, self.password or "")
            smtp.send_message(message)

    async def send(self, message: EmailMessage) -> None:
        try:
            await asyncio.to_thread(self._send_sync, message)
        except smtplib.SMTPRecipientsRefused as exc:
            raise EmailSendError(f"recipient refused: {exc.recipients}", permanent=True) from exc
        except smtplib.SMTPAuthenticationError as exc:
            raise EmailSendError("SMTP login failed (check SMTP_USERNAME / SMTP_PASSWORD)") from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise EmailSendError(f"SMTP error: {exc!r}") from exc


_console = ConsoleEmailSender()


def get_email_sender() -> EmailSender:
    s = get_settings()
    if s.email_provider == "smtp" and s.smtp_host:
        return SmtpEmailSender(
            s.smtp_host, s.smtp_port, username=s.smtp_username,
            password=s.smtp_password.get_secret_value() if s.smtp_password else None,
            security=s.smtp_security,
        )
    return _console
