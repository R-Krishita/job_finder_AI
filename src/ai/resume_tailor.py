from __future__ import annotations

import hashlib
import html
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.ai.llm_client import complete_llm, has_any_llm_key
from src.discovery.jd_enrichment import is_thin_jd
from src.models.job import Job
from src.models.profile import CandidateProfile

logger = logging.getLogger(__name__)


class ResumeTailor:
    """Generates ATS-clean, JD-tailored resumes (Markdown/PDF) grounded strictly in CandidateProfile."""

    def __init__(self, profile: CandidateProfile):
        self.profile = profile
        self.resumes_dir = Path("./storage/resumes")
        self.resumes_dir.mkdir(parents=True, exist_ok=True)

    def _match_profile_skills(self, job: Job) -> List[str]:
        desc_lower = f"{job.title or ''}\n{job.description or ''}".lower()
        all_skills = [s for sublist in self.profile.skills.values() for s in sublist]
        matched: List[str] = []
        seen = set()
        for skill in all_skills:
            if skill.lower() in seen:
                continue
            if re.search(rf"(?<!\w){re.escape(skill.lower())}(?!\w)", desc_lower):
                matched.append(skill)
                seen.add(skill.lower())
        return matched

    def _rank_projects(self, job: Job) -> List[Any]:
        desc_lower = f"{job.title or ''}\n{job.description or ''}".lower()
        return sorted(
            self.profile.projects,
            key=lambda proj: (
                sum(2 if t.lower() in (job.title or "").lower() else 1 for t in proj.tech_stack if t.lower() in desc_lower)
                + (1 if any(w in desc_lower for w in proj.name.lower().split() if len(w) > 3) else 0)
            ),
            reverse=True,
        )

    def _fallback_tailor_content(self, job: Job) -> Dict[str, Any]:
        """Deterministic domain-aware tailoring when LLM API keys are unavailable or fail."""
        p = self.profile
        matched_skills = self._match_profile_skills(job)
        all_skills = [s for sublist in p.skills.values() for s in sublist]
        focus_skills = (matched_skills + [s for s in all_skills if s not in matched_skills])[:8]
        title_low = (job.title or "").lower()
        jd_low = f"{title_low}\n{(job.description or '').lower()}"

        if any(k in title_low for k in ("prompt", "llm", "genai", "generative ai", "agent")):
            headline = "AI & Generative AI Engineer | Python, PyTorch, LLMs, Prompt Engineering & FastAPI"
            summary = (
                f"Applied Deep Learning & AI Engineer (SAC, ISRO Research Intern; B.Tech CGPA 8.56) focused on production AI pipelines, "
                f"LLM/prompt orchestration, systematic model evaluation, and FastAPI deployment. Aligned with {job.company}'s stack "
                f"across {', '.join(focus_skills[:6])}."
            )
        elif any(k in title_low for k in ("analyst", "analytics", "bi", "power bi", "tableau")):
            headline = "Data Analyst & ML Engineer | Python, SQL, Tableau, Power BI | Predictive Analytics"
            summary = (
                f"Computer Engineering graduate (CGPA 8.56) and former SAC, ISRO ML Research Intern skilled in "
                f"large-scale data pipelines, SQL, Polars/Parquet processing, statistical modeling, and BI storytelling. "
                f"Delivering actionable analytical workflows tailored for {job.company} using {', '.join(focus_skills[:6])}."
            )
        elif any(k in title_low for k in ("full stack", "fullstack", "mern", "react", "node", "php", "web developer", "frontend", "backend")) and not any(k in title_low for k in ("ai", "ml", "machine learning", "deep learning", "data")):
            headline = "Full-Stack & AI Software Engineer | Python, FastAPI, React.js, Node.js, SQL/MongoDB"
            summary = (
                f"Computer Engineering graduate (CGPA 8.56) with hands-on production API development (FastAPI, Node.js, PHP), "
                f"React/MongoDB/MySQL web architecture, and SAC, ISRO pipeline engineering. Ready to build reliable software for "
                f"{job.company} with {', '.join(focus_skills[:6])}."
            )
        else:
            headline = p.personal_info.headline or "Machine Learning & AI Engineer | Applied Deep Learning | Python"
            summary = (
                f"{(p.personal_info.about or '').strip()} Tailored for {job.company} with hands-on experience in "
                f"{', '.join(focus_skills[:7])}."
            )

        ranked_projs = self._rank_projects(job)[:3]
        return {
            "headline": headline,
            "summary": summary,
            "matched_skills": matched_skills,
            "experience": [
                {
                    "company": exp.company,
                    "title": exp.title,
                    "location": exp.location,
                    "dates": f"{exp.start_date} to {exp.end_date}",
                    "tech_stack": exp.tech_stack,
                    "highlights": list(exp.highlights[:3]),
                }
                for exp in p.experience
            ],
            "projects": [
                {
                    "name": pr.name,
                    "role_or_type": pr.role_or_type or "Project",
                    "tech_stack": pr.tech_stack,
                    "highlights": list(pr.highlights[:2]),
                }
                for pr in ranked_projs
            ],
        }

    def _tailor_content_with_llm(self, job: Job) -> Dict[str, Any]:
        """Use LLM to tailor headline, summary, skill emphasis, and project bullets truthfully to JD."""
        fallback = self._fallback_tailor_content(job)
        if not has_any_llm_key() or is_thin_jd(job.description):
            return fallback

        p = self.profile
        all_skills = [s for sublist in p.skills.values() for s in sublist]
        facts = {
            "name": p.personal_info.full_name,
            "city": p.personal_info.city,
            "default_headline": p.personal_info.headline,
            "about": (p.personal_info.about or "").strip(),
            "skills": p.skills,
            "experience": [
                {
                    "company": e.company,
                    "title": e.title,
                    "location": e.location,
                    "dates": f"{e.start_date} to {e.end_date}",
                    "tech_stack": e.tech_stack,
                    "highlights": e.highlights,
                }
                for e in p.experience
            ],
            "all_projects": [
                {
                    "name": pr.name,
                    "role_or_type": pr.role_or_type or "Project",
                    "tech_stack": pr.tech_stack,
                    "highlights": pr.highlights,
                }
                for pr in p.projects
            ],
            "education": [
                {"degree": ed.degree, "institution": ed.institution, "gpa": ed.gpa}
                for ed in p.education
            ],
        }

        system_prompt = (
            "You are an ATS resume optimization specialist. Tailor ONLY wording, emphasis, and project selection "
            "using exact keywords from the Job Description so ATS parsers score high AND recruiters see tight role fit. "
            "STRICT TRUTHFULNESS RULES:\n"
            "1. Use ONLY companies, dates, metrics, projects, and skills present in Candidate Facts.\n"
            "2. NEVER invent fake employers, fake years of experience, fake metrics, or skills not in Candidate Facts.\n"
            "3. Keep bullets crisp, action-verb-led, single-sentence, and ATS-friendly (no special icon characters).\n"
            "4. Select the TOP 3 most relevant project names from all_projects and lightly tighten their bullets for the JD.\n"
            "Output strictly valid JSON."
        )

        user_prompt = f"""
Target Role: {job.title}
Target Company: {job.company}
Job Description:
{(job.description or '')[:3200]}

Candidate Facts:
{json.dumps(facts, indent=2)}

Return JSON:
{{
  "headline": "<1 concise ATS role headline grounded in candidate background>",
  "summary": "<2-3 concise ATS sentences incorporating exact matching JD keywords accurately>",
  "priority_skills": ["<subset of real candidate skills ordered by JD relevance, max 12>"],
  "experience_highlights": ["<3 tailored SAC ISRO bullets preserving exact real metrics>"],
  "selected_projects": [
    {{
      "name": "<exact project name from all_projects>",
      "highlights": ["<1-2 concise JD-aligned bullets preserving exact metrics>"]
    }}
  ]
}}
"""
        try:
            raw = complete_llm(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                response_format={"type": "json_object"},
                temperature=0.25,
            )
            data = json.loads(raw)

            # Validate strictly against real CandidateProfile records
            allowed_skill_map = {s.lower(): s for s in all_skills}
            llm_skills = [
                allowed_skill_map[str(s).strip().lower()]
                for s in (data.get("priority_skills") or [])
                if str(s).strip().lower() in allowed_skill_map
            ]
            matched_skills = llm_skills or fallback["matched_skills"]

            exp_out = list(fallback["experience"])
            llm_exp_bullets = [str(b).strip() for b in (data.get("experience_highlights") or []) if str(b).strip()]
            if exp_out and llm_exp_bullets:
                exp_out[0]["highlights"] = llm_exp_bullets[:3]

            proj_by_name = {pr.name.lower(): pr for pr in p.projects}
            chosen_projs = []
            seen_names = set()
            for item in (data.get("selected_projects") or []):
                if not isinstance(item, dict):
                    continue
                nm = str(item.get("name") or "").strip().lower()
                matched_pr = proj_by_name.get(nm) or next((pr for k, pr in proj_by_name.items() if nm and nm in k), None)
                if matched_pr and matched_pr.name.lower() not in seen_names:
                    seen_names.add(matched_pr.name.lower())
                    hl = [str(b).strip() for b in (item.get("highlights") or []) if str(b).strip()]
                    chosen_projs.append({
                        "name": matched_pr.name,
                        "role_or_type": matched_pr.role_or_type or "Project",
                        "tech_stack": matched_pr.tech_stack,
                        "highlights": (hl[:2] if hl else list(matched_pr.highlights[:2])),
                    })
            if len(chosen_projs) < 3:
                for pr_fb in fallback["projects"]:
                    if pr_fb["name"].lower() not in seen_names:
                        chosen_projs.append(pr_fb)
                        seen_names.add(pr_fb["name"].lower())
                    if len(chosen_projs) >= 3:
                        break

            headline = str(data.get("headline") or "").strip() or fallback["headline"]
            summary = str(data.get("summary") or "").strip() or fallback["summary"]

            return {
                "headline": headline[:140],
                "summary": summary[:650],
                "matched_skills": matched_skills,
                "experience": exp_out,
                "projects": chosen_projs[:3],
            }
        except Exception as e:
            logger.debug(f"LLM resume tailoring fallback used for {job.company}: {e}")
            return fallback

    def _ordered_skill_line(self, category_skills: List[str], priority: List[str]) -> str:
        prio_set = {s.lower() for s in priority}
        ordered = [s for s in category_skills if s.lower() in prio_set] + [
            s for s in category_skills if s.lower() not in prio_set
        ]
        return ", ".join(ordered)

    def generate_tailored_resume_markdown(self, job: Job) -> str:
        """Create an ATS-clean Markdown resume emphasizing skills and projects matching the JD."""
        p = self.profile
        tailored = self._tailor_content_with_llm(job)
        prio = tailored["matched_skills"]

        md = (
            f"# {p.personal_info.full_name}\n"
            f"**{tailored['headline']}**\n"
            f"{p.personal_info.city}, {p.personal_info.country} | {p.personal_info.email} | {p.personal_info.phone}\n"
            f"LinkedIn: {p.personal_info.linkedin} | GitHub: {p.personal_info.github} | Portfolio: {p.personal_info.portfolio}\n\n"
            f"## SUMMARY\n{tailored['summary']}\n\n"
            f"## SKILLS\n"
            f"- **Role-Aligned Core:** {', '.join(prio) if prio else ', '.join(self._ordered_skill_line(p.skills.get('ml_dl', []), prio).split(', ')[:10])}\n"
            f"- **Programming:** {self._ordered_skill_line(p.skills.get('languages', []), prio)}\n"
            f"- **ML & Deep Learning:** {self._ordered_skill_line(p.skills.get('ml_dl', []), prio)}\n"
            f"- **Data & Geospatial:** {self._ordered_skill_line(p.skills.get('data_scientific', []) + p.skills.get('geospatial', []), prio)}\n"
            f"- **Web, APIs & Databases:** {self._ordered_skill_line(p.skills.get('frameworks', []) + p.skills.get('databases', []), prio)}\n"
            f"- **Cloud, BI & Tools:** {self._ordered_skill_line(p.skills.get('visualization_tools', []) + p.skills.get('devops_cloud', []), prio)}\n\n"
            f"## EXPERIENCE\n"
        )
        for exp in tailored["experience"]:
            md += f"\n### {exp['title']} | {exp['company']} ({exp['location']} | {exp['dates']})\n"
            for h in exp["highlights"]:
                md += f"- {h}\n"

        md += "\n## PROJECTS\n"
        for proj in tailored["projects"]:
            md += f"\n### {proj['name']} ({proj['role_or_type']}) | {', '.join(proj['tech_stack'])}\n"
            for h in proj["highlights"]:
                md += f"- {h}\n"

        if p.publications:
            md += "\n## PUBLICATIONS\n"
            for pub in p.publications:
                md += f"- {pub.title} ({pub.venue}, {pub.published_date}): {pub.summary}\n"

        if p.positions_of_responsibility:
            md += "\n## LEADERSHIP\n"
            for pos in p.positions_of_responsibility:
                md += f"- {pos.role}, {pos.organization} ({pos.start_date} to {pos.end_date}): {pos.highlights[0] if pos.highlights else ''}\n"

        md += "\n## EDUCATION\n"
        for edu in p.education:
            md += f"- {edu.degree}, {edu.institution} ({edu.start_year}-{edu.graduation_year}) | {edu.gpa}\n"
        return md

    def generate_tailored_resume_html(self, job: Job) -> str:
        """Render a single-column, zero-icon, strictly ATS-parseable A4 HTML resume tailored to the JD."""
        p = self.profile
        tailored = self._tailor_content_with_llm(job)
        prio = tailored["matched_skills"]

        def esc(val: Optional[str]) -> str:
            return html.escape(str(val or ""))

        core_skills = ", ".join(prio[:12]) if prio else ""
        core_line = f"<p><strong>Role-Aligned Keywords:</strong> {esc(core_skills)}</p>" if core_skills else ""

        skills_block = (
            f"{core_line}"
            f"<p><strong>Languages:</strong> {esc(self._ordered_skill_line(p.skills.get('languages', []), prio))}</p>"
            f"<p><strong>Machine Learning &amp; AI:</strong> {esc(self._ordered_skill_line(p.skills.get('ml_dl', []), prio))}</p>"
            f"<p><strong>Data Engineering &amp; Geospatial:</strong> {esc(self._ordered_skill_line(p.skills.get('data_scientific', []) + p.skills.get('geospatial', []), prio))}</p>"
            f"<p><strong>Backend, Full-Stack &amp; Databases:</strong> {esc(self._ordered_skill_line(p.skills.get('frameworks', []) + p.skills.get('databases', []), prio))}</p>"
            f"<p><strong>Cloud, BI &amp; DevOps:</strong> {esc(self._ordered_skill_line(p.skills.get('visualization_tools', []) + p.skills.get('devops_cloud', []), prio))}</p>"
        )

        exp_html = ""
        for exp in tailored["experience"]:
            bullets = "".join(f"<li>{esc(b)}</li>" for b in exp["highlights"])
            stack_str = ", ".join(exp.get("tech_stack") or [])
            exp_html += (
                f"<div class='item'>"
                f"<div class='hdr'><strong>{esc(exp['title'])}</strong> — {esc(exp['company'])}, {esc(exp['location'])} ({esc(exp['dates'])})</div>"
                f"<div class='meta'>Tech Stack: {esc(stack_str)}</div>"
                f"<ul>{bullets}</ul>"
                f"</div>"
            )

        proj_html = ""
        for proj in tailored["projects"]:
            bullets = "".join(f"<li>{esc(b)}</li>" for b in proj["highlights"])
            proj_html += (
                f"<div class='item'>"
                f"<div class='hdr'><strong>{esc(proj['name'])}</strong> ({esc(proj['role_or_type'])}) — {esc(', '.join(proj['tech_stack']))}</div>"
                f"<ul>{bullets}</ul>"
                f"</div>"
            )

        edu_html = "".join(
            f"<li><strong>{esc(e.degree)}</strong> — {esc(e.institution)} ({e.start_year}-{e.graduation_year}) | GPA/Score: {esc(e.gpa)}</li>"
            for e in p.education
        )

        pub_html = ""
        if p.publications:
            pub_items = "".join(
                f"<li><strong>{esc(pub.title)}</strong> ({esc(pub.venue)}, {esc(pub.published_date)}): {esc(pub.summary)}</li>"
                for pub in p.publications
            )
            pub_html = f"<h2>PUBLICATIONS</h2><ul>{pub_items}</ul>"

        lead_html = ""
        if p.positions_of_responsibility:
            lead_items = "".join(
                f"<li><strong>{esc(pos.role)}, {esc(pos.organization)}</strong> ({esc(pos.start_date)} to {esc(pos.end_date)}): {esc(pos.highlights[0] if pos.highlights else '')}</li>"
                for pos in p.positions_of_responsibility
            )
            lead_html = f"<h2>LEADERSHIP &amp; ACTIVITIES</h2><ul>{lead_items}</ul>"

        return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><style>
