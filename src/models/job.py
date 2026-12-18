from datetime import datetime, timezone
from typing import Optional
from sqlmodel import SQLModel, Field


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Job(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    platform: str = Field(index=True)  # 'linkedin', 'naukri', 'indeed'
    external_job_id: str = Field(index=True, unique=True)
    title: str = Field(index=True)
    company: str = Field(index=True)
    location: str
    work_mode: str = "Onsite"  # 'Remote', 'Hybrid', 'Onsite'
    salary_raw: Optional[str] = None
    experience_required: Optional[str] = None
    job_url: str
    is_easy_apply: bool = False
    description: str
    skills_extracted: Optional[str] = None
    posted_date: Optional[str] = None
    created_at: datetime = Field(default_factory=utc_now)
