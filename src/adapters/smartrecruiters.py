"""SmartRecruiters Public Postings API adapter."""

from __future__ import annotations

import time
from typing import List, Optional
from urllib.parse import urlparse

from src.adapters.base import BaseAdapter, detect_access_restriction
from src.models import AdapterFetchResult, CompanyConfig, CompanyHealth, ExtractionStatus, RawJob, ValidationStatus


def extract_smartrecruiters_company(url: str) -> Optional[str]:
    if not url:
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]
    if "smartrecruiters.com" in host and parts:
        if "companies" in parts:
            idx = parts.index("companies")
            return parts[idx + 1] if idx + 1 < len(parts) else None
        return parts[0]
    return None


class SmartRecruitersAdapter(BaseAdapter):
    name = "smartrecruiters"
    platform = "smartrecruiters"

    async def fetch_jobs(
        self,
        company: CompanyConfig,
        health: Optional[CompanyHealth] = None,
    ) -> AdapterFetchResult:
        t0 = time.monotonic()
        slug = extract_smartrecruiters_company(company.api_url or company.jobs_url or company.career_url)
        if not slug:
            return self.build_error_result(company, ExtractionStatus.INVALID_CAREER_URL, "Missing SmartRecruiters company identifier")

        base_api = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
        jobs: List[RawJob] = []
        offset = 0
        limit = 100
        pagination_tested = False
        pagination_complete = True
        last_status = 200

        while True:
            try:
                resp = await self.request("GET", base_api, params={"offset": offset, "limit": limit})
            except Exception as exc:
                if jobs:
                    pagination_complete = False
                    break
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

            content = data.get("content", [])
            for item in content:
                loc_obj = item.get("location") or {}
                loc_parts = [loc_obj.get("city", ""), loc_obj.get("region", ""), loc_obj.get("country", "")]
                loc = ", ".join(p for p in loc_parts if p)
                work_mode = "Remote" if loc_obj.get("remote") else ""
                job_id = str(item.get("id", ""))
                ref_url = f"https://jobs.smartrecruiters.com/{slug}/{job_id}" if job_id else ""
                jobs.append(
                    RawJob(
                        external_job_id=job_id,
                        title=item.get("name", "").strip(),
                        description=f"{item.get('department', {}).get('label', '')} {item.get('experienceLevel', {}).get('label', '')}".strip(),
                        location=loc,
                        work_mode=work_mode,
                        employment_type=(item.get("typeOfEmployment") or {}).get("label", ""),
                        job_url=ref_url,
                        apply_url=ref_url,
                        posted_at=item.get("releasedDate"),
                    )
                )

            total_found = int(data.get("totalFound", len(jobs)))
            offset += len(content)
            if offset >= total_found or not content or offset >= 500:
                pagination_tested = True
                break
            pagination_tested = True

        elapsed = (time.monotonic() - t0) * 1000
        status = ExtractionStatus.SUCCESS if jobs else ExtractionStatus.SUCCESS_ZERO_VACANCIES
        if not pagination_complete:
            status = ExtractionStatus.INCOMPLETE_PAGINATION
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
            pagination_complete=pagination_complete,
            resolved_url=base_api,
        )
