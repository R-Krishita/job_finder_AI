import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional
from dateutil import parser as dateutil_parser
from sqlmodel import Session, select

from config.settings import settings
from src.ai.interview_prep import InterviewPrepCoach
from src.communications.calendar_sync import CalendarSync
from src.database.db import engine
from src.models import (
    Application,
    ApplicationStatus,
    ColdOutreach,
    CustomReminder,
    Interview,
    InterviewStatus,
    Job,
    OutreachStatus,
)
from src.models.profile import CandidateProfile
from src.notifications.notifier import NotificationDispatcher

logger = logging.getLogger(__name__)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class ReminderService:
    """
    Sends interactive Telegram reminders for:
    1. Applied companies needing status checks (form-like inline buttons)
    2. Cold email drafts waiting for approval or follow-up after sending
    3. 1-week advance Picture-Perfect Interview Prep packets
    """

    def __init__(self, profile: CandidateProfile):
        self.profile = profile
        self.notifier = NotificationDispatcher()
        self.prep_coach = InterviewPrepCoach(profile)
        self.calendar_sync = CalendarSync()

    def add_custom_reminder(
        self,
        title: str,
        due_str: str,
        notes: str = "",
        job_url: Optional[str] = None,
        application_id: Optional[int] = None,
        notify: bool = True,
    ) -> tuple[CustomReminder, str]:
        """Save a custom reminder, email its .ics Google Calendar invite, and confirm in Telegram."""
        ist = timezone(timedelta(hours=5, minutes=30))
        dt = dateutil_parser.parse(due_str, fuzzy=True, default=datetime(2027, 1, 1, 10, 0))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ist)
        dt_utc = dt.astimezone(timezone.utc)

        with Session(engine) as session:
            rem = CustomReminder(
                title=title.strip(),
                due_at=dt_utc,
                notes=notes.strip() or None,
                job_url=job_url,
                application_id=application_id,
            )
            session.add(rem)
            session.commit()
            session.refresh(rem)

            ics_path, cal_msg = self.calendar_sync.sync_reminder(
                title=rem.title,
                due_at=dt,
                notes=rem.notes or "",
                job_url=rem.job_url,
                reminder_id=rem.id,
            )
            rem.calendar_event_id = ics_path
            session.add(rem)
            session.commit()
            session.refresh(rem)

        if notify:
            self.notifier.notify_custom_reminder(
                title=rem.title,
                due_at=dt,
                notes=rem.notes,
                job_url=rem.job_url,
                application_id=rem.application_id,
                is_due_now=False,
                ics_path=rem.calendar_event_id,
            )
        return rem, cal_msg

    def run_all_reminders(self, force_followups: bool = False) -> Dict[str, int]:
        stats = {
            "app_followups": 0,
            "outreach_reminders": 0,
            "interview_prep_reminders": 0,
            "custom_reminders": 0,
        }
        now = datetime.now(timezone.utc)
        followup_cutoff = now - timedelta(days=settings.FOLLOWUP_REMINDER_DAYS)
        prep_window_end = now + timedelta(days=settings.INTERVIEW_PREP_REMINDER_DAYS)

        with Session(engine) as session:
            # 1. Applied job follow-up status forms
            app_stmt = select(Application, Job).join(Job).where(
                Application.status.in_([ApplicationStatus.SUBMITTED, ApplicationStatus.ASSESSMENT_SENT])
            )
            for app, job in session.exec(app_stmt).all():
                ref_time = _as_utc(app.last_reminded_at or app.submitted_at or app.updated_at)
                if force_followups or ref_time <= followup_cutoff:
                    self.notifier.notify_application_followup_form(job, app)
                    app.last_reminded_at = now
                    session.add(app)
                    stats["app_followups"] += 1

            # 2. Cold email outreach reminders (pending drafts OR sent emails awaiting reply)
            out_stmt = select(ColdOutreach, Job).join(Job).where(
                ColdOutreach.status.in_([OutreachStatus.AWAITING_APPROVAL, OutreachStatus.SENT])
            )
            for outreach, job in session.exec(out_stmt).all():
                if outreach.status == OutreachStatus.AWAITING_APPROVAL:
                    ref_time = _as_utc(outreach.last_reminded_at or outreach.created_at)
                    cutoff = now - timedelta(days=1)
                else:
                    ref_time = _as_utc(outreach.last_reminded_at or outreach.sent_at or outreach.updated_at)
                    cutoff = followup_cutoff

                if force_followups or ref_time <= cutoff:
                    self.notifier.notify_cold_email_followup(job, outreach)
                    outreach.last_reminded_at = now
                    session.add(outreach)
                    stats["outreach_reminders"] += 1

            # 3. 1-week advance Picture-Perfect Interview Prep reminders
            int_stmt = select(Interview).where(
                Interview.status.in_([InterviewStatus.CONFIRMED, InterviewStatus.RESCHEDULED]),
                Interview.prep_reminder_sent == False,  # noqa: E712
            )
            for interview in session.exec(int_stmt).all():
                if interview.scheduled_at is None:
                    continue
                sched_utc = _as_utc(interview.scheduled_at)
                if now <= sched_utc <= prep_window_end:
                    job = None
                    if interview.application_id:
                        app = session.get(Application, interview.application_id)
                        if app:
                            job = session.get(Job, app.job_id)

                    brief = interview.prep_brief or self.prep_coach.generate_prep_brief(interview, job)
                    interview.prep_brief = brief
                    if not interview.calendar_event_id:
                        ics_path, _ = self.calendar_sync.sync_interview(interview, prep_brief=brief)
                        if ics_path:
                            interview.calendar_event_id = ics_path

                    self.notifier.notify_interview_prep_reminder(
                        interview, brief, ics_path=interview.calendar_event_id
                    )
                    interview.prep_reminder_sent = True
                    session.add(interview)
                    stats["interview_prep_reminders"] += 1

            # 4. Due Custom Reminders (certifications, application deadlines, etc.)
            rem_stmt = select(CustomReminder).where(CustomReminder.sent == False)  # noqa: E712
            ist = timezone(timedelta(hours=5, minutes=30))
            for rem in session.exec(rem_stmt).all():
                if _as_utc(rem.due_at) <= now:
                    self.notifier.notify_custom_reminder(
                        title=rem.title,
                        due_at=_as_utc(rem.due_at).astimezone(ist),
                        notes=rem.notes,
                        job_url=rem.job_url,
                        application_id=rem.application_id,
                        is_due_now=True,
                        ics_path=rem.calendar_event_id,
                    )
                    rem.sent = True
                    rem.sent_at = now
                    session.add(rem)
                    stats["custom_reminders"] += 1

            session.commit()
        return stats
