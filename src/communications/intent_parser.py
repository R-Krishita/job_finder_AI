import json
import logging
import re
from typing import Optional
from pydantic import BaseModel, Field
from src.ai.llm_client import complete_llm, has_any_llm_key

logger = logging.getLogger(__name__)

VALID_CATEGORIES = {
    "INTERVIEW_INVITATION",
    "ASSESSMENT",
    "PROCEEDING_FORWARD",
    "IN_REVIEW",
    "REJECTION",
    "OTHER",
}

CATEGORY_ALIASES = {
    "UNDER_REVIEW": "IN_REVIEW",
    "ACKNOWLEDGEMENT": "IN_REVIEW",
    "ACKNOWLEDGMENT": "IN_REVIEW",
    "APPLICATION_RECEIVED": "IN_REVIEW",
    "MOVING_FORWARD": "PROCEEDING_FORWARD",
    "SHORTLISTED": "PROCEEDING_FORWARD",
    "NEXT_STEP": "PROCEEDING_FORWARD",
    "REJECTED": "REJECTION",
    "NOT_SELECTED": "REJECTION",
    "MARKETING": "OTHER",
    "NEWSLETTER": "OTHER",
    "PROMO": "OTHER",
}


class EmailClassification(BaseModel):
    category: str = Field(
        description="INTERVIEW_INVITATION, ASSESSMENT, PROCEEDING_FORWARD, IN_REVIEW, REJECTION, or OTHER"
    )
    company: Optional[str] = Field(default=None, description="Company name sending the update")
    role: Optional[str] = Field(default=None, description="Role title")
    interview_stage: Optional[str] = Field(default="Technical Round", description="e.g. Technical Round, HR Screening")
    scheduled_datetime: Optional[str] = Field(default=None, description="ISO format or human-readable date/time")
    meeting_link: Optional[str] = Field(default=None, description="Zoom, Google Meet, Teams, or Calendly URL")
    action_required: str = Field(description="Concise body-based summary of the application status or next step")


