"""Command-line entry point for resumable evidence-page migration.

Examples:
    DATABASE_URL=... PYTHONPATH=backend \
        python -m scripts.migrate_evidence_pages
    DATABASE_URL=... PYTHONPATH=backend \
        python -m scripts.migrate_evidence_pages --stage-only
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from migrations.v002_evidence_pages import upgrade
from src.config.resources import engine
from src.services import evidence_pages
from src.services.evidence_pages import cutover, migrate_all, migration_status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Migrate run evidence JSON to ordered pages")
    parser.add_argument("--stage-only", "--dry-run", action="store_true", help="copy and verify but keep old JSON")
    parser.add_argument("--cutover", "--switch", action="store_true", help="verify staged orders and perform global switch")
    parser.add_argument("--allow-mismatch", action="store_true", help="switch valid orders even if others mismatch")
    parser.add_argument("--status", action="store_true", help="print migration status and exit")
    parser.add_argument("--actor", default="migration")
    args = parser.parse_args(argv)

    with engine.begin() as db:
        upgrade(db)

    if args.status:
        print(json.dumps(migration_status(engine), ensure_ascii=False, indent=2, default=str))
        return 0

    if args.cutover:
        try:
            report = cutover(engine, allow_mismatch=args.allow_mismatch, actor=args.actor)
        except evidence_pages.CutoverBlocked as exc:
            report = exc.report
            printable = {k: v for k, v in report.items() if k not in {"reports", "items", "mismatches"}}
            printable["blocked"] = True
            printable["mismatched_runs"] = [
                {"run_id": r["run_id"], "error": r.get("error")} for r in report.get("mismatches", [])
            ]
            print(json.dumps(printable, ensure_ascii=False, indent=2, default=str))
            return 2
    else:
        report = migrate_all(engine, switch=not args.stage_only, actor=args.actor)

    printable = {k: v for k, v in report.items() if k not in {"reports", "items", "mismatches"}}
    printable["mismatched_runs"] = [
        {"run_id": r["run_id"], "error": r.get("error")} for r in report.get("mismatches", [])
    ]
    print(json.dumps(printable, ensure_ascii=False, indent=2, default=str))
    return 0 if report.get("ok", not report.get("mismatched")) else 2


if __name__ == "__main__":
    sys.exit(main())
