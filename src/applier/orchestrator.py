import re
from datetime import datetime, timezone, date
import json
import logging
import math
from pathlib import Path
from typing import Dict, Any, List, Optional
from sqlmodel import Session, select
from config.settings import settings
from src.database.db import engine
from src.models import (
    Application,
    Job,
    ApplicationStatus,
    ColdOutreach,
    OutreachStatus,
    Interview,
    InterviewStatus,
)
from src.models.profile import CandidateProfile
from src.ai.resume_tailor import ResumeTailor
from src.ai.contact_extractor import extract_contacts_from_text
from src.ai.cold_email import ColdEmailDrafter
from src.ai.interview_prep import InterviewPrepCoach
from src.discovery.jd_enrichment import enrich_job_for_review, exceeds_max_experience, is_thin_jd
from src.applier.browser import BrowserManager
from src.applier.linkedin import LinkedInApplier
from src.applier.naukri import NaukriApplier
from src.applier.indeed import IndeedApplier
from src.applier.glassdoor import GlassdoorApplier
from src.communications.calendar_sync import CalendarSync
from src.communications.email_sender import EmailSender
from src.notifications.notifier import NotificationDispatcher

logger = logging.getLogger(__name__)


class ApplicationOrchestrator:
    """Orchestrates Playwright job applications, HR contact outreach drafts, rate limits, and approvals."""

    def __init__(self, profile: CandidateProfile):
        self.profile = profile
        self.browser_mgr = BrowserManager()
        self.resume_tailor = ResumeTailor(profile)
        self.cold_drafter = ColdEmailDrafter(profile)
        self.email_sender = EmailSender()
        self.notifier = NotificationDispatcher()
        self.appliers = {
            "linkedin": LinkedInApplier(self.browser_mgr, profile),
            "naukri": NaukriApplier(self.browser_mgr, profile),
            "indeed": IndeedApplier(self.browser_mgr, profile),
            "glassdoor": GlassdoorApplier(self.browser_mgr, profile),
        }

    def get_applications_submitted_today(self, session: Session) -> int:
        """Count applications submitted on current calendar date."""
        today = date.today()
        today_start = datetime(today.year, today.month, today.day, tzinfo=timezone.utc)
        statement = select(Application).where(
            Application.status == ApplicationStatus.SUBMITTED,
            Application.submitted_at >= today_start,
        )
        return len(list(session.exec(statement).all()))

    def _extract_hr_contacts(self, text: str):
        """Extract HR contacts while excluding the candidate's own email and phone."""
        own_emails = {
            self.profile.personal_info.email,
            settings.SMTP_EMAIL,
            settings.LINKEDIN_EMAIL,
            settings.NAUKRI_EMAIL,
        }
        own_phones = {self.profile.personal_info.phone}
        return extract_contacts_from_text(text, exclude_emails=own_emails, exclude_phones=own_phones)

    def _maybe_draft_outreach_for_job(
        self,
        session: Session,
        job: Job,
        extra_text: str = "",
        resume_pdf_path: Optional[str] = None,
    ) -> Optional[ColdOutreach]:
        """Extract HR email/phone from JD + live page text and draft a ColdOutreach if not already drafted."""
        combined_text = f"{job.description or ''}\n{extra_text or ''}"
        contacts = self._extract_hr_contacts(combined_text)
        if not contacts.primary_email:
            return None

        existing = session.exec(
            select(ColdOutreach).where(
                ColdOutreach.job_id == job.id,
                ColdOutreach.recipient_email == contacts.primary_email,
            )
        ).first()
        if existing:
            return None

        draft = self.cold_drafter.draft(job, recipient_name=contacts.contact_name)
        cover_letter_text = self.cold_drafter.draft_cover_letter(job, recipient_name=contacts.contact_name)
        cover_letter_path = self.cold_drafter.render_cover_letter_pdf(job, cover_letter_text)
        attachment = resume_pdf_path or self.resume_tailor.resolve_resume_pdf(job)
        outreach = ColdOutreach(
            job_id=job.id,
            recipient_email=contacts.primary_email,
            recipient_name=contacts.contact_name,
            hr_phone=contacts.primary_phone,
            subject=draft["subject"],
            body=draft["body"],
            attachment_path=attachment,
            cover_letter_text=cover_letter_text,
            cover_letter_path=cover_letter_path,
            status=OutreachStatus.AWAITING_APPROVAL,
        )
        session.add(outreach)
        session.commit()
        session.refresh(outreach)
        self.notifier.notify_cold_email_approval(job, outreach, pointers=draft.get("pointers"))
        return outreach

    def scan_and_draft_outreach(self, only_queued_or_applied: bool = True) -> Dict[str, int]:
        """Scan stored jobs for HR contacts and create cold email drafts awaiting user approval."""
        stats = {"scanned": 0, "drafted": 0, "phones_found": 0}
        with Session(engine) as session:
            if only_queued_or_applied:
                jobs = [row[1] for row in session.exec(select(Application, Job).join(Job)).all()]
            else:
                jobs = list(session.exec(select(Job)).all())

            # Deduplicate jobs
            seen_ids = set()
            unique_jobs: List[Job] = []
            for j in jobs:
                if j.id not in seen_ids:
                    seen_ids.add(j.id)
                    unique_jobs.append(j)

            for job in unique_jobs:
                if self.profile.job_preferences.find_excluded_role_reason(job.title, job.company):
                    continue
                stats["scanned"] += 1
                contacts = self._extract_hr_contacts(job.description or "")
                if contacts.primary_phone:
                    stats["phones_found"] += 1
                drafted = self._maybe_draft_outreach_for_job(session, job)
                if drafted:
                    stats["drafted"] += 1
        return stats

    @staticmethod
    def _load_qa_state(app: Application) -> Dict[str, Any]:
        """Load structured QA state {'filled': {...}, 'pending_questions': [...], 'user_answers': {...}}."""
        if not app.screening_qa_json:
            return {"filled": {}, "pending_questions": [], "user_answers": {}}
        try:
            data = json.loads(app.screening_qa_json)
            if isinstance(data, dict) and ("pending_questions" in data or "user_answers" in data or "filled" in data):
                return {
                    "filled": data.get("filled") or {},
                    "pending_questions": data.get("pending_questions") or [],
                    "user_answers": data.get("user_answers") or {},
                }
            if isinstance(data, dict):
                return {"filled": data, "pending_questions": [], "user_answers": {}}
        except Exception:
            pass
        return {"filled": {}, "pending_questions": [], "user_answers": {}}

    @staticmethod
    def parse_reply_into_answers(pending_questions: List[Dict[str, Any]], reply_text: str) -> Dict[str, str]:
        """Parse user reply text like '1=No, 2=0' or line-by-line values into {question_label: answer}."""
        if not pending_questions or not reply_text:
            return {}

        mapped: Dict[str, str] = {}
        # Try explicit numbered pairs: "1=No, 2=0" or "1: No\n2: 0" or "1. No"
        pairs = re.findall(r"(?:^|[\n,;])\s*(\d+)\s*[:=.\-]\s*([^\n,;]+)", reply_text.strip())
        if pairs:
            for idx_str, val in pairs:
                idx = int(idx_str) - 1
                if 0 <= idx < len(pending_questions):
                    mapped[pending_questions[idx]["label"]] = val.strip()
            if mapped:
                return mapped

        # Otherwise split by newline (or comma if single line) matching order 1..N
        lines = [ln.strip() for ln in reply_text.strip().splitlines() if ln.strip()]
        if len(lines) == 1 and "," in lines[0] and len(pending_questions) > 1:
            lines = [p.strip() for p in lines[0].split(",") if p.strip()]
        for idx, val in enumerate(lines):
            if idx < len(pending_questions):
                mapped[pending_questions[idx]["label"]] = val
        return mapped

    def get_latest_pending_question_app_id(self) -> Optional[int]:
        """Find the most recently updated application currently awaiting user question answers."""
        with Session(engine) as session:
            stmt = (
                select(Application)
                .where(Application.status == ApplicationStatus.AWAITING_APPROVAL)
                .order_by(Application.updated_at.desc())
            )
            for app in session.exec(stmt).all():
                state = self._load_qa_state(app)
                if state.get("pending_questions"):
                    return app.id
        return None

    def _resolve_tailored_resume(self, job: Job, existing_path: Optional[str] = None) -> str:
        """Ensure per-job ATS-tailored PDF is generated rather than reusing old static master filenames."""
        if existing_path and Path(existing_path).is_file():
            if Path(existing_path).name != "Krishita_Haresh_Ravat_Resume.pdf":
                return existing_path
        return self.resume_tailor.resolve_resume_pdf(job)

    @staticmethod
    def _is_tailored_pdf(resume_path: Optional[str]) -> bool:
        return bool(
            resume_path
            and Path(resume_path).is_file()
            and Path(resume_path).name != "Krishita_Haresh_Ravat_Resume.pdf"
        )

    def _run_platform_apply(
        self,
        page,
        job: Job,
        resume_pdf_path: str,
        auto_submit: bool,
        user_answers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        applier = self.appliers.get(job.platform.lower())
        if not applier:
            return {"status": "FAILED", "reason": f"Unsupported platform: {job.platform}", "qa_log": {}}

        if is_thin_jd(job.description):
            enrich_job_for_review(job, page=page, fetch_if_thin=True)
            resume_pdf_path = self.resume_tailor.resolve_resume_pdf(job, force_regenerate=True)

        outcome = applier.apply(
            page,
            job,
            tailored_resume_path=resume_pdf_path,
            auto_submit=auto_submit,
            user_answers=user_answers,
        )
        outcome["tailored_resume_path"] = resume_pdf_path
        # Capture ONLY job description & experience header (never Easy Apply modal dropdowns)
        try:
            jd_loc = page.locator(
                ".jobs-description__content, .jobs-box__html-content, .jobs-description-content__text, "
                "#job-details, #jobDescriptionText, .jobsearch-JobComponent-description, "
                ".job-desc, .styles_JDC__dang-inner-html__h0K4t, [class*='dag__jd-container']"
            )
            outcome["page_text"] = jd_loc.first.inner_text(timeout=2000) if jd_loc.count() else ""
        except Exception:
            outcome["page_text"] = ""
        try:
            exp_loc = page.locator(
                ".styles_jhc__exp__k_giM, .expwdth, .exp-wrap, "
                ".jobs-unified-top-card__job-insight, [data-testid='jobsearch-JobInfoHeader-subtitle']"
            )
            outcome["exp_text"] = exp_loc.first.inner_text(timeout=1500) if exp_loc.count() else ""
        except Exception:
            outcome["exp_text"] = ""
        return outcome

    def _persist_apply_outcome(
        self,
        session: Session,
        app: Application,
        job: Job,
        outcome: Dict[str, Any],
        resume_pdf_path: str,
        results: Dict[str, Any],
        batch_tag: Optional[str] = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        status = outcome.get("status", "FAILED")
        screenshot = outcome.get("screenshot")
        reason = outcome.get("reason", "")
        qa_log = dict(outcome.get("qa_log") or {})
        fill_errors = qa_log.pop("__errors__", {})
        if not isinstance(fill_errors, dict):
            fill_errors = {}
        pending_questions = [dict(q) for q in (outcome.get("questions") or [])]
        if pending_questions and fill_errors:
            for q in pending_questions:
                lbl = str(q.get("label") or "")
                if not q.get("error") and lbl in fill_errors:
                    q["error"] = fill_errors[lbl]
        extra_text = outcome.get("page_text") or ""
        exp_hint = outcome.get("exp_text") or ""
        needs_review_card = status in ("READY_FOR_SUBMIT", "NEEDS_HUMAN", "EXTERNAL_APPLY") or status not in (
            "SUBMITTED",
            "ALREADY_APPLIED",
            "NEEDS_ANSWERS",
        )
        if enrich_job_for_review(job, raw_jd=extra_text, exp_hint=exp_hint, fetch_if_thin=needs_review_card):
            session.add(job)

        contacts = self._extract_hr_contacts(f"{job.description or ''}\n{extra_text}")

        qa_state = self._load_qa_state(app)
        qa_state["filled"].update(qa_log)
        qa_state["pending_questions"] = pending_questions if status == "NEEDS_ANSWERS" else []
        if fill_errors:
            qa_state["last_errors"] = fill_errors
        else:
            qa_state.pop("last_errors", None)

        effective_resume = outcome.get("tailored_resume_path") or resume_pdf_path
        app.tailored_resume_path = effective_resume or app.tailored_resume_path
        tailored_doc = effective_resume if self._is_tailored_pdf(effective_resume) else None
        app.screening_qa_json = json.dumps(qa_state, ensure_ascii=False)
        if screenshot:
            app.submission_screenshot = screenshot
        app.notes = reason[:500]
        app.updated_at = now

        results["last_status"] = status
        results["last_reason"] = reason
        qa_errors = [
            f"{q.get('label', 'Field')}: {q['error']}"
            for q in pending_questions
            if q.get("error")
        ]
        for k, v in fill_errors.items():
            entry = f"{k}: {v}"
            if entry not in qa_errors:
                qa_errors.append(entry)
        results["qa_errors"] = qa_errors

        if status not in ("SUBMITTED", "ALREADY_APPLIED"):
            prefs = getattr(getattr(self, "profile", None), "job_preferences", None)
            max_exp = getattr(prefs, "max_experience_years", 3.0) if prefs else 3.0
            exp_disq = exceeds_max_experience(job, max_exp)
            if exp_disq:
                app.status = ApplicationStatus.SKIPPED
                app.notes = exp_disq[:500]
                results["skipped"] = results.get("skipped", 0) + 1
                results["last_status"] = "SKIPPED"
                results["last_reason"] = exp_disq
                session.add(app)
                session.commit()
                return

        if status == "SUBMITTED":
            app.status = ApplicationStatus.SUBMITTED
            app.submitted_at = now
            results["submitted"] += 1
            self.notifier.notify_application_submitted(job, app, screenshot, batch_tag=batch_tag)
        elif status == "READY_FOR_SUBMIT":
            app.status = ApplicationStatus.AWAITING_APPROVAL
            results["awaiting_approval"] += 1
            self.notifier.notify_review_required(
                job, app, screenshot, reason, batch_tag=batch_tag, resume_path=tailored_doc
            )
        elif status == "NEEDS_ANSWERS":
            app.status = ApplicationStatus.AWAITING_APPROVAL
            results["awaiting_approval"] += 1
            self.notifier.notify_questions_required(
                job, app, pending_questions, screenshot, reason=reason, batch_tag=batch_tag
            )
        elif status == "ALREADY_APPLIED":
            app.status = ApplicationStatus.SUBMITTED
            app.submitted_at = app.submitted_at or now
            results["submitted"] += 1
        elif status in ("NEEDS_HUMAN", "EXTERNAL_APPLY"):
            app.status = ApplicationStatus.AWAITING_APPROVAL
            results["awaiting_approval"] += 1
            self.notifier.notify_manual_action_required(
                job,
                app,
                reason,
                screenshot,
                hr_phone=contacts.primary_phone,
                batch_tag=batch_tag,
                resume_path=tailored_doc,
            )
        else:
            app.status = ApplicationStatus.FAILED
            results["failed"] += 1
            fail_reason = reason or "Application automation failed on portal."
            self.notifier.notify_manual_action_required(
                job,
                app,
                f"Attempt failed ({fail_reason}) — open link to apply manually.",
                screenshot,
                hr_phone=contacts.primary_phone,
                batch_tag=batch_tag,
                resume_path=tailored_doc,
            )

        session.add(app)
        session.commit()

        # Draft cold email if HR email was discovered in JD or live page
        outreach = self._maybe_draft_outreach_for_job(session, job, extra_text=extra_text, resume_pdf_path=effective_resume)
        if outreach:
            results["outreach_drafted"] = results.get("outreach_drafted", 0) + 1

    @staticmethod
    def _needs_browser_for_apply(job: Job) -> bool:
        """Return True for Playwright-automated portals (LinkedIn, Indeed, Glassdoor, and Naukri unless direct handoff is enabled)."""
        p = (job.platform or "").lower()
        if p == "naukri" and settings.NAUKRI_DIRECT_HANDOFF:
            return False
        if p == "google":
            return False
        return True

    def _enrich_handoff_jobs(self, session: Session, handoff_items: List[tuple], page=None) -> None:
        """Ensure manual-review handoff jobs have full JD & experience_required scraped before notifying Telegram."""
        needs_browser: List[Job] = []
        for item in handoff_items:
            job = item[1]
            if enrich_job_for_review(job, fetch_if_thin=True):
                session.add(job)
            if is_thin_jd(job.description) or not (job.experience_required or "").strip():
                needs_browser.append(job)

        if needs_browser and page is not None:
            for job in needs_browser:
                if enrich_job_for_review(job, page=page, fetch_if_thin=True):
                    session.add(job)
        elif needs_browser:
            try:
                from playwright.sync_api import sync_playwright

                with sync_playwright() as pw:
                    ctx = self.browser_mgr.launch_persistent_context(pw)
                    scrape_page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    self.browser_mgr.apply_stealth_to_page(scrape_page)
                    try:
                        for job in needs_browser:
                            if enrich_job_for_review(job, page=scrape_page, fetch_if_thin=True):
                                session.add(job)
                    finally:
                        ctx.close()
            except Exception as e:
                logger.debug(f"Playwright JD enrichment skipped for handoff items: {e}")

        session.commit()

    _BATCH_STATE_PATH = Path("storage/batch_state.json")

    @classmethod
    def _load_batch_state(cls) -> Dict[str, int]:
        try:
            if cls._BATCH_STATE_PATH.is_file():
                data = json.loads(cls._BATCH_STATE_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return {str(k): int(v) for k, v in data.items() if isinstance(v, (int, float))}
        except Exception:
            pass
        return {}

    @classmethod
    def _save_batch_state(cls, state: Dict[str, int]) -> None:
        try:
            cls._BATCH_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            cls._BATCH_STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
        except Exception as e:
            logger.debug(f"Could not persist batch state: {e}")

    @classmethod
    def reset_batch_counter(cls, scope_key: Optional[str] = None) -> None:
        """Reset completed batch count (for all scopes after a hunt or one portal scope)."""
        if scope_key is None:
            cls._save_batch_state({})
            return
        state = cls._load_batch_state()
        state[scope_key] = 0
        cls._save_batch_state(state)

    def _direct_handoff_outcome(self, job: Job) -> Dict[str, Any]:
        return {
            "status": "EXTERNAL_APPLY",
            "reason": f"{job.platform.title()} direct handoff — tap Visit Job Page to apply manually, then Submitted or Drop.",
            "qa_log": {},
            "page_text": "",
        }

    def process_queue(
        self,
        max_batch: int = 5,
        auto_submit: Optional[bool] = None,
        dry_run: bool = False,
        include_manual_portals: bool = False,
        platforms: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Process queued applications via Playwright ordered by highest fit_score first, optionally filtered by portal."""
        results = {
            "processed": 0,
            "awaiting_approval": 0,
            "submitted": 0,
            "skipped": 0,
            "failed": 0,
            "outreach_drafted": 0,
        }
        should_auto_submit = (
            auto_submit if auto_submit is not None else (settings.APPLICATION_MODE == "autonomous")
        )
        target_platforms = {p.strip().lower() for p in platforms if p and p.strip()} if platforms else None

        with Session(engine) as session:
            applied_today = self.get_applications_submitted_today(session)
            remaining_quota = max(0, settings.DAILY_APPLICATION_LIMIT - applied_today)

            if remaining_quota <= 0:
                logger.info(f"Daily quota of {settings.DAILY_APPLICATION_LIMIT} reached. Halting until tomorrow.")
                return results

            statement = (
                select(Application, Job)
                .join(Job)
                .where(Application.status == ApplicationStatus.QUEUED)
                .order_by(Application.fit_score.desc(), Application.id.asc())
            )
            all_queued = list(session.exec(statement).all())
            if not all_queued:
                logger.info("No QUEUED applications found.")
                return results

            if target_platforms:
                eligible = [
                    (app, job)
                    for app, job in all_queued
                    if (job.platform or "").lower() in target_platforms
                ]
            else:
                # Prioritize platforms AI can submit automatically (LinkedIn, Indeed) sorted highest fit_score -> lowest;
                # skip manual-handoff portals (Naukri, Google, Glassdoor) unless include_manual_portals=True.
                eligible = [
                    (app, job)
                    for app, job in all_queued
                    if include_manual_portals or self._needs_browser_for_apply(job)
                ]
            # Sort strictly by automated-first, then highest fit_score -> lowest
            eligible.sort(
                key=lambda pair: (not self._needs_browser_for_apply(pair[1]), -(pair[0].fit_score or 0.0), pair[0].id or 0)
            )
            selected = eligible[: min(max_batch, remaining_quota)]
            if not selected:
                logger.info("No matching QUEUED applications found for selected portal(s).")
                return results

            scope_key = ",".join(sorted(target_platforms)) if target_platforms else "auto"
            batch_size = max(1, max_batch)
            total_eligible = len(eligible)
            batch_item_count = len(selected)
            rem_after = max(0, total_eligible - batch_item_count)
            rem_batches = math.ceil(rem_after / batch_size) if rem_after > 0 else 0

            batch_state = self._load_batch_state()
            prev_done = max(0, batch_state.get(scope_key, 0))
            current_batch = prev_done + 1
            total_batches = current_batch + rem_batches
            scope_note = f" ({', '.join(p.upper() for p in sorted(target_platforms))})" if target_platforms else ""

            def _tag_for(item_idx: int) -> str:
                return f"Batch {current_batch}/{total_batches}{scope_note} • Item {item_idx}/{batch_item_count}"

            prepared: List[tuple[Application, Job, str]] = []
            for app, job in selected:
                if self._needs_browser_for_apply(job) and is_thin_jd(job.description):
                    if enrich_job_for_review(job, fetch_if_thin=True):
                        session.add(job)
                        session.commit()
                pdf_path = self.resume_tailor.resolve_resume_pdf(job) if self._needs_browser_for_apply(job) else ""
                prepared.append((app, job, pdf_path))

            if not prepared:
                return results

            if dry_run:
                for idx, (app, job, pdf_path) in enumerate(prepared, start=1):
                    results["processed"] += 1
                    app.tailored_resume_path = pdf_path
                    app.status = ApplicationStatus.AWAITING_APPROVAL
                    app.notes = "Dry-run: tailored resume prepared; Playwright skipped."
                    app.updated_at = datetime.now(timezone.utc)
                    session.add(app)
                    session.commit()
                    results["awaiting_approval"] += 1
                    self.notifier.notify_review_required(job, app, reason=app.notes, batch_tag=_tag_for(idx))
                    if self._maybe_draft_outreach_for_job(session, job, resume_pdf_path=pdf_path):
                        results["outreach_drafted"] += 1
            else:
                browser_items = [(app, job, pdf_path) for app, job, pdf_path in prepared if self._needs_browser_for_apply(job)]
                handoff_items = [(app, job, pdf_path) for app, job, pdf_path in prepared if not self._needs_browser_for_apply(job)]
                exec_idx = 0

                if handoff_items and not browser_items:
                    self._enrich_handoff_jobs(session, handoff_items)
                    for app, job, _ in handoff_items:
                        exec_idx += 1
                        results["processed"] += 1
                        pdf_path = self.resume_tailor.resolve_resume_pdf(job)
                        outcome = self._direct_handoff_outcome(job)
                        self._persist_apply_outcome(
                            session, app, job, outcome, pdf_path, results, batch_tag=_tag_for(exec_idx)
                        )

                if browser_items:
                    from playwright.sync_api import sync_playwright

                    with sync_playwright() as pw:
                        context = self.browser_mgr.launch_persistent_context(pw)
                        page = context.pages[0] if context.pages else context.new_page()
                        self.browser_mgr.apply_stealth_to_page(page)

                        try:
                            if handoff_items:
                                self._enrich_handoff_jobs(session, handoff_items, page=page)
                                for app, job, _ in handoff_items:
                                    exec_idx += 1
                                    results["processed"] += 1
                                    pdf_path = self.resume_tailor.resolve_resume_pdf(job)
                                    outcome = self._direct_handoff_outcome(job)
                                    self._persist_apply_outcome(
                                        session, app, job, outcome, pdf_path, results, batch_tag=_tag_for(exec_idx)
                                    )

                            for app, job, pdf_path in browser_items:
                                exec_idx += 1
                                results["processed"] += 1
                                logger.info(f"Applying via Playwright: {job.company} - {job.title} [{job.platform}]")
                                outcome = self._run_platform_apply(page, job, pdf_path, auto_submit=should_auto_submit)
                                self._persist_apply_outcome(
                                    session, app, job, outcome, pdf_path, results, batch_tag=_tag_for(exec_idx)
                                )
                                self.browser_mgr.human_delay(4.0, 7.0)
                        finally:
                            context.close()

            batch_state[scope_key] = 0 if rem_after == 0 else current_batch
            self._save_batch_state(batch_state)
            results["batch_info"] = {
                "scope": scope_key,
                "batch_number": current_batch,
                "total_batches": total_batches,
                "batches_done": current_batch,
                "batches_remaining": rem_batches,
                "batch_items": batch_item_count,
                "queue_remaining": rem_after,
                "batch_size": batch_size,
            }

        return results

    def approve_and_submit(self, app_ids: Optional[List[int]] = None) -> Dict[str, Any]:
        """Submit specific (or all) AWAITING_APPROVAL applications live via Playwright."""
        results = {
            "processed": 0,
            "awaiting_approval": 0,
            "submitted": 0,
            "skipped": 0,
            "failed": 0,
            "outreach_drafted": 0,
        }

        with Session(engine) as session:
            stmt = select(Application).where(Application.status == ApplicationStatus.AWAITING_APPROVAL)
            if app_ids:
                stmt = stmt.where(Application.id.in_(app_ids))
            pending = list(session.exec(stmt).all())
            if not pending:
                return results

            prepared: List[tuple[Application, Job, str, Dict[str, str]]] = []
            for app in pending:
                job = session.get(Job, app.job_id)
                if not job:
                    continue
                pdf_path = self._resolve_tailored_resume(job, app.tailored_resume_path)
                user_answers = self._load_qa_state(app).get("user_answers") or {}
                prepared.append((app, job, pdf_path, user_answers))

            browser_items = [item for item in prepared if self._needs_browser_for_apply(item[1])]
            handoff_items = [item for item in prepared if not self._needs_browser_for_apply(item[1])]

            if handoff_items and not browser_items:
                self._enrich_handoff_jobs(session, handoff_items)
                for app, job, pdf_path, _ in handoff_items:
                    results["processed"] += 1
                    outcome = self._direct_handoff_outcome(job)
                    self._persist_apply_outcome(session, app, job, outcome, pdf_path, results)

            if browser_items:
                from playwright.sync_api import sync_playwright

                with sync_playwright() as pw:
                    context = self.browser_mgr.launch_persistent_context(pw)
                    page = context.pages[0] if context.pages else context.new_page()
                    self.browser_mgr.apply_stealth_to_page(page)
                    try:
                        if handoff_items:
                            self._enrich_handoff_jobs(session, handoff_items, page=page)
                            for app, job, pdf_path, _ in handoff_items:
                                results["processed"] += 1
                                outcome = self._direct_handoff_outcome(job)
                                self._persist_apply_outcome(session, app, job, outcome, pdf_path, results)

                        for app, job, pdf_path, user_answers in browser_items:
                            results["processed"] += 1
                            outcome = self._run_platform_apply(
                                page, job, pdf_path, auto_submit=True, user_answers=user_answers
                            )
                            self._persist_apply_outcome(session, app, job, outcome, pdf_path, results)
                            self.browser_mgr.human_delay(4.0, 7.0)
                    finally:
                        context.close()

        return results

    def resume_with_answers(self, app_id: int, reply_text: str) -> Dict[str, Any]:
        """Save user's answers to pending questions and resume the Playwright application."""
        results = {
            "processed": 0,
            "awaiting_approval": 0,
            "submitted": 0,
            "skipped": 0,
            "failed": 0,
            "outreach_drafted": 0,
            "parsed_answers": {},
            "qa_errors": [],
            "last_status": "",
            "last_reason": "",
        }
        with Session(engine) as session:
            app = session.get(Application, app_id)
            if not app:
                return results
            job = session.get(Job, app.job_id)
            if not job:
                return results

            qa_state = self._load_qa_state(app)
            parsed = self.parse_reply_into_answers(qa_state.get("pending_questions") or [], reply_text)
            qa_state["user_answers"].update(parsed)
            qa_state["pending_questions"] = []
            app.screening_qa_json = json.dumps(qa_state, ensure_ascii=False)
            app.updated_at = datetime.now(timezone.utc)
            session.add(app)
            session.commit()
            results["parsed_answers"] = parsed

            pdf_path = app.tailored_resume_path or self.resume_tailor.resolve_resume_pdf(job)
            should_auto_submit = settings.APPLICATION_MODE == "autonomous"

            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                context = self.browser_mgr.launch_persistent_context(pw)
                page = context.pages[0] if context.pages else context.new_page()
                self.browser_mgr.apply_stealth_to_page(page)
                try:
                    results["processed"] = 1
                    outcome = self._run_platform_apply(
                        page,
                        job,
                        pdf_path,
                        auto_submit=should_auto_submit,
                        user_answers=qa_state["user_answers"],
                    )
                    self._persist_apply_outcome(session, app, job, outcome, pdf_path, results)
                finally:
                    context.close()

        return results

    def send_approved_outreach(self, outreach_ids: Optional[List[int]] = None) -> Dict[str, Any]:
        """Send approved (or retried failed) ColdOutreach emails with resume PDF attached."""
        results: Dict[str, Any] = {
            "processed": 0,
            "sent": 0,
            "failed": 0,
            "already_sent": 0,
            "not_found": 0,
            "details": [],
        }
        with Session(engine) as session:
            if outreach_ids:
                stmt = select(ColdOutreach).where(ColdOutreach.id.in_(outreach_ids))
            else:
                stmt = select(ColdOutreach).where(ColdOutreach.status == OutreachStatus.AWAITING_APPROVAL)
            items = list(session.exec(stmt).all())

            if outreach_ids and not items:
                results["not_found"] = len(outreach_ids)
                results["details"].append(
                    f"Draft #{', #'.join(str(i) for i in outreach_ids)} not found in current DB (may be from before reset). Send /pending to view active drafts."
                )
                return results

            for item in items:
                if item.status == OutreachStatus.SENT:
                    results["already_sent"] += 1
                    results["details"].append(f"Outreach #{item.id} was already sent to {item.recipient_email}.")
                    continue
                if outreach_ids and item.status not in (OutreachStatus.AWAITING_APPROVAL, OutreachStatus.FAILED):
                    results["details"].append(f"Outreach #{item.id} cannot be sent (status: {item.status.value}).")
                    continue

                results["processed"] += 1
                job = session.get(Job, item.job_id)
                extra_docs = [item.cover_letter_path] if item.cover_letter_path else None
                ok, detail = self.email_sender.send_email(
                    to_email=item.recipient_email,
                    subject=item.subject,
                    body=item.body,
                    attachment_path=item.attachment_path,
                    extra_attachments=extra_docs,
                )
                now = datetime.now(timezone.utc)
                item.updated_at = now
                if ok:
                    item.status = OutreachStatus.SENT
                    item.sent_at = now
                    item.error_message = None
                    results["sent"] += 1
                    if job:
                        self.notifier.notify_cold_email_sent(job, item)
                else:
                    item.status = OutreachStatus.FAILED
                    item.error_message = detail
                    results["failed"] += 1
                results["details"].append(detail)
                session.add(item)
                session.commit()

        return results

    def update_outreach_draft(
        self,
        outreach_id: int,
        subject: Optional[str] = None,
        body: Optional[str] = None,
        instruction: Optional[str] = None,
        notify: bool = True,
    ) -> Optional[ColdOutreach]:
        """Update a cold email draft directly or via AI revision instruction, then re-preview."""
        with Session(engine) as session:
            item = session.get(ColdOutreach, outreach_id)
            if not item:
                return None
            job = session.get(Job, item.job_id)
            if not job:
                return None

            if instruction:
                inst_low = instruction.lower()
                if "cover_letter:" in inst_low or "cover letter" in inst_low:
                    base_cl = item.cover_letter_text or self.cold_drafter.draft_cover_letter(
                        job, recipient_name=item.recipient_name
                    )
                    item.cover_letter_text = self.cold_drafter.revise_cover_letter(job, base_cl, instruction)
                    item.cover_letter_path = self.cold_drafter.render_cover_letter_pdf(job, item.cover_letter_text)
                if not inst_low.strip().startswith("cover_letter:"):
                    revised = self.cold_drafter.revise(job, item.subject, item.body, instruction)
                    item.subject = revised["subject"]
                    item.body = revised["body"]
            if subject is not None:
                item.subject = subject.strip()
            if body is not None:
                item.body = body.strip()

            item.status = OutreachStatus.AWAITING_APPROVAL
            item.updated_at = datetime.now(timezone.utc)
            session.add(item)
            session.commit()
            session.refresh(item)
            if notify:
                from src.ai.cold_email import extract_application_pointers
                ptrs = extract_application_pointers(job.description or "").get("pointers")
                self.notifier.notify_cold_email_approval(job, item, pointers=ptrs)
            return item

    def redraft_outreach(self, outreach_id: int, notify: bool = True) -> Optional[ColdOutreach]:
        """Regenerate a cold email draft from scratch using current JD pointers and human tone."""
        with Session(engine) as session:
            item = session.get(ColdOutreach, outreach_id)
            if not item:
                return None
            job = session.get(Job, item.job_id)
            if not job:
                return None
            draft = self.cold_drafter.draft(job, recipient_name=item.recipient_name)
            cover_letter_text = self.cold_drafter.draft_cover_letter(job, recipient_name=item.recipient_name)
            item.subject = draft["subject"]
            item.body = draft["body"]
            item.cover_letter_text = cover_letter_text
            item.cover_letter_path = self.cold_drafter.render_cover_letter_pdf(job, cover_letter_text)
            item.status = OutreachStatus.AWAITING_APPROVAL
            item.updated_at = datetime.now(timezone.utc)
            session.add(item)
            session.commit()
            session.refresh(item)
            if notify:
                self.notifier.notify_cold_email_approval(job, item, pointers=draft.get("pointers"))
            return item

    def skip_outreach(self, outreach_id: int) -> bool:
        """Mark a cold email draft as SKIPPED."""
        with Session(engine) as session:
            item = session.get(ColdOutreach, outreach_id)
            if not item:
                return False
            item.status = OutreachStatus.SKIPPED
            item.updated_at = datetime.now(timezone.utc)
            session.add(item)
            session.commit()
            return True

    def skip_application(self, app_id: int) -> bool:
        """Mark an application as SKIPPED."""
        with Session(engine) as session:
            app = session.get(Application, app_id)
            if not app:
                return False
            app.status = ApplicationStatus.SKIPPED
            app.notes = "Skipped by user."
            app.updated_at = datetime.now(timezone.utc)
            session.add(app)
            session.commit()
            return True

    def update_application_status(
        self,
        app_id: int,
        new_status: ApplicationStatus,
        notes: Optional[str] = None,
    ) -> Optional[Application]:
        """Update an application's status and optional notes in the tracker DB."""
        with Session(engine) as session:
            app = session.get(Application, app_id)
            if not app:
                return None
            app.status = new_status
            if notes:
                app.notes = notes[:500]
            app.updated_at = datetime.now(timezone.utc)
            session.add(app)
            session.commit()
            session.refresh(app)
            return app

    def schedule_interview(
        self,
        company: str,
        scheduled_dt_str: str,
        role_title: Optional[str] = None,
        stage: str = "Technical Round",
        meeting_link: Optional[str] = None,
        app_id: Optional[int] = None,
    ) -> tuple[Interview, Optional[str], str]:
        """Create an Interview record, generate prep brief + .ics invite, and notify user."""
        from datetime import timedelta
        from dateutil import parser as dateutil_parser

        dt = dateutil_parser.parse(scheduled_dt_str, fuzzy=True)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))
        dt_utc = dt.astimezone(timezone.utc)

        with Session(engine) as session:
            job: Optional[Job] = None
            app: Optional[Application] = None
            if app_id:
                app = session.get(Application, app_id)
                if app:
                    job = session.get(Job, app.job_id)
            elif company:
                res = session.exec(select(Application, Job).join(Job).where(Job.company.ilike(f"%{company}%"))).first()
                if res:
                    app, job = res

            if app:
                app.status = ApplicationStatus.INTERVIEW_SCHEDULED
                app.updated_at = datetime.now(timezone.utc)
                session.add(app)

            interview = Interview(
                application_id=app.id if app else None,
                company=job.company if job else company,
                role_title=role_title or (job.title if job else None),
                interview_stage=stage,
                scheduled_at=dt_utc,
                meeting_link=meeting_link,
                status=InterviewStatus.CONFIRMED,
            )
            prep_brief = InterviewPrepCoach(self.profile).generate_prep_brief(interview, job)
            interview.prep_brief = prep_brief
            session.add(interview)
            session.commit()
            session.refresh(interview)

            ics_path, cal_msg = CalendarSync().sync_interview(interview, prep_brief=prep_brief)
            if ics_path:
                interview.calendar_event_id = ics_path
                session.add(interview)
                session.commit()
                session.refresh(interview)

            self.notifier.notify_interview_scheduled(interview, ics_path=ics_path)
            return interview, ics_path, cal_msg

    def draft_followup_outreach(self, outreach_id: int) -> Optional[ColdOutreach]:
        """Turn a previously SENT cold email into a polite follow-up draft awaiting approval."""
        with Session(engine) as session:
            item = session.get(ColdOutreach, outreach_id)
            if not item:
                return None
            job = session.get(Job, item.job_id)
            if not job:
                return None
            item.subject = f"Re: {item.subject}" if not item.subject.lower().startswith("re:") else item.subject
            item.body = (
                f"Hi,\n\n"
                f"Following up briefly on my earlier email regarding the {job.title} role at {job.company}. "
                f"My resume is attached again for convenience—happy to share any extra details or connect whenever convenient.\n\n"
                f"Best,\n{self.profile.personal_info.full_name}\n{self.profile.personal_info.phone}"
            )
            item.status = OutreachStatus.AWAITING_APPROVAL
            item.updated_at = datetime.now(timezone.utc)
            session.add(item)
            session.commit()
            session.refresh(item)
            self.notifier.notify_cold_email_approval(job, item)
            return item
