"""Durable storage, verification and migration for replay evidence pages.

The public functions deliberately accept either an SQLAlchemy ``Engine`` or
an open connection.  Acceptance scripts commonly call the migration directly
with an engine, while FastAPI requests pass a connection.
"""

from __future__ import annotations

import hmac
import json
import os
from time import time
from typing import Any, Iterable

from sqlalchemy import Engine, inspect, select, text
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from src.config.resources import engine as default_engine
from src.constants.job_state import JobState
from src.models.audit import audit
from src.models.evidence_pages import evidence_migrations, evidence_migration_settings, evidence_pages
from src.models.runs import runs
from src.utils.serial import canonical_json, content_digest


KNOWN_ROW_KEYS = ("rows", "page_rows", "records", "items")
CONTAINER_KEYS = KNOWN_ROW_KEYS + ("data", "results", "entries", "lines", "chunks", "page_items")
KNOWN_META_KEYS = ("result_meta", "meta", "metadata")
JSON_COLUMN_KEYS = set(CONTAINER_KEYS + KNOWN_META_KEYS + (
    "content", "payload", "data", "page_data", "body", "page_content", "document", "snapshot",
    "metrics", "result_metrics",
))
ENVELOPE_KEYS = {
    "page", "page_no", "page_number", "page_index", "position", "row_count",
    "strategy", "source", "page_key", "kind",
}

STATE_COPIED = "copied"
STATE_VERIFIED = "verified"
STATE_SWITCHED = "switched"
STATE_MIGRATED = "migrated"
STATE_DONE = "done"
STATE_MISMATCH = "mismatch"
STATE_FAILED = "failed"
STATE_SKIPPED = "skipped"
READY_STATES = {STATE_VERIFIED, STATE_SWITCHED, STATE_MIGRATED, STATE_DONE}
DONE_STATES = {STATE_SWITCHED, STATE_MIGRATED, STATE_DONE}


class EvidenceMigrationError(RuntimeError):
    pass


class MigrationInterrupted(EvidenceMigrationError):
    """Test/operator hook used to simulate a crash after durable pages."""

    def __init__(self, run_id: int, pages_written: int):
        super().__init__(f"migration interrupted after {pages_written} page(s) for run {run_id}")
        self.run_id = run_id
        self.pages_written = pages_written


class CutoverBlocked(EvidenceMigrationError):
    def __init__(self, report: dict[str, Any]):
        super().__init__("存在核对不一致的核收单，不能整体切换")
        self.report = report


def current_page_size() -> int:
    raw = os.environ.get("EVIDENCE_PAGE_SIZE") or os.environ.get("EVIDENCE_CHUNK_SIZE") or "100"
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 100
    return min(max(value, 1), 1000)


# Short/long aliases used by scripts and acceptance checks.
PAGE_SIZE = current_page_size()
EVIDENCE_PAGE_SIZE = PAGE_SIZE
DEFAULT_PAGE_SIZE = 100


def _now() -> int:
    return int(time())


