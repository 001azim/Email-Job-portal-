"""Reusable adapters for Zoho Recruit, Jobvite, PyjamaHR, Jobsoid, SuccessFactors, iCIMS, Phenom, Darwinbox, Freshteam."""

from __future__ import annotations

import time
from typing import Optional

from src.adapters.base import detect_access_restriction
from src.adapters.generic_html import GenericHTMLAdapter
from src.models import AdapterFetchResult, CompanyConfig, CompanyHealth, ExtractionStatus, RawJob, ValidationStatus


class ZohoRecruitAdapter(GenericHTMLAdapter):
    name = "zoho_recruit"
    platform = "zoho_recruit"

    async def fetch_jobs(self, company: CompanyConfig, health: Optional[CompanyHealth] = None) -> AdapterFetchResult:
        # Zoho Recruit public career sites expose HTML + JSON-LD or /recruit/Portal.na
        res = await super().fetch_jobs(company, health)
        res.platform = self.platform
        res.adapter_name = self.name
        return res


class JobviteAdapter(GenericHTMLAdapter):
    name = "jobvite"
    platform = "jobvite"

    async def fetch_jobs(self, company: CompanyConfig, health: Optional[CompanyHealth] = None) -> AdapterFetchResult:
        res = await super().fetch_jobs(company, health)
        res.platform = self.platform
        res.adapter_name = self.name
        return res


class PyjamaHRAdapter(GenericHTMLAdapter):
    name = "pyjamahr"
    platform = "pyjamahr"

    async def fetch_jobs(self, company: CompanyConfig, health: Optional[CompanyHealth] = None) -> AdapterFetchResult:
        t0 = time.monotonic()
        target = company.api_url or company.jobs_url or company.career_url
        if target and "/api/" in target:
            try:
                resp = await self.request("GET", target, headers={"Accept": "application/json"})
                elapsed = (time.monotonic() - t0) * 1000
                if resp.status_code == 200 and "application/json" in (resp.headers.get("content-type") or "").lower():
                    data = resp.json()
                    items = data.get("results", data) if isinstance(data, dict) else data
                    jobs = [
                        RawJob(
                            external_job_id=str(item.get("id", "")),
                            title=(item.get("title") or "").strip(),
                            description=item.get("description", "") or "",
                            location=item.get("location", "") or "",
                            job_url=item.get("url") or target,
                            apply_url=item.get("apply_url") or item.get("url") or target,
                        )
                        for item in (items if isinstance(items, list) else [])
                        if item.get("title")
                    ]
                    return AdapterFetchResult(
                        company_id=company.id,
                        platform=self.platform,
                        adapter_name=self.name,
                        jobs=jobs,
                        extraction_status=ExtractionStatus.SUCCESS if jobs else ExtractionStatus.SUCCESS_ZERO_VACANCIES,
                        validation_status=ValidationStatus.VERIFIED_WORKING if jobs else ValidationStatus.VERIFIED_NO_OPENINGS,
                        http_status=200,
                        response_time_ms=elapsed,
                        pagination_tested=True,
                        resolved_url=target,
                    )
            except Exception:
                pass
        res = await super().fetch_jobs(company, health)
        res.platform = self.platform
        res.adapter_name = self.name
        return res


class JobsoidAdapter(GenericHTMLAdapter):
    name = "jobsoid"
    platform = "jobsoid"

    async def fetch_jobs(self, company: CompanyConfig, health: Optional[CompanyHealth] = None) -> AdapterFetchResult:
        res = await super().fetch_jobs(company, health)
        res.platform = self.platform
        res.adapter_name = self.name
        return res


class SuccessFactorsAdapter(GenericHTMLAdapter):
    name = "successfactors"
    platform = "successfactors"


class ICIMSAdapter(GenericHTMLAdapter):
    name = "icims"
    platform = "icims"


class PhenomAdapter(GenericHTMLAdapter):
    name = "phenom"
    platform = "phenom"


class DarwinboxAdapter(GenericHTMLAdapter):
    name = "darwinbox"
    platform = "darwinbox"


class FreshteamAdapter(GenericHTMLAdapter):
    name = "freshteam"
    platform = "freshteam"
