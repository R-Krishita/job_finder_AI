from datetime import datetime, timezone
from enum import Enum
from typing import Optional
from sqlmodel import SQLModel, Field


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class InterviewStatus(str, Enum):
    CONFIRMED = "CONFIRMED"
    TENTATIVE = "TENTATIVE"
    RESCHEDULED = "RESCHEDULED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


class Interview(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    application_id: Optional[int] = Field(default=None, foreign_key="application.id", index=True)
    company: str = Field(index=True)
    role_title: Optional[str] = None
    interview_stage: str = "Technical Round"  # 'Screening', 'Technical', 'System Design', 'Manager', 'HR'
    scheduled_at: Optional[datetime] = Field(default=None, index=True)
    meeting_link: Optional[str] = None
    interviewer_name: Optional[str] = None
    interviewer_email: Optional[str] = None
    source_message_id: Optional[str] = Field(default=None, index=True)  # Email message id
    email_subject: Optional[str] = None
    email_snippet: Optional[str] = None
    calendar_event_id: Optional[str] = None
    prep_brief: Optional[str] = None
    prep_reminder_sent: bool = False
    status: InterviewStatus = Field(default=InterviewStatus.CONFIRMED)
    created_at: datetime = Field(default_factory=utc_now)


class ProcessedEmail(SQLModel, table=True):
    """Deduplication log of already-classified inbox Message-IDs so status alerts never repeat."""
    id: Optional[int] = Field(default=None, primary_key=True)
    message_id: str = Field(index=True, unique=True)
    category: str = Field(default="OTHER")
    company: Optional[str] = None
    subject: Optional[str] = None
    processed_at: datetime = Field(default_factory=utc_now)


class CustomReminder(SQLModel, table=True):
    """Scheduled personal reminders (e.g. certifications, application deadlines) with .ics & Telegram alerts."""
    id: Optional[int] = Field(default=None, primary_key=True)
    title: str
    due_at: datetime = Field(index=True)
    notes: Optional[str] = None
    job_url: Optional[str] = None
    application_id: Optional[int] = Field(default=None, foreign_key="application.id", index=True)
    calendar_event_id: Optional[str] = None
    sent: bool = Field(default=False, index=True)
    sent_at: Optional[datetime] = None
    created_at: datetime = Field(default_factory=utc_now)