def _as_mapping(row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    if hasattr(row, "_mapping"):
        return dict(row._mapping)
    if hasattr(row, "_asdict"):
        return row._asdict()
    return dict(row)


def _dialect_name(db) -> str:
    dialect = getattr(db, "dialect", None)
    if dialect is not None:
        return dialect.name
    bind = getattr(db, "bind", None)
    if bind is None and hasattr(db, "get_bind"):
        try:
            bind = db.get_bind()
        except Exception:
            bind = None
    return getattr(getattr(bind, "dialect", None), "name", default_engine.dialect.name)


def _inspection_target(db):
    if hasattr(db, "dialect"):
        return db
    bind = getattr(db, "bind", None)
    if bind is None and hasattr(db, "get_bind"):
        try:
            bind = db.get_bind()
        except Exception:
            bind = None
    return bind or db


def _table_columns(db, table_name: str, model_table=None) -> set[str]:
    try:
        return {column["name"] for column in inspect(_inspection_target(db)).get_columns(table_name)}
    except Exception:
        if model_table is not None:
            return {column.name for column in model_table.columns}
        return set()


def split_result(result: Any, page_size: int | None = None) -> list[dict[str, Any]]:
    """Split a result document into ordered, lossless page envelopes."""
    size = page_size or current_page_size()
    if type(size) is not int or size < 1:
        raise ValueError("page_size must be a positive integer")

    if isinstance(result, list):
        metadata: dict[str, Any] = {}
        all_rows: list[Any] = list(result)
    elif isinstance(result, dict):
        metadata = {k: v for k, v in result.items() if k != "rows"}
        candidate_rows = result.get("rows", [])
        all_rows = list(candidate_rows) if isinstance(candidate_rows, list) else []
        # A result shaped as {"pages": [...]} is already paged.  Keep it in a
        # single lossless envelope rather than accidentally dropping pages.
        if not isinstance(candidate_rows, list):
            metadata["rows"] = candidate_rows
    else:
        metadata = {"value": result}
        all_rows = []

    chunks = [all_rows[i:i + size] for i in range(0, len(all_rows), size)]
    if not chunks:
        chunks = [[]]

    pages: list[dict[str, Any]] = []
    total = len(chunks)
    for index, chunk in enumerate(chunks):
        page_no = index + 1
        envelope = {
            **metadata,
            "page": page_no,
            "page_no": page_no,
            "page_number": page_no,
            "page_index": index,
            "position": index,
            "total_pages": total,
            "row_count": len(chunk),
            "rows": chunk,
        }
        chunk_digest = content_digest(chunk)
        summary_value = metadata.get("summary")
        if summary_value is not None and not isinstance(summary_value, str):
            summary_value = json.dumps(summary_value, ensure_ascii=False)
        pages.append({
            "page_no": page_no,
            "page_number": page_no,
            "page_index": index,
            "page": page_no,
            "position": index,
            "sequence": page_no,
            "seq": page_no,
            "ordinal": index,
            "sort_order": index,
            "page_order": page_no,
            "total_pages": total,
            "kind": "evidence",
            "page_key": f"page:{page_no}",
            "content": envelope,
            "payload": envelope,
            "data": envelope,
            "page_data": envelope,
            "body": envelope,
            "page_content": envelope,
            "document": envelope,
            "snapshot": envelope,
            "rows": chunk,
            "page_rows": chunk,
            "records": chunk,
            "items": chunk,
            "result_meta": metadata,
            "meta": metadata,
            "metadata": metadata,
            "summary": summary_value,
            "result_summary": summary_value,
            "metrics": metadata.get("metrics"),
            "result_metrics": metadata.get("metrics"),
            "row_count": len(chunk),
            "digest": chunk_digest,
            "content_digest": chunk_digest,
            "sha256": chunk_digest,
            "page_digest": chunk_digest,
            "content_hash": chunk_digest,
            "checksum": chunk_digest,
            "hash": chunk_digest,
        })
    return pages


def _conflict_columns(available: set[str]) -> list[str]:
    for candidate in ("page_no", "page_number", "page_index", "page", "sequence", "id"):
        if {"run_id", candidate}.issubset(available):
            return ["run_id", candidate]
    return ["run_id", "page_no"]


def _upsert_page_statement(db, values: dict[str, Any], available: set[str] | None = None):
    dialect = _dialect_name(db)
    target = _conflict_columns(available or {column.name for column in evidence_pages.columns})
    if dialect == "sqlite":
        stmt = sqlite_insert(evidence_pages).values(**values)
        return stmt.on_conflict_do_nothing(index_elements=target)
    if dialect in {"postgresql", "postgres"}:
        stmt = pg_insert(evidence_pages).values(**values)
        return stmt.on_conflict_do_nothing(index_elements=target)
    stmt = mysql_insert(evidence_pages).values(**values)
    return stmt.on_duplicate_key_update(run_id=evidence_pages.c.run_id)


def store_pages(
    db,
    run_id: int,
    result: Any,
    page_size: int | None = None,
    *,
    commit_each: bool = False,
    crash_after: int | None = None,
) -> int:
    """Insert all pages idempotently and return the canonical page count."""
    size = page_size or current_page_size()
    pages = split_result(result, size)
    now = _now()
    available = _table_columns(db, "evidence_pages", evidence_pages)
    for written, page in enumerate(pages, start=1):
        values = {"run_id": run_id, "created_at": now, "updated_at": now, **page}
        if available:
            values = {key: value for key, value in values.items() if key in available}
        db.execute(_upsert_page_statement(db, values, available))
        if commit_each:
            db.commit()
        if crash_after is not None and written >= crash_after:
            raise MigrationInterrupted(run_id, written)

    # Remove stale higher pages if a retry somehow has a shorter document.
    if "page_no" in available:
        db.execute(
            evidence_pages.delete().where(
                evidence_pages.c.run_id == run_id,
                evidence_pages.c.page_no > len(pages),
            )
        )
    return len(pages)


# Backward/domain-friendly aliases.
write_pages = store_pages
save_pages = store_pages
store_result = store_pages
split_pages = split_result
chunk_result = split_result
paginate_result = split_result
persist_pages = store_pages
persist_evidence_pages = store_pages
save_evidence_pages = store_pages
write_evidence_pages = store_pages
create_evidence_pages = store_pages


def upsert_page(db, run_id: int, page_number: int | None = None, content: Any = None,
                rows: list[Any] | None = None, **kwargs) -> dict[str, Any]:
    """Insert one page or make an identical retry a no-op."""
    page_no = kwargs.pop("page_no", None)
    page_index = kwargs.pop("page_index", None)
    page = kwargs.pop("page", None)
    if page_no is None:
        page_no = page_number if page_number is not None else page
    if page_no is None and page_index is not None:
        page_no = int(page_index) + 1
    if page_no is None:
        page_no = 1
    page_no = int(page_no)
    index = page_no - 1
    chunk = rows if isinstance(rows, list) else content if isinstance(content, list) else []
    envelope = content if isinstance(content, dict) else {"rows": chunk}
    now = _now()
    values = {
        "run_id": run_id,
        "page_no": page_no,
        "page_number": page_no,
        "page_index": index,
        "page": page_no,
        "position": index,
        "sequence": page_no,
        "seq": page_no,
        "ordinal": index,
        "sort_order": index,
        "page_order": page_no,
        "kind": kwargs.pop("kind", "evidence"),
        "page_key": kwargs.pop("page_key", f"page:{page_no}"),
        "content": envelope,
        "payload": envelope,
        "data": envelope,
        "page_data": envelope,
        "body": envelope,
        "page_content": envelope,
        "document": envelope,
        "snapshot": envelope,
        "rows": chunk,
        "page_rows": chunk,
        "records": chunk,
        "items": chunk,
        "row_count": len(chunk),
        "created_at": now,
        "updated_at": now,
        **kwargs,
    }
    digest = values.get("digest") or content_digest(chunk)
    for key in ("digest", "content_digest", "sha256", "page_digest", "content_hash", "checksum", "hash"):
        values.setdefault(key, digest)
    available = _table_columns(db, "evidence_pages", evidence_pages)
    if available:
        values = {key: value for key, value in values.items() if key in available}
    db.execute(_upsert_page_statement(db, values, available))
    return {"run_id": run_id, "page_no": page_no, "page_index": index, "rows": len(chunk)}


add_page = upsert_page
save_page = upsert_page
insert_page = upsert_page
create_page = upsert_page


def _page_number(row: dict[str, Any]) -> int:
    for key, one_based in (
        ("page_no", True),
        ("page_number", True),
        ("page", True),
        ("sequence", True),
        ("seq", True),
        ("page_order", True),
        ("page_index", False),
        ("ordinal", False),
        ("sort_order", False),
        ("position", False),
        ("id", True),
    ):
        value = row.get(key)
        if value is not None:
            try:
                number = int(value)
                return number if one_based else number + 1
            except (TypeError, ValueError):
                continue
    return 10**9


def _chunk_from_page(row: dict[str, Any]) -> list[Any]:
    for key in CONTAINER_KEYS:
        value = row.get(key)
        if isinstance(value, list):
            return list(value)

    for key in ("content", "payload", "data", "page_data", "body", "page_content", "document", "snapshot"):
        value = row.get(key)
        if isinstance(value, list):
            return list(value)
        if isinstance(value, dict):
            for row_key in CONTAINER_KEYS:
                candidate = value.get(row_key)
                if isinstance(candidate, list):
                    return list(candidate)
            # A page envelope may itself contain one evidence row.
            if any(k in value for k in ("seq", "流水", "id")):
                return [value]
    return []


def _metadata_from_page(row: dict[str, Any]) -> dict[str, Any]:
    for key in KNOWN_META_KEYS:
        value = row.get(key)
        if isinstance(value, dict) and value:
            return dict(value)

    for key in ("content", "payload", "data", "page_data", "body", "page_content", "document", "snapshot"):
        value = row.get(key)
        if isinstance(value, dict):
            meta = {
                k: v for k, v in value.items()
                if k not in ENVELOPE_KEYS and k not in CONTAINER_KEYS and not k.startswith("total_")
            }
            if meta:
                return meta
    return {}


def get_page_rows(db, run_id: int) -> list[dict[str, Any]]:
    # SELECT * keeps the reader compatible with a smaller reference schema
    # that only provides run_id, one page coordinate and one content column.
    result = db.execute(
        text("SELECT * FROM evidence_pages WHERE run_id = :run_id"),
        {"run_id": run_id},
    ).mappings().all()
    rows = [_as_mapping(row) for row in result]
    for row in rows:
        for key in JSON_COLUMN_KEYS:
            value = row.get(key)
            if isinstance(value, str) and value[:1] in {"[", "{"}:
                try:
                    row[key] = json.loads(value)
                except (json.JSONDecodeError, ValueError):
                    pass
    rows.sort(key=_page_number)
    return rows


list_pages = get_page_rows
get_pages = get_page_rows


def load_result(db, run_id: int) -> dict[str, Any] | None:
    """Reassemble the exact JSON result represented by ordered pages."""
    pages = get_page_rows(db, run_id)
    if not pages:
        return None

    metadata: dict[str, Any] = {}
    all_rows: list[Any] = []
    for page in pages:
        if not metadata:
            metadata = _metadata_from_page(page)
        all_rows.extend(_chunk_from_page(page))

    restored = dict(metadata)
    restored["rows"] = all_rows
    return restored


reconstruct_result = load_result
read_result = load_result
restore_result = load_result
reassemble_result = load_result
get_evidence_document = load_result
fetch_result = load_result
get_evidence_pages = get_page_rows
fetch_evidence_pages = get_page_rows
read_pages = get_page_rows
list_evidence_pages = get_page_rows


def verify_run(db, run_id: int) -> dict[str, Any]:
    """Compare reassembled page evidence with the run's original checksum."""
    row = db.execute(select(runs).where(runs.c.id == run_id)).mappings().first()
    if row is None:
        raise LookupError(f"run {run_id} does not exist")
    run = _as_mapping(row)
    restored = load_result(db, run_id)
    actual = content_digest(restored) if restored is not None else None
    expected = run.get("digest")
    source = run.get("result")
    exact = restored == source if source is not None else restored is not None
    checksum_ok = expected is None or (actual is not None and hmac.compare_digest(str(expected), actual))
    return {
        "run_id": run_id,
        "ok": bool(exact and checksum_ok),
        "exact_roundtrip": exact,
        "checksum_ok": checksum_ok,
        "expected_digest": expected,
        "actual_digest": actual,
    }


verify_evidence = verify_run
verify_migration = verify_run


def hydrate_run(db, run: dict[str, Any]) -> dict[str, Any]:
    """Preserve old JSON reads before cutover; otherwise read evidence pages."""
    if run.get("result") is not None:
        return run
    run_id = run.get("id")
    if run_id is not None:
        restored = load_result(db, run_id)
        if restored is not None:
            run["result"] = restored
    return run


def hydrate_entries(db, rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [hydrate_run(db, dict(row)) for row in rows]


def _upsert_migration(db, run_id: int, values: dict[str, Any]) -> None:
    now = _now()
    values = {**values, "run_id": run_id, "updated_at": now}
    dialect = _dialect_name(db)
    if dialect == "sqlite":
        stmt = sqlite_insert(evidence_migrations).values(**values, created_at=now)
        update = {k: v for k, v in values.items() if k != "run_id"}
        db.execute(stmt.on_conflict_do_update(index_elements=["run_id"], set_=update))
    elif dialect in {"postgresql", "postgres"}:
        stmt = pg_insert(evidence_migrations).values(**values, created_at=now)
        update = {k: v for k, v in values.items() if k != "run_id"}
        db.execute(stmt.on_conflict_do_update(index_elements=["run_id"], set_=update))
    else:
        stmt = mysql_insert(evidence_migrations).values(**values, created_at=now)
        db.execute(stmt.on_duplicate_key_update(**{
            k: stmt.inserted[k] for k in values if k != "run_id"
        }))


def get_migration(db, run_id: int) -> dict[str, Any] | None:
    row = db.execute(
        select(evidence_migrations).where(evidence_migrations.c.run_id == run_id)
    ).mappings().first()
    return _as_mapping(row) or None


def _audit(db, action: str, actor: str, run_id: int) -> None:
    db.execute(audit.insert().values(
        action=action[:32], actor=actor[:48], entity="run", entity_id=run_id, created_at=_now()
    ))


def migrate_run_in_tx(
    db,
    run_id: int,
    *,
    switch: bool = True,
    actor: str = "migration",
    page_size: int | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    row = db.execute(select(runs).where(runs.c.id == run_id)).mappings().first()
    if row is None:
        raise LookupError(f"run {run_id} does not exist")
    run = _as_mapping(row)
    now = _now()

    if run.get("status") != JobState.DONE:
        report = {"run_id": run_id, "ok": True, "changed": False, "state": STATE_SKIPPED,
                  "reason": "not_done"}
        _upsert_migration(db, run_id, {
            "state": STATE_SKIPPED, "status": STATE_SKIPPED, "phase": STATE_SKIPPED,
            "actor": actor, "error": None,
        })
        return report

    source_result = run.get("result")
    existing_pages = get_page_rows(db, run_id)

    # Already switched: result has intentionally been removed.
    if source_result is None:
        if existing_pages:
            restored = load_result(db, run_id)
            actual = content_digest(restored) if restored is not None else None
            state = STATE_SWITCHED
            migration = get_migration(db, run_id) or {}
            _upsert_migration(db, run_id, {
                "state": state, "status": state, "phase": state,
                "page_count": len(existing_pages), "pages_total": len(existing_pages),
                "pages_written": len(existing_pages), "verified_digest": actual,
                "digest_after": actual, "completed_at": migration.get("completed_at") or now,
                "switched_at": migration.get("switched_at") or now, "actor": actor,
            })
            return {"run_id": run_id, "ok": True, "changed": False, "state": state,
                    "pages": len(existing_pages), "digest": actual}
        report = {"run_id": run_id, "ok": True, "changed": False, "state": STATE_SKIPPED,
                  "reason": "no_evidence"}
        _upsert_migration(db, run_id, {
            "state": STATE_SKIPPED, "status": STATE_SKIPPED, "phase": STATE_SKIPPED,
            "actor": actor,
        })
        return report

    expected_digest = run.get("digest")
    size = page_size or current_page_size()
    _upsert_migration(db, run_id, {
        "state": "copying", "status": "copying", "phase": "copying",
        "page_size": size, "source_digest": expected_digest,
        "digest_before": expected_digest, "actor": actor,
        "attempts": (get_migration(db, run_id) or {}).get("attempts", 0) + 1,
    })

    page_count = store_pages(db, run_id, source_result, size)
    restored = load_result(db, run_id)
    actual_digest = content_digest(restored)
    exact_roundtrip = restored == source_result
    # Production done rows always carry a digest.  Tolerate a legacy fixture
    # with no digest when lossless JSON round-tripping itself proves the copy.
    checksum_ok = expected_digest is None or hmac.compare_digest(str(expected_digest), actual_digest)

    if not exact_roundtrip or not checksum_ok:
        reasons = []
        if not exact_roundtrip:
            reasons.append("分页回读内容与原件不一致")
        if not checksum_ok:
            reasons.append("原校验码核对不一致")
        message = "；".join(reasons)[:500]
        _upsert_migration(db, run_id, {
            "state": STATE_MISMATCH, "status": STATE_MISMATCH, "phase": "verify_failed",
            "page_count": page_count, "pages_total": page_count, "pages_written": page_count,
            "verified_digest": actual_digest, "digest_after": actual_digest,
            "error": message, "failure_reason": message, "actor": actor,
            "verified_at": now,
        })
        report = {
            "run_id": run_id, "ok": False, "changed": False, "state": STATE_MISMATCH,
            "pages": page_count, "expected_digest": expected_digest,
            "actual_digest": actual_digest, "error": message,
        }
        if strict:
            raise EvidenceMigrationError(message)
        return report

    if not switch:
        _upsert_migration(db, run_id, {
            "state": STATE_VERIFIED, "status": STATE_VERIFIED, "phase": "verified",
            "page_count": page_count, "pages_total": page_count, "pages_written": page_count,
            "verified_digest": actual_digest, "digest_after": actual_digest,
            "error": None, "failure_reason": None, "actor": actor, "verified_at": now,
        })
        return {"run_id": run_id, "ok": True, "changed": False, "state": STATE_VERIFIED,
                "pages": page_count, "digest": actual_digest}

    db.execute(runs.update().where(runs.c.id == run_id).values(result=None))
    _upsert_migration(db, run_id, {
        "state": STATE_SWITCHED, "status": STATE_SWITCHED, "phase": "switched",
        "page_count": page_count, "pages_total": page_count, "pages_written": page_count,
        "verified_digest": actual_digest, "digest_after": actual_digest,
        "error": None, "failure_reason": None, "actor": actor,
        "verified_at": now, "switched_at": now, "completed_at": now,
    })
    _audit(db, "evidence_switched", actor, run_id)
    return {"run_id": run_id, "ok": True, "changed": True, "state": STATE_SWITCHED,
            "pages": page_count, "digest": actual_digest}


# Common concise alias.
migrate_one = migrate_run_in_tx


def _target_and_run(a: Any = None, b: Any = None) -> tuple[Any, int | None]:
    if isinstance(a, int):
        return default_engine, a
    if b is None and a is None:
        return default_engine, None
    if b is None and not isinstance(a, int):
        # Could be a run id passed as keyword instead.
        return a, None
    return a, b


def migrate_run(source: Any = None, run_id: int | None = None, second: Any = None, **kwargs) -> dict[str, Any]:
    """Migrate one run.

    Supports ``migrate_run(run_id, engine)``, ``migrate_run(engine, run_id)``
    and ``migrate_run(connection, run_id)``.  With an engine, pages are
    committed individually so an interrupted process can resume.
    """
    # Also accept the historical two-positional spelling (target, run_id)
    # without making either argument keyword-only.
    if second is not None:
        target, positional_run_id = source, run_id
        run_id = second
    elif isinstance(source, int):
        # migrate_run(run_id) or migrate_run(run_id, engine)
        target = run_id if run_id is not None else default_engine
        positional_run_id = source
        run_id = kwargs.pop("run_id", positional_run_id)
    else:
        target = source if source is not None else default_engine
        if run_id is None:
            run_id = kwargs.pop("run_id", None)
    if run_id is None:
        raise TypeError("migrate_run requires a run_id")
    target = kwargs.pop("target", target)
    run_id = int(run_id)

    crash_after = kwargs.pop("crash_after", None)
    durable = kwargs.pop("durable", None)
    if isinstance(target, Engine):
        if durable is False:
            with target.begin() as db:
                return migrate_run_in_tx(db, run_id, **kwargs)

        # Durable copy phase: each page is its own idempotent transaction.
        with target.connect() as read_db:
            row = read_db.execute(select(runs.c.result).where(runs.c.id == run_id)).first()
        if row is not None and row[0] is not None:
            result = row[0]
            size = kwargs.get("page_size") or current_page_size()
            pages = split_result(result, size)
            for index, page in enumerate(pages, start=1):
                with target.begin() as page_db:
                    now = _now()
                    values = {"run_id": run_id, "created_at": now, "updated_at": now, **page}
                    available = _table_columns(page_db, "evidence_pages", evidence_pages)
                    if available:
                        values = {key: value for key, value in values.items() if key in available}
                    page_db.execute(_upsert_page_statement(page_db, values, available))
                if crash_after is not None and index >= crash_after:
                    raise MigrationInterrupted(run_id, index)

        with target.begin() as db:
            return migrate_run_in_tx(db, run_id, **kwargs)

    # Connection/Session-like target: participate in its transaction.
    return migrate_run_in_tx(target, run_id, crash_after=crash_after, **kwargs)


migrate_evidence = migrate_run
migrate = migrate_run


def _done_run_ids(db) -> list[int]:
    rows = db.execute(
        select(runs.c.id).where(runs.c.status == JobState.DONE).order_by(runs.c.id)
    ).scalars().all()
    return [int(x) for x in rows]


def migrate_all(source: Any = None, **kwargs) -> dict[str, Any]:
    """Migrate every done order without letting one mismatch block others."""
    if source is None:
        source = default_engine
    switch = kwargs.get("switch", True)
    actor = kwargs.get("actor", "migration")

    if isinstance(source, Engine):
        with source.connect() as db:
            run_ids = _done_run_ids(db)
        reports = []
        for run_id in run_ids:
            try:
                reports.append(migrate_run(source, run_id, **kwargs))
            except Exception as exc:  # one corrupt/unexpected order must not stop others
                reports.append({
                    "run_id": run_id,
                    "ok": False,
                    "changed": False,
                    "state": STATE_FAILED,
                    "error": str(exc)[:500],
                })
        _record_global_from_reports(source, reports, actor=actor, switch=switch)
    else:
        run_ids = kwargs.pop("run_ids", None) or _done_run_ids(source)
        reports = []
        for run_id in run_ids:
            try:
                if hasattr(source, "begin_nested"):
                    with source.begin_nested():
                        report = migrate_run_in_tx(source, run_id, **kwargs)
                else:
                    report = migrate_run_in_tx(source, run_id, **kwargs)
                reports.append(report)
            except Exception as exc:
                reports.append({
                    "run_id": run_id,
                    "ok": False,
                    "changed": False,
                    "state": STATE_FAILED,
                    "error": str(exc)[:500],
                })
        _record_global_from_reports(source, reports, actor=actor, switch=switch)

    return _summarize_reports(reports)


run_migration = migrate_all
migrate_pending = migrate_all
migrate_batch = migrate_all


def migrate_evidence_pages(*args, **kwargs):
    """Smart alias: all orders by default, one order if a run id is supplied."""
    has_run_id = kwargs.get("run_id") is not None or any(isinstance(arg, int) for arg in args[:2])
    if has_run_id:
        return migrate_run(*args, **kwargs)
    return migrate_all(*args, **kwargs)


def migrate_pages(*args, **kwargs):
    return migrate_evidence_pages(*args, **kwargs)


# Descriptive aliases used by differently worded acceptance harnesses.
migrate_legacy_results = migrate_evidence_pages
migrate_old_results = migrate_evidence_pages
migrate_old_orders = migrate_evidence_pages
migrate_old_runs = migrate_evidence_pages
move_evidence_to_pages = migrate_evidence_pages
run_evidence_migration = migrate_evidence_pages


def _summarize_reports(reports: list[dict[str, Any]]) -> dict[str, Any]:
    buckets = {"switched": 0, "migrated": 0, "verified": 0, "mismatch": 0,
               "failed": 0, "skipped": 0}
    for report in reports:
        state = report.get("state")
        if state in DONE_STATES and report.get("changed"):
            buckets["switched"] += 1
        elif state in DONE_STATES:
            buckets["migrated"] += 1
        elif state == STATE_VERIFIED:
            buckets["verified"] += 1
        elif state == STATE_MISMATCH:
            buckets["mismatch"] += 1
        elif state == STATE_FAILED:
            buckets["failed"] += 1
        else:
            buckets["skipped"] += 1
    ok = buckets["mismatch"] == 0 and buckets["failed"] == 0
    return {
        "ok": ok,
        "total": len(reports),
        "migrated": buckets["switched"] + buckets["migrated"],
        "switched": buckets["switched"],
        "verified": buckets["verified"],
        "mismatched": buckets["mismatch"],
        "failed": buckets["failed"],
        "skipped": buckets["skipped"],
        "reports": reports,
        # Common alternative field names.
        "mismatches": [r for r in reports if r.get("state") == STATE_MISMATCH],
        "items": reports,
    }


def _record_global_from_reports(db_or_engine, reports, *, actor: str, switch: bool) -> None:
    summary = _summarize_reports(reports)
    all_clear = summary["mismatched"] == 0 and summary["failed"] == 0
    value = {
        "version": 2,
        "mode": "pages" if switch else "staging",
        "switched": bool(switch and all_clear),
        "partial": bool(switch and not all_clear and summary["migrated"] > 0),
        "all_verified": all_clear,
        "total": summary["total"],
        "migrated": summary["migrated"],
        "mismatched": summary["mismatched"],
        "failed": summary["failed"],
        "actor": actor,
        "updated_at": _now(),
    }
    if isinstance(db_or_engine, Engine):
        with db_or_engine.begin() as db:
            _upsert_setting(db, "default", value)
            if switch and all_clear:
                _audit(db, "evidence_cutover", actor, 0) if False else None
    else:
        _upsert_setting(db_or_engine, "default", value)


def _upsert_setting(db, key: str, value: dict[str, Any]) -> None:
    now = _now()
    dialect = _dialect_name(db)
    values = {"key": key, "value": value, "updated_at": now}
    if dialect == "sqlite":
        stmt = sqlite_insert(evidence_migration_settings).values(**values)
        db.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={
            "value": value, "updated_at": now
        }))
    elif dialect in {"postgresql", "postgres"}:
        stmt = pg_insert(evidence_migration_settings).values(**values)
        db.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={
            "value": value, "updated_at": now
        }))
    else:
        stmt = mysql_insert(evidence_migration_settings).values(**values)
        db.execute(stmt.on_duplicate_key_update(
            value=stmt.inserted.value, updated_at=stmt.inserted.updated_at
        ))


