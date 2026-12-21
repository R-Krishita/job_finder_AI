import random
import time
import logging
from pathlib import Path
from typing import Optional
from playwright_stealth import Stealth
from config.settings import settings

logger = logging.getLogger(__name__)


class BrowserManager:
    """Manages persistent browser sessions and stealth configs for automated applications."""

    def __init__(self, user_data_dir: Optional[str] = None):
        self.user_data_dir = user_data_dir or settings.USER_DATA_DIR
        Path(self.user_data_dir).mkdir(parents=True, exist_ok=True)
        self.screenshots_dir = Path("./storage/screenshots")
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        self._stealth = Stealth()

    @staticmethod
    def human_delay(min_sec: float = 1.5, max_sec: float = 4.0) -> None:
        """Introduce randomized human-like delay between actions to evade bot triggers."""
        time.sleep(random.uniform(min_sec, max_sec))

    @staticmethod
    def human_type(locator, text: str) -> None:
        """Clear and type text with realistic per-character cadence."""
        locator.click()
        locator.fill("")
        locator.type(str(text), delay=random.randint(30, 85))

    def launch_persistent_context(self, playwright, headless: Optional[bool] = None):
        """
        Launch Chromium with a persistent user profile directory so logins and cookies persist.
        Falls back cleanly from local Chrome channel to bundled Playwright Chromium.
        """
        use_headless = settings.HEADLESS_BROWSER if headless is None else headless
        launch_kwargs = {
            "user_data_dir": self.user_data_dir,
            "headless": use_headless,
            "viewport": {"width": 1280, "height": 840},
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-infobars",
            ],
        }

        try:
            context = playwright.chromium.launch_persistent_context(channel="chrome", **launch_kwargs)
        except Exception as e:
            logger.info(f"Local Chrome channel unavailable ({e}); using bundled Chromium.")
            context = playwright.chromium.launch_persistent_context(**launch_kwargs)

        try:
            self._stealth.apply_stealth_sync(context)
        except Exception as e:
            logger.warning(f"Could not apply playwright-stealth to context: {e}")

        return context

    def apply_stealth_to_page(self, page) -> None:
        try:
            self._stealth.apply_stealth_sync(page)
        except Exception:
            pass

    def try_auto_login_linkedin(self, page) -> bool:
        """Attempt credential login on LinkedIn if configured and no 2FA/CAPTCHA blocks it."""
        if not settings.LINKEDIN_EMAIL or not settings.LINKEDIN_PASSWORD:
            return False
        try:
            if "linkedin.com/login" not in (page.url or "").lower():
                page.goto("https://www.linkedin.com/login", timeout=30000, wait_until="domcontentloaded")
                self.human_delay(1.5, 2.5)

            user_inp = page.locator("input#username, input[name='session_key'], input[type='email']:visible")
            pass_inp = page.locator("input#password, input[name='session_password'], input[type='password']:visible")
            if not user_inp.count() or not pass_inp.count():
                return False

            self.human_type(user_inp.first, settings.LINKEDIN_EMAIL)
            self.human_type(pass_inp.first, settings.LINKEDIN_PASSWORD)
            submit_btn = page.locator("button[type='submit']:visible, button:has-text('Sign in'):visible")
            if submit_btn.count():
                submit_btn.last.click()
            self.human_delay(4.0, 6.0)
            url_lower = (page.url or "").lower()
            if any(k in url_lower for k in ["/login", "/checkpoint", "/challenge", "/authwall"]):
                return False
            return True
        except Exception as e:
            logger.warning(f"LinkedIn auto-login attempt failed: {e}")
            return False

    def try_auto_login_naukri(self, page) -> bool:
        """Attempt credential login on Naukri if configured and no OTP/CAPTCHA blocks it."""
        if not settings.NAUKRI_EMAIL or not settings.NAUKRI_PASSWORD:
            return False
        try:
            email_inp = page.locator("input[placeholder*='Email'], input#usernameField, input[type='text'][placeholder*='email' i]")
            pass_inp = page.locator("input[type='password'], input#passwordField")
            if not email_inp.count() or not pass_inp.count():
                page.goto("https://www.naukri.com/nlogin/login", timeout=30000, wait_until="domcontentloaded")
                self.human_delay(1.5, 2.5)
                email_inp = page.locator("input[placeholder*='Email'], input#usernameField")
                pass_inp = page.locator("input[type='password'], input#passwordField")

            if not email_inp.count() or not pass_inp.count():
                return False

            self.human_type(email_inp.first, settings.NAUKRI_EMAIL)
            self.human_type(pass_inp.first, settings.NAUKRI_PASSWORD)
            submit = page.locator("button[type='submit']:has-text('Login'), button.loginButton")
            if submit.count():
                submit.first.click()
                self.human_delay(3.0, 5.0)
            return "nlogin" not in (page.url or "").lower()
        except Exception as e:
            logger.warning(f"Naukri auto-login attempt failed: {e}")
            return False

    def try_auto_login_indeed(self, page) -> bool:
        """Attempt credential login on Indeed if configured; stops cleanly if OTP/CAPTCHA appears."""
        email = settings.INDEED_EMAIL or settings.SMTP_EMAIL
        if not email:
            return False
        try:
            if "secure.indeed.com/auth" not in (page.url or "").lower():
                page.goto("https://secure.indeed.com/auth", timeout=30000, wait_until="domcontentloaded")
                self.human_delay(1.5, 2.5)

            email_inp = page.locator("input[name='__email']:visible, input[type='email']:visible")
            if email_inp.count():
                self.human_type(email_inp.first, email)
                cont_btn = page.locator("button[type='submit']:has-text('Continue'):visible")
                if cont_btn.count():
                    cont_btn.first.click()
                    self.human_delay(2.5, 4.0)

            # Check if Indeed offers a password switch or direct password input
            if settings.INDEED_PASSWORD:
                pwd_link = page.locator("a:has-text('password'):visible, button:has-text('password'):visible")
                if not page.locator("input[type='password']:visible").count() and pwd_link.count():
                    pwd_link.first.click()
                    self.human_delay(1.5, 2.5)

                pass_inp = page.locator("input[type='password']:visible")
                if pass_inp.count():
                    self.human_type(pass_inp.first, settings.INDEED_PASSWORD)
                    sub_btn = page.locator("button[type='submit']:visible")
                    if sub_btn.count():
                        sub_btn.first.click()
                        self.human_delay(3.5, 5.0)

            url_lower = (page.url or "").lower()
            title_lower = (page.title() or "").lower()
            if "secure.indeed.com/auth" in url_lower or "sign in" in title_lower or "blocked" in title_lower:
                return False
            return True
        except Exception as e:
            logger.warning(f"Indeed auto-login attempt failed: {e}")
            return False

    def capture_screenshot(self, page, file_prefix: str) -> str:
        """Capture viewport screenshot for semi-autonomous confirmation or diagnostics."""
        timestamp = int(time.time())
        safe_prefix = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in file_prefix)
        screenshot_path = self.screenshots_dir / f"{safe_prefix}_{timestamp}.png"
        page.screenshot(path=str(screenshot_path))
        return str(screenshot_path)

    def open_login_session(self) -> None:
        """Open a visible persistent browser with LinkedIn and Naukri, auto-filling .env credentials."""
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            context = self.launch_persistent_context(pw, headless=False)
            pages = context.pages
            linkedin_page = pages[0] if pages else context.new_page()
            self.apply_stealth_to_page(linkedin_page)
            try:
                linkedin_page.goto("https://www.linkedin.com/login", timeout=30000, wait_until="domcontentloaded")
                self.try_auto_login_linkedin(linkedin_page)
            except Exception as e:
                logger.warning(f"LinkedIn login tab issue: {e}")

            naukri_page = context.new_page()
            self.apply_stealth_to_page(naukri_page)
            try:
                naukri_page.goto("https://www.naukri.com/nlogin/login", timeout=30000, wait_until="domcontentloaded")
                self.try_auto_login_naukri(naukri_page)
            except Exception as e:
                logger.warning(f"Naukri login tab issue: {e}")

            indeed_page = context.new_page()
            self.apply_stealth_to_page(indeed_page)
            try:
                indeed_page.goto("https://secure.indeed.com/auth", timeout=30000, wait_until="domcontentloaded")
                self.try_auto_login_indeed(indeed_page)
            except Exception as e:
                logger.warning(f"Indeed login tab issue: {e}")

            # Bring Indeed tab to front if LinkedIn/Naukri already logged in
            try:
                indeed_page.bring_to_front()
            except Exception:
                pass

            input("\n[Browser Open] Sign into Indeed (via email + 6-digit code) / LinkedIn / Naukri, then press ENTER here to save cookies and close...")
            context.close()
