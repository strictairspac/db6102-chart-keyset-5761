from migrations.v002_evidence_pages import create_compatibility_views
from src.models import audit, cases, evidence_pages, reviews, runs, users  # Register the tables.
from src.models.base import metadata


def upgrade(connection):
    # Version 1 is additive and fully declarative.  New additive tables are
    # imported above so long-lived databases also receive them at startup.
    metadata.create_all(connection)
    create_compatibility_views(connection)
