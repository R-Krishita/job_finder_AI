import os
import random
import time
import logging
from pathlib import Path
from typing import Optional
from config.settings import settings

logger = logging.getLogger(__name__)


class BrowserManager:
    """Manages persistent browser sessions and stealth configs for automated applications."""

    def __init__(self, user_data_dir: Optional[str] = None):
        self.user_data_dir = user_data_dir or settings.USER_DATA_DIR
        Path(self.user_data_dir).mkdir(parents=True, exist_ok=True)
        self.screenshots_dir = Path("./storage/screenshots")
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def human_delay(min_sec: float = 1.5, max_sec: float = 4.0) -> None:
        """Introduce randomized human-like delay between actions to evade bot triggers."""
        delay = random.uniform(min_sec, max_sec)
        time.sleep(delay)

    def launch_persistent_context(self, playwright):
        """
        Launches Chromium with persistent user profile directory so logins and cookies persist.
        """
        user_agent = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=self.user_data_dir,
            headless=settings.HEADLESS_BROWSER,
            channel="chrome",  # Uses local Chrome if available, or bundled Chromium
            user_agent=user_agent,
            viewport={"width": 1280, "height": 800},
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-infobars",
                "--start-maximized"
            ]
        )
        return context

    def capture_screenshot(self, page, file_prefix: str) -> str:
        """Capture full or current viewport screenshot for user confirmation."""
        timestamp = int(time.time())
        screenshot_path = self.screenshots_dir / f"{file_prefix}_{timestamp}.png"
        page.screenshot(path=str(screenshot_path))
        return str(screenshot_path)
