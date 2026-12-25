"""Monitoring health evaluation, suspicious-drop detection, and daily 8:00 AM IST summary."""

from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from src.database import Database
from src.models import CompanyConfig, CompanyHealth, ExtractionStatus, ValidationStatus
from src.notifier import GmailNotifier, to_ist_string

IST = timezone(timedelta(hours=5, minutes=30))

FAILURE_STATUSES = {
    ExtractionStatus.NETWORK_FAILURE.value,
    ExtractionStatus.RATE_LIMITED.value,
    ExtractionStatus.ACCESS_DENIED.value,
    ExtractionStatus.CAPTCHA_OR_RESTRICTED.value,
    ExtractionStatus.INVALID_CAREER_URL.value,
    ExtractionStatus.BROKEN_PARSER.value,
    ExtractionStatus.INCOMPLETE_PAGINATION.value,
}


def compute_health_summary(
    companies: List[CompanyConfig],
    health_records: List[CompanyHealth],
    db: Database,
    settings: Dict[str, Any],
) -> Dict[str, Any]:
    health_by_id = {h.company_id: h for h in health_records}
    threshold = int(settings["health"]["persistent_failure_threshold"])
    drop_min = int(settings["health"]["suspicious_zero_drop_min_previous"])

    enabled = [c for c in companies if c.enabled]
    healthy = 0
    failing: List[CompanyHealth] = []
    suspicious_drops: List[CompanyHealth] = []

    for comp in enabled:
        h = health_by_id.get(comp.id)
        if not h:
            continue
        if h.extraction_status in FAILURE_STATUSES or h.consecutive_failures > 0:
            if h.consecutive_failures >= threshold:
                failing.append(h)
        else:
            healthy += 1

        if h.previous_jobs_extracted >= drop_min and h.jobs_extracted == 0 and h.extraction_status == ExtractionStatus.SUCCESS_ZERO_VACANCIES.value:
            suspicious_drops.append(h)

    all_jobs = db.get_all_jobs(active_only=False)
    active_jobs = [j for j in all_jobs if j.is_active]
    relevant_jobs = [j for j in active_jobs if j.match_score >= 50]
    notif_stats = db.get_notification_stats()

    return {
        "generated_at_ist": to_ist_string(),
        "total_companies": len(companies),
        "enabled_companies": len(enabled),
        "unsupported_companies": sum(
            1
            for c in companies
            if c.listing_validation_status in {ValidationStatus.UNSUPPORTED.value, ValidationStatus.BLOCKED.value, ValidationStatus.CONTACT_ONLY.value, ValidationStatus.CAREER_PAGE_NOT_FOUND.value}
        ),
        "healthy_integrations": healthy,
        "persistent_failures": [h.model_dump() for h in failing],
        "suspicious_zero_drops": [h.model_dump() for h in suspicious_drops],
        "total_discovered_jobs": len(all_jobs),
        "active_jobs": len(active_jobs),
        "relevant_vacancies": len(relevant_jobs),
        "notification_stats": notif_stats,
    }


def maybe_send_health_alerts(
    summary: Dict[str, Any],
    notifier: GmailNotifier,
    db: Database,
    settings: Dict[str, Any],
    dry_run: bool = False,
) -> bool:
    """Send non-spammy alert for persistent failures / widespread outages."""
    enabled_count = max(1, summary["enabled_companies"])
    failing = summary["persistent_failures"]
    suspicious = summary["suspicious_zero_drops"]
    ratio = len(failing) / enabled_count

    if not failing and not suspicious:
        return False

    # Avoid repetitive failure spam: max once per 6 hours unless ratio >= 0.5
    last_alert_str = db.get_meta("last_health_alert_at")
    if last_alert_str and ratio < settings["health"]["widespread_outage_failure_ratio"]:
        try:
            last_dt = datetime.fromisoformat(last_alert_str)
            if datetime.now(timezone.utc) - last_dt < timedelta(hours=6):
                return False
        except ValueError:
            pass

    lines = [
        f"Health Alert at {summary['generated_at_ist']}",
        f"Enabled companies: {summary['enabled_companies']}, Healthy: {summary['healthy_integrations']}",
        f"Persistent failures ({len(failing)}): " + ", ".join(f"{f['company_name']} ({f['extraction_status']})" for f in failing[:15]),
    ]
    if suspicious:
        lines.append(
            f"Suspicious zero-job drops ({len(suspicious)}): "
            + ", ".join(f"{s['company_name']} (was {s['previous_jobs_extracted']})" for s in suspicious)
        )

    plain = "\n".join(lines)
    html_body = "<html><body><h3>Salesforce Job Radar — Health Alert</h3><pre>" + html.escape(plain) + "</pre></body></html>"
    subject = f"{notifier.subject_prefix} Health Alert | {len(failing)} Failing / {len(suspicious)} Suspicious"
    if dry_run:
        return True
    ok, _ = notifier.send_email(subject, plain, html_body)
    if ok:
        db.set_meta("last_health_alert_at", datetime.now(timezone.utc).isoformat())
    return ok


def send_daily_health_summary(
    summary: Dict[str, Any],
    notifier: GmailNotifier,
    db: Database,
    dry_run: bool = False,
) -> bool:
    """Send daily 8:00 AM IST monitoring health summary."""
    plain = (
        f"Salesforce Job Radar — Daily Health Summary ({summary['generated_at_ist']})\n\n"
        f"Total Companies: {summary['total_companies']}\n"
        f"Enabled Companies: {summary['enabled_companies']}\n"
        f"Healthy Integrations: {summary['healthy_integrations']}\n"
        f"Persistent Failures: {len(summary['persistent_failures'])}\n"
        f"Unsupported/Blocked/Contact-Only: {summary['unsupported_companies']}\n"
        f"Active Jobs Tracked: {summary['active_jobs']}\n"
        f"Relevant Vacancies (Score >= 50): {summary['relevant_vacancies']}\n"
        f"Notification Stats: {summary['notification_stats']}\n"
    )
    html_body = (
        "<html><body style='font-family:Arial,sans-serif;max-width:600px;'>"
        "<h2>Salesforce Job Radar — Daily Health Summary</h2>"
        f"<p>Generated: {html.escape(summary['generated_at_ist'])}</p>"
        f"<pre style='background:#f9fafb;padding:12px;border-radius:6px;'>{html.escape(plain)}</pre>"
        "</body></html>"
    )
    subject = f"{notifier.subject_prefix} Daily Health Summary | {summary['healthy_integrations']}/{summary['enabled_companies']} Healthy"
    if dry_run:
        return True
    ok, _ = notifier.send_email(subject, plain, html_body)
    if ok:
        db.set_meta("last_daily_summary_date", datetime.now(IST).strftime("%Y-%m-%d"))
    return ok
