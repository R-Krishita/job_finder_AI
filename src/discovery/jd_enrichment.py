from __future__ import annotations

import json
import logging
import re
from typing import Optional

from bs4 import BeautifulSoup
import httpx

from src.models.job import Job

logger = logging.getLogger(__name__)

_JD_SELECTORS = [
    ".jobs-description__content",
    ".jobs-box__html-content",
    ".jobs-description-content__text",
    ".show-more-less-html__markup",
    ".description__text",
    "#job-details",
    "#jobDescriptionText",
    ".jobsearch-JobComponent-description",
    ".styles_JDC__dang-inner-html__h0K4t",
    ".styles_job-desc-container__txpYf",
    "[class*='dag__jd-container']",
    ".job-desc",
    "[data-test='jobDescriptionContent']",
    "[class*='JobDetails_jobDescription']",
    ".job-description",
]

_EXP_SELECTORS = [
    ".styles_jhc__exp__k_giM",
    ".expwdth",
    ".exp-wrap",
    ".jobs-unified-top-card__job-insight",
    "[data-testid='jobsearch-JobInfoHeader-subtitle']",
]

_GATE_PHRASES = (
    "verify you are human",
    "just a moment",
    "access denied",
    "please enable javascript",
    "sign in to view",
    "join linkedin to",
    "captcha",
)


def _clean_text(raw: Optional[str]) -> str:
    if not raw:
        return ""
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in str(raw).splitlines()]
    out = []
    blank = False
    for ln in lines:
        if not ln:
            if not blank and out:
                out.append("")
            blank = True
        else:
            out.append(ln)
            blank = False
    return "\n".join(out).strip()


def is_thin_jd(description: Optional[str]) -> bool:
    """Return True when stored JD is empty, a stub line, or too short to judge role fit."""
    txt = (description or "").strip()
    if len(txt) < 220:
        return True
    low = txt.lower()
    if low.startswith("tracked via naukri screenshot:") and len(txt) < 350:
        return True
    if re.fullmatch(r"(?:employment type:\s*\S+\s*)+", low):
        return True
    return False


def extract_experience_required(text: Optional[str], title: str = "") -> Optional[str]:
    """Extract required years/level of experience from JD or job title."""
    combined = f"{title or ''}\n{text or ''}".strip()
    if not combined:
        return None

    # 1. Explicit labeled experience lines ("Experience: 0-2 years", "Experience Required: 1 to 3 yrs")
    m_lbl = re.search(
        r"(?:experience\s*(?:required)?|work\s*experience|exp\.?)\s*[:\-–]\s*([^\n.;|]{2,45})",
        combined,
        re.IGNORECASE,
    )
    if m_lbl:
        cand = re.sub(r"\s+", " ", m_lbl.group(1)).strip(" ,:-")
        if cand and len(cand) <= 40 and any(k in cand.lower() for k in ("yr", "year", "fresh", "entry", "month", "level", "0", "1", "2", "3")):
            if not re.search(r"\b20[2-3]\d\b", cand):
                return cand

    # 2. Range like "0-2 years", "1 to 3+ yrs"
    for m_rng in re.finditer(
        r"\b(\d{1,2})\s*(?:\+|plus)?\s*(?:-|to|–|—)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b",
        combined,
        re.IGNORECASE,
    ):
        n1, n2 = int(m_rng.group(1)), int(m_rng.group(2))
        if 0 <= n1 <= n2 <= 25:
            return f"{n1}-{n2} years"

    # 3. Minimum / plus like "1+ years", "minimum 2 years", "at least 1 year"
    for pat in (
        r"(?:minimum|min\.?|at\s+least|minimum\s+of|with)\s+(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b",
        r"\b(\d{1,2})\s*\+\s*(?:years?|yrs?)\b",
        r"\b(\d{1,2})\s*(?:years?|yrs?)\s+(?:of\s+)?(?:relevant\s+|hands[- ]on\s+|practical\s+|industry\s+)?experience\b",
    ):
        m_min = re.search(pat, combined, re.IGNORECASE)
        if m_min:
            n = int(m_min.group(1))
            if 0 <= n <= 25:
                return "0-1 years (Fresher)" if n == 0 else f"{n}+ years"

    # 4. Fresher / entry-level signals
    low = combined.lower()
    if any(k in low for k in ("fresher", "freshers", "entry level", "entry-level", "0 years", "new grad", "graduate trainee")):
        return "0-1 years (Fresher / Entry-level)"

    return None


