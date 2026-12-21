import html
import logging
import re
from pathlib import Path
from typing import Optional
from src.models.profile import CandidateProfile
from src.models.job import Job

logger = logging.getLogger(__name__)


class ResumeTailor:
    """Generates a tailored resume (Markdown/PDF) and cover letter matching the job's focus."""

    def __init__(self, profile: CandidateProfile):
        self.profile = profile
        self.resumes_dir = Path("./storage/resumes")
        self.resumes_dir.mkdir(parents=True, exist_ok=True)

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
            "Machine Learning Engineer and B.Tech Computer Engineering graduate with hands-on experience "
            "building production ML pipelines, time-series models, and full-stack APIs."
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

    def generate_tailored_resume_html(self, job: Job) -> str:
        """Render an ATS-clean HTML resume for PDF generation."""
        p = self.profile
        desc_lower = (job.description or "").lower()
        all_skills = [s for sublist in p.skills.values() for s in sublist]
        highlighted = [
            s for s in all_skills
            if re.search(rf"(?<!\w){re.escape(s.lower())}(?!\w)", desc_lower)
        ]

        def esc(val: Optional[str]) -> str:
            return html.escape(val or "")

        exp_html = ""
        for exp in p.experience:
            bullets = "".join(f"<li>{esc(b)}</li>" for b in exp.highlights)
            exp_html += (
                f"<div class='item'><div class='row'><strong>{esc(exp.title)} — {esc(exp.company)}</strong>"
                f"<span>{esc(exp.start_date)} – {esc(exp.end_date)} | {esc(exp.location)}</span></div>"
                f"<ul>{bullets}</ul></div>"
            )

        scored_projects = sorted(
            p.projects,
            key=lambda proj: sum(1 for t in proj.tech_stack if t.lower() in desc_lower),
            reverse=True,
        )
        proj_html = ""
        for proj in scored_projects[:3]:
            bullets = "".join(f"<li>{esc(b)}</li>" for b in proj.highlights)
            proj_html += (
                f"<div class='item'><div class='row'><strong>{esc(proj.name)} ({esc(proj.role_or_type)})</strong>"
                f"<span>{esc(', '.join(proj.tech_stack))}</span></div><ul>{bullets}</ul></div>"
            )

        edu_html = "".join(
            f"<li><strong>{esc(e.degree)}</strong> — {esc(e.institution)} ({e.start_year}–{e.graduation_year}) | {esc(e.gpa)}</li>"
            for e in p.education
        )

        pub_html = ""
        if p.publications:
            pub_items = "".join(
                f"<li><strong>{esc(pub.title)}</strong> ({esc(pub.venue)}, {esc(pub.published_date)}): {esc(pub.summary)}</li>"
                for pub in p.publications
            )
            pub_html = f"<h2>PUBLICATION</h2><ul>{pub_items}</ul>"

        return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>
body {{ font-family: Arial, Helvetica, sans-serif; font-size: 10.5pt; line-height: 1.35; color: #111; margin: 26px 32px; }}
h1 {{ font-size: 17pt; margin: 0 0 3px 0; }}
.sub {{ font-size: 9.5pt; color: #333; margin-bottom: 10px; }}
h2 {{ font-size: 11pt; border-bottom: 1px solid #333; padding-bottom: 2px; margin: 10px 0 6px 0; letter-spacing: 0.4px; }}
.row {{ display: flex; justify-content: space-between; font-size: 10pt; }}
ul {{ margin: 3px 0 6px 18px; padding: 0; }}
li {{ margin-bottom: 2px; }}
p {{ margin: 3px 0; }}
</style></head><body>
<h1>{esc(p.personal_info.full_name)}</h1>
<div class="sub">{esc(p.personal_info.headline)}<br/>
{esc(p.personal_info.city)}, {esc(p.personal_info.country)} | {esc(p.personal_info.email)} | {esc(p.personal_info.phone)} | {esc(p.personal_info.github)}</div>
<h2>SUMMARY</h2>
<p>{esc((p.personal_info.about or '').strip())} Key matching competencies: {esc(', '.join(highlighted[:8]) if highlighted else ', '.join(all_skills[:8]))}.</p>
<h2>TECHNICAL SKILLS</h2>
<p><strong>Programming:</strong> {esc(', '.join(p.skills.get('languages', [])))}<br/>
<strong>ML &amp; DL:</strong> {esc(', '.join(p.skills.get('ml_dl', [])))}<br/>
<strong>Data &amp; Geospatial:</strong> {esc(', '.join(p.skills.get('data_scientific', []) + p.skills.get('geospatial', [])))}<br/>
<strong>Web, APIs &amp; Cloud:</strong> {esc(', '.join(p.skills.get('frameworks', []) + p.skills.get('databases', []) + p.skills.get('visualization_tools', []) + p.skills.get('devops_cloud', [])))}</p>
<h2>EXPERIENCE</h2>{exp_html}
<h2>PROJECTS</h2>{proj_html}
<h2>EDUCATION</h2><ul>{edu_html}</ul>
{pub_html}
</body></html>"""

    def resolve_resume_pdf(self, job: Job) -> str:
        """
        Return path to master PDF if provided by user, otherwise generate a tailored PDF via Playwright.
        """
        configured = self.profile.personal_info.resume_pdf_path
        if configured and Path(configured).is_file():
            return str(Path(configured).resolve())

        for default_candidate in [
            Path("./storage/resume.pdf"),
            Path("./storage/Krishita_Ravat_Resume.pdf"),
            Path("./storage/resumes/Krishita_Haresh_Ravat_Resume.pdf"),
        ]:
            if default_candidate.is_file():
                return str(default_candidate.resolve())

        safe_company = re.sub(r"[^a-zA-Z0-9_-]+", "_", job.company or "company")[:30]
        pdf_path = self.resumes_dir / f"{safe_company}_{job.external_job_id}.pdf"
        if not pdf_path.exists():
            html_content = self.generate_tailored_resume_html(job)
            try:
                from playwright.sync_api import sync_playwright
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    page = browser.new_page()
                    page.set_content(html_content, wait_until="load")
                    page.pdf(path=str(pdf_path), format="A4", print_background=True)
                    browser.close()
            except Exception as e:
                logger.warning(f"Failed generating PDF resume via Playwright: {e}")
                return ""
        return str(pdf_path.resolve())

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
