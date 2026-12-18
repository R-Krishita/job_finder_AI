import os
import base64
import logging
from typing import List, Dict, Any, Optional
from pathlib import Path
from config.settings import settings
from src.communications.intent_parser import EmailIntentParser, EmailClassification
from src.database.db import get_session, record_interview
from src.models import Interview, InterviewStatus, Application, ApplicationStatus, Job
from sqlmodel import Session, select
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


class EmailMonitor:
    """Monitors incoming emails to detect interview schedules and updates the application tracker."""

    def __init__(self):
        self.parser = EmailIntentParser()

    def scan_mock_inbox(self, sample_emails: List[Dict[str, str]], session: Session) -> List[Interview]:
        """Process a list of incoming emails, classify them, and record interviews."""
        detected_interviews: List[Interview] = []
        now = datetime.now(timezone.utc)

        for email_msg in sample_emails:
            subject = email_msg.get("subject", "")
            sender = email_msg.get("sender", "")
            body = email_msg.get("body", "")
            msg_id = email_msg.get("id", f"msg_{hash(subject)}")

            classification = self.parser.parse(subject, sender, body)

            if classification.category == "INTERVIEW_INVITATION":
                logger.info(f"Interview detected from {classification.company} for {classification.role}!")

                # Match with existing application if possible
                app_id = None
                if classification.company:
                    stmt = select(Application, Job).join(Job).where(
                        Job.company.ilike(f"%{classification.company}%")
                    )
                    match_result = session.exec(stmt).first()
                    if match_result:
                        app, job = match_result
                        app_id = app.id
                        app.status = ApplicationStatus.INTERVIEW_SCHEDULED
                        app.updated_at = now
                        session.add(app)

                interview = Interview(
                    application_id=app_id,
                    company=classification.company or "Unknown Company",
                    role_title=classification.role,
                    interview_stage=classification.interview_stage or "Technical Round",
                    meeting_link=classification.meeting_link,
                    source_message_id=msg_id,
                    email_subject=subject,
                    email_snippet=body[:200],
                    status=InterviewStatus.CONFIRMED,
                    created_at=now
                )
                saved_interview = record_interview(session, interview)
                detected_interviews.append(saved_interview)

            elif classification.category == "REJECTION" and classification.company:
                stmt = select(Application, Job).join(Job).where(
                    Job.company.ilike(f"%{classification.company}%")
                )
                match_result = session.exec(stmt).first()
                if match_result:
                    app, _ = match_result
                    app.status = ApplicationStatus.REJECTED
                    app.updated_at = now
                    session.add(app)
                    session.commit()

        return detected_interviews
