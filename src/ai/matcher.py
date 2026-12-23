import json
import logging
import re
from typing import List
from pydantic import BaseModel, Field
from config.settings import settings
from src.ai.llm_client import complete_llm, has_any_llm_key
from src.discovery.jd_enrichment import exceeds_max_experience
from src.models.job import Job
from src.models.profile import CandidateProfile

logger = logging.getLogger(__name__)

NON_FULLTIME_PATTERN = re.compile(
    r"\b(intern|internship|trainee|apprentice|part[\s\-]?time|freelance)\b",
    re.IGNORECASE,
)


class MatchEvaluation(BaseModel):
    fit_score: int = Field(description="Match score from 0 to 100")
    verdict: str = Field(description="APPLY, REVIEW, or DISCARD")
    strengths: List[str] = Field(description="Top matching qualifications")
    gaps: List[str] = Field(description="Skill gaps or mismatch areas")
    reasoning: str = Field(description="Summary of the evaluation")


class JobFitEvaluator:
    """Evaluates how well a job posting matches the candidate's profile and intent."""

    def __init__(self, profile: CandidateProfile):
        self.profile = profile

    def _is_non_fulltime_when_disallowed(self, job: Job) -> bool:
        emp_types = [e.lower() for e in self.profile.job_preferences.employment_types]
        if "full-time" in emp_types and "internship" not in emp_types:
            if NON_FULLTIME_PATTERN.search(job.title or ""):
                return True
        return False

    def _disqualification_reason(self, job: Job) -> str | None:
        if self._is_non_fulltime_when_disallowed(job):
            return "Non-full-time / internship listing (full-time roles only requested)"
        role_reason = self.profile.job_preferences.find_excluded_role_reason(job.title, job.company)
        if role_reason:
            return role_reason
        return exceeds_max_experience(job, self.profile.job_preferences.max_experience_years)

    def _location_priority_bonus(self, job: Job) -> tuple[int, str | None]:
        """Score location by priority (Ahmedabad > Mumbai > Remote/other flexible match)."""
        job_loc = (job.location or "").lower()
        work_mode = (job.work_mode or "").lower()
        prefs = self.profile.job_preferences

        for idx, loc in enumerate(prefs.preferred_locations):
            loc_l = loc.lower()
            if loc_l != "remote" and loc_l in job_loc:
                bonus = max(4, 10 - idx * 3)  # #1 Ahmedabad -> +10, #2 Mumbai -> +7
                return bonus, f"Priority location match (#{idx + 1}): {loc}"

        if "remote" in work_mode or "remote" in job_loc or "wfh" in work_mode:
            return 6, "Remote / WFH compatibility"

        if prefs.flexible_matching or prefs.open_to_relocation:
            return 2, f"Flexible location match ({job.location})"
        return 0, None

    def _fallback_heuristic_match(self, job: Job) -> MatchEvaluation:
        """Rule-based heuristic evaluator when LLM API keys are not configured."""
        disq = self._disqualification_reason(job)
        if disq:
            return MatchEvaluation(
                fit_score=10,
                verdict="DISCARD",
                strengths=[],
                gaps=[disq],
                reasoning=f"Discarded: {disq}.",
            )

        score = 52
        strengths: List[str] = []
        gaps: List[str] = []

        desc_lower = (job.description or "").lower()
        title_lower = (job.title or "").lower()

        # Flexible role / domain match: check target titles OR overlapping ML/AI/Python concepts
        title_matched = False
        for target in self.profile.job_preferences.target_titles:
            if target.lower() in title_lower:
                score += 14
                strengths.append(f"Role title match: {target}")
                title_matched = True
                break

        if not title_matched and self.profile.job_preferences.flexible_matching:
            domain_keywords = [
                "machine learning", "deep learning", "ai", "ml", "data scien",
                "data analy", "computer vision", "nlp", "time series", "geospatial",
                "prompt engineer", "generative ai", "genai", "llm",
                "python", "pytorch", "tensorflow", "optuna", "sql", "parquet", "geotiff",
                "fastapi", "mern", "react", "node", "express", "php", "tableau", "power bi",
                "full stack", "web"
            ]
            hits = [kw for kw in domain_keywords if kw in title_lower or kw in desc_lower]
            if hits:
                score += 12
                strengths.append(f"Flexible role/domain alignment: {', '.join(hits[:4])}")

        # Skills match across description (word-boundary check so single-letter skills like 'C' don't false-match)
        all_skills = [s for sublist in self.profile.skills.values() for s in sublist]
        matched_skills = [
            s for s in all_skills
            if re.search(rf"(?<!\w){re.escape(s.lower())}(?!\w)", desc_lower)
        ]
        if matched_skills:
            score += min(len(matched_skills) * 4, 24)
            strengths.append(f"Matching skills: {', '.join(matched_skills[:6])}")

        # Priority location & work mode (Hybrid / WFO / WFH all accepted)
        loc_bonus, loc_reason = self._location_priority_bonus(job)
        score += loc_bonus
        if loc_reason:
            strengths.append(loc_reason)

        score = min(max(score, 10), 98)
        verdict = "APPLY" if score >= settings.MIN_FIT_SCORE_THRESHOLD else ("REVIEW" if score >= 60 else "DISCARD")

        return MatchEvaluation(
            fit_score=score,
            verdict=verdict,
            strengths=strengths or ["General domain alignment"],
            gaps=gaps or ["Verify seniority & exact tech stack requirements"],
            reasoning=f"Heuristic fit score {score}% based on skills, role intent, and location priority.",
        )

    def evaluate(self, job: Job) -> MatchEvaluation:
        """Evaluate job fit using LLM if available, falling back to heuristic evaluation."""
        disq = self._disqualification_reason(job)
        if disq:
            return MatchEvaluation(
                fit_score=10,
                verdict="DISCARD",
                strengths=[],
                gaps=[disq],
                reasoning=f"Discarded: {disq}.",
            )

        if not has_any_llm_key():
            return self._fallback_heuristic_match(job)

        try:
            system_prompt = (
                "You are an expert technical recruiter evaluating job fit for a candidate. "
                "Do NOT reject a job just because its job title or city doesn't match word-for-word. "
                "Instead, read the title and full description to judge if the actual work aligns with "
                "the candidate's role_intent and skills. "
                "Strictly enforce employment_types (e.g., reject internships/part-time if Full-time only). "
                "STRICTLY REJECT (verdict='DISCARD', fit_score <= 20) any role requiring more than "
                "max_experience_years (e.g., 4+ YoE, 5+ YoE, 7+ YoE, Senior/Staff/Principal/Lead/Director roles) "
                "because the candidate is a fresher and can only apply up to max_experience_years. "
                "STRICTLY REJECT (verdict='DISCARD', fit_score <= 20) any faculty, teaching, lecturer, "
                "professor, mentor, tutor, trainer, coaching, school/academic instruction, IT infrastructure, "
                "system administrator, sysadmin, IT support/helpdesk, or video/content creator/editor roles—the "
                "candidate wants software/ML/AI/data engineering/analytics roles only. "
                "All work modes (Hybrid, Onsite/WFO, Remote/WFH) are acceptable. "
                "Prioritize locations in the listed order (e.g. #1 Ahmedabad, #2 Mumbai), while staying "
                "flexible for strong matches in Remote or other cities. "
                "Output strictly valid JSON."
            )

            candidate_summary = {
                "skills": self.profile.skills,
                "experience_years": self.profile.screening_answers.get("total_experience_years", 0.5),
                "max_experience_years": self.profile.job_preferences.max_experience_years,
                "role_intent": self.profile.job_preferences.role_intent,
                "example_titles_flexible": self.profile.job_preferences.target_titles,
                "priority_locations_flexible": self.profile.job_preferences.preferred_locations,
                "accepted_work_modes": self.profile.job_preferences.work_modes,
                "required_employment_types": self.profile.job_preferences.employment_types,
                "recent_experience": [
                    {"title": e.title, "company": e.company, "tech_stack": e.tech_stack}
                    for e in self.profile.experience[:2]
                ],
                "projects": [
                    {"name": p.name, "tech_stack": p.tech_stack}
                    for p in self.profile.projects
                ],
            }

            user_prompt = f"""
Candidate Profile:
{json.dumps(candidate_summary, indent=2)}

Job Title: {job.title}
Company: {job.company}
Location: {job.location}
Work Mode: {job.work_mode}
Job Description:
{job.description[:3000]}

Provide your evaluation in this JSON format:
{{
  "fit_score": <integer 0-100>,
  "verdict": "<APPLY | REVIEW | DISCARD>",
  "strengths": ["<strength 1>", "<strength 2>"],
  "gaps": ["<gap 1>", "<gap 2>"],
  "reasoning": "<concise explanation>"
}}
"""
            content = complete_llm(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                response_format={"type": "json_object"},
                temperature=0.2,
            )
            data = json.loads(content)
            return MatchEvaluation(**data)

        except Exception as e:
            logger.warning(f"LLM match evaluation encountered error: {e}. Using fallback heuristic.")
            return self._fallback_heuristic_match(job)