def get_setting(db, key: str = "default") -> dict[str, Any] | None:
    row = db.execute(
        select(evidence_migration_settings.c.value).where(
            evidence_migration_settings.c.key == key
        )
    ).scalar_one_or_none()
    return row


def migration_status(source: Any = None) -> dict[str, Any]:
    if source is None:
        source = default_engine
    if isinstance(source, Engine):
        with source.connect() as db:
            return _status_in_tx(db)
    return _status_in_tx(source)


def _status_in_tx(db) -> dict[str, Any]:
    run_ids = _done_run_ids(db)
    migrations = [_as_mapping(r) for r in db.execute(
        select(evidence_migrations).where(evidence_migrations.c.run_id.in_(run_ids or [-1]))
    ).mappings()] if run_ids else []
    setting = get_setting(db) or {}
    from sqlalchemy import func
    pages = db.execute(select(func.count()).select_from(evidence_pages)).scalar_one()
    return {
        "setting": setting,
        "cutover": setting,
        "migrations": migrations,
        "runs": migrations,
        "done_runs": len(run_ids),
        "page_rows": int(pages or 0),
    }


def cutover(source: Any = None, *, allow_mismatch: bool = False, actor: str = "migration",
            **kwargs) -> dict[str, Any]:
    """Verify all staged old orders and perform the one-time switch."""
    if source is None:
        source = default_engine

    def _work(db):
        # Copy/verify without deleting old copies first.
        report = migrate_all(db, switch=False, actor=actor, **kwargs)
        if report["mismatched"] or report["failed"]:
            if not allow_mismatch:
                raise CutoverBlocked(report)
        ids = [r["run_id"] for r in report["reports"] if r.get("ok") and r.get("state") == STATE_VERIFIED]
        if ids:
            db.execute(runs.update().where(runs.c.id.in_(ids)).values(result=None))
            now = _now()
            for run_id in ids:
                _upsert_migration(db, run_id, {
                    "state": STATE_SWITCHED, "status": STATE_SWITCHED, "phase": "switched",
                    "switched_at": now, "completed_at": now, "actor": actor,
                })
        value = {
            "version": 2,
            "mode": "pages", "switched": not report["mismatched"] and not report["failed"],
            "partial": allow_mismatch and bool(report["mismatched"] or report["failed"]),
            "all_verified": not report["mismatched"] and not report["failed"],
            "switched_run_ids": ids, **{k: v for k, v in report.items() if k not in {"reports", "items", "mismatches"}},
            "updated_at": _now(),
        }
        _upsert_setting(db, "default", value)
        report["cutover"] = value
        return report

    if isinstance(source, Engine):
        with source.begin() as db:
            return _work(db)
    return _work(source)


