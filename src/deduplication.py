"""Job deduplication, canonical key generation, and repost/change detection."""

from __future__ import annotations

import hashlib
import re
from typing import Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from src.models import JobPosting, RawJob

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "gh_src",
    "source",
    "ref",
}


def canonicalize_url(url: str) -> str:
    """Strip tracking query parameters and trailing slashes for stable comparison."""
    if not url:
        return ""
    parsed = urlparse(url.strip())
    if not parsed.scheme or not parsed.netloc:
        return url.strip()
    filtered_qs = [
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False) if k.lower() not in TRACKING_PARAMS
    ]
    clean_path = parsed.path.rstrip("/") or "/"
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            clean_path,
            "",
            urlencode(sorted(filtered_qs)),
            "",
        )
    )


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", (value or "").lower())).strip()


def compute_content_hash(raw: RawJob) -> str:
    payload = "|".join(
        [
            normalize_text(raw.title),
            normalize_text(raw.location),
            normalize_text(raw.description[:1500]),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def compute_canonical_key(company_id: str, raw: RawJob) -> str:
    """Generate deterministic deduplication key using Section 18 hierarchy."""
    if raw.external_job_id.strip():
        base = f"{company_id}::id::{raw.external_job_id.strip().lower()}"
        return hashlib.sha256(base.encode("utf-8")).hexdigest()[:32]

    canon_apply = canonicalize_url(raw.apply_url or raw.job_url)
    if canon_apply:
        base = f"{company_id}::url::{canon_apply}"
        return hashlib.sha256(base.encode("utf-8")).hexdigest()[:32]

    norm_title = normalize_text(raw.title)
    norm_loc = normalize_text(raw.location)
    if norm_title:
        base = f"{company_id}::tl::{norm_title}::{norm_loc}"
        return hashlib.sha256(base.encode("utf-8")).hexdigest()[:32]

    return f"{company_id}::ch::{compute_content_hash(raw)}"


def classify_change(
    existing: Optional[JobPosting],
    incoming_hash: str,
    notify_on_repost: bool = False,
    notify_on_material_change: bool = True,
) -> Tuple[bool, bool, str]:
    """Return (is_new_or_notifiable, is_repost, reason)."""
    if existing is None:
        return True, False, "new_job"

    if not existing.is_active:
        return notify_on_repost, True, "reopened_or_reposted"

    if existing.content_hash and existing.content_hash != incoming_hash:
        return notify_on_material_change, False, "materially_changed"

    return False, False, "unchanged"
