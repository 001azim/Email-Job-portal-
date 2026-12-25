# Salesforce Job Radar — System Architecture

This document explains the internal architecture, data flow, persistence model, and fork/deployment setup for **Salesforce Job Radar** so anyone can fork, customize, and run it at **\$0/month** infrastructure cost.

---

## 1. High-Level Architecture

```mermaid
flowchart TD
    Trigger["External Scheduler (cron-job.org) or Manual workflow_dispatch"] -->|POST /dispatches| GHA["GitHub Actions Runner (ubuntu-latest, concurrency lock)"]
    GHA -->|1. git fetch & restore| StateBranch[("GitHub 'state' Branch<br/>data/state/job_radar.db")]
    GHA -->|2. Retry Failed/Pending| Outbox["Outbox Retry"]
    GHA -->|3. Async Scan| Runner["MonitoringRunner (src/scheduler.py)"]
    Runner -->|Per-domain rate limit + SSRF check| Adapters["ATS & HTML Adapters (src/adapters/)"]
    Adapters -->|RawJob list| Dedup["Deduplication (src/deduplication.py)"]
    Dedup -->|Unique canonical_key| Matcher["Weighted Matcher (src/matcher.py)"]
    Matcher -->|Score >= threshold| DB[("SQLite DB (src/database.py)")]
    DB -->|Atomic claim_notification| Notifier["Gmail SMTP Notifier (src/notifier.py)"]
    Notifier -->|STARTTLS port 587| Inbox["Recipient Inbox"]
    Runner -->|4. PRAGMA wal_checkpoint(TRUNCATE)| DB
    GHA -->|5. Commit & push DB| StateBranch
```

---

## 2. Repository Layout & Responsibilities

