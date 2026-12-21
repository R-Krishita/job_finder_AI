import logging
import re
from typing import Dict, Any, Optional, List
from pathlib import Path
from src.ai.screening_qa import ScreeningQAGenerator
from src.applier.browser import BrowserManager
from src.models.profile import CandidateProfile

logger = logging.getLogger(__name__)


def _extract_label_text(container, element) -> str:
    """Resolve the human-readable question/label associated with a form element."""
    try:
        aria = element.get_attribute("aria-label") or ""
        if aria.strip():
            return aria.strip()

        el_id = element.get_attribute("id")
        if el_id:
            label = container.locator(f"label[for='{el_id}']")
            if label.count():
                txt = label.first.inner_text().strip()
                if txt:
                    return txt

        placeholder = element.get_attribute("placeholder") or ""
        parent_text = element.evaluate(
            """el => {
                const group = el.closest('.fb-dash-form-element, .jobs-easy-apply-form-element, .ia-Questions-item, fieldset, .form-group, div');
                if (!group) return '';
                const lbl = group.querySelector('label, legend, span.t-14');
                return lbl ? lbl.innerText : '';
            }"""
        )
        if parent_text and parent_text.strip():
            return parent_text.strip()
        return placeholder.strip()
    except Exception:
        return ""


def _resolve_direct_profile_answer(question: str, profile: CandidateProfile) -> Optional[str]:
    """Match common personal contact/link fields directly before calling Q&A."""
    q = question.lower()
    pi = profile.personal_info
    if "first name" in q:
        return pi.full_name.split()[0]
    if "last name" in q:
        return pi.full_name.split()[-1]
    if "full name" in q or q == "name":
        return pi.full_name
    if "email" in q:
        return pi.email
    if "phone" in q or "mobile" in q:
        return pi.phone
    if "city" in q or "location" in q:
        return pi.city
    if "linkedin" in q and pi.linkedin:
        return pi.linkedin
    if "github" in q and pi.github:
        return pi.github
    if ("portfolio" in q or "website" in q) and pi.portfolio:
        return pi.portfolio
    return None


def _lookup_user_answer(question: str, user_answers: Optional[Dict[str, str]]) -> Optional[str]:
    """Find an explicit user-provided answer for a question label."""
    if not user_answers or not question:
        return None
    q_norm = re.sub(r"[\*\s]+", " ", question.strip().lower())
    for k, v in user_answers.items():
        k_norm = re.sub(r"[\*\s]+", " ", k.strip().lower())
        if k_norm == q_norm or (len(k_norm) > 6 and (k_norm in q_norm or q_norm in k_norm)):
            return str(v).strip()
    return None


def _normalize_numeric_answer(question: str, answer: str) -> str:
    """Round decimal experience years to whole integers when portals require integer counts."""
    q_low = question.lower()
    if ("how many years" in q_low or "years of" in q_low) and re.fullmatch(r"\d+\.\d+", answer.strip()):
        return str(int(round(float(answer.strip()))))
    return answer


