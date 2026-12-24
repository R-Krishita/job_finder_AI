import math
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
from src.applier.naukri_status import NaukriStatusSync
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


def _get_queue_counts(platforms: Optional[List[str]] = None) -> tuple[int, int, dict[str, int]]:
    """Return (matching_auto_or_filtered_count, total_queued_count, by_platform_counts)."""
    with Session(engine) as s:
        rows = s.exec(
            select(Application, Job).join(Job).where(Application.status == ApplicationStatus.QUEUED)
        ).all()
        by_plat: dict[str, int] = {}
        auto_total = 0
        for _, j in rows:
            p = (j.platform or "other").lower()
            by_plat[p] = by_plat.get(p, 0) + 1
            if ApplicationOrchestrator._needs_browser_for_apply(j):
                auto_total += 1
        if platforms:
            target = sum(by_plat.get(p.lower(), 0) for p in platforms)
        else:
            target = auto_total
        return target, len(rows), by_plat


def _format_hunt_summary_text(res: dict) -> str:
    """Build a crisp hunt summary showing batches created, done, remaining, and portal queues."""
    bs = res.get("batch_summary") or {}
    batch_sz = bs.get("batch_size", 5)
    hunt_new_b = bs.get("hunt_new_batches", 0)
    tot_b = bs.get("total_batches", 0)
    done_b = bs.get("batches_done", 0)
    rem_b = bs.get("batches_remaining", 0)
    rem_jobs = bs.get("remaining_scope_jobs", 0)
    by_plat = bs.get("by_plat") or {}
    plat_parts = [
        f"{k.upper()}: {v} ({math.ceil(v / batch_sz)}b)"
        for k, v in sorted(by_plat.items())
    ]
    plat_line = ", ".join(plat_parts) if plat_parts else "0"
    ap = res.get("apply") or {}
    return (
        f"🎯 HUNT COMPLETE!\n"
        f"• Discovered: {res.get('discovered', 0)} new | Newly Queued: {res.get('queued', 0)} ({hunt_new_b} new batch(es) @ {batch_sz}/batch)\n"
        f"• Active Automated Batches: {tot_b} total | {done_b} done | {rem_b} remaining ({rem_jobs} job(s) left)\n"
        f"• This Batch Result: {ap.get('submitted', 0)} submitted, {ap.get('awaiting_approval', 0)} awaiting review, {ap.get('failed', 0)} failed\n"
        f"• Remaining Queue by Portal: {plat_line}"
    )


