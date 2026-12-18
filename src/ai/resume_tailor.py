import logging
import re
from src.models.profile import CandidateProfile
from src.models.job import Job

logger = logging.getLogger(__name__)


class ResumeTailor:
    """Generates a tailored resume and cover letter matching the specific job's technical focus."""

    def __init__(self, profile: CandidateProfile):
        self.profile = profile

    def generate_tailored_resume_markdown(self, job: Job) -> str:
        """Create a Markdown-formatted resume emphasizing skills and projects matching the job description."""
        p = self.profile
        desc_lower = (job.description or "").lower()

        all_skills = [s for sublist in p.skills.values() for s in sublist]
        highlighted = [
            s for s in all_skills
            if re.search(rf"(?<!\w){re.escape(s.lower())}(?!\w)", desc_lower)
        ]
        summary_text = p.personal_info.about or (
            f"Machine Learning Engineer and B.Tech Computer Engineering graduate with hands-on experience "
            f"building production ML pipelines, time-series models, and full-stack APIs."
        )

        resume_md = f"""# {p.personal_info.full_name}
**{p.personal_info.city}, {p.personal_info.country}** | {p.personal_info.email} | {p.personal_info.phone}
[LinkedIn]({p.personal_info.linkedin}) | [GitHub]({p.personal_info.github}) | [Portfolio]({p.personal_info.portfolio})

---

### PROFESSIONAL SUMMARY
{summary_text.strip()} Key strengths aligned with this role: {', '.join(highlighted[:6]) if highlighted else ', '.join(all_skills[:6])}.

---

### TECHNICAL SKILLS
- **Highlighted for {job.company}:** {', '.join(highlighted) if highlighted else ', '.join(all_skills[:10])}
- **Programming:** {', '.join(p.skills.get('languages', []))}
- **ML & Deep Learning:** {', '.join(p.skills.get('ml_dl', []))}
- **Data & Geospatial:** {', '.join(p.skills.get('data_scientific', []) + p.skills.get('geospatial', []))}
- **Web, APIs & Databases:** {', '.join(p.skills.get('frameworks', []) + p.skills.get('databases', []))}
- **Cloud, BI & Tools:** {', '.join(p.skills.get('visualization_tools', []) + p.skills.get('devops_cloud', []))}

---

### EXPERIENCE
"""
        for exp in p.experience:
            resume_md += f"\n#### {exp.title} — **{exp.company}**\n"
            resume_md += f"*{exp.start_date} – {exp.end_date} | {exp.location}*\n"
            for highlight in exp.highlights:
                resume_md += f"- {highlight}\n"
            resume_md += f"**Tech Stack:** {', '.join(exp.tech_stack)}\n"

        if p.projects:
            resume_md += "\n---\n\n### PROJECTS\n"
            # Prioritize projects whose tech stack matches the job description
            scored_projects = sorted(
                p.projects,
                key=lambda proj: sum(1 for t in proj.tech_stack if t.lower() in desc_lower),
                reverse=True,
            )
            for proj in scored_projects[:4]:
                resume_md += f"\n#### {proj.name} ({proj.role_or_type or 'Project'})\n"
                for highlight in proj.highlights:
                    resume_md += f"- {highlight}\n"
                resume_md += f"**Tech Stack:** {', '.join(proj.tech_stack)}\n"

        if p.publications:
            resume_md += "\n---\n\n### PUBLICATION\n"
            for pub in p.publications:
                meta = f" — *{pub.venue}* ({pub.published_date})" if pub.venue else ""
                resume_md += f"- **{pub.title}**{meta}: {pub.summary}\n"

        resume_md += "\n---\n\n### EDUCATION\n"
        for edu in p.education:
            gpa_str = f" — {edu.gpa}" if edu.gpa else ""
            resume_md += f"- **{edu.degree}**, {edu.institution} ({edu.start_year}–{edu.graduation_year}){gpa_str}\n"

        return resume_md

    def generate_cover_letter(self, job: Job) -> str:
        """Generate a concise, professional cover letter tailored for the target position."""
        p = self.profile
        return f"""Dear Hiring Team at {job.company},

I am writing to express my strong interest in the {job.title} role at {job.company}. As a B.Tech Computer Engineering graduate (CGPA 8.56) and Machine Learning Research Intern at Space Applications Centre (SAC), ISRO, I bring hands-on experience taking ML and full-stack systems from research to deployment.

At ISRO SAC, I {p.experience[0].highlights[0][0].lower() + p.experience[0].highlights[0][1:]} Alongside my research, I have built and deployed end-to-end systems using {', '.join(p.experience[0].tech_stack[:4])}, FastAPI, React.js, and GCP.

I would welcome the opportunity to contribute to {job.company}'s engineering and AI initiatives.

Warm regards,
{p.personal_info.full_name}
{p.personal_info.email} | {p.personal_info.phone}
"""
