"""Generic HTML, JSON-LD JobPosting, and RSS/Atom feed adapter."""

from __future__ import annotations

import json
import re
import time
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from src.adapters.base import BaseAdapter, clean_html_text, detect_access_restriction
from src.models import AdapterFetchResult, CompanyConfig, CompanyHealth, ExtractionStatus, RawJob, ValidationStatus

JOB_LINK_KEYWORDS = (
    "developer",
    "engineer",
    "salesforce",
    "consultant",
    "architect",
    "analyst",
    "lwc",
    "apex",
    "sfdc",
    "software",
    "programmer",
    "associate",
    "trainee",
    "intern",
    "technical",
    "manager",
    "lead",
    "qa",
    "tester",
)

NON_JOB_LINK_TEXT = {
    "apply",
    "apply now",
    "read more",
    "view details",
    "learn more",
    "careers",
    "home",
    "about",
    "about us",
    "contact",
    "contact us",
    "privacy policy",
    "terms",
    "login",
    "sign in",
    "submit",
    "join us",
}

CONTACT_ONLY_MARKERS = (
    "send your resume",
    "send your cv",
    "drop your resume",
    "email your resume",
    "share your resume",
    "careers@",
    "hr@",
    "jobs@",
    "recruitment@",
)


class GenericHTMLAdapter(BaseAdapter):
    name = "generic_html"
    platform = "custom_html"

    async def fetch_jobs(
        self,
        company: CompanyConfig,
        health: Optional[CompanyHealth] = None,
    ) -> AdapterFetchResult:
        t0 = time.monotonic()
        target_url = company.jobs_url or company.career_url or company.website
        if not target_url:
            return self.build_error_result(company, ExtractionStatus.PORTAL_NOT_DISCOVERED, "No career or jobs URL configured")

        try:
            resp = await self.request(
                "GET",
                target_url,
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

        if resp.status_code >= 400:
            return self.build_error_result(
                company,
                ExtractionStatus.INVALID_CAREER_URL,
                f"HTTP {resp.status_code} at {target_url}",
                resp.status_code,
                elapsed,
            )

        content_type = (resp.headers.get("content-type") or "").lower()
        body = resp.text

        # 1. RSS / Atom feed support
        if "xml" in content_type or body.lstrip().startswith("<?xml") or "<rss" in body[:500].lower():
            rss_jobs = self.parse_rss_or_atom(body, str(resp.url))
            if rss_jobs:
                return AdapterFetchResult(
                    company_id=company.id,
                    platform="rss",
                    adapter_name=self.name,
                    jobs=rss_jobs,
                    extraction_status=ExtractionStatus.SUCCESS,
                    validation_status=ValidationStatus.VERIFIED_WORKING,
                    http_status=resp.status_code,
                    response_time_ms=elapsed,
                    pagination_tested=True,
                    etag=resp.headers.get("ETag"),
                    last_modified=resp.headers.get("Last-Modified"),
                    resolved_url=str(resp.url),
                )

        # 2. JSON-LD JobPosting extraction
        jobs, soup = self.extract_jobs_from_html(body, str(resp.url))

        # 3. Check if contact-only when 0 jobs found
        if not jobs:
            page_text = soup.get_text(" ", strip=True).lower()
            has_mailto = bool(soup.select('a[href^="mailto:"]'))
            if has_mailto and any(m in page_text for m in CONTACT_ONLY_MARKERS):
                return AdapterFetchResult(
                    company_id=company.id,
                    platform=self.platform,
                    adapter_name=self.name,
                    jobs=[],
                    extraction_status=ExtractionStatus.CONTACT_ONLY,
                    validation_status=ValidationStatus.CONTACT_ONLY,
                    http_status=resp.status_code,
                    response_time_ms=elapsed,
                    error_message="Contact-only career page (resume email/form).",
                    resolved_url=str(resp.url),
                )

            if self._looks_like_js_shell(soup, page_text):
                return AdapterFetchResult(
                    company_id=company.id,
                    platform=self.platform,
                    adapter_name=self.name,
                    jobs=[],
                    extraction_status=ExtractionStatus.UNSUPPORTED_PLATFORM,
                    validation_status=ValidationStatus.UNSUPPORTED,
                    http_status=resp.status_code,
                    response_time_ms=elapsed,
                    error_message="JavaScript-rendered career portal without static HTML or public JSON-LD.",
                    resolved_url=str(resp.url),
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
            resolved_url=str(resp.url),
        )

    def extract_jobs_from_html(self, html: str, base_url: str) -> Tuple[List[RawJob], BeautifulSoup]:
        soup = BeautifulSoup(html, "lxml")
        jobs = self._extract_json_ld_jobs(soup, base_url)
        if jobs:
            return jobs, soup
        return self._extract_semantic_html_jobs(soup, base_url), soup

    def _extract_json_ld_jobs(self, soup: BeautifulSoup, base_url: str) -> List[RawJob]:
        jobs: List[RawJob] = []
        for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
            raw_json = script.string or script.get_text() or ""
            if not raw_json.strip():
                continue
            try:
                data = json.loads(raw_json)
            except Exception:
                continue
            items = data if isinstance(data, list) else [data]
            for obj in items:
                if not isinstance(obj, dict):
                    continue
                if "@graph" in obj and isinstance(obj["@graph"], list):
                    items.extend(x for x in obj["@graph"] if isinstance(x, dict))
                    continue
                if obj.get("@type") != "JobPosting":
                    continue
                title = (obj.get("title") or "").strip()
                if not title:
                    continue
                loc = self._parse_json_ld_location(obj.get("jobLocation"))
                job_url = self.resolve_link(base_url, obj.get("url") or "") or base_url
                jobs.append(
                    RawJob(
                        external_job_id=str((obj.get("identifier") or {}).get("value", "") if isinstance(obj.get("identifier"), dict) else obj.get("identifier") or ""),
                        title=title,
                        description=clean_html_text(obj.get("description", "")),
                        location=loc,
                        employment_type=str(obj.get("employmentType") or ""),
                        job_url=job_url,
                        apply_url=job_url,
                        posted_at=obj.get("datePosted"),
                    )
                )
        return jobs

    @staticmethod
    def _parse_json_ld_location(job_loc: Any) -> str:
        if isinstance(job_loc, list) and job_loc:
            job_loc = job_loc[0]
        if isinstance(job_loc, dict):
            addr = job_loc.get("address") or {}
            if isinstance(addr, dict):
                parts = [addr.get("addressLocality", ""), addr.get("addressRegion", ""), addr.get("addressCountry", "")]
                return ", ".join(p for p in parts if p)
            if isinstance(addr, str):
                return addr
        return ""

    def _extract_semantic_html_jobs(self, soup: BeautifulSoup, base_url: str) -> List[RawJob]:
        jobs: List[RawJob] = []
        seen_keys: set[str] = set()

        # Look for common job listing containers first
        selectors = [
            "[class*='job-card']",
            "[class*='job-item']",
            "[class*='job-listing']",
            "[class*='opening']",
            "[class*='position']",
            "[class*='career-item']",
            "[class*='vacancy']",
            "article",
            "tr",
            "li",
        ]
        for sel in selectors:
            for node in soup.select(sel):
                heading = node.find(["h1", "h2", "h3", "h4", "a"])
                if not heading:
                    continue
                title = clean_html_text(heading.get_text(" ", strip=True))
                if not self._is_plausible_job_title(title):
                    continue
                link_tag = heading if heading.name == "a" else node.find("a", href=True)
                href = link_tag.get("href", "") if link_tag else ""
                job_url = self.resolve_link(base_url, href) if href and not href.startswith("#") else base_url
                key = f"{title.lower()}::{job_url}"
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                desc = clean_html_text(node.get_text(" ", strip=True))
                jobs.append(
                    RawJob(
                        title=title,
                        description=desc[:1500],
                        location=self._guess_location_from_text(desc),
                        job_url=job_url,
                        apply_url=job_url,
                    )
                )
            if len(jobs) >= 3:
                break

        # Fallback: direct links with strong job title keywords
        if not jobs:
            for a_tag in soup.find_all("a", href=True):
                title = clean_html_text(a_tag.get_text(" ", strip=True))
                if not self._is_plausible_job_title(title):
                    continue
                href = a_tag["href"]
                if href.startswith(("mailto:", "tel:", "javascript:", "#")):
                    continue
                job_url = self.resolve_link(base_url, href)
                key = f"{title.lower()}::{job_url}"
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                jobs.append(RawJob(title=title, description=title, job_url=job_url, apply_url=job_url))

        return jobs

    @staticmethod
    def _is_plausible_job_title(text: str) -> bool:
        if not text or len(text) < 5 or len(text) > 120:
            return False
        lower = text.lower().strip()
        if lower in NON_JOB_LINK_TEXT:
            return False
        if len(lower.split()) > 12:
            return False
        return any(kw in lower for kw in JOB_LINK_KEYWORDS)

    @staticmethod
    def _guess_location_from_text(text: str) -> str:
        cities = (
            "Chennai", "Bengaluru", "Bangalore", "Hyderabad", "Coimbatore",
            "Kochi", "Cochin", "Trivandrum", "Thiruvananthapuram", "Madurai",
            "Trichy", "Mysuru", "Mysore", "Salem", "Remote", "India",
        )
        found = [c for c in cities if re.search(r"\b" + c + r"\b", text, re.IGNORECASE)]
        return ", ".join(dict.fromkeys(found))

    @staticmethod
    def _looks_like_js_shell(soup: BeautifulSoup, page_text: str) -> bool:
        if len(page_text) < 120 and soup.find(id=re.compile(r"^(root|app|__next)$")):
            return True
        if "enable javascript" in page_text and len(page_text) < 400:
            return True
        return False

    def parse_rss_or_atom(self, xml_text: str, base_url: str) -> List[RawJob]:
        jobs: List[RawJob] = []
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return jobs

        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            if not title:
                continue
            link = (item.findtext("link") or base_url).strip()
            desc = clean_html_text(item.findtext("description") or "")
            pub = (item.findtext("pubDate") or "").strip() or None
            guid = (item.findtext("guid") or "").strip()
            jobs.append(
                RawJob(
                    external_job_id=guid,
                    title=title,
                    description=desc,
                    job_url=link,
                    apply_url=link,
                    posted_at=pub,
                )
            )
        return jobs
