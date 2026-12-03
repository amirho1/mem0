import base64
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import project_git
from auth import require_admin
from db import get_db
from fastapi import FastAPI
from fastapi.testclient import TestClient
from project_schema import Project
from routers import projects
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

TEST_PAT = "github_pat_" + "a" * 32


class ProjectsTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Project.__table__.create(engine)
        app = FastAPI()
        app.include_router(projects.router)
        app.dependency_overrides[require_admin] = lambda: None

        def session():
            with Session(engine) as db:
                yield db

        app.dependency_overrides[get_db] = session
        self.client = TestClient(app)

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

    @patch.object(projects, "project_vectors", return_value=[(0,)])
    @patch.object(projects, "get_memory_instance")
    def test_sync_reports_github_access_errors_without_leaking_credentials(self, get_memory, _vectors):
        get_memory.return_value.vector_store.list.return_value = [[]]
        created = self.client.post(
            "/projects",
            json={"id": "alpha", "name": "Alpha", "repository": "owner/repo", "branch": "main", "paths": ["."]},
        )
        self.assertEqual(created.status_code, 201)
        real_client = httpx.Client

        for status in (401, 403, 404, 429):
            with self.subTest(status=status):
                transport = httpx.MockTransport(lambda _: httpx.Response(status, json={"message": TEST_PAT}))
                with (
                    patch.dict(os.environ, {"MEM0_GITHUB_TOKENS_FILE": "/test/token.json"}),
                    patch.object(project_git.Path, "read_text", return_value=json.dumps({"*": TEST_PAT})),
                    patch.object(
                        project_git.httpx, "Client", side_effect=lambda **kw: real_client(transport=transport, **kw)
                    ),
                    self.assertNoLogs("routers.projects"),
                    self.assertLogs("httpx", level="INFO") as logs,
                ):
                    synced = self.client.post("/projects/alpha/sync")
                self.assertEqual(synced.status_code, 200)
                self.assertEqual(synced.json()["status"], "failed")
                self.assertIn("GitHub denied access", synced.json()["error"])
                self.assertNotIn(TEST_PAT, synced.text)
                self.assertNotIn(TEST_PAT, "\n".join(logs.output))
                self.assertNotIn(TEST_PAT, self.client.get("/projects/alpha").text)
        get_memory.return_value.add.assert_not_called()
        get_memory.return_value.update.assert_not_called()
        get_memory.return_value.delete.assert_not_called()


