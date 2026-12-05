"""Admin dashboard projects backed by the production PostgreSQL Mem0 stack."""

import logging
import re
from contextlib import ExitStack
from pathlib import PurePosixPath
from typing import Annotated
from urllib.parse import quote
from uuid import UUID, uuid4

from auth import require_admin
from db import get_db
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from project_git import GitLimits, GitSyncError, asset_id, log_git_event, open_asset
from project_schema import GitCatalog, GitSyncJob, Project
from project_sync import active_job, enqueue_job, job_response
from psycopg import sql
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from schemas import serialize_memory
from server_state import get_memory_instance
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

router = APIRouter(prefix="/projects", tags=["projects"], dependencies=[Depends(require_admin)])
DB = Annotated[Session, Depends(get_db)]
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,47}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16_384)]
REPOSITORY = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}")
SCOPED_USER = r"^[a-z0-9][a-z0-9_-]{0,47}(~[a-z0-9][a-z0-9_-]{0,47}){2}$"
SCOPE_SQL = sql.SQL(
    "(payload->>'agent_id' = %s OR (split_part(payload->>'user_id', '~', 1) = %s AND payload->>'user_id' ~ %s))"
)


class ProjectSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, StringConstraints(strip_whitespace=True)] = Field(min_length=1, max_length=100)
    description: Annotated[str, StringConstraints(strip_whitespace=True)] = Field(default="", max_length=2000)
    instructions: str = Field(default="", max_length=32_768)
    repository: Annotated[str, StringConstraints(strip_whitespace=True)] = Field(default="", max_length=140)
    branch: Annotated[str, StringConstraints(strip_whitespace=True)] = Field(default="", max_length=200)
    paths: list[str] = Field(default_factory=list, max_length=24)

    @model_validator(mode="after")
    def validate_repository(self):
        if not (self.repository or self.branch or self.paths):
            return self
        if not REPOSITORY.fullmatch(self.repository) or self.repository.split("/")[1] in {".", ".."}:
            raise ValueError("Enter a GitHub repository as owner/repository.")
        self.repository = self.repository.lower()
        if not self.branch or self.branch.startswith("-") or re.search(r"[\s~^:?*\[\\\x00-\x1f]|\.\.|@\{", self.branch):
            raise ValueError("Enter a valid GitHub branch.")
        normalized = [path.strip().rstrip("/") for path in self.paths]
        if not normalized or any(
            not path
            or len(path) > 500
            or path.startswith("/")
            or "\\" in path
            or ".." in PurePosixPath(path).parts
            or str(PurePosixPath(path)) != path
            or any(ord(char) < 32 for char in path)
            for path in normalized
        ):
            raise ValueError("Enter relative file or directory paths, one per line. Use . for the repository root.")
        self.paths = list(dict.fromkeys(normalized))
        return self


class ProjectCreate(ProjectSettings):
    id: Slug | None = None


class MemoryText(BaseModel):
    text: Text


class MemorySearch(BaseModel):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]


def project_row(db: Session, project_id: str, *, lock: bool = False) -> Project:
    row = db.get(Project, project_id, with_for_update=lock)
    if row is None:
        raise HTTPException(404, "Project not found.")
    return row


def agent(project_id: str) -> str:
    return f"project:{project_id}"


def project_vectors(project_id: str, projection, suffix=sql.SQL(""), params=()):
    store = get_memory_instance().vector_store
    store._ensure_collection()
    with store._get_cursor() as cursor:
        cursor.execute(
            sql.SQL("SELECT {} FROM {} WHERE {} {}").format(projection, store._col(), SCOPE_SQL, suffix),
            (agent(project_id), project_id, SCOPED_USER, *params),
        )
        return cursor.fetchall()


def project_response(row: Project, count: int | None = None) -> dict:
    if count is None:
        [(count,)] = project_vectors(row.id, sql.SQL("count(*)"))
    return {
        "id": row.id,
        "memory_count": count,
        "last_sync": row.last_sync,
        **ProjectSettings.model_validate(row, from_attributes=True).model_dump(),
    }


def editable_memory(item: dict | None) -> None:
    if item and (item.get("metadata") or {}).get("git_source"):
        raise HTTPException(409, "Edit the source in GitHub and sync the project to update this memory.")


