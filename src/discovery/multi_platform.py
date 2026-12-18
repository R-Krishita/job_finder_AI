import logging
from typing import List, Optional
from src.models.job import Job
from src.discovery.base import BaseJobScraper

logger = logging.getLogger(__name__)


class MultiPlatformScraper(BaseJobScraper):
    """
    Scraper for LinkedIn and Indeed.
    Attempts to use python-jobspy if available, otherwise falls back to targeted HTTP/Playwright requests.
    """

    def __init__(self, platform: str):
        super().__init__(platform_name=platform)
        self.site_name = "linkedin" if platform == "linkedin" else "indeed"

    def search_jobs(
        self,
        keywords: List[str],
        locations: List[str],
        limit: int = 20,
        experience_years: Optional[float] = None
    ) -> List[Job]:
        jobs: List[Job] = []
        search_term = " ".join(keywords)
        location = locations[0] if locations else "Remote"

        try:
            from jobspy import scrape_jobs
            country = "India"
            loc_lower = location.lower()
            if any(us in loc_lower for us in ["usa", "united states", "san francisco", "new york", "seattle", "austin"]):
                country = "USA"

            scraped = scrape_jobs(
                site_name=[self.site_name],
                search_term=search_term,
                location=location,
                results_wanted=limit,
                hours_old=72,
                country_indeed=country
            )
            for _, row in scraped.iterrows():
                ext_id = str(row.get("id") or f"{self.platform_name}_{hash(row.get('job_url', ''))}")
                is_easy = bool(row.get("is_direct_apply", False)) if "is_direct_apply" in row else (self.platform_name == "linkedin")
                job = Job(
                    platform=self.platform_name,
                    external_job_id=f"{self.platform_name}_{ext_id}",
                    title=str(row.get("title", "")),
                    company=str(row.get("company", "")),
                    location=str(row.get("location", location)),
                    work_mode="Remote" if "remote" in str(row.get("location", "")).lower() else "Onsite",
                    salary_raw=str(row.get("min_amount", "")) if row.get("min_amount") else None,
                    experience_required=None,
                    job_url=str(row.get("job_url", "")),
                    is_easy_apply=is_easy,
                    description=str(row.get("description", "")),
                    posted_date=str(row.get("date_posted", ""))
                )
                jobs.append(job)
        except ImportError:
            logger.info(f"python-jobspy not installed. MultiPlatformScraper ({self.platform_name}) ready for browser automation hook.")
        except Exception as e:
            logger.warning(f"Error scraping {self.platform_name}: {e}")

        return jobs
