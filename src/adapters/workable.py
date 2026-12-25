"""Workable public jobs API adapter."""

from __future__ import annotations

import time
from typing import List, Optional
from urllib.parse import urlparse

from src.adapters.base import BaseAdapter, detect_access_restriction
from src.models import AdapterFetchResult, CompanyConfig, CompanyHealth, ExtractionStatus, RawJob, ValidationStatus


def extract_workable_slug(url: str) -> Optional[str]:
    if not url:
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]
    if "workable.com" in host and parts:
        if "accounts" in parts:
            idx = parts.index("accounts")
            return parts[idx + 1] if idx + 1 < len(parts) else None
        return parts[0]
    return None


class WorkableAdapter(BaseAdapter):
    name = "workable"
    platform = "workable"

    async def fetch_jobs(
        self,
        company: CompanyConfig,
        health: Optional[CompanyHealth] = None,
    ) -> AdapterFetchResult:
        t0 = time.monotonic()
        slug = extract_workable_slug(company.api_url or company.jobs_url or company.career_url)
        if not slug:
            return self.build_error_result(company, ExtractionStatus.INVALID_CAREER_URL, "Missing Workable account slug")

        api_url = f"https://apply.workable.com/api/v3/accounts/{slug}/jobs"
        jobs: List[RawJob] = []
        token: Optional[str] = None
        last_status = 200
        pagination_tested = False

        for _ in range(10):
            body = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
            if token:
                body["token"] = token
            try:
                resp = await self.request("POST", api_url, json_body=body, headers={"Accept": "application/json"})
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

            for item in data.get("results", []):
                loc_obj = item.get("location") or {}
                loc = ", ".join(p for p in [loc_obj.get("city", ""), loc_obj.get("region", ""), loc_obj.get("country", "")] if p)
                shortcode = item.get("shortcode", "")
                job_url = f"https://apply.workable.com/{slug}/j/{shortcode}/" if shortcode else ""
                dept = item.get("department") or ""
                if isinstance(dept, list):
                    dept = ", ".join(str(d) for d in dept if d)
                jobs.append(
                    RawJob(
                        external_job_id=shortcode or str(item.get("id", "")),
                        title=item.get("title", "").strip(),
                        description=str(dept),
                        location=loc,
                        work_mode="Remote" if item.get("remote") else "",
                        employment_type=item.get("type", "") or "",
                        job_url=job_url,
                        apply_url=job_url,
                        posted_at=item.get("published"),
                    )
                )

            pagination_tested = True
            token = data.get("nextPage")
            if not token:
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
            resolved_url=api_url,
        )