def scoped_memory(project_id: str, memory_id: UUID) -> dict:
    item = get_memory_instance().get(str(memory_id))
    if item:
        user_id = item.get("user_id") or ""
        if item.get("agent_id") == agent(project_id) or (
            user_id.startswith(project_id + "~") and re.fullmatch(SCOPED_USER, user_id)
        ):
            return item
    raise HTTPException(404, "Memory not found in this project.")


@router.get("")
def list_projects(db: DB):
    return [project_response(row) for row in db.scalars(select(Project).order_by(Project.name, Project.id))]


@router.post("", status_code=201)
def create_project(body: ProjectCreate, db: DB):
    project_id = body.id or f"p-{uuid4().hex}"
    row = Project(id=project_id, **body.model_dump(exclude={"id"}))
    db.add(row)
    try:
        db.commit()
    except IntegrityError as error:
        raise HTTPException(409, "That project ID is already in use.") from error
    return project_response(row)


@router.get("/{project_id}")
def get_project(project_id: Slug, db: DB):
    return project_response(project_row(db, project_id))


@router.put("/{project_id}")
def update_project(project_id: Slug, body: ProjectSettings, db: DB):
    row = project_row(db, project_id, lock=True)
    if (row.repository, row.branch, row.paths) != (body.repository, body.branch, body.paths):
        require_idle_project(db, project_id)
        row.last_sync = None
        catalog = db.get(GitCatalog, project_id)
        if catalog is not None:
            db.delete(catalog)
    for key, value in body.model_dump().items():
        setattr(row, key, value)
    db.commit()
    return project_response(row)


@router.delete("/{project_id}", status_code=204)
def delete_project(project_id: Slug, db: DB, delete_memories: bool = False):
    row = project_row(db, project_id, lock=True)
    require_idle_project(db, project_id)
    if delete_memories:
        memory = get_memory_instance()
        for (memory_id,) in project_vectors(project_id, sql.SQL("id")):
            memory.delete(str(memory_id))
    db.delete(row)
    db.commit()
    return Response(status_code=204)


@router.get("/{project_id}/memories")
def list_memories(project_id: Slug, db: DB, offset: Annotated[int, Query(ge=0)] = 0):
    project_row(db, project_id)
    rows = project_vectors(
        project_id,
        sql.SQL("id, payload"),
        sql.SQL("ORDER BY payload->>'created_at' DESC NULLS LAST, id LIMIT 21 OFFSET %s"),
        (offset,),
    )
    return {
        "results": [serialize_memory(memory_id, payload) for memory_id, payload in rows[:20]],
        "has_more": len(rows) > 20,
    }


@router.post("/{project_id}/search")
def search_memories(project_id: Slug, body: MemorySearch, db: DB):
    project_row(db, project_id)
    legacy = [
        user_id
        for (user_id,) in project_vectors(project_id, sql.SQL("DISTINCT payload->>'user_id'"))
        if user_id and user_id.startswith(project_id + "~") and re.fullmatch(SCOPED_USER, user_id)
    ]
    filters = {"agent_id": agent(project_id)}
    if legacy:
        filters = {"agent_id": "*", "OR": [{"agent_id": agent(project_id)}, {"user_id": {"in": legacy}}]}
    return get_memory_instance().search(query=body.query, filters=filters, top_k=20)


@router.post("/{project_id}/memories", status_code=201)
def add_memory(project_id: Slug, body: MemoryText, db: DB):
    project_row(db, project_id, lock=True)
    return get_memory_instance().add(body.text, agent_id=agent(project_id), infer=False)


@router.get("/{project_id}/memories/{memory_id}")
def get_memory(project_id: Slug, memory_id: UUID, db: DB):
    project_row(db, project_id)
    return scoped_memory(project_id, memory_id)


@router.put("/{project_id}/memories/{memory_id}")
def update_memory(project_id: Slug, memory_id: UUID, body: MemoryText, db: DB):
    project_row(db, project_id, lock=True)
    editable_memory(scoped_memory(project_id, memory_id))
    get_memory_instance().update(str(memory_id), text=body.text)
    return scoped_memory(project_id, memory_id)


@router.delete("/{project_id}/memories/{memory_id}", status_code=204)
def delete_memory(project_id: Slug, memory_id: UUID, db: DB):
    project_row(db, project_id, lock=True)
    editable_memory(scoped_memory(project_id, memory_id))
    get_memory_instance().delete(str(memory_id))
    return Response(status_code=204)


def require_idle_project(db: Session, project_id: str) -> None:
    if active_job(db, project_id):
        raise HTTPException(409, "Wait for the current Git sync to finish.")


