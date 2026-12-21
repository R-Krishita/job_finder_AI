from typing import Optional, List
import typer
from rich.console import Console
from rich.table import Table
from sqlmodel import Session, select

from config.settings import settings
from src.models.profile import CandidateProfile
from src.database.db import init_db, engine
from src.models import Job, Application, Interview, ApplicationStatus, ColdOutreach, OutreachStatus
from src.discovery.engine import JobDiscoveryEngine
from src.ai.matcher import JobFitEvaluator
from src.applier.browser import BrowserManager
from src.applier.orchestrator import ApplicationOrchestrator
from src.communications.email_monitor import EmailMonitor
from src.notifications.notifier import NotificationDispatcher
from src.notifications.reminders import ReminderService

app = typer.Typer(help="AI Job Finder, Auto-Applier & Application Tracker CLI")
console = Console()


@app.callback()
def setup():
    """Ensure database is initialized on any command."""
    init_db()


@app.command()
def login():
    """Open persistent Chrome session to log into LinkedIn and Naukri once."""
    console.print("[bold cyan]Opening persistent browser session for LinkedIn, Naukri, and Indeed...[/bold cyan]")
    console.print("[dim]Sign in manually (including OTP/2FA). Your cookies will be saved in browser_sessions/chrome_profile.[/dim]")
    BrowserManager().open_login_session()
    console.print("[bold green]Session saved successfully.[/bold green]")


@app.command()
def discover(limit: int = 50):
    """Scan Naukri, LinkedIn, Indeed, Google Jobs, and Glassdoor for matching opportunities."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    discovery_engine = JobDiscoveryEngine(profile)
    console.print("[bold blue]Starting job discovery scan across platforms...[/bold blue]")
    summary = discovery_engine.run_discovery(limit_per_source=limit)
    console.print(
        f"[bold green]Discovery complete:[/bold green] {summary['saved_to_db']} jobs saved, "
        f"{summary['filtered_out']} filtered out."
    )


def _evaluate_unprocessed_jobs(profile: CandidateProfile) -> tuple[int, int]:
    """Evaluate newly discovered jobs and queue ones meeting MIN_FIT_SCORE_THRESHOLD."""
    evaluator = JobFitEvaluator(profile)
    with Session(engine) as session:
        existing_job_ids = set(session.exec(select(Application.job_id)).all())
        pending_jobs = [j for j in session.exec(select(Job)).all() if j.id not in existing_job_ids]
        total = len(pending_jobs)
        queued = 0
        discarded = 0

        if total == 0:
            return 0, 0

        console.print(f"[cyan]Evaluating {total} newly discovered job(s) against your profile...[/cyan]")
        for idx, job in enumerate(pending_jobs, start=1):
            match = evaluator.evaluate(job)
            if match.fit_score >= settings.MIN_FIT_SCORE_THRESHOLD and match.verdict != "DISCARD":
                new_app = Application(
                    job_id=job.id,
                    status=ApplicationStatus.QUEUED,
                    fit_score=match.fit_score,
                    fit_analysis=match.reasoning,
                )
                session.add(new_app)
                queued += 1
            else:
                discarded += 1

            if idx % 10 == 0 or idx == total:
                session.commit()
                console.print(
                    f"[dim]  Evaluated {idx}/{total} — queued={queued}, discarded={discarded}[/dim]"
                )

    return queued, discarded


def _run_hunt_pipeline(
    profile: CandidateProfile,
    limit: int = 50,
    batch: int = 5,
    auto: bool = False,
) -> dict:
    """Run one complete discover -> evaluate -> apply -> outreach cycle."""
    console.print("[bold blue][1/4] Discovering jobs across Naukri, LinkedIn, Indeed, Google Jobs & Glassdoor...[/bold blue]")
    discovery_engine = JobDiscoveryEngine(profile)
    disc_summary = discovery_engine.run_discovery(limit_per_source=limit)
    console.print(
        f"[green]  -> Saved {disc_summary.get('saved_to_db', 0)} job(s), filtered out {disc_summary.get('filtered_out', 0)}.[/green]"
    )

    console.print("[bold blue][2/4] Evaluating fit scores...[/bold blue]")
    queued, discarded = _evaluate_unprocessed_jobs(profile)
    console.print(f"[green]  -> Queued {queued} matching job(s), skipped {discarded}.[/green]")

    orchestrator = ApplicationOrchestrator(profile)
    console.print("[bold blue][3/4] Running auto-applier on queued roles...[/bold blue]")
    apply_res = orchestrator.process_queue(max_batch=batch, auto_submit=True if auto else None, dry_run=False)
    console.print(f"[green]  -> Apply batch complete: {apply_res}[/green]")

    console.print("[bold blue][4/4] Scraping HR contacts & drafting cold emails...[/bold blue]")
    outreach_res = orchestrator.scan_and_draft_outreach(only_queued_or_applied=True)
    console.print(f"[green]  -> Outreach complete: {outreach_res}[/green]")
    return {
        "discovered": disc_summary.get("saved_to_db", 0),
        "filtered_out": disc_summary.get("filtered_out", 0),
        "queued": queued,
        "discarded": discarded,
        "apply": apply_res,
        "outreach": outreach_res,
    }


@app.command()
def evaluate():
    """Evaluate discovered jobs against candidate profile and queue high-scoring jobs."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    queued, discarded = _evaluate_unprocessed_jobs(profile)
    console.print(
        f"[bold green]Evaluation finished:[/bold green] Queued {queued} matching applications "
        f"(Threshold >= {settings.MIN_FIT_SCORE_THRESHOLD}%, skipped {discarded})."
    )


