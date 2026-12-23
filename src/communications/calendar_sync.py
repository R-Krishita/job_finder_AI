import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Tuple
from config.settings import settings
from src.communications.email_sender import EmailSender
from src.models import Interview

logger = logging.getLogger(__name__)


def _ics_escape(text: str) -> str:
    return (
        (text or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


class CalendarSync:
    """
    Creates RFC 5545 .ics calendar events with a 1-week advance reminder (-P7D),
    1-day, and 1-hour alarms, and emails the invite to the user's Gmail/Google Calendar.
    """

    def __init__(self):
        self.calendar_dir = Path("./storage/calendar")
        self.calendar_dir.mkdir(parents=True, exist_ok=True)
        self.email_sender = EmailSender()

    def _write_ics(
        self,
        uid: str,
        dt_start: datetime,
        summary: str,
        location: str,
        description: str,
        filename: str,
        duration_minutes: int = 60,
        alarms: tuple[tuple[str, str], ...] = (
            ("-P7D", "1-Week Reminder"),
            ("-P1D", "Tomorrow"),
            ("-PT1H", "In 1 hour"),
        ),
    ) -> Path:
        if dt_start.tzinfo is None:
            dt_start = dt_start.replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))
        dt_utc = dt_start.astimezone(timezone.utc)
        dt_end_utc = dt_utc + timedelta(minutes=duration_minutes)
        now_utc = datetime.now(timezone.utc)

        lines = [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Job Finder AI//Calendar Sync//EN",
            "CALSCALE:GREGORIAN",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTAMP:{now_utc.strftime('%Y%m%dT%H%M%SZ')}",
            f"DTSTART:{dt_utc.strftime('%Y%m%dT%H%M%SZ')}",
            f"DTEND:{dt_end_utc.strftime('%Y%m%dT%H%M%SZ')}",
            f"SUMMARY:{_ics_escape(summary)}",
            f"LOCATION:{_ics_escape(location)}",
            f"DESCRIPTION:{_ics_escape(description[:3500])}",
            "STATUS:CONFIRMED",
        ]
        for trigger, prefix in alarms:
            lines.extend([
                "BEGIN:VALARM",
                f"TRIGGER:{trigger}",
                "ACTION:DISPLAY",
                f"DESCRIPTION:{prefix}: {_ics_escape(summary)}",
                "END:VALARM",
            ])
        lines.extend(["END:VEVENT", "END:VCALENDAR", ""])

        ics_path = self.calendar_dir / filename
        ics_path.write_text("\r\n".join(lines), encoding="utf-8")
        return ics_path

    def build_ics_file(
        self,
        interview: Interview,
        prep_brief: str = "",
        duration_minutes: int = 60,
    ) -> Optional[Path]:
        """Generate an .ics file for the scheduled interview. Returns file Path."""
        if not interview.scheduled_at:
            return None

        uid = f"interview-{interview.id or uuid.uuid4().hex}@job-finder-ai"
        summary = f"Interview: {interview.company} — {interview.role_title or 'Role'} ({interview.interview_stage})"
        location = interview.meeting_link or "See invite email"
        desc = f"Meeting Link: {location}\n\n{prep_brief}".strip()
        safe_comp = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in interview.company)[:25]
        return self._write_ics(
            uid=uid,
            dt_start=interview.scheduled_at,
            summary=summary,
            location=location,
            description=desc,
            filename=f"interview_{interview.id or 'new'}_{safe_comp}.ics",
            duration_minutes=duration_minutes,
            alarms=(
                ("-P7D", "1-Week Interview Prep Reminder"),
                ("-P1D", "Tomorrow"),
                ("-PT1H", "In 1 hour"),
            ),
        )

    def sync_reminder(
        self,
        title: str,
        due_at: datetime,
        notes: str = "",
        job_url: Optional[str] = None,
        reminder_id: Optional[int] = None,
    ) -> Tuple[str, str]:
        """Create a Google Calendar .ics event for a deadline/task reminder and email it to Gmail."""
        safe_name = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in title)[:30]
        uid = f"reminder-{reminder_id or uuid.uuid4().hex}@job-finder-ai"
        desc = f"{notes}\n\nLink: {job_url or 'N/A'}".strip()
        ics_path = self._write_ics(
            uid=uid,
            dt_start=due_at,
            summary=f"Reminder: {title}",
            location=job_url or "Job Finder AI",
            description=desc,
            filename=f"reminder_{reminder_id or 'task'}_{safe_name}.ics",
            duration_minutes=45,
            alarms=(
                ("-P7D", "1 Week Before Deadline"),
                ("-P1D", "Tomorrow"),
                ("-PT0M", "Due Now"),
            ),
        )
        if not self.email_sender.is_configured():
            return str(ics_path), f"Saved .ics reminder ({ics_path.name})."

        when_str = due_at.strftime("%a, %d %b %Y %I:%M %p")
        ok, detail = self.email_sender.send_email(
            to_email=settings.SMTP_EMAIL,
            subject=f"⏰ Calendar Reminder: {title} ({when_str})",
            body=f"Scheduled Reminder: {title}\nWhen: {when_str} IST\n\n{desc}\n\nTap 'Add to Calendar' or open the attached .ics file.",
            attachment_path=str(ics_path),
        )
        return str(ics_path), (f"Calendar invite emailed to {settings.SMTP_EMAIL}" if ok else detail)

    def sync_interview(self, interview: Interview, prep_brief: str = "") -> Tuple[Optional[str], str]:
        """
        Generate the .ics calendar invite (with 1-week reminder) and email it to the user's Gmail
        so Google Calendar adds the event automatically. Returns (ics_path_str, status_msg).
        """
        ics_path = self.build_ics_file(interview, prep_brief=prep_brief)
        if not ics_path:
            return None, "No exact date/time parsed yet; skipped calendar invite."

        if not self.email_sender.is_configured():
            return str(ics_path), f"Saved .ics invite ({ics_path.name}); SMTP not configured to email invite."

        when_str = interview.scheduled_at.strftime("%a, %d %b %Y %I:%M %p") if interview.scheduled_at else "Scheduled"
        subject = f"📅 Calendar Invite: {interview.company} Interview ({when_str})"
        body = (
            f"Interview scheduled with {interview.company} for {interview.role_title or 'Technical Role'} "
            f"({interview.interview_stage}).\n"
            f"When: {when_str}\n"
            f"Link: {interview.meeting_link or 'See details'}\n\n"
            f"Open the attached .ics file (or click Add to Calendar in Gmail) — it includes a 1-week advance reminder.\n\n"
            f"--- INTERVIEW PREP BRIEF ---\n{prep_brief}"
        )
        ok, detail = self.email_sender.send_email(
            to_email=settings.SMTP_EMAIL,
            subject=subject,
            body=body,
            attachment_path=str(ics_path),
        )
        return str(ics_path), (f"Calendar invite emailed to {settings.SMTP_EMAIL}" if ok else detail)
