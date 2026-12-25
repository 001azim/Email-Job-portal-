"""Workday CXS JSON endpoint adapter."""

from __future__ import annotations

import time
from typing import List, Optional, Tuple
from urllib.parse import urlparse

from src.adapters.base import BaseAdapter, detect_access_restriction
from src.models import AdapterFetchResult, CompanyConfig, CompanyHealth, ExtractionStatus, RawJob, ValidationStatus


def build_workday_cxs_url(url: str) -> Optional[Tuple[str, str]]:
    """Convert https://{tenant}.wd5.myworkdayjobs.com/en-US/{site} to CXS API + base host."""
    if not url:
        return None
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if "myworkdayjobs.com" not in host and "myworkdaysite.com" not in host:
        return None
    tenant = host.split(".")[0]
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return None
    # Skip locale like en-US if present
    site = parts[1] if len(parts) > 1 and "-" in parts[0] and len(parts[0]) <= 5 else parts[0]
    base_origin = f"{parsed.scheme}://{parsed.netloc}"
    return f"{base_origin}/wday/cxs/{tenant}/{site}/jobs", f"{base_origin}/en-US/{site}"


class WorkdayAdapter(BaseAdapter):
    name = "workday"
    platform = "workday"

    async def fetch_jobs(
        self,
        company: CompanyConfig,
        health: Optional[CompanyHealth] = None,
    ) -> AdapterFetchResult:
        t0 = time.monotonic()
        built = build_workday_cxs_url(company.api_url or company.jobs_url or company.career_url)
        if not built:
            return self.build_error_result(company, ExtractionStatus.INVALID_CAREER_URL, "Could not derive Workday CXS endpoint")

        cxs_url, portal_base = built
        jobs: List[RawJob] = []
        offset = 0
        limit = 20
        last_status = 200
        pagination_tested = False

        for _ in range(10):
            payload = {"appliedFacets": {}, "limit": limit, "offset": offset, "searchText": "Salesforce"}
            try:
                resp = await self.request(
                    "POST",
                    cxs_url,
                    json_body=payload,
                    headers={"Accept": "application/json", "Content-Type": "application/json"},
                )
            except Exception as exc:
                return self.build_error_result(company, ExtractionStatus.NETWORK_FAILURE, str(exc))

            last_status = resp.status_code
            restricted = detect_access_restriction(resp.status_code, resp.text)
            if restricted:
                return self.build_error_result(company, restricted, f"HTTP {resp.status_code}", resp.status_code)
            if resp.status_code != 200:
                return self.build_error_result(company, ExtractionStatus.BROKEN_PARSER, f"HTTP {resp.status_code}", resp.status_code)

            try:
                data = resp.json()
            except Exception as exc:
                return self.build_error_result(company, ExtractionStatus.BROKEN_PARSER, f"Invalid JSON: {exc}", resp.status_code)

            postings = data.get("jobPostings", [])
            for item in postings:
                ext_path = item.get("externalPath", "")
                job_url = f"{portal_base}{ext_path}" if ext_path else portal_base
                bullet_fields = item.get("bulletFields") or []
                ext_id = bullet_fields[0] if bullet_fields else ext_path
                jobs.append(
                    RawJob(
                        external_job_id=str(ext_id),
                        title=item.get("title", "").strip(),
                        description="",
                        location=item.get("locationsText", "") or "",
                        job_url=job_url,
                        apply_url=job_url,
                        posted_at=item.get("postedOn"),
                    )
                )

            pagination_tested = True
            total = int(data.get("total", len(jobs)))
            offset += len(postings)
            if offset >= total or not postings:
                break

        elapsed = (time.monotonic() - t0) * 1000
        status = ExtractionStatus.SUCCESS if jobs else ExtractionStatus.SUCCESS_ZERO_VACANCIES
        val_status = ValidationStatus.VERIFIED_WORKING if jobs else ValidationStatus.VERIFIED_NO_OPENINGS
        return AdapterFetchResult(
            company_id=company.id,
            platform=self.platform,
            adapter_name=self.name,
            jobs=jobs,
            extraction_status=status,
            validation_status=val_status,
            http_status=last_status,
            response_time_ms=elapsed,
            pagination_tested=pagination_tested,
            resolved_url=cxs_url,
        )
