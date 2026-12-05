"""Self-contained backend + mock GitHub HTTP server for Playwright E2E tests."""

import base64
import hashlib
import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from uuid import uuid4

import httpx
import project_git
import project_sync
import uvicorn
from auth import require_admin
from db import get_db
from errors import install_request_id_logging
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from project_schema import GitCatalog, GitSyncJob, Project
from pydantic import BaseModel
from routers import projects
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

install_request_id_logging()
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - [%(request_id)s] %(message)s")

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
PNG_BLOB_SHA = hashlib.sha1(f"blob {len(PNG_BYTES)}\x00".encode() + PNG_BYTES).hexdigest()
DOC_V1 = b"# Project Knowledge\n\nInitial documentation chunk."
DOC_V2 = b"# Project Knowledge\n\nUpdated documentation chunk after recovery."

STATE = {"mode": "success_v1", "calls": 0}


class MockGitHubHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-GitHub-Request-ID", f"MOCK-{STATE['mode']}-{STATE['calls']}")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        STATE["calls"] += 1
        mode = STATE["mode"]
        path = self.path.split("?", 1)[0]

        if mode == "empty_409":
            self._send(409, json.dumps({"message": "Git Repository is empty.", "status": "409"}).encode())
            return
        if mode == "bad_auth_401":
            self._send(401, json.dumps({"message": "Bad credentials", "status": "401"}).encode())
            return
        if mode == "forbidden_403":
            self._send(403, json.dumps({"message": "Resource not accessible by personal access token"}).encode())
            return
        if mode == "missing_repo_404":
            self._send(404, json.dumps({"message": "Not Found"}).encode())
            return
        if mode == "missing_branch_422":
            self._send(422, json.dumps({"message": "No commit found for SHA: main"}).encode())
            return
        if mode == "rate_limit_429":
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Retry-After", "60")
            self.send_header("X-GitHub-Request-ID", "MOCK-429")
            body = json.dumps({"message": "API rate limit exceeded"}).encode()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if mode == "malformed_json":
            self._send(200, b"<html>502 Bad Gateway</html>", content_type="text/html")
            return
        if mode == "outage_502_then_ok":
            if STATE["calls"] == 1:
                self._send(502, b"Bad Gateway", content_type="text/plain")
                return
            mode = "success_v2"

        if path.endswith("/commits/main"):
            commit_sha = "1111111111111111111111111111111111111111" if mode == "success_v1" else "2222222222222222222222222222222222222222"
            tree_sha = "tree1" if mode == "success_v1" else "tree2"
            self._send(200, json.dumps({"sha": commit_sha, "commit": {"tree": {"sha": tree_sha}}}).encode())
            return
        if "/git/trees/" in path:
            doc_sha = "docblob1" if mode == "success_v1" else "docblob2"
            self._send(
                200,
                json.dumps(
                    {
                        "tree": [
                            {"type": "blob", "mode": "100644", "path": "README.md", "size": len(DOC_V1 if mode == "success_v1" else DOC_V2), "sha": doc_sha},
                            {"type": "blob", "mode": "100644", "path": "assets/logo.png", "size": len(PNG_BYTES), "sha": PNG_BLOB_SHA},
                        ]
                    }
                ).encode(),
            )
            return
        if path.endswith(f"/git/blobs/{PNG_BLOB_SHA}"):
            if self.headers.get("Accept") == "application/vnd.github.raw+json":
                self._send(200, PNG_BYTES, content_type="application/octet-stream")
            else:
                self._send(200, json.dumps({"encoding": "base64", "content": base64.b64encode(PNG_BYTES).decode()}).encode())
            return
        if "/git/blobs/docblob" in path:
            raw = DOC_V1 if path.endswith("docblob1") else DOC_V2
            self._send(200, json.dumps({"encoding": "base64", "content": base64.b64encode(raw).decode()}).encode())
            return
        self._send(404, json.dumps({"message": "Not Found"}).encode())