@app.command()
def apply(
    batch: int = typer.Option(5, help="Max queued applications to process in this run"),
    auto: bool = typer.Option(False, help="Submit automatically without pausing for approval"),
    dry_run: bool = typer.Option(False, help="Prepare tailored resumes without launching Playwright"),
):
    """Run Playwright auto-applier on QUEUED applications and draft HR cold emails."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    orchestrator = ApplicationOrchestrator(profile)
    mode_label = "autonomous" if auto else ("dry-run" if dry_run else settings.APPLICATION_MODE)

    console.print(f"[bold cyan]Running Playwright application orchestrator (Mode: {mode_label}, Batch: {batch})...[/bold cyan]")
    res = orchestrator.process_queue(max_batch=batch, auto_submit=True if auto else None, dry_run=dry_run)
    console.print(f"[bold green]Processing complete:[/bold green] {res}")


@app.command()
def outreach(
    all_jobs: bool = typer.Option(False, "--all-jobs", help="Scan all discovered jobs (not only queued/applied)"),
):
    """Scrape HR emails/contacts from job descriptions and draft cold emails for approval."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    orchestrator = ApplicationOrchestrator(profile)
    summary = orchestrator.scan_and_draft_outreach(only_queued_or_applied=not all_jobs)
    console.print(f"[bold green]Outreach scan complete:[/bold green] {summary}")


@app.command("send-outreach")
def send_outreach(
    outreach_id: Optional[int] = typer.Argument(None, help="ColdOutreach ID to approve and send"),
    all_pending: bool = typer.Option(False, "--all", help="Approve and send all AWAITING_APPROVAL cold emails"),
):
    """Approve and send drafted HR cold emails via SMTP."""
    if not outreach_id and not all_pending:
        console.print("[red]Provide an Outreach ID (e.g. `python main.py send-outreach 1`) or pass `--all`.[/red]")
        raise typer.Exit(code=1)

    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    orchestrator = ApplicationOrchestrator(profile)
    ids: Optional[List[int]] = None if all_pending else [outreach_id]
    res = orchestrator.send_approved_outreach(ids)
    console.print(f"[bold green]Outreach send result:[/bold green] {res}")


@app.command("skip-outreach")
def skip_outreach(outreach_id: int = typer.Argument(..., help="ColdOutreach ID to mark as SKIPPED")):
    """Mark a drafted HR cold email as SKIPPED."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    orchestrator = ApplicationOrchestrator(profile)
    if orchestrator.skip_outreach(outreach_id):
        console.print(f"[yellow]Outreach #{outreach_id} marked as SKIPPED.[/yellow]")
    else:
        console.print(f"[red]Outreach #{outreach_id} not found.[/red]")


@app.command("show-outreach")
def show_outreach(outreach_id: int = typer.Argument(..., help="ColdOutreach ID to inspect")):
    """Display the full subject, recipient, attachment, and body of a cold email draft."""
    from rich.panel import Panel

    with Session(engine) as session:
        item = session.get(ColdOutreach, outreach_id)
        if not item:
            console.print(f"[red]Outreach #{outreach_id} not found.[/red]")
            raise typer.Exit(code=1)
        job = session.get(Job, item.job_id)
        console.print(
            Panel(
                f"[bold]To:[/bold] {item.recipient_email}\n"
                f"[bold]Company:[/bold] {job.company if job else 'N/A'} | [bold]Role:[/bold] {job.title if job else 'N/A'}\n"
                f"[bold]Attachment:[/bold] {item.attachment_path or 'None'}\n"
                f"[bold]Status:[/bold] {item.status}\n"
                f"[bold]Subject:[/bold] {item.subject}\n\n"
                f"{item.body}",
                title=f"[bold magenta]Cold Outreach #{item.id}[/bold magenta]",
                border_style="magenta",
            )
        )


@app.command("edit-outreach")
def edit_outreach(
    outreach_id: int = typer.Argument(..., help="ColdOutreach ID to edit"),
    subject: Optional[str] = typer.Option(None, "--subject", "-s", help="Set exact email subject"),
    body: Optional[str] = typer.Option(None, "--body", "-b", help="Set exact email body"),
    instruction: Optional[str] = typer.Option(None, "--instruction", "-i", help="Natural-language edit instruction"),
    redraft: bool = typer.Option(False, "--redraft", help="Regenerate draft from JD pointers"),
):
    """Edit or regenerate a cold email draft before sending."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    orchestrator = ApplicationOrchestrator(profile)
    if redraft:
        updated = orchestrator.redraft_outreach(outreach_id)
    else:
        if subject is None and body is None and instruction is None:
            console.print("[red]Provide --subject, --body, --instruction, or --redraft.[/red]")
            raise typer.Exit(code=1)
        updated = orchestrator.update_outreach_draft(
            outreach_id, subject=subject, body=body, instruction=instruction
        )
    if not updated:
        console.print(f"[red]Outreach #{outreach_id} not found.[/red]")
        raise typer.Exit(code=1)
    console.print(f"[bold green]Updated Outreach #{outreach_id}[/bold green] (Subject: {updated.subject})")


@app.command()
def approve(
    app_id: Optional[int] = typer.Argument(None, help="Application ID to approve and submit"),
    all_pending: bool = typer.Option(False, "--all", help="Approve and submit all AWAITING_APPROVAL applications"),
):
    """Approve and submit AWAITING_APPROVAL applications via Playwright."""
    if not app_id and not all_pending:
        console.print("[red]Provide an Application ID (e.g. `python main.py approve 1`) or pass `--all`.[/red]")
        raise typer.Exit(code=1)

    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    orchestrator = ApplicationOrchestrator(profile)
    ids: Optional[List[int]] = None if all_pending else [app_id]
    res = orchestrator.approve_and_submit(ids)
    console.print(f"[bold green]Approval run complete:[/bold green] {res}")


