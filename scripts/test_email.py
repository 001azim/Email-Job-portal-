"""Dedicated Gmail SMTP test command (requires explicit --send and GMAIL_APP_PASSWORD)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from src.config_loader import load_settings
from src.models import JobPosting, MatchClassification
from src.notifier import GmailNotifier


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Test Gmail SMTP configuration")
    parser.add_argument("--send", action="store_true", help="Actually send a test email via Gmail SMTP")
    args = parser.parse_args()

    settings = load_settings()
    notifier = GmailNotifier(settings)

    sample = JobPosting(
        company_id="test-company",
        company_name="Sample Tech Pvt Ltd",
        external_job_id="TEST-001",
        title="Salesforce Developer (Test Notification)",
        description="Test email from Salesforce Job Radar verifying STARTTLS delivery, HTML escaping, and Gmail filter headers.",
        location="Chennai, Tamil Nadu",
        work_mode="Hybrid",
        experience_min=1.0,
        experience_max=3.0,
        skills=["apex", "lwc", "soql", "rest api"],
        job_url="https://example.com/jobs/test-001",
        apply_url="https://example.com/jobs/test-001/apply",
        career_url="https://example.com/careers",
        source_platform="test",
        match_score=92,
        match_classification=MatchClassification.EXCELLENT.value,
        match_reasons=["Exact target title match", "4 core skills matched", "Preferred location Chennai"],
    )
    subject, plain_body, html_body = notifier.build_job_email(sample)

    if not args.send:
        print("Dry-run check (pass --send after setting GMAIL_APP_PASSWORD to send):")
        print(f"SMTP Host: {notifier.smtp_host}:{notifier.smtp_port} (STARTTLS)")
        print(f"Subject: {subject}")
        print(f"Credentials configured: {notifier.has_credentials()}")
        return

    if not notifier.has_credentials():
        raise SystemExit("GMAIL_APP_PASSWORD is not set in environment or .env")

    ok, detail = notifier.send_email(subject, plain_body, html_body)
    print(f"Send result: ok={ok}, detail={detail}")
    if not ok:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
