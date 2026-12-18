import re
import urllib.parse
from typing import List, Optional
import httpx
from bs4 import BeautifulSoup
from src.models.job import Job
from src.discovery.base import BaseJobScraper


class NaukriScraper(BaseJobScraper):
    """Scraper and parser for Naukri.com job listings."""

    BASE_URL = "https://www.naukri.com"
    API_URL = "https://www.naukri.com/jobapi/v3/search"

    def __init__(self):
        super().__init__(platform_name="naukri")
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
            "Clientid": "d3skt0p",
            "Appid": "109",
            "Systemid": "naukri"
        }

    def search_jobs(
        self,
        keywords: List[str],
        locations: List[str],
        limit: int = 25,
        experience_years: Optional[float] = None
    ) -> List[Job]:
        """Query Naukri for job listings and return normalized Job objects."""
        keyword_str = " ".join(keywords)
        location_str = locations[0] if locations else "India"
        jobs: List[Job] = []

        params = {
            "noOfResults": min(limit, 50),
            "urlType": "search_by_keyword",
            "searchType": "adv",
            "keyword": keyword_str,
            "location": location_str,
            "pageNo": 1,
            "seoKey": f"{keyword_str.replace(' ', '-')}-jobs-in-{location_str.replace(' ', '-')}"
        }

        if experience_years is not None:
            params["experience"] = int(experience_years)

        try:
            with httpx.Client(headers=self.headers, timeout=15.0, follow_redirects=True) as client:
                response = client.get(self.API_URL, params=params)
                if response.status_code == 200:
                    data = response.json()
                    job_details = data.get("jobDetails", [])
                    for item in job_details:
                        job_id = str(item.get("jobId", ""))
                        if not job_id:
                            continue
                        
                        title = item.get("title", "Unknown Title")
                        company = item.get("companyName", "Unknown Company")
                        desc = item.get("jobDescription", "")
                        # Parse HTML tags in description if present
                        if "<" in desc:
                            desc = BeautifulSoup(desc, "html.parser").get_text(separator=" ").strip()

                        tags = [t.get("label", "") for t in item.get("tagsAndSkills", []) if isinstance(t, dict)]
                        work_mode = "Onsite"
                        for placeholder in item.get("placeholders", []):
                            ph_type = placeholder.get("type", "")
                            ph_label = placeholder.get("label", "")
                            if ph_type == "wfhType" or "remote" in ph_label.lower():
                                work_mode = ph_label

                        job = Job(
                            platform="naukri",
                            external_job_id=f"naukri_{job_id}",
                            title=title,
                            company=company,
                            location=item.get("placeholders", [{}])[1].get("label", location_str) if len(item.get("placeholders", [])) > 1 else location_str,
                            work_mode=work_mode,
                            salary_raw=item.get("placeholders", [{}])[0].get("label", None) if item.get("placeholders") else None,
                            experience_required=f"{item.get('experience', {}).get('minYears', 0)}-{item.get('experience', {}).get('maxYears', 0)} years",
                            job_url=f"https://www.naukri.com{item.get('jdURL', '')}" if item.get('jdURL') else f"https://www.naukri.com/job-listings-{job_id}",
                            is_easy_apply=bool(item.get("isApplyable", True)),
                            description=desc,
                            skills_extracted=", ".join(tags) if tags else None,
                            posted_date=str(item.get("createdDate", ""))
                        )
                        jobs.append(job)
        except Exception as e:
            # Fallback log or error handling
            print(f"[NaukriScraper] Notice: Failed to fetch Naukri API: {e}")

        return jobs