@app.command()
def skip(app_id: int = typer.Argument(..., help="Application ID to mark as SKIPPED")):
    """Mark a queued/awaiting application as SKIPPED."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    orchestrator = ApplicationOrchestrator(profile)
    if orchestrator.skip_application(app_id):
        console.print(f"[yellow]Application #{app_id} marked as SKIPPED.[/yellow]")
    else:
        console.print(f"[red]Application #{app_id} not found.[/red]")


@app.command()
def answer(
    app_id: int = typer.Argument(..., help="Application ID waiting for question answers"),
    answers: str = typer.Argument(..., help="Answers e.g. '1=No, 2=0'"),
):
    """Supply answers to unresolved form questions and resume the Playwright application."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    orchestrator = ApplicationOrchestrator(profile)
    res = orchestrator.resume_with_answers(app_id, answers)
    console.print(f"[bold green]Resumed application #{app_id}:[/bold green] {res}")


@app.command("update-status")
def update_status(
    app_id: int = typer.Argument(..., help="Application ID to update"),
    status: ApplicationStatus = typer.Argument(..., help="New status e.g. INTERVIEW_SCHEDULED, ASSESSMENT_SENT, OFFER, REJECTED"),
    notes: Optional[str] = typer.Option(None, "--notes", "-n", help="Optional notes about this stage"),
):
    """Manually update an application's status in the tracker DB."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    orchestrator = ApplicationOrchestrator(profile)
    updated = orchestrator.update_application_status(app_id, status, notes=notes)
    if not updated:
        console.print(f"[red]Application #{app_id} not found.[/red]")
        raise typer.Exit(code=1)
    console.print(f"[bold green]Application #{app_id} updated to {updated.status.value}.[/bold green]")


@app.command("add-interview")
def add_interview(
    company: str = typer.Argument(..., help="Company name"),
    when: str = typer.Argument(..., help="Date & time e.g. '2026-12-28 15:00'"),
    role: Optional[str] = typer.Option(None, "--role", "-r", help="Role title"),
    stage: str = typer.Option("Technical Round", "--stage", "-s", help="Interview stage"),
    link: Optional[str] = typer.Option(None, "--link", "-l", help="Meeting link or location"),
    app_id: Optional[int] = typer.Option(None, "--app-id", help="Optional Application ID to link"),
):
    """Schedule an interview, generate a Picture-Perfect Prep Packet + .ics Calendar Invite, and notify Telegram."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    orchestrator = ApplicationOrchestrator(profile)
    interview, ics_path, cal_msg = orchestrator.schedule_interview(
        company=company,
        scheduled_dt_str=when,
        role_title=role,
        stage=stage,
        meeting_link=link,
        app_id=app_id,
    )
    console.print(f"[bold green]Interview #{interview.id} scheduled for {interview.company}.[/bold green] ({cal_msg})")


@app.command("check-reminders")
def check_reminders(
    force: bool = typer.Option(False, "--force", help="Send follow-up check forms regardless of age threshold"),
):
    """Send Telegram follow-up forms for applied jobs, cold emails, and 1-week interview prep packets."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    summary = ReminderService(profile).run_all_reminders(force_followups=force)
    console.print(f"[bold green]Reminders processed:[/bold green] {summary}")


def _format_outreach_send_reply(target_id: int, res: dict) -> str:
    details = " ".join(res.get("details") or [])
    if res.get("sent"):
        return f"✅ Cold email #{target_id} sent! {details}".strip()
    if res.get("already_sent"):
        return f"ℹ️ {details or f'Cold email #{target_id} was already sent earlier.'}"
    if res.get("not_found"):
        return f"❌ {details or f'Cold email #{target_id} was not found in the database.'}"
    if res.get("failed"):
        return f"❌ Sending cold email #{target_id} failed: {details}"
    return f"ℹ️ Cold email #{target_id}: {details or res}"


def _parse_direct_email_edit(text: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Support explicit 'subject: ...' / 'body: ...' edits or AI tweak instructions."""
    import re

    cleaned = (text or "").strip()
    m_subj = re.search(r"(?im)^subject:\s*(.+)$", cleaned)
    m_body = re.search(r"(?is)\bbody:\s*(.+)$", cleaned)
    if m_subj or m_body:
        subj = m_subj.group(1).strip() if m_subj else None
        body = m_body.group(1).strip() if m_body else None
        return subj, body, None
    return None, None, cleaned