def _run_hunt_pipeline(
    profile: CandidateProfile,
    limit: int = 50,
    batch: int = 5,
    auto: bool = False,
    platforms: Optional[List[str]] = None,
    notify_telegram: bool = True,
) -> dict:
    """Run one complete discover -> evaluate -> apply -> outreach cycle."""
    disc_summary = {"saved_to_db": 0, "filtered_out": 0}
    queued, discarded = 0, 0
    apply_res: dict = {}
    outreach_res: dict = {}

    pre_scope, pre_all, _ = _get_queue_counts(platforms)

    console.print("[bold blue][1/4] Discovering jobs across Naukri, LinkedIn, Indeed, Google Jobs & Glassdoor...[/bold blue]")
    try:
        disc_summary = JobDiscoveryEngine(profile).run_discovery(limit_per_source=limit)
        console.print(
            f"[green]  -> Saved {disc_summary.get('saved_to_db', 0)} job(s), filtered out {disc_summary.get('filtered_out', 0)}.[/green]"
        )
    except Exception as e:
        console.print(f"[yellow]  -> Discovery note (continuing): {e}[/yellow]")

    console.print("[bold blue][2/4] Evaluating fit scores...[/bold blue]")
    try:
        queued, discarded = _evaluate_unprocessed_jobs(profile)
        console.print(f"[green]  -> Queued {queued} matching job(s), skipped {discarded}.[/green]")
    except Exception as e:
        console.print(f"[yellow]  -> Evaluation note (continuing): {e}[/yellow]")

    post_eval_scope, post_eval_all, post_by_plat = _get_queue_counts(platforms)
    batch_sz = max(1, batch)
    ApplicationOrchestrator.reset_batch_counter()

    orchestrator = ApplicationOrchestrator(profile)
    console.print("[bold blue][3/4] Running auto-applier on queued roles...[/bold blue]")
    try:
        apply_res = orchestrator.process_queue(
            max_batch=batch,
            auto_submit=True if auto else None,
            dry_run=False,
            platforms=platforms,
        )
        console.print(f"[green]  -> Apply batch complete: {apply_res}[/green]")
    except Exception as e:
        console.print(f"[yellow]  -> Apply batch note (continuing): {e}[/yellow]")

    console.print("[bold blue][4/4] Scraping HR contacts & drafting cold emails...[/bold blue]")
    try:
        outreach_res = orchestrator.scan_and_draft_outreach(only_queued_or_applied=True)
        console.print(f"[green]  -> Outreach complete: {outreach_res}[/green]")
    except Exception as e:
        console.print(f"[yellow]  -> Outreach note (continuing): {e}[/yellow]")

    rem_scope, _, rem_by_plat = _get_queue_counts(platforms)
    b_info = apply_res.get("batch_info") or {}
    batches_done = b_info.get("batches_done", 0)
    batches_remaining = math.ceil(rem_scope / batch_sz) if rem_scope > 0 else 0
    total_batches = batches_done + batches_remaining if (batches_done or batches_remaining) else math.ceil(post_eval_scope / batch_sz)
    new_scope_jobs = max(0, post_eval_scope - pre_scope)
    hunt_new_batches = math.ceil(queued / batch_sz) if queued > 0 else 0

    result = {
        "discovered": disc_summary.get("saved_to_db", 0),
        "filtered_out": disc_summary.get("filtered_out", 0),
        "queued": queued,
        "discarded": discarded,
        "apply": apply_res,
        "outreach": outreach_res,
        "batch_summary": {
            "batch_size": batch_sz,
            "hunt_new_auto_jobs": new_scope_jobs,
            "hunt_new_total_jobs": max(0, post_eval_all - pre_all),
            "hunt_new_batches": hunt_new_batches,
            "batches_done": batches_done,
            "batches_remaining": batches_remaining,
            "total_batches": total_batches,
            "remaining_scope_jobs": rem_scope,
            "by_plat": rem_by_plat,
            "post_eval_by_plat": post_by_plat,
        },
    }
    summary_txt = _format_hunt_summary_text(result)
    console.print(f"[bold cyan]{summary_txt}[/bold cyan]")
    if notify_telegram:
        NotificationDispatcher().send_telegram_message(summary_txt, channel="jobs")
    return result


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
    platform: Optional[List[str]] = typer.Option(None, "--platform", "-p", help="Only process specific portal(s), e.g. -p linkedin or -p indeed"),
    include_manual: bool = typer.Option(False, "--include-manual", help="Also include manual-handoff portals like Naukri"),
):
    """Run Playwright auto-applier on QUEUED applications and draft HR cold emails."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    orchestrator = ApplicationOrchestrator(profile)
    mode_label = "autonomous" if auto else ("dry-run" if dry_run else settings.APPLICATION_MODE)
    plat_label = ", ".join(platform) if platform else ("all" if include_manual else "linkedin, indeed")

    console.print(f"[bold cyan]Running Playwright application orchestrator (Mode: {mode_label}, Batch: {batch}, Portals: {plat_label})...[/bold cyan]")
    res = orchestrator.process_queue(
        max_batch=batch,
        auto_submit=True if auto else None,
        dry_run=dry_run,
        include_manual_portals=include_manual,
        platforms=platform,
    )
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
        cl_block = f"\n\n[bold]Cover Letter:[/bold]\n{item.cover_letter_text}" if item.cover_letter_text else ""
        console.print(
            Panel(
                f"[bold]To:[/bold] {item.recipient_email}\n"
                f"[bold]Company:[/bold] {job.company if job else 'N/A'} | [bold]Role:[/bold] {job.title if job else 'N/A'}\n"
                f"[bold]Resume Attachment:[/bold] {item.attachment_path or 'None'}\n"
                f"[bold]Cover Letter PDF:[/bold] {item.cover_letter_path or 'None'}\n"
                f"[bold]Status:[/bold] {item.status}\n"
                f"[bold]Subject:[/bold] {item.subject}\n\n"
                f"{item.body}{cl_block}",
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


@app.command("update-role")
def update_role(
    target: str = typer.Argument(..., help="Application ID (e.g. 10) or Company name (e.g. 'Sciative Solutions')"),
    new_role: str = typer.Argument(..., help="New position / role title"),
):
    """Change the applied position/role title in the tracker DB."""
    res = NaukriStatusSync().update_job_role(target, new_role)
    if not res:
        console.print(f"[red]Could not find application matching '{target}'.[/red]")
        raise typer.Exit(code=1)
    console.print(
        f"[bold green]Updated #{res['app_id']} ({res['company']}):[/bold green] "
        f"{res['old_role']} -> [bold]{res['new_role']}[/bold]"
    )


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


@app.command("add-reminder")
def add_reminder(
    title: str = typer.Argument(..., help="Reminder task e.g. 'Complete Google Cloud ML Engineer certification'"),
    when: str = typer.Argument(..., help="Due date/time e.g. '2027-01-30 10:00'"),
    notes: str = typer.Option("", "--notes", "-n", help="Optional notes"),
    link: Optional[str] = typer.Option(None, "--link", "-l", help="Optional job/resource URL"),
    app_id: Optional[int] = typer.Option(None, "--app-id", help="Optional Application ID to link"),
):
    """Save a scheduled reminder, email a Google Calendar .ics invite, and send to Telegram."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    rem, cal_msg = ReminderService(profile).add_custom_reminder(
        title=title,
        due_str=when,
        notes=notes,
        job_url=link,
        application_id=app_id,
        notify=True,
    )
    console.print(f"[bold green]Reminder #{rem.id} saved:[/bold green] {rem.title} ({cal_msg})")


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
    default_platforms: Optional[List[str]] = None,
    auto_reload: bool = False,
) -> bool:
    """
    Run Telegram bots (interactive approvals, edits, forms) + periodic IMAP, reminders, and optional hunts.
    Returns True when stopping specifically for an auto-reload code/config restart.
    """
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
    status_sync = NaukriStatusSync()
    notifier = NotificationDispatcher()
    allowed_chats = {
        str(c)
        for c in (
            settings.TELEGRAM_CHAT_ID,
            settings.OUTREACH_TELEGRAM_CHAT_ID,
            settings.STATUS_TELEGRAM_CHAT_ID,
        )
        if c
    }
    status_bot_id = (
        settings.STATUS_TELEGRAM_BOT_TOKEN.split(":", 1)[0]
        if settings.STATUS_TELEGRAM_BOT_TOKEN and ":" in settings.STATUS_TELEGRAM_BOT_TOKEN
        else None
    )
    pending_edit_outreach: dict[str, int] = {}
    pending_interview_form: dict[str, dict] = {}
    hunt_lock = asyncio.Lock()
    apply_lock = asyncio.Lock()
    naukri_sync_cooldown_until = 0.0
    naukri_block_notified = False

    def _is_status_bot(context: ContextTypes.DEFAULT_TYPE) -> bool:
        return bool(status_bot_id and str(getattr(context.bot, "id", "")) == status_bot_id)

    @staticmethod
    def _format_status_changes(changes: list) -> str:
        if not changes:
            return "ℹ️ Could not find any company/status updates in that message."
        icons = {"created": "🆕 Added", "updated": "🔄 Updated", "unchanged": "✔️ Already up to date"}
        lines = [f"📌 <b>DB Status Sync ({len(changes)} item(s)):</b>"]
        for ch in changes:
            tag = icons.get(ch["action"], "•")
            lines.append(
                f"{tag} — <b>{ch['company']}</b> | {ch['role']} → <code>{ch['status']}</code> ({ch['badge']})"
            )
        return "\n".join(lines)[:4000]

    async def _process_status_text(reply_fn, raw_text: str, source_label: str = "Manual Status"):
        m_role = re.match(r"^(?:change\s+role|rename|role)\s*:\s*([^|]+)\|(.+)$", (raw_text or "").strip(), re.IGNORECASE)
        if m_role:
            res = await asyncio.to_thread(status_sync.update_job_role, m_role.group(1).strip(), m_role.group(2).strip())
            if not res:
                await reply_fn(f"❌ Could not find '{m_role.group(1).strip()}' in tracker DB.")
                return
            await reply_fn(
                f"✏️ <b>Updated Position (#{res['app_id']} — {res['company']})</b>\n"
                f"<s>{res['old_role']}</s> → <b>{res['new_role']}</b>",
                parse_mode="HTML",
            )
            return

        items = await asyncio.to_thread(status_sync.parse_manual_text, raw_text)
        if not items:
            await reply_fn(
                "ℹ️ I couldn't parse any status lines. Try:\n"
                "<code>Company | Role | Status</code>\n"
                "or <code>role: Company | New Role</code>"
            )
            return
        changes = await asyncio.to_thread(status_sync.apply_status_updates, items, source_label)
        await reply_fn(_format_status_changes(changes), parse_mode="HTML")

    def _queued_breakdown() -> tuple[int, dict[str, int]]:
        with Session(engine) as s:
            rows = s.exec(
                select(Application, Job).join(Job).where(Application.status == ApplicationStatus.QUEUED)
            ).all()
            by_plat: dict[str, int] = {}
            auto_total = 0
            for _, j in rows:
                p = (j.platform or "other").lower()
                by_plat[p] = by_plat.get(p, 0) + 1
                if orchestrator._needs_browser_for_apply(j):
                    auto_total += 1
            return auto_total, by_plat

    def _queued_count(platforms: Optional[List[str]] = None) -> int:
        auto_total, by_plat = _queued_breakdown()
        if platforms:
            return sum(by_plat.get(p.lower(), 0) for p in platforms)
        return auto_total

    def _next_batch_markup(remaining: int, count: int, by_plat: Optional[dict[str, int]] = None) -> Optional[InlineKeyboardMarkup]:
        if by_plat is None:
            remaining, by_plat = _queued_breakdown()
        buttons = []
        portal_row = []
        for p_key, p_lbl in (
            ("indeed", "Indeed"),
            ("linkedin", "LinkedIn"),
            ("naukri", "Naukri"),
            ("glassdoor", "Glassdoor"),
        ):
            p_cnt = by_plat.get(p_key, 0)
            if p_cnt > 0:
                portal_row.append(
                    InlineKeyboardButton(f"▶️ {p_lbl} ({p_cnt})", callback_data=f"next_batch:{p_key}:{count}")
                )
        if portal_row:
            for i in range(0, len(portal_row), 2):
                buttons.append(portal_row[i : i + 2])
        if remaining > 0:
            next_n = min(count, remaining)
            buttons.append([InlineKeyboardButton(f"▶️ Process Next Automated Batch ({next_n})", callback_data=f"next_batch:auto:{count}")])
        return InlineKeyboardMarkup(buttons) if buttons else None

    async def _run_next_batch(reply_fn, count: int, platforms: Optional[List[str]] = None):
        if hunt_lock.locked() or apply_lock.locked():
            await reply_fn("⏳ A Playwright batch or hunt is already running—please wait a moment.")
            return
        active_plats = platforms if platforms is not None else default_platforms
        queued_now = await asyncio.to_thread(_queued_count, active_plats)
        plat_note = f" on {', '.join(p.upper() for p in active_plats)}" if active_plats else " (LinkedIn, Indeed, Naukri & Glassdoor)"
        if queued_now <= 0:
            await reply_fn(f"✅ No queued jobs left{plat_note}! Send /tracker to check all portals or /hunt for new jobs.")
            return
        scope_key = ",".join(sorted(p.lower() for p in active_plats)) if active_plats else "auto"
        prev_done = max(0, orchestrator._load_batch_state().get(scope_key, 0))
        est_batches_rem = math.ceil(queued_now / max(1, count))
        next_batch_num = prev_done + 1
        est_total_batches = next_batch_num + max(0, math.ceil(max(0, queued_now - min(count, queued_now)) / max(1, count)))
        await reply_fn(
            f"⏳ Starting Batch {next_batch_num}/{est_total_batches}{plat_note} "
            f"({min(count, queued_now)} of {queued_now} queued job(s))..."
        )
        async with apply_lock:
            res = await asyncio.to_thread(
                orchestrator.process_queue,
                max_batch=count,
                auto_submit=auto_submit,
                dry_run=False,
                platforms=active_plats,
            )
        auto_rem, by_plat = await asyncio.to_thread(_queued_breakdown)
        b_info = res.get("batch_info") or {}
        b_num = b_info.get("batch_number", next_batch_num)
        b_tot = b_info.get("total_batches", est_total_batches)
        b_done = b_info.get("batches_done", b_num)
        b_rem = b_info.get("batches_remaining", 0)
        q_rem = b_info.get("queue_remaining", auto_rem)
        plat_summary = ", ".join(
            f"{k.upper()}: {v} ({math.ceil(v / max(1, count))}b)" for k, v in sorted(by_plat.items())
        ) or "0"
        msg = (
            f"✅ Batch {b_num}/{b_tot} complete{plat_note}!\n"
            f"• Batches: {b_done} done | {b_rem} remaining ({q_rem} job(s) left in this queue)\n"
            f"• Processed: {res.get('processed', 0)} | Submitted: {res.get('submitted', 0)} | "
            f"Awaiting Approval: {res.get('awaiting_approval', 0)} | Failed: {res.get('failed', 0)}\n"
            f"• Cold Emails Drafted: {res.get('outreach_drafted', 0)} | Queue left ({plat_summary})"
        )
        await reply_fn(msg, reply_markup=_next_batch_markup(auto_rem, count, by_plat))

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
        if _is_status_bot(context):
            await update.message.reply_text(
                "📌 <b>Job Status Tracker Bot ready!</b>\n\n"
                "Drop updates here anytime to update <code>job_tracker.db</code>:\n"
                "• Send a <b>screenshot</b> of Naukri's Job Application Status page\n"
                "• Or type/paste updates like:\n"
                "  <code>Job Excel - AI Data Analyst: Application sent today</code>\n"
                "  <code>Optratec Technologies | Data Analyst | Resume viewed</code>\n"
                "• Commands: /sync_status (open Naukri status page), /tracker",
                parse_mode="HTML",
            )
            return
        queued_now = await asyncio.to_thread(_queued_count)
        await update.message.reply_text(
            "👋 Bot is online and ready!\n\n"
            "Commands:\n"
            "• /next [portal] [N] — Process next batch (e.g. /next linkedin, /next indeed 10)\n"
            "• /pending — Re-send active approval & cold-email buttons\n"
            "• /tracker [portal] — View tracker summary ordered by fit score\n"
            "• /hunt — Run discover → evaluate → apply → outreach now\n"
            "• /status &lt;Company | Role | Status&gt; — Log a manual portal update\n"
            "• /sync_status — Sync Naukri Job Application Status page\n"
            "• /answer &lt;id&gt; 1=..., 2=... — Reply to screening questions",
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
                from src.discovery.jd_enrichment import enrich_job_for_review

                for app_rec in pending_apps:
                    job_rec = s.get(Job, app_rec.job_id)
                    if job_rec:
                        if enrich_job_for_review(job_rec, fetch_if_thin=True):
                            s.add(job_rec)
                            s.commit()
                        resolved_pdf = orchestrator._resolve_tailored_resume(job_rec, app_rec.tailored_resume_path)
                        if resolved_pdf and resolved_pdf != app_rec.tailored_resume_path:
                            app_rec.tailored_resume_path = resolved_pdf
                            s.add(app_rec)
                            s.commit()
                        tailored_doc = resolved_pdf if orchestrator._is_tailored_pdf(resolved_pdf) else None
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
                                resume_path=tailored_doc,
                            )
                        else:
                            notifier.notify_review_required(
                                job_rec,
                                app_rec,
                                reason=app_rec.notes or "Pending approval from /pending",
                                resume_path=tailored_doc,
                            )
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
        filter_plat = context.args[0].strip().lower() if context.args else None

        def _build_summary() -> tuple[str, int, dict[str, int]]:
            with Session(engine) as s:
                stmt = select(Application, Job).join(Job).order_by(Application.fit_score.desc(), Application.id.asc())
                all_apps = s.exec(stmt).all()
                apps = [
                    (a, j) for a, j in all_apps
                    if not filter_plat or (j.platform or "").lower() == filter_plat
                ]
                outs = s.exec(select(ColdOutreach, Job).join(Job)).all()
                ivs = s.exec(select(Interview)).all()
                q_count = sum(1 for a, _ in apps if a.status == ApplicationStatus.QUEUED)
                by_plat: dict[str, int] = {}
                auto_rem = 0
                for a, j in all_apps:
                    if a.status == ApplicationStatus.QUEUED:
                        pk = (j.platform or "other").lower()
                        by_plat[pk] = by_plat.get(pk, 0) + 1
                        if orchestrator._needs_browser_for_apply(j):
                            auto_rem += 1
                plat_hdr = f" [{filter_plat.upper()}]" if filter_plat else ""
                plat_q_str = ", ".join(f"{k.upper()}: {v}" for k, v in sorted(by_plat.items())) or "0"
                lines = [
                    f"📊 Tracker Summary{plat_hdr} ({len(apps)} apps, {q_count} queued | Queue by portal: {plat_q_str})"
                ]
                for idx, (a, j) in enumerate(apps[:12], 1):
                    loc_txt = f" | {j.location}" if j.location else ""
                    lines.append(
                        f"• App #{a.id} ({idx}): {j.company} — {j.title} ({int(a.fit_score)}% | {j.platform.upper()}{loc_txt}) [{a.status.value}]"
                    )
                if not filter_plat:
                    for idx, (o, j) in enumerate(outs[:10], 1):
                        loc_txt = f" ({j.location})" if j.location else ""
                        lines.append(f"• Mail #{o.id} ({idx}): {j.company}{loc_txt} -> {o.recipient_email} [{o.status.value}]")
                    for idx, iv in enumerate(ivs[:5], 1):
                        when_txt = iv.scheduled_at.strftime("%Y-%m-%d %H:%M UTC") if iv.scheduled_at else "TBD"
                        lines.append(f"• Interview #{iv.id}: {iv.company} ({when_txt})")
                return "\n".join(lines), auto_rem, by_plat

        summary_txt, auto_rem, by_plat = await asyncio.to_thread(_build_summary)
        await update.message.reply_text(
            summary_txt[:4000],
            reply_markup=_next_batch_markup(auto_rem, default_batch, by_plat),
        )

    async def handle_next_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message:
            return
        count = default_batch
        chosen_plats: List[str] = []
        known_portals = {"linkedin", "indeed", "naukri", "glassdoor", "google"}
        for tok in (context.args or []):
            low = tok.strip().lower()
            if low in known_portals:
                chosen_plats.append(low)
            elif low.isdigit():
                count = max(1, min(25, int(low)))
            else:
                await update.message.reply_text(
                    "Usage: <code>/next [portal] [count]</code>\n"
                    "Examples: <code>/next linkedin</code>, <code>/next indeed 5</code>, <code>/next 10</code>",
                    parse_mode="HTML",
                )
                return
        await _run_next_batch(update.message.reply_text, count, platforms=chosen_plats or None)

    async def handle_hunt_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message:
            return
        if hunt_lock.locked():
            await update.message.reply_text("⏳ A job hunt cycle is already running—I'll update you when it finishes.")
            return
        await update.message.reply_text("🔎 Running full cycle (discover → evaluate → apply → outreach)...")
        if hunt_fn:
            import inspect

            sig = inspect.signature(hunt_fn)
            runner = (
                (lambda: hunt_fn(notify_telegram=False))
                if "notify_telegram" in sig.parameters
                else hunt_fn
            )
        else:
            runner = lambda: _run_hunt_pipeline(profile, batch=default_batch, auto=bool(auto_submit), platforms=default_platforms, notify_telegram=False)
        async with hunt_lock:
            res = await asyncio.to_thread(runner)
        bs = res.get("batch_summary") or {}
        auto_rem = bs.get("remaining_scope_jobs", 0)
        by_plat = bs.get("by_plat")
        if by_plat is None:
            auto_rem, by_plat = await asyncio.to_thread(_queued_breakdown)
        await update.message.reply_text(
            _format_hunt_summary_text(res),
            reply_markup=_next_batch_markup(auto_rem, default_batch, by_plat),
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
                plats = None
                if len(parts) >= 3:
                    plat_key = parts[1].strip().lower()
                    plats = None if plat_key == "auto" else [plat_key]
                    count = int(parts[2])
                elif len(parts) >= 2:
                    count = int(parts[1])
                else:
                    count = default_batch
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass
                await _run_next_batch(query.message.reply_text, count, platforms=plats)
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

    def _format_resume_reply(target_id: int, res: dict) -> str:
        last_status = res.get("last_status") or ""
        last_reason = res.get("last_reason") or ""
        qa_errors = res.get("qa_errors") or []
        parsed = res.get("parsed_answers") or {}
        if res.get("submitted"):
            return f"✅ Submitted application #{target_id}!"
        if last_status == "READY_FOR_SUBMIT":
            return f"✅ Answers applied for #{target_id} — ready for final review (see Review card above)."
        if last_status == "NEEDS_ANSWERS":
            err_lines = "\n".join(f"• {e}" for e in qa_errors[:5])
            err_block = f"\n\n⚠️ Q&A Errors:\n{err_lines}" if err_lines else (f"\nDetails: {last_reason}" if last_reason else "")
            return f"⚠️ #{target_id} still needs corrected/missing answers (see updated Questions card above).{err_block}"
        if res.get("failed") or last_status in ("NEEDS_HUMAN", "EXTERNAL_APPLY"):
            return (
                f"⚠️ #{target_id} could not be submitted automatically ({last_reason or last_status}). "
                f"Sent the manual job post link above so you can apply directly."
            )
        if not res.get("processed"):
            return f"❌ Could not find or process application #{target_id}."
        return f"Updated #{target_id} (parsed: {parsed})."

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
        await update.message.reply_text(_format_resume_reply(target_id, res))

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
        await update.message.reply_text(_format_resume_reply(target_id, res))

    async def handle_status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message:
            return
        raw = " ".join(context.args).strip() if context.args else ""
        if not raw:
            await update.message.reply_text(
                "Send updates like:\n/status Optratec Technologies | Data Analyst | Resume viewed"
            )
            return
        await update.message.reply_text("⏳ Updating tracker DB...")
        await _process_status_text(update.message.reply_text, raw, source_label="Manual Status")

    async def handle_role_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message:
            return
        raw = " ".join(context.args).strip() if context.args else ""
        if "|" not in raw:
            await update.message.reply_text(
                "Usage: <code>/role Company or ID | New Position</code>\n"
                "Example: <code>/role Sciative Solutions | Jr. Software Developer</code>",
                parse_mode="HTML",
            )
            return
        await _process_status_text(update.message.reply_text, f"role: {raw}", source_label="Manual Role")

    async def handle_remind_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message:
            return
        raw = " ".join(context.args).strip() if context.args else ""
        if "|" not in raw:
            await update.message.reply_text(
                "Usage: <code>/remind YYYY-MM-DD HH:MM | Reminder Title | Optional Notes</code>\n"
                "Example: <code>/remind 2027-01-30 10:00 | Complete GCP ML Cert | JioHotstar form</code>",
                parse_mode="HTML",
            )
            return
        parts = [p.strip() for p in raw.split("|")]
        when_str = parts[0]
        title = parts[1] if len(parts) > 1 else "Reminder"
        notes = parts[2] if len(parts) > 2 else ""
        try:
            rem, cal_msg = await asyncio.to_thread(
                ReminderService(profile).add_custom_reminder,
                title,
                when_str,
                notes,
            )
            await update.message.reply_text(f"🗓️ Reminder #{rem.id} scheduled! ({cal_msg})")
        except Exception as e:
            await update.message.reply_text(f"❌ Could not schedule reminder ({e}).")

    async def handle_sync_status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message:
            return
        await update.message.reply_text("🔄 Checking Naukri Job Application Status page...")
        res = await asyncio.to_thread(status_sync.fetch_and_sync_naukri_page)
        if not res.get("ok"):
            await update.message.reply_text(f"⚠️ {res.get('reason', 'Could not read Naukri status page.')}")
            return
        changes = res.get("changes") or []
        await update.message.reply_text(_format_status_changes(changes), parse_mode="HTML")

    async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message or not update.message.photo:
            return
        caption = (update.message.caption or "").strip().lower()
        if not _is_status_bot(context) and not caption.startswith("/status") and "naukri" not in caption and "status" not in caption:
            return
        await update.message.reply_text("🔍 Reading statuses from your screenshot and updating DB...")
        try:
            photo = update.message.photo[-1]
            tg_file = await context.bot.get_file(photo.file_id)
            img_bytes = bytes(await tg_file.download_as_bytearray())
            items = await asyncio.to_thread(status_sync.parse_screenshot_bytes, img_bytes, "image/jpeg")
            if not items:
                await update.message.reply_text("⚠️ Could not detect any company/status rows in that image.")
                return
            changes = await asyncio.to_thread(status_sync.apply_status_updates, items, "Naukri Screenshot")
            await update.message.reply_text(_format_status_changes(changes), parse_mode="HTML")
        except Exception as e:
            await update.message.reply_text(f"❌ Error reading screenshot: {e}")

    async def handle_text_dispatch(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _is_authorized(update) or not update.message or not update.message.text:
            return
        if _is_status_bot(context):
            await update.message.reply_text("⏳ Saving status update(s) to tracker DB...")
            await _process_status_text(update.message.reply_text, update.message.text, source_label="Manual Status Chat")
            return
        await handle_reply(update, context)

    tokens = []
    for tok in (
        settings.TELEGRAM_BOT_TOKEN,
        settings.OUTREACH_TELEGRAM_BOT_TOKEN,
        settings.STATUS_TELEGRAM_BOT_TOKEN,
    ):
        if tok and tok not in tokens:
            tokens.append(tok)

    def _register_handlers(bot_app):
        bot_app.add_handler(CommandHandler("start", handle_start_cmd))
        bot_app.add_handler(CommandHandler("help", handle_start_cmd))
        bot_app.add_handler(CommandHandler("next", handle_next_cmd))
        bot_app.add_handler(CommandHandler("apply", handle_next_cmd))
        bot_app.add_handler(CommandHandler("pending", handle_pending_cmd))
        bot_app.add_handler(CommandHandler("tracker", handle_tracker_cmd))
        bot_app.add_handler(CommandHandler("hunt", handle_hunt_cmd))
        bot_app.add_handler(CommandHandler("status", handle_status_cmd))
        bot_app.add_handler(CommandHandler("role", handle_role_cmd))
        bot_app.add_handler(CommandHandler("remind", handle_remind_cmd))
        bot_app.add_handler(CommandHandler("sync_status", handle_sync_status_cmd))
        bot_app.add_handler(CommandHandler("naukri_status", handle_sync_status_cmd))
        bot_app.add_handler(CommandHandler("answer", handle_answer_cmd))
        bot_app.add_handler(CallbackQueryHandler(handle_callback))
        bot_app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
        bot_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_dispatch))

    def _run_periodic_cycle():
        nonlocal naukri_sync_cooldown_until, naukri_block_notified
        if settings.SMTP_EMAIL and settings.SMTP_APP_PASSWORD:
            try:
                mon = EmailMonitor(profile)
                with Session(engine) as s:
                    summary = mon.scan_live_gmail_imap(s)
                    _dispatch_email_notifications(notifier, summary)
            except Exception as e:
                console.print(f"[yellow]IMAP monitor cycle note: {e}[/yellow]")
        try:
            ReminderService(profile).run_all_reminders(force_followups=False)
        except Exception as e:
            console.print(f"[yellow]Reminder cycle note: {e}[/yellow]")

        if settings.NAUKRI_STATUS_SYNC_ENABLED and time.monotonic() >= naukri_sync_cooldown_until:
            try:
                res = status_sync.fetch_and_sync_naukri_page()
                if res.get("blocked"):
                    naukri_sync_cooldown_until = time.monotonic() + 6 * 3600
                    if not naukri_block_notified:
                        naukri_block_notified = True
                        notifier.send_telegram_message(
                            "⚠️ <b>Naukri Status Sync Paused (Akamai Access Denied)</b>\n"
                            "You can upload a screenshot of Naukri's <i>Job application status</i> page or type updates right here anytime to keep your DB updated.",
                            channel="status",
                        )
                elif res.get("ok"):
                    naukri_block_notified = False
                    changed = [c for c in res.get("changes", []) if c.get("action") in ("created", "updated")]
                    if changed:
                        notifier.send_telegram_message(_format_status_changes(changed), channel="status")
            except Exception as e:
                console.print(f"[yellow]Naukri status sync cycle note: {e}[/yellow]")

    async def _run_all():
        from telegram.error import Conflict, NetworkError, TimedOut

        conflict_logged = set()

        def _make_polling_error_cb(bot_tag: str):
            def _on_polling_error(err):
                if isinstance(err, Conflict):
                    if bot_tag not in conflict_logged:
                        conflict_logged.add(bot_tag)
                        console.print(
                            f"[yellow]Telegram bot {bot_tag}: another process is already polling this token (close duplicate terminals).[/yellow]"
                        )
                    return
                if isinstance(err, (TimedOut, NetworkError)):
                    console.print(f"[dim]Telegram bot {bot_tag} network blip ({type(err).__name__}), retrying...[/dim]")
                    return
                console.print(f"[yellow]Telegram bot {bot_tag} polling note: {err}[/yellow]")

            return _on_polling_error

        async def _on_app_error(update, context):
            err = getattr(context, "error", None)
            if isinstance(err, (TimedOut, NetworkError)):
                console.print(f"[dim]Telegram transient network error ({type(err).__name__})[/dim]")
                return
            console.print(f"[yellow]Telegram handler note: {err}[/yellow]")

        apps = []
        for tok in tokens:
            bot_tag = tok.split(":", 1)[0]
            bot_app = (
                ApplicationBuilder()
                .token(tok)
                .connect_timeout(20.0)
                .read_timeout(35.0)
                .write_timeout(20.0)
                .pool_timeout(10.0)
                .get_updates_connect_timeout(20.0)
                .get_updates_read_timeout(35.0)
                .get_updates_pool_timeout(10.0)
                .build()
            )
            _register_handlers(bot_app)
            bot_app.add_error_handler(_on_app_error)

            started = False
            for attempt in range(1, 4):
                try:
                    await bot_app.initialize()
                    await bot_app.start()
                    await bot_app.updater.start_polling(
                        bootstrap_retries=5,
                        error_callback=_make_polling_error_cb(bot_tag),
                    )
                    started = True
                    apps.append(bot_app)
                    break
                except Exception as e:
                    console.print(f"[yellow]Bot {bot_tag} startup attempt {attempt}/3 failed ({type(e).__name__}); retrying...[/yellow]")
                    try:
                        await bot_app.shutdown()
                    except Exception:
                        pass
                    await asyncio.sleep(2.5 * attempt)

            if not started:
                console.print(f"[red]Skipped bot {bot_tag} after 3 connection attempts (check internet / Telegram access).[/red]")

        if not apps:
            console.print("[red]No Telegram bots could connect right now.[/red]")
            return

        hunt_note = (
            f" + hunt every {hunt_interval_hours:g}h" if (hunt_fn and hunt_interval_hours > 0) else ""
        )
        reload_note = " + auto-reload" if auto_reload else ""
        console.print(
            f"[bold green]Telegram interactive listener running ({len(apps)} bot(s)"
            + (f" + monitor every {settings.CHECK_EMAIL_INTERVAL_MINUTES}m" if monitor else "")
            + hunt_note
            + reload_note
            + ", Ctrl+C to stop)...[/bold green]"
        )

        stop_event = asyncio.Event()
        reload_state = {"changed": None}

        async def _monitor_loop():
            interval = max(60, settings.CHECK_EMAIL_INTERVAL_MINUTES * 60)
            hunt_interval_sec = hunt_interval_hours * 3600 if (hunt_fn and hunt_interval_hours > 0) else 0
            last_hunt_ts = time.monotonic()

            while not stop_event.is_set():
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
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    pass

        async def _reload_watcher_loop():
            baseline = _collect_watch_mtimes()
            waiting_logged = False
            while not stop_event.is_set():
                await asyncio.sleep(2.0)
                current = _collect_watch_mtimes()
                changed = next(
                    (p for p, mt in current.items() if baseline.get(p) != mt),
                    None,
                )
                if not changed and set(baseline) != set(current):
                    changed = "project files"
                if not changed:
                    continue

                # Debounce brief multi-file edits before restarting
                await asyncio.sleep(1.5)
                if apply_lock.locked() or hunt_lock.locked():
                    if not waiting_logged:
                        console.print(
                            f"[yellow]🔄 Update detected ({changed}); waiting for active batch/hunt to finish before restarting...[/yellow]"
                        )
                        waiting_logged = True
                    continue

                reload_state["changed"] = changed
                console.print(
                    f"[bold cyan]🔄 Update detected ({changed}) — cleanly restarting session...[/bold cyan]"
                )
                stop_event.set()
                return

        mon_task = asyncio.create_task(_monitor_loop()) if (monitor or (hunt_fn and hunt_interval_hours > 0)) else None
        watch_task = asyncio.create_task(_reload_watcher_loop()) if auto_reload else None
        try:
            await stop_event.wait()
        finally:
            if mon_task:
                mon_task.cancel()
            if watch_task:
                watch_task.cancel()
            for bot_app in apps:
                try:
                    if bot_app.updater and bot_app.updater.running:
                        await bot_app.updater.stop()
                except Exception:
                    pass
                try:
                    if bot_app.running:
                        await bot_app.stop()
                except Exception:
                    pass
                try:
                    await bot_app.shutdown()
                except Exception:
                    pass
        return bool(reload_state["changed"])

    try:
        return bool(asyncio.run(_run_all()))
    except KeyboardInterrupt:
        console.print("[yellow]Stopping Telegram & monitor service...[/yellow]")
        return False


