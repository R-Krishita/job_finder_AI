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
    LLM_MODEL: str = "gemini/gemini-1.5-flash"
    GEMINI_API_KEY: str = Field(default="")
    OPENAI_API_KEY: str = Field(default="")
    ANTHROPIC_API_KEY: str = Field(default="")

    # Automation Rules
    DAILY_APPLICATION_LIMIT: int = 20
    MIN_FIT_SCORE_THRESHOLD: int = 75
    APPLICATION_MODE: str = "semi_autonomous"  # 'semi_autonomous' | 'autonomous'

    # Telegram Notifications
    TELEGRAM_BOT_TOKEN: str = Field(default="")
    TELEGRAM_CHAT_ID: str = Field(default="")

    # Gmail Monitoring
    GMAIL_CREDENTIALS_FILE: str = "./credentials.json"
    GMAIL_TOKEN_FILE: str = "./token.json"
    CHECK_EMAIL_INTERVAL_MINUTES: int = 15

    # Browser Automation
    HEADLESS_BROWSER: bool = False
    USER_DATA_DIR: str = "./browser_sessions/chrome_profile"


settings = Settings()