def _run_telegram_service(
    profile: CandidateProfile,
    monitor: bool = True,
    hunt_fn=None,
    hunt_interval_hours: float = 0.0,
    default_batch: int = 5,
    auto_submit: Optional[bool] = None,
) -> None:
    """Run dual Telegram bots (interactive approvals, edits, forms) + periodic IMAP, reminders, and optional hunts."""
    if not settings.TELEGRAM_BOT_TOKEN:
        console.print("[red]TELEGRAM_BOT_TOKEN is not set in .env.[/red]")
        raise typer.Exit(code=1)

    import asyncio
    import re
    import time
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
    from telegram.ext import (
        ApplicationBuilder,
        CallbackQueryHandler,
        CommandHandler,
        MessageHandler,
        ContextTypes,
        filters,
    )

    orchestrator = ApplicationOrchestrator(profile)
    notifier = NotificationDispatcher()
    allowed_chats = {str(c) for c in (settings.TELEGRAM_CHAT_ID, settings.OUTREACH_TELEGRAM_CHAT_ID) if c}
    pending_edit_outreach: dict[str, int] = {}
    pending_interview_form: dict[str, dict] = {}
    hunt_lock = asyncio.Lock()
    apply_lock = asyncio.Lock()

    def _queued_count() -> int:
        with Session(engine) as s:
            return len(s.exec(select(Application.id).where(Application.status == ApplicationStatus.QUEUED)).all())

    def _next_batch_markup(remaining: int, count: int) -> Optional[InlineKeyboardMarkup]:
        if remaining <= 0:
            return None
        next_n = min(count, remaining)
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"▶️ Process Next Batch ({next_n})", callback_data=f"next_batch:{count}")]]
        )

    async def _run_next_batch(reply_fn, count: int):
        if hunt_lock.locked() or apply_lock.locked():
            await reply_fn("⏳ A Playwright batch or hunt is already running—please wait a moment.")
            return
        queued_now = await asyncio.to_thread(_queued_count)
        if queued_now <= 0:
            await reply_fn("✅ Queue is empty! Send /hunt to discover new matching jobs.")
            return
        await reply_fn(f"⏳ Processing next batch of up to {min(count, queued_now)} queued job(s) ({queued_now} total in queue)...")
        async with apply_lock:
            res = await asyncio.to_thread(
                orchestrator.process_queue,
                max_batch=count,
                auto_submit=auto_submit,
                dry_run=False,
            )
        remaining = await asyncio.to_thread(_queued_count)
        msg = (
            "✅ Batch complete!\n"
            f"• Processed: {res.get('processed', 0)} | Submitted: {res.get('submitted', 0)} | "
            f"Awaiting Approval: {res.get('awaiting_approval', 0)} | Failed: {res.get('failed', 0)}\n"
            f"• Cold Emails Drafted: {res.get('outreach_drafted', 0)} | Remaining in Queue: {remaining}"
        )
        await reply_fn(msg, reply_markup=_next_batch_markup(remaining, count))

    def _bot_state_key(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
        chat_id = str(update.effective_chat.id) if update.effective_chat else "default"
        bot_id = getattr(context.bot, "id", "bot")
        return f"{bot_id}:{chat_id}"

    def _is_authorized(update: Update) -> bool:
        if not allowed_chats:
            return True
        chat = update.effective_chat
        return bool(chat and str(chat.id) in allowed_chats)

    async def handle_start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message:
            return
        queued_now = await asyncio.to_thread(_queued_count)
        await update.message.reply_text(
            "👋 Bot is online and ready!\n\n"
            "Commands:\n"
            "• /next [N] — Process the next batch of QUEUED applications\n"
            "• /pending — Re-send active approval & cold-email buttons\n"
            "• /tracker — View current tracker summary\n"
            "• /hunt — Run discover → evaluate → apply → outreach now\n"
            "• /answer <id> 1=..., 2=... — Reply to screening questions",
            reply_markup=_next_batch_markup(queued_now, default_batch),
        )

    async def handle_pending_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message:
            return
        await update.message.reply_text("🔄 Checking active drafts & pending approvals...")

        def _push_pending():
            sent_apps = 0
            sent_emails = 0
            with Session(engine) as s:
                pending_apps = s.exec(
                    select(Application).where(Application.status == ApplicationStatus.AWAITING_APPROVAL)
                ).all()
                for app_rec in pending_apps:
                    job_rec = s.get(Job, app_rec.job_id)
                    if job_rec:
                        notes_low = (app_rec.notes or "").lower()
                        is_external = any(
                            k in notes_low
                            for k in (
                                "external",
                                "redirects",
                                "no indeed apply",
                                "no linkedin easy",
                                "no naukri",
                                "apply button not found",
                                "access denied",
                                "rate-limited",
                                "visit link",
                                "not reach submit",
                                "login",
                                "captcha",
                            )
                        )
                        if is_external:
                            notifier.notify_manual_action_required(
                                job_rec,
                                app_rec,
                                reason=app_rec.notes or "External company application.",
                            )
                        else:
                            notifier.notify_review_required(job_rec, app_rec, reason=app_rec.notes or "Pending approval from /pending")
                        sent_apps += 1

                pending_emails = s.exec(
                    select(ColdOutreach).where(
                        ColdOutreach.status.in_([OutreachStatus.AWAITING_APPROVAL, OutreachStatus.FAILED])
                    )
                ).all()
                from src.ai.cold_email import extract_application_pointers

                for out_rec in pending_emails:
                    job_rec = s.get(Job, out_rec.job_id)
                    if job_rec:
                        ptrs = extract_application_pointers(job_rec.description or "").get("pointers")
                        notifier.notify_cold_email_approval(job_rec, out_rec, pointers=ptrs)
                        sent_emails += 1
            return sent_apps, sent_emails

        sent_apps, sent_emails = await asyncio.to_thread(_push_pending)
        await update.message.reply_text(
            f"✅ Active items pushed: {sent_apps} application(s), {sent_emails} cold email draft(s)."
        )

    async def handle_tracker_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message:
            return

        def _build_summary() -> tuple[str, int]:
            with Session(engine) as s:
                apps = s.exec(select(Application, Job).join(Job)).all()
                outs = s.exec(select(ColdOutreach, Job).join(Job)).all()
                ivs = s.exec(select(Interview)).all()
                q_count = sum(1 for a, _ in apps if a.status == ApplicationStatus.QUEUED)
                lines = [
                    f"📊 Tracker Summary ({len(apps)} apps, {q_count} queued, {len(outs)} cold emails, {len(ivs)} interviews)"
                ]
                for idx, (a, j) in enumerate(apps[:10], 1):
                    lines.append(f"• App #{a.id} ({idx}): {j.company} — {j.title} [{a.status.value}]")
                for idx, (o, j) in enumerate(outs[:10], 1):
                    lines.append(f"• Mail #{o.id} ({idx}): {j.company} -> {o.recipient_email} [{o.status.value}]")
                for idx, iv in enumerate(ivs[:5], 1):
                    when_txt = iv.scheduled_at.strftime("%Y-%m-%d %H:%M UTC") if iv.scheduled_at else "TBD"
                    lines.append(f"• Interview #{iv.id}: {iv.company} ({when_txt})")
                return "\n".join(lines), q_count

        summary_txt, q_count = await asyncio.to_thread(_build_summary)
        await update.message.reply_text(
            summary_txt[:4000],
            reply_markup=_next_batch_markup(q_count, default_batch),
        )

    async def handle_next_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message:
            return
        count = default_batch
        if context.args:
            try:
                count = max(1, min(25, int(context.args[0])))
            except ValueError:
                await update.message.reply_text("Usage: /next [count], e.g. `/next` or `/next 10`")
                return
        await _run_next_batch(update.message.reply_text, count)

    async def handle_hunt_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message:
            return
        if hunt_lock.locked():
            await update.message.reply_text("⏳ A job hunt cycle is already running—I'll update you when it finishes.")
            return
        await update.message.reply_text("🔎 Running full cycle (discover → evaluate → apply → outreach)...")
        runner = hunt_fn or (lambda: _run_hunt_pipeline(profile))
        async with hunt_lock:
            res = await asyncio.to_thread(runner)
        await update.message.reply_text(
            f"✅ Hunt finished: {res.get('discovered', 0)} new job(s), {res.get('queued', 0)} queued, "
            f"apply={res.get('apply')}, outreach={res.get('outreach')}"
        )

    async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.callback_query:
            return
        query = update.callback_query
        try:
            await query.answer()
        except Exception:
            # Stale callbacks tapped while offline still execute below
            pass

        data = query.data or ""
        parts = data.split(":")
        action = parts[0]
        state_key = _bot_state_key(update, context)

        try:
            if action == "approve" and len(parts) >= 2:
                target_id = int(parts[1])
                await query.message.reply_text(f"⏳ Submitting application #{target_id} via Playwright...")
                res = await asyncio.to_thread(orchestrator.approve_and_submit, [target_id])
                if res.get("submitted"):
                    try:
                        await query.edit_message_reply_markup(reply_markup=None)
                    except Exception:
                        pass
                await query.message.reply_text(f"Done for application #{target_id}: {res}")
            elif action == "skip" and len(parts) >= 2:
                target_id = int(parts[1])
                orchestrator.skip_application(target_id)
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass
                await query.message.reply_text(f"⏭️ Skipped application #{target_id}.")
            elif action == "mark_submitted" and len(parts) >= 2:
                target_id = int(parts[1])
                updated = orchestrator.update_application_status(
                    target_id,
                    ApplicationStatus.SUBMITTED,
                    notes="Marked Submitted via Telegram after visiting site.",
                )
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass
                if updated:
                    with Session(engine) as s:
                        j = s.get(Job, updated.job_id)
                    label = f"{j.company} — {j.title}" if j else f"#{target_id}"
                    await query.message.reply_text(f"✅ Marked application #{target_id} ({label}) as SUBMITTED!")
                else:
                    await query.message.reply_text(f"❌ Application #{target_id} not found.")
            elif action == "drop_app" and len(parts) >= 2:
                target_id = int(parts[1])
                updated = orchestrator.update_application_status(
                    target_id,
                    ApplicationStatus.SKIPPED,
                    notes="Dropped via Telegram after reviewing site.",
                )
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass
                if updated:
                    with Session(engine) as s:
                        j = s.get(Job, updated.job_id)
                    label = f"{j.company} — {j.title}" if j else f"#{target_id}"
                    await query.message.reply_text(f"🗑️ Dropped application #{target_id} ({label}) — marked SKIPPED.")
                else:
                    await query.message.reply_text(f"❌ Application #{target_id} not found.")
            elif action == "send_email" and len(parts) >= 2:
                target_id = int(parts[1])
                await query.message.reply_text(f"⏳ Sending approved cold email #{target_id}...")
                res = await asyncio.to_thread(orchestrator.send_approved_outreach, [target_id])
                if res.get("sent") or res.get("already_sent"):
                    try:
                        await query.edit_message_reply_markup(reply_markup=None)
                    except Exception:
                        pass
                await query.message.reply_text(_format_outreach_send_reply(target_id, res))
            elif action == "edit_email" and len(parts) >= 2:
                target_id = int(parts[1])
                pending_edit_outreach[state_key] = target_id
                await query.message.reply_text(
                    f"✏️ Editing Cold Email #{target_id}.\n"
                    "Reply with either:\n"
                    "• `subject: Your new subject` and/or `body: Your full new body`\n"
                    "• OR a tweak instruction like `Make it shorter and mention my Power BI dashboard`."
                )
            elif action == "skip_email" and len(parts) >= 2:
                target_id = int(parts[1])
                ok = orchestrator.skip_outreach(target_id)
                if ok:
                    try:
                        await query.edit_message_reply_markup(reply_markup=None)
                    except Exception:
                        pass
                    await query.message.reply_text(f"⏭️ Skipped cold email #{target_id}.")
                else:
                    await query.message.reply_text(f"❌ Cold email #{target_id} was not found.")
            elif action == "next_batch":
                count = int(parts[1]) if len(parts) >= 2 else default_batch
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass
                await _run_next_batch(query.message.reply_text, count)
            elif action == "status_pick" and len(parts) >= 3:
                app_id = int(parts[1])
                picked = parts[2]
                if picked == "WAITING":
                    orchestrator.update_application_status(app_id, ApplicationStatus.SUBMITTED, notes="Confirmed still waiting.")
                    await query.message.reply_text(f"⏳ Noted—keeping application #{app_id} as SUBMITTED / Waiting.")
                elif picked == "INTERVIEW_SCHEDULED":
                    with Session(engine) as s:
                        app_rec = s.get(Application, app_id)
                        job_rec = s.get(Job, app_rec.job_id) if app_rec else None
                    comp = job_rec.company if job_rec else f"App #{app_id}"
                    role_t = job_rec.title if job_rec else None
                    pending_interview_form[state_key] = {"app_id": app_id, "company": comp, "role": role_t}
                    await query.message.reply_text(
                        f"🎉 Great news for {comp} (#{app_id})!\n"
                        "Reply with the interview details in this format so I can sync your Google Calendar & prep packet:\n"
                        "Stage | YYYY-MM-DD HH:MM | Meeting Link (optional)\n\n"
                        "Example:\nTechnical Round | 2026-12-29 15:00 | https://meet.google.com/abc-defg-hij"
                    )
                else:
                    new_st = ApplicationStatus(picked)
                    orchestrator.update_application_status(app_id, new_st, notes=f"Updated via Telegram ({new_st.value}).")
                    await query.message.reply_text(f"✅ Updated application #{app_id} to {new_st.value}.")
            elif action == "outreach_pick" and len(parts) >= 3:
                out_id = int(parts[1])
                choice = parts[2]
                if choice == "NO_REPLY":
                    await query.message.reply_text(f"⏳ Noted—keeping Outreach #{out_id} as waiting.")
                elif choice == "FOLLOW_UP":
                    await query.message.reply_text(f"🔄 Drafting a polite follow-up for Outreach #{out_id}...")
                    await asyncio.to_thread(orchestrator.draft_followup_outreach, out_id)
                elif choice == "REPLY_INTERVIEW":
                    with Session(engine) as s:
                        out_rec = s.get(ColdOutreach, out_id)
                        job_rec = s.get(Job, out_rec.job_id) if out_rec else None
                        app_rec = s.exec(select(Application).where(Application.job_id == job_rec.id)).first() if job_rec else None
                    comp = job_rec.company if job_rec else f"Outreach #{out_id}"
                    role_t = job_rec.title if job_rec else None
                    pending_interview_form[state_key] = {
                        "app_id": app_rec.id if app_rec else None,
                        "company": comp,
                        "role": role_t,
                    }
                    await query.message.reply_text(
                        f"🎉 Awesome! Reply with the interview details for {comp}:\n"
                        "Stage | YYYY-MM-DD HH:MM | Meeting Link (optional)"
                    )
        except Exception as e:
            await query.message.reply_text(f"❌ Error handling '{action}': {e}")

    async def handle_answer_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message:
            return
        text = (update.message.text or "").strip()
        m = re.match(r"^/answer\s+(\d+)\s+(.+)$", text, re.DOTALL)
        if not m:
            await update.message.reply_text("Usage: /answer <id> 1=Yes, 2=0")
            return
        target_id = int(m.group(1))
        reply_text = m.group(2).strip()
        await update.message.reply_text(f"⏳ Filling your answers for #{target_id} and resuming in Playwright...")
        res = await asyncio.to_thread(orchestrator.resume_with_answers, target_id, reply_text)
        await update.message.reply_text(f"Resumed #{target_id}: {res}")

    async def handle_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message or not update.message.text:
            return
        state_key = _bot_state_key(update, context)
        replied = update.message.reply_to_message
        src_txt = (replied.text or replied.caption or "") if replied else ""

        # 1. Check if completing an Interview Schedule mini-form
        if state_key in pending_interview_form:
            form_ctx = pending_interview_form.pop(state_key)
            parts = [p.strip() for p in update.message.text.split("|")]
            if len(parts) == 1:
                stage, when_str, link = "Technical Round", parts[0], None
            elif len(parts) == 2:
                stage, when_str, link = parts[0], parts[1], None
            else:
                stage, when_str, link = parts[0], parts[1], parts[2]
            try:
                await update.message.reply_text(f"⏳ Scheduling interview for {form_ctx['company']}, generating prep packet & calendar invite...")
                interview, _, cal_msg = await asyncio.to_thread(
                    orchestrator.schedule_interview,
                    form_ctx["company"],
                    when_str,
                    form_ctx["role"],
                    stage,
                    link,
                    form_ctx.get("app_id"),
                )
                await update.message.reply_text(f"✅ Interview #{interview.id} saved! {cal_msg}")
            except Exception as e:
                pending_interview_form[state_key] = form_ctx
                await update.message.reply_text(
                    f"❌ Could not parse date/time ({e}). Please reply as:\nStage | YYYY-MM-DD HH:MM | Link"
                )
            return

        # 2. Check if editing a Cold Email draft
        edit_outreach_id = pending_edit_outreach.pop(state_key, None)
        if edit_outreach_id is None and replied:
            m_out = re.search(r"COLD EMAIL DRAFT READY \(#(\d+)\)", src_txt)
            if m_out:
                edit_outreach_id = int(m_out.group(1))

        if edit_outreach_id is not None:
            await update.message.reply_text(f"⏳ Updating Cold Email #{edit_outreach_id}...")
            new_subj, new_body, instruction = _parse_direct_email_edit(update.message.text)
            updated = await asyncio.to_thread(
                orchestrator.update_outreach_draft,
                edit_outreach_id,
                new_subj,
                new_body,
                instruction,
                True,
            )
            if not updated:
                await update.message.reply_text(f"❌ Could not find Outreach #{edit_outreach_id}.")
            return

        # 3. Otherwise check if answering Job Application screening questions
        target_id = None
        if replied:
            m = re.search(r"QUESTIONS NEEDED FOR #(\d+)", src_txt)
            if m:
                target_id = int(m.group(1))

        if target_id is None:
            target_id = orchestrator.get_latest_pending_question_app_id()

        if target_id is None:
            return

        await update.message.reply_text(f"⏳ Got your answers for #{target_id}. Filling form and continuing...")
        res = await asyncio.to_thread(orchestrator.resume_with_answers, target_id, update.message.text)
        await update.message.reply_text(f"Resumed #{target_id}: {res}")

    tokens = []
    if settings.TELEGRAM_BOT_TOKEN:
        tokens.append(settings.TELEGRAM_BOT_TOKEN)
    if settings.OUTREACH_TELEGRAM_BOT_TOKEN and settings.OUTREACH_TELEGRAM_BOT_TOKEN not in tokens:
        tokens.append(settings.OUTREACH_TELEGRAM_BOT_TOKEN)

    def _register_handlers(bot_app):
        bot_app.add_handler(CommandHandler("start", handle_start_cmd))
        bot_app.add_handler(CommandHandler("help", handle_start_cmd))
        bot_app.add_handler(CommandHandler("next", handle_next_cmd))
        bot_app.add_handler(CommandHandler("apply", handle_next_cmd))
        bot_app.add_handler(CommandHandler("pending", handle_pending_cmd))
        bot_app.add_handler(CommandHandler("tracker", handle_tracker_cmd))
        bot_app.add_handler(CommandHandler("hunt", handle_hunt_cmd))
        bot_app.add_handler(CommandHandler("answer", handle_answer_cmd))
        bot_app.add_handler(CallbackQueryHandler(handle_callback))
        bot_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_reply))

    def _run_periodic_cycle():
        if settings.SMTP_EMAIL and settings.SMTP_APP_PASSWORD:
            try:
                mon = EmailMonitor(profile)
                with Session(engine) as s:
                    summary = mon.scan_live_gmail_imap(s)
                    for iv in summary.get("interviews", []):
                        notifier.notify_interview_scheduled(iv, ics_path=iv.calendar_event_id)
            except Exception as e:
                console.print(f"[yellow]IMAP monitor cycle note: {e}[/yellow]")
        try:
            ReminderService(profile).run_all_reminders(force_followups=False)
        except Exception as e:
            console.print(f"[yellow]Reminder cycle note: {e}[/yellow]")

    async def _run_all():
        apps = []
        for tok in tokens:
            bot_app = ApplicationBuilder().token(tok).build()
            _register_handlers(bot_app)
            await bot_app.initialize()
            await bot_app.start()
            await bot_app.updater.start_polling()
            apps.append(bot_app)

        hunt_note = (
            f" + hunt every {hunt_interval_hours:g}h" if (hunt_fn and hunt_interval_hours > 0) else ""
        )
        console.print(
            f"[bold green]Telegram interactive listener running ({len(apps)} bot(s)"
            + (f" + monitor every {settings.CHECK_EMAIL_INTERVAL_MINUTES}m" if monitor else "")
            + hunt_note
            + ", Ctrl+C to stop)...[/bold green]"
        )

        async def _monitor_loop():
            interval = max(60, settings.CHECK_EMAIL_INTERVAL_MINUTES * 60)
            hunt_interval_sec = hunt_interval_hours * 3600 if (hunt_fn and hunt_interval_hours > 0) else 0
            last_hunt_ts = time.monotonic()

            while True:
                await asyncio.to_thread(_run_periodic_cycle)
                if hunt_interval_sec and (time.monotonic() - last_hunt_ts) >= hunt_interval_sec:
                    if not hunt_lock.locked():
                        async with hunt_lock:
                            try:
                                res = await asyncio.to_thread(hunt_fn)
                                console.print(f"[bold green]Scheduled hunt complete:[/bold green] {res}")
                            except Exception as e:
                                console.print(f"[yellow]Scheduled hunt cycle note: {e}[/yellow]")
                        last_hunt_ts = time.monotonic()
                await asyncio.sleep(interval)

        mon_task = asyncio.create_task(_monitor_loop()) if (monitor or (hunt_fn and hunt_interval_hours > 0)) else None
        try:
            await asyncio.Event().wait()
        finally:
            if mon_task:
                mon_task.cancel()
            for bot_app in apps:
                await bot_app.updater.stop()
                await bot_app.stop()
                await bot_app.shutdown()

    asyncio.run(_run_all())


