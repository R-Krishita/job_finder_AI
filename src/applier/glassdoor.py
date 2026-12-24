from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from src.ai.screening_qa import ScreeningQAGenerator
from src.applier.browser import BrowserManager
from src.applier.form_helper import (
    collect_unresolved_questions,
    detect_human_gate,
    extract_form_errors,
    fill_visible_form_fields,
    form_step_signature,
    merge_step_qa,
)
from src.models.job import Job
from src.models.profile import CandidateProfile

logger = logging.getLogger(__name__)


class GlassdoorApplier:
    """Automates Glassdoor Easy Apply workflows via Playwright, handing off employer-site redirects."""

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
        """Navigate to Glassdoor listing, run Easy Apply steps if supported, or hand off cleanly."""
        qa_log: Dict[str, Any] = {}
        try:
            target_base = job.job_url.split("?")[0].rstrip("/")
            cur_url = (page.url or "").lower()
            jl_key = job.job_url.split("jl=")[-1].split("&")[0].lower() if "jl=" in job.job_url else target_base.lower()
            if not jl_key or jl_key not in cur_url:
                logger.info(f"Navigating to Glassdoor job: {job.job_url}")
                page.goto(job.job_url, timeout=30000, wait_until="domcontentloaded")
                self.browser_mgr.human_delay(2.5, 4.0)

            gate = detect_human_gate(page)
            if gate:
                screenshot = self.browser_mgr.capture_screenshot(page, f"glassdoor_gate_{job.external_job_id}")
                return {"status": "NEEDS_HUMAN", "screenshot": screenshot, "reason": gate, "qa_log": qa_log}

            if page.locator("span:has-text('Applied'), button:has-text('Applied')").count():
                return {"status": "ALREADY_APPLIED", "reason": "Already applied on Glassdoor.", "qa_log": qa_log}

            easy_btn = page.locator(
                "button:has-text('Easy Apply'):visible, [data-test='easyApply']:visible, "
                "button[class*='EasyApply']:visible"
            )
            ext_btn = page.locator(
                "a:has-text('Apply on employer site'):visible, button:has-text('Apply on employer site'):visible, "
                "a:has-text('Apply on company site'):visible, button:has-text('Apply on company site'):visible"
            )
            if ext_btn.count() and not easy_btn.count():
                screenshot = self.browser_mgr.capture_screenshot(page, f"glassdoor_ext_{job.external_job_id}")
                return {
                    "status": "EXTERNAL_APPLY",
                    "screenshot": screenshot,
                    "reason": "Glassdoor redirects to employer website (tap Visit Job Page to apply manually).",
                    "qa_log": qa_log,
                }

            apply_btn = easy_btn if easy_btn.count() else page.locator("button:has-text('Apply now'):visible, button:has-text('Apply'):visible")
            if not apply_btn.count():
                screenshot = self.browser_mgr.capture_screenshot(page, f"glassdoor_nobtn_{job.external_job_id}")
                return {
                    "status": "NEEDS_HUMAN",
                    "screenshot": screenshot,
                    "reason": "Apply button not found on Glassdoor page (check login/Cloudflare or apply manually).",
                    "qa_log": qa_log,
                }

            before_pages = len(page.context.pages)
            apply_btn.first.click()
            self.browser_mgr.human_delay(2.5, 4.0)

            target_page = page
            if len(page.context.pages) > before_pages:
                target_page = page.context.pages[-1]
                self.browser_mgr.apply_stealth_to_page(target_page)
                target_page.wait_for_load_state("domcontentloaded")
                self.browser_mgr.human_delay(2.0, 3.0)

            prev_snapshot = ""
            stalled_count = 0
            for _ in range(6):
                gate_step = detect_human_gate(target_page)
                if gate_step:
                    screenshot = self.browser_mgr.capture_screenshot(target_page, f"glassdoor_gate_{job.external_job_id}")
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
                    screenshot = self.browser_mgr.capture_screenshot(target_page, f"glassdoor_review_{job.external_job_id}")
                    if not auto_submit:
                        return {
                            "status": "READY_FOR_SUBMIT",
                            "screenshot": screenshot,
                            "qa_log": qa_log,
                            "reason": "Filled Glassdoor application; paused before final Submit.",
                        }
                    submit_btn.first.click()
                    self.browser_mgr.human_delay(2.5, 4.0)
                    done_shot = self.browser_mgr.capture_screenshot(target_page, f"glassdoor_submitted_{job.external_job_id}")
                    return {
                        "status": "SUBMITTED",
                        "screenshot": done_shot,
                        "qa_log": qa_log,
                        "reason": "Glassdoor Easy Apply submitted successfully.",
                    }

                current_snapshot = form_step_signature(target_page)
                next_btn = target_page.locator(
                    "button:has-text('Continue'):visible, button:has-text('Next'):visible, button:has-text('Review your application'):visible"
                )
                if next_btn.count() and next_btn.first.is_visible():
                    next_btn.first.click()
                    self.browser_mgr.human_delay(1.5, 2.5)
                    after_snapshot = form_step_signature(target_page)
                    stalled_count = stalled_count + 1 if (after_snapshot == current_snapshot or after_snapshot == prev_snapshot) else 0
                    prev_snapshot = after_snapshot
                    if stalled_count >= 1:
                        unresolved = collect_unresolved_questions(target_page, qa_log)
                        if unresolved:
                            form_errs = extract_form_errors(target_page)
                            err_hint = f" ({'; '.join(form_errs)})" if form_errs else ""
                            screenshot = self.browser_mgr.capture_screenshot(target_page, f"glassdoor_questions_{job.external_job_id}")
                            return {
                                "status": "NEEDS_ANSWERS",
                                "screenshot": screenshot,
                                "qa_log": qa_log,
                                "questions": unresolved,
                                "reason": f"{len(unresolved)} Glassdoor question(s) need your input on Telegram{err_hint}.",
                            }
                    continue
                break

            unresolved = collect_unresolved_questions(target_page, qa_log)
            form_errs = extract_form_errors(target_page)
            screenshot = self.browser_mgr.capture_screenshot(target_page, f"glassdoor_incomplete_{job.external_job_id}")
            if unresolved:
                err_hint = f" ({'; '.join(form_errs)})" if form_errs else ""
                return {
                    "status": "NEEDS_ANSWERS",
                    "screenshot": screenshot,
                    "qa_log": qa_log,
                    "questions": unresolved,
                    "reason": f"{len(unresolved)} Glassdoor question(s) need your input on Telegram{err_hint}.",
                }
            err_detail = f" Details: {'; '.join(form_errs)}" if form_errs else ""
            return {
                "status": "NEEDS_HUMAN",
                "screenshot": screenshot,
                "qa_log": qa_log,
                "reason": f"Glassdoor paused before completion (external redirect or verification).{err_detail}",
            }
        except Exception as e:
            logger.error(f"Error during Glassdoor apply: {e}")
            return {"status": "FAILED", "reason": str(e), "qa_log": qa_log}
