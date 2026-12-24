import os
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

    # General
    APP_ENV: str = "development"
    LOG_LEVEL: str = "INFO"
    DATABASE_URL: str = "sqlite:///./job_tracker.db"

    # AI Configuration (LiteLLM handles unified multi-provider routing)
    LLM_MODEL: str = "gemini/gemini-3.5-flash-lite"
    LLM_FALLBACK_MODELS: str = "gemini/gemini-3.8-flash,gpt-4o-mini"
    GEMINI_API_KEY: str = Field(default="")
    OPENAI_API_KEY: str = Field(default="")
    ANTHROPIC_API_KEY: str = Field(default="")

    # Automation Rules
    DAILY_APPLICATION_LIMIT: int = 20
    MIN_FIT_SCORE_THRESHOLD: int = 75
    APPLICATION_MODE: str = "semi_autonomous"  # 'semi_autonomous' | 'autonomous'

    # Telegram Notifications (Jobs / Interviews vs Cold Outreach vs Manual/Naukri Status Updates)
    TELEGRAM_BOT_TOKEN: str = Field(default="")
    TELEGRAM_CHAT_ID: str = Field(default="")
    OUTREACH_TELEGRAM_BOT_TOKEN: str = Field(default="")
    OUTREACH_TELEGRAM_CHAT_ID: str = Field(default="")
    STATUS_TELEGRAM_BOT_TOKEN: str = Field(default="")
    STATUS_TELEGRAM_CHAT_ID: str = Field(default="")

    # Email Monitoring (Gmail IMAP using SMTP App Password)
    IMAP_HOST: str = "imap.gmail.com"
    IMAP_PORT: int = 993
    CHECK_EMAIL_INTERVAL_MINUTES: int = 15
    FOLLOWUP_REMINDER_DAYS: int = 5
    INTERVIEW_PREP_REMINDER_DAYS: int = 7

    # Outbound Cold Email (Gmail SMTP + App Password)
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587
    SMTP_EMAIL: str = Field(default="")
    SMTP_APP_PASSWORD: str = Field(default="")

    # Browser Automation
    HEADLESS_BROWSER: bool = True
    NAUKRI_DIRECT_HANDOFF: bool = False
    NAUKRI_STATUS_SYNC_ENABLED: bool = True
    USER_DATA_DIR: str = "./browser_sessions/chrome_profile"

    # Optional Platform Credentials (used only if persistent session expires; local .env only)
    LINKEDIN_EMAIL: str = Field(default="")
    LINKEDIN_PASSWORD: str = Field(default="")
    NAUKRI_EMAIL: str = Field(default="")
    NAUKRI_PASSWORD: str = Field(default="")
    INDEED_EMAIL: str = Field(default="")
    INDEED_PASSWORD: str = Field(default="")


settings = Settings()

# Ensure LiteLLM and provider SDKs see keys loaded by Pydantic Settings from .env
for _env_key in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
    _val = getattr(settings, _env_key, "")
    if _val and not os.environ.get(_env_key):
        os.environ[_env_key] = _val
