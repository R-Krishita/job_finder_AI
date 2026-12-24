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


class LinkedInApplier:
    """Automates application submission on LinkedIn Easy Apply."""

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
        """Navigate to LinkedIn job, fill Easy Apply steps, and pause for approval or questions."""
        qa_log: Dict[str, Any] = {}
        try:
            target_base = job.job_url.split("?")[0].rstrip("/")
            if not (page.url or "").split("?")[0].rstrip("/").startswith(target_base):
                logger.info(f"Navigating to LinkedIn job: {job.job_url}")
                page.goto(job.job_url, timeout=30000, wait_until="domcontentloaded")
                self.browser_mgr.human_delay(2.0, 4.0)

            gate = detect_human_gate(page)
            if gate:
                if self.browser_mgr.try_auto_login_linkedin(page):
                    page.goto(job.job_url, timeout=30000, wait_until="domcontentloaded")
                    self.browser_mgr.human_delay(2.0, 4.0)
                    gate = detect_human_gate(page)
                if gate:
                    screenshot = self.browser_mgr.capture_screenshot(page, f"linkedin_gate_{job.external_job_id}")
                    return {"status": "NEEDS_HUMAN", "screenshot": screenshot, "reason": gate, "qa_log": qa_log}

            easy_apply_btn = page.locator(
                "button:has-text('Easy Apply'):visible, button.jobs-apply-button:visible"
            )
            if not easy_apply_btn.count():
                applied_badge = page.locator(
                    "span.artdeco-inline-feedback__message:has-text('Applied'), "
                    ".jobs-s-apply__application-link, :text-is('Applied')"
                )
                if applied_badge.count():
                    return {"status": "ALREADY_APPLIED", "reason": "Already applied on LinkedIn.", "qa_log": qa_log}
                return {
                    "status": "EXTERNAL_APPLY",
                    "reason": "External application (no LinkedIn Easy Apply button).",
                    "qa_log": qa_log,
                }

            easy_apply_btn.first.click()
            self.browser_mgr.human_delay(2.0, 3.2)

            modal_loc = page.locator(
                "div.jobs-easy-apply-modal:visible, div.artdeco-modal:visible, div[role='dialog']:visible"
            )
            container = modal_loc.first if modal_loc.count() else page

            prev_snapshot = ""
            stalled_count = 0

            for _ in range(12):
                self.browser_mgr.human_delay(1.0, 2.2)

                step_qa = fill_visible_form_fields(
                    container,
                    self.profile,
                    self.qa,
                    tailored_resume_path,
                    user_answers=user_answers,
                )
                merge_step_qa(qa_log, step_qa)

                submit_btn = container.locator("button:has-text('Submit application'):visible")
                if submit_btn.count() and submit_btn.first.is_visible():
                    screenshot = self.browser_mgr.capture_screenshot(page, f"linkedin_review_{job.external_job_id}")
                    if not auto_submit:
                        return {
                            "status": "READY_FOR_SUBMIT",
                            "screenshot": screenshot,
                            "qa_log": qa_log,
                            "reason": "Filled Easy Apply form; paused before final Submit.",
                        }
                    submit_btn.first.click()
                    self.browser_mgr.human_delay(2.0, 3.5)
                    done_screenshot = self.browser_mgr.capture_screenshot(page, f"linkedin_submitted_{job.external_job_id}")
                    return {
                        "status": "SUBMITTED",
                        "screenshot": done_screenshot,
                        "qa_log": qa_log,
                        "reason": "LinkedIn Easy Apply submitted successfully.",
                    }

                # Check if clicking Next/Review actually advances the form or gets blocked by validation
                current_snapshot = form_step_signature(container)

                next_btn = container.locator(
                    "button:has-text('Next'):visible, button:has-text('Review'):visible, "
                    "button[aria-label*='Continue to next step']:visible, button[aria-label*='Review your application']:visible"
                )
                if next_btn.count() and next_btn.first.is_visible():
                    next_btn.first.click()
                    self.browser_mgr.human_delay(1.5, 2.3)
                    after_snapshot = form_step_signature(container)
                    if after_snapshot == current_snapshot and current_snapshot == prev_snapshot:
                        stalled_count += 1
                    elif after_snapshot == current_snapshot:
                        stalled_count += 1
                    else:
                        stalled_count = 0
                    prev_snapshot = after_snapshot

                    if stalled_count >= 1:
                        # Form blocked on this step -> extract unresolved/error questions to ask user on Telegram
                        unresolved = collect_unresolved_questions(container, qa_log)
                        if unresolved:
                            form_errs = extract_form_errors(container)
                            err_hint = f" ({'; '.join(form_errs)})" if form_errs else ""
                            screenshot = self.browser_mgr.capture_screenshot(page, f"linkedin_questions_{job.external_job_id}")
                            return {
                                "status": "NEEDS_ANSWERS",
                                "screenshot": screenshot,
                                "qa_log": qa_log,
                                "questions": unresolved,
                                "reason": f"{len(unresolved)} question(s) need your input on Telegram{err_hint}.",
                            }
                    continue

                break

            unresolved = collect_unresolved_questions(container, qa_log)
            form_errs = extract_form_errors(container)
            screenshot = self.browser_mgr.capture_screenshot(page, f"linkedin_incomplete_{job.external_job_id}")
            if unresolved:
                err_hint = f" ({'; '.join(form_errs)})" if form_errs else ""
                return {
                    "status": "NEEDS_ANSWERS",
                    "screenshot": screenshot,
                    "qa_log": qa_log,
                    "questions": unresolved,
                    "reason": f"{len(unresolved)} question(s) need your input on Telegram{err_hint}.",
                }
            err_detail = f": {'; '.join(form_errs)}" if form_errs else "."
            return {
                "status": "NEEDS_HUMAN",
                "screenshot": screenshot,
                "qa_log": qa_log,
                "reason": f"Could not reach Submit button automatically{err_detail}",
            }
        except Exception as e:
            logger.error(f"Error during LinkedIn apply: {e}")
            return {"status": "FAILED", "reason": str(e), "qa_log": qa_log}
