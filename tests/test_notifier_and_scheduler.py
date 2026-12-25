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


@pytest.mark.asyncio
async def test_consecutive_runs_html_fluctuation_and_duplicate_dom_nodes(tmp_path: Path):
    """Simulate 3 consecutive runs with HTML fluctuations and duplicate DOM nodes; verify 0 duplicate emails."""
    settings = load_settings()
    filters = load_filters()
    db = Database(tmp_path / "multi_run.db")
    db.mark_baseline_completed()
    notifier = GmailNotifier(settings, db=db)
    runner = MonitoringRunner(settings, filters, db, notifier, tmp_path / "reports")
    comp = CompanyConfig(id="crmit", name="CRMIT", career_url="https://example.com/careers", enabled=True)

    sent_subjects = []

    def fake_send(subject, plain, html_body):
        sent_subjects.append(subject)
        return True, "250 OK"

    raw_v1 = RawJob(
        title="Salesforce Developer",
        description="Apex, LWC, SOQL, 2 years experience. Apply token=abc111",
        location="Bengaluru",
        job_url="https://example.com/jobs/sf-dev",
    )
    raw_v1_dup_dom = RawJob(
        title="Salesforce Developer",
        description="Apex, LWC, SOQL, 2 years experience. Card duplicate",
        location="Bengaluru",
        job_url="https://example.com/jobs/sf-dev",
    )
    raw_v2_fluctuated = RawJob(
        title="Salesforce Developer",
        description="Apex, LWC, SOQL, 2 years experience. Apply token=xyz999",
        location="Bengaluru",
        job_url="https://example.com/jobs/sf-dev",
    )

    with patch.object(notifier, "send_email", side_effect=fake_send), patch("src.scheduler.get_adapter") as mock_get:
        # Run 1: two duplicate DOM nodes in the same scan -> must send only 1 email
        mock_adapter = MagicMock()
        async def _fetch_run1(*args, **kwargs):
            return AdapterFetchResult(
                company_id="crmit",
                platform="custom_html",
                adapter_name="generic_html",
                jobs=[raw_v1, raw_v1_dup_dom],
                extraction_status=ExtractionStatus.SUCCESS,
                http_status=200,
            )
        mock_adapter.fetch_jobs = _fetch_run1
        mock_get.return_value = mock_adapter
        s1 = await runner.run_cycle([comp], dry_run=False, force_all=True)
        assert s1["emails_sent"] == 1
        assert len(sent_subjects) == 1

        # Run 2: HTML/description content_hash changed -> must send 0 emails
        async def _fetch_run2(*args, **kwargs):
            return AdapterFetchResult(
                company_id="crmit",
                platform="custom_html",
                adapter_name="generic_html",
                jobs=[raw_v2_fluctuated],
                extraction_status=ExtractionStatus.SUCCESS,
                http_status=200,
            )
        mock_adapter.fetch_jobs = _fetch_run2
        s2 = await runner.run_cycle([comp], dry_run=False, force_all=True)
        assert s2["emails_sent"] == 0
        assert len(sent_subjects) == 1

        # Run 3: Temporary outage then recovery -> still 0 duplicate emails
        async def _fetch_fail(*args, **kwargs):
            return AdapterFetchResult(
                company_id="crmit",
                platform="custom_html",
                adapter_name="generic_html",
                jobs=[],
                extraction_status=ExtractionStatus.NETWORK_FAILURE,
                error_message="Timeout",
            )
        mock_adapter.fetch_jobs = _fetch_fail
        await runner.run_cycle([comp], dry_run=False, force_all=True)

        mock_adapter.fetch_jobs = _fetch_run2
        s4 = await runner.run_cycle([comp], dry_run=False, force_all=True)
        assert s4["emails_sent"] == 0
        assert len(sent_subjects) == 1


@pytest.mark.asyncio
async def test_unnotified_job_becomes_eligible_and_stale_sending_recovers(tmp_path: Path):
    """Verify previously unnotified jobs can be notified when eligible, and stale Sending recovers."""
    settings = load_settings()
    filters = load_filters()
    db = Database(tmp_path / "eligible.db")
    db.mark_baseline_completed()
    notifier = GmailNotifier(settings, db=db)
    runner = MonitoringRunner(settings, filters, db, notifier, tmp_path / "reports")
    comp = CompanyConfig(id="acme", name="Acme", career_url="https://example.com/careers", enabled=True)

    # First seen without Salesforce signal -> Skipped (below threshold)
    low_raw = RawJob(title="Software Engineer", description="Backend services", location="Chennai", job_url="https://example.com/j9")
    # Later updated with Salesforce skills -> becomes eligible
    eligible_raw = RawJob(
        title="Software Engineer",
        description="Salesforce Platform, Apex, LWC, SOQL, REST API, 2 years experience",
        location="Chennai",
        job_url="https://example.com/j9",
    )

    sent = []
    with patch.object(notifier, "send_email", side_effect=lambda s, p, h: (sent.append(s) or True, "250 OK")), patch("src.scheduler.get_adapter") as mock_get:
        mock_adapter = MagicMock()
        async def _f1(*args, **kwargs):
            return AdapterFetchResult(company_id="acme", platform="greenhouse", adapter_name="greenhouse", jobs=[low_raw], extraction_status=ExtractionStatus.SUCCESS, http_status=200)
        mock_adapter.fetch_jobs = _f1
        mock_get.return_value = mock_adapter
        s1 = await runner.run_cycle([comp], dry_run=False, force_all=True)
        assert s1["emails_sent"] == 0

        async def _f2(*args, **kwargs):
            return AdapterFetchResult(company_id="acme", platform="greenhouse", adapter_name="greenhouse", jobs=[eligible_raw], extraction_status=ExtractionStatus.SUCCESS, http_status=200)
        mock_adapter.fetch_jobs = _f2
        s2 = await runner.run_cycle([comp], dry_run=False, force_all=True)
        assert s2["emails_sent"] == 1
        assert len(sent) == 1

    # Verify stale Sending recovery
    stale_job = JobPosting(
        canonical_key="stale-key-1",
        company_id="acme",
        company_name="Acme",
        title="Salesforce Developer",
        first_seen_at=utc_now_iso(),
        last_seen_at=utc_now_iso(),
        match_score=85,
    )
    db.upsert_job(stale_job)
    assert db.claim_notification("stale-key-1", "acme") is True
    # Concurrent claim while Sending must fail
    assert db.claim_notification("stale-key-1", "acme") is False
    # Backdate updated_at to simulate crashed runner
    with db.connection() as conn:
        conn.execute("UPDATE notifications SET updated_at = '2020-01-01T00:00:00+00:00' WHERE canonical_key = 'stale-key-1'")
    recovered = db.recover_stale_sending(stale_minutes=30)
    assert recovered == 1
    pending = db.get_pending_or_failed_notifications()
    assert any(j.canonical_key == "stale-key-1" for j in pending)

