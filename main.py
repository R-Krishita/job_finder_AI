import sys
from typing import Optional
import typer
from rich.console import Console
from rich.table import Table
from sqlmodel import Session, select

from config.settings import settings
from src.models.profile import CandidateProfile
from src.database.db import init_db, engine, upsert_job
from src.models import Job, Application, Interview, ApplicationStatus
from src.discovery.engine import JobDiscoveryEngine
from src.ai.matcher import JobFitEvaluator
from src.applier.orchestrator import ApplicationOrchestrator
from src.communications.email_monitor import EmailMonitor
from src.notifications.notifier import NotificationDispatcher

app = typer.Typer(help="AI Job Finder, Auto-Applier & Application Tracker CLI")
console = Console()


@app.callback()
def setup():
    """Ensure database is initialized on any command."""
    init_db()


@app.command()
def discover(limit: int = 15):
    """Scan Naukri, LinkedIn, and Indeed for matching opportunities."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    discovery_engine = JobDiscoveryEngine(profile)
    console.print("[bold blue]Starting job discovery scan across platforms...[/bold blue]")
    summary = discovery_engine.run_discovery(limit_per_source=limit)
    console.print(f"[bold green]Discovery complete:[/bold green] {summary['saved_to_db']} jobs saved, {summary['blacklisted_filtered']} filtered.")


@app.command()
def evaluate():
    """Evaluate discovered jobs against candidate profile and queue high-scoring jobs."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    evaluator = JobFitEvaluator(profile)

    with Session(engine) as session:
        # Find jobs that don't have an application record yet
        unprocessed_jobs = session.exec(select(Job)).all()
        queued = 0

        for job in unprocessed_jobs:
            existing_app = session.exec(select(Application).where(Application.job_id == job.id)).first()
            if not existing_app:
                match = evaluator.evaluate(job)
                if match.fit_score >= settings.MIN_FIT_SCORE_THRESHOLD:
                    new_app = Application(
                        job_id=job.id,
                        status=ApplicationStatus.QUEUED,
                        fit_score=match.fit_score,
                        fit_analysis=match.reasoning
                    )
                    session.add(new_app)
                    queued += 1

        session.commit()
        console.print(f"[bold green]Evaluation finished:[/bold green] Queued {queued} matching applications (Threshold >= {settings.MIN_FIT_SCORE_THRESHOLD}%).")


@app.command()
def apply():
    """Process queued applications (honoring daily limits & semi-autonomous mode)."""
    profile = CandidateProfile.load_from_yaml("config/profile.yaml")
    orchestrator = ApplicationOrchestrator(profile)
    notifier = NotificationDispatcher()

    console.print(f"[bold cyan]Running application orchestrator (Mode: {settings.APPLICATION_MODE})...[/bold cyan]")
    res = orchestrator.process_queue(max_batch=5)
    console.print(f"[bold green]Processing complete:[/bold green] {res}")


@app.command()
def check_emails():
    """Scan emails for interview invitations and rejections."""
    monitor = EmailMonitor()
    notifier = NotificationDispatcher()

    # Demonstration scan with sample email payload
    sample_emails = [
        {
            "id": "email_test_interview_1",
            "sender": "talent@uber.com",
            "subject": "Interview Invitation: Senior Backend Engineer at Uber",
            "body": "Hi Alex,\nWe loved your profile and would like to invite you for a 45-minute technical screen. Please join via Google Meet: https://meet.google.com/xyz-abcd-efg at your selected slot.\n\nBest,\nUber Talent Acquisition"
        }
    ]

    with Session(engine) as session:
        interviews = monitor.scan_mock_inbox(sample_emails, session)
        for interview in interviews:
            notifier.notify_interview_scheduled(interview)


@app.command()
def tracker():
    """Display the live application tracker table and status."""
    with Session(engine) as session:
        statement = select(Application, Job).join(Job)
        results = session.exec(statement).all()

        table = Table(title="Live Job Application & Interview Tracker", border_style="cyan")
        table.add_column("ID", justify="right", style="cyan")
        table.add_column("Company", style="bold white")
        table.add_column("Role", style="magenta")
        table.add_column("Platform", style="green")
        table.add_column("Fit Score", justify="right")
        table.add_column("Status", style="yellow")
        table.add_column("Notes", style="dim")

        for app_rec, job_rec in results:
            status_color = {
                ApplicationStatus.SUBMITTED: "[green]SUBMITTED[/green]",
                ApplicationStatus.INTERVIEW_SCHEDULED: "[bold green]🎉 INTERVIEW[/bold green]",
                ApplicationStatus.AWAITING_APPROVAL: "[yellow]AWAITING APPROVAL[/yellow]",
                ApplicationStatus.QUEUED: "[blue]QUEUED[/blue]",
                ApplicationStatus.REJECTED: "[red]REJECTED[/red]"
            }.get(app_rec.status, str(app_rec.status))

            table.add_row(
                str(app_rec.id),
                job_rec.company,
                job_rec.title[:30],
                job_rec.platform.upper(),
                f"{app_rec.fit_score}%",
                status_color,
                (app_rec.notes or "")[:35]
            )

        console.print(table)

        # Also display scheduled interviews
        interviews = session.exec(select(Interview)).all()
        if interviews:
            int_table = Table(title="Upcoming / Detected Interviews", border_style="green")
            int_table.add_column("Company", style="bold white")
            int_table.add_column("Role", style="magenta")
            int_table.add_column("Stage", style="cyan")
            int_table.add_column("Meeting Link", style="blue")
            int_table.add_column("Status", style="green")

            for int_rec in interviews:
                int_table.add_row(
                    int_rec.company,
                    int_rec.role_title or "Software Engineer",
                    int_rec.interview_stage,
                    int_rec.meeting_link or "N/A",
                    int_rec.status
                )
            console.print(int_table)


if __name__ == "__main__":
    app()
