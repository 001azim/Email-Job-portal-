"""Lever public Postings API adapter."""

from __future__ import annotations

import time
from typing import Optional
from urllib.parse import urlparse

from src.adapters.base import BaseAdapter, clean_html_text, detect_access_restriction
from src.models import AdapterFetchResult, CompanyConfig, CompanyHealth, ExtractionStatus, RawJob, ValidationStatus


def extract_lever_slug(url: str) -> Optional[str]:
    if not url:
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]
    if "lever.co" in host and parts:
        return parts[1] if parts[0] == "postings" and len(parts) > 1 else parts[0]
    return None


class LeverAdapter(BaseAdapter):
    name = "lever"
    platform = "lever"

    async def fetch_jobs(
        self,
        company: CompanyConfig,
        health: Optional[CompanyHealth] = None,
    ) -> AdapterFetchResult:
        t0 = time.monotonic()
        slug = extract_lever_slug(company.api_url or company.jobs_url or company.career_url)
        if not slug:
            return self.build_error_result(company, ExtractionStatus.INVALID_CAREER_URL, "Missing Lever company slug")

        api_url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
        try:
            resp = await self.request("GET", api_url)
        except Exception as exc:
            return self.build_error_result(company, ExtractionStatus.NETWORK_FAILURE, str(exc))

        elapsed = (time.monotonic() - t0) * 1000
        restricted = detect_access_restriction(resp.status_code, resp.text)
        if restricted:
            return self.build_error_result(company, restricted, f"HTTP {resp.status_code}", resp.status_code, elapsed)
        if resp.status_code != 200:
            return self.build_error_result(company, ExtractionStatus.BROKEN_PARSER, f"HTTP {resp.status_code}", resp.status_code, elapsed)

        try:
            items = resp.json()
        except Exception as exc:
            return self.build_error_result(company, ExtractionStatus.BROKEN_PARSER, f"Invalid JSON: {exc}", resp.status_code, elapsed)

        jobs = []
        for item in items if isinstance(items, list) else []:
            cats = item.get("categories") or {}
            loc = cats.get("location", "") or ", ".join(cats.get("allLocations", []) or [])
            desc_parts = [clean_html_text(item.get("descriptionPlain") or item.get("description", ""))]
            for lst in item.get("lists", []):
                desc_parts.append(f"{lst.get('text', '')}: {clean_html_text(lst.get('content', ''))}")
            jobs.append(
                RawJob(
                    external_job_id=str(item.get("id", "")),
                    title=item.get("text", "").strip(),
                    description=" ".join(p for p in desc_parts if p),
                    location=loc,
                    work_mode=item.get("workplaceType", "") or "",
                    employment_type=cats.get("commitment", "") or "",
                    job_url=item.get("hostedUrl", ""),
                    apply_url=item.get("applyUrl", "") or item.get("hostedUrl", ""),
                )
            )

        status = ExtractionStatus.SUCCESS if jobs else ExtractionStatus.SUCCESS_ZERO_VACANCIES
        val_status = ValidationStatus.VERIFIED_WORKING if jobs else ValidationStatus.VERIFIED_NO_OPENINGS
        return AdapterFetchResult(
            company_id=company.id,
            platform=self.platform,
            adapter_name=self.name,
            jobs=jobs,
            extraction_status=status,
            validation_status=val_status,
            http_status=resp.status_code,
            response_time_ms=elapsed,
            pagination_tested=True,
            resolved_url=api_url,
        )
