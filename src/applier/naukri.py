import logging
from typing import Dict, Any, Optional, List
from src.applier.browser import BrowserManager
from src.applier.form_helper import detect_human_gate, fill_visible_form_fields
from src.ai.screening_qa import ScreeningQAGenerator
from src.models.profile import CandidateProfile
from src.models.job import Job

logger = logging.getLogger(__name__)


class NaukriApplier:
    """Automates application submission on Naukri (1-click apply and chatbot questionnaire)."""

    def __init__(self, browser_mgr: BrowserManager, profile: CandidateProfile):
        self.browser_mgr = browser_mgr
        self.profile = profile
        self.qa = ScreeningQAGenerator(profile)

    def _answer_chatbot_drawer(self, page, qa_log: Dict[str, Any]) -> bool:
        """Interact with Naukri's dynamic chatbot drawer until confirmation or end."""
        for _ in range(8):
            self.browser_mgr.human_delay(1.2, 2.5)
            drawer = page.locator(".chatbot_Drawer, .apply-message-box, [class*='chatbot']")
            if not drawer.count() or not drawer.first.is_visible():
                return True

            # Read latest bot prompt text
            bot_msgs = drawer.locator(".botMsg, .bot-question, [class*='bot'] span, li.botItem")
            question = ""
            if bot_msgs.count():
                question = bot_msgs.last.inner_text().strip()

            # Check for clickable option chips / radio options inside drawer
            chips = drawer.locator("button.chip, .ssrc__radio-btn-container label, .chatbot_Chip, input[type='radio'] + label")
            if chips.count():
                options: List[str] = [
                    chips.nth(i).inner_text().strip()
                    for i in range(chips.count())
                    if chips.nth(i).inner_text().strip()
                ]
                if options and question:
                    chosen = str(self.qa.answer_question(question, field_type="radio", options=options))
                    idx = next((i for i, o in enumerate(options) if chosen.lower() in o.lower()), 0)
                    chips.nth(idx).click()
                    qa_log[question] = options[idx]
                    save_btn = drawer.locator("button:has-text('Save'), button:has-text('Next'), div.sendMsg")
                    if save_btn.count() and save_btn.first.is_visible():
                        save_btn.first.click()
                    continue

            # Otherwise look for text input inside chatbot drawer
            text_box = drawer.locator("div[contenteditable='true'], input[type='text']:visible, textarea:visible")
            if text_box.count() and question:
                answer = str(self.qa.answer_question(question))
                BrowserManager.human_type(text_box.first, answer)
                qa_log[question] = answer
                send_btn = drawer.locator("div.sendMsg, button:has-text('Save'), button:has-text('Send'), button[type='submit']")
                if send_btn.count() and send_btn.first.is_visible():
                    send_btn.first.click()
                continue

            break
        return False

    def apply(
        self,
        page,
        job: Job,
        tailored_resume_path: Optional[str] = None,
        auto_submit: bool = False,
        user_answers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Navigate to Naukri job and execute application submission."""
        qa_log: Dict[str, Any] = {}
        try:
            target_base = job.job_url.split("?")[0].rstrip("/")
            if not (page.url or "").split("?")[0].rstrip("/").startswith(target_base):
                logger.info(f"Navigating to Naukri job: {job.job_url}")
                page.goto(job.job_url, timeout=30000, wait_until="domcontentloaded")
                self.browser_mgr.human_delay(2.5, 4.5)

            page_title_low = (page.title() or "").lower()
            if "access denied" in page_title_low:
                screenshot = self.browser_mgr.capture_screenshot(page, f"naukri_blocked_{job.external_job_id}")
                return {
                    "status": "NEEDS_HUMAN",
                    "screenshot": screenshot,
                    "reason": "Naukri rate-limited / Access Denied in automated browser — visit link to apply manually.",
                    "qa_log": qa_log,
                }

            gate = detect_human_gate(page)
            if gate:
                if self.browser_mgr.try_auto_login_naukri(page):
                    page.goto(job.job_url, timeout=30000, wait_until="domcontentloaded")
                    self.browser_mgr.human_delay(2.0, 3.5)
                    gate = detect_human_gate(page)
                if gate:
                    screenshot = self.browser_mgr.capture_screenshot(page, f"naukri_gate_{job.external_job_id}")
                    return {"status": "NEEDS_HUMAN", "screenshot": screenshot, "reason": gate, "qa_log": qa_log}

            if page.locator("span:has-text('Applied'), button:has-text('Applied')").count():
                return {"status": "ALREADY_APPLIED", "reason": "Already applied on Naukri.", "qa_log": qa_log}

            # External company site apply vs Naukri direct apply
            company_site_btn = page.locator("button:has-text('Apply on company site'), a:has-text('Apply on company site')")
            if company_site_btn.count() and company_site_btn.first.is_visible():
                return {
                    "status": "EXTERNAL_APPLY",
                    "reason": "Redirects to external company website.",
                    "qa_log": qa_log,
                }

            apply_btn = page.locator("button#apply-button, button:has-text('Apply')")
            if not apply_btn.count():
                screenshot = self.browser_mgr.capture_screenshot(page, f"naukri_no_btn_{job.external_job_id}")
                return {
                    "status": "NEEDS_HUMAN",
                    "screenshot": screenshot,
                    "reason": "Apply button not found on Naukri page (visit link to check/apply manually).",
                    "qa_log": qa_log,
                }

            # In semi-autonomous mode before clicking instant 1-click Apply, capture preview if no chatbot
            if not auto_submit:
                screenshot = self.browser_mgr.capture_screenshot(page, f"naukri_review_{job.external_job_id}")
                return {
                    "status": "READY_FOR_SUBMIT",
                    "screenshot": screenshot,
                    "qa_log": qa_log,
                    "reason": "Naukri listing verified; awaiting approval before clicking Apply.",
                }

            apply_btn.first.click()
            self.browser_mgr.human_delay(2.0, 4.0)

            # Check for login popup triggered on Apply
            gate_after = detect_human_gate(page)
            if gate_after or page.locator(".login-layer, form[name='login-form']").count():
                if not self.browser_mgr.try_auto_login_naukri(page):
                    screenshot = self.browser_mgr.capture_screenshot(page, f"naukri_login_{job.external_job_id}")
                    return {
                        "status": "NEEDS_HUMAN",
                        "screenshot": screenshot,
                        "qa_log": qa_log,
                        "reason": "Naukri login required inside persistent browser.",
                    }
                page.goto(job.job_url, timeout=30000, wait_until="domcontentloaded")
                self.browser_mgr.human_delay(2.0, 3.5)
                apply_btn = page.locator("button#apply-button, button:has-text('Apply')")
                if apply_btn.count():
                    apply_btn.first.click()
                    self.browser_mgr.human_delay(2.0, 3.5)

            # Handle dynamic chatbot screening drawer if opened
            chat_box = page.locator(".chatbot_Drawer, .apply-message-box, [class*='chatbot']")
            if chat_box.count() and chat_box.first.is_visible():
                self._answer_chatbot_drawer(page, qa_log)

            # Handle any standard modal fields if present
            fill_visible_form_fields(page, self.profile, self.qa, tailored_resume_path)

            screenshot = self.browser_mgr.capture_screenshot(page, f"naukri_applied_{job.external_job_id}")
            applied_banner = page.locator("text=/applied successfully|already applied|application sent/i")
            if applied_banner.count() or qa_log:
                return {
                    "status": "SUBMITTED",
                    "screenshot": screenshot,
                    "qa_log": qa_log,
                    "reason": "Naukri application submitted.",
                }
            return {
                "status": "SUBMITTED",
                "screenshot": screenshot,
                "qa_log": qa_log,
                "reason": "Naukri Apply button triggered; verify screenshot.",
            }
        except Exception as e:
            logger.error(f"Error during Naukri apply: {e}")
            return {"status": "FAILED", "reason": str(e), "qa_log": qa_log}
