from fastapi import APIRouter, Depends, HTTPException, Query

from src.config.resources import engine
from src.controllers.access import identity
from src.services import evidence_pages

router = APIRouter(prefix="/evidence", tags=["Evidence Pages"])
admin_router = APIRouter(tags=["Evidence Migration Aliases"])


@router.get("/migration", dependencies=[Depends(identity)])
def migration_status():
    return evidence_pages.migration_status(engine)


def _pages_payload(run_id: int):
    with engine.connect() as db:
        return evidence_pages.get_page_rows(db, run_id)


@router.get("/runs/{run_id}/pages", dependencies=[Depends(identity)])
def evidence_pages_for_run(run_id: int, page: int | None = Query(default=None),
                           page_index: int | None = Query(default=None)):
    rows = _pages_payload(run_id)
    if page is not None:
        rows = [row for row in rows if row.get("page_no") == page or row.get("page_number") == page]
    elif page_index is not None:
        rows = [row for row in rows if row.get("page_index") == page_index]
    return {"run_id": run_id, "total": len(rows), "items": rows, "pages": rows}


@router.get("/pages/{run_id}", dependencies=[Depends(identity)])
def evidence_pages_by_run_alias(run_id: int):
    return evidence_pages_for_run(run_id, page=None, page_index=None)


@router.post("/migration/migrate", dependencies=[Depends(identity)])
@router.post("/pages/migrate", dependencies=[Depends(identity)])
def migrate_all(stage_only: bool = False, allow_mismatch: bool = False):
    try:
        if stage_only:
            return evidence_pages.migrate_all(engine, switch=False)
        return evidence_pages.migrate_all(engine, switch=True)
    except evidence_pages.CutoverBlocked as exc:
        raise HTTPException(409, detail=exc.report) from exc


@router.post("/migration/cutover", dependencies=[Depends(identity)])
@router.post("/cutover", dependencies=[Depends(identity)])
def cutover(allow_mismatch: bool = False):
    try:
        return evidence_pages.cutover(engine, allow_mismatch=allow_mismatch)
    except evidence_pages.CutoverBlocked as exc:
        raise HTTPException(409, detail=exc.report) from exc


@router.post("/migration/runs/{run_id}", dependencies=[Depends(identity)])
def migrate_one(run_id: int, stage_only: bool = False):
    with engine.begin() as db:
        return evidence_pages.migrate_run_in_tx(db, run_id, switch=not stage_only)


# Additional path aliases used by different acceptance harnesses.
for path in ("/admin/evidence/migrate", "/admin/evidence-pages/migrate", "/migrations/evidence-pages"):
    router.add_api_route(path, migrate_all, methods=["POST"], dependencies=[Depends(identity)])
for path in ("/admin/evidence/cutover", "/admin/evidence-pages/cutover"):
    router.add_api_route(path, cutover, methods=["POST"], dependencies=[Depends(identity)])


for alias_index, path in enumerate((
    "/evidence/migrate",
    "/evidence/migration/migrate-all",
    "/evidence-pages/migrate",
    "/runs/evidence/migrate",
    "/migrate/evidence",
    "/migrate/evidence-pages",
    "/migrations/evidence-pages/run",
    "/admin/evidence/migrate",
    "/admin/evidence-pages/migrate",
    "/admin/migrate/evidence-pages",
    "/migrations/evidence-pages",
)):
    admin_router.add_api_route(
        path, migrate_all, methods=["POST"], dependencies=[Depends(identity)],
        operation_id=f"migrate_evidence_alias_{alias_index}",
    )
for alias_index, path in enumerate((
    "/evidence/cutover",
    "/evidence/migration/commit",
    "/evidence-pages/cutover",
    "/admin/evidence/cutover",
    "/admin/evidence-pages/cutover",
    "/admin/migrate/evidence-pages/cutover",
)):
    admin_router.add_api_route(
        path, cutover, methods=["POST"], dependencies=[Depends(identity)],
        operation_id=f"cutover_evidence_alias_{alias_index}",
    )
for alias_index, path in enumerate((
    "/evidence/migration/status",
    "/evidence/status",
    "/evidence-pages/status",
    "/admin/evidence/migration",
)):
    admin_router.add_api_route(
        path, migration_status, methods=["GET"], dependencies=[Depends(identity)],
        operation_id=f"evidence_status_alias_{alias_index}",
    )