def _parse_jsonld_jobposting(soup: BeautifulSoup) -> tuple[str, Optional[str]]:
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except Exception:
            continue
        nodes = payload if isinstance(payload, list) else [payload]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            graph = node.get("@graph")
            candidates = graph if isinstance(graph, list) else [node]
            for item in candidates:
                if not isinstance(item, dict):
                    continue
                t = str(item.get("@type") or "").lower()
                if "jobposting" not in t:
                    continue
                desc_html = item.get("description") or ""
                desc_txt = _clean_text(BeautifulSoup(str(desc_html), "html.parser").get_text(separator="\n"))
                exp_val = item.get("experienceRequirements")
                exp_str: Optional[str] = None
                if isinstance(exp_val, dict):
                    months = exp_val.get("monthsOfExperience")
                    if months is not None:
                        try:
                            yrs = round(float(months) / 12.0, 1)
                            exp_str = f"{int(yrs) if yrs.is_integer() else yrs}+ years"
                        except Exception:
                            pass
                elif isinstance(exp_val, str) and exp_val.strip():
                    exp_str = extract_experience_required(exp_val) or exp_val.strip()[:50]
                if desc_txt:
                    return desc_txt, exp_str
    return "", None


def _extract_jd_and_exp_from_html(html_text: str) -> tuple[str, Optional[str]]:
    soup = BeautifulSoup(html_text, "html.parser")
    jd_ld, exp_ld = _parse_jsonld_jobposting(soup)

    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    jd_dom = ""
    for sel in _JD_SELECTORS:
        found = soup.select_one(sel)
        if found:
            txt = _clean_text(found.get_text(separator="\n"))
            if len(txt) > len(jd_dom):
                jd_dom = txt

    if len(jd_dom) < 180:
        for fallback_sel in ("article", "main"):
            found = soup.select_one(fallback_sel)
            if found:
                txt = _clean_text(found.get_text(separator="\n"))
                if len(txt) > len(jd_dom) and not any(g in txt.lower() for g in _GATE_PHRASES):
                    jd_dom = txt

    best_jd = jd_ld if len(jd_ld) >= len(jd_dom) else jd_dom
    if any(g in best_jd.lower() for g in _GATE_PHRASES) and len(best_jd) < 400:
        best_jd = ""

    exp_dom = exp_ld
    if not exp_dom:
        for sel in _EXP_SELECTORS:
            found = soup.select_one(sel)
            if found:
                cand = extract_experience_required(found.get_text(separator=" "))
                if cand:
                    exp_dom = cand
                    break
    if not exp_dom and best_jd:
        exp_dom = extract_experience_required(best_jd)

    return best_jd, exp_dom


def scrape_job_details_from_url(
    job_url: str,
    platform: str = "",
    page=None,
) -> tuple[str, Optional[str]]:
    """Fetch JD text and experience requirement via fast HTTP JSON-LD/HTML, with Playwright fallback if provided."""
    if not job_url or not job_url.startswith(("http://", "https://")):
        return "", None

    best_jd = ""
    best_exp: Optional[str] = None

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        with httpx.Client(headers=headers, timeout=10.0, follow_redirects=True) as client:
            resp = client.get(job_url)
            if resp.status_code == 200 and resp.text:
                best_jd, best_exp = _extract_jd_and_exp_from_html(resp.text)
    except Exception as e:
        logger.debug(f"HTTP JD scrape skipped for {job_url}: {e}")

    if page is not None and (len(best_jd) < 220 or not best_exp):
        try:
            page.goto(job_url, timeout=18000, wait_until="domcontentloaded")
            page.wait_for_timeout(1500)
            try:
                more_btn = page.locator(
                    "button:has-text('Show more'):visible, button:has-text('See more'):visible, "
                    "button:has-text('Read more'):visible, a:has-text('Read more'):visible"
                )
                if more_btn.count():
                    more_btn.first.click(timeout=2000)
                    page.wait_for_timeout(600)
            except Exception:
                pass
            html_content = page.content()
            pw_jd, pw_exp = _extract_jd_and_exp_from_html(html_content)
            if len(pw_jd) > len(best_jd):
                best_jd = pw_jd
            if pw_exp and not best_exp:
                best_exp = pw_exp
        except Exception as e:
            logger.debug(f"Playwright JD scrape failed for {job_url}: {e}")

    return best_jd, best_exp


def enrich_job_for_review(
    job: Job,
    raw_jd: str = "",
    exp_hint: str = "",
    page=None,
    fetch_if_thin: bool = False,
) -> bool:
    """
    Populate missing/richer JD and experience_required on Job from live page text,
    optional URL fetch, and stored description. Returns True if Job was modified.
    """
    changed = False
    cur_desc = (job.description or "").strip()

    clean_raw = _clean_text(raw_jd)
    if clean_raw and (len(clean_raw) > len(cur_desc) + 30 or is_thin_jd(cur_desc)):
        job.description = clean_raw
        cur_desc = clean_raw
        changed = True

    scraped_exp: Optional[str] = None
    if fetch_if_thin and is_thin_jd(cur_desc) and job.job_url:
        fetched_jd, scraped_exp = scrape_job_details_from_url(job.job_url, job.platform, page=page)
        if fetched_jd and (len(fetched_jd) > len(cur_desc) + 20 or is_thin_jd(cur_desc)):
            job.description = fetched_jd
            cur_desc = fetched_jd
            changed = True

    if not (job.experience_required or "").strip():
        inferred = (
            extract_experience_required(exp_hint)
            or scraped_exp
            or extract_experience_required(cur_desc, job.title)
        )
        if inferred:
            job.experience_required = inferred
            changed = True

    return changed


