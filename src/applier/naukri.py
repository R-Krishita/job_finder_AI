import logging
from typing import Dict, Any, Optional
from src.applier.browser import BrowserManager
from src.ai.screening_qa import ScreeningQAGenerator
from src.models.profile import CandidateProfile
from src.models.job import Job

logger = logging.getLogger(__name__)


class NaukriApplier:
    """Automates application submission on Naukri (1-click and chatbot questionnaire)."""

    def __init__(self, browser_mgr: BrowserManager, profile: CandidateProfile):
        self.browser_mgr = browser_mgr
        self.profile = profile
        self.qa = ScreeningQAGenerator(profile)

    def apply(self, page, job: Job, tailored_resume_path: Optional[str] = None) -> Dict[str, Any]:
        """Navigate to Naukri job and execute application submission."""
        try:
            logger.info(f"Navigating to Naukri job: {job.job_url}")
            page.goto(job.job_url, timeout=30000, wait_until="domcontentloaded")
            self.browser_mgr.human_delay(2.0, 3.5)

            # Check for direct apply button
            apply_btn = page.locator("button:has-text('Apply'), a:has-text('Apply')")
            if not apply_btn.count():
                return {"status": "FAILED", "reason": "Apply button not found on Naukri page."}

            apply_btn.first.click()
            self.browser_mgr.human_delay(2.0, 4.0)

            # Check for chatbot questionnaire / screening modal
            chat_box = page.locator(".chatbot_Drawer, .apply-message-box, .bot-question")
            if chat_box.count() and chat_box.is_visible():
                screenshot = self.browser_mgr.capture_screenshot(page, f"naukri_chat_{job.external_job_id}")
                return {
                    "status": "QUESTIONNAIRE_REQUIRED",
                    "screenshot": screenshot,
                    "reason": "Naukri dynamic screening chatbot detected."
                }

            screenshot = self.browser_mgr.capture_screenshot(page, f"naukri_applied_{job.external_job_id}")
            return {
                "status": "SUBMITTED",
                "screenshot": screenshot,
                "reason": "Direct 1-Click apply succeeded."
            }
        except Exception as e:
            logger.error(f"Error during Naukri apply: {e}")
            return {"status": "FAILED", "reason": str(e)}
