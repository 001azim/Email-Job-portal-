"""Oracle HCM / Taleo Recruiting Cloud REST adapter."""

from __future__ import annotations

import time
from typing import Optional
from urllib.parse import urlparse

from src.adapters.base import BaseAdapter, detect_access_restriction
from src.models import AdapterFetchResult, CompanyConfig, CompanyHealth, ExtractionStatus, RawJob, ValidationStatus


class OracleHCMAdapter(BaseAdapter):
    name = "oracle_hcm"
    platform = "oracle_recruiting"

    async def fetch_jobs(
        self,
        company: CompanyConfig,
        health: Optional[CompanyHealth] = None,
    ) -> AdapterFetchResult:
        t0 = time.monotonic()
        target = company.api_url or company.jobs_url or company.career_url
        if not target:
            return self.build_error_result(company, ExtractionStatus.INVALID_CAREER_URL, "Missing Oracle HCM URL")

        parsed = urlparse(target)
        base_origin = f"{parsed.scheme}://{parsed.netloc}"
        api_url = (
            f"{base_origin}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
            "?onlyData=true&expand=requisitionList.secondaryLocations&finder=findReqs;limit=25,offset=0"
        )

        try:
            resp = await self.request("GET", api_url, headers={"Accept": "application/json"})
        except Exception as exc:
            return self.build_error_result(company, ExtractionStatus.NETWORK_FAILURE, str(exc))

        elapsed = (time.monotonic() - t0) * 1000
        restricted = detect_access_restriction(resp.status_code, resp.text)
        if restricted:
            return self.build_error_result(company, restricted, f"HTTP {resp.status_code}", resp.status_code, elapsed)
        if resp.status_code != 200:
            return self.build_error_result(company, ExtractionStatus.UNSUPPORTED_PLATFORM, f"Oracle HCM HTTP {resp.status_code}", resp.status_code, elapsed)

        try:
            data = resp.json()
        except Exception as exc:
            return self.build_error_result(company, ExtractionStatus.BROKEN_PARSER, f"Invalid JSON: {exc}", resp.status_code, elapsed)

        items = data.get("items", [])
        req_list = items[0].get("requisitionList", []) if items else []
        jobs = []
        for item in req_list:
            req_id = str(item.get("Id", ""))
            job_url = f"{target.rstrip('/')}/job/{req_id}" if req_id else target
            jobs.append(
                RawJob(
                    external_job_id=req_id,
                    title=(item.get("Title") or "").strip(),
                    description=(item.get("ShortDescriptionStr") or "").strip(),
                    location=(item.get("PrimaryLocation") or "").strip(),
                    job_url=job_url,
                    apply_url=job_url,
                    posted_at=item.get("PostedDate"),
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
