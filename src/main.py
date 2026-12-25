"""CLI entry point for Salesforce Job Radar."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

from src.config_loader import (
    ROOT_DIR,
    import_companies_from_sources,
    load_companies,
    load_filters,
    load_settings,
    save_companies,
)
from src.database import Database
from src.health import compute_health_summary, send_daily_health_summary
from src.models import CompanyConfig
from src.notifier import GmailNotifier
from src.scheduler import MonitoringRunner


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def main() -> None:
    load_dotenv()
    settings = load_settings()
    filters = load_filters()
    setup_logging(os.getenv("RADAR_LOG_LEVEL", "INFO"))

    parser = argparse.ArgumentParser(description="Salesforce Job Radar CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("import-companies", help="Import companies from JSON and CSV into config/companies.json")

    scan_p = sub.add_parser("scan", help="Run a monitoring scan cycle")
    scan_p.add_argument("--company", help="Scan a single company ID")
    scan_p.add_argument("--force-all", action="store_true", help="Ignore polling schedule and scan all enabled companies")
    scan_p.add_argument("--dry-run", action="store_true", help="Do not send emails")
    scan_p.add_argument("--baseline-only", action="store_true", help="Establish baseline without sending emails")

    sub.add_parser("retry-notifications", help="Reprocess pending/failed notifications from outbox")

    health_p = sub.add_parser("health", help="Check application and company monitoring health")
    health_p.add_argument("--send-daily", action="store_true", help="Send the daily 8:00 AM IST health summary email")
    health_p.add_argument("--dry-run", action="store_true")

    add_p = sub.add_parser("add-company", help="Add a new company to config/companies.json")
    add_p.add_argument("--id", required=True)
    add_p.add_argument("--name", required=True)
    add_p.add_argument("--website", default="")
    add_p.add_argument("--career-url", default="")
    add_p.add_argument("--jobs-url", default="")
    add_p.add_argument("--locations", default="")
    add_p.add_argument("--priority", default="normal", choices=["high", "normal", "low"])
    add_p.add_argument("--ats-type", default="auto")
    add_p.add_argument("--enabled", action="store_true")

    args = parser.parse_args()
    db = Database(ROOT_DIR / settings["paths"]["database"])
    notifier = GmailNotifier(settings, db=db)

    if args.command == "import-companies":
        imported = import_companies_from_sources()
        print(f"Imported {len(imported)} companies into config/companies.json")
        return

    if args.command == "add-company":
        companies = load_companies()
        if any(c.id == args.id for c in companies):
            raise SystemExit(f"Company ID '{args.id}' already exists.")
        companies.append(
            CompanyConfig(
                id=args.id,
                name=args.name,
                website=args.website,
                career_url=args.career_url,
                jobs_url=args.jobs_url,
                south_india_locations=args.locations,
                monitoring_priority=args.priority,
                ats_type=args.ats_type,
                enabled=args.enabled,
            )
        )
        save_companies(companies)
        print(f"Added company '{args.name}' ({args.id}).")
        return

    companies = load_companies()

    if args.command == "scan":
        runner = MonitoringRunner(
            settings=settings,
            filters=filters,
            db=db,
            notifier=notifier,
            reports_dir=ROOT_DIR / settings["paths"]["reports_dir"],
        )
        stats = asyncio.run(
            runner.run_cycle(
                companies,
                dry_run=args.dry_run,
                baseline_only=args.baseline_only,
                force_all=args.force_all,
                single_company_id=args.company,
            )
        )
        print(json.dumps(stats, indent=2))
        return

    if args.command == "retry-notifications":
        pending = db.get_pending_or_failed_notifications(include_uncertain=False)
        sent = 0
        failed = 0
        for job in pending:
            if notifier.notify_job_immediately(job):
                sent += 1
            else:
                failed += 1
        ok, detail = db.checkpoint()
        if not ok:
            raise SystemExit(f"WAL checkpoint failed: {detail}")
        print(json.dumps({"retried": len(pending), "sent": sent, "failed": failed}, indent=2))
        return

    if args.command == "health":
        summary = compute_health_summary(companies, db.get_all_company_health(), db, settings)
        if args.send_daily:
            send_daily_health_summary(summary, notifier, db, dry_run=args.dry_run)
        print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
