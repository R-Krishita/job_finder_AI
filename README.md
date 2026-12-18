# AI Job Finder, Auto-Applier & Interview Tracker

An intelligent job application orchestration engine that automates job discovery across **Naukri**, **Indeed**, and **LinkedIn**, evaluates candidate fit using an LLM matching agent, prepares tailored resumes and screening answers, submits applications with human-in-the-loop safeguards, tracks application statuses in a database, and continuously scans incoming emails to notify you whenever an interview is scheduled.

---

## 🌟 Key Features

1. **Multi-Platform Job Discovery**:
   - Automated ingestion from **Naukri.com**, **LinkedIn**, and **Indeed**.
   - Filters out blacklisted companies, mismatched experience levels, and incompatible locations.

2. **AI Fit Evaluator & Dynamic Resume Tailoring**:
   - Matches candidate profile (`config/profile.yaml`) against job descriptions.
   - Calculates fit score (0–100%) and highlights strengths and gaps.
   - Auto-generates tailored resumes highlighting matching competencies for each company.

3. **Autonomous & Semi-Autonomous Applier**:
   - **Semi-Autonomous (Recommended)**: Fills in application forms, uploads tailored resumes, answers screening questions, captures a screenshot, and pauses for user confirmation.
   - **Autonomous**: Automatically applies to roles exceeding the target fit threshold ($\ge 75\%$).
   - Built-in anti-detection: persistent Chrome profile sessions, randomized delays, and daily application limits.

4. **Automated Application Tracker**:
   - Persistent SQLite/PostgreSQL storage.
   - Tracks application lifecycle: `QUEUED` $\to$ `AWAITING_APPROVAL` $\to$ `SUBMITTED` $\to$ `INTERVIEW_SCHEDULED` $\to$ `OFFER` / `REJECTED`.

5. **Inbound Email Scanner & Interview Detection**:
   - Detects interview invitations, scheduling links (Google Meet, Zoom, MS Teams, Calendly), and coding assessments.
   - Real-time notifications dispatched via **Telegram Bot** and formatted terminal console alerts.

---

## 🚀 Quick Start Guide

### 1. Environment & Setup
The repository comes configured with a virtual environment:
```powershell
# Activate virtual environment
.\.venv\Scripts\Activate.ps1

# Install Playwright browser binaries (when ready for browser automation)
playwright install chromium
```

### 2. Configure Your Profile & Secrets
1. **Candidate Profile**: Edit `config/profile.yaml` with your experience, tech stack, target titles, notice period, compensation, and screening question answers.
2. **Environment Variables**: Copy `.env.example` to `.env` and fill in:
   ```ini
   LLM_MODEL=gemini/gemini-1.5-flash
   GEMINI_API_KEY=your_gemini_api_key
   TELEGRAM_BOT_TOKEN=your_bot_token
   TELEGRAM_CHAT_ID=your_chat_id
   APPLICATION_MODE=semi_autonomous
   DAILY_APPLICATION_LIMIT=20
   ```

---

## 🛠️ CLI Commands & Usage

All functions are unified under `main.py`:

```bash
# 1. Discover matching jobs across Naukri, LinkedIn, and Indeed
python main.py discover --limit 20

# 2. Evaluate discovered jobs with LLM and queue high matches
python main.py evaluate

# 3. Process queued applications (fills forms & prepares submission)
python main.py apply

# 4. Scan incoming emails for interview invitations and updates tracker
python main.py check-emails

# 5. Display the live tracker table and scheduled interviews
python main.py tracker
```

---

## 📁 Project Structure

```
job_finder_AI/
├── config/
│   ├── settings.py           # Application settings & environment configs
│   └── profile.yaml          # Master candidate profile and screening answers
├── src/
│   ├── models/               # SQLModel entities (Job, Application, Interview, Profile)
│   ├── database/             # SQLite engine & CRUD helpers
│   ├── discovery/            # Platform search adapters (Naukri, LinkedIn, Indeed)
│   ├── ai/                   # AI Evaluator, Screening Q&A, and Resume Tailor
│   ├── applier/              # Playwright browser manager & application orchestrator
│   ├── communications/       # Email monitor & interview intent classifier
│   └── notifications/        # Telegram & Console notification dispatcher
├── .env.example              # Configuration template
├── requirements.txt          # Project dependencies
├── main.py                   # Unified CLI entry point
└── job_tracker.db            # Persistent tracking database
```
