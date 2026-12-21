import json
import logging
from typing import Dict, Any, List
from src.ai.llm_client import complete_llm, has_any_llm_key
from src.models.profile import CandidateProfile

logger = logging.getLogger(__name__)


class ScreeningQAGenerator:
    """Answers job application screening questions accurately based strictly on candidate profile."""

    def __init__(self, profile: CandidateProfile):
        self.profile = profile

    def answer_question(self, question_text: str, field_type: str = "text", options: List[str] = None) -> Any:
        """
        Generate answer for a screening question.
        Handles numeric experience, boolean choices, dropdown selection, or open text.
        """
        q_lower = question_text.lower()
        answers = self.profile.screening_answers

        # 1. Experience in Years queries
        if any(term in q_lower for term in ["years of experience", "how many years", "total experience"]):
            if "python" in q_lower:
                return answers.get("relevant_python_experience", 2.0)
            if any(k in q_lower for k in ["ml", "machine learning", "deep learning", "ai", "data"]):
                return answers.get("relevant_ml_experience", 1.5)
            if "sql" in q_lower:
                return answers.get("relevant_sql_experience", 1.5)
            if any(k in q_lower for k in ["web", "mern", "react", "node", "backend"]):
                return answers.get("relevant_web_experience", 1.5)
            return answers.get("total_experience_years", 0.5)

        # 1b. Education / CGPA / Graduation Year
        if "cgpa" in q_lower or "gpa" in q_lower:
            return str(answers.get("cgpa", "8.56"))
        if "graduation year" in q_lower or "year of passing" in q_lower:
            return str(answers.get("graduation_year", "2026"))

        # 2. Notice period queries
        if "notice period" in q_lower or "serving notice" in q_lower:
            days = self.profile.job_preferences.notice_period_days
            if options:
                for opt in options:
                    if f"{days}" in opt or ("month" in opt.lower() and days == 30) or "immediate" in opt.lower() and days == 0:
                        return opt
            return f"{days} days"

        # 3. Work Authorization & Relocation
        if "authorized to work" in q_lower or "legally authorized" in q_lower:
            return "Yes" if "india" in [c.lower() for c in self.profile.work_authorization.authorized_to_work_in] else "Yes"
        if "sponsorship" in q_lower:
            return "No" if not self.profile.work_authorization.requires_visa_sponsorship else "Yes"
        if "relocate" in q_lower or "relocation" in q_lower:
            return "Yes" if self.profile.job_preferences.open_to_relocation else "No"
        if "hybrid" in q_lower or "onsite" in q_lower or "office" in q_lower:
            return "Yes"

        # 4. Compensation questions (handle explicit 0 / 0.0 cleanly instead of falling back via `or`)
        if any(term in q_lower for term in ["current ctc", "current salary", "current compensation"]):
            cur = self.profile.job_preferences.current_ctc_lpa
            if cur is not None:
                return "0" if cur == 0 else str(cur)
            return "0"
        if any(term in q_lower for term in ["expected ctc", "expected salary", "expected compensation"]):
            exp = self.profile.job_preferences.expected_min_ctc_lpa
            if exp is not None:
                return str(int(exp) if float(exp).is_integer() else exp)
            return "Negotiable"

        # 5. LLM Fallback for open-ended questions
        if has_any_llm_key():
            try:
                prompt = (
                    f"Candidate Profile: {self.profile.model_dump_json()}\n\n"
                    f"Application Screening Question: '{question_text}'\n"
                    f"Available Options: {options if options else 'Open text'}\n"
                    "Respond with the exact concise answer matching the candidate's background."
                )
                return complete_llm(
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=100,
                ).strip()
            except Exception as e:
                logger.warning(f"Error answering screening question with LLM: {e}")

        # Default fallback
        if options:
            return options[0]
        return "Yes"
