import logging
import math
from typing import List, Optional
from src.models.job import Job
from src.discovery.base import BaseJobScraper

logger = logging.getLogger(__name__)


def _clean_str(val) -> str:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("nan", "none", "null") else s


class MultiPlatformScraper(BaseJobScraper):
    """
    Scraper for LinkedIn and Indeed via python-jobspy.
    """

    def __init__(self, platform: str):
        super().__init__(platform_name=platform)
        self.site_name = "linkedin" if platform == "linkedin" else "indeed"

    def search_jobs(
        self,
        keywords: List[str],
        locations: List[str],
        limit: int = 20,
        experience_years: Optional[float] = None,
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
                country_indeed=country,
            )
            for _, row in scraped.iterrows():
                job_url = _clean_str(row.get("job_url"))
                direct_url = _clean_str(row.get("job_url_direct"))
                ext_id = _clean_str(row.get("id")) or f"{self.platform_name}_{hash(job_url)}"
                loc_text = _clean_str(row.get("location")) or location
                wfh_type = _clean_str(row.get("work_from_home_type"))
                is_remote = row.get("is_remote") is True

                if is_remote or "remote" in loc_text.lower() or "remote" in wfh_type.lower():
                    work_mode = "Remote"
                elif "hybrid" in wfh_type.lower():
                    work_mode = "Hybrid"
                else:
                    work_mode = "Onsite"

                min_amt = _clean_str(row.get("min_amount"))
                max_amt = _clean_str(row.get("max_amount"))
                curr = _clean_str(row.get("currency"))
                salary_raw = f"{curr} {min_amt}-{max_amt}".strip(" -") if (min_amt or max_amt) else None

                desc = _clean_str(row.get("description"))
                emails = row.get("emails")
                if isinstance(emails, list) and emails:
                    desc = f"{desc}\nHR Contact Emails: {', '.join(str(e) for e in emails)}"
                elif _clean_str(emails):
                    desc = f"{desc}\nHR Contact Emails: {_clean_str(emails)}"

                job_type = _clean_str(row.get("job_type"))
                if job_type:
                    desc = f"Employment Type: {job_type}\n{desc}"

                # Prefer direct ATS URL only when non-Indeed/non-LinkedIn isn't needed; keep portal URL for Easy/Indeed Apply,
                # or store direct_url in description when distinct so user always has both.
                if direct_url and direct_url != job_url:
                    desc = f"{desc}\nDirect Apply URL: {direct_url}"

                is_easy = bool(row.get("is_direct_apply", False)) if "is_direct_apply" in row else (self.platform_name == "linkedin")
                job = Job(
                    platform=self.platform_name,
                    external_job_id=f"{self.platform_name}_{ext_id}",
                    title=_clean_str(row.get("title")),
                    company=_clean_str(row.get("company")),
                    location=loc_text,
                    work_mode=work_mode,
                    salary_raw=salary_raw,
                    experience_required=_clean_str(row.get("experience_range")) or None,
                    job_url=job_url or direct_url,
                    is_easy_apply=is_easy,
                    description=desc,
                    skills_extracted=_clean_str(row.get("skills")) or None,
                    posted_date=_clean_str(row.get("date_posted")) or None,
                )
                jobs.append(job)
        except ImportError:
            logger.info(f"python-jobspy not installed. MultiPlatformScraper ({self.platform_name}) ready for browser automation hook.")
        except Exception as e:
            logger.warning(f"Error scraping {self.platform_name}: {e}")

        return jobs