@router.post("/{project_id}/sync", status_code=202)
def sync_project(project_id: Slug, db: DB, response: Response):
    row = project_row(db, project_id, lock=True)
    if not row.repository:
        raise HTTPException(422, "Save the GitHub settings before syncing.")
    try:
        job = enqueue_job(db, row, GitLimits.from_env())
    except ValueError as error:
        raise HTTPException(503, str(error)) from error
    log_git_event(
        logging.INFO,
        "git_sync_job_queued",
        repository=row.repository,
        branch=row.branch,
        job_id=str(job.id),
        retry_status="queued",
    )
    response.headers["Location"] = f"/projects/{project_id}/sync/{job.id}"
    return job_response(job)


@router.get("/{project_id}/sync")
def latest_sync_job(project_id: Slug, db: DB):
    project_row(db, project_id)
    job = active_job(db, project_id) or db.scalar(
        select(GitSyncJob).where(GitSyncJob.project_id == project_id)
        .order_by(GitSyncJob.created_at.desc(), GitSyncJob.id.desc()).limit(1)
    )
    return job_response(job) if job else None


@router.get("/{project_id}/sync/skipped")
def skipped_files(project_id: Slug, db: DB, offset: Annotated[int, Query(ge=0)] = 0):
    project_row(db, project_id)
    catalog = db.get(GitCatalog, project_id)
    skipped = catalog.skipped if catalog else []
    return {"results": skipped[offset:offset + 100], "has_more": offset + 100 < len(skipped)}


@router.get("/{project_id}/sync/{job_id}")
def get_sync_job(project_id: Slug, job_id: UUID, db: DB):
    job = db.get(GitSyncJob, job_id)
    if job is None or job.project_id != project_id:
        raise HTTPException(404, "Sync job not found in this project.")
    return job_response(job)


@router.get("/{project_id}/assets")
def list_assets(project_id: Slug, db: DB):
    project_row(db, project_id)
    catalog = db.get(GitCatalog, project_id)
    return {"assets": [{"id": asset_id(asset["path"]), **asset} for asset in catalog.assets] if catalog else []}


@router.get("/{project_id}/assets/{identifier}")
def get_asset(
    project_id: Slug,
    identifier: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")],
    db: DB,
    preview: bool = False,
):
    catalog = db.get(GitCatalog, project_id)
    asset = next((item for item in catalog.assets if asset_id(item["path"]) == identifier), None) if catalog else None
    if asset is None:
        raise HTTPException(404, "Asset not found in this project.")

    db.rollback()  # Release the read transaction before opening a potentially long stream.
    upstream = ExitStack()
    try:
        parts = upstream.enter_context(open_asset(asset, GitLimits.from_env().max_asset_bytes))
    except (GitSyncError, ValueError) as error:
        upstream.close()
        if not isinstance(error, GitSyncError):
            log_git_event(
                logging.ERROR,
                "github_asset_failed",
                endpoint=f"/repos/{asset.get('repository')}/git/blobs/{asset.get('blob')}",
                repository=asset.get("repository"),
                exception_type=type(error).__name__,
                retry_status="on_demand_failed",
                error_code="invalid_git_limits",
            )
        raise HTTPException(502, "GitHub could not deliver the registered asset. Check access or resync.") from None

    def stream():
        try:
            yield from parts
        except GitSyncError as error:
            log_git_event(
                logging.WARNING,
                "github_asset_stream_interrupted",
                http_status=error.http_status,
                endpoint=error.endpoint or f"/repos/{asset.get('repository')}/git/blobs/{asset.get('blob')}",
                github_request_id=error.github_request_id,
                content_type=error.content_type,
                repository=asset.get("repository"),
                exception_type=type(error).__name__,
                retry_status="on_demand_stream_interrupted",
                error_code=error.code,
            )
            # Leave the HTTP response incomplete so clients detect an interrupted download.
            raise RuntimeError("The GitHub asset stream was interrupted.") from None
        finally:
            upstream.close()

    disposition = "inline" if preview and asset["type"] == "image" else "attachment"
    media_type = "application/octet-stream" if asset["type"] == "design" else asset["mime_type"]
    return StreamingResponse(
        stream(),
        media_type=media_type,
        headers={
            "Content-Length": str(asset["size"]),
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(asset['name'], safe='')}",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
        },
        background=BackgroundTask(upstream.close),
    )