@page {{ size: A4; margin: 8mm 11mm; }}
body {{ font-family: Arial, Helvetica, sans-serif; font-size: 8.7pt; line-height: 1.24; color: #111; margin: 0; }}
h1 {{ font-size: 14.5pt; margin: 0 0 1px 0; letter-spacing: 0.3px; }}
.headline {{ font-size: 9.2pt; font-weight: bold; color: #1f2937; margin: 0 0 2px 0; }}
.contact {{ font-size: 8.2pt; color: #333; margin-bottom: 4px; }}
h2 {{ font-size: 9.4pt; border-bottom: 1px solid #222; padding-bottom: 1px; margin: 5px 0 3px 0; letter-spacing: 0.4px; text-transform: uppercase; }}
.item {{ margin-bottom: 3.5px; page-break-inside: avoid; }}
.hdr {{ font-size: 8.8pt; }}
.meta {{ font-size: 8pt; color: #374151; font-style: italic; margin-bottom: 1px; }}
p {{ margin: 1.5px 0; }}
ul {{ margin: 1.5px 0 2px 15px; padding: 0; }}
li {{ margin-bottom: 1px; }}
a {{ color: #111; text-decoration: none; }}
</style></head><body>
<h1>{esc(p.personal_info.full_name.upper())}</h1>
<div class="headline">{esc(tailored['headline'])}</div>
<div class="contact">
{esc(p.personal_info.city)}, {esc(p.personal_info.country)} | Email: {esc(p.personal_info.email)} | Phone: {esc(p.personal_info.phone)}<br/>
LinkedIn: {esc(p.personal_info.linkedin)} | GitHub: {esc(p.personal_info.github)} | Portfolio: {esc(p.personal_info.portfolio)}
</div>
<h2>SUMMARY</h2>
<p>{esc(tailored['summary'])}</p>
<h2>SKILLS</h2>
{skills_block}
<h2>EXPERIENCE</h2>
{exp_html}
<h2>PROJECTS</h2>
{proj_html}
<h2>EDUCATION</h2>
<ul>{edu_html}</ul>
{pub_html}
{lead_html}
</body></html>"""

    @staticmethod
    def _jd_fingerprint(job: Job) -> str:
        payload = f"{job.title or ''}|{job.company or ''}|{(job.description or '').strip()[:1500]}"
        return hashlib.sha1(payload.encode("utf-8", errors="ignore")).hexdigest()[:10]

    def resolve_resume_pdf(self, job: Job, force_regenerate: bool = False) -> str:
        """
        Generate a per-job ATS-clean tailored PDF resume matching the JD.
        Falls back to master PDF ONLY if explicitly pinned in profile.yaml or if PDF rendering fails.
        """
        configured = self.profile.personal_info.resume_pdf_path
        if configured and Path(configured).is_file() and not force_regenerate:
            return str(Path(configured).resolve())

        safe_company = re.sub(r"[^a-zA-Z0-9_-]+", "_", job.company or "company").strip("_")[:28] or "company"
        safe_job = re.sub(r"[^a-zA-Z0-9_-]+", "_", job.external_job_id or str(job.id or "job")).strip("_")[:32] or "job"
        pdf_path = self.resumes_dir / f"Krishita_Ravat_{safe_company}_{safe_job}.pdf"
        sig_path = self.resumes_dir / f".{pdf_path.stem}.sha"
        cur_sig = self._jd_fingerprint(job)

        needs_build = force_regenerate or not pdf_path.is_file()
        if not needs_build and sig_path.is_file():
            try:
                if sig_path.read_text(encoding="utf-8").strip() != cur_sig:
                    needs_build = True
            except Exception:
                needs_build = True

        if needs_build:
            html_content = self.generate_tailored_resume_html(job)
            try:
                from playwright.sync_api import sync_playwright

                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    page = browser.new_page()
                    page.set_content(html_content, wait_until="load")
                    page.pdf(path=str(pdf_path), format="A4", print_background=True)
                    browser.close()
                sig_path.write_text(cur_sig, encoding="utf-8")
            except Exception as e:
                logger.warning(f"Failed generating tailored PDF resume via Playwright: {e}")
                for fallback_candidate in (
                    Path("./storage/resumes/Krishita_Haresh_Ravat_Resume.pdf"),
                    Path("./storage/Krishita_Ravat_Resume.pdf"),
                    Path("./storage/resume.pdf"),
                ):
                    if fallback_candidate.is_file():
                        return str(fallback_candidate.resolve())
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
