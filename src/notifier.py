"""Gmail SMTP notification delivery with HTML escaping, STARTTLS, and persistent outbox."""

from __future__ import annotations

import html
import logging
import os
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from src.database import Database
from src.models import JobPosting, NotificationStatus

logger = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))


def to_ist_string(iso_ts: Optional[str] = None) -> str:
    if iso_ts:
        try:
            dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
            return dt.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")
        except ValueError:
            return iso_ts
    return datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")


def safe_href(url: str) -> str:
    if not url:
        return "#"
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() in {"http", "https"}:
        return html.escape(url.strip(), quote=True)
    return "#"


def format_experience(job: JobPosting) -> str:
    if job.experience_min is not None and job.experience_max is not None:
        return f"{job.experience_min:g}–{job.experience_max:g} years"
    if job.experience_min is not None:
        return f"{job.experience_min:g}+ years"
    return "Not specified"


def format_salary(job: JobPosting) -> str:
    if job.salary_min is not None and job.salary_max is not None:
        return f"{job.currency} {job.salary_min:g}–{job.salary_max:g}"
    if job.salary_min is not None:
        return f"{job.currency} {job.salary_min:g}+"
    return "Not disclosed"


class GmailNotifier:
    """Authenticated Gmail SMTP notifier with STARTTLS and certificate verification."""

    def __init__(self, settings: Dict[str, Any], db: Optional[Database] = None) -> None:
        notif = settings["notifications"]
        self.smtp_host = os.getenv("SMTP_HOST", notif["smtp_host"])
        self.smtp_port = int(os.getenv("SMTP_PORT", str(notif["smtp_port"])))
        self.smtp_username = os.getenv("SMTP_USERNAME", notif["smtp_username"])
        self.smtp_from = os.getenv("SMTP_FROM", notif["smtp_from"])
        self.smtp_to = os.getenv("SMTP_TO", notif["smtp_to"])
        self.display_name = notif.get("display_name", "Salesforce Job Radar")
        self.subject_prefix = notif.get("subject_prefix", "[Salesforce Job Radar]")
        self.db = db

    def has_credentials(self) -> bool:
        return bool(os.getenv("GMAIL_APP_PASSWORD", "").strip())

    def send_email(self, subject: str, plain_body: str, html_body: str) -> Tuple[bool, str]:
        """Send an email via Gmail STARTTLS. Never logs password."""
        password = os.getenv("GMAIL_APP_PASSWORD", "").strip()
        if not password:
            return False, "GMAIL_APP_PASSWORD is not configured."

        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = formataddr((self.display_name, self.smtp_from))
        msg["To"] = self.smtp_to
        msg.attach(MIMEText(plain_body, "plain", "utf-8"))
        msg.attach(MIMEText(html_body, "html", "utf-8"))

        context = ssl.create_default_context()
        try:
            with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=30) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(self.smtp_username, password)
                refused = server.sendmail(self.smtp_from, [self.smtp_to], msg.as_string())
                if refused:
                    logger.error("SMTP refused recipient: %s", list(refused.keys()))
                    return False, f"SMTP refused recipient: {refused}"
                logger.info("SMTP accepted email: %s", subject)
                return True, "250 OK (SMTP accepted)"
        except smtplib.SMTPAuthenticationError as exc:
            logger.error("Gmail SMTP authentication failed (code=%s)", exc.smtp_code)
            return False, f"SMTP authentication failed (code={exc.smtp_code})"
        except Exception as exc:
            logger.error("Gmail SMTP delivery error: %s", exc)
            return False, str(exc)

    def build_job_email(self, job: JobPosting) -> Tuple[str, str, str]:
        loc = job.location or "India (Unspecified)"
        subject = f"{self.subject_prefix} {job.title} | {job.company_name} | {loc}"
        skills_str = ", ".join(job.skills) if job.skills else "See job description"
        reasons_str = "; ".join(job.match_reasons) if job.match_reasons else "Matched profile criteria"
        detected_ist = to_ist_string(job.first_seen_at)
        summary = (job.description or "")[:600].strip()
        if len(job.description or "") > 600:
            summary += "..."

        plain_body = (
            f"Company: {job.company_name}\n"
            f"Job Title: {job.title}\n"
            f"Reference ID: {job.external_job_id or 'N/A'}\n"
            f"Location: {loc}\n"
            f"Work Mode: {job.work_mode or 'Not specified'}\n"
            f"Experience: {format_experience(job)}\n"
            f"Salary: {format_salary(job)}\n"
            f"Required Skills: {skills_str}\n"
            f"Match Score: {job.match_score}/100 ({job.match_classification})\n"
            f"Match Reasons: {reasons_str}\n"
            f"Posted At: {job.posted_at or 'Not specified'}\n"
            f"First Detected (IST): {detected_ist}\n"
            f"Apply URL: {job.apply_url or job.job_url}\n"
            f"Career Portal URL: {job.career_url}\n\n"
            f"Summary:\n{summary}\n"
        )

        esc = html.escape
        html_body = f"""<!DOCTYPE html>
<html>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif; color: #1f2937; line-height: 1.5; max-width: 640px; margin: 0 auto; padding: 16px;">
  <div style="border: 1px solid #e5e7eb; border-radius: 8px; padding: 20px; background: #ffffff;">
    <div style="font-size: 12px; color: #2563eb; font-weight: 600; text-transform: uppercase;">Salesforce Job Radar</div>
    <h2 style="margin: 6px 0 4px 0; color: #111827;">{esc(job.title)}</h2>
    <p style="margin: 0 0 16px 0; color: #4b5563; font-size: 15px;"><strong>{esc(job.company_name)}</strong> &bull; {esc(loc)}</p>
    <table style="width: 100%; border-collapse: collapse; font-size: 14px; margin-bottom: 16px;">
      <tr><td style="padding: 4px 8px; color: #6b7280;">Match Score</td><td style="padding: 4px 8px;"><strong>{job.match_score}/100</strong> ({esc(job.match_classification)})</td></tr>
      <tr><td style="padding: 4px 8px; color: #6b7280;">Reference ID</td><td style="padding: 4px 8px;">{esc(job.external_job_id or 'N/A')}</td></tr>
      <tr><td style="padding: 4px 8px; color: #6b7280;">Work Mode</td><td style="padding: 4px 8px;">{esc(job.work_mode or 'Not specified')}</td></tr>
      <tr><td style="padding: 4px 8px; color: #6b7280;">Experience</td><td style="padding: 4px 8px;">{esc(format_experience(job))}</td></tr>
      <tr><td style="padding: 4px 8px; color: #6b7280;">Salary</td><td style="padding: 4px 8px;">{esc(format_salary(job))}</td></tr>
      <tr><td style="padding: 4px 8px; color: #6b7280;">Skills</td><td style="padding: 4px 8px;">{esc(skills_str)}</td></tr>
      <tr><td style="padding: 4px 8px; color: #6b7280;">Posted Date</td><td style="padding: 4px 8px;">{esc(job.posted_at or 'Not specified')}</td></tr>
      <tr><td style="padding: 4px 8px; color: #6b7280;">Detected (IST)</td><td style="padding: 4px 8px;">{esc(detected_ist)}</td></tr>
      <tr><td style="padding: 4px 8px; color: #6b7280;">Match Reasons</td><td style="padding: 4px 8px;">{esc(reasons_str)}</td></tr>
    </table>
    <p style="font-size: 13px; color: #374151; background: #f9fafb; padding: 12px; border-radius: 6px;">{esc(summary)}</p>
    <div style="margin-top: 16px;">
      <a href="{safe_href(job.apply_url or job.job_url)}" style="display: inline-block; background: #2563eb; color: #ffffff; text-decoration: none; padding: 10px 16px; border-radius: 6px; font-weight: 600;">Apply Now</a>
      <a href="{safe_href(job.career_url)}" style="display: inline-block; margin-left: 10px; color: #2563eb; text-decoration: none; padding: 10px 12px;">Official Career Portal</a>
    </div>
  </div>
</body>
</html>"""
        return subject, plain_body, html_body

    def notify_job_immediately(self, job: JobPosting, dry_run: bool = False) -> bool:
        """Send an individual job notification immediately using atomic DB claiming."""
        if dry_run:
            if self.db and self.db.has_been_notified(job.canonical_key):
                logger.info("[DRY-RUN] Skipping already notified: %s | %s", job.title, job.company_name)
                return False
            logger.info("[DRY-RUN] Would notify: %s | %s (%s)", job.title, job.company_name, job.match_score)
            return True

        if self.db:
            claimed = self.db.claim_notification(job.canonical_key, job.company_id)
            if not claimed:
                logger.info("Skipping duplicate/in-flight notification: %s | %s", job.title, job.company_name)
                return False

        subject, plain_body, html_body = self.build_job_email(job)
        ok, detail = self.send_email(subject, plain_body, html_body)
        if self.db:
            try:
                new_status = NotificationStatus.SENT.value if ok else NotificationStatus.FAILED.value
                self.db.update_notification_status(
                    job.canonical_key,
                    new_status,
                    error=None if ok else detail,
                    smtp_response=detail if ok else None,
                )
            except Exception as db_exc:
                # Explicitly mark Delivery uncertain if DB save fails after SMTP acceptance
                logger.error("Failed to persist notification result after SMTP attempt: %s", db_exc)
                if ok:
                    try:
                        self.db.update_notification_status(
                            job.canonical_key,
                            NotificationStatus.DELIVERY_UNCERTAIN.value,
                            error=f"SMTP accepted but DB save failed: {db_exc}",
                        )
                    except Exception:
                        pass
                return False
        return ok

    def send_baseline_summary(self, top_jobs: List[JobPosting], total_matches: int, dry_run: bool = False) -> bool:
        """Send one consolidated initial email on first-run baseline."""
        subject = f"{self.subject_prefix} Initial Baseline Complete | {total_matches} Matching Roles Discovered"
        lines = [
            f"Initial baseline scan completed at {to_ist_string()}.",
            f"Total active matching roles discovered: {total_matches}.",
            f"Showing top {len(top_jobs)} matches below (remaining matches saved in local report):\n",
        ]
        html_rows = []
        for idx, j in enumerate(top_jobs, 1):
            lines.append(f"{idx}. [{j.match_score}/100] {j.title} — {j.company_name} ({j.location or 'India'}) -> {j.apply_url or j.job_url}")
            html_rows.append(
                f"<tr><td style='padding:6px;border-bottom:1px solid #e5e7eb;'>{j.match_score}</td>"
                f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;'><strong>{html.escape(j.title)}</strong></td>"
                f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;'>{html.escape(j.company_name)}</td>"
                f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;'>{html.escape(j.location or 'India')}</td>"
                f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;'><a href='{safe_href(j.apply_url or j.job_url)}'>Apply</a></td></tr>"
            )

        plain_body = "\n".join(lines)
        html_body = (
            "<html><body style='font-family:Arial,sans-serif;max-width:720px;margin:0 auto;'>"
            f"<h2>Salesforce Job Radar — Initial Baseline</h2>"
            f"<p>Total matching vacancies discovered: <strong>{total_matches}</strong>. "
            "Future scans will send immediate individual emails for newly detected roles.</p>"
            "<table style='width:100%;border-collapse:collapse;font-size:14px;'>"
            "<thead><tr><th align='left'>Score</th><th align='left'>Title</th><th align='left'>Company</th><th align='left'>Location</th><th align='left'>Link</th></tr></thead>"
            f"<tbody>{''.join(html_rows)}</tbody></table></body></html>"
        )
        if dry_run:
            logger.info("[DRY-RUN] Would send baseline summary for %d jobs", total_matches)
            return True
        ok, _ = self.send_email(subject, plain_body, html_body)
        return ok
