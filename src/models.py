"""Core Pydantic data models for Salesforce Job Radar."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class ValidationStatus(str, Enum):
    VERIFIED_WORKING = "VERIFIED_WORKING"
    VERIFIED_NO_OPENINGS = "VERIFIED_NO_OPENINGS"
    PARTIALLY_WORKING = "PARTIALLY_WORKING"
    BLOCKED = "BLOCKED"
    RATE_LIMITED = "RATE_LIMITED"
    CONTACT_ONLY = "CONTACT_ONLY"
    CAREER_PAGE_NOT_FOUND = "CAREER_PAGE_NOT_FOUND"
    UNSUPPORTED = "UNSUPPORTED"
    NOT_TESTED = "NOT_TESTED"


class ExtractionStatus(str, Enum):
    SUCCESS = "SUCCESS"
    SUCCESS_ZERO_VACANCIES = "SUCCESS_ZERO_VACANCIES"
    SUCCESS_NO_MATCHES = "SUCCESS_NO_MATCHES"
    NETWORK_FAILURE = "NETWORK_FAILURE"
    RATE_LIMITED = "RATE_LIMITED"
    ACCESS_DENIED = "ACCESS_DENIED"
    CAPTCHA_OR_RESTRICTED = "CAPTCHA_OR_RESTRICTED"
    INVALID_CAREER_URL = "INVALID_CAREER_URL"
    BROKEN_PARSER = "BROKEN_PARSER"
    INCOMPLETE_PAGINATION = "INCOMPLETE_PAGINATION"
    UNSUPPORTED_PLATFORM = "UNSUPPORTED_PLATFORM"
    CONTACT_ONLY = "CONTACT_ONLY"
    PORTAL_NOT_DISCOVERED = "PORTAL_NOT_DISCOVERED"


class NotificationStatus(str, Enum):
    PENDING = "Pending"
    SENDING = "Sending"
    SENT = "Sent"
    FAILED = "Failed"
    DELIVERY_UNCERTAIN = "Delivery uncertain"
    SKIPPED_BASELINE = "Skipped (baseline)"
    SKIPPED_THRESHOLD = "Skipped (below threshold)"


class MatchClassification(str, Enum):
    EXCELLENT = "Excellent match"
    GOOD = "Good match"
    POTENTIAL = "Potential match"
    EXCLUDED = "Excluded"


class CompanyConfig(BaseModel):
    """Normalized company registry entry."""

    id: str
    name: str
    website: str = ""
    career_url: str = ""
    jobs_url: str = ""
    api_url: Optional[str] = None
    south_india_locations: str = ""
    monitoring_priority: str = "normal"
    ats_type: str = "auto"
    adapter: str = ""
    career_page_status: str = ""
    jobs_page_status: str = ""
    career_source_type: str = ""
    listing_validation_status: str = ValidationStatus.NOT_TESTED.value
    enabled: bool = False
    pagination_tested: bool = False
    extracted_count: int = 0
    failure_reason: Optional[str] = None
    native_alert_url: Optional[str] = None
    rss_url: Optional[str] = None
    discovered_on: Optional[str] = None
    notes: str = ""


class RawJob(BaseModel):
    """Raw job extracted by a platform adapter before matching/normalization."""

    external_job_id: str = ""
    title: str
    description: str = ""
    location: str = ""
    work_mode: str = ""
    employment_type: str = ""
    experience_min: Optional[float] = None
    experience_max: Optional[float] = None
    salary_min: Optional[float] = None
    salary_max: Optional[float] = None
    currency: str = "INR"
    skills: List[str] = Field(default_factory=list)
    job_url: str = ""
    apply_url: str = ""
    posted_at: Optional[str] = None
    raw_metadata: Dict[str, Any] = Field(default_factory=dict)


class JobPosting(BaseModel):
    """Normalized job posting matching Section 16 schema."""

    company_id: str
    company_name: str
    external_job_id: str = ""
    title: str
    description: str = ""
    location: str = ""
    work_mode: str = ""
    employment_type: str = ""
    experience_min: Optional[float] = None
    experience_max: Optional[float] = None
    salary_min: Optional[float] = None
    salary_max: Optional[float] = None
    currency: str = "INR"
    skills: List[str] = Field(default_factory=list)
    job_url: str = ""
    apply_url: str = ""
    career_url: str = ""
    source_platform: str = ""
    posted_at: Optional[str] = None
    first_seen_at: str = ""
    last_seen_at: str = ""
    match_score: int = 0
    match_reasons: List[str] = Field(default_factory=list)
    notification_status: str = NotificationStatus.PENDING.value
    is_active: bool = True

    # Internal helper fields (not required in external JSON export, kept for DB/dedup)
    canonical_key: str = ""
    content_hash: str = ""
    match_classification: str = MatchClassification.EXCLUDED.value

    def to_export_dict(self) -> Dict[str, Any]:
        """Return exact Section 16 normalized schema."""
        return {
            "company_id": self.company_id,
            "company_name": self.company_name,
            "external_job_id": self.external_job_id,
            "title": self.title,
            "description": self.description,
            "location": self.location,
            "work_mode": self.work_mode,
            "employment_type": self.employment_type,
            "experience_min": self.experience_min,
            "experience_max": self.experience_max,
            "salary_min": self.salary_min,
            "salary_max": self.salary_max,
            "currency": self.currency,
            "skills": self.skills,
            "job_url": self.job_url,
            "apply_url": self.apply_url,
            "career_url": self.career_url,
            "source_platform": self.source_platform,
            "posted_at": self.posted_at,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
            "match_score": self.match_score,
            "match_reasons": self.match_reasons,
            "notification_status": self.notification_status,
            "is_active": self.is_active,
        }


class MatchResult(BaseModel):
    """Result of evaluating a job against candidate profile."""

    score: int
    classification: MatchClassification
    should_notify: bool
    is_potential_match: bool
    reasons: List[str]
    extracted_skills: List[str]
    experience_min: Optional[float] = None
    experience_max: Optional[float] = None
    matched_locations: List[str] = Field(default_factory=list)
    india_wide_unspecified: bool = False


class AdapterFetchResult(BaseModel):
    """Result returned by an ATS/HTML adapter for a company scan."""

    company_id: str
    platform: str
    adapter_name: str
    jobs: List[RawJob] = Field(default_factory=list)
    extraction_status: ExtractionStatus = ExtractionStatus.SUCCESS
    validation_status: ValidationStatus = ValidationStatus.NOT_TESTED
    http_status: Optional[int] = None
    response_time_ms: float = 0.0
    pagination_tested: bool = False
    pagination_complete: bool = True
    not_modified: bool = False
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    error_message: Optional[str] = None
    resolved_url: Optional[str] = None


class CompanyHealth(BaseModel):
    """Persistent health tracking record per company."""

    company_id: str
    company_name: str
    platform: str = ""
    last_attempted_scan: Optional[str] = None
    last_successful_scan: Optional[str] = None
    last_failed_scan: Optional[str] = None
    consecutive_failures: int = 0
    http_response_status: Optional[int] = None
    extraction_status: str = ExtractionStatus.PORTAL_NOT_DISCOVERED.value
    jobs_extracted: int = 0
    matching_jobs: int = 0
    avg_response_time_ms: float = 0.0
    next_scheduled_scan: Optional[str] = None
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    last_error: Optional[str] = None
    previous_jobs_extracted: int = 0
