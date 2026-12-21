import re
from dataclasses import dataclass
from typing import List, Optional

EMAIL_REGEX = re.compile(r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b")
PHONE_REGEX = re.compile(r"(?:\+?91[\s\-]?)?[6-9]\d{4}[\s\-]?\d{5}\b")
NAME_HINT_REGEX = re.compile(
    r"(?i:\b(?:contact|reach out to|attn|attention|hr|recruiter))\s*[:\-]\s*([A-Z][a-z]{1,20}(?:\s+[A-Z][a-z]{1,20})?)",
)

IGNORED_EMAIL_PREFIXES = (
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "support",
    "abuse",
    "privacy",
    "legal",
    "unsubscribe",
    "notifications",
    "mailer-daemon",
)
IGNORED_EMAIL_DOMAINS = (
    "example.com",
    "sentry.io",
    "indeed.com",
    "linkedin.com",
    "naukri.com",
    "w3.org",
    "schema.org",
)


@dataclass
class ExtractedContact:
    emails: List[str]
    phones: List[str]
    contact_name: Optional[str] = None

    @property
    def primary_email(self) -> Optional[str]:
        return self.emails[0] if self.emails else None

    @property
    def primary_phone(self) -> Optional[str]:
        return self.phones[0] if self.phones else None


def extract_contacts_from_text(
    text: str,
    exclude_emails: Optional[set[str]] = None,
    exclude_phones: Optional[set[str]] = None,
) -> ExtractedContact:
    """Extract valid HR/recruiter emails, phone numbers, and contact names from job text."""
    if not text:
        return ExtractedContact(emails=[], phones=[])

    excluded_e = {e.strip().lower() for e in (exclude_emails or set()) if e}
    excluded_p = {re.sub(r"\D", "", p)[-10:] for p in (exclude_phones or set()) if p}

    raw_emails = EMAIL_REGEX.findall(text)
    valid_emails: List[str] = []
    seen_emails = set()

    for email in raw_emails:
        e_lower = email.lower()
        if e_lower in excluded_e:
            continue
        local, _, domain = e_lower.partition("@")
        if any(local.startswith(p) for p in IGNORED_EMAIL_PREFIXES):
            continue
        if any(d in domain for d in IGNORED_EMAIL_DOMAINS):
            continue
        if e_lower not in seen_emails:
            seen_emails.add(e_lower)
            valid_emails.append(email)

    # Prioritize HR / career / hiring / talent emails first
    priority_keywords = ("hr", "talent", "recruit", "career", "hiring", "jobs", "people")
    valid_emails.sort(
        key=lambda e: (0 if any(k in e.lower() for k in priority_keywords) else 1, e.lower())
    )

    raw_phones = PHONE_REGEX.findall(text)
    phones: List[str] = []
    for p in raw_phones:
        digits10 = re.sub(r"\D", "", p)[-10:]
        if digits10 in excluded_p:
            continue
        cleaned = re.sub(r"\s+", " ", p.strip())
        if cleaned not in phones:
            phones.append(cleaned)

    name_match = NAME_HINT_REGEX.search(text)
    contact_name = name_match.group(1).strip() if name_match else None

    return ExtractedContact(emails=valid_emails, phones=phones, contact_name=contact_name)