def format_jd_preview(description: Optional[str], max_chars: int = 1100) -> str:
    """Format stored JD into a concise, readable summary for Telegram manual-review cards."""
    txt = _clean_text(description)
    if not txt:
        return "Job description could not be scraped automatically — tap Visit Job Page to inspect."

    # Drop noise lines duplicated in card metadata
    filtered: list[str] = []
    for ln in txt.splitlines():
        low = ln.strip().lower()
        if low.startswith(("direct apply url:", "hr contact emails:", "about the job")):
            continue
        filtered.append(ln)

    cleaned = "\n".join(filtered).strip() or txt
    if len(cleaned) <= max_chars:
        return cleaned

    cut = cleaned[:max_chars]
    last_nl = cut.rfind("\n")
    last_sp = cut.rfind(" ")
    split_at = last_nl if last_nl > max_chars * 0.65 else (last_sp if last_sp > max_chars * 0.7 else max_chars)
    return cut[:split_at].rstrip(" ,;:-") + "..."


_SENIOR_TITLE_RE = re.compile(
    r"\b(sr\.?|senior|staff|principal|architect|director|vp|vice\s+president|"
    r"head\s+of|tech\s+lead|team\s+lead|lead\s+(?:engineer|developer|scientist|analyst|architect|ai|ml|data))\b",
    re.IGNORECASE,
)


def exceeds_max_experience(job: Job, max_years: float = 3.0) -> Optional[str]:
    """
    Return a disqualification reason if a job requires more than `max_years` (e.g. >3 YoE for freshers),
    otherwise None. Checks experience_required, job title seniority, and explicit JD requirements.
    """
    cap = float(max_years if max_years is not None else 3.0)

    def _min_yoe_from_text(text: str, allow_bare_range: bool = False) -> Optional[int]:
        if not text:
            return None
        mins: list[int] = []
        # Ranges: "4-7 years", "5 to 8 yrs", "7 - 10 yoe" (or bare "4-7" on experience_required field)
        rng_pat = (
            r"\b(\d{1,2})\s*(?:\+|plus)?\s*(?:-|to|–|—)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?|yoe)?\b"
            if allow_bare_range
            else r"\b(\d{1,2})\s*(?:\+|plus)?\s*(?:-|to|–|—)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?|yoe)\b"
        )
        for m in re.finditer(rng_pat, text, re.IGNORECASE):
            n1, n2 = int(m.group(1)), int(m.group(2))
            if 0 <= n1 <= n2 <= 25:
                mins.append(n1)

        # Single / minimum YoE mentions: "7+ YoE", "5+ years experience", "minimum 4 years"
        single_pats = [
            r"\b(\d{1,2})\s*\+\s*(?:years?|yrs?|yoe)\b(?!\s+(?:of\s+)?(?:company|legacy|market|in\s+business|serving))",
            r"\b(\d{1,2})\s*(?:years?|yrs?|yoe)\s+(?:of\s+)?(?:relevant\s+|hands[- ]on\s+|practical\s+|industry\s+|work\s+|proven\s+|professional\s+)?experience\b",
            r"(?:minimum|min\.?|at\s+least|requires?|requiring|experience\s*(?:of|:)?)\s+(\d{1,2})\s*\+?\s*(?:years?|yrs?|yoe)\b",
        ]
        for pat in single_pats:
            for m in re.finditer(pat, text, re.IGNORECASE):
                n = int(m.group(1))
                if 0 <= n <= 25:
                    mins.append(n)
        return min(mins) if mins else None

    exp_field = (job.experience_required or "").strip()
    if exp_field:
        min_exp = _min_yoe_from_text(exp_field, allow_bare_range=True)
        if min_exp is not None and min_exp > cap:
            return f"Requires {min_exp}+ years experience ({exp_field}; max {int(cap)} YoE)"

    title = (job.title or "").strip()
    desc = (job.description or "").strip()
    min_title_jd = _min_yoe_from_text(f"{title}\n{desc}", allow_bare_range=False)
    if min_title_jd is not None and min_title_jd > cap:
        return f"Requires minimum {min_title_jd} years experience (max {int(cap)} YoE for fresher profile)"

    if title and _SENIOR_TITLE_RE.search(title):
        # Allow through only if experience_required explicitly starts within <= cap (e.g. "0-3 years")
        if exp_field:
            parsed_exp = _min_yoe_from_text(exp_field, allow_bare_range=True)
            if parsed_exp is not None and parsed_exp <= cap:
                return None
        return f"Senior/Lead role ('{title}') exceeds fresher max {int(cap)} YoE limit"

    return None
