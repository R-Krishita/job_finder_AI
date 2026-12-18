import logging
from typing import Dict, Any, Optional
from src.applier.browser import BrowserManager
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

    def apply(self, page, job: Job, tailored_resume_path: Optional[str] = None) -> Dict[str, Any]:
        """Navigate to job and complete LinkedIn Easy Apply flow."""
        try:
            logger.info(f"Navigating to LinkedIn job: {job.job_url}")
            page.goto(job.job_url, timeout=30000, wait_until="domcontentloaded")
            self.browser_mgr.human_delay(2.0, 4.0)

            # Look for Easy Apply button
            easy_apply_button = page.locator("button.jobs-apply-button")
            if not easy_apply_button.count():
                return {"status": "FAILED", "reason": "No Easy Apply button detected on listing."}

            easy_apply_button.first.click()
            self.browser_mgr.human_delay(1.5, 3.0)

            # Loop through multi-step dialogs (Next -> Review -> Submit)
            max_steps = 8
            step = 0
            while step < max_steps:
                step += 1
                self.browser_mgr.human_delay(1.0, 2.5)

                # Check for Submit application button
                submit_button = page.locator("button:has-text('Submit application')")
                if submit_button.count() and submit_button.is_visible():
                    screenshot = self.browser_mgr.capture_screenshot(page, f"linkedin_{job.external_job_id}")
                    return {
                        "status": "READY_FOR_SUBMIT",
                        "screenshot": screenshot,
                        "requires_click": True
                    }

                # Check for Next / Review button
                next_button = page.locator("button:has-text('Next'), button:has-text('Review')")
                if next_button.count() and next_button.is_visible():
                    next_button.first.click()
                    continue

                break

            return {"status": "COMPLETED", "reason": "Completed workflow steps."}
        except Exception as e:
            logger.error(f"Error during LinkedIn apply: {e}")
            return {"status": "FAILED", "reason": str(e)}
