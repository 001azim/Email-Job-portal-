"""SQLite persistence layer for jobs, outbox notifications, and company health."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from src.models import CompanyHealth, JobPosting, NotificationStatus

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    canonical_key TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    company_name TEXT NOT NULL,
    external_job_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    work_mode TEXT NOT NULL DEFAULT '',
    employment_type TEXT NOT NULL DEFAULT '',
    experience_min REAL,
    experience_max REAL,
    salary_min REAL,
    salary_max REAL,
    currency TEXT NOT NULL DEFAULT 'INR',
    skills_json TEXT NOT NULL DEFAULT '[]',
    job_url TEXT NOT NULL DEFAULT '',
    apply_url TEXT NOT NULL DEFAULT '',
    career_url TEXT NOT NULL DEFAULT '',
    source_platform TEXT NOT NULL DEFAULT '',
    posted_at TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    match_score INTEGER NOT NULL DEFAULT 0,
    match_reasons_json TEXT NOT NULL DEFAULT '[]',
    match_classification TEXT NOT NULL DEFAULT 'Excluded',
    notification_status TEXT NOT NULL DEFAULT 'Pending',
    is_active INTEGER NOT NULL DEFAULT 1,
    content_hash TEXT NOT NULL DEFAULT '',
    repost_count INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_jobs_company ON jobs(company_id);
CREATE INDEX IF NOT EXISTS idx_jobs_active_score ON jobs(is_active, match_score);
CREATE INDEX IF NOT EXISTS idx_jobs_notif_status ON jobs(notification_status);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_key TEXT NOT NULL,
    company_id TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    smtp_response TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    sent_at TEXT,
    FOREIGN KEY (canonical_key) REFERENCES jobs(canonical_key) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_notifications_status ON notifications(status);

CREATE TABLE IF NOT EXISTS company_health (
    company_id TEXT PRIMARY KEY,
    company_name TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT '',
    last_attempted_scan TEXT,
    last_successful_scan TEXT,
    last_failed_scan TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    http_response_status INTEGER,
    extraction_status TEXT NOT NULL,
    jobs_extracted INTEGER NOT NULL DEFAULT 0,
    matching_jobs INTEGER NOT NULL DEFAULT 0,
    avg_response_time_ms REAL NOT NULL DEFAULT 0.0,
    next_scheduled_scan TEXT,
    etag TEXT,
    last_modified TEXT,
    last_error TEXT,
    previous_jobs_extracted INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS scan_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    companies_scanned INTEGER NOT NULL DEFAULT 0,
    companies_failed INTEGER NOT NULL DEFAULT 0,
    jobs_discovered INTEGER NOT NULL DEFAULT 0,
    new_matches INTEGER NOT NULL DEFAULT 0,
    emails_sent INTEGER NOT NULL DEFAULT 0,
    email_failures INTEGER NOT NULL DEFAULT 0,
    is_baseline INTEGER NOT NULL DEFAULT 0
);
"""

