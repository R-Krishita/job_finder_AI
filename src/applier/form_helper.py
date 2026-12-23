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
    fill_errors: Dict[str, str] = {}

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
        question = f"Text field #{i + 1}"
        try:
            question = _extract_label_text(container, el) or question
            if not question or "search" in question.lower():
                continue

            override = _lookup_user_answer(question, user_answers)
            current_val = (el.input_value() or "").strip()
            if current_val and override is None:
                continue

            if override is not None:
                answer = str(override).strip()
            else:
                direct = _resolve_direct_profile_answer(question, profile)
                answer = direct if direct is not None else str(qa.answer_question(question))
                answer = _normalize_numeric_answer(question, answer)

            el.scroll_into_view_if_needed()
            BrowserManager.human_type(el, answer)
            qa_log[question] = answer
            BrowserManager.human_delay(0.3, 0.8)
        except Exception as e:
            err_msg = str(e).splitlines()[0][:180]
            logger.warning(f"Could not fill text input '{question}': {err_msg}")
            fill_errors[question] = err_msg

    # 3. Native <select> dropdowns
    selects = container.locator("select:visible")
    for i in range(selects.count()):
        sel = selects.nth(i)
        question = "Select option"
        try:
            question = _extract_label_text(container, sel) or question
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
            chosen = str(override).strip() if override is not None else str(qa.answer_question(question, field_type="select", options=options))
            matched_label = next((o for o in options if chosen.lower() in o.lower()), None)
            if not matched_label:
                if override is not None:
                    raise ValueError(f"Answer '{chosen}' did not match options: {', '.join(options[:6])}")
                matched_label = options[0]
            sel.scroll_into_view_if_needed()
            sel.select_option(label=matched_label)
            qa_log[question] = matched_label
            BrowserManager.human_delay(0.3, 0.8)
        except Exception as e:
            err_msg = str(e).splitlines()[0][:180]
            logger.warning(f"Could not fill select '{question}': {err_msg}")
            fill_errors[question] = err_msg

    # 4. Radio button groups (<fieldset>)
    fieldsets = container.locator("fieldset")
    for i in range(fieldsets.count()):
        fs = fieldsets.nth(i)
        question = f"Radio group #{i + 1}"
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
            chosen = str(override).strip() if override is not None else str(qa.answer_question(question, field_type="radio", options=options))
            target_idx = next((j for j, opt in enumerate(options) if chosen.lower() in opt.lower()), None)
            if target_idx is None:
                if override is not None:
                    raise ValueError(f"Answer '{chosen}' did not match options: {', '.join(options[:6])}")
                target_idx = 0
            labels.nth(target_idx).click()
            qa_log[question] = options[target_idx]
            BrowserManager.human_delay(0.3, 0.8)
        except Exception as e:
            err_msg = str(e).splitlines()[0][:180]
            logger.warning(f"Could not fill fieldset '{question}': {err_msg}")
            fill_errors[question] = err_msg

    if fill_errors:
        qa_log["__errors__"] = fill_errors
    return qa_log


def _extract_field_error(el) -> str:
    """Read portal validation message, ARIA invalid status, or HTML5 constraint error on a form control."""
    try:
        err = el.evaluate(
            """e => {
                const g = e.closest('.fb-dash-form-element, .jobs-easy-apply-form-element, fieldset, [class*="form-element"], div');
                const sel = [
                    '.artdeco-inline-feedback--error',
                    '.artdeco-inline-feedback__message',
                    '.fb-dash-form-element__error-message',
                    '[data-test-form-element-error]',
                    '.invalid-feedback',
                    '.error-message',
                    '.icl-Alert--error',
                    '[role="alert"]'
                ].join(', ');
                const errNode = g ? g.querySelector(sel) : null;
                if (errNode && errNode.innerText && errNode.innerText.trim()) {
                    return errNode.innerText.trim();
                }
                if (typeof e.validationMessage === 'string' && e.validationMessage.trim()) {
                    return e.validationMessage.trim();
                }
                if (e.getAttribute && e.getAttribute('aria-invalid') === 'true') {
                    return 'Invalid input value';
                }
                return '';
            }"""
        )
        return re.sub(r"\s+", " ", (err or "")).strip()[:220]
    except Exception:
        return ""


