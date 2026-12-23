from typing import Generator, Optional, List
from sqlmodel import SQLModel, Session, create_engine, select
from config.settings import settings
from src.models import Job, Application, Interview, ApplicationStatus

# SQLite connect_args for multithreading / concurrency
engine = create_engine(
    settings.DATABASE_URL,
    connect_args={"check_same_thread": False} if "sqlite" in settings.DATABASE_URL else {},
    echo=False
)


def _ensure_sqlite_columns() -> None:
    """Safely add newly introduced columns to existing SQLite tables without data loss."""
    if "sqlite" not in settings.DATABASE_URL:
        return
    migrations = [
        ("interview", "prep_brief", "TEXT"),
        ("interview", "prep_reminder_sent", "BOOLEAN DEFAULT 0"),
        ("application", "last_reminded_at", "DATETIME"),
        ("coldoutreach", "last_reminded_at", "DATETIME"),
        ("coldoutreach", "cover_letter_text", "TEXT"),
        ("coldoutreach", "cover_letter_path", "TEXT"),
    ]
    with engine.begin() as conn:
        for table, col, col_type in migrations:
            rows = conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
            existing = {r[1] for r in rows}
            if existing and col not in existing:
                conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")


def init_db() -> None:
    """Create all database tables if they do not exist and apply safe column additions."""
    SQLModel.metadata.create_all(engine)
    _ensure_sqlite_columns()


def get_session() -> Generator[Session, None, None]:
    """Yield a database session context."""
    with Session(engine) as session:
        yield session


# Database Helper / CRUD Functions
def upsert_job(session: Session, job: Job) -> Job:
    """Insert or update a job record based on external_job_id."""
    statement = select(Job).where(Job.external_job_id == job.external_job_id)
    existing = session.exec(statement).first()
    if existing:
        for key, value in job.model_dump(exclude_unset=True).items():
            if key != "id":
                setattr(existing, key, value)
        session.add(existing)
        session.commit()
        session.refresh(existing)
        return existing
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def get_job_by_external_id(session: Session, external_id: str) -> Optional[Job]:
    statement = select(Job).where(Job.external_job_id == external_id)
    return session.exec(statement).first()


def create_application(session: Session, application: Application) -> Application:
    session.add(application)
    session.commit()
    session.refresh(application)
    return application


def get_application_by_job_id(session: Session, job_id: int) -> Optional[Application]:
    statement = select(Application).where(Application.job_id == job_id)
    return session.exec(statement).first()


def get_pending_applications(session: Session, limit: int = 20) -> List[Application]:
    statement = (
        select(Application)
        .where(Application.status.in_([ApplicationStatus.QUEUED, ApplicationStatus.AWAITING_APPROVAL]))
        .order_by(Application.fit_score.desc(), Application.id.asc())
        .limit(limit)
    )
    return list(session.exec(statement).all())


def record_interview(session: Session, interview: Interview) -> Interview:
    session.add(interview)
    session.commit()
    session.refresh(interview)
    return interview