| Path | Role |
|---|---|
| [src/main.py](file:///Users/mohamedazim/Desktop/Email%20Service/src/main.py) | CLI entry point (`import-companies`, `scan`, `retry-notifications`, `health`, `add-company`). |
| [src/config_loader.py](file:///Users/mohamedazim/Desktop/Email%20Service/src/config_loader.py) | Loads `settings.json`, `filters.json`, `companies.json`, and imports raw JSON/CSV company registries. |
| [src/models.py](file:///Users/mohamedazim/Desktop/Email%20Service/src/models.py) | Pydantic v2 models (`CompanyConfig`, `RawJob`, `JobPosting`, `MatchResult`, `AdapterFetchResult`, `CompanyHealth`). |
| [src/scheduler.py](file:///Users/mohamedazim/Desktop/Email%20Service/src/scheduler.py) | Priority-based async scheduler (`high`: 15m, `normal`: 30m, `low`: 60m), worker pool (`Semaphore`), baseline handling, immediate alert dispatch. |
| [src/discovery.py](file:///Users/mohamedazim/Desktop/Email%20Service/src/discovery.py) | Automated career portal discovery: follows redirects, scans links/iframes/RSS for ATS platforms, validates extraction. |
| [src/matcher.py](file:///Users/mohamedazim/Desktop/Email%20Service/src/matcher.py) | Deterministic weighted scorer (Title 35 + Skills 30 + Experience 20 + Location 15 = 100). |
| [src/deduplication.py](file:///Users/mohamedazim/Desktop/Email%20Service/src/deduplication.py) | Canonical URL normalization, multi-tier `canonical_key` hashing, `content_hash`, and repost/change classification. |
| [src/database.py](file:///Users/mohamedazim/Desktop/Email%20Service/src/database.py) | SQLite WAL persistence, atomic `claim_notification()`, stale `Sending` recovery, and `checkpoint()`. |
| [src/notifier.py](file:///Users/mohamedazim/Desktop/Email%20Service/src/notifier.py) | Gmail STARTTLS SMTP client, HTML-escaped responsive templates, baseline summary, and outbox status updates. |
| [src/health.py](file:///Users/mohamedazim/Desktop/Email%20Service/src/health.py) | Tracks per-company failures, suspicious zero-job drops, persistent failure alerts, and daily 8:00 AM IST summaries. |
| [src/adapters/](file:///Users/mohamedazim/Desktop/Email%20Service/src/adapters) | Base SSRF-safe HTTP client + 16 reusable ATS/JSON-LD/RSS/HTML adapters. |
| [scripts/](file:///Users/mohamedazim/Desktop/Email%20Service/scripts) | Operational scripts: `discover_companies.py`, `validate_companies.py`, `test_email.py`, `generate_report.py`, `verify_github_trigger.py`. |
| [config/](file:///Users/mohamedazim/Desktop/Email%20Service/config) | Configuration-driven `companies.json`, `filters.json`, and `settings.json`. |
| [.github/workflows/](file:///Users/mohamedazim/Desktop/Email%20Service/.github/workflows) | `monitor.yml` (main scan loop) and `health-check.yml` (daily health summary). |

---

## 3. Execution & Matching Pipeline

1. **Company Selection (`is_company_due`)**:
   - Reads `company_health.next_scheduled_scan` from SQLite. Any enabled company whose next scan timestamp is in the past (or missing) is queued—automatically recovering missed runs.
2. **Concurrent Extraction (`MonitoringRunner.run_cycle`)**:
   - Uses `asyncio.Semaphore(max_concurrent_workers)` and a shared `DomainRateLimiter` so no single domain is hammered.
   - Each company runs independently; a network timeout, 403, or parser error updates `company_health` without affecting other companies or deleting previously discovered jobs.
3. **Within-Scan & Cross-Run Deduplication**:
   - Each `RawJob` gets a deterministic `canonical_key` in priority order:
     1. `company_id + "::id::" + external_job_id`
     2. `company_id + "::url::" + canonicalize_url(apply_url or job_url)` (strips `utm_*`, `gh_src`, `ref`, etc.)
     3. `company_id + "::tl::" + normalized_title + "::" + normalized_location`
     4. `company_id + "::ch::" + content_hash` (fallback)
   - Duplicate DOM nodes yielding the same `canonical_key` in a single scan are skipped via `active_keys`.
4. **Weighted Scoring (`JobMatcher.evaluate`)**:
   - **Title (35 pts)**: Exact/partial target titles, or generic SWE titles when Salesforce dev signals appear in the description. Excludes sales, admin-only, QA-only, BA-only, architect, and director roles.
   - **Skills (30 pts)**: Matches core Salesforce (`apex`, `lwc`, `soql`, `sosl`, `flows`, `triggers`, `queueable`, `batch`) and integration/web skills (`rest api`, `oauth 2.0`, `javascript`, `node.js`, `git`).
   - **Experience (20 pts)**: Target `0–3` yrs (full points), `3–4` yrs (potential/stretch), `>4` yrs (excluded). Missing experience is **not** penalized/rejected.
   - **Location (15 pts)**: Matches configured cities/states/aliases, Remote India, or India-wide unspecified.

---

## 4. Notification State Machine & Duplicate Prevention

```mermaid
stateDiagram-v2
    [*] --> Skipped_Baseline: First-run baseline scan
    [*] --> Skipped_Threshold: Score < threshold
    [*] --> Pending: Score >= threshold
    Skipped_Threshold --> Pending: Job updated & becomes eligible
    Pending --> Sending: claim_notification() (BEGIN IMMEDIATE)
    Sending --> Sent: SMTP 250 OK
    Sending --> Failed: SMTP error OR stale > 30m
    Sending --> Delivery_Uncertain: SMTP OK but DB write failed
    Failed --> Sending: retry-notifications / next scan
```

- **Database-Level Uniqueness**: `notifications` has a unique partial index `idx_notifications_unique_active_or_sent` on `(canonical_key) WHERE status IN ('Pending', 'Sending', 'Sent')`.
- **Material Change Guard**: `notify_on_material_change` is `false` by default, and `has_been_notified()` blocks any resend for `Sent` or `Skipped (baseline)` jobs even if HTML/description text fluctuates.
- **First-Run Baseline**: When `metadata.baseline_completed` is not `'true'`, all initial matches are persisted as `Skipped (baseline)` and summarized in one consolidated email + `data/reports/baseline_matches.json`, preventing inbox flooding.

---

## 5. Durable Persistence (`state` Branch + SQLite)

GitHub Actions runners are ephemeral. Instead of committing binary `.db` changes to `main` or relying on temporary runner caches:

1. **Orphan `state` Branch**: Holds `data/state/job_radar.db` (`jobs`, `notifications`, `company_health`, `scan_runs`, `metadata`).
2. **Concurrency Lock**: Both `monitor.yml` and `health-check.yml` share `concurrency: group: salesforce-job-radar-state` with `cancel-in-progress: false`.
3. **Fail-Safe Restore**: Before scanning, the workflow runs `git fetch origin state:state && git show state:data/state/job_radar.db > data/state/job_radar.db` and `PRAGMA integrity_check`. If retrieval fails, the workflow aborts (`exit 1`) rather than creating an empty database.
4. **WAL Checkpoint**: At the end of every run, `PRAGMA wal_checkpoint(TRUNCATE)` flushes all WAL frames into `job_radar.db` and verifies `busy == 0` before committing to `origin/state`.

---

## 6. Adapter Layer & Security Controls

- **Registry Routing (`src/adapters/registry.py`)**: Automatically routes by `adapter` / `ats_type` or URL pattern to dedicated API adapters (`greenhouse`, `lever`, `smartrecruiters`, `workable`, `workday`, `oracle_hcm`, `pyjamahr`) or structured HTML/JSON-LD/RSS adapters (`zoho_recruit`, `jobvite`, `jobsoid`, `successfactors`, `icims`, `phenom`, `darwinbox`, `freshteam`, `generic_html`).
- **SSRF Protection (`is_safe_public_url`)**: Rejects non-HTTP(S) schemes, `localhost`, `.local`/`.internal` hostnames, and private/loopback/link-local/reserved IP ranges (including after redirects).
- **Access Restriction Compliance**: Never bypasses CAPTCHAs, Cloudflare Turnstile, login walls, or `403` blocks; marks them as `BLOCKED` or `UNSUPPORTED` in `company_health`.
- **XSS / Email Safety**: All untrusted job titles, descriptions, and URLs are escaped with `html.escape()` and validated for `http`/`https` schemes before rendering HTML emails or the static dashboard.

---

## 7. How to Fork and Run Your Own Instance

1. **Create a Private Fork / Mirror**:
   - Use a **Private** repository so your `state` branch, reports, and notification history remain private (and to avoid exposing personal configuration).
2. **Seed the `state` Branch**:
   ```bash
   git worktree add --orphan -b state /tmp/seed-state
   mkdir -p /tmp/seed-state/data/state
   # Either copy an existing job_radar.db or initialize a fresh empty one:
   python -c "from pathlib import Path; from src.database import Database; db = Database(Path('/tmp/seed-state/data/state/job_radar.db')); db.checkpoint()"
   git -C /tmp/seed-state add -f data/state/job_radar.db
   git -C /tmp/seed-state commit -m "chore(state): initialize durable state branch"
   git -C /tmp/seed-state push -u origin state
   git worktree remove /tmp/seed-state
   ```
3. **Customize Profile & Companies**:
   - Edit `config/filters.json` (target titles, skills, experience range, preferred cities/aliases, scoring weights).
   - Edit `config/companies.json` (or run `python scripts/discover_companies.py` after updating `companies.json`).
4. **Configure GitHub Repository Settings & Secrets**:
   - **Settings → Actions → General → Workflow permissions**: Enable **Read and write permissions**.
   - **Settings → Secrets and variables → Actions**: Add `GMAIL_APP_PASSWORD`, `SMTP_USERNAME`, `SMTP_FROM`, and `SMTP_TO`.
5. **Set Up External Scheduling (`cron-job.org`)**:
   - Create a Fine-Grained PAT scoped only to your repo with **Actions: Read and write**.
   - Configure `cron-job.org` to `POST https://api.github.com/repos/<OWNER>/<REPO>/actions/workflows/monitor.yml/dispatches` every 60 minutes with `{"ref":"main","inputs":{"force_all":"false","dry_run":"false"}}`.
6. **Run Tests Locally**:
   ```bash
   python3 -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   pytest -v
   ```
