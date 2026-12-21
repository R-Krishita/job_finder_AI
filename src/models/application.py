from datetime import datetime, timezone
from enum import Enum
from typing import Optional
from sqlmodel import SQLModel, Field


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class ApplicationStatus(str, Enum):
    QUEUED = "QUEUED"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    SUBMITTED = "SUBMITTED"
    REJECTED = "REJECTED"
    ASSESSMENT_SENT = "ASSESSMENT_SENT"
    INTERVIEW_SCHEDULED = "INTERVIEW_SCHEDULED"
    OFFER = "OFFER"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"


class Application(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    job_id: int = Field(foreign_key="job.id", index=True)
    status: ApplicationStatus = Field(default=ApplicationStatus.QUEUED, index=True)
    fit_score: float = Field(default=0.0)
    fit_analysis: Optional[str] = None  # JSON string with strengths, gaps, reasoning
    tailored_resume_path: Optional[str] = None
    screening_qa_json: Optional[str] = None  # JSON snapshot of answers to platform questions
    submission_screenshot: Optional[str] = None  # Captured page snapshot before/after apply
    submitted_at: Optional[datetime] = None
    last_reminded_at: Optional[datetime] = None
    notes: Optional[str] = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
