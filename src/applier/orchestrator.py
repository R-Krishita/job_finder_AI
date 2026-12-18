from datetime import datetime, timezone, date
import logging
from typing import Dict, Any, List
from sqlmodel import Session, select
from config.settings import settings
from src.database.db import engine, get_pending_applications
from src.models import Application, Job, ApplicationStatus
from src.models.profile import CandidateProfile
from src.ai.resume_tailor import ResumeTailor
from src.applier.browser import BrowserManager
from src.applier.linkedin import LinkedInApplier
from src.applier.naukri import NaukriApplier

logger = logging.getLogger(__name__)


class ApplicationOrchestrator:
    """Orchestrates job application workflows, rate limits, and semi-autonomous confirmations."""

    def __init__(self, profile: CandidateProfile):
        self.profile = profile
        self.browser_mgr = BrowserManager()
        self.resume_tailor = ResumeTailor(profile)
        self.linkedin_applier = LinkedInApplier(self.browser_mgr, profile)
        self.naukri_applier = NaukriApplier(self.browser_mgr, profile)

    def get_applications_submitted_today(self, session: Session) -> int:
        """Count applications submitted on current calendar date."""
        today = date.today()
        today_start = datetime(today.year, today.month, today.day, tzinfo=timezone.utc)
        statement = select(Application).where(
            Application.status == ApplicationStatus.SUBMITTED,
            Application.submitted_at >= today_start
        )
        return len(list(session.exec(statement).all()))

    def process_queue(self, max_batch: int = 5) -> Dict[str, Any]:
        """Process pending applications up to daily limit."""
        results = {"processed": 0, "awaiting_approval": 0, "submitted": 0, "skipped": 0, "failed": 0}

        with Session(engine) as session:
            applied_today = self.get_applications_submitted_today(session)
            remaining_quota = max(0, settings.DAILY_APPLICATION_LIMIT - applied_today)

            if remaining_quota <= 0:
                logger.info(f"Daily quota of {settings.DAILY_APPLICATION_LIMIT} reached. Halting until tomorrow.")
                return results

            pending = get_pending_applications(session, limit=min(max_batch, remaining_quota))
            if not pending:
                logger.info("No applications currently queued.")
                return results

            now = datetime.now(timezone.utc)
            for app in pending:
                job = session.get(Job, app.job_id)
                if not job:
                    continue

                results["processed"] += 1
                logger.info(f"Processing application for {job.company} - {job.title} [{job.platform}]")

                # Generate tailored resume
                resume_text = self.resume_tailor.generate_tailored_resume_markdown(job)
                app.notes = f"Tailored resume generated ({len(resume_text)} chars)."

                # In semi-autonomous mode, prepare preview and await approval
                if settings.APPLICATION_MODE == "semi_autonomous":
                    app.status = ApplicationStatus.AWAITING_APPROVAL
                    app.updated_at = now
                    session.add(app)
                    session.commit()
                    results["awaiting_approval"] += 1
                else:
                    # In full auto mode, mark submitted
                    app.status = ApplicationStatus.SUBMITTED
                    app.submitted_at = now
                    app.updated_at = now
                    session.add(app)
                    session.commit()
                    results["submitted"] += 1

        return results
