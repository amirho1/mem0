"""Persistent project Git synchronization and incremental vector reconciliation."""

import logging
import signal
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from uuid import UUID, uuid4

from db import SessionLocal, engine
from errors import request_id_var
from project_git import (
    GitLimits,
    GitSyncError,
    github_client,
    log_git_event,
    read_snapshot,
    resolve_ref,
)
from project_schema import GitCatalog, GitSyncJob, Project
from server_state import get_memory_instance
from sqlalchemy import or_, select, text

ACTIVE_STATUSES = ("queued", "running", "retrying")
BATCH_SIZE = 8
RETRY_DELAYS = (10, 30)
WORKER_LOCK = 1832146781
HEARTBEAT = Path("/tmp/mem0-git-sync-worker")
logger = logging.getLogger(__name__)


def now():
    return datetime.now(timezone.utc)


def active_job(db, project_id: str) -> GitSyncJob | None:
    return db.scalar(
        select(GitSyncJob).where(GitSyncJob.project_id == project_id, GitSyncJob.status.in_(ACTIVE_STATUSES))
    )


def enqueue_job(db, project: Project, limits: GitLimits) -> GitSyncJob:
    job = active_job(db, project.id)
    if job is not None:
        return job
    timestamp = now()
    job = GitSyncJob(
        id=uuid4(), project_id=project.id, status="queued", phase="queued",
        inputs={"repository": project.repository, "ref": project.branch, "paths": project.paths,
                "limits": asdict(limits)},
        progress={}, attempts=0, created_at=timestamp, updated_at=timestamp, available_at=timestamp,
    )
    db.add(job)
    db.commit()
    return job


def job_response(job: GitSyncJob) -> dict:
    return {
        "job_id": str(job.id),
        "status": job.status,
        "phase": job.phase,
        "progress": job.progress,
        "attempts": job.attempts,
        "commit": job.commit_sha,
        "error": job.error,
        "result": job.result,
        "created_at": job.created_at.isoformat(),
        "updated_at": job.updated_at.isoformat(),
        "retry_at": job.available_at.isoformat() if job.status == "retrying" else None,
    }


