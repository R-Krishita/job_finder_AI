from datetime import datetime, timezone
from enum import Enum
from typing import Optional
from sqlmodel import SQLModel, Field


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class OutreachStatus(str, Enum):
    DRAFTED = "DRAFTED"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    SENT = "SENT"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"


class ColdOutreach(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", index=True)
    recipient_email: str = Field(index=True)
    recipient_name: Optional[str] = None
    hr_phone: Optional[str] = None
    subject: str
    body: str
    attachment_path: Optional[str] = None
    cover_letter_text: Optional[str] = None
    cover_letter_path: Optional[str] = None
    status: OutreachStatus = Field(default=OutreachStatus.AWAITING_APPROVAL, index=True)
    sent_at: Optional[datetime] = None
    last_reminded_at: Optional[datetime] = None
    error_message: Optional[str] = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
