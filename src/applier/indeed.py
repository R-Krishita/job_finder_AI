import logging
from typing import Dict, Any, Optional
from src.applier.browser import BrowserManager
from src.applier.form_helper import (
    fill_visible_form_fields,
    collect_unresolved_questions,
    extract_form_errors,
    merge_step_qa,
    detect_human_gate,
    form_step_signature,
)
from src.ai.screening_qa import ScreeningQAGenerator
from src.models.profile import CandidateProfile
from src.models.job import Job

logger = logging.getLogger(__name__)


class IndeedApplier:
    """Automates application submission on Indeed Apply (and detects external ATS / login gates)."""

    def __init__(self, browser_mgr: BrowserManager, profile: CandidateProfile):
        self.browser_mgr = browser_mgr
        self.profile = profile
        self.qa = ScreeningQAGenerator(profile)

    def apply(
        self,
        page,
        job: Job,
        tailored_resume_path: Optional[str] = None,
        auto_submit: bool = False,
        user_answers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Navigate to Indeed job, handle Indeed Apply flow, and pause for approval or questions."""
        qa_log: Dict[str, Any] = {}
        try:
            cur_url = (page.url or "").lower()
            target_key = job.job_url.split("jk=")[-1].split("&")[0].lower() if "jk=" in job.job_url else job.job_url.split("?")[0].rstrip("/").lower()
            if not target_key or target_key not in cur_url:
                logger.info(f"Navigating to Indeed job: {job.job_url}")
                page.goto(job.job_url, timeout=30000, wait_until="domcontentloaded")
                self.browser_mgr.human_delay(2.0, 4.0)

            gate = detect_human_gate(page)
            if gate:
                if "secure.indeed.com/auth" in (page.url or "").lower() or "sign in" in (page.title() or "").lower():
                    if self.browser_mgr.try_auto_login_indeed(page):
                        page.goto(job.job_url, timeout=30000, wait_until="domcontentloaded")
                        self.browser_mgr.human_delay(2.0, 3.5)
                        gate = detect_human_gate(page)
                if gate:
                    screenshot = self.browser_mgr.capture_screenshot(page, f"indeed_gate_{job.external_job_id}")
                    return {"status": "NEEDS_HUMAN", "screenshot": screenshot, "reason": gate, "qa_log": qa_log}

            if page.locator(":text-is('Applied'), span:has-text('Applied on Indeed')").count():
                return {"status": "ALREADY_APPLIED", "reason": "Already applied on Indeed.", "qa_log": qa_log}

            # Check for external company site apply button vs Indeed Apply
            external_btn = page.locator("a:has-text('Apply on company site'):visible, button:has-text('Apply on company site'):visible")
            apply_btn = page.locator("#indeedApplyButton:visible, button:has-text('Apply now'):visible")

            if external_btn.count() and not apply_btn.count():
                return {
                    "status": "EXTERNAL_APPLY",
                    "reason": "External company website application (apply via link).",
                    "qa_log": qa_log,
                }

            if not apply_btn.count():
                screenshot = self.browser_mgr.capture_screenshot(page, f"indeed_no_btn_{job.external_job_id}")
                return {
                    "status": "EXTERNAL_APPLY",
                    "screenshot": screenshot,
                    "reason": "No Indeed Apply button found (external or expired listing).",
                    "qa_log": qa_log,
                }

            apply_btn.first.click()
            self.browser_mgr.human_delay(2.5, 4.0)

            # Indeed may open smartapply in a new tab or redirect
            target_page = page.context.pages[-1] if len(page.context.pages) > 1 else page
            self.browser_mgr.apply_stealth_to_page(target_page)

            prev_snapshot = ""
            stalled_count = 0

            for _ in range(12):
                self.browser_mgr.human_delay(1.5, 2.8)
                gate_step = detect_human_gate(target_page)
                if gate_step:
                    screenshot = self.browser_mgr.capture_screenshot(target_page, f"indeed_gate_{job.external_job_id}")
                    return {"status": "NEEDS_HUMAN", "screenshot": screenshot, "reason": gate_step, "qa_log": qa_log}

                step_qa = fill_visible_form_fields(
                    target_page,
                    self.profile,
                    self.qa,
                    tailored_resume_path,
                    user_answers=user_answers,
                )
                merge_step_qa(qa_log, step_qa)

                submit_btn = target_page.locator(
                    "button:has-text('Submit your application'):visible, button:has-text('Submit application'):visible"
                )
                if submit_btn.count() and submit_btn.first.is_visible():
                    screenshot = self.browser_mgr.capture_screenshot(target_page, f"indeed_review_{job.external_job_id}")
                    if not auto_submit:
                        return {
                            "status": "READY_FOR_SUBMIT",
                            "screenshot": screenshot,
                            "qa_log": qa_log,
                            "reason": "Filled Indeed Apply form; paused before final Submit.",
                        }
                    submit_btn.first.click()
                    self.browser_mgr.human_delay(2.5, 4.0)
                    done_screenshot = self.browser_mgr.capture_screenshot(target_page, f"indeed_submitted_{job.external_job_id}")
                    return {
                        "status": "SUBMITTED",
                        "screenshot": done_screenshot,
                        "qa_log": qa_log,
                        "reason": "Indeed Apply submitted successfully.",
                    }

                current_snapshot = form_step_signature(target_page)

                continue_btn = target_page.locator(
                    "button:has-text('Continue'):visible, button:has-text('Review your application'):visible"
                )
                if continue_btn.count() and continue_btn.first.is_visible():
                    continue_btn.first.click()
                    self.browser_mgr.human_delay(1.5, 2.5)
                    after_snapshot = form_step_signature(target_page)
                    stalled_count = stalled_count + 1 if (after_snapshot == current_snapshot or after_snapshot == prev_snapshot) else 0
                    prev_snapshot = after_snapshot
                    if stalled_count >= 1:
                        unresolved = collect_unresolved_questions(target_page, qa_log)
                        if unresolved:
                            form_errs = extract_form_errors(target_page)
                            err_hint = f" ({'; '.join(form_errs)})" if form_errs else ""
                            screenshot = self.browser_mgr.capture_screenshot(target_page, f"indeed_questions_{job.external_job_id}")
                            return {
                                "status": "NEEDS_ANSWERS",
                                "screenshot": screenshot,
                                "qa_log": qa_log,
                                "questions": unresolved,
                                "reason": f"{len(unresolved)} Indeed question(s) need your input on Telegram{err_hint}.",
                            }
                    continue

                break

            unresolved = collect_unresolved_questions(target_page, qa_log)
            form_errs = extract_form_errors(target_page)
            screenshot = self.browser_mgr.capture_screenshot(target_page, f"indeed_incomplete_{job.external_job_id}")
            if unresolved:
                err_hint = f" ({'; '.join(form_errs)})" if form_errs else ""
                return {
                    "status": "NEEDS_ANSWERS",
                    "screenshot": screenshot,
                    "qa_log": qa_log,
                    "questions": unresolved,
                    "reason": f"{len(unresolved)} Indeed question(s) need your input on Telegram{err_hint}.",
                }
            err_detail = f" Details: {'; '.join(form_errs)}" if form_errs else ""
            return {
                "status": "NEEDS_HUMAN",
                "screenshot": screenshot,
                "qa_log": qa_log,
                "reason": f"Paused before completion (verification or unrecognized step).{err_detail}",
            }
        except Exception as e:
            logger.error(f"Error during Indeed apply: {e}")
            return {"status": "FAILED", "reason": str(e), "qa_log": qa_log}
