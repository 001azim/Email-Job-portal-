"""Discover and validate career portals for all companies in config/companies.json."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from pathlib import Path

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from src.adapters.base import DomainRateLimiter
from src.config_loader import load_companies, load_settings, save_companies, save_json
from src.discovery import discover_and_validate_company
from src.models import AdapterFetchResult, CompanyConfig


def write_validation_reports(companies: list[CompanyConfig], results: list[AdapterFetchResult], reports_dir: Path) -> None:
    by_id = {r.company_id: r for r in results}
    json_rows = []
    md_lines = [
        "# Company Validation Report",
        "",
        f"Total companies: **{len(companies)}**",
        "",
    ]
    counts = Counter(c.listing_validation_status for c in companies)
    for status, cnt in sorted(counts.items()):
        md_lines.append(f"- **{status}**: {cnt}")
    md_lines.extend(["", "| Company | ATS | Adapter | Status | Jobs | Pagination | Enabled | Reason / Notes |", "|---|---|---|---|---|---|---|---|"])

    for c in companies:
        r = by_id.get(c.id)
        json_rows.append(
            {
                "company_id": c.id,
                "company_name": c.name,
                "official_website": c.website,
                "career_url": c.career_url,
                "direct_jobs_url": c.jobs_url,
                "ats_platform": c.ats_type,
                "adapter_used": c.adapter,
                "validation_result": c.listing_validation_status,
                "extracted_vacancies": c.extracted_count,
                "pagination_tested": c.pagination_tested,
                "automated_monitoring_enabled": c.enabled,
                "reason_for_failure": c.failure_reason,
                "native_alert_url": c.native_alert_url,
                "rss_url": c.rss_url,
            }
        )
        reason = (c.failure_reason or "").replace("|", "/")[:80]
        md_lines.append(
            f"| {c.name} | {c.ats_type} | {c.adapter} | {c.listing_validation_status} | {c.extracted_count} | "
            f"{'Yes' if c.pagination_tested else 'No'} | {'Yes' if c.enabled else 'No'} | {reason} |"
        )

    save_json(reports_dir / "company_validation_report.json", json_rows)
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "company_validation_report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")


async def run_discovery(company_id: str | None = None, workers: int = 12) -> None:
    settings = load_settings()
    companies = load_companies()
    targets = [c for c in companies if c.id == company_id] if company_id else companies

    sem = asyncio.Semaphore(workers)
    limiter = DomainRateLimiter(float(settings["polling"]["per_domain_min_interval_seconds"]))
    timeout = httpx.Timeout(float(settings["polling"]["request_timeout_seconds"]))

    updated_map: dict[str, CompanyConfig] = {}
    results: list[AdapterFetchResult] = []

    async with httpx.AsyncClient(timeout=timeout) as client:
        async def _one(comp: CompanyConfig) -> None:
            async with sem:
                upd, res = await discover_and_validate_company(comp, client, limiter)
                updated_map[upd.id] = upd
                results.append(res)

        await asyncio.gather(*(_one(c) for c in targets))

    merged = [updated_map.get(c.id, c) for c in companies]
    save_companies(merged)
    reports_dir = ROOT_DIR / settings["paths"]["reports_dir"]
    write_validation_reports(merged, results, reports_dir)

    summary = Counter(c.listing_validation_status for c in merged)
    print(json.dumps({"total": len(merged), "enabled": sum(1 for c in merged if c.enabled), "statuses": dict(summary)}, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Discover and validate company career portals")
    parser.add_argument("--company", help="Validate a single company ID")
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args()
    asyncio.run(run_discovery(company_id=args.company, workers=args.workers))


if __name__ == "__main__":
    main()
