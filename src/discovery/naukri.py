import logging
import re
from typing import List, Optional
import httpx
from bs4 import BeautifulSoup
from src.models.job import Job
from src.discovery.base import BaseJobScraper
from src.discovery.jd_enrichment import extract_experience_required

logger = logging.getLogger(__name__)


class NaukriScraper(BaseJobScraper):
    """Scraper and parser for Naukri.com job listings (HTTP API with Playwright fallback)."""

    BASE_URL = "https://www.naukri.com"
    API_URL = "https://www.naukri.com/jobapi/v3/search"

    def __init__(self):
        super().__init__(platform_name="naukri")
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
            "Clientid": "d3skt0p",
            "Appid": "109",
            "Systemid": "naukri",
        }

    def _search_via_playwright(
        self,
        keyword_str: str,
        location_str: str,
        limit: int,
        experience_years: Optional[float],
    ) -> List[Job]:
        """Scrape Naukri search results via persistent Playwright browser when API blocks/returns 0."""
        jobs: List[Job] = []
        kw_slug = re.sub(r"[^a-z0-9]+", "-", keyword_str.lower()).strip("-")
        loc_slug = re.sub(r"[^a-z0-9]+", "-", location_str.lower()).strip("-")
        search_url = f"{self.BASE_URL}/{kw_slug}-jobs-in-{loc_slug}"
        if experience_years is not None:
            search_url += f"?experience={int(experience_years)}"

        try:
            from playwright.sync_api import sync_playwright
            from src.applier.browser import BrowserManager

            bm = BrowserManager()
            with sync_playwright() as pw:
                ctx = bm.launch_persistent_context(pw)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                bm.apply_stealth_to_page(page)
                try:
                    page.goto(search_url, timeout=30000, wait_until="domcontentloaded")
                    bm.human_delay(2.5, 4.0)
                    cards = page.locator(".srp-jobtuple-wrapper, .cust-job-tuple, article.jobTuple")
                    total_cards = cards.count()
                    seen_ids = set()
                    for i in range(total_cards):
                        if len(jobs) >= limit:
                            break
                        card = cards.nth(i)
                        try:
                            title_el = card.locator("a.title, a.jobTitle, h2 a").first
                            if not title_el.count():
                                continue
                            title = title_el.inner_text().strip()
                            href = title_el.get_attribute("href") or ""
                            job_url = href if href.startswith("http") else f"{self.BASE_URL}{href}"

                            job_id = card.get_attribute("data-job-id") or ""
                            if not job_id:
                                m = re.search(r"-(\d{6,})(?:\?|$)", job_url)
                                job_id = m.group(1) if m else str(abs(hash(job_url)))
                            if job_id in seen_ids:
                                continue
                            seen_ids.add(job_id)

                            comp_el = card.locator("a.comp-name, .comp-dtls-wrap a, .subTitle")
                            company = comp_el.first.inner_text().strip() if comp_el.count() else "Unknown Company"

                            loc_el = card.locator(".locWdth, .loc-wrap, span[title*='Location']")
                            loc_txt = loc_el.first.inner_text().strip() if loc_el.count() else location_str

                            exp_el = card.locator(".expwdth, .exp-wrap")
                            exp_txt = exp_el.first.inner_text().strip() if exp_el.count() else None

                            sal_el = card.locator(".sal-wrap, .salary")
                            sal_txt = sal_el.first.inner_text().strip() if sal_el.count() else None

                            desc_el = card.locator(".job-desc, .row4")
                            desc = desc_el.first.inner_text().strip() if desc_el.count() else card.inner_text().strip()

                            tags = [
                                card.locator("ul.tags-gt li, .dot-gt").nth(j).inner_text().strip()
                                for j in range(min(8, card.locator("ul.tags-gt li, .dot-gt").count()))
                            ]
                            tags = [t for t in tags if t]
                            if tags:
                                desc = f"{desc}\nSkills: {', '.join(tags)}"

                            wmode = "Remote" if "remote" in (loc_txt + title).lower() else ("Hybrid" if "hybrid" in (loc_txt + desc).lower() else "Onsite")
                            jobs.append(
                                Job(
                                    platform="naukri",
                                    external_job_id=f"naukri_{job_id}",
                                    title=title,
                                    company=company,
                                    location=loc_txt,
                                    work_mode=wmode,
                                    salary_raw=sal_txt,
                                    experience_required=exp_txt or extract_experience_required(desc, title),
                                    job_url=job_url,
                                    is_easy_apply=True,
                                    description=desc,
                                    skills_extracted=", ".join(tags) if tags else None,
                                )
                            )
                        except Exception as e:
                            logger.debug(f"Skipping Naukri card {i}: {e}")
                finally:
                    ctx.close()
        except Exception as e:
            logger.warning(f"Naukri Playwright search failed for '{keyword_str}' in '{location_str}': {e}")

        return jobs

    def search_jobs(
        self,
        keywords: List[str],
        locations: List[str],
        limit: int = 25,
        experience_years: Optional[float] = None,
    ) -> List[Job]:
        """Query Naukri for job listings via API, automatically falling back to Playwright."""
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
            "seoKey": f"{keyword_str.replace(' ', '-')}-jobs-in-{location_str.replace(' ', '-')}",
        }
        if experience_years is not None:
            params["experience"] = int(experience_years)

        try:
            with httpx.Client(headers=self.headers, timeout=12.0, follow_redirects=True) as client:
                response = client.get(self.API_URL, params=params)
                if response.status_code == 200:
                    data = response.json()
                    for item in data.get("jobDetails", []):
                        job_id = str(item.get("jobId", ""))
                        if not job_id:
                            continue
                        title = item.get("title", "Unknown Title")
                        company = item.get("companyName", "Unknown Company")
                        desc = item.get("jobDescription", "")
                        if "<" in desc:
                            desc = BeautifulSoup(desc, "html.parser").get_text(separator=" ").strip()

                        tags = [t.get("label", "") for t in item.get("tagsAndSkills", []) if isinstance(t, dict)]
                        work_mode = "Onsite"
                        for placeholder in item.get("placeholders", []):
                            ph_type = placeholder.get("type", "")
                            ph_label = placeholder.get("label", "")
                            if ph_type == "wfhType" or "remote" in ph_label.lower():
                                work_mode = ph_label

                        jobs.append(
                            Job(
                                platform="naukri",
                                external_job_id=f"naukri_{job_id}",
                                title=title,
                                company=company,
                                location=item.get("placeholders", [{}])[1].get("label", location_str)
                                if len(item.get("placeholders", [])) > 1
                                else location_str,
                                work_mode=work_mode,
                                salary_raw=item.get("placeholders", [{}])[0].get("label", None)
                                if item.get("placeholders")
                                else None,
                                experience_required=(
                                    f"{item.get('experience', {}).get('minYears', 0)}-{item.get('experience', {}).get('maxYears', 0)} years"
                                    if item.get("experience")
                                    else extract_experience_required(desc, title)
                                ),
                                job_url=f"https://www.naukri.com{item.get('jdURL', '')}"
                                if item.get("jdURL")
                                else f"https://www.naukri.com/job-listings-{job_id}",
                                is_easy_apply=bool(item.get("isApplyable", True)),
                                description=desc,
                                skills_extracted=", ".join(tags) if tags else None,
                                posted_date=str(item.get("createdDate", "")),
                            )
                        )
        except Exception as e:
            logger.debug(f"Naukri HTTP API unavailable ({e}); using Playwright fallback.")

        if not jobs:
            jobs = self._search_via_playwright(keyword_str, location_str, limit, experience_years)

        return jobs
