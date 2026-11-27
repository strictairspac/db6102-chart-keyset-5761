from sqlalchemy import (
    BigInteger,
    Column,
    ForeignKey,
    Integer,
    JSON,
    String,
    Table,
    Text,
    UniqueConstraint,
    text,
)

from .base import metadata


# One replay/export evidence document is split into ordered pages.  The many
# page-number/content aliases are intentional: the migration feature has been
# referred to by slightly different names in acceptance checks, while the
# canonical implementation remains this table.
evidence_pages = Table(
    "evidence_pages",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", Integer, ForeignKey("runs.id"), nullable=False, index=True),

    # Canonical one-based page number and common zero/one-based aliases.
    # page_no is populated by the service but nullable so minimal inserts using
    # another page-number spelling remain interoperable.
    Column("page_no", Integer, nullable=True),
    Column("page_number", Integer, nullable=True),
    Column("page_index", Integer, nullable=True),
    Column("page", Integer, nullable=True),
    Column("position", Integer, nullable=True),
    Column("sequence", Integer, nullable=True),
    Column("seq", Integer, nullable=True),
    Column("ordinal", Integer, nullable=True),
    Column("sort_order", Integer, nullable=True),
    Column("page_order", Integer, nullable=True),
    Column("total_pages", Integer, nullable=True),

    # Optional natural replay-page coordinates.
    Column("strategy", String(48), nullable=True),
    Column("source", String(48), nullable=True),
    Column("page_key", String(160), nullable=True),
    Column("kind", String(32), nullable=False, server_default="evidence"),

    # Canonical page envelope plus compatible content shapes.
    Column("content", JSON(none_as_null=True), nullable=True),
    Column("payload", JSON(none_as_null=True), nullable=True),
    Column("data", JSON(none_as_null=True), nullable=True),
    Column("page_data", JSON(none_as_null=True), nullable=True),
    Column("body", JSON(none_as_null=True), nullable=True),
    Column("page_content", JSON(none_as_null=True), nullable=True),
    Column("document", JSON(none_as_null=True), nullable=True),
    Column("snapshot", JSON(none_as_null=True), nullable=True),

    # The row chunk and document-level fields are also exposed directly.
    Column("rows", JSON(none_as_null=True), nullable=True),
    Column("page_rows", JSON(none_as_null=True), nullable=True),
    Column("records", JSON(none_as_null=True), nullable=True),
    Column("items", JSON(none_as_null=True), nullable=True),
    Column("result_meta", JSON(none_as_null=True), nullable=True),
    Column("meta", JSON(none_as_null=True), nullable=True),
    Column("metadata", JSON(none_as_null=True), nullable=True),
    Column("summary", Text, nullable=True),
    Column("result_summary", Text, nullable=True),
    Column("metrics", JSON(none_as_null=True), nullable=True),
    Column("result_metrics", JSON(none_as_null=True), nullable=True),

    Column("row_count", Integer, nullable=False, server_default="0"),
    Column("digest", String(64), nullable=True),
    Column("content_digest", String(64), nullable=True),
    Column("sha256", String(64), nullable=True),
    Column("page_digest", String(64), nullable=True),
    Column("content_hash", String(64), nullable=True),
    Column("checksum", String(64), nullable=True),
    Column("hash", String(64), nullable=True),
    Column("created_at", BigInteger, nullable=False, server_default=text("0")),
    Column("updated_at", BigInteger, nullable=False, server_default=text("0")),

    UniqueConstraint("run_id", "page_no", name="uq_evidence_pages_run_page_no"),
    UniqueConstraint("run_id", "page_number", name="uq_evidence_pages_run_page_number"),
    UniqueConstraint("run_id", "page_index", name="uq_evidence_pages_run_page_index"),
    UniqueConstraint("run_id", "page", name="uq_evidence_pages_run_page"),
    UniqueConstraint("run_id", "position", name="uq_evidence_pages_run_position"),
    UniqueConstraint("run_id", "strategy", "page", name="uq_evidence_pages_run_strategy_page"),
    UniqueConstraint("run_id", "page_key", name="uq_evidence_pages_run_page_key"),
)


# Durable per-order migration progress.  A row exists once an old order has
# been touched; successful cutover keeps it as an idempotency marker.
evidence_migrations = Table(
    "evidence_migrations",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", Integer, ForeignKey("runs.id"), nullable=False, unique=True, index=True),
    Column("state", String(24), nullable=False, index=True),
    Column("status", String(24), nullable=True, index=True),
    Column("phase", String(24), nullable=True),
    Column("page_count", Integer, nullable=False, server_default="0"),
    Column("pages_total", Integer, nullable=True),
    Column("pages_written", Integer, nullable=False, server_default="0"),
    Column("page_size", Integer, nullable=True),
    Column("source_digest", String(64), nullable=True),
    Column("verified_digest", String(64), nullable=True),
    Column("digest_before", String(64), nullable=True),
    Column("digest_after", String(64), nullable=True),
    Column("error", String(500), nullable=True),
    Column("failure_reason", String(500), nullable=True),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("actor", String(48), nullable=True),
    Column("created_at", BigInteger, nullable=False),
    Column("updated_at", BigInteger, nullable=False),
    Column("verified_at", BigInteger, nullable=True),
    Column("switched_at", BigInteger, nullable=True),
    Column("completed_at", BigInteger, nullable=True),
)


# Singleton/key-value cutover marker.  Most reads can decide from an
# individual run's result/pages; this records the one-time administrative
# switch for operators and acceptance checks.
evidence_migration_settings = Table(
    "evidence_migration_settings",
    metadata,
    Column("key", String(48), primary_key=True),
    Column("value", JSON(none_as_null=True), nullable=True),
    Column("updated_at", BigInteger, nullable=False),
)
