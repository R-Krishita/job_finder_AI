import logging
import mimetypes
import smtplib
from email.message import EmailMessage
from pathlib import Path
from typing import List, Optional
from config.settings import settings

logger = logging.getLogger(__name__)


class EmailSender:
    """Sends approved cold emails and calendar invites over SMTP (Gmail App Password)."""

    def is_configured(self) -> bool:
        return bool(settings.SMTP_EMAIL and settings.SMTP_APP_PASSWORD)

    def send_email(
        self,
        to_email: str,
        subject: str,
        body: str,
        attachment_path: Optional[str] = None,
        extra_attachments: Optional[List[str]] = None,
    ) -> tuple[bool, str]:
        """Send an email over STARTTLS SMTP with optional PDF/ICS attachments."""
        if not self.is_configured():
            return (
                False,
                "SMTP_EMAIL / SMTP_APP_PASSWORD not set in .env (create a Google App Password to send emails).",
            )

        msg = EmailMessage()
        msg["From"] = settings.SMTP_EMAIL
        msg["To"] = to_email
        msg["Subject"] = subject
        msg.set_content(body)

        paths = []
        if attachment_path:
            paths.append(attachment_path)
        if extra_attachments:
            paths.extend(extra_attachments)

        for raw_p in paths:
            p = Path(raw_p)
            if not p.is_file():
                continue
            ctype, _ = mimetypes.guess_type(str(p))
            if ctype and "/" in ctype:
                maintype, subtype = ctype.split("/", 1)
            elif p.suffix.lower() == ".ics":
                maintype, subtype = "text", "calendar"
            else:
                maintype, subtype = "application", "octet-stream"
            with open(p, "rb") as f:
                msg.add_attachment(f.read(), maintype=maintype, subtype=subtype, filename=p.name)

        try:
            with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=20) as server:
                server.starttls()
                server.login(settings.SMTP_EMAIL, settings.SMTP_APP_PASSWORD)
                server.send_message(msg)
            return True, f"Sent email to {to_email}"
        except Exception as e:
            logger.error(f"Failed sending email to {to_email}: {e}")
            return False, str(e)
