"""Tests for email formatting, SMTP failure handling, baseline behavior, concurrency, and outage retention."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest

from src.config_loader import load_filters, load_settings
from src.database import Database, utc_now_iso
from src.models import AdapterFetchResult, CompanyConfig, ExtractionStatus, JobPosting, NotificationStatus, RawJob
from src.notifier import GmailNotifier
from src.scheduler import MonitoringRunner


def test_email_html_escaping_prevents_xss():
    settings = load_settings()
    notifier = GmailNotifier(settings)
    job = JobPosting(
        canonical_key="k1",
        company_id="c1",
        company_name="<script>alert(1)</script>Corp",
        title="Salesforce Developer <img src=x onerror=alert(1)>",
        description="<b>Apex</b> & LWC",
        location="Chennai",
        job_url="javascript:alert(1)",
        apply_url="https://example.com/apply?a=1&b=2",
        career_url="https://example.com/careers",
        first_seen_at=utc_now_iso(),
        last_seen_at=utc_now_iso(),
        match_score=90,
    )
    subject, plain, html_body = notifier.build_job_email(job)
    assert "<script>" not in html_body
    assert "&lt;script&gt;" in html_body
    assert "javascript:alert" not in html_body
    assert "https://example.com/apply" in html_body


def test_smtp_failure_persisted_in_outbox(tmp_path: Path):
    settings = load_settings()
    db = Database(tmp_path / "outbox.db")
    job = JobPosting(
        canonical_key="k-fail",
        company_id="c1",
        company_name="Acme",
        title="Salesforce Developer",
        first_seen_at=utc_now_iso(),
        last_seen_at=utc_now_iso(),
        match_score=85,
    )
    db.upsert_job(job)
    notifier = GmailNotifier(settings, db=db)

    with patch.object(notifier, "send_email", return_value=(False, "SMTP connection refused")):
        ok = notifier.notify_job_immediately(job, dry_run=False)
        assert ok is False

    saved = db.get_job("k-fail")
    assert saved is not None
    assert saved.notification_status == NotificationStatus.FAILED.value
    assert len(db.get_pending_or_failed_notifications()) == 1


@pytest.mark.asyncio
async def test_first_run_baseline_and_outage_retains_jobs(tmp_path: Path):
    settings = load_settings()
    filters = load_filters()
    db = Database(tmp_path / "radar.db")
    notifier = GmailNotifier(settings, db=db)
    runner = MonitoringRunner(settings, filters, db, notifier, tmp_path / "reports")

    comp = CompanyConfig(id="acme", name="Acme", career_url="https://example.com/careers", enabled=True)
    raw = RawJob(
        external_job_id="J1",
        title="Salesforce Developer",
        description="Apex, LWC, SOQL, 2 years experience",
        location="Chennai",
        job_url="https://example.com/j1",
    )

    # First run: baseline
    ok_res = AdapterFetchResult(
        company_id="acme",
        platform="greenhouse",
        adapter_name="greenhouse",
        jobs=[raw],
        extraction_status=ExtractionStatus.SUCCESS,
        http_status=200,
    )
    with patch("src.scheduler.get_adapter") as mock_get:
        mock_adapter = MagicMock()
        async def _fetch(*args, **kwargs):
            return ok_res
        mock_adapter.fetch_jobs = _fetch
        mock_get.return_value = mock_adapter

        stats1 = await runner.run_cycle([comp], dry_run=False, force_all=True)
        assert stats1["is_baseline"] is True
        assert db.is_baseline_completed() is True
        assert len(db.get_all_jobs(active_only=True)) == 1

    # Second run: simulated temporary outage must NOT delete or deactivate previously discovered jobs
    fail_res = AdapterFetchResult(
        company_id="acme",
        platform="greenhouse",
        adapter_name="greenhouse",
        jobs=[],
        extraction_status=ExtractionStatus.NETWORK_FAILURE,
        error_message="Timeout",
    )
    with patch("src.scheduler.get_adapter") as mock_get:
        mock_adapter = MagicMock()
        async def _fetch_fail(*args, **kwargs):
            return fail_res
        mock_adapter.fetch_jobs = _fetch_fail
        mock_get.return_value = mock_adapter

        stats2 = await runner.run_cycle([comp], dry_run=True, force_all=True)
        assert stats2["companies_failed"] == 1
        assert len(db.get_all_jobs(active_only=True)) == 1
        health = db.get_company_health("acme")
        assert health is not None
        assert health.consecutive_failures == 1