def fill_visible_form_fields(
    container,
    profile: CandidateProfile,
    qa: ScreeningQAGenerator,
    resume_pdf_path: Optional[str] = None,
    user_answers: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    Fill empty (or user-overridden) inputs, textareas, selects, radio fieldsets, and PDF uploads.
    Returns a dict of {question: answer} filled.
    """
    qa_log: Dict[str, Any] = {}

    # 1. File upload (Resume PDF)
    if resume_pdf_path and Path(resume_pdf_path).is_file():
        file_inputs = container.locator("input[type='file']")
        for i in range(file_inputs.count()):
            try:
                inp = file_inputs.nth(i)
                inp.set_input_files(resume_pdf_path)
                qa_log["resume_uploaded"] = Path(resume_pdf_path).name
                BrowserManager.human_delay(0.5, 1.2)
            except Exception as e:
                logger.debug(f"File input {i} skipped: {e}")

    # 2. Text / Number / Tel / Email inputs & Textareas
    inputs = container.locator(
        "input[type='text']:visible, input[type='number']:visible, "
        "input[type='tel']:visible, input[type='email']:visible, textarea:visible"
    )
    for i in range(inputs.count()):
        el = inputs.nth(i)
        try:
            question = _extract_label_text(container, el)
            if not question or "search" in question.lower():
                continue

            override = _lookup_user_answer(question, user_answers)
            current_val = (el.input_value() or "").strip()
            if current_val and override is None:
                continue

            if override is not None:
                answer = override
            else:
                direct = _resolve_direct_profile_answer(question, profile)
                answer = direct if direct is not None else str(qa.answer_question(question))
                answer = _normalize_numeric_answer(question, answer)

            el.scroll_into_view_if_needed()
            BrowserManager.human_type(el, answer)
            qa_log[question] = answer
            BrowserManager.human_delay(0.3, 0.8)
        except Exception as e:
            logger.debug(f"Could not fill text input {i}: {e}")

    # 3. Native <select> dropdowns
    selects = container.locator("select:visible")
    for i in range(selects.count()):
        sel = selects.nth(i)
        try:
            question = _extract_label_text(container, sel) or "Select option"
            override = _lookup_user_answer(question, user_answers)
            current_val = (sel.input_value() or "").strip()
            if current_val and "select" not in current_val.lower() and override is None:
                continue

            opt_els = sel.locator("option")
            options = [
                opt_els.nth(j).inner_text().strip()
                for j in range(opt_els.count())
                if opt_els.nth(j).inner_text().strip() and "select" not in opt_els.nth(j).inner_text().lower()
            ]
            if not options:
                continue
            chosen = override if override is not None else str(qa.answer_question(question, field_type="select", options=options))
            matched_label = next((o for o in options if chosen.lower() in o.lower()), options[0])
            sel.scroll_into_view_if_needed()
            sel.select_option(label=matched_label)
            qa_log[question] = matched_label
            BrowserManager.human_delay(0.3, 0.8)
        except Exception as e:
            logger.debug(f"Could not fill select {i}: {e}")

    # 4. Radio button groups (<fieldset>)
    fieldsets = container.locator("fieldset")
    for i in range(fieldsets.count()):
        fs = fieldsets.nth(i)
        try:
            fs.scroll_into_view_if_needed()
            if not fs.is_visible():
                continue
            legend = fs.locator("legend")
            question = legend.first.inner_text().strip() if legend.count() else ""
            if not question:
                continue

            override = _lookup_user_answer(question, user_answers)
            checked = fs.locator("input[type='radio']:checked")
            if checked.count() > 0 and override is None:
                continue

            labels = fs.locator("label:visible")
            options = [labels.nth(j).inner_text().strip() for j in range(labels.count()) if labels.nth(j).inner_text().strip()]
            if not options:
                continue
            chosen = override if override is not None else str(qa.answer_question(question, field_type="radio", options=options))
            target_idx = next((j for j, opt in enumerate(options) if chosen.lower() in opt.lower()), 0)
            labels.nth(target_idx).click()
            qa_log[question] = options[target_idx]
            BrowserManager.human_delay(0.3, 0.8)
        except Exception as e:
            logger.debug(f"Could not fill fieldset {i}: {e}")

    return qa_log


def extract_unresolved_questions(container) -> List[Dict[str, Any]]:
    """
    Inspect the current form container for fields that are empty or showing validation errors
    so they can be sent to the user on Telegram for explicit answers.
    """
    questions: List[Dict[str, Any]] = []
    seen_labels = set()

    def _add_q(label: str, field_type: str, options: Optional[List[str]] = None, error: str = ""):
        clean = re.sub(r"\s+", " ", (label or "").replace("\n", " ")).strip()
        if not clean or "search" in clean.lower():
            return
        key = clean.lower()
        if key in seen_labels:
            return
        seen_labels.add(key)
        questions.append({
            "label": clean,
            "type": field_type,
            "options": options or [],
            "error": error.strip(),
        })

    # 1. Text / Number / Tel / Email / Textarea
    inputs = container.locator(
        "input[type='text']:visible, input[type='number']:visible, "
        "input[type='tel']:visible, input[type='email']:visible, textarea:visible"
    )
    for i in range(inputs.count()):
        el = inputs.nth(i)
        try:
            val = (el.input_value() or "").strip()
            has_err = el.evaluate(
                """e => {
                    const g = e.closest('.fb-dash-form-element, .jobs-easy-apply-form-element, div');
                    const err = g ? g.querySelector('.artdeco-inline-feedback--error, [role="alert"]') : null;
                    return err ? err.innerText : (e.getAttribute('aria-invalid') === 'true' ? 'Invalid input' : '');
                }"""
            )
            if not val or has_err:
                _add_q(_extract_label_text(container, el), "text", error=has_err or "")
        except Exception:
            pass

    # 2. Select dropdowns
    selects = container.locator("select:visible")
    for i in range(selects.count()):
        sel = selects.nth(i)
        try:
            val = (sel.input_value() or "").strip()
            if not val or "select" in val.lower():
                opt_els = sel.locator("option")
                opts = [
                    opt_els.nth(j).inner_text().strip()
                    for j in range(opt_els.count())
                    if opt_els.nth(j).inner_text().strip() and "select" not in opt_els.nth(j).inner_text().lower()
                ]
                _add_q(_extract_label_text(container, sel), "select", options=opts)
        except Exception:
            pass

    # 3. Radio fieldsets
    fieldsets = container.locator("fieldset")
    for i in range(fieldsets.count()):
        fs = fieldsets.nth(i)
        try:
            if not fs.is_visible():
                continue
            if fs.locator("input[type='radio']:checked").count() == 0:
                legend = fs.locator("legend")
                lbl = legend.first.inner_text().strip() if legend.count() else ""
                labels = fs.locator("label:visible")
                opts = [labels.nth(j).inner_text().strip() for j in range(labels.count()) if labels.nth(j).inner_text().strip()]
                _add_q(lbl, "radio", options=opts, error="Required selection")
        except Exception:
            pass

    return questions


def detect_human_gate(page) -> Optional[str]:
    """Detect login walls, OTP prompts, or CAPTCHAs without ever trying to bypass them."""
    url_lower = (page.url or "").lower()
    if any(k in url_lower for k in ["/login", "/authwall", "/checkpoint", "/challenge", "nlogin", "secure.indeed.com/auth"]):
        return "Login or security checkpoint required in browser."

    try:
        title_lower = (page.title() or "").lower()
        if any(t in title_lower for t in ["sign up | linkedin", "linkedin login", "sign in to linkedin", "sign in | indeed", "blocked - indeed", "security verification", "just a moment"]):
            return "Login or security/Cloudflare checkpoint required in browser."

        if "linkedin.com" in url_lower:
            if page.locator("button:has-text('Agree & Join'), input#session_key, input#username").count() > 0:
                return "LinkedIn login wall detected."
            if page.locator("#global-nav").count() == 0 and page.locator("a:has-text('Sign in'), button:has-text('Sign in')").count() > 0:
                return "LinkedIn session not signed in."

        body_text = (page.locator("body").inner_text(timeout=2000) or "").lower()
        for gate in [
            "verify you are human",
            "enter otp",
            "one time password",
            "security verification",
            "additional verification required",
            "troubleshooting cloudflare",
            "captcha",
        ]:
            if gate in body_text:
                return f"Human verification prompt detected ('{gate}')."
    except Exception:
        pass
    return None
