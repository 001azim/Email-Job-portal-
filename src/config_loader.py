"""Configuration and company registry loader/importer."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.models import CompanyConfig, ValidationStatus

ROOT_DIR = Path(__file__).resolve().parent.parent


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    tmp_path.replace(path)


def load_settings(settings_path: Optional[Path] = None) -> Dict[str, Any]:
    path = settings_path or (ROOT_DIR / "config" / "settings.json")
    return load_json(path)


def load_filters(filters_path: Optional[Path] = None) -> Dict[str, Any]:
    path = filters_path or (ROOT_DIR / "config" / "filters.json")
    return load_json(path)


def load_companies(companies_path: Optional[Path] = None) -> List[CompanyConfig]:
    path = companies_path or (ROOT_DIR / "config" / "companies.json")
    if not path.exists():
        return []
    raw = load_json(path)
    return [CompanyConfig(**item) for item in raw]


def save_companies(companies: List[CompanyConfig], companies_path: Optional[Path] = None) -> None:
    path = companies_path or (ROOT_DIR / "config" / "companies.json")
    save_json(path, [c.model_dump() for c in companies])


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "company"


def _normalize_validation_status(raw_status: str) -> str:
    mapping = {
        "not_tested": ValidationStatus.NOT_TESTED.value,
        "verified_working": ValidationStatus.VERIFIED_WORKING.value,
        "verified_no_openings": ValidationStatus.VERIFIED_NO_OPENINGS.value,
        "partially_working": ValidationStatus.PARTIALLY_WORKING.value,
        "blocked": ValidationStatus.BLOCKED.value,
        "rate_limited": ValidationStatus.RATE_LIMITED.value,
        "contact_only": ValidationStatus.CONTACT_ONLY.value,
        "career_page_not_found": ValidationStatus.CAREER_PAGE_NOT_FOUND.value,
        "unsupported": ValidationStatus.UNSUPPORTED.value,
    }
    key = (raw_status or "").strip().lower()
    return mapping.get(key, raw_status if raw_status in {s.value for s in ValidationStatus} else ValidationStatus.NOT_TESTED.value)


def import_companies_from_sources(
    json_source: Optional[Path] = None,
    csv_source: Optional[Path] = None,
    output_path: Optional[Path] = None,
) -> List[CompanyConfig]:
    """Import all companies from companies.json (primary) and CSV (secondary)."""
    json_path = json_source or (ROOT_DIR / "companies.json")
    csv_path = csv_source or (ROOT_DIR / "salesforce_south_india_watchlist.csv")
    dest_path = output_path or (ROOT_DIR / "config" / "companies.json")

    primary_rows: List[Dict[str, Any]] = load_json(json_path) if json_path.exists() else []
    csv_by_name: Dict[str, Dict[str, str]] = {}
    if csv_path.exists():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                name_key = (row.get("name") or "").strip().lower()
                if name_key:
                    csv_by_name[name_key] = row

    # Preserve existing validated config if re-importing
    existing_by_id: Dict[str, CompanyConfig] = {}
    if dest_path.exists():
        for c in load_companies(dest_path):
            existing_by_id[c.id] = c

    seen_ids: set[str] = set()
    imported: List[CompanyConfig] = []

    for row in primary_rows:
        name = (row.get("name") or "").strip()
        if not name:
            continue
        cid = (row.get("id") or _slugify(name)).strip().lower()
        if cid in seen_ids:
            continue
        seen_ids.add(cid)

        csv_row = csv_by_name.get(name.lower(), {})
        existing = existing_by_id.get(cid)

        # Azim 01Jan27 preserve discovered company urls and ats_type on re-import
        discovered_career_url = (existing.career_url if existing and existing.career_url else "")
        discovered_jobs_url = (existing.jobs_url if existing and existing.jobs_url else "")
        discovered_ats = (
            existing.ats_type
            if existing and existing.ats_type and existing.ats_type != "auto"
            else ""
        )

        company = CompanyConfig(
            id=cid,
            name=name,
            website=(row.get("website") or csv_row.get("website") or "").strip(),
            career_url=(discovered_career_url or row.get("career_url") or csv_row.get("career_url") or "").strip(),
            jobs_url=(discovered_jobs_url or row.get("jobs_url") or csv_row.get("jobs_url") or "").strip(),
            api_url=row.get("api_url") or (existing.api_url if existing else None),
            south_india_locations=(row.get("south_india_locations") or csv_row.get("south_india_locations") or "").strip(),
            monitoring_priority=(row.get("monitoring_priority") or csv_row.get("monitoring_priority") or "normal").strip().lower(),
            ats_type=(discovered_ats or row.get("ats_type") or csv_row.get("ats_type") or "auto").strip().lower(),
            adapter=existing.adapter if existing else "",
            career_page_status=(row.get("career_page_status") or csv_row.get("career_page_status") or "").strip(),
            jobs_page_status=(row.get("jobs_page_status") or csv_row.get("jobs_page_status") or "").strip(),
            career_source_type=(row.get("career_source_type") or csv_row.get("career_source_type") or "").strip(),
            listing_validation_status=(
                existing.listing_validation_status
                if existing and existing.listing_validation_status != ValidationStatus.NOT_TESTED.value
                else _normalize_validation_status(row.get("listing_validation_status") or "not_tested")
            ),
            enabled=existing.enabled if existing else bool(row.get("enabled", False)),
            pagination_tested=existing.pagination_tested if existing else False,
            extracted_count=existing.extracted_count if existing else 0,
            failure_reason=existing.failure_reason if existing else None,
            native_alert_url=existing.native_alert_url if existing else None,
            rss_url=existing.rss_url if existing else None,
            discovered_on=row.get("discovered_on") or csv_row.get("discovered_on"),
            notes=(row.get("notes") or csv_row.get("notes") or "").strip(),
        )
        imported.append(company)

    # Include any CSV-only companies if present
    for name_key, csv_row in csv_by_name.items():
        cid = _slugify(csv_row.get("name", ""))
        if cid in seen_ids:
            continue
        seen_ids.add(cid)
        imported.append(
            CompanyConfig(
                id=cid,
                name=csv_row["name"].strip(),
                website=(csv_row.get("website") or "").strip(),
                career_url=(csv_row.get("career_url") or "").strip(),
                jobs_url=(csv_row.get("jobs_url") or "").strip(),
                south_india_locations=(csv_row.get("south_india_locations") or "").strip(),
                monitoring_priority=(csv_row.get("monitoring_priority") or "normal").strip().lower(),
                ats_type=(csv_row.get("ats_type") or "auto").strip().lower(),
                career_page_status=(csv_row.get("career_page_status") or "").strip(),
                jobs_page_status=(csv_row.get("jobs_page_status") or "").strip(),
                career_source_type=(csv_row.get("career_source_type") or "").strip(),
                listing_validation_status=_normalize_validation_status(csv_row.get("listing_validation_status") or "not_tested"),
                enabled=str(csv_row.get("enabled", "false")).lower() == "true",
                discovered_on=csv_row.get("discovered_on"),
                notes=(csv_row.get("notes") or "").strip(),
            )
        )

    save_companies(imported, dest_path)
    return imported
