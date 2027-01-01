"""Tests for deduplication, SQLite state persistence, and outage retention."""

from __future__ import annotations

import json
from pathlib import Path

from src.config_loader import import_companies_from_sources
from src.database import Database, utc_now_iso
from src.deduplication import canonicalize_url, classify_change, compute_canonical_key, compute_content_hash
from src.models import JobPosting, NotificationStatus, RawJob


def test_canonicalize_url_strips_tracking_params():
    u1 = "https://example.com/jobs/123/?utm_source=linkedin&gh_src=abc"
    u2 = "https://example.com/jobs/123"
    assert canonicalize_url(u1) == canonicalize_url(u2)


def test_dedup_key_stability_and_repost_detection():
    r1 = RawJob(external_job_id="REQ-42", title="Salesforce Developer", location="Chennai", description="Apex LWC")
    r2 = RawJob(external_job_id="REQ-42", title="Salesforce Developer", location="Chennai", description="Apex LWC updated")
    k1 = compute_canonical_key("comp-1", r1)
    k2 = compute_canonical_key("comp-1", r2)
    assert k1 == k2

    existing = JobPosting(
        canonical_key=k1,
        company_id="comp-1",
        company_name="Comp",
        external_job_id="REQ-42",
        title="Salesforce Developer",
        content_hash=compute_content_hash(r1),
        is_active=True,
        first_seen_at=utc_now_iso(),
        last_seen_at=utc_now_iso(),
    )
    notify_same, _, reason_same = classify_change(existing, compute_content_hash(r1))
    assert notify_same is False
    assert reason_same == "unchanged"

    notify_changed, _, reason_changed = classify_change(existing, compute_content_hash(r2), notify_on_material_change=True)
    assert notify_changed is True
    assert reason_changed == "materially_changed"


def test_database_outbox_and_persistence(tmp_path: Path):
    db_path = tmp_path / "test.db"
    db = Database(db_path)
    job = JobPosting(
        canonical_key="key-1",
        company_id="c1",
        company_name="Acme",
        title="Salesforce Developer",
        first_seen_at=utc_now_iso(),
        last_seen_at=utc_now_iso(),
        match_score=85,
        notification_status=NotificationStatus.PENDING.value,
    )
    db.upsert_job(job)
    db.enqueue_notification("key-1", "c1", NotificationStatus.PENDING.value)
    pending = db.get_pending_or_failed_notifications()
    assert len(pending) == 1

    db.update_notification_status("key-1", NotificationStatus.SENT.value, smtp_response="250 OK")
    assert db.get_pending_or_failed_notifications() == []
    loaded = db.get_job("key-1")
    assert loaded is not None
    assert loaded.notification_status == NotificationStatus.SENT.value


# Azim 01Jan27 preserve discovered company urls on re-import
def test_import_companies_preserves_discovered_urls_and_ats(tmp_path: Path):
    src_json = tmp_path / "companies.json"
    src_csv = tmp_path / "watchlist.csv"
    dest_json = tmp_path / "config_companies.json"

    src_json.write_text(
        json.dumps([{"id": "acme", "name": "Acme", "website": "https://acme.example/", "ats_type": "auto"}]),
        encoding="utf-8",
    )
    src_csv.write_text('"name","website"\n', encoding="utf-8")
    dest_json.write_text(
        json.dumps(
            [
                {
                    "id": "acme",
                    "name": "Acme",
                    "website": "https://acme.example/",
                    "career_url": "https://acme.example/careers",
                    "jobs_url": "https://boards.greenhouse.io/acme",
                    "ats_type": "greenhouse",
                    "adapter": "greenhouse",
                    "listing_validation_status": "VERIFIED_WORKING",
                    "enabled": True,
                }
            ]
        ),
        encoding="utf-8",
    )

    imported = import_companies_from_sources(json_source=src_json, csv_source=src_csv, output_path=dest_json)
    assert len(imported) == 1
    assert imported[0].jobs_url == "https://boards.greenhouse.io/acme"
    assert imported[0].career_url == "https://acme.example/careers"
    assert imported[0].ats_type == "greenhouse"
    assert imported[0].enabled is True