class GitSyncTest(unittest.TestCase):
    @patch.object(projects, "get_memory_instance")
    @patch.object(projects, "read_snapshot")
    def test_sync_reuses_ids_and_recovers_partial_writes(self, read, get_memory):
        rows = {}
        memory = get_memory.return_value
        store = memory.vector_store
        store.list.side_effect = lambda **_: [list(rows.values())]
        store.update.side_effect = lambda memory_id, payload: setattr(rows[memory_id], "payload", payload)

        def add(text, *, agent_id, metadata, infer):
            self.assertEqual(agent_id, "project:alpha")
            self.assertFalse(infer)
            memory_id = str(uuid4())
            rows[memory_id] = SimpleNamespace(id=memory_id, payload={"data": text, **metadata})

        def update(memory_id, *, text, metadata):
            rows[memory_id].payload.update(data=text, **metadata)

        memory.add.side_effect = add
        memory.update.side_effect = update
        memory.delete.side_effect = rows.pop
        project = Project(id="alpha", repository="owner/repo", branch="main", paths=["docs"])
        read.return_value = (
            "first",
            {"docs/change.md": ("blob1", ["original", "old chunk"]), "docs/delete.md": ("blob2", ["remove"])},
        )
        projects.sync_repository(project)
        original_id = next(iter(rows))
        projects.sync_repository(project)
        self.assertEqual(memory.add.call_count, 3)
        memory.update.assert_not_called()

        read.return_value = ("second", {"docs/change.md": ("blob3", ["updated"])})
        projects.sync_repository(project)
        self.assertEqual(list(rows), [original_id])
        self.assertEqual(rows[original_id].payload["data"], "updated")
        self.assertEqual(rows[original_id].payload["git_source"]["commit"], "second")
        self.assertEqual(memory.delete.call_count, 2)

        read.return_value = ("third", {"docs/change.md": ("blob4", ["latest", "new chunk"])})
        memory.add.side_effect = RuntimeError("interrupted")
        with self.assertRaises(RuntimeError):
            projects.sync_repository(project)
        self.assertEqual(list(rows), [original_id])
        memory.add.side_effect = add
        projects.sync_repository(project)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[original_id].payload["data"], "latest")

        read.side_effect = project_git.GitSyncError("unavailable")
        with self.assertRaises(project_git.GitSyncError):
            projects.sync_repository(project)
        self.assertEqual(len(rows), 2)

    def test_snapshot_uses_pinned_blobs_and_resolves_credentials(self):
        paths = {
            "commits/feature/docs": {"sha": "commit-sha", "commit": {"tree": {"sha": "tree-sha"}}},
            "git/trees/tree-sha": {
                "tree": [
                    {"type": "blob", "mode": "100644", "path": "docs/guide.md", "size": 6, "sha": "guide"},
                    {"type": "blob", "mode": "100644", "path": "docs/.env.json", "size": 6, "sha": "env"},
                    {"type": "blob", "mode": "120000", "path": "docs/link.md", "size": 6, "sha": "link"},
                    {"type": "blob", "mode": "100644", "path": "docs/settings.json", "size": 44, "sha": "secret"},
                ]
            },
            "git/blobs/guide": {"encoding": "base64", "content": base64.b64encode(b"Guide").decode()},
            "git/blobs/secret": {
                "encoding": "base64",
                "content": base64.b64encode(f"The example credential is {TEST_PAT}.".encode()).decode(),
            },
        }
        cases = (
            ("global first repo", {"*": TEST_PAT}, "owner/repo", TEST_PAT),
            ("global second repo", {"*": TEST_PAT}, "owner/other", TEST_PAT),
            ("legacy config", {"owner/repo": "specific-token"}, "OWNER/Repo", "specific-token"),
            (
                "case-insensitive override",
                {"*": TEST_PAT, "Owner/Repo": "specific-token"},
                "owner/repo",
                "specific-token",
            ),
            ("legacy unmatched", {"owner/other": "specific-token"}, "owner/repo", None),
            ("legacy empty entry", {"owner/repo": None}, "owner/repo", None),
            ("empty map", {}, "owner/repo", None),
            ("unconfigured", None, "owner/repo", None),
        )
        real_client = httpx.Client

        def request(req):
            self.assertEqual(req.url.host, "api.github.com")
            self.assertEqual(req.headers.get("Authorization"), f"Bearer {expected}" if expected else None)
            prefix = f"/repos/{repository}/"
            self.assertTrue(req.url.path.startswith(prefix))
            return httpx.Response(200, json=paths[req.url.path.removeprefix(prefix)])

        def client(**kwargs):
            return real_client(transport=httpx.MockTransport(request), **kwargs)

        with (
            TemporaryDirectory() as temporary,
            patch.dict(os.environ),
            patch.object(project_git.httpx, "Client", side_effect=client),
        ):
            token_file = Path(temporary) / "tokens.json"
            for label, credentials, repository, expected in cases:
                with self.subTest(label):
                    os.environ.pop("MEM0_GITHUB_TOKENS_FILE", None)
                    if credentials is not None:
                        token_file.write_text(json.dumps(credentials), encoding="utf-8")
                        os.environ["MEM0_GITHUB_TOKENS_FILE"] = str(token_file)
                    sha, files = project_git.read_snapshot(repository, "feature/docs", ["docs"], {}, monotonic() + 10)
                    self.assertEqual(sha, "commit-sha")
                    self.assertEqual(files, {"docs/guide.md": ("guide", ["Guide"])})

    def test_invalid_credential_files_fail_safely_before_contacting_github(self):
        invalid = (None, b"[", b"\xff", b"[]", b'{"*": 123}', b'{"*": "bad\\ntoken"}')
        with TemporaryDirectory() as temporary, patch.object(project_git.httpx, "Client") as client:
            token_file = Path(temporary) / "tokens.json"
            with patch.dict(os.environ, {"MEM0_GITHUB_TOKENS_FILE": str(token_file)}):
                for content in invalid:
                    with self.subTest(content=content):
                        if content is not None:
                            token_file.write_bytes(content)
                        with self.assertRaisesRegex(project_git.GitSyncError, "could not read its GitHub credentials"):
                            project_git.read_snapshot("owner/repo", "main", ["."], {}, monotonic() + 10)
            client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
