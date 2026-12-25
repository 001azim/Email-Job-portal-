"""Async monitoring scheduler with priority intervals, immediate notifications, and baseline mode."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from src.adapters.base import DomainRateLimiter
from src.adapters.registry import get_adapter
from src.config_loader import save_json
from src.database import Database, utc_now_iso
from src.deduplication import classify_change, compute_canonical_key, compute_content_hash
from src.health import FAILURE_STATUSES, compute_health_summary, maybe_send_health_alerts
from src.matcher import JobMatcher
from src.models import (
    AdapterFetchResult,
    CompanyConfig,
    CompanyHealth,
    ExtractionStatus,
    JobPosting,
    NotificationStatus,
)
from src.notifier import GmailNotifier

logger = logging.getLogger(__name__)


def get_interval_minutes(priority: str, settings: Dict[str, Any]) -> int:
    polling = settings["polling"]
    p = (priority or "normal").lower()
    if p == "high":
        return int(polling["high_priority_minutes"])
    if p in ("medium", "normal"):
        return int(polling["normal_priority_minutes"])
    return int(polling["low_priority_minutes"])


def is_company_due(company: CompanyConfig, health: Optional[CompanyHealth], now: datetime) -> bool:
    if not company.enabled:
        return False
    if health is None or not health.next_scheduled_scan:
        return True
    try:
        next_dt = datetime.fromisoformat(health.next_scheduled_scan.replace("Z", "+00:00"))
        return now >= next_dt
    except ValueError:
        return True


class MonitoringRunner:
    """Orchestrates concurrent company scans, matching, persistence, and immediate notifications."""

    def __init__(
        self,
        settings: Dict[str, Any],
        filters: Dict[str, Any],
        db: Database,
        notifier: GmailNotifier,
        reports_dir: Path,
    ) -> None:
        self.settings = settings
        self.filters = filters
        self.db = db
        self.notifier = notifier
        self.matcher = JobMatcher(filters)
        self.reports_dir = reports_dir

    async def run_cycle(
        self,
        companies: List[CompanyConfig],
        *,
        dry_run: bool = False,
        baseline_only: bool = False,
        force_all: bool = False,
        single_company_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        started_at = utc_now_iso()
        now = datetime.now(timezone.utc)
        is_baseline = baseline_only or (not self.db.is_baseline_completed())

        if single_company_id:
            targets = [c for c in companies if c.id == single_company_id]
        elif force_all or is_baseline:
            targets = [c for c in companies if c.enabled]
        else:
            health_map = {h.company_id: h for h in self.db.get_all_company_health()}
            targets = [c for c in companies if is_company_due(c, health_map.get(c.id), now)]

        polling = self.settings["polling"]
        semaphore = asyncio.Semaphore(int(polling["max_concurrent_workers"]))
        rate_limiter = DomainRateLimiter(float(polling["per_domain_min_interval_seconds"]))
        timeout = httpx.Timeout(float(polling["request_timeout_seconds"]))

        stats = {
            "started_at": started_at,
            "is_baseline": is_baseline,
            "companies_targeted": len(targets),
            "companies_scanned": 0,
            "companies_failed": 0,
            "jobs_discovered": 0,
            "new_matches": 0,
            "emails_sent": 0,
            "email_failures": 0,
        }
        baseline_matches: List[JobPosting] = []

        async with httpx.AsyncClient(timeout=timeout) as client:
            async def process_one(comp: CompanyConfig) -> None:
                async with semaphore:
                    prev_health = self.db.get_company_health(comp.id)
                    adapter = get_adapter(
                        comp,
                        client,
                        rate_limiter,
                        max_retries=int(polling["max_retries"]),
                        backoff_base=float(polling["retry_backoff_base_seconds"]),
                    )
                    try:
                        result = await adapter.fetch_jobs(comp, prev_health)
                    except Exception as exc:
                        logger.exception("Unhandled error scanning %s: %s", comp.id, exc)
                        result = adapter.build_error_result(comp, ExtractionStatus.BROKEN_PARSER, str(exc))

                    c_new, c_sent, c_fail, c_matches = self._handle_company_result(
                        comp, result, prev_health, is_baseline=is_baseline, dry_run=dry_run
                    )
                    stats["companies_scanned"] += 1
                    if result.extraction_status.value in FAILURE_STATUSES:
                        stats["companies_failed"] += 1
                    stats["jobs_discovered"] += len(result.jobs)
                    stats["new_matches"] += c_new
                    stats["emails_sent"] += c_sent
                    stats["email_failures"] += c_fail
                    if is_baseline:
                        baseline_matches.extend(c_matches)

            await asyncio.gather(*(process_one(c) for c in targets))

        # Baseline first-run handling
        if is_baseline and targets:
            baseline_matches.sort(key=lambda j: j.match_score, reverse=True)
            if not baseline_only and baseline_matches:
                top_n = baseline_matches[:15]
                ok = self.notifier.send_baseline_summary(top_n, len(baseline_matches), dry_run=dry_run)
                if ok:
                    stats["emails_sent"] += 1
                else:
                    stats["email_failures"] += 1
            save_json(
                self.reports_dir / "baseline_matches.json",
                [j.to_export_dict() for j in baseline_matches],
            )
            if not dry_run:
                self.db.mark_baseline_completed()

        finished_at = utc_now_iso()
        stats["finished_at"] = finished_at
        if not dry_run:
            self.db.record_scan_run(
                started_at=started_at,
                finished_at=finished_at,
                companies_scanned=stats["companies_scanned"],
                companies_failed=stats["companies_failed"],
                jobs_discovered=stats["jobs_discovered"],
                new_matches=stats["new_matches"],
                emails_sent=stats["emails_sent"],
                email_failures=stats["email_failures"],
                is_baseline=is_baseline,
            )

        summary = compute_health_summary(companies, self.db.get_all_company_health(), self.db, self.settings)
        maybe_send_health_alerts(summary, self.notifier, self.db, self.settings, dry_run=dry_run)
        if not dry_run:
            ok, detail = self.db.checkpoint()
            if not ok:
                raise RuntimeError(f"SQLite WAL checkpoint failed: {detail}")
            logger.info(detail)
        return stats

    def _handle_company_result(
        self,
        company: CompanyConfig,
        result: AdapterFetchResult,
        prev_health: Optional[CompanyHealth],
        *,
        is_baseline: bool,
        dry_run: bool,
    ) -> Tuple[int, int, int, List[JobPosting]]:
        now_iso = utc_now_iso()
        interval = get_interval_minutes(company.monitoring_priority, self.settings)
        next_scan = (datetime.now(timezone.utc) + timedelta(minutes=interval)).isoformat()

        is_failure = result.extraction_status.value in FAILURE_STATUSES
        prev_avg = prev_health.avg_response_time_ms if prev_health else 0.0
        avg_ms = result.response_time_ms if prev_avg == 0 else (prev_avg * 0.7 + result.response_time_ms * 0.3)

        if is_failure:
            # Never lose previously discovered jobs when a company fails temporarily
            health = CompanyHealth(
                company_id=company.id,
                company_name=company.name,
                platform=result.platform,
                last_attempted_scan=now_iso,
                last_successful_scan=prev_health.last_successful_scan if prev_health else None,
                last_failed_scan=now_iso,
                consecutive_failures=(prev_health.consecutive_failures + 1) if prev_health else 1,
                http_response_status=result.http_status,
                extraction_status=result.extraction_status.value,
                jobs_extracted=prev_health.jobs_extracted if prev_health else 0,
                matching_jobs=prev_health.matching_jobs if prev_health else 0,
                avg_response_time_ms=round(avg_ms, 1),
                next_scheduled_scan=next_scan,
                last_error=result.error_message,
                previous_jobs_extracted=prev_health.jobs_extracted if prev_health else 0,
            )
            self.db.upsert_company_health(health)
            return 0, 0, 0, []

        if result.not_modified:
            health = CompanyHealth(
                company_id=company.id,
                company_name=company.name,
                platform=result.platform,
                last_attempted_scan=now_iso,
                last_successful_scan=now_iso,
                consecutive_failures=0,
                http_response_status=304,
                extraction_status=ExtractionStatus.SUCCESS.value,
                jobs_extracted=prev_health.jobs_extracted if prev_health else 0,
                matching_jobs=prev_health.matching_jobs if prev_health else 0,
                avg_response_time_ms=round(avg_ms, 1),
                next_scheduled_scan=next_scan,
                etag=prev_health.etag if prev_health else None,
                last_modified=prev_health.last_modified if prev_health else None,
                previous_jobs_extracted=prev_health.jobs_extracted if prev_health else 0,
            )
            self.db.upsert_company_health(health)
            return 0, 0, 0, []

        notif_cfg = self.settings["notifications"]
        notify_potential = bool(notif_cfg.get("notify_potential_matches", True))
        notify_repost = bool(notif_cfg.get("notify_on_repost", False))
        notify_change = bool(notif_cfg.get("notify_on_material_change", False))

        active_keys: set[str] = set()
        new_matches = 0
        emails_sent = 0
        email_failures = 0
        matching_jobs_list: List[JobPosting] = []
        matching_count = 0

        for raw in result.jobs:
            if not raw.title.strip():
                continue
            canon_key = compute_canonical_key(company.id, raw)
            # Deduplicate duplicate DOM nodes / repeated items within the same company scan
            if canon_key in active_keys:
                continue
            active_keys.add(canon_key)

            content_hash = compute_content_hash(raw)
            existing = self.db.get_job(canon_key)
            already_notified = self.db.has_been_notified(canon_key)

            should_notify_change, is_repost, _ = classify_change(
                existing, content_hash, notify_on_repost=notify_repost, notify_on_material_change=notify_change
            )

            match = self.matcher.evaluate(raw, company_locations=company.south_india_locations)
            qualifies = match.should_notify or (notify_potential and match.is_potential_match)
            if qualifies:
                matching_count += 1

            loc_display = raw.location.strip() or (", ".join(match.matched_locations) if match.matched_locations else "")
            previously_unnotified_eligible = (
                existing is not None
                and not already_notified
                and existing.notification_status
                in (
                    NotificationStatus.SKIPPED_THRESHOLD.value,
                    NotificationStatus.PENDING.value,
                    NotificationStatus.FAILED.value,
                )
            )

            if is_baseline:
                notif_status = NotificationStatus.SKIPPED_BASELINE.value if qualifies else NotificationStatus.SKIPPED_THRESHOLD.value
            elif already_notified:
                notif_status = existing.notification_status if existing else NotificationStatus.SENT.value
            elif qualifies and (existing is None or previously_unnotified_eligible or should_notify_change):
                notif_status = NotificationStatus.PENDING.value
            else:
                notif_status = NotificationStatus.SKIPPED_THRESHOLD.value

            posting = JobPosting(
                canonical_key=canon_key,
                company_id=company.id,
                company_name=company.name,
                external_job_id=raw.external_job_id,
                title=raw.title,
                description=raw.description,
                location=loc_display,
                work_mode=raw.work_mode,
                employment_type=raw.employment_type,
                experience_min=match.experience_min,
                experience_max=match.experience_max,
                salary_min=raw.salary_min,
                salary_max=raw.salary_max,
                currency=raw.currency,
                skills=match.extracted_skills,
                job_url=raw.job_url,
                apply_url=raw.apply_url or raw.job_url,
                career_url=company.jobs_url or company.career_url,
                source_platform=result.platform,
                posted_at=raw.posted_at,
                first_seen_at=existing.first_seen_at if existing else now_iso,
                last_seen_at=now_iso,
                match_score=match.score,
                match_reasons=match.reasons,
                match_classification=match.classification.value,
                notification_status=notif_status,
                is_active=True,
                content_hash=content_hash,
            )
            self.db.upsert_job(posting, increment_repost=is_repost)

            if qualifies:
                matching_jobs_list.append(posting)
                if not is_baseline and not already_notified and (
                    existing is None or previously_unnotified_eligible or should_notify_change
                ):
                    new_matches += 1
                    # Requirement 3: Send notification immediately upon discovery & matching
                    ok = self.notifier.notify_job_immediately(posting, dry_run=dry_run)
                    if ok:
                        emails_sent += 1
                    else:
                        email_failures += 1

        if result.pagination_complete:
            self.db.mark_missing_jobs_inactive(company.id, active_keys)

        ext_status = result.extraction_status.value
        if result.jobs and matching_count == 0:
            ext_status = ExtractionStatus.SUCCESS_NO_MATCHES.value

        health = CompanyHealth(
            company_id=company.id,
            company_name=company.name,
            platform=result.platform,
            last_attempted_scan=now_iso,
            last_successful_scan=now_iso,
            consecutive_failures=0,
            http_response_status=result.http_status,
            extraction_status=ext_status,
            jobs_extracted=len(result.jobs),
            matching_jobs=matching_count,
            avg_response_time_ms=round(avg_ms, 1),
            next_scheduled_scan=next_scan,
            etag=result.etag,
            last_modified=result.last_modified,
            last_error=None,
            previous_jobs_extracted=prev_health.jobs_extracted if prev_health else 0,
        )
        self.db.upsert_company_health(health)
        return new_matches, emails_sent, email_failures, matching_jobs_list