@app.command()
def telegram_bot(
    monitor: bool = typer.Option(True, "--monitor/--no-monitor", help="Also run periodic Gmail IMAP + reminder checks"),
):
    """Run interactive Telegram bot listener (approvals, forms, edits, replies) + optional monitor loop."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    _run_telegram_service(profile, monitor=monitor)


@app.command()
def autopilot(
    limit: int = typer.Option(50, help="Max jobs to discover per platform per hunt cycle"),
    batch: int = typer.Option(5, help="Max queued applications to process per hunt cycle"),
    hunt_hours: float = typer.Option(6.0, help="Hours between automatic hunt cycles (0 = startup hunt only)"),
    auto: bool = typer.Option(False, help="Auto-submit applications without pausing for review"),
    no_hunt: bool = typer.Option(False, "--no-hunt", help="Skip initial discovery/apply hunt and start monitor immediately"),
):
    """MASTER COMMAND: Run discover -> evaluate -> apply -> outreach, then continuously monitor Gmail, reminders & Telegram bots."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    console.print("[bold cyan]🚀 Starting Job Finder AI Autopilot...[/bold cyan]")

    def _hunt():
        return _run_hunt_pipeline(profile, limit=limit, batch=batch, auto=auto)

    if not no_hunt:
        console.print("[bold blue]Running startup hunt cycle (discover -> evaluate -> apply -> outreach)...[/bold blue]")
        res = _hunt()
        console.print(f"[bold green]Startup hunt complete:[/bold green] {res}")

    _run_telegram_service(
        profile,
        monitor=True,
        hunt_fn=_hunt,
        hunt_interval_hours=hunt_hours,
        default_batch=batch,
        auto_submit=True if auto else None,
    )


