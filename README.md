# AI Job Finder, Auto-Applier, Cold Outreach & Interview Orchestrator

An end-to-end AI job search orchestrator that discovers matching roles across **LinkedIn**, **Naukri**, **Indeed**, **Google Jobs**, and **Glassdoor**, scores fit against your profile, automates Playwright applications with human-in-the-loop Telegram controls, drafts and sends personalized HR cold emails, monitors Gmail over IMAP for interview invites and bounces, syncs interviews via `.ics` Calendar invites, and delivers **1-week advance interview prep packets**.

---

## Key Features

1. **Multi-Platform Job Discovery (`discover`)**
   - Scrapes **LinkedIn**, **Naukri** (API + Playwright stealth fallback), **Indeed**, **Google Jobs**, and **Glassdoor** (`src/discovery/`).
   - Flexible location/title matching (`config/profile.yaml`) with automated filtering to exclude internships, faculty/teaching/mentor roles, IT infra/admin roles, and video creator roles.

2. **AI Fit Evaluator & Resume Tailoring (`evaluate`)**
   - Scores jobs against `config/profile.yaml` using LiteLLM (`Gemini` primary + resilient model discovery/fallback in `src/ai/llm_client.py`).
   - Resolves or generates tailored PDF resumes per company (`src/ai/resume_tailor.py`).

3. **Playwright Auto-Applier with Telegram Q&A (`apply`, `approve`, `answer`)**
   - Runs in `semi_autonomous` (pauses with screenshot + inline **Approve / Skip** Telegram buttons before final submission) or `autonomous` mode.
   - Uses a persistent Chrome profile (`browser_sessions/chrome_profile`) saved via `login` once (supports LinkedIn/Naukri OTP/2FA).
   - When an application form has unresolved custom questions, sends numbered questions to Telegram so you can reply right in chat and resume automatically.

4. **HR Contact Scraper & Cold Email Outreach (`outreach`, `send-outreach`, `edit-outreach`)**
   - Extracts HR emails/phones (`src/ai/contact_extractor.py`) and checks JD application pointers before drafting natural, non-spammy cold emails with your resume PDF attached (`src/ai/cold_email.py`).
   - Sends drafts to a dedicated Outreach Telegram bot (`OUTREACH_TELEGRAM_BOT_TOKEN`) with **Send Email**, **Edit Draft** (`subject:` / `body:` or AI tweak prompt), and **Skip** buttons.

5. **Gmail IMAP Inbox Monitor & Bounce Detection (`check-emails`)**
   - Scans Gmail read-only via `imap.gmail.com:993` using your Gmail App Password (`SMTP_EMAIL` + `SMTP_APP_PASSWORD`) — **no Google OAuth required**.
   - Classifies `INTERVIEW_INVITATION`, `ASSESSMENT`, and `REJECTION` emails (`src/communications/email_monitor.py`, `intent_parser.py`).
   - Automatically detects SMTP delivery bounces (`mailer-daemon`, `550 5.1.1`, `552 5.2.2 Quota exceeded`), marks outreach as `FAILED`, and notifies the Outreach bot.

6. **Google Calendar Sync (`.ics`) & 1-Week Picture-Perfect Prep (`add-interview`, `check-reminders`)**
   - Generates RFC 5545 `.ics` calendar invites (`-P7D`, `-P1D`, and `-PT1H` reminders), emails them to Gmail, and attaches them on Telegram (`src/communications/calendar_sync.py`).
   - Generates tailored prep packets (`src/ai/interview_prep.py`) covering company/JD topics, project talking points, likely questions, smart questions to ask, and checklists—sent **1 week before** scheduled interviews.
   - Interactive Telegram follow-up forms check in on applied companies and pending cold emails (`src/notifications/reminders.py`).

---

## Quick Start

### 1. Environment Setup
```powershell
# Activate virtual environment
.\.venv\Scripts\Activate.ps1

# Install dependencies & Playwright browser
pip install -r requirements.txt
playwright install chromium
```

### 2. Configure Profile & `.env`
1. **Candidate Profile:** Update `config/profile.yaml` with your personal details, priority locations, target roles, projects, experience, and screening answers.
2. **Environment Variables:** Copy `.env.example` to `.env` and set:
   - `GEMINI_API_KEY` (and optional `OPENAI_API_KEY`)
   - `TELEGRAM_BOT_TOKEN` & `TELEGRAM_CHAT_ID` (Jobs/Interviews bot)
   - `OUTREACH_TELEGRAM_BOT_TOKEN` & `OUTREACH_TELEGRAM_CHAT_ID` (Cold Email bot)
   - `STATUS_TELEGRAM_BOT_TOKEN` & `STATUS_TELEGRAM_CHAT_ID` (3rd bot for manual/Naukri status updates & status screenshots)
   - `SMTP_EMAIL` & `SMTP_APP_PASSWORD` (used for both outbound cold emails and inbound Gmail IMAP scanning)
   - Optional platform credentials (`LINKEDIN_*`, `NAUKRI_*`, `INDEED_*`)
   - `APPLICATION_MODE=semi_autonomous`