_RELOAD_EXIT_CODE = 75


def _collect_watch_mtimes() -> dict[str, int]:
    """Collect modification timestamps (mtime_ns) for main.py, .env, config files, and src modules."""
    from pathlib import Path

    mtimes: dict[str, int] = {}
    for single in (Path("main.py"), Path(".env")):
        try:
            if single.is_file():
                mtimes[str(single)] = single.stat().st_mtime_ns
        except Exception:
            pass
    for root, patterns in ((Path("config"), ("*.py", "*.yaml", "*.yml")), (Path("src"), ("*.py",))):
        if not root.is_dir():
            continue
        for pat in patterns:
            for p in root.rglob(pat):
                if "__pycache__" in p.parts:
                    continue
                try:
                    mtimes[str(p)] = p.stat().st_mtime_ns
                except Exception:
                    pass
    return mtimes


def _run_with_auto_reload() -> None:
    """Run the requested CLI command under a lightweight supervisor that restarts on exit code 75."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    baseline_file = Path("storage/session_baseline.json")
    baseline_file.unlink(missing_ok=True)
    env = os.environ.copy()
    env["JOB_FINDER_SUPERVISED"] = "1"
    restarted = False

    try:
        while True:
            args = [sys.executable] + list(sys.argv)
            if restarted and "autopilot" in args and "--no-hunt" not in args:
                args.append("--no-hunt")
            proc = subprocess.Popen(args, env=env)
            while True:
                try:
                    rc = proc.wait()
                    break
                except KeyboardInterrupt:
                    # Wait for child receiving the same console Ctrl+C to finish printing wrap-up
                    try:
                        rc = proc.wait(timeout=15)
                    except Exception:
                        rc = 0
                    break
            if rc == _RELOAD_EXIT_CODE:
                restarted = True
                continue
            raise typer.Exit(code=rc)
    finally:
        baseline_file.unlink(missing_ok=True)


def _load_or_init_session_baseline() -> dict:
    """Reuse initial session baseline across auto-reload restarts, or capture a fresh baseline."""
    import json
    import os
    from datetime import datetime
    from pathlib import Path

    baseline_file = Path("storage/session_baseline.json")
    if os.environ.get("JOB_FINDER_SUPERVISED") == "1" and baseline_file.is_file():
        try:
            raw = json.loads(baseline_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("captured_at"):
                raw["captured_at"] = datetime.fromisoformat(raw["captured_at"])
                return raw
        except Exception:
            pass

    snap = _snapshot_tracker_counts()
    try:
        baseline_file.parent.mkdir(parents=True, exist_ok=True)
        ser = dict(snap)
        if ser.get("captured_at"):
            ser["captured_at"] = ser["captured_at"].isoformat()
        baseline_file.write_text(json.dumps(ser), encoding="utf-8")
    except Exception:
        pass
    return snap


@app.command()
def telegram_bot(
    monitor: bool = typer.Option(True, "--monitor/--no-monitor", help="Also run periodic Gmail IMAP + reminder checks"),
    reload: bool = typer.Option(True, "--reload/--no-reload", help="Auto-restart seamlessly when code, .env, or profile.yaml updates"),
):
    """Run interactive Telegram bot listener (approvals, forms, edits, replies) + optional monitor loop."""
    import os

    if reload and os.environ.get("JOB_FINDER_SUPERVISED") != "1":
        _run_with_auto_reload()
        return

    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    reloading = _run_telegram_service(profile, monitor=monitor, auto_reload=reload)
    if reloading:
        raise typer.Exit(code=_RELOAD_EXIT_CODE)


def _snapshot_tracker_counts() -> dict:
    """Capture a baseline snapshot of application and outreach counts."""
    from datetime import datetime, timezone

    with Session(engine) as s:
        apps = s.exec(select(Application)).all()
        outs = s.exec(select(ColdOutreach)).all()
        ivs = s.exec(select(Interview)).all()
        return {
            "captured_at": datetime.now(timezone.utc).replace(tzinfo=None),
            "submitted": sum(1 for a in apps if a.status == ApplicationStatus.SUBMITTED),
            "awaiting_approval": sum(1 for a in apps if a.status == ApplicationStatus.AWAITING_APPROVAL),
            "queued": sum(1 for a in apps if a.status == ApplicationStatus.QUEUED),
            "rejected": sum(1 for a in apps if a.status == ApplicationStatus.REJECTED),
            "cold_sent": sum(1 for o in outs if o.status == OutreachStatus.SENT),
            "interviews": len(ivs),
        }


def _report_autopilot_shutdown_summary(
    start_snap: dict,
    end_snap: Optional[dict] = None,
    notify_telegram: bool = True,
) -> dict:
    """Compute, print, and send to Telegram how many applications and cold emails were sent during this run."""
    from rich.panel import Panel

    end = end_snap or _snapshot_tracker_counts()
    start_ts = start_snap.get("captured_at")
    apps_delta = max(0, end["submitted"] - start_snap.get("submitted", 0))
    emails_delta = max(0, end["cold_sent"] - start_snap.get("cold_sent", 0))

    session_apps: list[str] = []
    awaiting_apps_list: list[str] = []
    awaiting_emails_list: list[str] = []

    with Session(engine) as s:
        if start_ts is not None:
            rows = s.exec(
                select(Application, Job)
                .join(Job)
                .where(Application.status == ApplicationStatus.SUBMITTED)
            ).all()
            for a, j in rows:
                upd = a.submitted_at or a.updated_at
                upd_naive = upd.replace(tzinfo=None) if upd and getattr(upd, "tzinfo", None) else upd
                if upd_naive and upd_naive >= start_ts:
                    session_apps.append(f"{j.company} — {j.title} ({j.location})")

        awaiting_rows = s.exec(
            select(Application, Job)
            .join(Job)
            .where(Application.status == ApplicationStatus.AWAITING_APPROVAL)
            .order_by(Application.fit_score.desc(), Application.id.asc())
        ).all()
        for a, j in awaiting_rows:
            note_short = ((a.notes or "").strip().splitlines()[0])[:70]
            note_txt = f" — {note_short}" if note_short else ""
            awaiting_apps_list.append(
                f"#{a.id} {j.company} — {j.title} [{(j.platform or '').upper()} | {j.location}]{note_txt}"
            )

        out_rows = s.exec(
            select(ColdOutreach, Job)
            .join(Job)
            .where(ColdOutreach.status == OutreachStatus.AWAITING_APPROVAL)
            .order_by(ColdOutreach.id.asc())
        ).all()
        for o, j in out_rows:
            awaiting_emails_list.append(f"Mail #{o.id}: {j.company} ({j.title}) -> {o.recipient_email}")

    sent_this_session = max(apps_delta, len(session_apps)) if apps_delta > 0 else len(session_apps)
    summary = {
        "applications_sent_session": sent_this_session,
        "cold_emails_sent_session": emails_delta,
        "total_submitted": end["submitted"],
        "total_cold_sent": end["cold_sent"],
        "remaining_queued": end["queued"],
        "awaiting_approval": end["awaiting_approval"],
        "session_apps": session_apps,
        "awaiting_apps": awaiting_apps_list,
        "awaiting_emails": awaiting_emails_list,
    }

    list_block = "\n".join(f"  • {item}" for item in session_apps[:15])
    awaiting_block = "\n".join(f"  • {item}" for item in awaiting_apps_list[:15])
    email_block = "\n".join(f"  • {item}" for item in awaiting_emails_list[:10])
    console.print(
        Panel.fit(
            f"[bold green]Applications sent this session:[/bold green] {sent_this_session}\n"
            f"[bold cyan]Cold emails sent this session:[/bold cyan] {emails_delta}\n"
            f"[bold]Total submitted overall:[/bold] {end['submitted']} | [bold]Remaining in queue:[/bold] {end['queued']} | [bold]Awaiting approval:[/bold] {end['awaiting_approval']}"
            + (f"\n\n[bold]Submitted during this run:[/bold]\n{list_block}" if list_block else "")
            + (f"\n\n[bold yellow]Approvals still pending ({len(awaiting_apps_list)}):[/bold yellow]\n{awaiting_block}" if awaiting_block else "")
            + (f"\n\n[bold magenta]Cold email drafts awaiting approval ({len(awaiting_emails_list)}):[/bold magenta]\n{email_block}" if email_block else ""),
            title="[bold cyan]📊 Autopilot Session Wrap-Up[/bold cyan]",
            border_style="cyan",
        )
    )

    if notify_telegram:
        import html

        tg_lines = [
            "🛑 <b>AUTOPILOT STOPPED — SESSION SUMMARY</b>",
            "",
            f"✅ <b>Applications sent this run:</b> {sent_this_session}",
            f"📧 <b>Cold emails sent this run:</b> {emails_delta}",
            f"📊 <b>Overall totals:</b> {end['submitted']} submitted | {end['queued']} queued | {end['awaiting_approval']} awaiting approval",
        ]
        if session_apps:
            tg_lines.append("")
            tg_lines.append("<b>Submitted this session:</b>")
            tg_lines.extend(f"• {html.escape(item)}" for item in session_apps[:12])
        if awaiting_apps_list:
            tg_lines.append("")
            tg_lines.append(f"⏳ <b>Approvals Left ({len(awaiting_apps_list)}):</b>")
            tg_lines.extend(f"• {html.escape(item)}" for item in awaiting_apps_list[:12])
        if awaiting_emails_list:
            tg_lines.append("")
            tg_lines.append(f"✉️ <b>Cold Emails Left to Approve ({len(awaiting_emails_list)}):</b>")
            tg_lines.extend(f"• {html.escape(item)}" for item in awaiting_emails_list[:8])
        NotificationDispatcher().send_telegram_message("\n".join(tg_lines)[:4090], channel="jobs")

    return summary


@app.command()
def autopilot(
    limit: int = typer.Option(50, help="Max jobs to discover per platform per hunt cycle"),
    batch: int = typer.Option(5, help="Max queued applications to process per hunt cycle"),
    hunt_hours: float = typer.Option(6.0, help="Hours between automatic hunt cycles (0 = startup hunt only)"),
    auto: bool = typer.Option(False, help="Auto-submit applications without pausing for review"),
    no_hunt: bool = typer.Option(False, "--no-hunt", help="Skip initial discovery/apply hunt and start monitor immediately"),
    platform: Optional[List[str]] = typer.Option(None, "--platform", "-p", help="Filter batch applies by portal(s), e.g. -p indeed -p linkedin"),
    reload: bool = typer.Option(True, "--reload/--no-reload", help="Auto-restart seamlessly when code, .env, or profile.yaml updates"),
):
    """MASTER COMMAND: Run discover -> evaluate -> apply -> outreach, then continuously monitor Gmail, reminders & Telegram bots."""
    import os
    from pathlib import Path

    if reload and os.environ.get("JOB_FINDER_SUPERVISED") != "1":
        _run_with_auto_reload()
        return

    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    start_snap = _load_or_init_session_baseline()
    console.print(
        f"[bold cyan]🚀 Starting Job Finder AI Autopilot...[/bold cyan] "
        f"[dim](Baseline: {start_snap['submitted']} submitted, {start_snap['queued']} queued, {start_snap['cold_sent']} cold emails sent)[/dim]"
    )

    def _hunt(notify_telegram: bool = True):
        return _run_hunt_pipeline(profile, limit=limit, batch=batch, auto=auto, platforms=platform, notify_telegram=notify_telegram)

    reloading = False
    try:
        if not no_hunt:
            console.print("[bold blue]Running startup hunt cycle (discover -> evaluate -> apply -> outreach)...[/bold blue]")
            res = _hunt()
            console.print(f"[bold green]Startup hunt complete:[/bold green] {res}")

        reloading = _run_telegram_service(
            profile,
            monitor=True,
            hunt_fn=_hunt,
            hunt_interval_hours=hunt_hours,
            default_batch=batch,
            auto_submit=True if auto else None,
            default_platforms=platform,
            auto_reload=reload,
        )
    except KeyboardInterrupt:
        pass
    finally:
        if not reloading:
            Path("storage/session_baseline.json").unlink(missing_ok=True)
            _report_autopilot_shutdown_summary(start_snap, notify_telegram=True)

    if reloading:
        raise typer.Exit(code=_RELOAD_EXIT_CODE)


def _dispatch_email_notifications(notifier: NotificationDispatcher, summary: dict) -> None:
    """Send Telegram notifications for genuine interviews and body-classified application updates."""
    for interview in summary.get("interviews", []):
        notifier.notify_interview_scheduled(interview, ics_path=interview.calendar_event_id)
    for upd in summary.get("updates", []):
        notifier.notify_application_email_update(
            category=upd.get("category", ""),
            company=upd.get("company", "Company"),
            role=upd.get("role"),
            subject=upd.get("subject", ""),
            summary=upd.get("summary", ""),
            link=upd.get("link"),
        )


@app.command()
def check_emails(
    mock: bool = typer.Option(False, "--mock", help="Run offline sample email test instead of live Gmail IMAP"),
    days: int = typer.Option(7, help="Number of past days to scan in Gmail IMAP"),
):
    """Scan Gmail IMAP inbox for interviews, assessments, in-review, proceeding, rejections, and bounces."""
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
                    "body": "Hi Krishita,\nWe would like to invite you to an interview (Technical Round) on 2026-12-26 15:00 IST. Join via Google Meet: https://meet.google.com/xyz-abcd-efg",
                }
            ]
            summary = monitor.scan_inbox_messages(sample_emails, session)
        else:
            summary = monitor.scan_live_gmail_imap(session, lookback_days=days)

        _dispatch_email_notifications(notifier, summary)

        console.print(
            f"[bold green]Email scan finished:[/bold green] scanned={summary.get('scanned', len(summary.get('interviews', [])))}, "
            f"interviews={len(summary.get('interviews', []))}, "
            f"proceeding={len(summary.get('proceeding', []))}, "
            f"in_review={len(summary.get('in_review', []))}, "
            f"assessments={len(summary.get('assessments', []))}, "
            f"rejections={len(summary.get('rejections', []))}, "
            f"bounces={len(summary.get('bounces', []))}"
        )


@app.command("sync-naukri-status")
def sync_naukri_status():
    """Navigate to Naukri's Job Application Status page (`myapply/historypage`) and sync DB updates."""
    res = NaukriStatusSync().fetch_and_sync_naukri_page()
    if not res.get("ok"):
        console.print(f"[yellow]{res.get('reason', 'Could not sync Naukri status page.')}[/yellow]")
        return
    changes = res.get("changes") or []
    console.print(f"[bold green]Naukri status sync finished:[/bold green] {len(changes)} item(s) checked.")
    for ch in changes:
        console.print(f"  - [{ch['action']}] {ch['company']} | {ch['role']} -> {ch['status']} ({ch['badge']})")


@app.command()
def tracker(
    platform: Optional[str] = typer.Option(None, "--platform", "-p", help="Filter tracker table by portal (e.g. indeed, linkedin, naukri)"),
):
    """Display the live application, cold outreach, and interview tracker tables."""
    with Session(engine) as session:
        statement = (
            select(Application, Job)
            .join(Job)
            .order_by(Application.fit_score.desc(), Application.id.asc())
        )
        if platform:
            statement = statement.where(Job.platform == platform.strip().lower())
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
