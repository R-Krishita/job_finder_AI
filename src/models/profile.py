import re
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field
import yaml
from pathlib import Path

DEFAULT_EXCLUDED_ROLE_KEYWORDS = [
    "faculty",
    "teacher",
    "teaching",
    "professor",
    "lecturer",
    "instructor",
    "mentor",
    "tutor",
    "trainer",
    "educator",
    "coach",
    "counselor",
    "academic",
    "curriculum",
    "school",
    "it infrastructure",
    "system administrator",
    "sysadmin",
    "network administrator",
    "administrator",
    "it admin",
    "admin",
    "it support",
    "technical support",
    "desktop support",
    "helpdesk",
    "help desk",
    "video creator",
    "video editor",
    "video producer",
    "content creator",
]


class PersonalInfo(BaseModel):
    full_name: str
    email: str
    phone: str
    city: str
    country: str
    headline: Optional[str] = None
    about: Optional[str] = None
    linkedin: Optional[str] = None
    github: Optional[str] = None
    portfolio: Optional[str] = None
    resume_pdf_path: Optional[str] = None


class JobPreferences(BaseModel):
    target_titles: List[str]
    preferred_locations: List[str]
    work_modes: List[str]
    employment_types: List[str] = Field(default_factory=lambda: ["Full-time"])
    flexible_matching: bool = True
    role_intent: Optional[str] = None
    excluded_role_keywords: List[str] = Field(default_factory=lambda: list(DEFAULT_EXCLUDED_ROLE_KEYWORDS))
    min_experience_years: float = 0.0
    max_experience_years: float = 10.0
    current_ctc_lpa: Optional[float] = None
    expected_min_ctc_lpa: Optional[float] = None
    currency: str = "INR"
    notice_period_days: int = 30
    serving_notice: bool = False
    open_to_relocation: bool = True

    def find_excluded_role_reason(self, title: str, company: str = "") -> Optional[str]:
        """Return matching exclusion keyword if job is a non-technical/teaching/faculty role."""
        keywords = self.excluded_role_keywords or DEFAULT_EXCLUDED_ROLE_KEYWORDS
        title_l = title or ""
        comp_l = company or ""
        for kw in keywords:
            pat = rf"\b{re.escape(kw.strip())}\b"
            if re.search(pat, title_l, re.IGNORECASE):
                return f"Excluded role keyword in title: '{kw}'"
            if kw.strip().lower() in ("school", "academy", "college", "university") and re.search(pat, comp_l, re.IGNORECASE):
                return f"Excluded institution type in company: '{kw}'"
        return None


class WorkAuthorization(BaseModel):
    citizenship: str
    requires_visa_sponsorship: bool = False
    authorized_to_work_in: List[str] = Field(default_factory=list)


class ExperienceItem(BaseModel):
    company: str
    title: str
    location: str
    start_date: str
    end_date: str
    current: bool = False
    highlights: List[str] = Field(default_factory=list)
    tech_stack: List[str] = Field(default_factory=list)


class EducationItem(BaseModel):
    degree: str
    institution: str
    location: str
    start_year: int
    graduation_year: int
    gpa: Optional[str] = None


class ProjectItem(BaseModel):
    name: str
    role_or_type: Optional[str] = None
    tech_stack: List[str] = Field(default_factory=list)
    highlights: List[str] = Field(default_factory=list)
    url: Optional[str] = None


class PublicationItem(BaseModel):
    title: str
    role: Optional[str] = None
    venue: Optional[str] = None
    published_date: Optional[str] = None
    summary: str
    url: Optional[str] = None


class ResponsibilityItem(BaseModel):
    organization: str
    role: str
    start_date: str
    end_date: str
    highlights: List[str] = Field(default_factory=list)


class CandidateProfile(BaseModel):
    personal_info: PersonalInfo
    job_preferences: JobPreferences
    work_authorization: WorkAuthorization
    skills: Dict[str, List[str]]
    experience: List[ExperienceItem]
    education: List[EducationItem]
    projects: List[ProjectItem] = Field(default_factory=list)
    publications: List[PublicationItem] = Field(default_factory=list)
    positions_of_responsibility: List[ResponsibilityItem] = Field(default_factory=list)
    screening_answers: Dict[str, Any] = Field(default_factory=dict)
    company_blacklist: List[str] = Field(default_factory=list)

    @classmethod
    def load_from_yaml(cls, path: str | Path) -> "CandidateProfile":
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        return cls(**data)
