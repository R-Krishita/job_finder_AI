import re
import json
import logging
from typing import Optional, Dict, Any
from pydantic import BaseModel, Field
from src.ai.llm_client import complete_llm, has_any_llm_key

logger = logging.getLogger(__name__)


class EmailClassification(BaseModel):
    category: str = Field(description="INTERVIEW_INVITATION, ASSESSMENT, REJECTION, ACKNOWLEDGEMENT, or OTHER")
    company: Optional[str] = Field(default=None, description="Company name sending the invitation")
    role: Optional[str] = Field(default=None, description="Role title")
    interview_stage: Optional[str] = Field(default="Initial Discussion", description="e.g. Technical Round, Screening")
    scheduled_datetime: Optional[str] = Field(default=None, description="ISO format or human-readable date/time")
    meeting_link: Optional[str] = Field(default=None, description="Zoom, Google Meet, Teams, or Calendly URL")
    action_required: str = Field(description="Summary of what the candidate needs to do")


class EmailIntentParser:
    """Parses incoming recruiter/company emails to identify scheduled interviews and assessments."""

    MEETING_LINK_REGEX = re.compile(
        r"(https?://(?:meet\.google\.com/[a-z0-9\-]+|[\w\-]+\.zoom\.us/[js]/\d+|teams\.microsoft\.com/l/meetup-join/[^\s\>]+|calendly\.com/[^\s\>]+))",
        re.IGNORECASE
    )

    def _rule_based_parse(self, subject: str, sender: str, body: str) -> EmailClassification:
        """Heuristic rule-based parsing when LLM API keys are not provided."""
        text = f"{subject}\n{body}".lower()
        links = self.MEETING_LINK_REGEX.findall(body)
        meeting_link = links[0] if links else None

        # Rejection check
        if any(w in text for w in ["unfortunately", "not moving forward", "other candidates", "regret to inform"]):
            return EmailClassification(
                category="REJECTION",
                company=self._extract_company_from_sender(sender),
                action_required="No action required."
            )

        # Assessment check
        if any(w in text for w in ["hackerrank", "codility", "assessment", "online test", "coding challenge"]):
            return EmailClassification(
                category="ASSESSMENT",
                company=self._extract_company_from_sender(sender),
                meeting_link=meeting_link,
                action_required="Complete the online assessment before the deadline."
            )

        # Interview check
        if any(w in text for w in ["interview", "discussion", "invitation to connect", "meeting", "shortlisted"]):
            return EmailClassification(
                category="INTERVIEW_INVITATION",
                company=self._extract_company_from_sender(sender),
                interview_stage="Interview / Technical Discussion",
                meeting_link=meeting_link,
                action_required="Confirm time or join the meeting link at scheduled time."
            )

        return EmailClassification(
            category="ACKNOWLEDGEMENT",
            company=self._extract_company_from_sender(sender),
            action_required="Application received. No immediate action required."
        )

    def _extract_company_from_sender(self, sender: str) -> str:
        domain_match = re.search(r"@([a-zA-Z0-9\-]+)\.", sender)
        if domain_match:
            return domain_match.group(1).capitalize()
        return "Company"

    def parse(self, subject: str, sender: str, body: str) -> EmailClassification:
        """Classify email intent and extract interview parameters."""
        if not has_any_llm_key():
            return self._rule_based_parse(subject, sender, body)

        try:
            system_prompt = (
                "You are an AI assistant parsing incoming emails for a job seeker. "
                "Classify whether the email is an interview invitation, online assessment, rejection, or acknowledgement. "
                "Extract company, role, stage, meeting link, and scheduled date/time. Return strictly JSON."
            )

            user_prompt = f"""
From: {sender}
Subject: {subject}
Body:
{body[:2500]}

Schema:
{{
  "category": "<INTERVIEW_INVITATION | ASSESSMENT | REJECTION | ACKNOWLEDGEMENT | OTHER>",
  "company": "<Company Name>",
  "role": "<Role Title>",
  "interview_stage": "<e.g., Round 1, System Design, HR Screening>",
  "scheduled_datetime": "<date and time or null>",
  "meeting_link": "<meeting or calendar scheduling link or null>",
  "action_required": "<concise summary of action required>"
}}
"""
            content = complete_llm(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt}
                ],
                response_format={"type": "json_object"},
                temperature=0.1
            )
            cleaned = (content or "").strip()
            if cleaned.startswith("```"):
                cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()
            data = json.loads(cleaned)
            if isinstance(data, list):
                data = next((item for item in data if isinstance(item, dict)), {})
            if not isinstance(data, dict) or not data.get("category"):
                raise ValueError(f"Unexpected LLM JSON structure: {type(data).__name__}")
            data.setdefault("action_required", "Review email.")
            return EmailClassification(**data)
        except Exception as e:
            logger.warning(f"Error in LLM email parsing: {e}. Falling back to heuristic.")
            return self._rule_based_parse(subject, sender, body)
