"""Adapter registry mapping ATS types and URLs to concrete adapter classes."""

from __future__ import annotations

from typing import Dict, Type

import httpx

from src.adapters.base import BaseAdapter, DomainRateLimiter
from src.adapters.generic_html import GenericHTMLAdapter
from src.adapters.greenhouse import GreenhouseAdapter
from src.adapters.lever import LeverAdapter
from src.adapters.oracle_hcm import OracleHCMAdapter
from src.adapters.smartrecruiters import SmartRecruitersAdapter
from src.adapters.specialized_boards import (
    DarwinboxAdapter,
    FreshteamAdapter,
    ICIMSAdapter,
    JobsoidAdapter,
    JobviteAdapter,
    PhenomAdapter,
    PyjamaHRAdapter,
    SuccessFactorsAdapter,
    ZohoRecruitAdapter,
)
from src.adapters.workable import WorkableAdapter
from src.adapters.workday import WorkdayAdapter
from src.models import CompanyConfig

ADAPTER_MAP: Dict[str, Type[BaseAdapter]] = {
    "greenhouse": GreenhouseAdapter,
    "lever": LeverAdapter,
    "smartrecruiters": SmartRecruitersAdapter,
    "workable": WorkableAdapter,
    "workday": WorkdayAdapter,
    "oracle_recruiting": OracleHCMAdapter,
    "oracle_hcm": OracleHCMAdapter,
    "zoho_recruit": ZohoRecruitAdapter,
    "jobvite": JobviteAdapter,
    "pyjamahr": PyjamaHRAdapter,
    "jobsoid": JobsoidAdapter,
    "successfactors": SuccessFactorsAdapter,
    "icims": ICIMSAdapter,
    "phenom": PhenomAdapter,
    "darwinbox": DarwinboxAdapter,
    "freshteam": FreshteamAdapter,
    "custom_html": GenericHTMLAdapter,
    "generic_html": GenericHTMLAdapter,
    "auto": GenericHTMLAdapter,
}


def detect_ats_from_url(url: str) -> str:
    u = (url or "").lower()
    if "greenhouse.io" in u:
        return "greenhouse"
    if "lever.co" in u:
        return "lever"
    if "smartrecruiters.com" in u:
        return "smartrecruiters"
    if "workable.com" in u:
        return "workable"
    if "myworkdayjobs.com" in u or "myworkdaysite.com" in u:
        return "workday"
    if "oraclecloud.com" in u or "taleo.net" in u:
        return "oracle_recruiting"
    if "zohorecruit" in u:
        return "zoho_recruit"
    if "jobvite.com" in u:
        return "jobvite"
    if "pyjamahr" in u:
        return "pyjamahr"
    if "jobsoid" in u:
        return "jobsoid"
    if "successfactors" in u or "jobs.sap.com" in u:
        return "successfactors"
    if "icims.com" in u:
        return "icims"
    if "phenom" in u:
        return "phenom"
    if "darwinbox" in u:
        return "darwinbox"
    if "freshteam.com" in u:
        return "freshteam"
    return "auto"


def get_adapter(
    company: CompanyConfig,
    client: httpx.AsyncClient,
    rate_limiter: DomainRateLimiter,
    max_retries: int = 2,
    backoff_base: float = 1.5,
) -> BaseAdapter:
    key = (company.adapter or company.ats_type or "auto").strip().lower()
    if key == "auto":
        key = detect_ats_from_url(company.api_url or company.jobs_url or company.career_url)
    cls = ADAPTER_MAP.get(key, GenericHTMLAdapter)
    return cls(client=client, rate_limiter=rate_limiter, max_retries=max_retries, backoff_base=backoff_base)


def list_supported_adapters() -> list[str]:
    return sorted(ADAPTER_MAP.keys())