def extract_form_errors(container) -> List[str]:
    """Collect visible error alerts/banners inside the current form container."""
    try:
        raw = container.evaluate(
            """root => {
                const sel = [
                    '.artdeco-inline-feedback--error',
                    '.artdeco-inline-feedback__message',
                    '.fb-dash-form-element__error-message',
                    '[data-test-form-element-error]',
                    '.icl-Alert--error',
                    '.ia-ErrorBanner',
                    '[role="alert"]'
                ].join(', ');
                const out = [];
                for (const node of root.querySelectorAll(sel)) {
                    const txt = (node.innerText || '').replace(/\\s+/g, ' ').trim();
                    if (txt && !out.includes(txt)) out.push(txt.slice(0, 220));
                }
                return out.slice(0, 5);
            }"""
        )
        return [str(x).strip() for x in (raw or []) if str(x).strip()]
    except Exception:
        return []


def merge_step_qa(qa_log: Dict[str, Any], step_qa: Dict[str, Any]) -> None:
    """Merge step-level filled Q&A pairs and preserve accumulated __errors__ across steps."""
    if not step_qa:
        return
    step_copy = dict(step_qa)
    step_errors = step_copy.pop("__errors__", None)
    if isinstance(step_errors, dict) and step_errors:
        qa_log.setdefault("__errors__", {}).update(step_errors)
    qa_log.update(step_copy)


def collect_unresolved_questions(container, qa_log: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Combine DOM unresolved/errored fields with runtime fill errors recorded during Q&A."""
    questions = extract_unresolved_questions(container)
    fill_errors = qa_log.get("__errors__") if isinstance(qa_log.get("__errors__"), dict) else {}
    by_label = {q["label"].strip().lower(): q for q in questions}
    for q_label, err_msg in fill_errors.items():
        key = q_label.strip().lower()
        if key in by_label:
            if not by_label[key].get("error"):
                by_label[key]["error"] = err_msg
        else:
            questions.append({
                "label": q_label,
                "type": "text",
                "options": [],
                "error": err_msg,
            })
    return questions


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
            has_err = _extract_field_error(el)
            if not val or has_err:
                _add_q(_extract_label_text(container, el), "text", error=has_err)
        except Exception:
            pass

    # 2. Select dropdowns
    selects = container.locator("select:visible")
    for i in range(selects.count()):
        sel = selects.nth(i)
        try:
            val = (sel.input_value() or "").strip()
            has_err = _extract_field_error(sel)
            if not val or "select" in val.lower() or has_err:
                opt_els = sel.locator("option")
                opts = [
                    opt_els.nth(j).inner_text().strip()
                    for j in range(opt_els.count())
                    if opt_els.nth(j).inner_text().strip() and "select" not in opt_els.nth(j).inner_text().lower()
                ]
                _add_q(_extract_label_text(container, sel), "select", options=opts, error=has_err)
        except Exception:
            pass

    # 3. Radio fieldsets
    fieldsets = container.locator("fieldset")
    for i in range(fieldsets.count()):
        fs = fieldsets.nth(i)
        try:
            if not fs.is_visible():
                continue
            has_err = _extract_field_error(fs)
            if fs.locator("input[type='radio']:checked").count() == 0 or has_err:
                legend = fs.locator("legend")
                lbl = legend.first.inner_text().strip() if legend.count() else ""
                labels = fs.locator("label:visible")
                opts = [labels.nth(j).inner_text().strip() for j in range(labels.count()) if labels.nth(j).inner_text().strip()]
                _add_q(lbl, "radio", options=opts, error=has_err or "Required selection")
        except Exception:
            pass

    return questions


def form_step_signature(container) -> str:
    """Build a reliable signature of the active form step (fields, headings, buttons) ignoring fixed page navbars."""
    try:
        return str(
            container.evaluate(
                """root => {
                    const target = (root && root.nodeType) ? root : document.body;
                    if (!target) return '';
                    const vis = el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
                    const fields = Array.from(target.querySelectorAll('input, select, textarea'))
                        .filter(vis)
                        .map(el => `${el.tagName}:${el.type || ''}:${el.id || ''}:${el.name || ''}`)
                        .slice(0, 20);
                    const headings = Array.from(target.querySelectorAll('h2, h3, legend, label'))
                        .filter(vis)
                        .map(el => (el.innerText || '').trim().slice(0, 50))
                        .filter(Boolean)
                        .slice(0, 15);
                    const btns = Array.from(target.querySelectorAll('button'))
                        .filter(vis)
                        .map(b => (b.innerText || '').trim())
                        .filter(t => /next|review|continue|submit|apply|back/i.test(t))
                        .slice(0, 6);
                    return JSON.stringify([fields, headings, btns]);
                }"""
            )
            or ""
        )
    except Exception:
        try:
            return (container.inner_text(timeout=1500) or "")[-400:]
        except Exception:
            return ""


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
