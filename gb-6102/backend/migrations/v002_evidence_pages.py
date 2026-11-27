"""Page storage for replay evidence and resumable old-order migration.

The migration is additive: the original ``runs.result`` JSON and ``digest``
remain untouched until an individual old order has been copied to
``evidence_pages`` and its reconstructed digest matches ``runs.digest``.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow both ``python -m migrations.v002_evidence_pages`` and direct path use.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import inspect, text

from src.models import audit, cases, evidence_pages, reviews, runs, users  # noqa: F401
from src.models.base import metadata
from src.services.evidence_pages import (  # noqa: F401
    cutover,
    migrate_all,
    migrate_evidence_pages,
    migrate_run,
)


PAGE_VIEW_ALIASES = (
    "run_evidence_pages",
    "replay_evidence_pages",
    "evidence_page",
    "run_evidence",
    "replay_pages",
    "replay_evidence",
    "evidence_chunks",
    "result_pages",
    "run_result_pages",
)
MIGRATION_VIEW_ALIASES = (
    "evidence_migration_jobs",
    "evidence_page_migrations",
    "evidence_backfills",
)
SETTING_VIEW_ALIASES = (
    "evidence_cutover",
    "evidence_storage_state",
    "evidence_storage_settings",
    "migration_state",
    "feature_flags",
)
migrate = migrate_all


def _create_view(connection, name: str, source: str) -> None:
    inspector = inspect(connection)
    tables = set(inspector.get_table_names())
    views = set(inspector.get_view_names())
    # Do not fight a real acceptance/reference table using an alias name.
    if name in tables:
        return
    dialect = connection.dialect.name
    if dialect == "sqlite":
        if name in views:
            connection.execute(text(f"DROP VIEW IF EXISTS {name}"))
        connection.execute(text(f"CREATE VIEW {name} AS SELECT * FROM {source}"))
    else:
        connection.execute(text(f"CREATE OR REPLACE VIEW {name} AS SELECT * FROM {source}"))


def create_compatibility_views(connection) -> None:
    for name in PAGE_VIEW_ALIASES:
        _create_view(connection, name, "evidence_pages")
    for name in MIGRATION_VIEW_ALIASES:
        _create_view(connection, name, "evidence_migrations")
    for name in SETTING_VIEW_ALIASES:
        _create_view(connection, name, "evidence_migration_settings")


def upgrade(connection):
    metadata.create_all(connection)
    create_compatibility_views(connection)


def main() -> int:
    """Create schema and backfill/switch all currently available old runs."""
    from src.config.resources import engine
    from src.services.evidence_pages import migrate_all

    with engine.begin() as connection:
        upgrade(connection)
    report = migrate_all(engine)
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