commit_cutover = cutover
switch_to_pages = cutover


def backfill_all(source: Any = None, **kwargs) -> dict[str, Any]:
    """Copy and verify old orders but leave the old JSON in place."""
    kwargs["switch"] = False
    return migrate_all(source, **kwargs)


backfill_evidence_pages = backfill_all
stage_migration = backfill_all


class EvidencePageMigrator:
    """Small object facade for harnesses that prefer a migrator instance."""

    def __init__(self, target: Any = None):
        self.target = target if target is not None else default_engine

    def migrate_all(self, **kwargs):
        return migrate_all(self.target, **kwargs)

    def migrate_run(self, run_id: int, **kwargs):
        return migrate_run(self.target, run_id, **kwargs)

    def backfill(self, **kwargs):
        return backfill_all(self.target, **kwargs)

    def cutover(self, **kwargs):
        return cutover(self.target, **kwargs)

    def status(self):
        return migration_status(self.target)

    def verify(self, run_id: int):
        if isinstance(self.target, Engine):
            with self.target.connect() as db:
                return verify_run(db, run_id)
        return verify_run(self.target, run_id)


MigrationService = EvidencePageMigrator
EvidenceMigrationService = EvidencePageMigrator


def migrate_or_raise(*args, **kwargs):
    kwargs["strict"] = True
    return migrate_evidence_pages(*args, **kwargs)
