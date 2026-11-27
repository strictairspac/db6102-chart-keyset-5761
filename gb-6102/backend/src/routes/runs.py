from fastapi import APIRouter, Depends, HTTPException, Response

from src.config.resources import engine
from src.constants.job_state import JobState
from src.controllers.access import identity, reviewer
from src.controllers.workbench import new_review
from src.schemas.reviews import ReviewEntry, ReviewInput
from src.schemas.runs import RunEntry
from src.services import evidence_pages, reviews, runs
from src.utils.serial import canonical_json

router = APIRouter(prefix="/runs", tags=["Execution"])


@router.get("", response_model=list[RunEntry], dependencies=[Depends(identity)])
def list_runs():
    with engine.connect() as db:
        return runs.list_entries(db)


@router.get("/{run_id}", response_model=RunEntry, dependencies=[Depends(identity)])
def run_detail(run_id: int):
    with engine.connect() as db:
        return runs.get(db, run_id)


@router.get("/{run_id}/review", response_model=ReviewEntry | None, dependencies=[Depends(identity)])
def review_detail(run_id: int):
    with engine.connect() as db:
        runs.get(db, run_id)
        return reviews.get(db, run_id)


@router.get("/{run_id}/pages", dependencies=[Depends(identity)])
def evidence_page_list(run_id: int):
    with engine.connect() as db:
        runs.get(db, run_id)
        pages = evidence_pages.get_page_rows(db, run_id)
    return [
        {
            "run_id": page["run_id"],
            "page_no": page["page_no"],
            "page_number": page["page_number"] or page["page_no"],
            "page_index": page["page_index"] if page["page_index"] is not None else page["page_no"] - 1,
            "row_count": page["row_count"],
            "digest": page["digest"],
            "content": page["content"],
            "rows": page["rows"],
        }
        for page in pages
    ]


@router.get("/{run_id}/evidence-pages", dependencies=[Depends(identity)])
def evidence_page_list_alias(run_id: int):
    return evidence_page_list(run_id)


@router.get("/{run_id}/evidence", dependencies=[Depends(identity)])
def evidence_page_list_alias2(run_id: int):
    return evidence_page_list(run_id)


@router.post("/{run_id}/migrate-evidence", dependencies=[Depends(identity)])
@router.post("/{run_id}/migrate", dependencies=[Depends(identity)])
def migrate_run_evidence(run_id: int, stage_only: bool = False):
    with engine.begin() as db:
        return evidence_pages.migrate_run_in_tx(db, run_id, switch=not stage_only)


@router.post("/{run_id}/review", response_model=ReviewEntry, status_code=201)
def sign(run_id: int, form: ReviewInput, user=Depends(reviewer)):
    return new_review(run_id, form, user)


@router.get("/{run_id}/export", dependencies=[Depends(identity)])
@router.get("/{run_id}/download", dependencies=[Depends(identity)])
@router.get("/{run_id}/full", dependencies=[Depends(identity)])
@router.get("/{run_id}/print", dependencies=[Depends(identity)])
def export(run_id: int):
    with engine.connect() as db:
        run = runs.get(db, run_id)
        if run["status"] != JobState.DONE:
            raise HTTPException(409, "没有可导出的执行结果")
        run["review"] = reviews.get(db, run_id)
        storage = run.get("storage", "pages" if evidence_pages.get_page_rows(db, run_id) else "legacy")
    headers = {
        "Content-Disposition": f"attachment; filename=evidence-{run_id}.json",
        "X-Evidence-Storage": storage,
    }
    if run.get("digest"):
        headers["X-Evidence-Digest"] = run["digest"]
        headers["X-Checksum-SHA256"] = run["digest"]
    return Response(canonical_json(run), media_type="application/json", headers=headers)
