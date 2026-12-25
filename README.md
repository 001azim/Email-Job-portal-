# Salesforce Job Radar

Autonomous, zero-cost Salesforce job monitoring system for South India that tracks **152 companies**, scores vacancies against a 2-year Salesforce Developer profile, deduplicates postings in SQLite, and sends immediate Gmail notifications.

> **Architecture & Forking Guide**: See [ARCHITECTURE.md](ARCHITECTURE.md) for detailed system diagrams, module responsibilities, notification state machine, `state`-branch persistence, and step-by-step instructions for forking.

---

## 1. Key Capabilities

- **152-Company Registry**: Imported from `companies.json` and `salesforce_south_india_watchlist.csv` into `config/companies.json`.
- **Reusable Platform Adapters** (`src/adapters/`): Greenhouse, Lever, SmartRecruiters, Workable, Workday CXS, Oracle HCM, Zoho Recruit, Jobvite, PyjamaHR, Jobsoid, SAP SuccessFactors, iCIMS, Phenom, Darwinbox, Freshteam, JSON-LD `JobPosting`, RSS/Atom, and semantic HTML.
- **Deterministic Weighted Matcher** (`src/matcher.py`):
  - Title (35 pts), Technical Skills (30 pts), Experience (20 pts), Location (15 pts).
  - Handles generic SWE titles with Salesforce JD signals, excludes sales/admin-only/QA-only/BA-only/architect/director roles, accepts 0–3 yrs (and 3–4 yrs with strong skill match), and retains roles with missing experience/salary.
- **Persistent Deduplication & Outbox** (`src/database.py`, `src/deduplication.py`): SQLite state (`data/state/job_radar.db`) with `Pending`, `Sending`, `Sent`, `Failed`, and `Delivery uncertain` tracking.
- **Immediate Gmail SMTP Delivery** (`src/notifier.py`): Authenticated STARTTLS (`smtp.gmail.com:587`) with HTML-escaped responsive emails and plain-text fallback.
- **First-Run Baseline**: Consolidates initial matches into one summary email and switches to immediate per-job alerts afterward.
- **Private Static Dashboard & Validation Reports**: Generated in `data/reports/` (gitignored HTML dashboard + JSON/Markdown validation reports).

---

## 2. Quick Start (Local)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Set GMAIL_APP_PASSWORD in .env
```

### CLI Operations

```bash
# Import / refresh all 152 companies from companies.json + CSV
python -m src.main import-companies

# Discover & validate all 152 company career portals
python scripts/discover_companies.py

# Validate a single company
python scripts/validate_companies.py --company cloud-peritus

# Run a monitoring cycle (dry-run without sending emails)
python -m src.main scan --dry-run

# Establish baseline without sending emails
python -m src.main scan --baseline-only

# Run full monitoring cycle (immediate emails for new matches)
python -m src.main scan --force-all

# Scan a single company
python -m src.main scan --company accellor

# Reprocess failed/pending notifications from the outbox
python -m src.main retry-notifications

# Check health or send daily 8:00 AM IST health summary
python -m src.main health
python -m src.main health --send-daily

# Test Gmail SMTP (dry-run first, then --send after setting GMAIL_APP_PASSWORD)
python scripts/test_email.py
python scripts/test_email.py --send

# Add a new company
python -m src.main add-company --id new-co --name "New Co" --jobs-url "https://boards.greenhouse.io/newco" --locations "Chennai" --priority high --ats-type greenhouse --enabled

# Generate private HTML dashboard
python scripts/generate_report.py
```

---

## 3. Gmail Configuration & Spam Filter

1. Enable **2-Step Verification** on `star.azim776@gmail.com` and create a **Gmail App Password** (16 characters).
2. Store it in `.env` (`GMAIL_APP_PASSWORD=...`) locally, and as a GitHub Repository Secret (`GMAIL_APP_PASSWORD`, `SMTP_USERNAME`, `SMTP_FROM`, `SMTP_TO`) for cloud runs.
3. **Create a Gmail Filter** (recommended to prevent false spam classification; note that SMTP acceptance does not guarantee inbox placement):
   - **From**: `star.azim776@gmail.com`
   - **Subject**: `[Salesforce Job Radar]`
   - Actions: **Never send it to Spam**, **Apply label**: `Salesforce Jobs`, optionally **Always mark it as important**.

---

## 4. Free Hosting (GitHub Actions) & Cost Estimate

### Privacy Warning (Public vs Private Repository)
- **Use a Private Repository**: Never commit `.env`, `GMAIL_APP_PASSWORD`, or personal email addresses to a public repo. The workflows read `SMTP_USERNAME`, `SMTP_FROM`, `SMTP_TO`, and `GMAIL_APP_PASSWORD` strictly from GitHub Encrypted Secrets.
- On a **Private** repository, GitHub Free provides **2,000 free Linux minutes/month** and **500 MB** artifact/storage.

### Measured Benchmark & Monthly Usage Estimate
- **Measured full-scan duration** (127 enabled companies): **29.8 seconds**.
- Including GitHub Actions runner setup + cached pip install (~15–20s), each scheduled run takes **~0.75 minutes** when scanning all companies, or **~0.50 minutes** when scanning only due high-priority companies (46 high-priority companies every 15 min, normal every 30 min).
- **Estimated monthly usage**:
  - 96 runs/day × 30 days = 2,880 runs/month.
  - At ~0.55 min average per priority-filtered run: **~1,584 minutes/month** (within the **2,000 free minutes/month** private repo allowance, **$0.00/month**).
  - If you want extra headroom on a private repo, adjust `.github/workflows/monitor.yml` cron from `*/15` to `*/20` (`~1,188 min/month`).

### GitHub Actions Limitations
- Scheduled `cron` workflows may experience **5–15+ minutes of queue jitter** during peak UTC hours.
- GitHub disables scheduled workflows on repositories with **no commits for 60 days**; state commits (`chore(state): update job radar state [skip ci]`) keep the repository active whenever state changes.
- Missed scheduled runs are automatically recovered on the next execution because `is_company_due()` compares `now >= next_scheduled_scan`.

---

## 5. Automated Tests

```bash
pytest -v
```
# Email-Job-portal-
