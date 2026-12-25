"""Tests for matching engine: titles, skills, experience, location, exclusions."""

from __future__ import annotations

from src.config_loader import load_filters
from src.matcher import JobMatcher
from src.models import MatchClassification, RawJob


def _matcher() -> JobMatcher:
    return JobMatcher(load_filters())


def test_exact_salesforce_developer_chennai_high_score():
    m = _matcher()
    job = RawJob(
        title="Salesforce Developer",
        description="Looking for 1-3 years experience in Apex, LWC, SOQL, SOSL, Salesforce Flows, REST API, and Git.",
        location="Chennai, Tamil Nadu",
    )
    res = m.evaluate(job)
    assert res.score >= 80
    assert res.classification == MatchClassification.EXCELLENT
    assert res.should_notify is True
    assert "apex" in res.extracted_skills
    assert "lwc" in res.extracted_skills


def test_generic_swe_title_with_salesforce_jd_matches():
    m = _matcher()
    job = RawJob(
        title="Software Engineer",
        description="Build enterprise CRM integrations using Salesforce Platform, Apex Triggers, LWC, OAuth 2.0, and JavaScript. 2+ years experience.",
        location="Bengaluru",
    )
    res = m.evaluate(job)
    assert res.score >= 65
    assert res.should_notify is True


def test_excludes_sales_and_admin_only_and_over_4_years():
    m = _matcher()
    sales_job = RawJob(title="Sales Executive", description="B2B software sales in Chennai", location="Chennai")
    admin_job = RawJob(title="Salesforce Administrator", description="Manage profiles and permissions", location="Hyderabad")
    senior_job = RawJob(title="Salesforce Developer", description="Minimum 6+ years of Apex and LWC experience required.", location="Bengaluru")

    assert m.evaluate(sales_job).classification == MatchClassification.EXCLUDED
    assert m.evaluate(admin_job).classification == MatchClassification.EXCLUDED
    assert m.evaluate(senior_job).classification == MatchClassification.EXCLUDED


def test_missing_experience_and_salary_not_rejected():
    m = _matcher()
    job = RawJob(
        title="Associate Salesforce Developer",
        description="Work on Apex and Lightning Web Components (LWC) in Hyderabad.",
        location="Hyderabad",
    )
    res = m.evaluate(job)
    assert res.score >= 65
    assert res.experience_min is None
    assert res.should_notify is True


def test_stretch_3_to_4_years_included_as_potential_or_good():
    m = _matcher()
    job = RawJob(
        title="Salesforce Engineer",
        description="3-4 years experience with Apex, LWC, SOQL, Queueable Apex, Batch Apex, REST API.",
        location="Coimbatore",
    )
    res = m.evaluate(job)
    assert res.score >= 65
    assert res.experience_min == 3.0


def test_india_wide_location_labeled():
    m = _matcher()
    job = RawJob(
        title="Salesforce Developer",
        description="Apex, LWC, SOQL, Salesforce Flows. 2 years experience.",
        location="India",
    )
    res = m.evaluate(job)
    assert res.india_wide_unspecified is True
    assert "India (Unspecified City)" in res.matched_locations
