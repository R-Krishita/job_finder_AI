import email
import imaplib
import logging
import re
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.utils import parseaddr
from typing import List, Dict, Optional
from bs4 import BeautifulSoup
from dateutil import parser as dateutil_parser
from sqlmodel import Session, select

from config.settings import settings
from src.ai.interview_prep import InterviewPrepCoach
from src.communications.calendar_sync import CalendarSync
from src.communications.intent_parser import EmailIntentParser
from src.database.db import record_interview
from src.models import (
    Interview,
    InterviewStatus,
    ProcessedEmail,
    Application,
    ApplicationStatus,
    Job,
    ColdOutreach,
    OutreachStatus,
)
from src.models.profile import CandidateProfile

logger = logging.getLogger(__name__)


def _decode_mime_header(raw_val: Optional[str]) -> str:
    if not raw_val:
        return ""
    parts = decode_header(raw_val)
    decoded = []
    for chunk, charset in parts:
        if isinstance(chunk, bytes):
            decoded.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            decoded.append(chunk)
    return "".join(decoded).strip()


def _extract_email_body(msg: email.message.Message) -> str:
    plain_parts: List[str] = []
    html_parts: List[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            cdisp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in cdisp:
                continue
            ctype = part.get_content_type()
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                plain_parts.append(text)
            elif ctype == "text/html":
                html_parts.append(text)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            text = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(text)
            else:
                plain_parts.append(text)

    if plain_parts:
        return "\n".join(plain_parts).strip()
    if html_parts:
        return BeautifulSoup("\n".join(html_parts), "html.parser").get_text(separator="\n", strip=True)
    return ""


class EmailMonitor:
    """Monitors Gmail over IMAP (using App Password) for interview schedules, assessments, and rejections."""

    JOB_REPLY_KEYWORDS = (
        "interview",
        "shortlisted",
        "assessment",
        "hackerrank",
        "codility",
        "schedule",
        "calendly",
        "meet.google.com",
        "zoom.us",
        "teams.microsoft.com",
        "application",
        "applying",
        "under review",
        "moving forward",
        "next step",
        "reviewing",
        "regret",
        "unfortunately",
        "offer",
        "mailer-daemon",
        "delivery status notification",
        "address not found",
        "undeliverable",
        "quota exceeded",
    )

    def __init__(self, profile: Optional[CandidateProfile] = None):
        self.parser = EmailIntentParser()
        self.profile = profile
        self.calendar_sync = CalendarSync()

    @staticmethod
    def _parse_scheduled_dt(raw_dt: Optional[str]) -> Optional[datetime]:
        if not raw_dt:
            return None
        try:
            dt = dateutil_parser.parse(raw_dt, fuzzy=True)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))
            return dt.astimezone(timezone.utc)
        except Exception:
            return None

    def _find_matching_job_and_app(
        self,
        session: Session,
        company: Optional[str],
        sender_email: str,
    ) -> tuple[Optional[Application], Optional[Job]]:
        if company:
            stmt = select(Application, Job).join(Job).where(Job.company.ilike(f"%{company}%"))
            res = session.exec(stmt).first()
            if res:
                return res

        # Try matching via ColdOutreach recipient email or domain
        if sender_email and "@" in sender_email:
            domain = sender_email.split("@", 1)[1].lower()
            if domain not in ("gmail.com", "yahoo.com", "outlook.com", "hotmail.com"):
                out_stmt = select(ColdOutreach, Job).join(Job).where(
                    ColdOutreach.recipient_email.ilike(f"%@{domain}%")
                )
                out_res = session.exec(out_stmt).first()
                if out_res:
                    _, job = out_res
                    app = session.exec(select(Application).where(Application.job_id == job.id)).first()
                    return app, job
        return None, None

    def _handle_bounce_message(
        self,
        session: Session,
        sender_addr: str,
        subject: str,
        body: str,
        summary: Dict[str, list],
    ) -> bool:
        """Detect SMTP delivery bounces, mark ColdOutreach as FAILED, and return True if handled."""
        haystack = f"{sender_addr}\n{subject}\n{body[:1800]}".lower()
        is_bounce = (
            "mailer-daemon" in sender_addr.lower()
            or "postmaster@" in sender_addr.lower()
            or any(sig in haystack for sig in ("delivery status notification", "address not found", "550 5.1.1", "552 5.2.2", "quota exceeded"))
        )
        if not is_bounce:
            return False

        candidates = re.findall(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", body)
        own = (settings.SMTP_EMAIL or "").lower()
        bad_emails = [
            e.lower() for e in candidates
            if e.lower() != own and "googlemail.com" not in e.lower() and "mailer-daemon" not in e.lower()
        ]
        reason = "Mailbox full / Quota exceeded (552 5.2.2)" if "quota exceeded" in haystack or "552 5.2.2" in haystack else "Undeliverable / Address not found (550 5.1.1)"

        from src.notifications.notifier import NotificationDispatcher
        notifier = NotificationDispatcher()
        now = datetime.now(timezone.utc)

        for target_email in dict.fromkeys(bad_emails):
            matches = session.exec(
                select(ColdOutreach, Job).join(Job).where(ColdOutreach.recipient_email.ilike(target_email))
            ).all()
            for out_rec, job_rec in matches:
                if out_rec.status == OutreachStatus.FAILED and (out_rec.error_message or "").startswith("Bounced:"):
                    continue
                out_rec.status = OutreachStatus.FAILED
                out_rec.error_message = f"Bounced: {reason}"
                out_rec.updated_at = now
                session.add(out_rec)
                session.commit()
                summary.setdefault("bounces", []).append({"outreach_id": out_rec.id, "email": target_email, "reason": reason})
                notifier.send_telegram_message(
                    f"⚠️ <b>COLD EMAIL BOUNCED (#{out_rec.id})</b>\n\n"
                    f"🏢 <b>Company:</b> {job_rec.company}\n"
                    f"💼 <b>Role:</b> {job_rec.title}\n"
                    f"✉️ <b>To:</b> {target_email}\n"
                    f"❗ <b>Reason:</b> {reason}\n\n"
                    f"Use the company's career form directly if available:\n🔗 {job_rec.job_url}",
                    channel="outreach",
                )
        return True

    def scan_inbox_messages(self, emails: List[Dict[str, str]], session: Session) -> Dict[str, list]:
        """Classify a batch of email dicts using full body, update Application/Interview DB, and sync Calendar."""
        summary: Dict[str, list] = {
            "interviews": [],
            "assessments": [],
            "proceeding": [],
            "in_review": [],
            "rejections": [],
            "bounces": [],
            "updates": [],
        }
        now = datetime.now(timezone.utc)

        for email_msg in emails:
            subject = email_msg.get("subject", "")
            sender = email_msg.get("sender", "")
            body = email_msg.get("body", "")
            msg_id = email_msg.get("id", f"msg_{hash(subject + sender)}")

            # Skip self-sent emails (e.g. cold emails or calendar invites we sent)
            _, sender_addr = parseaddr(sender)
            if settings.SMTP_EMAIL and sender_addr.lower() == settings.SMTP_EMAIL.lower():
                continue

            if self._handle_bounce_message(session, sender_addr, subject, body, summary):
                continue

            # Deduplicate already-processed message IDs across both Interview and ProcessedEmail
            if session.exec(select(ProcessedEmail).where(ProcessedEmail.message_id == msg_id)).first():
                continue
            if session.exec(select(Interview).where(Interview.source_message_id == msg_id)).first():
                continue

            classification = self.parser.parse(subject, sender, body)
            app, job = self._find_matching_job_and_app(session, classification.company, sender_addr)
            comp_label = classification.company or (job.company if job else "Company")
            role_label = classification.role or (job.title if job else None)
            note_summary = classification.action_required or subject[:120]

            session.add(
                ProcessedEmail(
                    message_id=msg_id,
                    category=classification.category,
                    company=comp_label[:120] if comp_label else None,
                    subject=subject[:200],
                    processed_at=now,
                )
            )
            session.commit()

            if classification.category == "INTERVIEW_INVITATION":
                logger.info(f"Interview detected from {comp_label} for {role_label}!")
                if app:
                    app.status = ApplicationStatus.INTERVIEW_SCHEDULED
                    app.updated_at = now
                    session.add(app)

                scheduled_dt = self._parse_scheduled_dt(classification.scheduled_datetime)
                interview = Interview(
                    application_id=app.id if app else None,
                    company=comp_label,
                    role_title=role_label,
                    interview_stage=classification.interview_stage or "Technical Round",
                    scheduled_at=scheduled_dt,
                    meeting_link=classification.meeting_link,
                    interviewer_email=sender_addr or None,
                    source_message_id=msg_id,
                    email_subject=subject,
                    email_snippet=body[:300],
                    status=InterviewStatus.CONFIRMED,
                    created_at=now,
                )

                # Build Picture-Perfect Interview Prep Brief & Calendar Invite (.ics with 1-week reminder)
                if self.profile:
                    prep_brief = InterviewPrepCoach(self.profile).generate_prep_brief(interview, job)
                    interview.prep_brief = prep_brief
                else:
                    prep_brief = ""

                saved_interview = record_interview(session, interview)

                if saved_interview.scheduled_at:
                    ics_path, _ = self.calendar_sync.sync_interview(saved_interview, prep_brief=prep_brief)
                    if ics_path:
                        saved_interview.calendar_event_id = ics_path
                        session.add(saved_interview)
                        session.commit()
                        session.refresh(saved_interview)

                summary["interviews"].append(saved_interview)

            elif classification.category == "ASSESSMENT":
                if app:
                    app.status = ApplicationStatus.ASSESSMENT_SENT
                    app.notes = f"Assessment: {note_summary[:140]}"
                    app.updated_at = now
                    session.add(app)
                    session.commit()
                item = {
                    "category": "ASSESSMENT",
                    "company": comp_label,
                    "role": role_label,
                    "subject": subject,
                    "summary": note_summary,
                    "link": classification.meeting_link,
                }
                summary["assessments"].append(item)
                summary["updates"].append(item)

            elif classification.category == "PROCEEDING_FORWARD":
                if app:
                    app.notes = f"Moving forward: {note_summary[:140]}"
                    app.updated_at = now
                    session.add(app)
                    session.commit()
                item = {
                    "category": "PROCEEDING_FORWARD",
                    "company": comp_label,
                    "role": role_label,
                    "subject": subject,
                    "summary": note_summary,
                    "link": classification.meeting_link,
                }
                summary["proceeding"].append(item)
                summary["updates"].append(item)

            elif classification.category == "IN_REVIEW":
                if app:
                    app.notes = f"In review: {note_summary[:140]}"
                    app.updated_at = now
                    session.add(app)
                    session.commit()
                item = {
                    "category": "IN_REVIEW",
                    "company": comp_label,
                    "role": role_label,
                    "subject": subject,
                    "summary": note_summary,
                    "link": None,
                }
                summary["in_review"].append(item)
                summary["updates"].append(item)

            elif classification.category == "REJECTION":
                if app:
                    app.status = ApplicationStatus.REJECTED
                    app.notes = f"Rejection: {note_summary[:140]}"
                    app.updated_at = now
                    session.add(app)
                    session.commit()
                item = {
                    "category": "REJECTION",
                    "company": comp_label,
                    "role": role_label,
                    "subject": subject,
                    "summary": note_summary,
                    "link": None,
                }
                summary["rejections"].append(item)
                summary["updates"].append(item)

        return summary

    def scan_mock_inbox(self, sample_emails: List[Dict[str, str]], session: Session) -> List[Interview]:
        """Compatibility wrapper returning detected Interview records from a list of email dicts."""
        return self.scan_inbox_messages(sample_emails, session)["interviews"]

    def scan_live_gmail_imap(
        self,
        session: Session,
        lookback_days: int = 7,
        max_emails: int = 25,
    ) -> Dict[str, list]:
        """Fetch recent job-related emails from Gmail via IMAP using App Password and process them."""
        if not settings.SMTP_EMAIL or not settings.SMTP_APP_PASSWORD:
            raise RuntimeError("SMTP_EMAIL and SMTP_APP_PASSWORD must be configured in .env for IMAP scanning.")

        since_str = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%d-%b-%Y")
        fetched: List[Dict[str, str]] = []

        with imaplib.IMAP4_SSL(settings.IMAP_HOST, settings.IMAP_PORT) as mail:
            mail.login(settings.SMTP_EMAIL, settings.SMTP_APP_PASSWORD)
            mail.select("INBOX", readonly=True)
            status, data = mail.search(None, f'(SINCE "{since_str}")')
            if status != "OK" or not data or not data[0]:
                return {"interviews": [], "assessments": [], "rejections": [], "scanned": 0}

            msg_nums = data[0].split()[-max_emails:]
            for num in reversed(msg_nums):
                res_status, msg_data = mail.fetch(num, "(RFC822)")
                if res_status != "OK" or not msg_data:
                    continue
                raw_bytes = msg_data[0][1]
                if not isinstance(raw_bytes, bytes):
                    continue
                msg = email.message_from_bytes(raw_bytes)
                subject = _decode_mime_header(msg.get("Subject"))
                sender = _decode_mime_header(msg.get("From"))
                msg_id = (msg.get("Message-ID") or f"imap_{num.decode()}").strip()
                body = _extract_email_body(msg)

                combined_low = f"{sender}\n{subject}\n{body[:1500]}".lower()
                if any(kw in combined_low for kw in self.JOB_REPLY_KEYWORDS):
                    fetched.append({"id": msg_id, "subject": subject, "sender": sender, "body": body})

        summary = self.scan_inbox_messages(fetched, session)
        summary["scanned"] = len(fetched)
        return summary