def claim_job() -> GitSyncJob | None:
    """Only the worker holding the advisory lock may claim or recover work."""
    with SessionLocal.begin() as db:
        timestamp = now()
        job = db.scalar(
            select(GitSyncJob)
            .where(
                or_(
                    GitSyncJob.status == "running",
                    (GitSyncJob.status.in_(("queued", "retrying"))) & (GitSyncJob.available_at <= timestamp),
                )
            )
            .order_by((GitSyncJob.status == "running").desc(), GitSyncJob.created_at, GitSyncJob.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return None
        if job.attempts > len(RETRY_DELAYS):
            finish_failed(db, job, "The sync worker stopped before finishing its final attempt.")
            return None
        job.status = "running"
        job.phase = "discovering"
        job.attempts += 1
        job.error = None
        job.updated_at = timestamp
        return job


def checkpoint(job_id: UUID, **values):
    with SessionLocal.begin() as db:
        job = db.get(GitSyncJob, job_id)
        for key, value in values.items():
            setattr(job, key, value)
        job.updated_at = now()


def finish_failed(db, job, error, *, error_code: str | None = None):
    timestamp = now()
    job.status = "failed"
    job.error = error
    job.updated_at = timestamp
    result = {"status": "failed", "error": error, "commit": job.commit_sha, "at": timestamp.isoformat()}
    if error_code:
        result["code"] = error_code
    job.result = result
    db.get(Project, job.project_id).last_sync = job.result


def record_failure(
    job_id: UUID,
    error: str,
    retryable: bool,
    *,
    error_code: str | None = None,
    retry_after: int | None = None,
    http_status: int | None = None,
    endpoint: str | None = None,
    github_request_id: str | None = None,
    content_type: str | None = None,
    exception_type: str | None = None,
):
    with SessionLocal.begin() as db:
        job = db.get(GitSyncJob, job_id)
        inputs = job.inputs or {}
        if retryable and job.attempts <= len(RETRY_DELAYS):
            delay = max(RETRY_DELAYS[job.attempts - 1], min(retry_after or 0, 300))
            job.status = "retrying"
            job.error = error
            job.updated_at = now()
            job.available_at = job.updated_at + timedelta(seconds=delay)
            retry_status = f"job_retry_scheduled (attempt {job.attempts}/{len(RETRY_DELAYS) + 1}, delay={delay}s)"
            log_level = logging.WARNING
            event = "git_sync_job_retrying"
        else:
            finish_failed(db, job, error, error_code=error_code)
            retry_status = "retries_exhausted" if retryable else "non_retryable"
            log_level = logging.ERROR
            event = "git_sync_job_failed"
        log_git_event(
            log_level,
            event,
            http_status=http_status,
            endpoint=endpoint,
            github_request_id=github_request_id,
            content_type=content_type,
            repository=inputs.get("repository"),
            branch=inputs.get("ref"),
            job_id=str(job.id),
            exception_type=exception_type,
            retry_status=retry_status,
            error_code=error_code,
        )


def publish(job_id: UUID, snapshot):
    with SessionLocal.begin() as db:
        job = db.get(GitSyncJob, job_id)
        project = db.get(Project, job.project_id)
        db.merge(GitCatalog(project_id=project.id, assets=snapshot.assets, skipped=snapshot.skipped))
        job.status = "succeeded"
        job.phase = "complete"
        job.updated_at = now()
        job.result = {
            "status": "succeeded", "commit": job.commit_sha, "at": job.updated_at.isoformat(),
            "files": len(snapshot.knowledge), "assets": len(snapshot.assets), "skipped": len(snapshot.skipped),
            "discovered": len(snapshot.knowledge) + len(snapshot.assets) + len(snapshot.skipped),
        }
        project.last_sync = job.result


def source_rows(memory, agent_id):
    [rows] = memory.vector_store.list(filters={"agent_id": agent_id, "git_source": "*"}, top_k=None)
    existing = {}
    duplicates = []
    for row in sorted(rows, key=lambda row: str(row.id)):
        source = row.payload["git_source"]
        slot = existing.setdefault(source["path"], {})
        if source["part"] in slot:
            duplicates.append(row.id)
        else:
            slot[source["part"]] = row
    return existing, duplicates


def run_job(job: GitSyncJob, guard):
    with SessionLocal() as db:
        project = db.get(Project, job.project_id)
        saved = (project.repository, project.branch, project.paths)
    inputs = job.inputs
    repository, ref, paths = inputs["repository"], inputs["ref"], inputs["paths"]
    if saved != (repository, ref, paths):
        raise GitSyncError("The project's Git settings changed. Start a new sync.")
    limits = GitLimits(**inputs["limits"])
    memory = get_memory_instance()
    agent_id = f"project:{job.project_id}"
    existing, duplicates = source_rows(memory, agent_id)
    commit, tree = job.commit_sha, job.tree_sha

    def progress(phase, completed, total):
        guard()
        checkpoint(job.id, phase=phase, progress={"completed": completed, "total": total})

    with github_client(repository, branch=ref, job_id=str(job.id), guard=guard) as client:
        if commit is None:
            commit, tree = resolve_ref(client, ref)
            guard()
            checkpoint(job.id, commit_sha=commit, tree_sha=tree)
        snapshot = read_snapshot(
            client, repository, commit, tree, paths, existing, limits,
            lambda completed, total: progress("discovering", completed, total),
        )

    progress("indexing", 0, snapshot.total_chunks)
    completed = 0
    for path, (blob, contents) in snapshot.knowledge.items():
        for index, content in enumerate(contents):
            guard()
            source = {
                "repository": repository, "branch": ref, "path": path, "commit": commit,
                "blob": blob, "part": index, "parts": len(contents), "chunk_length": limits.chunk_length,
            }
            old = existing.get(path, {}).pop(index, None)
            if old is None:
                added = memory.add(content, agent_id=agent_id, metadata={"git_source": source}, infer=False)
                if not added["results"]:
                    raise GitSyncError("Mem0 did not store a knowledge chunk.", retryable=True)
            elif old.payload["data"] != content:
                memory.update(old.id, text=content, metadata={"git_source": source})
            elif old.payload["git_source"] != source:
                memory.vector_store.update(old.id, payload={**old.payload, "git_source": source})
            completed += 1
            if completed % BATCH_SIZE == 0 or completed == snapshot.total_chunks:
                progress("indexing", completed, snapshot.total_chunks)

    stale = duplicates + [row.id for slots in existing.values() for row in slots.values()]
    progress("finalizing", 0, len(stale))
    for index, memory_id in enumerate(stale, 1):
        guard()
        memory.delete(memory_id)
        if index % BATCH_SIZE == 0 or index == len(stale):
            progress("finalizing", index, len(stale))
    guard()
    publish(job.id, snapshot)


class WorkerStopping(Exception):
    pass


def worker_loop(stop: Event):
    # A dedicated autocommit connection releases this session lock when the worker dies.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        while not stop.is_set():
            HEARTBEAT.touch()
            if connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": WORKER_LOCK}):
                break
            stop.wait(2)
        else:
            return

        def guard():
            if stop.is_set():
                raise WorkerStopping
            connection.execute(text("SELECT 1"))
            HEARTBEAT.touch()

        try:
            while not stop.is_set():
                guard()
                job = claim_job()
                if job is None:
                    stop.wait(2)
                    continue
                token = request_id_var.set(str(job.id)[:8])
                try:
                    run_job(job, guard)
                    log_git_event(
                        logging.INFO,
                        "git_sync_job_succeeded",
                        repository=(job.inputs or {}).get("repository"),
                        branch=(job.inputs or {}).get("ref"),
                        job_id=str(job.id),
                        retry_status="succeeded",
                    )
                except WorkerStopping:
                    return
                except GitSyncError as error:
                    guard()
                    record_failure(
                        job.id,
                        str(error),
                        error.retryable,
                        error_code=error.code,
                        retry_after=error.retry_after,
                        http_status=error.http_status,
                        endpoint=error.endpoint,
                        github_request_id=error.github_request_id,
                        content_type=error.content_type,
                        exception_type=type(error).__name__,
                    )
                except Exception as error:
                    guard()
                    record_failure(
                        job.id,
                        "Mem0 or GitHub did not finish indexing.",
                        retryable=True,
                        error_code="unexpected_sync_error",
                        exception_type=type(error).__name__,
                    )
                finally:
                    request_id_var.reset(token)
        except WorkerStopping:
            return
        finally:
            if not connection.invalidated:
                connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": WORKER_LOCK})


def main():
    # Initialize the same configured Mem0 runtime as the API, without serving HTTP.
    import main as server_main
    from openai import OpenAI

    memory = server_main.get_memory_instance()
    client = getattr(memory.embedding_model, "client", None)
    if isinstance(client, OpenAI):
        memory.embedding_model.client = client.with_options(timeout=30, max_retries=0)
    stop = Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    worker_loop(stop)


if __name__ == "__main__":
    main()
