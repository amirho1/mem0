import base64
import hashlib
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import project_git
import project_sync
from auth import require_admin
from db import get_db
from fastapi import FastAPI
from fastapi.testclient import TestClient
from project_schema import GitCatalog, GitSyncJob, Project
from routers import projects
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

POSTGRES_TEST_URL = os.environ.get("MEM0_TEST_POSTGRES_URL")
TABLES = [Project.__table__, GitSyncJob.__table__, GitCatalog.__table__]
TEST_PAT = "github_pat_" + "a" * 32


class ProjectsTest(unittest.TestCase):
    def setUp(self):
        if POSTGRES_TEST_URL:
            schema = f"project_test_{uuid4().hex}"
            root_engine = create_engine(POSTGRES_TEST_URL)
            with root_engine.begin() as connection:
                connection.exec_driver_sql(f"CREATE SCHEMA {schema}")

            def clean_schema():
                with root_engine.begin() as connection:
                    connection.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
                root_engine.dispose()

            self.addCleanup(clean_schema)
            engine = create_engine(POSTGRES_TEST_URL, connect_args={"options": f"-csearch_path={schema}"})
        else:
            engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

            @event.listens_for(engine, "connect")
            def enable_foreign_keys(connection, _):
                connection.execute("PRAGMA foreign_keys=ON")

        self.addCleanup(engine.dispose)
        Project.metadata.create_all(engine, tables=TABLES)
        self.sessions = sessionmaker(bind=engine, expire_on_commit=False)
        self.enterContext(patch.object(project_sync, "SessionLocal", self.sessions))
        app = FastAPI()
        app.include_router(projects.router)
        app.dependency_overrides[require_admin] = lambda: None

        def session():
            with Session(engine) as db:
                yield db

        app.dependency_overrides[get_db] = session
        self.client = TestClient(app)
        self.app = app

    @patch.object(projects, "project_vectors", return_value=[(0,)])
    def test_project_round_trip(self, _vectors):
        created = self.client.post("/projects", json={"name": "Field notes", "description": "Notes"})
        self.assertEqual(created.status_code, 201)
        project_id = created.json()["id"]
        path = f"/projects/{project_id}"
        updated = self.client.put(path, json={"name": "Research", "instructions": "# Cite the source\n\n- Keep dates"})
        self.assertEqual(updated.status_code, 200)
        reloaded = self.client.get(path).json()
        self.assertEqual(reloaded["id"], project_id)
        self.assertEqual(reloaded["name"], "Research")
        self.assertEqual(reloaded["instructions"], "# Cite the source\n\n- Keep dates")
        self.assertEqual(self.client.get("/projects").json(), [reloaded])
        self.assertEqual(self.client.post("/projects", json={"id": project_id, "name": "Duplicate"}).status_code, 409)
        self.assertEqual(self.client.delete(path).status_code, 204)
        self.assertEqual(self.client.get(path).status_code, 404)

    @patch.object(projects, "project_vectors", return_value=[(0,)])
    @patch.object(projects, "get_memory_instance")
    def test_memory_mutations_are_scoped(self, memory, _vectors):
        for project_id in ("alpha", "beta"):
            self.client.post("/projects", json={"id": project_id, "name": project_id})
        memory_id = str(uuid4())
        path = f"/projects/alpha/memories/{memory_id}"
        memory.return_value.get.return_value = {"user_id": "alpha-team~owner~assistant", "memory": "other project"}
        self.assertEqual(self.client.put(path, json={"text": "replacement"}).status_code, 404)
        self.assertEqual(self.client.delete(path).status_code, 404)
        memory.return_value.update.assert_not_called()
        memory.return_value.delete.assert_not_called()

        memory.return_value.get.return_value = {"user_id": "alpha~owner~assistant", "memory": "legacy scope"}
        self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(self.client.put(path, json={"text": "replacement"}).status_code, 200)

        memory.return_value.get.return_value = {
            "agent_id": "project:alpha",
            "metadata": {"git_source": {"path": "README.md"}},
        }
        self.assertEqual(self.client.delete(path).status_code, 409)
        memory.return_value.delete.assert_not_called()

    def create_repo(self, project_id="alpha", paths=None):
        with patch.object(projects, "project_vectors", return_value=[(0,)]):
            response = self.client.post("/projects", json={
                "id": project_id, "name": project_id, "repository": "owner/repo",
                "branch": "main", "paths": paths if paths is not None else ["."],
            })
        self.assertEqual(response.status_code, 201)
        return f"/projects/{project_id}"

    def test_job_lifecycle_and_retry_budget(self):
        path = self.create_repo()
        with patch.dict(os.environ, {"MEM0_GIT_MAX_FILES": "500"}):
            queued = self.client.post(f"{path}/sync")
        self.assertEqual(queued.status_code, 202)
        job_id = queued.json()["job_id"]
        self.assertEqual(queued.headers["location"], f"{path}/sync/{job_id}")
        self.assertEqual(self.client.post(f"{path}/sync").json()["job_id"], job_id)
        self.assertEqual(self.client.delete(path).status_code, 409)
        self.assertEqual(self.client.put(path, json={
            "name": "alpha", "repository": "owner/repo", "branch": "main", "paths": ["docs"],
        }).status_code, 409)
        self.assertEqual(self.client.get(f"{self.create_repo('beta')}/sync/{job_id}").status_code, 404)
        first = project_sync.claim_job()
        self.assertEqual(first.inputs["limits"]["max_files"], 500)
        project_sync.checkpoint(first.id, commit_sha="fixed", tree_sha="fixed-tree")
        restarted = project_sync.claim_job()
        self.assertEqual((restarted.id, restarted.attempts, restarted.commit_sha), (first.id, 2, "fixed"))
        project_sync.record_failure(first.id, "Temporary error", True)
        retry = self.client.get(f"{path}/sync/{job_id}").json()
        self.assertEqual(retry["status"], "retrying")
        self.assertIsNotNone(retry["retry_at"])
        self.assertIsNone(project_sync.claim_job())
        project_sync.checkpoint(first.id, available_at=project_sync.now() - timedelta(seconds=1))
        self.assertEqual(project_sync.claim_job().attempts, 3)
        project_sync.record_failure(first.id, "Temporary error", True)
        result = self.client.get(f"{path}/sync").json()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["commit"], "fixed")
        self.assertIsNone(project_sync.claim_job())

    @unittest.skipUnless(POSTGRES_TEST_URL, "requires PostgreSQL")
    def test_parallel_enqueues_share_one_job(self):
        path = self.create_repo()
        with ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(lambda _: self.client.post(f"{path}/sync"), range(12)))
        self.assertTrue(all(response.status_code == 202 for response in responses))
        self.assertEqual(len({response.json()["job_id"] for response in responses}), 1)

    def test_asset_download_uses_catalog_and_admin_auth(self):
        path = self.create_repo()
        other = self.create_repo("beta")
        data = b"wOF2" + b"\x00" * (20 * 1024 * 1024 - 4)
        blob = hashlib.sha1(f"blob {len(data)}\x00".encode() + data).hexdigest()
        asset = {
            "name": "Font.woff2", "path": "assets/Font.woff2", "mime_type": "font/woff2",
            "type": "font", "size": len(data), "repository": "owner/repo", "commit": "commit-sha", "blob": blob,
        }
        with self.sessions.begin() as db:
            db.add(GitCatalog(project_id="alpha", assets=[asset], skipped=[]))
        listed = self.client.get(f"{path}/assets").json()["assets"][0]
        with patch.object(projects, "open_asset") as open_asset:
            self.assertEqual(self.client.get(f"{other}/assets/{listed['id']}").status_code, 404)
            open_asset.assert_not_called()
        real_client = httpx.Client
        requests = []

        def upstream(request):
            requests.append(request)
            return httpx.Response(200, content=data)

        with patch.dict(os.environ, {"MEM0_GIT_MAX_ASSET_BYTES": str(len(data))}), patch.object(
            project_git.httpx, "Client",
            side_effect=lambda **kw: real_client(transport=httpx.MockTransport(upstream), **kw),
        ):
            response = self.client.get(f"{path}/assets/{listed['id']}?preview=true")
        self.assertEqual(response.content, data)
        self.assertEqual(response.headers["content-type"], "font/woff2")
        self.assertTrue(response.headers["content-disposition"].startswith("attachment;"))
        self.assertEqual(requests[0].url.path, f"/repos/owner/repo/git/blobs/{blob}")
        self.app.dependency_overrides.pop(require_admin)
        self.assertIn(self.client.get(f"{path}/assets").status_code, (401, 403))

    def test_sync_reuses_vectors_and_publishes_only_after_indexing(self):
        path = self.create_repo()
        rows = {}
        attempts = 0

        def add(text, *, agent_id, metadata, infer):
            self.assertEqual(agent_id, "project:alpha")
            self.assertFalse(infer)
            memory_id = str(uuid4())
            rows[memory_id] = SimpleNamespace(id=memory_id, payload={"data": text, **metadata})
            return {"results": [{"id": memory_id}]}

        def update(memory_id, *, text, metadata):
            rows[memory_id].payload.update(data=text, **metadata)

        def metadata_update(memory_id, payload):
            rows[memory_id].payload = payload

        def snapshot(_client, _repo, commit, _tree, _paths, _existing, _limits, progress):
            progress(2, 2)
            if commit == "first":
                return project_git.Snapshot(
                    {"change.md": ("blob1", ["original"]), "delete.md": ("blob2", ["remove"])},
                    [{"path": "old.woff2"}], [], 2,
                )
            return project_git.Snapshot(
                {"change.md": ("blob3", ["updated", "new chunk"])}, [{"path": "new.woff2"}], [], 2,
            )

        with (
            patch.object(project_sync, "get_memory_instance") as get_memory,
            patch.object(project_sync, "github_client"),
            patch.object(project_sync, "resolve_ref", side_effect=[("first", "tree-a"), ("second", "tree-b")]) as ref,
            patch.object(project_sync, "read_snapshot", side_effect=snapshot),
        ):
            memory = get_memory.return_value
            memory.add.side_effect = add
            memory.update.side_effect = update
            memory.delete.side_effect = rows.pop
            memory.vector_store.update.side_effect = metadata_update
            manual = SimpleNamespace(id="manual", payload={"data": "manual"})

            def list_sources(*, filters, top_k):
                self.assertEqual(filters, {"agent_id": "project:alpha", "git_source": "*"})
                self.assertIsNone(top_k)
                return [[row for row in rows.values() if "git_source" in row.payload]]

            memory.vector_store.list.side_effect = list_sources
            rows[manual.id] = manual
            self.client.post(f"{path}/sync")
            project_sync.run_job(project_sync.claim_job(), lambda: None)
            original_id = next(row.id for row in rows.values() if row.payload["data"] == "original")

            self.client.post(f"{path}/sync")

            def interrupted_add(*args, **kwargs):
                nonlocal attempts
                attempts += 1
                add(*args, **kwargs)
                raise RuntimeError("interrupted after writing the vector")

            memory.add.side_effect = interrupted_add
            with self.assertRaises(RuntimeError):
                project_sync.run_job(project_sync.claim_job(), lambda: None)
            self.assertEqual(attempts, 1)
            self.assertIn("remove", [row.payload["data"] for row in rows.values()])
            self.assertEqual(self.client.get(f"{path}/assets").json()["assets"][0]["path"], "old.woff2")

            memory.add.side_effect = add
            project_sync.run_job(project_sync.claim_job(), lambda: None)
            self.assertEqual(ref.call_count, 2)
            self.assertEqual(rows[original_id].payload["data"], "updated")
            self.assertEqual({row.payload["data"] for row in rows.values()}, {"updated", "new chunk", "manual"})
            self.assertEqual(memory.add.call_count, 3)
            self.assertEqual(memory.update.call_count, 1)
            self.assertEqual(self.client.get(f"{path}/assets").json()["assets"][0]["path"], "new.woff2")
            status = self.client.get(f"{path}/sync").json()["result"]
            self.assertEqual((status["files"], status["assets"], status["skipped"], status["discovered"]), (1, 1, 0, 2))