def main():
    gh_server = ThreadingHTTPServer(("127.0.0.1", 0), MockGitHubHandler)
    gh_port = gh_server.server_address[1]
    threading.Thread(target=gh_server.serve_forever, daemon=True).start()

    real_client = httpx.Client

    class LocalRedirectTransport(httpx.HTTPTransport):
        def handle_request(self, request):
            rewritten = httpx.Request(
                method=request.method,
                url=request.url.copy_with(scheme="http", host="127.0.0.1", port=gh_port),
                headers=request.headers,
                content=request.content,
            )
            return super().handle_request(rewritten)

    transport = LocalRedirectTransport()
    project_git.REQUEST_RETRY_DELAYS = (0.05, 0.05)
    project_sync.RETRY_DELAYS = (0.2, 0.2)
    project_git.httpx.Client = lambda **kw: real_client(transport=transport, **kw)

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def enable_fk(conn, _):
        conn.execute("PRAGMA foreign_keys=ON")

    Project.metadata.create_all(engine, tables=[Project.__table__, GitSyncJob.__table__, GitCatalog.__table__])
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    project_sync.SessionLocal = sessions

    rows = {}
    lock = threading.Lock()

    def add_mem(text, *, agent_id, metadata=None, infer=False):
        with lock:
            mid = str(uuid4())
            rows[mid] = SimpleNamespace(id=mid, payload={"data": text, "agent_id": agent_id, **(metadata or {})})
            return {"results": [{"id": mid, "memory": text}]}

    def update_mem(memory_id, *, text, metadata=None):
        with lock:
            rows[memory_id].payload.update(data=text, **(metadata or {}))

    def delete_mem(memory_id):
        with lock:
            rows.pop(memory_id, None)

    def get_mem(memory_id):
        with lock:
            row = rows.get(memory_id)
            if not row:
                return None
            return {"id": row.id, "memory": row.payload["data"], "agent_id": row.payload.get("agent_id"), "metadata": {k: v for k, v in row.payload.items() if k not in {"data", "agent_id"}}}

    def list_sources(*, filters, top_k=None):
        with lock:
            matched = [r for r in rows.values() if r.payload.get("agent_id") == filters.get("agent_id") and "git_source" in r.payload]
            return [matched]

    memory = SimpleNamespace(
        add=add_mem,
        update=update_mem,
        delete=delete_mem,
        get=get_mem,
        vector_store=SimpleNamespace(list=list_sources, update=lambda mid, payload: rows[mid].__setattr__("payload", payload)),
    )

    projects.get_memory_instance = lambda: memory
    project_sync.get_memory_instance = lambda: memory

    def fake_vectors(project_id, projection, suffix=None, params=()):
        with lock:
            matched = [r for r in rows.values() if r.payload.get("agent_id") == f"project:{project_id}"]
            if "count(*)" in str(projection):
                return [(len(matched),)]
            return [(r.id, r.payload) for r in matched]

    projects.project_vectors = fake_vectors

    app = FastAPI()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.dependency_overrides[require_admin] = lambda: None

    def get_session():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = get_session
    app.include_router(projects.router)

    @app.get("/auth/setup-status")
    def setup_status():
        return {"needsSetup": False}

    @app.post("/auth/login")
    def login():
        return {"access_token": "e2e-access", "refresh_token": "e2e-refresh"}

    @app.post("/auth/refresh")
    def refresh():
        return {"access_token": "e2e-access", "refresh_token": "e2e-refresh"}

    @app.get("/auth/me")
    def me():
        return {"id": "1", "name": "Admin", "email": "admin@example.com", "role": "admin", "created_at": "2026-01-01T00:00:00Z"}

    class ModeBody(BaseModel):
        mode: str

    @app.post("/_test/mode")
    def set_mode(body: ModeBody):
        STATE["mode"] = body.mode
        STATE["calls"] = 0
        return {"mode": STATE["mode"]}

    stop = threading.Event()

    def worker():
        while not stop.is_set():
            with sessions.begin() as db:
                job = db.query(GitSyncJob).filter(GitSyncJob.status.in_(("queued", "retrying"))).order_by(GitSyncJob.created_at).first()
                if job and job.available_at.replace(tzinfo=None) <= project_sync.now().replace(tzinfo=None):
                    job.status = "running"
                    job.phase = "discovering"
                    job.attempts += 1
                    job.error = None
                    job_id = job.id
                    job_copy = SimpleNamespace(
                        id=job.id, project_id=job.project_id, inputs=job.inputs,
                        commit_sha=job.commit_sha, tree_sha=job.tree_sha,
                    )
                else:
                    job_copy = None
            if job_copy is None:
                stop.wait(0.2)
                continue
            try:
                project_sync.run_job(job_copy, lambda: None)
            except project_git.GitSyncError as err:
                project_sync.record_failure(
                    job_id, str(err), err.retryable,
                    error_code=err.code, retry_after=err.retry_after,
                    http_status=err.http_status, endpoint=err.endpoint,
                    github_request_id=err.github_request_id, content_type=err.content_type,
                    exception_type=type(err).__name__,
                )
            except Exception as err:
                project_sync.record_failure(job_id, "Mem0 or GitHub did not finish indexing.", True, exception_type=type(err).__name__)

    threading.Thread(target=worker, daemon=True).start()
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), log_level="warning")


if __name__ == "__main__":
    main()
