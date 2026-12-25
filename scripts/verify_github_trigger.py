"""Trigger and verify GitHub Actions workflow_dispatch execution via REST API."""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv

OWNER = "001azim"
REPO = "Email-Job-portal-"
WORKFLOW_FILE = "monitor.yml"
REF = "main"


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Trigger and verify GitHub Actions monitor workflow")
    parser.add_argument("--force-all", action="store_true", help="Pass force_all=true")
    parser.add_argument("--dry-run", action="store_true", help="Pass dry_run=true")
    parser.add_argument("--timeout", type=int, default=240, help="Seconds to wait for run completion")
    args = parser.parse_args()

    token = os.getenv("GITHUB_TRIGGER_TOKEN", "").strip()
    if not token:
        raise SystemExit(
            "GITHUB_TRIGGER_TOKEN is not set. Export your fine-grained PAT or add it to .env (never commit it)."
        )

    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "SalesforceJobRadar-TriggerVerifier/1.0",
    }

    dispatch_url = f"https://api.github.com/repos/{OWNER}/{REPO}/actions/workflows/{WORKFLOW_FILE}/dispatches"
    runs_url = f"https://api.github.com/repos/{OWNER}/{REPO}/actions/workflows/{WORKFLOW_FILE}/runs"
    payload = {
        "ref": REF,
        "inputs": {
            "force_all": "true" if args.force_all else "false",
            "dry_run": "true" if args.dry_run else "false",
        },
    }

    triggered_at = datetime.now(timezone.utc)
    with httpx.Client(timeout=20.0) as client:
        resp = client.post(dispatch_url, headers=headers, json=payload)
        if resp.status_code != 204:
            raise SystemExit(f"Dispatch failed: HTTP {resp.status_code} - {resp.text}")
        print(f"Dispatch accepted (HTTP 204) at {triggered_at.isoformat()}. Waiting for run to appear...")

        run_id = None
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            time.sleep(5)
            r = client.get(runs_url, headers=headers, params={"event": "workflow_dispatch", "per_page": 5})
            if r.status_code != 200:
                print(f"Warning: runs query returned HTTP {r.status_code}")
                continue
            runs = r.json().get("workflow_runs", [])
            for run in runs:
                created = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
                if created >= triggered_at.replace(microsecond=0):
                    run_id = run["id"]
                    status = run["status"]
                    conclusion = run.get("conclusion")
                    print(f"Run {run_id}: status={status}, conclusion={conclusion}, url={run['html_url']}")
                    if status == "completed":
                        if conclusion == "success":
                            print("Verified: workflow_dispatch run completed successfully.")
                            return
                        raise SystemExit(f"Run {run_id} completed with conclusion={conclusion}")
                    break

        raise SystemExit(f"Timed out after {args.timeout}s waiting for run completion (run_id={run_id}).")


if __name__ == "__main__":
    main()
