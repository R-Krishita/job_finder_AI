import logging
import math
import re
from typing import List, Optional
from urllib.parse import quote_plus
from src.models.job import Job
from src.discovery.base import BaseJobScraper
from src.discovery.jd_enrichment import extract_experience_required

logger = logging.getLogger(__name__)


def _clean_str(val) -> str:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("nan", "none", "null") else s


class MultiPlatformScraper(BaseJobScraper):
    """
    Scraper for LinkedIn, Indeed, Google Jobs, and Glassdoor via python-jobspy
    (plus authenticated Playwright fallback for LinkedIn).
    """

    def __init__(self, platform: str):
        super().__init__(platform_name=platform)
        self.site_name = platform.lower()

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

            scrape_kwargs = {
                "site_name": [self.site_name],
                "search_term": search_term,
                "location": location,
                "results_wanted": limit,
                "hours_old": 72,
                "country_indeed": country,
            }
            if self.site_name == "google":
                scrape_kwargs["google_search_term"] = f"{search_term} jobs in {location}"

            scraped = scrape_jobs(**scrape_kwargs)
            for _, row in scraped.iterrows():
                job_url = _clean_str(row.get("job_url"))
                direct_url = _clean_str(row.get("job_url_direct"))
                title_val = _clean_str(row.get("title"))
                if not title_val or not (job_url or direct_url):
                    continue
                company_val = _clean_str(row.get("company")) or "Unknown Company"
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
                    title=title_val,
                    company=company_val,
                    location=loc_text,
                    work_mode=work_mode,
                    salary_raw=salary_raw,
                    experience_required=_clean_str(row.get("experience_range")) or extract_experience_required(desc, title_val),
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

        if not jobs and self.site_name == "linkedin":
            jobs = self._search_linkedin_via_playwright(search_term, location, limit)

        return jobs

    def _search_linkedin_via_playwright(self, search_term: str, location: str, limit: int) -> List[Job]:
        """Fallback to authenticated Playwright Chrome session when jobspy hits LinkedIn 429 rate limits."""
        jobs: List[Job] = []
        url = f"https://www.linkedin.com/jobs/search/?keywords={quote_plus(search_term)}&location={quote_plus(location)}"
        try:
            from playwright.sync_api import sync_playwright
            from src.applier.browser import BrowserManager

            bm = BrowserManager()
            with sync_playwright() as pw:
                ctx = bm.launch_persistent_context(pw)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                bm.apply_stealth_to_page(page)
                try:
                    page.goto(url, timeout=30000, wait_until="domcontentloaded")
                    bm.human_delay(2.5, 4.0)
                    cards = page.locator("li.scaffold-layout__list-item, ul.jobs-search__results-list > li")
                    seen_ids = set()
                    for i in range(cards.count()):
                        if len(jobs) >= limit:
                            break
                        card = cards.nth(i)
                        try:
                            link_el = card.locator("a[href*='/jobs/view/']").first
                            if not link_el.count():
                                continue
                            href = link_el.get_attribute("href") or ""
                            m = re.search(r"/jobs/view/(\d+)", href)
                            if not m:
                                continue
                            job_id = m.group(1)
                            if job_id in seen_ids:
                                continue
                            seen_ids.add(job_id)

                            title = link_el.inner_text().strip().splitlines()[0]
                            comp_el = card.locator(".artdeco-entity-lockup__subtitle, .base-search-card__subtitle").first
                            company = comp_el.inner_text().strip() if comp_el.count() else "Unknown Company"
                            loc_el = card.locator(".artdeco-entity-lockup__caption, .job-search-card__location").first
                            loc_txt = loc_el.inner_text().strip() if loc_el.count() else location
                            wmode = "Remote" if "remote" in (loc_txt + title).lower() else ("Hybrid" if "hybrid" in loc_txt.lower() else "Onsite")

                            jobs.append(
                                Job(
                                    platform="linkedin",
                                    external_job_id=f"linkedin_{job_id}",
                                    title=title,
                                    company=company,
                                    location=loc_txt,
                                    work_mode=wmode,
                                    job_url=f"https://www.linkedin.com/jobs/view/{job_id}/",
                                    is_easy_apply=True,
                                    description=f"{title} at {company} ({loc_txt})",
                                )
                            )
                        except Exception:
                            continue
                finally:
                    ctx.close()
        except Exception as e:
            logger.warning(f"LinkedIn Playwright fallback skipped: {e}")
        return jobs
