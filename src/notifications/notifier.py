import logging
from typing import Optional
from rich.console import Console
from rich.panel import Panel
from config.settings import settings
from src.models import Interview, Application, Job

logger = logging.getLogger(__name__)
console = Console()


class NotificationDispatcher:
    """Dispatches alerts via Telegram, Webhooks, or rich terminal console."""

    def __init__(self):
        self.bot_token = settings.TELEGRAM_BOT_TOKEN
        self.chat_id = settings.TELEGRAM_CHAT_ID

    def send_telegram_message(self, text: str) -> bool:
        """Send message via Telegram Bot API."""
        if not self.bot_token or not self.chat_id:
            return False

        try:
            import httpx
            url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
            payload = {
                "chat_id": self.chat_id,
                "text": text,
                "parse_mode": "Markdown"
            }
            with httpx.Client(timeout=10.0) as client:
                res = client.post(url, json=payload)
                return res.status_code == 200
        except Exception as e:
            logger.warning(f"Failed sending Telegram alert: {e}")
            return False

    def notify_interview_scheduled(self, interview: Interview) -> None:
        """High-priority alert when an interview is detected or scheduled."""
        msg = (
            f"🎉 *INTERVIEW DETECTED!*\n\n"
            f"🏢 *Company:* {interview.company}\n"
            f"💼 *Role:* {interview.role_title or 'Software Engineering'}\n"
            f"📌 *Stage:* {interview.interview_stage}\n"
            f"📅 *Scheduled:* {interview.scheduled_at or 'Time proposed in email'}\n"
            f"🔗 *Meeting Link:* {interview.meeting_link or 'Check email for details'}\n"
            f"✉️ *Subject:* {interview.email_subject or 'N/A'}"
        )

        # 1. Terminal Panel Display
        console.print(
            Panel.fit(
                f"[bold green]🎉 INTERVIEW SCHEDULED[/bold green]\n"
                f"[bold]Company:[/bold] {interview.company}\n"
                f"[bold]Role:[/bold] {interview.role_title or 'Software Engineering'}\n"
                f"[bold]Stage:[/bold] {interview.interview_stage}\n"
                f"[bold]Link:[/bold] [link={interview.meeting_link}]{interview.meeting_link}[/link]",
                border_style="green",
                title="[bold yellow]Notification Alert[/bold yellow]"
            )
        )

        # 2. Telegram Alert
        sent = self.send_telegram_message(msg)
        if sent:
            console.print("[dim green]✓ Telegram notification delivered successfully.[/dim green]")

    def notify_review_required(self, job: Job, app: Application) -> None:
        """Notify user when an application is ready for human confirmation."""
        console.print(
            Panel.fit(
                f"[bold cyan]APPLICATION REVIEW REQUIRED[/bold cyan]\n"
                f"[bold]Company:[/bold] {job.company} | [bold]Role:[/bold] {job.title}\n"
                f"[bold]Platform:[/bold] {job.platform.upper()} | [bold]Fit Score:[/bold] {app.fit_score}%\n"
                f"[bold]Action:[/bold] Semi-autonomous mode active. Review and confirm submission.",
                border_style="cyan",
                title="[bold blue]Human-in-the-Loop[/bold blue]"
            )
        )
