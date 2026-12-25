"""Generate private static HTML monitoring dashboard (no secrets or personal email exposed)."""

from __future__ import annotations

import html
import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from src.config_loader import load_companies, load_settings
from src.database import Database
from src.health import compute_health_summary


def generate_dashboard() -> Path:
    settings = load_settings()
    companies = load_companies()
    db = Database(ROOT_DIR / settings["paths"]["database"])
    summary = compute_health_summary(companies, db.get_all_company_health(), db, settings)
    jobs = db.get_all_jobs(active_only=True, min_score=0)
    health_rows = db.get_all_company_health()

    jobs_payload = [
        {
            "company": j.company_name,
            "title": j.title,
            "location": j.location or "Unspecified",
            "exp_min": j.experience_min,
            "score": j.match_score,
            "classification": j.match_classification,
            "skills": ", ".join(j.skills[:8]),
            "apply_url": j.apply_url or j.job_url,
            "first_seen": j.first_seen_at[:10],
        }
        for j in jobs
    ]

    company_rows_html = "\n".join(
        f"<tr><td>{html.escape(h.company_name)}</td><td>{html.escape(h.platform)}</td>"
        f"<td>{html.escape(h.extraction_status)}</td><td>{h.jobs_extracted}</td>"
        f"<td>{h.matching_jobs}</td><td>{h.consecutive_failures}</td></tr>"
        for h in health_rows
    )

    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Salesforce Job Radar — Private Dashboard</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; margin: 24px; background: #f8fafc; color: #0f172a; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 24px; }}
  .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px; }}
  .card .num {{ font-size: 24px; font-weight: 700; color: #1d4ed8; }}
  .controls {{ display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 14px; }}
  input, select {{ padding: 8px 10px; border: 1px solid #cbd5e1; border-radius: 6px; }}
  table {{ width: 100%; border-collapse: collapse; background: #fff; border: 1px solid #e2e8f0; font-size: 14px; }}
  th, td {{ padding: 10px; border-bottom: 1px solid #e2e8f0; text-align: left; }}
  th {{ background: #f1f5f9; }}
</style>
</head>
<body>
  <h1>Salesforce Job Radar — Monitoring Dashboard</h1>
  <p>Last updated: {html.escape(summary['generated_at_ist'])}</p>
  <div class="grid">
    <div class="card"><div>Total Companies</div><div class="num">{summary['total_companies']}</div></div>
    <div class="card"><div>Enabled Companies</div><div class="num">{summary['enabled_companies']}</div></div>
    <div class="card"><div>Healthy Integrations</div><div class="num">{summary['healthy_integrations']}</div></div>
    <div class="card"><div>Persistent Failures</div><div class="num">{len(summary['persistent_failures'])}</div></div>
    <div class="card"><div>Unsupported/Blocked</div><div class="num">{summary['unsupported_companies']}</div></div>
    <div class="card"><div>Active Jobs</div><div class="num">{summary['active_jobs']}</div></div>
    <div class="card"><div>Relevant Vacancies</div><div class="num">{summary['relevant_vacancies']}</div></div>
  </div>

  <h2>Discovered Jobs</h2>
  <div class="controls">
    <input id="q" type="text" placeholder="Search title, company, skills..." oninput="renderJobs()">
    <input id="loc" type="text" placeholder="Filter location..." oninput="renderJobs()">
    <select id="minScore" onchange="renderJobs()">
      <option value="0">All Scores</option>
      <option value="50" selected>Score &ge; 50 (Potential+)</option>
      <option value="65">Score &ge; 65 (Good+)</option>
      <option value="80">Score &ge; 80 (Excellent)</option>
    </select>
  </div>
  <table>
    <thead><tr><th>Score</th><th>Title</th><th>Company</th><th>Location</th><th>Exp (Min)</th><th>Skills</th><th>Apply</th></tr></thead>
    <tbody id="jobsBody"></tbody>
  </table>

  <h2 style="margin-top:32px;">Company Health</h2>
  <table>
    <thead><tr><th>Company</th><th>Platform</th><th>Status</th><th>Jobs</th><th>Matches</th><th>Failures</th></tr></thead>
    <tbody>{company_rows_html}</tbody>
  </table>

<script>
const JOBS = {json.dumps(jobs_payload)};
function esc(s) {{ return String(s || '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c])); }}
function renderJobs() {{
  const q = document.getElementById('q').value.toLowerCase();
  const loc = document.getElementById('loc').value.toLowerCase();
  const minS = Number(document.getElementById('minScore').value);
  const rows = JOBS.filter(j =>
    j.score >= minS &&
    (!q || (j.title + ' ' + j.company + ' ' + j.skills).toLowerCase().includes(q)) &&
    (!loc || j.location.toLowerCase().includes(loc))
  );
  document.getElementById('jobsBody').innerHTML = rows.map(j =>
    `<tr><td><strong>${{j.score}}</strong></td><td>${{esc(j.title)}}</td><td>${{esc(j.company)}}</td>` +
    `<td>${{esc(j.location)}}</td><td>${{j.exp_min ?? 'N/A'}}</td><td>${{esc(j.skills)}}</td>` +
    `<td><a href="${{esc(j.apply_url)}}" target="_blank" rel="noopener">Apply</a></td></tr>`
  ).join('');
}}
renderJobs();
</script>
</body>
</html>"""

    out_path = ROOT_DIR / settings["paths"]["reports_dir"] / "dashboard.html"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(page, encoding="utf-8")
    return out_path


if __name__ == "__main__":
    p = generate_dashboard()
    print(f"Generated dashboard: {p}")
