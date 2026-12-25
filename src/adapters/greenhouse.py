"""Greenhouse public Job Board API adapter."""

from __future__ import annotations

import time
from typing import Optional
from urllib.parse import urlparse

from src.adapters.base import BaseAdapter, clean_html_text, detect_access_restriction
from src.models import AdapterFetchResult, CompanyConfig, CompanyHealth, ExtractionStatus, RawJob, ValidationStatus


def extract_greenhouse_token(url: str) -> Optional[str]:
    if not url:
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]
    if "boards-api.greenhouse.io" in host and "boards" in parts:
        idx = parts.index("boards")
        return parts[idx + 1] if idx + 1 < len(parts) else None
    if "greenhouse.io" in host and parts:
        return parts[0]
    return None


class GreenhouseAdapter(BaseAdapter):
    name = "greenhouse"
    platform = "greenhouse"

    async def fetch_jobs(
        self,
        company: CompanyConfig,
        health: Optional[CompanyHealth] = None,
    ) -> AdapterFetchResult:
        t0 = time.monotonic()
        token = extract_greenhouse_token(company.api_url or company.jobs_url or company.career_url)
        if not token:
            return self.build_error_result(company, ExtractionStatus.INVALID_CAREER_URL, "Missing Greenhouse board token")

        api_url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"
        try:
            resp = await self.request(
                "GET",
                api_url,
                etag=health.etag if health else None,
                last_modified=health.last_modified if health else None,
            )
        except Exception as exc:
            return self.build_error_result(company, ExtractionStatus.NETWORK_FAILURE, str(exc))

        elapsed = (time.monotonic() - t0) * 1000
        if resp.status_code == 304:
            return AdapterFetchResult(
                company_id=company.id,
                platform=self.platform,
                adapter_name=self.name,
                not_modified=True,
                http_status=304,
                response_time_ms=elapsed,
                validation_status=ValidationStatus.VERIFIED_WORKING,
            )

        restricted = detect_access_restriction(resp.status_code, resp.text)
        if restricted:
            return self.build_error_result(company, restricted, f"HTTP {resp.status_code}", resp.status_code, elapsed)

        if resp.status_code != 200:
            return self.build_error_result(company, ExtractionStatus.BROKEN_PARSER, f"HTTP {resp.status_code}", resp.status_code, elapsed)

        try:
            payload = resp.json()
        except Exception as exc:
            return self.build_error_result(company, ExtractionStatus.BROKEN_PARSER, f"Invalid JSON: {exc}", resp.status_code, elapsed)

        jobs = []
        for item in payload.get("jobs", []):
            loc = (item.get("location") or {}).get("name", "")
            jobs.append(
                RawJob(
                    external_job_id=str(item.get("id", "")),
                    title=item.get("title", "").strip(),
                    description=clean_html_text(item.get("content", "")),
                    location=loc,
                    job_url=item.get("absolute_url", ""),
                    apply_url=item.get("absolute_url", ""),
                    posted_at=item.get("updated_at"),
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
            etag=resp.headers.get("ETag"),
            last_modified=resp.headers.get("Last-Modified"),
            resolved_url=api_url,
        )