TERMINAL_NOTIFIED_STATUSES = (
    NotificationStatus.SENT.value,
    NotificationStatus.SKIPPED_BASELINE.value,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    """Thread-safe / atomic SQLite state store."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connection(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None if immediate else "")
        conn.row_factory = sqlite3.Row
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connection() as conn:
            conn.executescript(SCHEMA_SQL)
            # Deduplicate any legacy duplicate Sent/Sending/Pending rows before creating unique partial index
            conn.execute(
                """
                DELETE FROM notifications
                WHERE id NOT IN (
                    SELECT MIN(id) FROM notifications GROUP BY canonical_key
                )
                AND canonical_key IN (
                    SELECT canonical_key FROM notifications WHERE status IN ('Sent', 'Sending', 'Pending')
                )
                """
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_unique_active_or_sent
                ON notifications(canonical_key)
                WHERE status IN ('Pending', 'Sending', 'Sent')
                """
            )

    def checkpoint(self) -> Tuple[bool, str]:
        """Flush WAL frames into the main database file and verify completion."""
        with self.connection() as conn:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if row is None:
                return False, "PRAGMA wal_checkpoint returned no result"
            busy, log_frames, checkpointed = row[0], row[1], row[2]
            if busy != 0:
                return False, f"WAL checkpoint busy={busy}, log={log_frames}, checkpointed={checkpointed}"
            return True, f"WAL checkpointed (busy={busy}, log={log_frames}, checkpointed={checkpointed})"

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self.connection() as conn:
            row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def is_baseline_completed(self) -> bool:
        return self.get_meta("baseline_completed", "false") == "true"

    def mark_baseline_completed(self) -> None:
        self.set_meta("baseline_completed", "true")
        self.set_meta("baseline_completed_at", utc_now_iso())

    def get_job(self, canonical_key: str) -> Optional[JobPosting]:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE canonical_key = ?", (canonical_key,)).fetchone()
            return self._row_to_job(row) if row else None

    def get_jobs_by_company(self, company_id: str) -> List[JobPosting]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE company_id = ?", (company_id,)).fetchall()
            return [self._row_to_job(r) for r in rows]

    def get_all_jobs(self, active_only: bool = False, min_score: int = 0) -> List[JobPosting]:
        query = "SELECT * FROM jobs WHERE match_score >= ?"
        params: List[Any] = [min_score]
        if active_only:
            query += " AND is_active = 1"
        query += " ORDER BY match_score DESC, first_seen_at DESC"
        with self.connection() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._row_to_job(r) for r in rows]

    def has_been_notified(self, canonical_key: str) -> bool:
        """Return True if the job was already Sent, Skipped (baseline), or has a Sent outbox row."""
        with self.connection() as conn:
            job_row = conn.execute(
                "SELECT notification_status FROM jobs WHERE canonical_key = ?",
                (canonical_key,),
            ).fetchone()
            if job_row and job_row["notification_status"] in TERMINAL_NOTIFIED_STATUSES:
                return True
            notif_row = conn.execute(
                "SELECT 1 FROM notifications WHERE canonical_key = ? AND status = ? LIMIT 1",
                (canonical_key, NotificationStatus.SENT.value),
            ).fetchone()
            return notif_row is not None

    def recover_stale_sending(self, stale_minutes: int = 30) -> int:
        """Recover interrupted 'Sending' records older than stale_minutes back to 'Failed'."""
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=stale_minutes)).isoformat()
        now = utc_now_iso()
        with self.connection(immediate=True) as conn:
            rows = conn.execute(
                "SELECT id, canonical_key FROM notifications WHERE status = ? AND updated_at < ?",
                (NotificationStatus.SENDING.value, cutoff),
            ).fetchall()
            if not rows:
                return 0
            keys = [r["canonical_key"] for r in rows]
            ids = [r["id"] for r in rows]
            id_ph = ",".join("?" for _ in ids)
            key_ph = ",".join("?" for _ in keys)
            conn.execute(
                f"UPDATE notifications SET status = ?, last_error = ?, updated_at = ? WHERE id IN ({id_ph})",
                [NotificationStatus.FAILED.value, "Recovered stale Sending state after interrupted run", now, *ids],
            )
            conn.execute(
                f"UPDATE jobs SET notification_status = ? WHERE canonical_key IN ({key_ph}) AND notification_status = ?",
                [NotificationStatus.FAILED.value, *keys, NotificationStatus.SENDING.value],
            )
            return len(rows)

    def claim_notification(self, canonical_key: str, company_id: str, stale_minutes: int = 30) -> bool:
        """Atomically claim a job for immediate email delivery. Returns False if already sent or in-flight."""
        self.recover_stale_sending(stale_minutes=stale_minutes)
        now = utc_now_iso()
        with self.connection(immediate=True) as conn:
            job_row = conn.execute(
                "SELECT notification_status FROM jobs WHERE canonical_key = ?",
                (canonical_key,),
            ).fetchone()
            if job_row and job_row["notification_status"] in TERMINAL_NOTIFIED_STATUSES:
                return False

            existing = conn.execute(
                "SELECT id, status FROM notifications WHERE canonical_key = ? ORDER BY id DESC LIMIT 1",
                (canonical_key,),
            ).fetchone()
            if existing:
                if existing["status"] in (NotificationStatus.SENT.value, NotificationStatus.SENDING.value):
                    return False
                conn.execute(
                    """
                    UPDATE notifications
                    SET status = ?, attempts = attempts + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (NotificationStatus.SENDING.value, now, existing["id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO notifications (canonical_key, company_id, status, attempts, created_at, updated_at)
                    VALUES (?, ?, ?, 1, ?, ?)
                    """,
                    (canonical_key, company_id, NotificationStatus.SENDING.value, now, now),
                )

            conn.execute(
                "UPDATE jobs SET notification_status = ? WHERE canonical_key = ?",
                (NotificationStatus.SENDING.value, canonical_key),
            )
            return True

    def upsert_job(self, job: JobPosting, increment_repost: bool = False) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    canonical_key, company_id, company_name, external_job_id, title,
                    description, location, work_mode, employment_type,
                    experience_min, experience_max, salary_min, salary_max, currency,
                    skills_json, job_url, apply_url, career_url, source_platform,
                    posted_at, first_seen_at, last_seen_at, match_score,
                    match_reasons_json, match_classification, notification_status,
                    is_active, content_hash, repost_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(canonical_key) DO UPDATE SET
                    title = excluded.title,
                    description = excluded.description,
                    location = excluded.location,
                    work_mode = excluded.work_mode,
                    employment_type = excluded.employment_type,
                    experience_min = excluded.experience_min,
                    experience_max = excluded.experience_max,
                    salary_min = excluded.salary_min,
                    salary_max = excluded.salary_max,
                    skills_json = excluded.skills_json,
                    job_url = excluded.job_url,
                    apply_url = excluded.apply_url,
                    posted_at = COALESCE(excluded.posted_at, jobs.posted_at),
                    last_seen_at = excluded.last_seen_at,
                    match_score = excluded.match_score,
                    match_reasons_json = excluded.match_reasons_json,
                    match_classification = excluded.match_classification,
                    notification_status = CASE
                        WHEN jobs.notification_status IN ('Sent', 'Skipped (baseline)', 'Sending')
                        THEN jobs.notification_status
                        ELSE excluded.notification_status
                    END,
                    is_active = excluded.is_active,
                    content_hash = excluded.content_hash,
                    repost_count = CASE WHEN ? THEN jobs.repost_count + 1 ELSE jobs.repost_count END
                """,
                (
                    job.canonical_key,
                    job.company_id,
                    job.company_name,
                    job.external_job_id,
                    job.title,
                    job.description,
                    job.location,
                    job.work_mode,
                    job.employment_type,
                    job.experience_min,
                    job.experience_max,
                    job.salary_min,
                    job.salary_max,
                    job.currency,
                    json.dumps(job.skills),
                    job.job_url,
                    job.apply_url,
                    job.career_url,
                    job.source_platform,
                    job.posted_at,
                    job.first_seen_at,
                    job.last_seen_at,
                    job.match_score,
                    json.dumps(job.match_reasons),
                    job.match_classification,
                    job.notification_status,
                    1 if job.is_active else 0,
                    job.content_hash,
                    0,
                    1 if increment_repost else 0,
                ),
            )

    def mark_missing_jobs_inactive(self, company_id: str, active_keys: set[str]) -> int:
        """Mark previously active jobs from a successful scan as inactive if absent."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT canonical_key FROM jobs WHERE company_id = ? AND is_active = 1",
                (company_id,),
            ).fetchall()
            to_deactivate = [r["canonical_key"] for r in rows if r["canonical_key"] not in active_keys]
            if not to_deactivate:
                return 0
            placeholders = ",".join("?" for _ in to_deactivate)
            conn.execute(
                f"UPDATE jobs SET is_active = 0 WHERE canonical_key IN ({placeholders})",
                to_deactivate,
            )
            return len(to_deactivate)

    def enqueue_notification(self, canonical_key: str, company_id: str, status: str = NotificationStatus.PENDING.value) -> int:
        now = utc_now_iso()
        with self.connection() as conn:
            existing = conn.execute(
                "SELECT id FROM notifications WHERE canonical_key = ? AND status IN (?, ?, ?, ?)",
                (
                    canonical_key,
                    NotificationStatus.PENDING.value,
                    NotificationStatus.FAILED.value,
                    NotificationStatus.SENDING.value,
                    NotificationStatus.SENT.value,
                ),
            ).fetchone()
            if existing:
                return existing["id"]
            cur = conn.execute(
                """
                INSERT INTO notifications (canonical_key, company_id, status, attempts, created_at, updated_at)
                VALUES (?, ?, ?, 0, ?, ?)
                """,
                (canonical_key, company_id, status, now, now),
            )
            return int(cur.lastrowid)

    def update_notification_status(
        self,
        canonical_key: str,
        status: str,
        error: Optional[str] = None,
        smtp_response: Optional[str] = None,
        increment_attempts: bool = False,
    ) -> None:
        now = utc_now_iso()
        sent_at = now if status == NotificationStatus.SENT.value else None
        with self.connection() as conn:
            conn.execute(
                "UPDATE jobs SET notification_status = ? WHERE canonical_key = ?",
                (status, canonical_key),
            )
            conn.execute(
                """
                UPDATE notifications
                SET status = ?,
                    last_error = COALESCE(?, last_error),
                    smtp_response = COALESCE(?, smtp_response),
                    attempts = CASE WHEN ? THEN attempts + 1 ELSE attempts END,
                    updated_at = ?,
                    sent_at = COALESCE(?, sent_at)
                WHERE id = (
                    SELECT id FROM notifications WHERE canonical_key = ? ORDER BY id DESC LIMIT 1
                )
                """,
                (status, error, smtp_response, 1 if increment_attempts else 0, now, sent_at, canonical_key),
            )

    def get_pending_or_failed_notifications(self, include_uncertain: bool = False, stale_minutes: int = 30) -> List[JobPosting]:
        self.recover_stale_sending(stale_minutes=stale_minutes)
        statuses = [NotificationStatus.PENDING.value, NotificationStatus.FAILED.value]
        if include_uncertain:
            statuses.append(NotificationStatus.DELIVERY_UNCERTAIN.value)
        placeholders = ",".join("?" for _ in statuses)
        with self.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT j.* FROM jobs j
                WHERE j.notification_status IN ({placeholders})
                  AND NOT EXISTS (
                      SELECT 1 FROM notifications n
                      WHERE n.canonical_key = j.canonical_key AND n.status = ?
                  )
                ORDER BY j.match_score DESC, j.first_seen_at ASC
                """,
                [*statuses, NotificationStatus.SENT.value],
            ).fetchall()
            return [self._row_to_job(r) for r in rows]

    def upsert_company_health(self, health: CompanyHealth) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO company_health (
                    company_id, company_name, platform, last_attempted_scan,
                    last_successful_scan, last_failed_scan, consecutive_failures,
                    http_response_status, extraction_status, jobs_extracted,
                    matching_jobs, avg_response_time_ms, next_scheduled_scan,
                    etag, last_modified, last_error, previous_jobs_extracted
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(company_id) DO UPDATE SET
                    company_name = excluded.company_name,
                    platform = excluded.platform,
                    last_attempted_scan = excluded.last_attempted_scan,
                    last_successful_scan = COALESCE(excluded.last_successful_scan, company_health.last_successful_scan),
                    last_failed_scan = COALESCE(excluded.last_failed_scan, company_health.last_failed_scan),
                    consecutive_failures = excluded.consecutive_failures,
                    http_response_status = excluded.http_response_status,
                    extraction_status = excluded.extraction_status,
                    jobs_extracted = excluded.jobs_extracted,
                    matching_jobs = excluded.matching_jobs,
                    avg_response_time_ms = excluded.avg_response_time_ms,
                    next_scheduled_scan = excluded.next_scheduled_scan,
                    etag = COALESCE(excluded.etag, company_health.etag),
                    last_modified = COALESCE(excluded.last_modified, company_health.last_modified),
                    last_error = excluded.last_error,
                    previous_jobs_extracted = excluded.previous_jobs_extracted
                """,
                (
                    health.company_id,
                    health.company_name,
                    health.platform,
                    health.last_attempted_scan,
                    health.last_successful_scan,
                    health.last_failed_scan,
                    health.consecutive_failures,
                    health.http_response_status,
                    health.extraction_status,
                    health.jobs_extracted,
                    health.matching_jobs,
                    health.avg_response_time_ms,
                    health.next_scheduled_scan,
                    health.etag,
                    health.last_modified,
                    health.last_error,
                    health.previous_jobs_extracted,
                ),
            )

    def get_company_health(self, company_id: str) -> Optional[CompanyHealth]:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM company_health WHERE company_id = ?", (company_id,)).fetchone()
            return CompanyHealth(**dict(row)) if row else None

    def get_all_company_health(self) -> List[CompanyHealth]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM company_health ORDER BY company_name ASC").fetchall()
            return [CompanyHealth(**dict(r)) for r in rows]

    def record_scan_run(
        self,
        started_at: str,
        finished_at: str,
        companies_scanned: int,
        companies_failed: int,
        jobs_discovered: int,
        new_matches: int,
        emails_sent: int,
        email_failures: int,
        is_baseline: bool,
    ) -> int:
        with self.connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO scan_runs (
                    started_at, finished_at, companies_scanned, companies_failed,
                    jobs_discovered, new_matches, emails_sent, email_failures, is_baseline
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    started_at,
                    finished_at,
                    companies_scanned,
                    companies_failed,
                    jobs_discovered,
                    new_matches,
                    emails_sent,
                    email_failures,
                    1 if is_baseline else 0,
                ),
            )
            return int(cur.lastrowid)

    def get_notification_stats(self) -> Dict[str, int]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT notification_status, COUNT(*) as cnt FROM jobs GROUP BY notification_status"
            ).fetchall()
            return {r["notification_status"]: r["cnt"] for r in rows}

    def _row_to_job(self, row: sqlite3.Row) -> JobPosting:
        return JobPosting(
            canonical_key=row["canonical_key"],
            company_id=row["company_id"],
            company_name=row["company_name"],
            external_job_id=row["external_job_id"],
            title=row["title"],
            description=row["description"],
            location=row["location"],
            work_mode=row["work_mode"],
            employment_type=row["employment_type"],
            experience_min=row["experience_min"],
            experience_max=row["experience_max"],
            salary_min=row["salary_min"],
            salary_max=row["salary_max"],
            currency=row["currency"],
            skills=json.loads(row["skills_json"] or "[]"),
            job_url=row["job_url"],
            apply_url=row["apply_url"],
            career_url=row["career_url"],
            source_platform=row["source_platform"],
            posted_at=row["posted_at"],
            first_seen_at=row["first_seen_at"],
            last_seen_at=row["last_seen_at"],
            match_score=row["match_score"],
            match_reasons=json.loads(row["match_reasons_json"] or "[]"),
            match_classification=row["match_classification"],
            notification_status=row["notification_status"],
            is_active=bool(row["is_active"]),
            content_hash=row["content_hash"],
        )
