import html
import logging
from pathlib import Path
from typing import Optional
from rich.console import Console
from rich.panel import Panel
from config.settings import settings
from src.discovery.jd_enrichment import extract_experience_required, format_jd_preview
from src.models import Interview, Application, Job, ColdOutreach

logger = logging.getLogger(__name__)
console = Console()


def _e(value: Optional[str]) -> str:
    return html.escape(str(value or ""))


class NotificationDispatcher:
    """Dispatches alerts via Telegram (messages, screenshots, ICS files, interactive forms) and console."""

    def __init__(self):
        self.bot_token = settings.TELEGRAM_BOT_TOKEN
        self.chat_id = settings.TELEGRAM_CHAT_ID
        self.outreach_bot_token = settings.OUTREACH_TELEGRAM_BOT_TOKEN or settings.TELEGRAM_BOT_TOKEN
        self.outreach_chat_id = settings.OUTREACH_TELEGRAM_CHAT_ID or settings.TELEGRAM_CHAT_ID
        self.status_bot_token = settings.STATUS_TELEGRAM_BOT_TOKEN or settings.TELEGRAM_BOT_TOKEN
        self.status_chat_id = settings.STATUS_TELEGRAM_CHAT_ID or settings.TELEGRAM_CHAT_ID

    def _resolve_target(self, channel: str = "jobs") -> tuple[str, str]:
        if channel == "outreach":
            return self.outreach_bot_token, self.outreach_chat_id
        if channel == "status":
            return self.status_bot_token, self.status_chat_id
        return self.bot_token, self.chat_id

    @staticmethod
    def _http_client(total_timeout: float = 20.0):
        import httpx

        return httpx.Client(
            timeout=httpx.Timeout(total_timeout, connect=15.0),
            transport=httpx.HTTPTransport(retries=2),
        )

    def send_telegram_message(
        self,
        text: str,
        reply_markup: Optional[dict] = None,
        parse_mode: Optional[str] = "HTML",
        channel: str = "jobs",
    ) -> bool:
        """Send message via Telegram Bot API to the requested channel ('jobs', 'outreach', or 'status')."""
        token, chat_id = self._resolve_target(channel)
        if not token or not chat_id:
            return False

        try:
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            payload = {"chat_id": chat_id, "text": text}
            if parse_mode:
                payload["parse_mode"] = parse_mode
            if reply_markup:
                payload["reply_markup"] = reply_markup
            with self._http_client(18.0) as client:
                res = client.post(url, json=payload)
                if res.status_code != 200 and parse_mode:
                    payload.pop("parse_mode", None)
                    res = client.post(url, json=payload)
                return res.status_code == 200
        except Exception as e:
            logger.warning(f"Failed sending Telegram alert: {e}")
            return False

    def send_telegram_photo(
        self,
        photo_path: str,
        caption: str,
        reply_markup: Optional[dict] = None,
        channel: str = "jobs",
    ) -> bool:
        """Send a screenshot with caption via Telegram Bot API."""
        token, chat_id = self._resolve_target(channel)
        if not token or not chat_id:
            return False
        path = Path(photo_path)
        if not path.is_file():
            return self.send_telegram_message(caption, reply_markup=reply_markup, channel=channel)

        try:
            import json
            url = f"https://api.telegram.org/bot{token}/sendPhoto"
            data = {"chat_id": chat_id, "caption": caption[:1020], "parse_mode": "HTML"}
            if reply_markup:
                data["reply_markup"] = json.dumps(reply_markup)
            with open(path, "rb") as img, self._http_client(25.0) as client:
                res = client.post(url, data=data, files={"photo": (path.name, img, "image/png")})
                if res.status_code != 200:
                    data.pop("parse_mode", None)
                    img.seek(0)
                    res = client.post(url, data=data, files={"photo": (path.name, img, "image/png")})
                return res.status_code == 200
        except Exception as e:
            logger.warning(f"Failed sending Telegram photo: {e}")
            return self.send_telegram_message(caption, reply_markup=reply_markup, channel=channel)

    def send_telegram_document(
        self,
        doc_path: str,
        caption: str = "",
        channel: str = "jobs",
    ) -> bool:
        """Send a file (e.g. .ics Calendar Invite) via Telegram Bot API."""
        token, chat_id = self._resolve_target(channel)
        path = Path(doc_path)
        if not token or not chat_id or not path.is_file():
            return False
        try:
            url = f"https://api.telegram.org/bot{token}/sendDocument"
            data = {"chat_id": chat_id, "caption": caption[:1020], "parse_mode": "HTML"}
            with open(path, "rb") as f, self._http_client(25.0) as client:
                res = client.post(url, data=data, files={"document": (path.name, f)})
                return res.status_code == 200
        except Exception as e:
            logger.warning(f"Failed sending Telegram document: {e}")
            return False

    def _deliver_with_optional_photo(
        self,
        text: str,
        screenshot_path: Optional[str] = None,
        reply_markup: Optional[dict] = None,
        channel: str = "jobs",
    ) -> bool:
        if screenshot_path and Path(screenshot_path).is_file():
            if len(text) <= 1020:
                return self.send_telegram_photo(screenshot_path, text, reply_markup=reply_markup, channel=channel)
            hdr_lines = [ln.strip() for ln in text.splitlines() if ln.strip()][:2]
            short_cap = " | ".join(hdr_lines)[:950] if hdr_lines else "Preview"
            self.send_telegram_photo(screenshot_path, f"📸 {short_cap}", channel=channel)
        return self.send_telegram_message(text[:4090], reply_markup=reply_markup, channel=channel)

    @staticmethod
    def _build_jd_review_block(job: Job, max_jd_chars: int = 1100) -> tuple[str, str, str]:
        """Return (experience_label, console_block, telegram_html_block) with role experience and JD summary."""
        exp_req = (job.experience_required or "").strip() or extract_experience_required(job.description, job.title) or "Not specified in posting"
        salary_txt = (job.salary_raw or "").strip()
        jd_preview = format_jd_preview(job.description, max_chars=max_jd_chars)

        sal_console = f"\n[bold]Salary:[/bold] {salary_txt}" if salary_txt else ""
        console_block = (
            f"\n[bold]Experience Required:[/bold] {exp_req}{sal_console}"
            f"\n[bold]Job Description:[/bold]\n{jd_preview}"
        )

        sal_tg = f"\n💰 <b>Salary:</b> {_e(salary_txt)}" if salary_txt else ""
        tg_block = (
            f"\n🎓 <b>Experience Required:</b> {_e(exp_req)}{sal_tg}"
            f"\n\n📄 <b>Job Description:</b>\n{_e(jd_preview)}"
        )
        return exp_req, console_block, tg_block

    def notify_interview_scheduled(self, interview: Interview, ics_path: Optional[str] = None) -> None:
        """High-priority alert when an interview is detected or scheduled."""
        when_str = interview.scheduled_at.strftime("%a, %d %b %Y %I:%M %p %Z") if interview.scheduled_at else "Time proposed in email"
        cal_note = "Calendar invite (.ics) emailed + attached below (includes 1-week reminder)." if (ics_path or interview.calendar_event_id) else "Reply with exact date/time to sync calendar."
        msg = (
            f"🎉 <b>INTERVIEW SCHEDULED!</b>\n\n"
            f"🏢 <b>Company:</b> {_e(interview.company)}\n"
            f"💼 <b>Role:</b> {_e(interview.role_title or 'Technical Role')}\n"
            f"📌 <b>Stage:</b> {_e(interview.interview_stage)}\n"
            f"📅 <b>When:</b> {_e(when_str)}\n"
            f"🔗 <b>Meeting Link:</b> {_e(interview.meeting_link or 'Check email for details')}\n"
            f"📅 <b>Calendar:</b> {_e(cal_note)}\n"
            f"✉️ <b>Subject:</b> {_e(interview.email_subject or 'N/A')}"
        )

        console.print(
            Panel.fit(
                f"[bold green]🎉 INTERVIEW SCHEDULED[/bold green]\n"
                f"[bold]Company:[/bold] {interview.company}\n"
                f"[bold]Role:[/bold] {interview.role_title or 'Technical Role'}\n"
                f"[bold]Stage:[/bold] {interview.interview_stage}\n"
                f"[bold]When:[/bold] {when_str}\n"
                f"[bold]Link:[/bold] {interview.meeting_link or 'N/A'}",
                border_style="green",
                title="[bold yellow]Notification Alert[/bold yellow]",
            )
        )
        self.send_telegram_message(msg, channel="jobs")
        doc_file = ics_path or interview.calendar_event_id
        if doc_file and Path(doc_file).is_file():
            self.send_telegram_document(
                doc_file,
                caption=f"📅 Tap to add <b>{_e(interview.company)}</b> interview to Google Calendar (1-week reminder included).",
                channel="jobs",
            )

    def notify_interview_prep_reminder(
        self,
        interview: Interview,
        prep_brief: str,
        ics_path: Optional[str] = None,
    ) -> None:
        """Send 1-week advance picture-perfect interview prep packet to Telegram."""
        when_str = interview.scheduled_at.strftime("%a, %d %b %Y %I:%M %p %Z") if interview.scheduled_at else "Upcoming"
        header = (
            f"🎯 <b>1-WEEK INTERVIEW PREP REMINDER</b>\n\n"
            f"🏢 <b>Company:</b> {_e(interview.company)}\n"
            f"💼 <b>Role:</b> {_e(interview.role_title or 'Technical Role')}\n"
            f"📌 <b>Stage:</b> {_e(interview.interview_stage)}\n"
            f"📅 <b>When:</b> {_e(when_str)}\n"
            f"🔗 <b>Link:</b> {_e(interview.meeting_link or 'Check email')}\n\n"
        )
        console.print(
            Panel(
                f"[bold]Company:[/bold] {interview.company} | [bold]When:[/bold] {when_str}\n\n{prep_brief}",
                title="[bold green]🎯 1-Week Interview Prep Packet[/bold green]",
                border_style="green",
            )
        )

        # Send cleanly without exceeding Telegram's 4096-character limit
        full = header + f"<pre>{_e(prep_brief)}</pre>"
        if len(full) <= 4000:
            self.send_telegram_message(full, channel="jobs")
        else:
            self.send_telegram_message(header + "<i>Sending your full prep packet below...</i>", channel="jobs")
            for start in range(0, len(prep_brief), 3500):
                chunk = prep_brief[start : start + 3500]
                self.send_telegram_message(f"<pre>{_e(chunk)}</pre>", channel="jobs")

        if ics_path and Path(ics_path).is_file():
            self.send_telegram_document(ics_path, caption=f"📅 Calendar invite for {_e(interview.company)}", channel="jobs")

    def notify_application_email_update(
        self,
        category: str,
        company: str,
        role: Optional[str],
        subject: str,
        summary: str,
        link: Optional[str] = None,
    ) -> None:
        """Notify Telegram when an inbox email reports IN_REVIEW, PROCEEDING_FORWARD, ASSESSMENT, or REJECTION."""
        header_map = {
            "PROCEEDING_FORWARD": "📈 <b>APPLICATION MOVING FORWARD</b>",
            "IN_REVIEW": "🔍 <b>APPLICATION IN REVIEW</b>",
            "ASSESSMENT": "💻 <b>ONLINE ASSESSMENT RECEIVED</b>",
            "REJECTION": "❌ <b>APPLICATION UPDATE (NOT SELECTED)</b>",
        }
        header = header_map.get(category)
        if not header:
            return
        role_clean = (role or "").strip()
        role_line = (
            f"\n💼 <b>Role:</b> {_e(role_clean)}"
            if role_clean and role_clean.lower() not in ("role", "role title", "n/a", "null", "unknown")
            else ""
        )
        link_line = f"\n🔗 <b>Link:</b> {_e(link)}" if link else ""
        msg = (
            f"{header}\n\n"
            f"🏢 <b>Company:</b> {_e(company or 'Company')}{role_line}\n"
            f"✉️ <b>Subject:</b> {_e(subject)}\n"
            f"📝 <b>Details:</b> {_e(summary)}{link_line}"
        )
        console.print(f"[cyan]{category}: {company} ({role_clean or 'General'}) — {summary}[/cyan]")
        self.send_telegram_message(msg, channel="jobs")

    def notify_custom_reminder(
        self,
        title: str,
        due_at: object,
        notes: Optional[str] = None,
        job_url: Optional[str] = None,
        application_id: Optional[int] = None,
        is_due_now: bool = True,
        ics_path: Optional[str] = None,
    ) -> None:
        """Send a Telegram + console reminder card when a custom reminder is created or due."""
        when_str = due_at.strftime("%a, %d %b %Y %I:%M %p IST") if hasattr(due_at, "strftime") else str(due_at)
        badge = "⏰ <b>REMINDER DUE NOW!</b>" if is_due_now else "🗓️ <b>REMINDER SCHEDULED</b>"
        rows = []
        if job_url and str(job_url).startswith(("http://", "https://")):
            rows.append([{"text": "🔗 Open Job Posting", "url": str(job_url)}])
        if application_id:
            rows.append([
                {"text": f"✅ Submitted #{application_id}", "callback_data": f"mark_submitted:{application_id}"},
                {"text": f"🗑️ Drop #{application_id}", "callback_data": f"drop_app:{application_id}"},
            ])
        markup = {"inline_keyboard": rows} if rows else None
        notes_line = f"\n📝 <b>Notes:</b> {_e(notes)}" if notes else ""
        url_line = f"\n🔗 {_e(job_url)}" if job_url else ""
        msg = (
            f"{badge}\n\n"
            f"📌 <b>Task:</b> {_e(title)}\n"
            f"📅 <b>When:</b> {_e(when_str)}{notes_line}{url_line}"
        )
        console.print(f"[bold cyan]{'REMINDER DUE' if is_due_now else 'REMINDER SET'}: {title} ({when_str})[/bold cyan]")
        self.send_telegram_message(msg, reply_markup=markup, channel="jobs")
        if ics_path and Path(ics_path).is_file():
            self.send_telegram_document(
                ics_path,
                caption=f"📅 Tap to add <b>{_e(title)}</b> to Google Calendar.",
                channel="jobs",
            )

    def notify_application_followup_form(self, job: Job, app: Application) -> None:
        """Send a Telegram form-like interactive status check for an applied company."""
        console.print(
            Panel.fit(
                f"[bold cyan]🔔 FOLLOW-UP CHECK (#{app.id})[/bold cyan]\n"
                f"{job.company} — {job.title} ({job.location}) | Current: {app.status.value}",
                border_style="cyan",
            )
        )
        markup = {
            "inline_keyboard": [
                [
                    {"text": "🎉 Interview Lined Up", "callback_data": f"status_pick:{app.id}:INTERVIEW_SCHEDULED"},
                    {"text": "💻 OA / Assessment", "callback_data": f"status_pick:{app.id}:ASSESSMENT_SENT"},
                ],
                [
                    {"text": "⏳ Still Waiting", "callback_data": f"status_pick:{app.id}:WAITING"},
                    {"text": "❌ Rejected", "callback_data": f"status_pick:{app.id}:REJECTED"},
                    {"text": "🏆 Offer!", "callback_data": f"status_pick:{app.id}:OFFER"},
                ],
            ]
        }
        msg = (
            f"🔔 <b>COMPANY UPDATE CHECK (#{app.id})</b>\n\n"
            f"🏢 <b>Company:</b> {_e(job.company)}\n"
            f"💼 <b>Role:</b> {_e(job.title)}\n"
            f"📍 <b>Location:</b> {_e(job.location)} ({_e(job.work_mode)})\n"
            f"📌 <b>Current Status:</b> {_e(app.status.value)}\n\n"
            f"Any update or interview lined up? Tap below to update the tracker (if you tap <b>Interview Lined Up</b>, I'll ask for date/time/link to sync your Google Calendar!)."
        )
        self.send_telegram_message(msg, reply_markup=markup, channel="jobs")

    def notify_cold_email_followup(self, job: Job, outreach: ColdOutreach) -> None:
        """Remind user to review/follow up on a drafted or sent cold email in the Outreach chat."""
        if outreach.status == OutreachStatus.AWAITING_APPROVAL:
            self.notify_cold_email_approval(job, outreach)
            return

        markup = {
            "inline_keyboard": [
                [
                    {"text": "🎉 Got Reply / Interview", "callback_data": f"outreach_pick:{outreach.id}:REPLY_INTERVIEW"},
                    {"text": "🔄 Draft Follow-Up", "callback_data": f"outreach_pick:{outreach.id}:FOLLOW_UP"},
                ],
                [
                    {"text": "⏳ No Reply Yet", "callback_data": f"outreach_pick:{outreach.id}:NO_REPLY"},
                ],
            ]
        }
        msg = (
            f"📬 <b>COLD EMAIL FOLLOW-UP CHECK (#{outreach.id})</b>\n\n"
            f"🏢 <b>Company:</b> {_e(job.company)}\n"
            f"💼 <b>Role:</b> {_e(job.title)}\n"
            f"📍 <b>Location:</b> {_e(job.location)}\n"
            f"✉️ <b>Sent To:</b> {_e(outreach.recipient_email)}\n\n"
            f"Have you heard back on this cold email?"
        )
        self.send_telegram_message(msg, reply_markup=markup, channel="outreach")
        cl_path = getattr(outreach, "cover_letter_path", None)
        if cl_path and Path(cl_path).is_file():
            self.send_telegram_document(
                cl_path,
                caption=f"📄 Personalized Cover Letter (#{outreach.id} — {_e(job.company)})",
                channel="outreach",
            )

    def notify_review_required(
        self,
        job: Job,
        app: Application,
        screenshot_path: Optional[str] = None,
        reason: Optional[str] = None,
        batch_tag: Optional[str] = None,
        resume_path: Optional[str] = None,
    ) -> None:
        """Notify user via Console + Telegram with Batch Counter, Experience Required & JD before submission."""
        _, jd_console, jd_tg = self._build_jd_review_block(job, max_jd_chars=1200)
        batch_console = f"[bold magenta]📦 {batch_tag}[/bold magenta]\n" if batch_tag else ""
        batch_tg = f"📦 <b>{_e(batch_tag)}</b>\n" if batch_tag else ""
        console.print(
            Panel.fit(
                f"{batch_console}[bold cyan]APPLICATION REVIEW REQUIRED (ID #{app.id})[/bold cyan]\n"
                f"[bold]Company:[/bold] {job.company} | [bold]Role:[/bold] {job.title}\n"
                f"[bold]Location:[/bold] {job.location} ({job.work_mode})\n"
                f"[bold]Platform:[/bold] {job.platform.upper()} | [bold]Fit Score:[/bold] {app.fit_score}%\n"
                f"[bold]Note:[/bold] {reason or 'Paused before final submit.'}"
                f"{jd_console}\n"
                f"[bold]Approve:[/bold] python main.py approve {app.id}",
                border_style="cyan",
                title="[bold blue]Human-in-the-Loop[/bold blue]",
            )
        )
        markup = {
            "inline_keyboard": [
                [
                    {"text": f"✅ Approve & Submit #{app.id}", "callback_data": f"approve:{app.id}"},
                    {"text": f"⏭️ Skip #{app.id}", "callback_data": f"skip:{app.id}"},
                ],
                [
                    {"text": f"📬 Already Submitted #{app.id}", "callback_data": f"mark_submitted:{app.id}"},
                    {"text": f"🗑️ Drop #{app.id}", "callback_data": f"drop_app:{app.id}"},
                ],
            ]
        }
        caption = (
            f"{batch_tg}📝 <b>APPLICATION READY FOR APPROVAL (#{app.id})</b>\n\n"
            f"🏢 <b>Company:</b> {_e(job.company)}\n"
            f"💼 <b>Role:</b> {_e(job.title)}\n"
            f"📍 <b>Location:</b> {_e(job.location)} ({_e(job.work_mode)})\n"
            f"🌐 <b>Platform:</b> {_e(job.platform.upper())} | <b>Fit:</b> {app.fit_score}%\n"
            f"ℹ️ {_e(reason or 'Ready to submit.')}"
            f"{jd_tg}\n\n"
            f"🔗 {_e(job.job_url)}\n\n"
            f"Tap <b>Approve & Submit</b>, or if you applied/declined on the site tap <b>Already Submitted</b> / <b>Drop</b>."
        )
        self._deliver_with_optional_photo(caption, screenshot_path, reply_markup=markup)
        if resume_path and Path(resume_path).is_file():
            self.send_telegram_document(
                resume_path,
                caption=f"📄 ATS-Tailored Resume (#{app.id} — {_e(job.company)})",
            )

    def notify_application_submitted(
        self,
        job: Job,
        app: Application,
        screenshot_path: Optional[str] = None,
        batch_tag: Optional[str] = None,
    ) -> None:
        """Notify user when an application has been submitted."""
        batch_console = f"[bold magenta]📦 {batch_tag}[/bold magenta]\n" if batch_tag else ""
        batch_tg = f"📦 <b>{_e(batch_tag)}</b>\n" if batch_tag else ""
        console.print(
            Panel.fit(
                f"{batch_console}[bold green]✓ APPLICATION SUBMITTED (#{app.id})[/bold green]\n"
                f"[bold]Company:[/bold] {job.company} | [bold]Role:[/bold] {job.title}\n"
                f"[bold]Location:[/bold] {job.location} ({job.work_mode})\n"
                f"[bold]Platform:[/bold] {job.platform.upper()} | [bold]Fit Score:[/bold] {app.fit_score}%",
                border_style="green",
            )
        )
        caption = (
            f"{batch_tg}✅ <b>APPLIED SUCCESSFULLY (#{app.id})</b>\n\n"
            f"🏢 <b>Company:</b> {_e(job.company)}\n"
            f"💼 <b>Role:</b> {_e(job.title)}\n"
            f"📍 <b>Location:</b> {_e(job.location)} ({_e(job.work_mode)})\n"
            f"🌐 <b>Platform:</b> {_e(job.platform.upper())} | <b>Fit:</b> {app.fit_score}%"
        )
        self._deliver_with_optional_photo(caption, screenshot_path)

    def notify_manual_action_required(
        self,
        job: Job,
        app: Application,
        reason: str,
        screenshot_path: Optional[str] = None,
        hr_phone: Optional[str] = None,
        batch_tag: Optional[str] = None,
        resume_path: Optional[str] = None,
    ) -> None:
        """Notify user with Batch Counter, Experience Required, JD preview, Location & Fit when manual apply/review is needed."""
        _, jd_console, jd_tg = self._build_jd_review_block(job, max_jd_chars=1200)
        batch_console = f"[bold magenta]📦 {batch_tag}[/bold magenta]\n" if batch_tag else ""
        batch_tg = f"📦 <b>{_e(batch_tag)}</b>\n" if batch_tag else ""
        console.print(
            Panel.fit(
                f"{batch_console}[bold yellow]⚠ ACTION NEEDED (#{app.id})[/bold yellow]\n"
                f"[bold]Company:[/bold] {job.company} | [bold]Role:[/bold] {job.title}\n"
                f"[bold]Location:[/bold] {job.location} ({job.work_mode}) | [bold]Fit:[/bold] {app.fit_score}%\n"
                f"[bold]Reason:[/bold] {reason}"
                f"{jd_console}\n"
                f"[bold]URL:[/bold] {job.job_url}",
                border_style="yellow",
            )
        )
        phone_line = f"\n📞 <b>HR Contact:</b> {_e(hr_phone)}" if hr_phone else ""
        rows = []
        if job.job_url and job.job_url.startswith(("http://", "https://")):
            rows.append([{"text": "🔗 Visit Job Page", "url": job.job_url}])
        rows.append([
            {"text": f"✅ Submitted #{app.id}", "callback_data": f"mark_submitted:{app.id}"},
            {"text": f"🗑️ Drop #{app.id}", "callback_data": f"drop_app:{app.id}"},
        ])
        markup = {"inline_keyboard": rows}
        caption = (
            f"{batch_tg}⚠️ <b>MANUAL ACTION NEEDED (#{app.id})</b>\n\n"
            f"🏢 <b>Company:</b> {_e(job.company)}\n"
            f"💼 <b>Role:</b> {_e(job.title)}\n"
            f"📍 <b>Location:</b> {_e(job.location)} ({_e(job.work_mode)})\n"
            f"🌐 <b>Platform:</b> {_e(job.platform.upper())} | <b>Fit:</b> {app.fit_score}%\n"
            f"❗ <b>Reason:</b> {_e(reason)}{phone_line}"
            f"{jd_tg}\n\n"
            f"🔗 {_e(job.job_url)}\n\n"
            f"Tap <b>🔗 Visit Job Page</b> to check manually, then tap <b>✅ Submitted</b> or <b>🗑️ Drop</b>."
        )
        self._deliver_with_optional_photo(caption, screenshot_path, reply_markup=markup)
        if resume_path and Path(resume_path).is_file():
            self.send_telegram_document(
                resume_path,
                caption=f"📄 ATS-Tailored Resume (#{app.id} — {_e(job.company)})",
            )

    def notify_questions_required(
        self,
        job: Job,
        app: Application,
        questions: list,
        screenshot_path: Optional[str] = None,
        reason: Optional[str] = None,
        batch_tag: Optional[str] = None,
    ) -> None:
        """Send numbered screening questions (plus batch progress & validation/fill errors) to Telegram."""
        console_lines = []
        tg_lines = []
        has_errors = False
        for idx, q in enumerate(questions[:10], start=1):
            lbl = q.get("label", "Question")
            opts = q.get("options") or []
            err = (q.get("error") or "").strip()
            if err:
                has_errors = True
            opt_txt = f" [Options: {', '.join(opts[:6])}]" if opts else ""
            err_console = f" ⚠️ Error: {err}" if err else ""
            err_tg = f"\n   ⚠️ <i>Error: {_e(err)}</i>" if err else ""
            console_lines.append(f"{idx}. {lbl}{opt_txt}{err_console}")
            tg_lines.append(f"<b>{idx}.</b> {_e(lbl)}{_e(opt_txt)}{err_tg}")

        q_block = "\n".join(console_lines)
        reason_banner = f"\n[bold red]Details:[/bold red] {reason}\n" if reason else "\n"
        batch_console = f"[bold magenta]📦 {batch_tag}[/bold magenta]\n" if batch_tag else ""
        batch_tg = f"📦 <b>{_e(batch_tag)}</b>\n" if batch_tag else ""
        console.print(
            Panel.fit(
                f"{batch_console}[bold yellow]❓ ANSWERS NEEDED (#{app.id})[/bold yellow]\n"
                f"[bold]Company:[/bold] {job.company} | [bold]Role:[/bold] {job.title}\n"
                f"[bold]Location:[/bold] {job.location}{reason_banner}\n"
                f"{q_block}\n\n"
                f"[bold]Reply via CLI:[/bold] python main.py answer {app.id} \"1=..., 2=...\"",
                border_style="yellow",
                title="[bold cyan]Screening Questions[/bold cyan]",
            )
        )

        markup = {
            "inline_keyboard": [
                [{"text": f"⏭️ Skip Job #{app.id}", "callback_data": f"skip:{app.id}"}]
            ]
        }
        tg_body = "\n".join(tg_lines)
        reason_tg = ""
        if reason and (has_errors or "error" in reason.lower()):
            reason_tg = f"\n⚠️ <b>Form Feedback:</b> {_e(reason)}"
        exp_req = (job.experience_required or "").strip() or extract_experience_required(job.description, job.title)
        exp_line = f"\n🎓 <b>Experience Required:</b> {_e(exp_req)}" if exp_req else ""
        msg = (
            f"{batch_tg}❓ <b>QUESTIONS NEEDED FOR #{app.id}</b>\n\n"
            f"🏢 <b>Company:</b> {_e(job.company)}\n"
            f"💼 <b>Role:</b> {_e(job.title)}\n"
            f"📍 <b>Location:</b> {_e(job.location)} ({_e(job.work_mode)}){exp_line}{reason_tg}\n\n"
            f"{tg_body}\n\n"
            f"💬 <b>Reply directly to this message</b> with your answers (e.g. <code>1=No, 2=0</code> or one per line) "
            f"and I will fill them and continue!"
        )
        if screenshot_path and Path(screenshot_path).is_file():
            self.send_telegram_photo(
                screenshot_path,
                f"📸 Form screen for <b>#{app.id} {_e(job.company)}</b> (Location: {_e(job.location)})",
            )
        self.send_telegram_message(msg, reply_markup=markup)

    def notify_cold_email_approval(
        self,
        job: Job,
        outreach: ColdOutreach,
        pointers: Optional[list] = None,
    ) -> None:
        """Send drafted HR cold email preview to Telegram & console for approval/editing before sending."""
        ptr_summary = "; ".join(pointers[:3]) if pointers else ""
        console.print(
            Panel.fit(
                f"[bold magenta]📧 COLD EMAIL DRAFT READY (Outreach #{outreach.id})[/bold magenta]\n"
                f"[bold]To:[/bold] {outreach.recipient_email}"
                + (f" ({outreach.recipient_name})" if outreach.recipient_name else "")
                + (f"\n[bold]HR Phone:[/bold] {outreach.hr_phone}" if outreach.hr_phone else "")
                + f"\n[bold]Company:[/bold] {job.company} | [bold]Role:[/bold] {job.title}\n"
                f"[bold]Location:[/bold] {job.location} ({job.work_mode})\n"
                f"[bold]Subject:[/bold] {outreach.subject}\n"
                + (f"[bold]Pointers Checked:[/bold] {ptr_summary}\n" if ptr_summary else "")
                + f"[bold]Send / Edit:[/bold] python main.py send-outreach {outreach.id} | edit-outreach {outreach.id}",
                border_style="magenta",
                title="[bold yellow]Cold Email Approval[/bold yellow]",
            )
        )
        markup = {
            "inline_keyboard": [
                [
                    {"text": f"📧 Send Email #{outreach.id}", "callback_data": f"send_email:{outreach.id}"},
                    {"text": f"✏️ Edit Draft #{outreach.id}", "callback_data": f"edit_email:{outreach.id}"},
                    {"text": f"⏭️ Skip #{outreach.id}", "callback_data": f"skip_email:{outreach.id}"},
                ]
            ]
        }
        phone_line = f"\n📞 <b>HR Phone:</b> {_e(outreach.hr_phone)}" if outreach.hr_phone else ""
        attach_names = [Path(p).name for p in (outreach.attachment_path, getattr(outreach, "cover_letter_path", None)) if p]
        attach_name = ", ".join(attach_names) if attach_names else "None"
        ptr_line = f"\n📌 <b>Pointers Followed:</b> {_e(ptr_summary)}" if ptr_summary else ""
        body_preview = _e((outreach.body or "")[:2400])
        msg = (
            f"📧 <b>COLD EMAIL DRAFT READY (#{outreach.id})</b>\n\n"
            f"🏢 <b>Company:</b> {_e(job.company)}\n"
            f"💼 <b>Role:</b> {_e(job.title)}\n"
            f"📍 <b>Location:</b> {_e(job.location)} ({_e(job.work_mode)})\n"
            f"✉️ <b>To:</b> {_e(outreach.recipient_email)}{phone_line}\n"
            f"📎 <b>Attachment:</b> {_e(attach_name)}{ptr_line}\n"
            f"📝 <b>Subject:</b> {_e(outreach.subject)}\n\n"
            f"<pre>{body_preview}</pre>\n\n"
            f"Tap <b>✏️ Edit Draft</b> or reply to this message to tweak it, or tap <b>📧 Send Email</b>."
        )
        if len(msg) > 4000:
            body_preview = _e((outreach.body or "")[:1400])
            msg = (
                f"📧 <b>COLD EMAIL DRAFT READY (#{outreach.id})</b>\n\n"
                f"🏢 <b>Company:</b> {_e(job.company)} | 💼 {_e(job.title)}\n"
                f"✉️ <b>To:</b> {_e(outreach.recipient_email)}{phone_line}\n"
                f"📝 <b>Subject:</b> {_e(outreach.subject)}\n\n"
                f"<pre>{body_preview}</pre>\n\n"
                f"Tap <b>✏️ Edit Draft</b> or <b>📧 Send Email</b>."
            )
        self.send_telegram_message(msg, reply_markup=markup, channel="outreach")
        cl_path = getattr(outreach, "cover_letter_path", None)
        if cl_path and Path(cl_path).is_file():
            self.send_telegram_document(
                cl_path,
                caption=f"📄 Personalized Cover Letter (#{outreach.id} — {_e(job.company)})",
                channel="outreach",
            )

    def notify_cold_email_sent(self, job: Job, outreach: ColdOutreach) -> None:
        """Confirm cold email delivery on console + Telegram."""
        console.print(
            Panel.fit(
                f"[bold green]✓ COLD EMAIL SENT (Outreach #{outreach.id})[/bold green]\n"
                f"[bold]To:[/bold] {outreach.recipient_email}\n"
                f"[bold]Company:[/bold] {job.company} ({job.location}) | [bold]Role:[/bold] {job.title}",
                border_style="green",
            )
        )
        msg = (
            f"✅ <b>COLD EMAIL SENT (#{outreach.id})</b>\n\n"
            f"✉️ <b>To:</b> {_e(outreach.recipient_email)}\n"
            f"🏢 <b>Company:</b> {_e(job.company)}\n"
            f"💼 <b>Role:</b> {_e(job.title)}\n"
            f"📍 <b>Location:</b> {_e(job.location)}"
        )
        self.send_telegram_message(msg, channel="outreach")
