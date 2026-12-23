import base64
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlmodel import Session, select

from src.ai.llm_client import complete_llm, has_any_llm_key
from src.applier.browser import BrowserManager
from src.database.db import engine
from src.models import Application, ApplicationStatus, Job

logger = logging.getLogger(__name__)

NAUKRI_HISTORY_URL = "https://www.naukri.com/myapply/historypage"


class NaukriStatusSync:
    """
    Syncs application statuses from Naukri's Job Application Status page (`myapply/historypage`),
    manual status text messages, or uploaded status screenshots in the 3rd Telegram Status chat.
    """

    @staticmethod
    def normalize_status(raw_status: str) -> tuple[ApplicationStatus, str]:
        label = (raw_status or "").strip() or "Status updated"
        low = label.lower()
        if any(k in low for k in ("not shortlisted", "rejected", "not selected", "position closed", "no longer")):
            return ApplicationStatus.REJECTED, label
        if any(k in low for k in ("interview", "scheduled round", "call scheduled")):
            return ApplicationStatus.INTERVIEW_SCHEDULED, label
        if any(k in low for k in ("assessment", "online test", "coding test", "hackerrank", "codility")):
            return ApplicationStatus.ASSESSMENT_SENT, label
        if any(k in low for k in ("offer", "hired", "selected")):
            return ApplicationStatus.OFFER, label
        return ApplicationStatus.SUBMITTED, label

    def _heuristic_parse_text(self, text: str) -> List[Dict[str, str]]:
        """Fallback parser for structured ('|') or semi-structured ('Company - Role: Status') lines."""
        items: List[Dict[str, str]] = []
        for ln in (ln.strip() for ln in (text or "").splitlines() if ln.strip()):
            if "|" in ln:
                parts = [p.strip() for p in ln.split("|") if p.strip()]
                if len(parts) >= 3:
                    items.append({"company": parts[0], "role": parts[1], "status": parts[2]})
                elif len(parts) == 2:
                    items.append({"company": parts[0], "role": "Applied Role", "status": parts[1]})
                continue
            m = re.match(r"^([^:\-]+?)\s*[-–]\s*([^:]+?)\s*:\s*(.+)$", ln)
            if m:
                items.append({"company": m.group(1).strip(), "role": m.group(2).strip(), "status": m.group(3).strip()})
                continue
            m2 = re.match(r"^([^:]+?)\s*:\s*(.+)$", ln)
            if m2:
                items.append({"company": m2.group(1).strip(), "role": "Applied Role", "status": m2.group(2).strip()})
        return items

    @staticmethod
    def _extract_json_items(raw_content: str) -> List[Dict[str, str]]:
        cleaned = (raw_content or "").strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()
        data = json.loads(cleaned)
        if isinstance(data, dict):
            data = data.get("items") or data.get("applications") or []
        if not isinstance(data, list):
            return []
        normalized: List[Dict[str, str]] = []
        for entry in data:
            if isinstance(entry, dict) and entry.get("company") and entry.get("status"):
                normalized.append(
                    {
                        "company": str(entry["company"]).strip(),
                        "role": str(entry.get("role") or "Applied Role").strip(),
                        "status": str(entry["status"]).strip(),
                    }
                )
        return normalized

    def parse_manual_text(self, text: str) -> List[Dict[str, str]]:
        """Parse pipe-delimited text, natural updates, or pasted Naukri history text."""
        pipe_first = [ln for ln in (text or "").splitlines() if "|" in ln]
        if pipe_first and len(pipe_first) == len([ln for ln in (text or "").splitlines() if ln.strip()]):
            return self._heuristic_parse_text(text)

        if has_any_llm_key():
            try:
                content = complete_llm(
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "Extract job application status updates from the user's message or pasted Naukri history page. "
                                "Return strictly JSON: {\"items\": [{\"company\": \"...\", \"role\": \"...\", \"status\": \"...\"}]}. "
                                "Keep concise status text like 'Application sent', 'Resume viewed', 'Application viewed', "
                                "'Not shortlisted', 'Shortlisted', or 'Interview scheduled'."
                            ),
                        },
                        {"role": "user", "content": (text or "")[:6000]},
                    ],
                    response_format={"type": "json_object"},
                    temperature=0.1,
                )
                parsed = self._extract_json_items(content)
                if parsed:
                    return parsed
            except Exception as e:
                logger.warning(f"LLM status text parsing failed ({e}); using heuristic.")

        return self._heuristic_parse_text(text)

    def parse_screenshot_bytes(self, image_bytes: bytes, mime_type: str = "image/jpeg") -> List[Dict[str, str]]:
        """Extract company, role, and status cards from an uploaded Naukri/portal status screenshot."""
        if not has_any_llm_key() or not image_bytes:
            return []

        b64 = base64.b64encode(image_bytes).decode("ascii")
        data_uri = f"data:{mime_type};base64,{b64}"
        content = complete_llm(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are reading a screenshot of a job application status portal (such as Naukri Job Application Status). "
                        "Extract EVERY job application entry visible with its exact company name, job role title, and current status "
                        "(e.g. 'Application sent today', 'Resume viewed today', 'Not shortlisted today', 'Shortlisted', 'Interview'). "
                        "Note if one item is selected on both left list and right timeline, do NOT duplicate it unnecessarily unless distinct roles. "
                        "Return strictly JSON: {\"items\": [{\"company\": \"...\", \"role\": \"...\", \"status\": \"...\"}]}."
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Extract all job application statuses shown in this screenshot as JSON."},
                        {"type": "image_url", "image_url": {"url": data_uri}},
                    ],
                },
            ],
            response_format={"type": "json_object"},
            temperature=0.1,
        )
        return self._extract_json_items(content)

    GENERIC_ROLE_WORDS = {
        "developer",
        "engineer",
        "analyst",
        "scientist",
        "specialist",
        "associate",
        "intern",
        "internship",
        "fresher",
        "junior",
        "senior",
        "manager",
        "assistant",
        "lead",
        "trainee",
        "consultant",
        "executive",
        "role",
        "applied",
    }

    @classmethod
    def _pick_best_match(cls, rows: List[tuple[Application, Job]], role: str) -> Optional[tuple[Application, Job]]:
        if not rows:
            return None
        if not role or role == "Applied Role":
            return rows[0]
        role_low = role.lower().strip()
        role_words = {
            w for w in re.findall(r"[a-z0-9]+", role_low)
            if len(w) > 2 and w not in cls.GENERIC_ROLE_WORDS
        }
        best = None
        best_overlap = 0
        for app_rec, job_rec in rows:
            j_low = (job_rec.title or "").lower().strip()
            if j_low and (role_low in j_low or j_low in role_low):
                return (app_rec, job_rec)
            j_words = {
                w for w in re.findall(r"[a-z0-9]+", j_low)
                if len(w) > 2 and w not in cls.GENERIC_ROLE_WORDS
            }
            overlap = len(role_words & j_words)
            if overlap > best_overlap:
                best_overlap = overlap
                best = (app_rec, job_rec)
        return best

    def update_job_role(self, target: str, new_role: str) -> Optional[Dict[str, Any]]:
        """Update the job title for an Application ID or Company match in `job_tracker.db`."""
        cleaned_target = (target or "").strip().lstrip("#")
        cleaned_role = (new_role or "").strip()
        if not cleaned_target or not cleaned_role:
            return None

        with Session(engine) as session:
            app_rec: Optional[Application] = None
            job_rec: Optional[Job] = None

            if cleaned_target.isdigit():
                app_rec = session.get(Application, int(cleaned_target))
                job_rec = session.get(Job, app_rec.job_id) if app_rec else None
            else:
                matches = session.exec(
                    select(Application, Job)
                    .join(Job)
                    .where(Job.company.ilike(f"%{cleaned_target}%"))
                    .order_by(Application.updated_at.desc())
                ).all()
                if matches:
                    app_rec, job_rec = matches[0]

            if not app_rec or not job_rec:
                return None

            old_role = job_rec.title
            job_rec.title = cleaned_role
            app_rec.updated_at = datetime.now(timezone.utc)
            session.add(job_rec)
            session.add(app_rec)
            session.commit()
            return {
                "app_id": app_rec.id,
                "job_id": job_rec.id,
                "company": job_rec.company,
                "old_role": old_role,
                "new_role": job_rec.title,
            }

    def apply_status_updates(
        self,
        items: List[Dict[str, str]],
        source_label: str = "Naukri Status",
    ) -> List[Dict[str, Any]]:
        """Upsert status updates into `job_tracker.db` and report created/updated/unchanged records."""
        changes: List[Dict[str, Any]] = []
        now = datetime.now(timezone.utc)
        protected_statuses = {ApplicationStatus.INTERVIEW_SCHEDULED, ApplicationStatus.OFFER}

        with Session(engine) as session:
            for item in items:
                company = item["company"].strip()
                role = (item.get("role") or "Applied Role").strip()
                target_status, badge = self.normalize_status(item["status"])
                note_txt = f"{source_label}: {badge}"[:450]

                candidates = session.exec(
                    select(Application, Job).join(Job).where(Job.company.ilike(f"%{company}%"))
                ).all()
                matched = self._pick_best_match(candidates, role)

                if matched:
                    app_rec, job_rec = matched
                    old_status = app_rec.status
                    old_notes = app_rec.notes or ""

                    new_status = (
                        old_status
                        if (old_status in protected_statuses and target_status not in protected_statuses)
                        else target_status
                    )
                    if new_status == old_status and note_txt == old_notes:
                        changes.append(
                            {
                                "action": "unchanged",
                                "app_id": app_rec.id,
                                "company": job_rec.company,
                                "role": job_rec.title,
                                "status": new_status.value,
                                "badge": badge,
                            }
                        )
                        continue

                    app_rec.status = new_status
                    app_rec.notes = note_txt
                    app_rec.updated_at = now
                    session.add(app_rec)
                    session.commit()
                    changes.append(
                        {
                            "action": "updated",
                            "app_id": app_rec.id,
                            "company": job_rec.company,
                            "role": job_rec.title,
                            "status": new_status.value,
                            "old_status": old_status.value,
                            "badge": badge,
                        }
                    )
                else:
                    slug = hashlib.md5(f"{company.lower()}|{role.lower()}".encode()).hexdigest()[:12]
                    ext_id = f"naukri_manual_{slug}"
                    job_rec = session.exec(select(Job).where(Job.external_job_id == ext_id)).first()
                    if not job_rec:
                        job_rec = Job(
                            platform="naukri",
                            external_job_id=ext_id,
                            title=role,
                            company=company,
                            location="India",
                            work_mode="Onsite",
                            job_url=NAUKRI_HISTORY_URL,
                            is_easy_apply=True,
                            description=f"Tracked via {source_label}: {company} — {role} ({badge})",
                        )
                        session.add(job_rec)
                        session.commit()
                        session.refresh(job_rec)

                    app_rec = Application(
                        job_id=job_rec.id,
                        status=target_status,
                        fit_score=0.0,
                        notes=note_txt,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(app_rec)
                    session.commit()
                    session.refresh(app_rec)
                    changes.append(
                        {
                            "action": "created",
                            "app_id": app_rec.id,
                            "company": job_rec.company,
                            "role": job_rec.title,
                            "status": app_rec.status.value,
                            "badge": badge,
                        }
                    )
        return changes

    def fetch_and_sync_naukri_page(self) -> Dict[str, Any]:
        """
        Open Naukri's `myapply/historypage` cleanly in persistent Chromium once and sync changes.
        Stops cleanly without circumvention if Akamai WAF shows Access Denied or login is required.
        """
        try:
            from playwright.sync_api import sync_playwright

            bm = BrowserManager()
            with sync_playwright() as pw:
                ctx = bm.launch_persistent_context(pw)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                bm.apply_stealth_to_page(page)
                try:
                    page.goto(NAUKRI_HISTORY_URL, timeout=30000, wait_until="domcontentloaded")
                    bm.human_delay(3.5, 5.0)
                    title_low = (page.title() or "").lower()
                    url_low = (page.url or "").lower()
                    if "access denied" in title_low:
                        return {
                            "ok": False,
                            "blocked": True,
                            "reason": "Akamai Access Denied on Naukri status page. Drop a screenshot or text update in the 3rd Status bot anytime.",
                            "changes": [],
                        }
                    if "nlogin" in url_low or "/login" in url_low:
                        return {
                            "ok": False,
                            "blocked": False,
                            "reason": "Naukri session not logged in (`python main.py login`).",
                            "changes": [],
                        }
                    body_text = (page.locator("body").inner_text() or "").strip()
                finally:
                    ctx.close()

            if not body_text:
                return {"ok": False, "blocked": False, "reason": "Empty status page body.", "changes": []}

            items = self.parse_manual_text(body_text)
            changes = self.apply_status_updates(items, source_label="Naukri History Sync")
            return {"ok": True, "blocked": False, "parsed": len(items), "changes": changes}
        except Exception as e:
            return {"ok": False, "blocked": False, "reason": str(e), "changes": []}
