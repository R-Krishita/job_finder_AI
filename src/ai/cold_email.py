import json
import logging
import re
from typing import Dict, List, Optional, Any
from src.ai.llm_client import complete_llm, has_any_llm_key
from src.models.job import Job
from src.models.profile import CandidateProfile

logger = logging.getLogger(__name__)

SUBJECT_INSTRUCTION_REGEX = re.compile(
    r"(?:subject(?:\s+line)?\s*(?:should be|must be|as|is|:)?\s*)[\"'“”]([^\"'“”\n]{3,100})[\"'“”]",
    re.IGNORECASE,
)

POINTER_LINE_REGEX = re.compile(
    r"^\s*(?:[-•*]|\d+\.)?\s*(?:how to apply|note|important|please mention|mention|include|attach|subject|must include|write to|send your).{5,220}$",
    re.IGNORECASE | re.MULTILINE,
)


def extract_application_pointers(description: str) -> Dict[str, Any]:
    """
    Scan a job description for explicit recruiter instructions / anti-spam pointers
    (exact subject lines, required mentions like notice period/CTC/portfolio, etc.).
    """
    if not description:
        return {"exact_subject": None, "pointers": []}

    subj_match = SUBJECT_INSTRUCTION_REGEX.search(description)
    exact_subject = subj_match.group(1).strip() if subj_match else None

    pointers: List[str] = []
    seen = set()
    for match in POINTER_LINE_REGEX.finditer(description):
        line = re.sub(r"\s+", " ", match.group(0)).strip(" -•*\t")
        low = line.lower()
        if low not in seen:
            seen.add(low)
            pointers.append(line)

    desc_low = description.lower()
    if "notice period" in desc_low and not any("notice" in p.lower() for p in pointers):
        pointers.append("Mention notice period / availability (Immediate joiner, 0 days)")
    if any(k in desc_low for k in ("expected ctc", "salary expectation", "current ctc")) and not any("ctc" in p.lower() or "salary" in p.lower() for p in pointers):
        pointers.append("Mention CTC details (Current: 0 LPA / Unpaid internship; Expected: 5+ LPA)")
    if "cover letter" in desc_low and not any("cover letter" in p.lower() for p in pointers):
        pointers.append("Include a brief cover letter summary in the email body")

    return {"exact_subject": exact_subject, "pointers": pointers[:6]}


