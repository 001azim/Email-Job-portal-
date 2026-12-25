"""Career portal discovery and live validation across the company registry."""

from __future__ import annotations

import logging
import re
from typing import Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from src.adapters.base import DEFAULT_HEADERS, DomainRateLimiter, detect_access_restriction, is_safe_public_url
from src.adapters.registry import detect_ats_from_url, get_adapter
from src.models import AdapterFetchResult, CompanyConfig, ExtractionStatus, ValidationStatus

logger = logging.getLogger(__name__)

CAREER_LINK_KEYWORDS = (
    "career",
    "careers",
    "jobs",
    "job-openings",
    "openings",
    "open-positions",
    "current-openings",
    "join-us",
    "work-with-us",
    "hiring",
    "vacancies",
)

ATS_HOST_PATTERNS = (
    "greenhouse.io",
    "lever.co",
    "smartrecruiters.com",
    "workable.com",
    "myworkdayjobs.com",
    "myworkdaysite.com",
    "zohorecruit",
    "jobvite.com",
    "icims.com",
    "successfactors",
    "oraclecloud.com",
    "taleo.net",
    "pyjamahr",
    "jobsoid",
    "darwinbox",
    "freshteam.com",
)


async def discover_and_validate_company(
    company: CompanyConfig,
    client: httpx.AsyncClient,
    rate_limiter: DomainRateLimiter,
) -> Tuple[CompanyConfig, AdapterFetchResult]:
    """Discover career/jobs URL & ATS platform if needed, then validate extraction."""
    updated = company.model_copy(deep=True)

    # Step 1: If no jobs_url or ats_type is auto, inspect career_url / website for ATS links/iframes/RSS
    inspect_url = updated.jobs_url or updated.career_url or updated.website
    if not inspect_url:
        updated.listing_validation_status = ValidationStatus.CAREER_PAGE_NOT_FOUND.value
        updated.enabled = False
        updated.failure_reason = "No website or career URL provided"
        res = AdapterFetchResult(
            company_id=updated.id,
            platform="unknown",
            adapter_name="none",
            extraction_status=ExtractionStatus.PORTAL_NOT_DISCOVERED,
            validation_status=ValidationStatus.CAREER_PAGE_NOT_FOUND,
            error_message=updated.failure_reason,
        )
        return updated, res

    # If career_url exists and jobs_url is empty, probe career_url (or website if career_url is empty)
    if not updated.jobs_url or updated.ats_type == "auto":
        probe_target = updated.jobs_url or updated.career_url or updated.website
        ok, reason = is_safe_public_url(probe_target)
        if not ok:
            updated.listing_validation_status = ValidationStatus.CAREER_PAGE_NOT_FOUND.value
            updated.enabled = False
            updated.failure_reason = f"Unsafe URL: {reason}"
            return updated, AdapterFetchResult(
                company_id=updated.id,
                platform="unknown",
                adapter_name="none",
                extraction_status=ExtractionStatus.INVALID_CAREER_URL,
                validation_status=ValidationStatus.CAREER_PAGE_NOT_FOUND,
                error_message=updated.failure_reason,
            )

        try:
            await rate_limiter.wait(probe_target)
            resp = await client.get(probe_target, headers=DEFAULT_HEADERS, follow_redirects=True)
            final_url = str(resp.url)
            detected = detect_ats_from_url(final_url)
            if detected != "auto":
                updated.ats_type = detected
                updated.adapter = detected
                updated.jobs_url = final_url

            if resp.status_code == 200:
                soup = BeautifulSoup(resp.text, "lxml")
                _extract_portal_hints(soup, final_url, updated)
            elif resp.status_code == 404 and updated.website and probe_target != updated.website:
                # Try homepage to find actual careers link
                await rate_limiter.wait(updated.website)
                home_resp = await client.get(updated.website, headers=DEFAULT_HEADERS, follow_redirects=True)
                if home_resp.status_code == 200:
                    home_soup = BeautifulSoup(home_resp.text, "lxml")
                    _extract_portal_hints(home_soup, str(home_resp.url), updated)
        except Exception as exc:
            logger.debug("Discovery probe error for %s: %s", updated.id, exc)

    # Step 2: Run the selected adapter to validate actual extraction
    adapter = get_adapter(updated, client, rate_limiter)
    result = await adapter.fetch_jobs(updated)

    updated.adapter = result.adapter_name
    if result.platform != "unknown":
        updated.ats_type = result.platform
    updated.listing_validation_status = result.validation_status.value
    updated.pagination_tested = result.pagination_tested
    updated.extracted_count = len(result.jobs)
    updated.failure_reason = result.error_message
    updated.enabled = result.validation_status in {
        ValidationStatus.VERIFIED_WORKING,
        ValidationStatus.VERIFIED_NO_OPENINGS,
        ValidationStatus.PARTIALLY_WORKING,
    }
    return updated, result


def _extract_portal_hints(soup: BeautifulSoup, base_url: str, company: CompanyConfig) -> None:
    """Scan links, iframes, and RSS feeds for ATS portals or job listing pages."""
    # Check RSS/Atom feeds
    for link in soup.find_all("link", attrs={"type": re.compile(r"rss|atom", re.I)}):
        href = link.get("href")
        if href and not company.rss_url:
            company.rss_url = urljoin(base_url, href)

    # Check iframes for embedded ATS boards (Greenhouse, Lever, Zoho, Workable, etc.)
    for iframe in soup.find_all("iframe", src=True):
        src = urljoin(base_url, iframe["src"])
        ats = detect_ats_from_url(src)
        if ats != "auto":
            company.ats_type = ats
            company.adapter = ats
            company.jobs_url = src
            return

    # Check anchor links for ATS domains or job listing subpages
    best_job_link: Optional[str] = None
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        full_url = urljoin(base_url, href)
        lower_url = full_url.lower()
        text = a.get_text(" ", strip=True).lower()

        if any(marker in text for marker in ("job alert", "subscribe", "alert")):
            if not company.native_alert_url:
                company.native_alert_url = full_url

        if any(host in lower_url for host in ATS_HOST_PATTERNS):
            ats = detect_ats_from_url(full_url)
            company.ats_type = ats
            company.adapter = ats
            company.jobs_url = full_url
            return

        if not company.jobs_url and any(kw in lower_url or kw in text for kw in CAREER_LINK_KEYWORDS):
            if any(sub in lower_url for sub in ("openings", "jobs", "positions", "vacancies", "search")):
                best_job_link = full_url

    if best_job_link and not company.jobs_url:
        company.jobs_url = best_job_link
