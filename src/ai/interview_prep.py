import logging
from typing import Optional
from src.ai.llm_client import complete_llm, has_any_llm_key
from src.models import Interview, Job
from src.models.profile import CandidateProfile

logger = logging.getLogger(__name__)


class InterviewPrepCoach:
    """Builds a comprehensive, company- and JD-tailored interview prep packet."""

    def __init__(self, profile: CandidateProfile):
        self.profile = profile

    def _fallback_brief(self, interview: Interview, job: Optional[Job]) -> str:
        p = self.profile
        when_str = interview.scheduled_at.strftime("%a, %d %b %Y at %I:%M %p %Z") if interview.scheduled_at else "Check invite email for slot"
        skills_summary = ", ".join(
            p.skills.get("languages", [])[:3]
            + p.skills.get("ml_dl", [])[:5]
            + p.skills.get("frameworks", [])[:3]
        )
        jd_snippet = (job.description[:600].replace("\n", " ") + "...") if (job and job.description) else "Review the saved job description."
        top_proj = p.projects[0].name if p.projects else "Solar Flare Forecasting"
        second_proj = p.projects[1].name if len(p.projects) > 1 else "Vyaas"

        return f"""INTERVIEW PREP PACKET: {interview.company} — {interview.role_title or (job.title if job else 'Technical Role')}

1. LOGISTICS
- Stage: {interview.interview_stage}
- Scheduled: {when_str}
- Link / Location: {interview.meeting_link or (job.location if job else 'Check invite email')}
- Interviewer: {interview.interviewer_name or interview.interviewer_email or 'Hiring Team'}

2. ROLE SNAPSHOT
{jd_snippet}

3. CORE TOPICS TO REVISE
- Core stack from your profile: {skills_summary}
- Fundamentals: Python data structures, SQL joins/window queries, ML evaluation metrics (AUC-ROC, F1, precision/recall, RMSE/MAE), and REST API design (FastAPI).

4. YOUR STORIES TO PITCH (STAR FORMAT)
- ISRO SAC Internship (June–Dec 2026): End-to-end Sentinel-2 NDVI + Sentinel-1 SAR harvest pipeline across 5 districts; Random Forest (AUC 0.93, F1 0.88) & Optuna-tuned LSTM (RMSE 8.8 days, 30–45 day forecast) scaled with Polars + Parquet.
- {top_proj}: Physics-informed CT-GRU / time-to-event modeling (TSS 0.912, AUC 0.988) integrated into StellarSynth (React + FastAPI).
- {second_proj}: Full-stack ML deployment on Vercel with modular inference APIs.

5. LIKELY INTERVIEW QUESTIONS
- Walk me through your ISRO ML pipeline and how you handled cloud-cover data gaps and class imbalance.
- Why choose Random Forest vs LSTM/GRU for time-series problems, and how do you tune/validate without data leakage?
- How would you take an ML model from notebook to production API (FastAPI, Docker, monitoring)?
- SQL/Data scenario: Cleaning messy datasets, handling missing values, and building reproducible evaluation splits.
- Why {interview.company}, and what kind of problems excite you most?

6. SMART QUESTIONS TO ASK THE INTERVIEWER
- What does the first 60–90 days look like for someone joining this role?
- What is the biggest technical or data bottleneck the team is solving right now?
- How is model/system quality evaluated in production at {interview.company}?

7. PRE-INTERVIEW CHECKLIST
- Keep your PDF resume, portfolio ({p.personal_info.portfolio}), and GitHub ({p.personal_info.github}) open.
- Test mic/camera and join the link 10 minutes early."""

    def generate_prep_brief(self, interview: Interview, job: Optional[Job] = None) -> str:
        """Generate a tailored interview prep packet using LLM with structured fallback."""
        if not has_any_llm_key():
            return self._fallback_brief(interview, job)

        try:
            when_str = (
                interview.scheduled_at.strftime("%Y-%m-%d %H:%M %Z")
                if interview.scheduled_at
                else "See email"
            )
            jd = (job.description if job else interview.email_snippet) or "No JD saved."
            prompt = f"""
Create a sharp, practical, "picture-perfect" interview preparation packet for Krishita Haresh Ravat.

Interview Details:
- Company: {interview.company}
- Role: {interview.role_title or (job.title if job else 'Technical Role')}
- Stage: {interview.interview_stage}
- Scheduled: {when_str}
- Meeting Link: {interview.meeting_link or 'N/A'}
- Interviewer: {interview.interviewer_name or interview.interviewer_email or 'Unknown'}

Job Description:
{jd[:2800]}

Candidate Background:
- Education: {self.profile.education[0].degree} ({self.profile.education[0].gpa})
- Experience: {self.profile.experience[0].title} at {self.profile.experience[0].company} ({'; '.join(self.profile.experience[0].highlights)})
- Projects: {[(pr.name, pr.tech_stack, pr.highlights[:2]) for pr in self.profile.projects[:4]]}
- Skills: {self.profile.skills}

Include cleanly formatted plain-text sections:
1. Logistics & Link
2. What {interview.company} Is Looking For (decoded from JD)
3. Exact Technical Topics & Formulas/Concepts to Revise
4. Which of Krishita's Projects/ISRO Achievements to Highlight & Exact Talking Points
5. 5 Likely Questions + Concise Answer Outlines
6. 3 Smart Questions She Should Ask the Interviewer
7. Final Pre-Interview Checklist

Keep it concise, high-signal, and strictly truthful to her profile.
"""
            res = complete_llm(messages=[{"role": "user", "content": prompt}])
            if res and len(res.strip()) > 120:
                return res.strip()
        except Exception as e:
            logger.warning(f"LLM interview prep generation failed ({e}); using structured fallback.")

        return self._fallback_brief(interview, job)