@app.command()
def check_emails(
    mock: bool = typer.Option(False, "--mock", help="Run offline sample email test instead of live Gmail IMAP"),
    days: int = typer.Option(7, help="Number of past days to scan in Gmail IMAP"),
):
    """Scan Gmail IMAP inbox for interview invitations, assessments, and rejections."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    monitor = EmailMonitor(profile)
    notifier = NotificationDispatcher()

    with Session(engine) as session:
        if mock:
            sample_emails = [
                {
                    "id": "email_test_interview_mock_1",
                    "sender": "talent@acme-ai.com",
                    "subject": "Interview Invitation: ML Engineer at Acme AI",
                    "body": "Hi Krishita,\nWe would like to schedule a Technical Round on 2026-12-26 15:00 IST. Join via Google Meet: https://meet.google.com/xyz-abcd-efg",
                }
            ]
            summary = monitor.scan_inbox_messages(sample_emails, session)
        else:
            summary = monitor.scan_live_gmail_imap(session, lookback_days=days)

        for interview in summary.get("interviews", []):
            notifier.notify_interview_scheduled(interview, ics_path=interview.calendar_event_id)

        console.print(
            f"[bold green]Email scan finished:[/bold green] scanned={summary.get('scanned', len(summary.get('interviews', [])))}, "
            f"interviews={len(summary.get('interviews', []))}, "
            f"assessments={len(summary.get('assessments', []))}, "
            f"rejections={len(summary.get('rejections', []))}, "
            f"bounces={len(summary.get('bounces', []))}"
        )


@app.command()
def tracker():
    """Display the live application, cold outreach, and interview tracker tables."""
    with Session(engine) as session:
        statement = select(Application, Job).join(Job)
        results = session.exec(statement).all()

        table = Table(title="Live Job Application & Interview Tracker", border_style="cyan")
        table.add_column("S.No.", justify="right", style="cyan")
        table.add_column("Company", style="bold white")
        table.add_column("Role", style="magenta")
        table.add_column("Location", style="cyan")
        table.add_column("Platform", style="green")
        table.add_column("Fit Score", justify="right")
        table.add_column("Status", style="yellow")
        table.add_column("Notes", style="dim")

        for s_no, (app_rec, job_rec) in enumerate(results, start=1):
            status_color = {
                ApplicationStatus.SUBMITTED: "[green]SUBMITTED[/green]",
                ApplicationStatus.INTERVIEW_SCHEDULED: "[bold green]🎉 INTERVIEW[/bold green]",
                ApplicationStatus.AWAITING_APPROVAL: "[yellow]AWAITING APPROVAL[/yellow]",
                ApplicationStatus.QUEUED: "[blue]QUEUED[/blue]",
                ApplicationStatus.REJECTED: "[red]REJECTED[/red]",
                ApplicationStatus.SKIPPED: "[dim]SKIPPED[/dim]",
                ApplicationStatus.FAILED: "[red]FAILED[/red]",
            }.get(app_rec.status, str(app_rec.status))

            table.add_row(
                str(s_no),
                job_rec.company,
                job_rec.title or "N/A",
                job_rec.location or "N/A",
                job_rec.platform.upper(),
                f"{app_rec.fit_score}%",
                status_color,
                (app_rec.notes or "")[:45],
            )

        console.print(table)

        outreaches = session.exec(select(ColdOutreach, Job).join(Job)).all()
        if outreaches:
            out_table = Table(title="HR Contact & Cold Email Outreach", border_style="magenta")
            out_table.add_column("S.No.", justify="right", style="cyan")
            out_table.add_column("Company", style="bold white")
            out_table.add_column("Role", style="magenta")
            out_table.add_column("Location", style="cyan")
            out_table.add_column("HR Email", style="blue")
            out_table.add_column("Phone", style="dim")
            out_table.add_column("Status", style="yellow")

            for s_no, (out_rec, job_rec) in enumerate(outreaches, start=1):
                out_table.add_row(
                    str(s_no),
                    job_rec.company,
                    job_rec.title or "N/A",
                    job_rec.location or "N/A",
                    out_rec.recipient_email,
                    out_rec.hr_phone or "-",
                    out_rec.status.value if hasattr(out_rec.status, "value") else str(out_rec.status),
                )
            console.print(out_table)

        interviews = session.exec(select(Interview)).all()
        if interviews:
            int_table = Table(title="Upcoming / Detected Interviews", border_style="green")
            int_table.add_column("S.No.", justify="right", style="cyan")
            int_table.add_column("Company", style="bold white")
            int_table.add_column("Role", style="magenta")
            int_table.add_column("Stage", style="cyan")
            int_table.add_column("Scheduled At", style="yellow")
            int_table.add_column("Meeting Link", style="blue")
            int_table.add_column("Prep Ready", style="green")
            int_table.add_column("Status", style="green")

            for s_no, int_rec in enumerate(interviews, start=1):
                when_txt = int_rec.scheduled_at.strftime("%Y-%m-%d %H:%M UTC") if int_rec.scheduled_at else "TBD"
                int_table.add_row(
                    str(s_no),
                    int_rec.company,
                    int_rec.role_title or "Technical Role",
                    int_rec.interview_stage,
                    when_txt,
                    int_rec.meeting_link or "N/A",
                    "Yes" if int_rec.prep_brief else "No",
                    int_rec.status.value if hasattr(int_rec.status, "value") else str(int_rec.status),
                )
            console.print(int_table)


if __name__ == "__main__":
    app()
