"""Base adapter with SSRF protection, rate limiting, conditional requests, and retries."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import time
from abc import ABC, abstractmethod
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from src.models import AdapterFetchResult, CompanyConfig, CompanyHealth, ExtractionStatus, ValidationStatus

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; SalesforceJobRadar/1.0; +https://github.com/salesforce-job-radar)",
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
}

CAPTCHA_MARKERS = (
    "cf-turnstile",
    "g-recaptcha",
    "hcaptcha",
    "verify you are human",
    "attention required! | cloudflare",
    "just a moment...",
    "bot detection",
    "access to this page has been denied",
)


class SSRFError(ValueError):
    """Raised when a URL points to an unsafe or private-network target."""


def is_safe_public_url(url: str, resolve_dns: bool = False) -> Tuple[bool, str]:
    """Validate URL scheme and reject local/private/link-local/reserved addresses."""
    if not url or not isinstance(url, str):
        return False, "Empty URL"
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        return False, f"Unsafe scheme: {parsed.scheme}"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "Missing hostname"
    if host in {"localhost", "localhost.localdomain", "0.0.0.0"} or host.endswith(".local") or host.endswith(".internal"):
        return False, f"Disallowed local host: {host}"

    # Check literal IP
    try:
        ip_obj = ipaddress.ip_address(host)
        if _is_disallowed_ip(ip_obj):
            return False, f"Disallowed IP address: {host}"
        return True, ""
    except ValueError:
        pass

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, None)
            for info in infos:
                addr = info[4][0]
                ip_obj = ipaddress.ip_address(addr)
                if _is_disallowed_ip(ip_obj):
                    return False, f"Host {host} resolved to disallowed IP {addr}"
        except socket.gaierror:
            return False, f"DNS resolution failed for {host}"

    return True, ""


def _is_disallowed_ip(ip_obj: ipaddress._BaseAddress) -> bool:
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def clean_html_text(html_or_text: str) -> str:
    """Safely strip HTML tags and normalize whitespace."""
    if not html_or_text:
        return ""
    if "<" not in html_or_text and ">" not in html_or_text:
        return re.sub(r"\s+", " ", html_or_text).strip()
    soup = BeautifulSoup(html_or_text, "lxml")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text(separator=" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def detect_access_restriction(status_code: int, body_text: str) -> Optional[ExtractionStatus]:
    if status_code == 429:
        return ExtractionStatus.RATE_LIMITED
    if status_code in (401, 403):
        lower = body_text[:4000].lower()
        if any(m in lower for m in CAPTCHA_MARKERS):
            return ExtractionStatus.CAPTCHA_OR_RESTRICTED
        return ExtractionStatus.ACCESS_DENIED
    lower = body_text[:4000].lower()
    if any(m in lower for m in CAPTCHA_MARKERS):
        return ExtractionStatus.CAPTCHA_OR_RESTRICTED
    return None


class DomainRateLimiter:
    """Per-domain minimum interval rate limiter."""

    def __init__(self, min_interval_seconds: float = 1.5) -> None:
        self.min_interval = min_interval_seconds
        self._locks: Dict[str, asyncio.Lock] = {}
        self._last_request: Dict[str, float] = {}

    async def wait(self, url: str) -> None:
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return
        lock = self._locks.setdefault(host, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            last = self._last_request.get(host, 0.0)
            wait_for = self.min_interval - (now - last)
            if wait_for > 0:
                await asyncio.sleep(wait_for)
            self._last_request[host] = time.monotonic()


class BaseAdapter(ABC):
    """Abstract base class for all recruitment platform adapters."""

    name: str = "base"
    platform: str = "unknown"

    def __init__(
        self,
        client: httpx.AsyncClient,
        rate_limiter: Optional[DomainRateLimiter] = None,
        max_retries: int = 2,
        backoff_base: float = 1.5,
    ) -> None:
        self.client = client
        self.rate_limiter = rate_limiter or DomainRateLimiter()
        self.max_retries = max_retries
        self.backoff_base = backoff_base

    @abstractmethod
    async def fetch_jobs(
        self,
        company: CompanyConfig,
        health: Optional[CompanyHealth] = None,
    ) -> AdapterFetchResult:
        """Fetch and normalize jobs for the given company."""

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
    ) -> httpx.Response:
        """Execute an SSRF-checked, rate-limited HTTP request with Retry-After & backoff."""
        ok, reason = is_safe_public_url(url)
        if not ok:
            raise SSRFError(reason)

        req_headers = dict(DEFAULT_HEADERS)
        if headers:
            req_headers.update(headers)
        if etag:
            req_headers["If-None-Match"] = etag
        if last_modified:
            req_headers["If-Modified-Since"] = last_modified

        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            await self.rate_limiter.wait(url)
            try:
                resp = await self.client.request(
                    method,
                    url,
                    headers=req_headers,
                    params=params,
                    json=json_body,
                    follow_redirects=True,
                )
                # Validate final redirected URL against SSRF
                final_ok, final_reason = is_safe_public_url(str(resp.url))
                if not final_ok:
                    raise SSRFError(f"Unsafe redirect target: {final_reason}")

                if resp.status_code == 429 or resp.status_code >= 500:
                    if attempt < self.max_retries:
                        retry_after = resp.headers.get("Retry-After")
                        delay = float(retry_after) if retry_after and retry_after.isdigit() else self.backoff_base * (2**attempt)
                        await asyncio.sleep(min(delay, 15.0))
                        continue
                return resp
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(self.backoff_base * (2**attempt))
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def build_error_result(
        self,
        company: CompanyConfig,
        status: ExtractionStatus,
        error_message: str,
        http_status: Optional[int] = None,
        response_time_ms: float = 0.0,
    ) -> AdapterFetchResult:
        val_map = {
            ExtractionStatus.RATE_LIMITED: ValidationStatus.RATE_LIMITED,
            ExtractionStatus.ACCESS_DENIED: ValidationStatus.BLOCKED,
            ExtractionStatus.CAPTCHA_OR_RESTRICTED: ValidationStatus.BLOCKED,
            ExtractionStatus.CONTACT_ONLY: ValidationStatus.CONTACT_ONLY,
            ExtractionStatus.INVALID_CAREER_URL: ValidationStatus.CAREER_PAGE_NOT_FOUND,
            ExtractionStatus.PORTAL_NOT_DISCOVERED: ValidationStatus.CAREER_PAGE_NOT_FOUND,
            ExtractionStatus.UNSUPPORTED_PLATFORM: ValidationStatus.UNSUPPORTED,
        }
        return AdapterFetchResult(
            company_id=company.id,
            platform=self.platform,
            adapter_name=self.name,
            jobs=[],
            extraction_status=status,
            validation_status=val_map.get(status, ValidationStatus.NOT_TESTED),
            http_status=http_status,
            response_time_ms=response_time_ms,
            error_message=error_message,
        )

    @staticmethod
    def resolve_link(base_url: str, href: str) -> str:
        if not href:
            return ""
        return urljoin(base_url, href.strip())
