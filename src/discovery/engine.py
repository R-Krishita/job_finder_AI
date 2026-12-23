import logging
import re
from typing import List, Dict, Any
from sqlmodel import Session
from src.models.profile import CandidateProfile
from src.models.job import Job
from src.database.db import engine, upsert_job
from src.discovery.naukri import NaukriScraper
from src.discovery.multi_platform import MultiPlatformScraper
from src.discovery.jd_enrichment import exceeds_max_experience

logger = logging.getLogger(__name__)

NON_FULLTIME_PATTERN = re.compile(
    r"\b(intern|internship|trainee|apprentice|part[\s\-]?time|freelance|stipend)\b",
    re.IGNORECASE,
)


class JobDiscoveryEngine:
    """Orchestrates job searches across all configured platforms, applying filters and persisting to DB."""

    def __init__(self, profile: CandidateProfile):
        self.profile = profile
        self.scrapers = {
            "naukri": NaukriScraper(),
            "linkedin": MultiPlatformScraper("linkedin"),
            "indeed": MultiPlatformScraper("indeed"),
            "google": MultiPlatformScraper("google"),
            "glassdoor": MultiPlatformScraper("glassdoor"),
        }

    def _is_blacklisted(self, company_name: str) -> bool:
        norm = company_name.strip().lower()
        return any(banned.strip().lower() in norm for banned in self.profile.company_blacklist)

    def _matches_employment_type(self, job: Job) -> bool:
        """Filter out internships/part-time listings when only full-time roles are requested."""
        emp_types = [e.lower() for e in self.profile.job_preferences.employment_types]
        if emp_types == ["full-time"] or ("full-time" in emp_types and "internship" not in emp_types):
            if NON_FULLTIME_PATTERN.search(job.title or ""):
                return False
        return True

    def _is_disallowed_job(self, job: Job) -> bool:
        """Filter out blacklisted companies, non-full-time listings, >max YoE, and teaching/faculty roles."""
        if self._is_blacklisted(job.company) or not self._matches_employment_type(job):
            return True
        if self.profile.job_preferences.find_excluded_role_reason(job.title, job.company):
            return True
        max_exp = self.profile.job_preferences.max_experience_years
        if exceeds_max_experience(job, max_exp):
            return True
        return False

    def run_discovery(self, limit_per_source: int = 50) -> Dict[str, Any]:
        """Execute flexible discovery across Naukri, LinkedIn, and Indeed for priority locations."""
        titles = self.profile.job_preferences.target_titles
        locations = self.profile.job_preferences.preferred_locations
        min_exp = self.profile.job_preferences.min_experience_years

        # Prioritize Ahmedabad and Mumbai first; search top role keywords individually so queries stay broad
        priority_locations = [loc for loc in locations if loc.lower() != "remote"][:2] or ["India"]
        search_queries = titles[:3] if titles else ["Machine Learning"]

        discovered_jobs: Dict[str, Job] = {}
        filtered_out_count = 0

        for platform, scraper in self.scrapers.items():
            for loc in priority_locations:
                for query in search_queries:
                    logger.info(f"Scanning {platform} for '{query}' in '{loc}'...")
                    try:
                        platform_jobs = scraper.search_jobs(
                            keywords=[query],
                            locations=[loc],
                            limit=max(5, limit_per_source // max(1, len(priority_locations))),
                            experience_years=min_exp,
                        )
                        for job in platform_jobs:
                            if self._is_disallowed_job(job):
                                filtered_out_count += 1
                                continue
                            discovered_jobs[job.external_job_id] = job
                    except Exception as e:
                        logger.error(f"Failed scanning {platform} ({query} / {loc}): {e}")

        saved_count = 0
        with Session(engine) as session:
            for job in discovered_jobs.values():
                upsert_job(session, job)
                saved_count += 1

        return {
            "total_fetched": len(discovered_jobs) + filtered_out_count,
            "saved_to_db": saved_count,
            "filtered_out": filtered_out_count,
        }
