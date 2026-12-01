"""Admin dashboard projects backed by the production PostgreSQL Mem0 stack."""

import logging
import re
from datetime import datetime, timezone
from pathlib import PurePosixPath
from time import monotonic
from typing import Annotated
from uuid import UUID, uuid4

from auth import require_admin
from db import get_db
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from project_git import GitSyncError, read_snapshot
from project_schema import Project
from psycopg import sql
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from schemas import serialize_memory
from server_state import get_memory_instance
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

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
        row.last_sync = None
    for key, value in body.model_dump().items():
        setattr(row, key, value)
    db.commit()
    return project_response(row)


@router.delete("/{project_id}", status_code=204)
def delete_project(project_id: Slug, db: DB, delete_memories: bool = False):
    row = project_row(db, project_id, lock=True)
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


def sync_repository(project: Project) -> dict:
    memory = get_memory_instance()
    agent_id = agent(project.id)
    deadline = monotonic() + 70
    # The DB row lock serializes syncs. Scan actual vectors so a retry sees work committed before a partial failure.
    [rows] = memory.vector_store.list(filters={"agent_id": agent_id, "git_source": "*"}, top_k=None)
    existing = {}
    duplicates = []
    for row in rows:
        source = row.payload["git_source"]
        slot = existing.setdefault(source["path"], {})
        if source["part"] in slot:
            duplicates.append(row.id)
        else:
            slot[source["part"]] = row

    sha, snapshot = read_snapshot(project.repository, project.branch, project.paths, existing, deadline)
    for path, (blob, contents) in snapshot.items():
        for index, content in enumerate(contents):
            if monotonic() > deadline:
                raise GitSyncError("The sync ran out of time. Retry to pick up completed work.")
            source = {
                "repository": project.repository,
                "branch": project.branch,
                "path": path,
                "commit": sha,
                "blob": blob,
                "part": index,
                "parts": len(contents),
            }
            old = existing.get(path, {}).pop(index, None)
            if old is None:
                memory.add(content, agent_id=agent_id, metadata={"git_source": source}, infer=False)
            elif old.payload["data"] != content:
                memory.update(old.id, text=content, metadata={"git_source": source})
            elif old.payload["git_source"] != source:
                memory.vector_store.update(old.id, payload={**old.payload, "git_source": source})

    for memory_id in duplicates + [row.id for slots in existing.values() for row in slots.values()]:
        if monotonic() > deadline:
            raise GitSyncError("The sync ran out of time. Retry to pick up completed work.")
        memory.delete(memory_id)
    return {"status": "succeeded", "commit": sha, "files": len(snapshot)}


@router.post("/{project_id}/sync")
def sync_project(project_id: Slug, db: DB):
    row = project_row(db, project_id, lock=True)
    if not row.repository:
        raise HTTPException(422, "Save the GitHub settings before syncing.")
    try:
        status = sync_repository(row)
    except GitSyncError as error:
        status = {"status": "failed", "error": str(error)}
    except Exception:
        logging.getLogger(__name__).exception("Project sync failed")
        status = {"status": "failed", "error": "Mem0 or GitHub did not finish the sync. Try again."}
    row.last_sync = {**status, "at": datetime.now(timezone.utc).isoformat()}
    db.commit()
    return row.last_sync
