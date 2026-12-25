"""Validate companies (re-uses discovery/validation pipeline)."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from scripts.discover_companies import run_discovery


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate company career integrations")
    parser.add_argument("--company", help="Validate a single company ID")
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args()
    asyncio.run(run_discovery(company_id=args.company, workers=args.workers))


if __name__ == "__main__":
    main()