class EmailIntentParser:
    """
    Reads full email bodies (not just subject lines) to distinguish genuine interview invitations,
    assessments, proceeding-forward updates, in-review acknowledgements, rejections, and newsletters/spam.
    """

    MEETING_LINK_REGEX = re.compile(
        r"(https?://(?:meet\.google\.com/[a-z0-9\-]+|[\w\-]+\.zoom\.us/[js]/\d+|teams\.microsoft\.com/l/meetup-join/[^\s\>]+|calendly\.com/[^\s\>]+|cal\.com/[^\s\>]+))",
        re.IGNORECASE,
    )

    MARKETING_SENDER_HINTS = (
        "ambitionbox",
        "glassdoor",
        "coursera",
        "udemy",
        "upgrad",
        "simplilearn",
        "scaler",
        "codingninjas",
        "unstop",
        "newsletter",
        "digest",
        "jobalert",
        "job-alerts",
        "noreply@naukri",
        "info@naukri",
        "mailer@naukri",
    )

    NON_STATUS_PORTAL_PHRASES = (
        "join our candidate portal",
        "invite you to join our candidate portal",
        "set up your candidate portal",
        "activate your candidate portal",
        "activate your candidate account",
        "create your candidate profile",
        "set up your password",
        "reset your password",
        "verify your email address",
        "confirm your email address",
        "one-time verification code",
        "one-time passcode",
    )

    MARKETING_PHRASES = (
        "salary & interview insights",
        "salary and interview insights",
        "ielts",
        "toefl",
        "pte",
        "free virtual internship",
        "virtual internship you can start now",
        "placement drive",
        "openings in investment banking",
        "recommended jobs for you",
        "jobs matching your profile",
        "top jobs for you",
        "webinar",
        "masterclass",
        "bootcamp",
        "upgrade your skills",
        "courses you may like",
        "salary trends",
        "career advice",
        "interview preparation tips",
    )

    REJECTION_PHRASES = (
        "decided not to move forward",
        "not be moving forward",
        "will not be moving forward",
        "not moving forward with your",
        "not moving ahead with your",
        "chosen to pursue other",
        "moving forward with other candidates",
        "other candidates whose",
        "pursuing other applicants",
        "position has been filled",
        "role has been filled",
        "no longer under consideration",
        "unable to move forward",
        "unable to progress",
        "cannot move forward",
        "regret to inform",
        "we regret that",
        "unfortunately, we",
        "unfortunately we",
        "not shortlisted",
        "not selected for",
        "will not be proceeding",
        "decided to proceed with other",
        "better aligns with our current needs",
    )

    ASSESSMENT_PHRASES = (
        "hackerrank",
        "codility",
        "mettl",
        "hirevue",
        "coderpad",
        "testgorilla",
        "shl assessment",
        "online assessment",
        "coding assessment",
        "coding test",
        "coding challenge",
        "technical assessment",
        "complete the assessment",
        "take-home assignment",
        "aptitude test",
    )

    STRICT_INTERVIEW_PHRASES = (
        "invite you to an interview",
        "invite you for an interview",
        "would like to invite you to interview",
        "like to schedule an interview",
        "schedule your interview",
        "scheduled your interview",
        "your interview has been scheduled",
        "your interview is scheduled",
        "interview has been confirmed",
        "interview details:",
        "join the interview",
        "select a time slot",
        "book a slot for your interview",
        "availability for an interview",
        "availability for a technical interview",
        "pleased to invite you for a discussion",
        "calendly",
    )

    PROCEEDING_PHRASES = (
        "moving you forward",
        "moving forward with your application",
        "moved forward to the next",
        "progressed to the next",
        "advancing to the next",
        "advanced to the next",
        "shortlisted your profile",
        "you have been shortlisted",
        "profile has been shortlisted",
        "shortlisted for the next",
        "selected for the next round",
        "passed the initial screening",
        "recruiter will reach out",
        "hiring manager wants to connect",
        "impressed by your background",
    )

    IN_REVIEW_PHRASES = (
        "currently reviewing your application",
        "application is under review",
        "under review by our",
        "reviewing your profile",
        "reviewing your resume",
        "application is being reviewed",
        "received your application",
        "thank you for applying",
        "thanks for applying",
        "thank you for your interest in",
        "it's great that you're interested",
        "it’s great that you’re interested",
        "check the status of your application",
        "shortlisted or not, we will keep you informed",
    )

    @classmethod
    def is_marketing_or_newsletter(cls, subject: str, sender: str, body: str) -> bool:
        """Detect mass job alerts, blog digests, virtual internship promos, and salary newsletters."""
        subj_low = (subject or "").lower()
        send_low = (sender or "").lower()
        body_low = (body or "")[:2500].lower()
        combined = f"{subj_low}\n{body_low}"

        if any(p in combined for p in cls.NON_STATUS_PORTAL_PHRASES):
            # Ignore ATS account/portal onboarding, password reset, and email-verification invites
            if not any(p in body_low for p in cls.REJECTION_PHRASES + cls.PROCEEDING_PHRASES + cls.ASSESSMENT_PHRASES + cls.STRICT_INTERVIEW_PHRASES):
                return True

        if any(p in combined for p in cls.MARKETING_PHRASES):
            return True

        has_unsub = "unsubscribe" in body_low or "manage preferences" in body_low or "email preferences" in body_low
        if any(h in send_low for h in cls.MARKETING_SENDER_HINTS):
            # Allow genuine personal interview invites even if from a portal domain only when strict invite proof exists
            if not any(p in body_low for p in cls.STRICT_INTERVIEW_PHRASES) and not cls.MEETING_LINK_REGEX.search(body or ""):
                return True

        if has_unsub and any(w in combined for w in ("openings", "apply now", "jobs in", "career tips", "insights", "upskill")):
            if not any(p in body_low for p in cls.REJECTION_PHRASES + cls.IN_REVIEW_PHRASES + cls.PROCEEDING_PHRASES):
                return True

        return False

    def _extract_company_from_sender(self, sender: str) -> str:
        display_match = re.match(r"^\s*\"?([^\"<]+?)\"?\s*<", sender or "")
        if display_match:
            name = display_match.group(1).strip()
            if name and "@" not in name and name.lower() not in ("talent", "careers", "hr", "recruitment", "no-reply", "noreply", "jobs"):
                return name
        domain_match = re.search(r"@([a-zA-Z0-9\-]+)\.", sender or "")
        if domain_match:
            dom = domain_match.group(1)
            if dom.lower() in ("myworkday", "greenhouse", "lever", "ashbyhq", "smartrecruiters", "icims"):
                return "Employer (via ATS)"
            return dom.capitalize()
        return "Company"

    def _rule_based_parse(self, subject: str, sender: str, body: str) -> EmailClassification:
        """Body-first heuristic fallback when LLM keys are missing or LLM fails."""
        if self.is_marketing_or_newsletter(subject, sender, body):
            return EmailClassification(
                category="OTHER",
                company=self._extract_company_from_sender(sender),
                action_required="Promotional / newsletter email ignored.",
            )

        body_text = (body or "").strip()
        text = f"{subject}\n{body_text[:4000]}".lower()
        links = self.MEETING_LINK_REGEX.findall(body_text)
        meeting_link = links[0] if links else None
        company = self._extract_company_from_sender(sender)

        # 1. Rejections checked first (rejections often start with "Thank you for applying...")
        if any(p in text for p in self.REJECTION_PHRASES):
            return EmailClassification(
                category="REJECTION",
                company=company,
                action_required="Application not moving forward based on email body.",
            )

        # 2. Assessments / coding challenges
        if any(p in text for p in self.ASSESSMENT_PHRASES):
            return EmailClassification(
                category="ASSESSMENT",
                company=company,
                meeting_link=meeting_link,
                action_required="Online assessment or test link received.",
            )

        # 3. Genuine interview invitations (require explicit invite phrasing or scheduling/meeting link + interview context)
        has_strict_invite = any(p in text for p in self.STRICT_INTERVIEW_PHRASES)
        has_link_and_interview = bool(meeting_link and any(w in text for w in ("interview", "round", "screen", "call", "meet with")))
        if has_strict_invite or has_link_and_interview:
            return EmailClassification(
                category="INTERVIEW_INVITATION",
                company=company,
                interview_stage="Interview / Technical Discussion",
                meeting_link=meeting_link,
                action_required="Confirmed/invited interview — verify date/time or scheduling link.",
            )

        # 4. Proceeding forward / shortlisted without a scheduled interview yet
        if any(p in text for p in self.PROCEEDING_PHRASES):
            return EmailClassification(
                category="PROCEEDING_FORWARD",
                company=company,
                action_required="Application shortlisted / proceeding to next stage.",
            )

        # 5. In Review / Application received
        if any(p in text for p in self.IN_REVIEW_PHRASES):
            return EmailClassification(
                category="IN_REVIEW",
                company=company,
                action_required="Application received / currently under review.",
            )

        return EmailClassification(
            category="OTHER",
            company=company,
            action_required="Informational email — no application status change detected.",
        )

    @staticmethod
    def _normalize_category(raw_cat: str) -> str:
        c = (raw_cat or "OTHER").strip().upper().replace(" ", "_").replace("-", "_")
        c = CATEGORY_ALIASES.get(c, c)
        return c if c in VALID_CATEGORIES else "OTHER"

    def parse(self, subject: str, sender: str, body: str) -> EmailClassification:
        """Read email subject + full body to classify true application state accurately."""
        # Fast pre-filter for obvious newsletters, salary insights, IELTS/course ads, and virtual internship blasts
        if self.is_marketing_or_newsletter(subject, sender, body):
            return EmailClassification(
                category="OTHER",
                company=self._extract_company_from_sender(sender),
                action_required="Newsletter / marketing email ignored.",
            )

        if not has_any_llm_key():
            return self._rule_based_parse(subject, sender, body)

        try:
            system_prompt = (
                "You are an expert recruitment email analyst reading emails for a job seeker. "
                "CRITICAL RULE: Read the EMAIL BODY thoroughly (never rely solely on the subject line). "
                "Distinguish carefully between:\n"
                "- INTERVIEW_INVITATION: ONLY when the company/recruiter is personally inviting the candidate to a live "
                "interview/screening call, proposing time slots, providing a Calendly/scheduler link, or giving a Google Meet/Zoom/Teams interview time.\n"
                "- ASSESSMENT: Online coding challenge, HackerRank/Codility/Mettl/HireVue/assignment invitation.\n"
                "- PROCEEDING_FORWARD: Email body states the candidate passed initial screening, is shortlisted, or is moving forward to the next step "
                "(recruiter will follow up), WITHOUT a concrete interview slot or scheduling link yet.\n"
                "- IN_REVIEW: Email body explicitly confirms an already-submitted application was received or is currently under review / thank you for applying "
                "(NOT generic candidate-portal account setup invites).\n"
                "- REJECTION: Email body states unfortunately, not moving forward, position filled, pursuing other candidates, or no longer under consideration.\n"
                "- OTHER: ATS candidate-portal account setup/onboarding invites (e.g. 'invite you to join our candidate portal', 'set up your candidate portal', 'activate your account', 'verify your email'), job alerts, career newsletters (AmbitionBox, Naukri tips, salary insights), exam promos (IELTS/TOEFL), placement drive digests, "
                "paid/free virtual internship or training ads, or unrelated emails.\n"
                "NEVER label newsletters, job alerts, virtual-internship promos, or automated 'thanks for your interest' emails as INTERVIEW_INVITATION. "
                "Return strictly JSON."
            )

            user_prompt = f"""
From: {sender}
Subject: {subject}
Body:
{body[:4500]}

Schema:
{{
  "category": "<INTERVIEW_INVITATION | ASSESSMENT | PROCEEDING_FORWARD | IN_REVIEW | REJECTION | OTHER>",
  "company": "<Actual Hiring Company Name mentioned in body/subject, not 'Myworkday'>",
  "role": "<Role Title or null>",
  "interview_stage": "<Only if INTERVIEW_INVITATION, e.g., Round 1, HR Screening; otherwise null>",
  "scheduled_datetime": "<Specific date & time from body or null>",
  "meeting_link": "<Google Meet / Zoom / Teams / Calendly / Assessment link or null>",
  "action_required": "<1-sentence summary quoting what the body actually says about status>"
}}
"""
            content = complete_llm(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                response_format={"type": "json_object"},
                temperature=0.1,
            )
            cleaned = (content or "").strip()
            if cleaned.startswith("```"):
                cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()
            data = json.loads(cleaned)
            if isinstance(data, list):
                data = next((item for item in data if isinstance(item, dict)), {})
            if not isinstance(data, dict) or not data.get("category"):
                raise ValueError(f"Unexpected LLM JSON structure: {type(data).__name__}")

            data["category"] = self._normalize_category(data.get("category", "OTHER"))
            raw_role = str(data.get("role") or "").strip()
            if raw_role.lower() in ("role", "role title", "null", "none", "n/a", "na", "unknown", "unspecified", "-"):
                data["role"] = None
            if not data.get("interview_stage"):
                data["interview_stage"] = "Technical Round"
            data.setdefault("action_required", "Reviewed email update.")
            parsed = EmailClassification(**data)

            # Safety sanity check: if LLM somehow tagged a marketing digest as interview without schedule/link
            if parsed.category == "INTERVIEW_INVITATION" and self.is_marketing_or_newsletter(subject, sender, body):
                parsed.category = "OTHER"
            return parsed
        except Exception as e:
            logger.warning(f"Error in LLM email parsing: {e}. Falling back to heuristic.")
            return self._rule_based_parse(subject, sender, body)
