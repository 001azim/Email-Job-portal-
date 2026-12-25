"""Tests for ATS response parsing, JSON-LD/HTML extraction, pagination, and SSRF guard."""

from __future__ import annotations

import json
import pytest
import httpx

from src.adapters.base import DomainRateLimiter, is_safe_public_url
from src.adapters.generic_html import GenericHTMLAdapter
from src.adapters.greenhouse import GreenhouseAdapter
from src.adapters.smartrecruiters import SmartRecruitersAdapter
from src.models import CompanyConfig, ExtractionStatus


def test_ssrf_blocks_private_and_local_urls():
    assert is_safe_public_url("http://127.0.0.1:8080/jobs")[0] is False
    assert is_safe_public_url("http://169.254.169.254/latest/meta-data")[0] is False
    assert is_safe_public_url("http://localhost:3000")[0] is False
    assert is_safe_public_url("file:///etc/passwd")[0] is False
    assert is_safe_public_url("https://boards.greenhouse.io/acme")[0] is True


@pytest.mark.asyncio
async def test_greenhouse_adapter_parses_mock_api():
    payload = {
        "jobs": [
            {
                "id": 101,
                "title": "Salesforce Developer",
                "location": {"name": "Bengaluru, India"},
                "absolute_url": "https://boards.greenhouse.io/acme/jobs/101",
                "content": "<p>Apex and LWC required</p>",
                "updated_at": "2026-12-20T10:00:00Z",
            }
        ]
    }
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=payload))
    async with httpx.AsyncClient(transport=transport) as client:
        adapter = GreenhouseAdapter(client, DomainRateLimiter(0.0))
        comp = CompanyConfig(id="acme", name="Acme", jobs_url="https://boards.greenhouse.io/acme", ats_type="greenhouse")
        res = await adapter.fetch_jobs(comp)
        assert res.extraction_status == ExtractionStatus.SUCCESS
        assert len(res.jobs) == 1
        assert res.jobs[0].title == "Salesforce Developer"
        assert "Apex and LWC" in res.jobs[0].description


@pytest.mark.asyncio
async def test_smartrecruiters_pagination():
    def handler(req: httpx.Request) -> httpx.Response:
        offset = int(req.url.params.get("offset", "0"))
        if offset == 0:
            return httpx.Response(
                200,
                json={
                    "totalFound": 2,
                    "content": [{"id": "1", "name": "Salesforce Developer", "location": {"city": "Hyderabad"}}],
                },
            )
        return httpx.Response(
            200,
            json={
                "totalFound": 2,
                "content": [{"id": "2", "name": "LWC Engineer", "location": {"city": "Chennai"}}],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        adapter = SmartRecruitersAdapter(client, DomainRateLimiter(0.0))
        comp = CompanyConfig(id="sr", name="SR", jobs_url="https://careers.smartrecruiters.com/sr", ats_type="smartrecruiters")
        res = await adapter.fetch_jobs(comp)
        assert res.pagination_tested is True
        assert len(res.jobs) == 2


def test_generic_html_extracts_json_ld_and_rss():
    html_doc = """
    <html><head>
    <script type="application/ld+json">
    {"@context":"https://schema.org","@type":"JobPosting","title":"Salesforce Technical Consultant","description":"Apex, LWC, SOQL","url":"https://example.com/j1","jobLocation":{"@type":"Place","address":{"addressLocality":"Chennai","addressRegion":"Tamil Nadu","addressCountry":"IN"}}}
    </script>
    </head><body></body></html>
    """
    adapter = GenericHTMLAdapter(httpx.AsyncClient(), DomainRateLimiter(0.0))
    jobs, _ = adapter.extract_jobs_from_html(html_doc, "https://example.com/careers")
    assert len(jobs) == 1
    assert jobs[0].title == "Salesforce Technical Consultant"
    assert "Chennai" in jobs[0].location

    rss_doc = """<?xml version="1.0"?><rss><channel><item><title>Apex Developer</title><link>https://example.com/j2</link><description>LWC</description></item></channel></rss>"""
    rss_jobs = adapter.parse_rss_or_atom(rss_doc, "https://example.com/feed")
    assert len(rss_jobs) == 1
    assert rss_jobs[0].title == "Apex Developer"