### 3. One-Time Platform Login
```powershell
.\.venv\Scripts\python.exe main.py login
```
Sign in manually (including 2FA/OTP); session cookies persist in `browser_sessions/chrome_profile`.

---

## Running the Orchestrator

### Master Command (`autopilot`)
Run the entire system from a single command (`discover -> evaluate -> apply -> outreach` on startup and periodically every 6 hours by default, plus continuous Gmail IMAP scanning, reminder forms, and both interactive Telegram bots):
```powershell
.\.venv\Scripts\python.exe main.py autopilot
```
Useful flags:
- `--no-hunt` — skip startup discovery/apply pass and start monitoring + Telegram bots immediately
- `--hunt-hours 0` — run startup hunt once, then keep monitoring
- `--limit 20 --batch 10` — customize discovery count and application batch size
- `--platform indeed` / `-p linkedin` — filter batches by specific portal(s)
- `--auto` — auto-submit without review pause

### Telegram Bot Commands
- `/start` or `/help` — show bot status and available commands
- `/next [portal] [N]` (or tap **Indeed / LinkedIn / Process Next Automated Batch**) — run the next batch of `QUEUED` applications (defaults to automated portals ordered by fit score, or filter e.g. `/next linkedin`, `/next indeed 5`)
- `/pending` — re-push active approval & cold-email drafts with fresh inline buttons
- `/tracker [portal]` — view applications ordered by fit score (or filter e.g. `/tracker linkedin`)
- `/hunt` — trigger a `discover -> evaluate -> apply -> outreach` cycle from Telegram
- `/status <text>` — update tracker status manually (or simply text/drop a Naukri screenshot in the 3rd Status bot)
- `/role <Company or ID | New Role>` — change the applied position title in the tracker DB (or text `role: Company | New Role` in `Job_Update`)
- `/sync_status` — attempt live sync from Naukri's `myapply/historypage` status page
- `/answer <id> 1=..., 2=...` — supply answers to paused screening questions

### Individual CLI Commands
```powershell
# Pipeline steps
.\.venv\Scripts\python.exe main.py discover --limit 50
.\.venv\Scripts\python.exe main.py evaluate
.\.venv\Scripts\python.exe main.py apply --batch 5 --platform indeed
.\.venv\Scripts\python.exe main.py outreach

# Cold outreach management
.\.venv\Scripts\python.exe main.py show-outreach 1
.\.venv\Scripts\python.exe main.py edit-outreach 1 --instruction "Make it shorter"
.\.venv\Scripts\python.exe main.py send-outreach 1
.\.venv\Scripts\python.exe main.py skip-outreach 1

# Application & interview tracking
.\.venv\Scripts\python.exe main.py tracker
.\.venv\Scripts\python.exe main.py tracker --platform linkedin
.\.venv\Scripts\python.exe main.py update-status 1 SUBMITTED --notes "Submitted manually"
.\.venv\Scripts\python.exe main.py update-role "Sciative Solutions" "Jr. Software Developer"
.\.venv\Scripts\python.exe main.py add-interview "Company" "2026-12-29 15:00" --role "ML Engineer" --link "https://meet.google.com/..."
.\.venv\Scripts\python.exe main.py check-emails --days 7
.\.venv\Scripts\python.exe main.py check-reminders
.\.venv\Scripts\python.exe main.py sync-naukri-status
.\.venv\Scripts\python.exe main.py telegram-bot
```

---

## Project Structure

```text
job_finder_AI/
├── config/
│   ├── settings.py               # Pydantic env settings & reminder/IMAP intervals
│   └── profile.yaml              # Candidate profile, preferences & screening answers
├── src/
│   ├── models/                   # SQLModel tables: Job, Application, Interview, ColdOutreach, Profile
│   ├── database/                 # SQLite engine, safe column migrations & CRUD helpers
│   ├── discovery/                # LinkedIn, Naukri (API + Playwright), Indeed & multi-platform engine
│   ├── ai/                       # LLM router, matcher, resume tailor, screening Q&A, cold email & interview prep
│   ├── applier/                  # Stealth Chrome manager, form helper & LinkedIn/Naukri/Indeed orchestrator
│   ├── communications/           # Gmail IMAP monitor, intent parser, SMTP sender & .ics calendar sync
│   └── notifications/            # Dual Telegram dispatcher, interactive forms & reminder service
├── .env.example                  # Configuration template
├── requirements.txt              # Python dependencies
└── main.py                       # Unified Typer CLI & Telegram/autopilot entrypoint
```