class ColdEmailDrafter:
    """Drafts natural, human-sounding cold emails that strictly follow any JD pointers."""

    def __init__(self, profile: CandidateProfile):
        self.profile = profile

    def _template_draft(
        self,
        job: Job,
        recipient_name: Optional[str] = None,
        pointer_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        p = self.profile.personal_info
        info = pointer_info or extract_application_pointers(job.description or "")
        greeting = f"Hi {recipient_name}," if recipient_name else "Hi,"
        subject = info["exact_subject"] or f"{job.title} application — {p.full_name}"

        extra_notes: List[str] = []
        desc_low = (job.description or "").lower()
        if "notice period" in desc_low or "availability" in desc_low:
            extra_notes.append("Availability: Immediate joiner (0-day notice period).")
        if any(k in desc_low for k in ("expected ctc", "current ctc", "salary expectation")):
            extra_notes.append("Expected CTC: 5+ LPA (my ISRO internship was unpaid / fresher).")

        extra_block = ("\n" + "\n".join(extra_notes) + "\n") if extra_notes else ""

        body = f"""{greeting}

I saw the {job.title} opening at {job.company} ({job.location}) and wanted to send over my resume directly.

I recently completed my B.Tech in Computer Engineering (CGPA 8.56, SAKEC Mumbai) and wrapped up a 6-month ML Research Internship at Space Applications Centre, ISRO in Ahmedabad, where I built Python/PyTorch/Polars pipelines and time-series forecasting models. I have also worked with SQL, Power BI, Tableau, FastAPI, React, and GCP across my projects.

Portfolio: {p.portfolio or p.github}
LinkedIn: {p.linkedin} | GitHub: {p.github}
{extra_block}
My resume is attached—happy to share any extra details or jump on a quick call if this looks like a fit.

Best,
{p.full_name}
{p.phone} | {p.email}"""
        return {"subject": subject, "body": body, "pointers": info["pointers"]}

    def draft(self, job: Job, recipient_name: Optional[str] = None) -> Dict[str, Any]:
        """Draft a natural cold email following every explicit JD pointer."""
        pointer_info = extract_application_pointers(job.description or "")
        if not has_any_llm_key():
            return self._template_draft(job, recipient_name, pointer_info)

        try:
            p = self.profile
            candidate_context = {
                "name": p.personal_info.full_name,
                "email": p.personal_info.email,
                "phone": p.personal_info.phone,
                "linkedin": p.personal_info.linkedin,
                "github": p.personal_info.github,
                "portfolio": p.personal_info.portfolio,
                "experience": [
                    {
                        "role": e.title,
                        "company": e.company,
                        "location": e.location,
                        "dates": f"{e.start_date} to {e.end_date}",
                        "highlights": e.highlights[:2],
                    }
                    for e in p.experience
                ],
                "top_projects": [
                    {"name": pr.name, "tech_stack": pr.tech_stack, "highlights": pr.highlights[:1]}
                    for pr in p.projects[:3]
                ],
                "education": f"{p.education[0].degree} ({p.education[0].gpa})" if p.education else "",
                "notice_period": "Immediate joiner (0 days)",
                "current_ctc": "0 LPA (unpaid internship / fresher)",
                "expected_ctc": f"{p.job_preferences.expected_min_ctc_lpa or 5}+ LPA",
            }

            system_prompt = (
                "You write concise, natural job application emails on behalf of a real B.Tech graduate. "
                "CRITICAL RULES:\n"
                "1. Check the job description carefully for ANY application pointers or anti-spam rules "
                "(exact required subject line, codewords, specific questions like CTC/notice period/portfolio). "
                "If an exact subject line is requested, use that EXACT subject line.\n"
                "2. Sound genuinely human—NEVER use AI clichés like 'I hope this email finds you well', "
                "'express my strong enthusiasm', 'eager to contribute', 'delve', 'leverage', 'synergy', "
                "'aligned with your dynamic', or overly formal fluff.\n"
                "3. Keep it short (100-150 words), plain, specific to the role, and mention the attached resume.\n"
                "Return strictly JSON with keys 'subject' and 'body'."
            )

            user_prompt = f"""
Candidate Profile:
{json.dumps(candidate_context, indent=2)}

Target Job:
Company: {job.company}
Role: {job.title}
Location: {job.location} ({job.work_mode})
Recipient Name: {recipient_name or 'Hiring Team'}
Detected Pointers / Subject Hint: {json.dumps(pointer_info, indent=2)}

Job Description:
{(job.description or '')[:2200]}

Return JSON:
{{
  "subject": "<subject honoring exact JD pointer if given>",
  "body": "<natural, non-robotic email body>"
}}
"""
            content = complete_llm(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                response_format={"type": "json_object"},
            )
            data = json.loads(content)
            subj = str(data.get("subject") or "").strip()
            body = str(data.get("body") or "").strip()
            if pointer_info["exact_subject"]:
                subj = pointer_info["exact_subject"]
            if subj and body:
                return {"subject": subj, "body": body, "pointers": pointer_info["pointers"]}
        except Exception as e:
            logger.warning(f"LLM cold email drafting failed ({e}); using template fallback.")

        return self._template_draft(job, recipient_name, pointer_info)

    def revise(
        self,
        job: Job,
        current_subject: str,
        current_body: str,
        edit_instruction: str,
    ) -> Dict[str, str]:
        """
        Apply either direct 'subject: ...' / 'body: ...' edits or a natural-language revision instruction.
        """
        text = (edit_instruction or "").strip()
        subj_match = re.search(r"(?im)^subject\s*:\s*(.+)$", text)
        body_match = re.search(r"(?ims)^body\s*:\s*(.+)$", text)

        if subj_match or body_match:
            new_subj = subj_match.group(1).strip() if subj_match else current_subject
            if body_match:
                new_body = body_match.group(1).strip()
            elif subj_match:
                # If user also typed extra lines after subject:, treat them as body only if separated by newline
                remaining = re.sub(r"(?im)^subject\s*:\s*.+$", "", text, count=1).strip()
                new_body = remaining if remaining else current_body
            else:
                new_body = current_body
            return {"subject": new_subj, "body": new_body}

        # Natural-language edit via LLM
        if has_any_llm_key():
            try:
                prompt = (
                    f"Revise this job application email based ONLY on the user's instruction.\n"
                    f"Keep the tone natural and human (no AI fluff).\n\n"
                    f"Company: {job.company} | Role: {job.title}\n"
                    f"Current Subject: {current_subject}\n"
                    f"Current Body:\n{current_body}\n\n"
                    f"User Edit Instruction: {text}\n\n"
                    f"Return strictly JSON with keys 'subject' and 'body'."
                )
                content = complete_llm(
                    messages=[{"role": "user", "content": prompt}],
                    response_format={"type": "json_object"},
                )
                data = json.loads(content)
                if data.get("subject") and data.get("body"):
                    return {"subject": str(data["subject"]).strip(), "body": str(data["body"]).strip()}
            except Exception as e:
                logger.warning(f"LLM email revision failed ({e}); applying raw body replacement.")

        return {"subject": current_subject, "body": text}