class GitHubTest(unittest.TestCase):
    def test_snapshot_uses_pinned_blobs_and_resolves_credentials(self):
        requests = []

        def upstream(request):
            requests.append(request)
            route = request.url.path.removeprefix("/repos/owner/repo/")
            if route == "commits/feature/docs":
                return httpx.Response(200, json={"sha": "commit", "commit": {"tree": {"sha": "tree"}}})
            if route == "git/trees/tree":
                self.assertEqual(request.url.params.get("recursive"), "1")
                return httpx.Response(200, json={"tree": [
                    {"type": "blob", "mode": "100644", "path": "docs/nested/guide.md", "size": 6, "sha": "guide"},
                    {"type": "blob", "mode": "100644", "path": "docs/.env.json", "size": 6, "sha": "env"},
                    {"type": "blob", "mode": "120000", "path": "docs/link.md", "size": 6, "sha": "link"},
                    {"type": "blob", "mode": "100644", "path": "docs/secret.json", "size": 6, "sha": "name"},
                    {"type": "blob", "mode": "100644", "path": "docs/settings.json", "size": 55, "sha": "secret"},
                    {"type": "blob", "mode": "100644", "path": "docs/guide.bin", "size": 55, "sha": "unsupported"},
                    {"type": "blob", "mode": "100644", "path": "assets/font.woff2", "size": 110820, "sha": "font"},
                ]})
            route_text = {"git/blobs/guide": b"Guide", "git/blobs/secret": TEST_PAT.encode()}[route]
            return httpx.Response(200, json={"encoding": "base64", "content": base64.b64encode(route_text).decode()})

        real_client = httpx.Client
        with TemporaryDirectory() as temporary, patch.dict(os.environ), patch.object(
            project_git.httpx, "Client",
            side_effect=lambda **kw: real_client(transport=httpx.MockTransport(upstream), **kw),
        ):
            token_file = Path(temporary) / "tokens.json"
            os.environ["MEM0_GITHUB_TOKENS_FILE"] = str(token_file)
            for tokens, expected in (({"*": TEST_PAT}, TEST_PAT),
                                     ({"*": TEST_PAT, "Owner/Repo": "override"}, "override"),
                                     ({"other/repo": TEST_PAT}, None)):
                token_file.write_text(json.dumps(tokens), encoding="utf-8")
                with project_git.github_client("owner/repo") as client:
                    commit, tree = project_git.resolve_ref(client, "feature/docs")
                    for paths in (["."], ["docs", "assets/font.woff2"]):
                        snapshot = project_git.read_snapshot(
                            client, "owner/repo", commit, tree, paths, {}, project_git.GitLimits(), lambda *_: None,
                        )
                        self.assertEqual(snapshot.knowledge, {"docs/nested/guide.md": ("guide", ["Guide"])})
                        self.assertEqual(snapshot.assets[0]["path"], "assets/font.woff2")
                        self.assertEqual(len(snapshot.skipped), 5)
                        self.assertIn("Contains a credential pattern", {item["reason"] for item in snapshot.skipped})
                self.assertTrue(all(r.headers.get("Authorization") == (f"Bearer {expected}" if expected else None)
                                    for r in requests))
                self.assertTrue(all(not r.url.path.endswith("/font") for r in requests))
                requests.clear()

    def test_invalid_credential_files_and_errors_are_sanitized(self):
        invalid = (None, b"[", b"\xff", b"[]", b'{"*": 123}', b'{"*": "bad\\ntoken"}')
        with TemporaryDirectory() as temporary, patch.object(project_git.httpx, "Client") as client:
            token_file = Path(temporary) / "tokens.json"
            with patch.dict(os.environ, {"MEM0_GITHUB_TOKENS_FILE": str(token_file)}):
                for content in invalid:
                    with self.subTest(content=content):
                        if content is not None:
                            token_file.write_bytes(content)
                        with self.assertRaisesRegex(project_git.GitSyncError, "could not read its GitHub credentials"):
                            with project_git.github_client("owner/repo"):
                                self.fail("GitHub client unexpectedly opened")
            client.assert_not_called()
        for status in (401, 403, 404, 429):
            with self.assertRaisesRegex(project_git.GitSyncError, "GitHub denied access") as raised:
                project_git.check_response(httpx.Response(status, json={"message": TEST_PAT}))
            self.assertNotIn(TEST_PAT, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
