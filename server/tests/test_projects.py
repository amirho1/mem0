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

    def test_asset_download_logs_sanitized_failure(self):
        path = self.create_repo()
        asset = {
            "name": "Logo.png",
            "path": "assets/Logo.png",
            "mime_type": "image/png",
            "type": "image",
            "size": 16,
            "repository": "owner/repo",
            "commit": "commit-sha",
            "blob": "b" * 40,
        }
        with self.sessions.begin() as db:
            db.add(GitCatalog(project_id="alpha", assets=[asset], skipped=[]))
        real_client = httpx.Client

        def upstream(_request):
            return httpx.Response(
                401,
                json={"message": f"Bad credentials {TEST_PAT}"},
                headers={"x-github-request-id": "REQ-ASSET-401", "content-type": "application/json"},
            )

        with (
            patch.object(
                project_git.httpx,
                "Client",
                side_effect=lambda **kw: real_client(transport=httpx.MockTransport(upstream), **kw),
            ),
            self.assertLogs("project_git", level="WARNING") as logs,
        ):
            response = self.client.get(f"{path}/assets/{hashlib.sha256(b'assets/Logo.png').hexdigest()}")
        self.assertEqual(response.status_code, 502)
        joined = "\n".join(logs.output)
        self.assertNotIn(TEST_PAT, joined)
        self.assertIn("REQ-ASSET-401", joined)
        self.assertIn("auth_failed", joined)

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
        for status, expected_code, expected_pattern in (
            (401, "auth_failed", "authentication failed"),
            (403, "insufficient_permissions", "denied permission"),
            (404, "missing_repository", "could not find this repository"),
            (422, "missing_branch", "configured branch or ref"),
            (429, "rate_limited", "rate limit"),
            (503, "github_outage", "temporarily unavailable"),
        ):
            with self.subTest(status=status):
                with self.assertRaisesRegex(project_git.GitSyncError, expected_pattern) as raised:
                    project_git.check_response(
                        httpx.Response(
                            status,
                            json={"message": f"Bearer {TEST_PAT}"},
                            headers={"x-github-request-id": "REQ-1", "content-type": "application/json"},
                        ),
                        endpoint="/repos/owner/repo/commits/main",
                    )
                self.assertEqual(raised.exception.code, expected_code)
                self.assertNotIn(TEST_PAT, str(raised.exception))

    def test_empty_repository_and_409_conflict_handling(self):
        with self.assertRaisesRegex(project_git.GitSyncError, "empty and has no commits yet") as empty_err:
            project_git.check_response(
                httpx.Response(
                    409,
                    json={"message": "Git Repository is empty.", "status": "409"},
                    headers={"x-github-request-id": "REQ-EMPTY", "content-type": "application/json; charset=utf-8"},
                ),
                endpoint="/repos/amirho1/moftkhar-remotion/commits/main",
            )
        self.assertEqual(empty_err.exception.code, "empty_repository")
        self.assertFalse(empty_err.exception.retryable)
        self.assertEqual(empty_err.exception.http_status, 409)
        self.assertEqual(empty_err.exception.github_request_id, "REQ-EMPTY")

        with self.assertRaisesRegex(project_git.GitSyncError, "repository conflict") as conflict_err:
            project_git.check_response(
                httpx.Response(409, json={"message": "Merge conflict"}),
                endpoint="/repos/owner/repo/commits/main",
            )
        self.assertEqual(conflict_err.exception.code, "github_conflict")
        self.assertFalse(conflict_err.exception.retryable)

    def test_rate_limit_classification_and_retry_after(self):
        with self.assertRaises(project_git.GitSyncError) as secondary:
            project_git.check_response(
                httpx.Response(
                    403,
                    json={"message": "You have exceeded a secondary rate limit."},
                    headers={"retry-after": "15"},
                ),
                endpoint="/repos/owner/repo/commits/main",
            )
        self.assertEqual(secondary.exception.code, "rate_limited")
        self.assertTrue(secondary.exception.retryable)
        self.assertEqual(secondary.exception.retry_after, 15)

        with self.assertRaises(project_git.GitSyncError) as primary:
            project_git.check_response(
                httpx.Response(
                    403,
                    json={"message": "API rate limit exceeded"},
                    headers={"x-ratelimit-remaining": "0"},
                ),
                endpoint="/repos/owner/repo/commits/main",
            )
        self.assertEqual(primary.exception.code, "rate_limited")
        self.assertTrue(primary.exception.retryable)

    def test_retries_and_recovery_for_transient_errors(self):
        real_client = httpx.Client
        for label, responses in (
            (
                "503_then_200",
                [
                    httpx.Response(503, json={"message": "down"}, headers={"x-github-request-id": "REQ-503"}),
                    httpx.Response(200, json={"sha": "c1", "commit": {"tree": {"sha": "t1"}}}),
                ],
            ),
            (
                "malformed_json_then_200",
                [
                    httpx.Response(200, text="<html>Bad Gateway</html>", headers={"content-type": "text/html"}),
                    httpx.Response(200, json={"sha": "c1", "commit": {"tree": {"sha": "t1"}}}),
                ],
            ),
            (
                "short_429_then_200",
                [
                    httpx.Response(429, json={"message": "slow down"}, headers={"retry-after": "1"}),
                    httpx.Response(200, json={"sha": "c1", "commit": {"tree": {"sha": "t1"}}}),
                ],
            ),
        ):
            with self.subTest(case=label):
                calls = {"count": 0}
                sleeps = []

                def handler(_request):
                    idx = calls["count"]
                    calls["count"] += 1
                    return responses[idx]

                with (
                    patch.object(project_git, "REQUEST_RETRY_DELAYS", (0.1, 0.2)),
                    patch.object(project_git.time, "sleep", side_effect=sleeps.append),
                    patch.object(
                        project_git.httpx,
                        "Client",
                        side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
                    ),
                    project_git.github_client("owner/repo", branch="main", job_id="job-1") as client,
                ):
                    sha, tree = project_git.resolve_ref(client, "main")
                self.assertEqual((sha, tree), ("c1", "t1"))
                self.assertEqual(calls["count"], 2)
                self.assertEqual(len(sleeps), 1)

    def test_network_timeout_and_malformed_json_exhaustion_and_structured_logs(self):
        real_client = httpx.Client

        def timeout_handler(request):
            raise httpx.ReadTimeout("timed out", request=request)

        with (
            patch.object(project_git, "REQUEST_RETRY_DELAYS", (0, 0)),
            patch.object(
                project_git.httpx,
                "Client",
                side_effect=lambda **kw: real_client(transport=httpx.MockTransport(timeout_handler), **kw),
            ),
            self.assertLogs("project_git", level="WARNING") as logs,
            project_git.github_client("owner/repo", branch="main", job_id="job-timeout") as client,
        ):
            with self.assertRaisesRegex(project_git.GitSyncError, "Timed out") as raised:
                project_git.resolve_ref(client, "main")
        self.assertTrue(raised.exception.retryable)
        self.assertEqual(raised.exception.code, "network_timeout")
        last_payload = json.loads(logs.output[-1].split("git_sync_event ", 1)[1])
        self.assertEqual(last_payload["repository"], "owner/repo")
        self.assertEqual(last_payload["branch"], "main")
        self.assertEqual(last_payload["job_id"], "job-timeout")
        self.assertEqual(last_payload["endpoint"], "/repos/owner/repo/commits/main")
        self.assertEqual(last_payload["exception_type"], "ReadTimeout")
        self.assertEqual(last_payload["retry_status"], "request_retries_exhausted")

        def bad_json_handler(_request):
            return httpx.Response(
                200,
                text="{not-json",
                headers={"content-type": "text/html", "x-github-request-id": "REQ-HTML"},
            )

        with (
            patch.object(project_git, "REQUEST_RETRY_DELAYS", (0, 0)),
            patch.object(
                project_git.httpx,
                "Client",
                side_effect=lambda **kw: real_client(transport=httpx.MockTransport(bad_json_handler), **kw),
            ),
            self.assertLogs("project_git", level="WARNING") as json_logs,
            project_git.github_client("owner/repo", branch="main", job_id="job-json") as client,
        ):
            with self.assertRaisesRegex(project_git.GitSyncError, "malformed JSON") as json_err:
                project_git.resolve_ref(client, "main")
        self.assertEqual(json_err.exception.code, "invalid_json")
        payload = json.loads(json_logs.output[-1].split("git_sync_event ", 1)[1])
        self.assertEqual(payload["http_status"], 200)
        self.assertEqual(payload["github_request_id"], "REQ-HTML")
        self.assertEqual(payload["content_type"], "text/html")

    def test_large_retry_after_defers_to_job_retry_without_sleeping(self):
        real_client = httpx.Client
        calls = {"count": 0}

        def handler(_request):
            calls["count"] += 1
            return httpx.Response(429, json={"message": "rate limit"}, headers={"retry-after": "60"})

        with (
            patch.object(project_git.time, "sleep") as sleep_mock,
            patch.object(
                project_git.httpx,
                "Client",
                side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
            ),
            project_git.github_client("owner/repo", branch="main", job_id="job-rl") as client,
        ):
            with self.assertRaises(project_git.GitSyncError) as raised:
                project_git.resolve_ref(client, "main")
        self.assertEqual(calls["count"], 1)
        sleep_mock.assert_not_called()
        self.assertEqual(raised.exception.retry_after, 60)

    def test_public_repo_sync_and_missing_object_detection(self):
        real_client = httpx.Client
        seen_headers = []

        def handler(request):
            seen_headers.append(dict(request.headers))
            route = request.url.path.removeprefix("/repos/public/repo/")
            if route == "commits/main":
                return httpx.Response(200, json={"sha": "c1", "commit": {"tree": {"sha": "t1"}}})
            if route == "git/trees/t1":
                return httpx.Response(200, json={"tree": [
                    {"type": "blob", "mode": "100644", "path": "README.md", "size": 5, "sha": "b1"},
                    {"type": "blob", "mode": "100644", "path": "logo.png", "size": 100, "sha": "img1"},
                ]})
            if route == "git/blobs/b1":
                return httpx.Response(200, json={"encoding": "base64", "content": base64.b64encode(b"Hello").decode()})
            return httpx.Response(404, json={"message": "Not Found"})

        with patch.dict(os.environ, {}, clear=False), patch.object(
            project_git.httpx,
            "Client",
            side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
        ):
            os.environ.pop("MEM0_GITHUB_TOKENS_FILE", None)
            with project_git.github_client("public/repo", branch="main", job_id="job-pub") as client:
                commit, tree = project_git.resolve_ref(client, "main")
                snapshot = project_git.read_snapshot(
                    client, "public/repo", commit, tree, ["."], {}, project_git.GitLimits(), lambda *_: None
                )
        self.assertTrue(all("authorization" not in h for h in seen_headers))
        self.assertEqual(snapshot.knowledge, {"README.md": ("b1", ["Hello"])})
        self.assertEqual(snapshot.assets[0]["path"], "logo.png")

        with self.assertRaises(project_git.GitSyncError) as tree_404:
            project_git.check_response(httpx.Response(404), endpoint="/repos/public/repo/git/trees/missing")
        self.assertEqual(tree_404.exception.code, "missing_git_object")

    def test_worker_stopping_aborts_backoff_sleep(self):
        real_client = httpx.Client

        def outage(_request):
            return httpx.Response(503, json={"message": "unavailable"})

        def stop_guard():
            raise project_sync.WorkerStopping

        with (
            patch.object(project_git, "REQUEST_RETRY_DELAYS", (0.1, 0.2)),
            patch.object(
                project_git.httpx,
                "Client",
                side_effect=lambda **kw: real_client(transport=httpx.MockTransport(outage), **kw),
            ),
            project_git.github_client("owner/repo", branch="main", job_id="job-stop", guard=stop_guard) as client,
        ):
            with self.assertRaises(project_sync.WorkerStopping):
                project_git.resolve_ref(client, "main")


class FailedSyncPreservationTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        Project.metadata.create_all(engine, tables=TABLES)
        self.sessions = sessionmaker(bind=engine, expire_on_commit=False)
        self.enterContext(patch.object(project_sync, "SessionLocal", self.sessions))
        app = FastAPI()
        app.include_router(projects.router)
        app.dependency_overrides[require_admin] = lambda: None
        app.dependency_overrides[get_db] = lambda: (yield from self._db())
        self.client = TestClient(app)

    def _db(self):
        with self.sessions() as db:
            yield db

    def test_failed_sync_preserves_existing_memories_and_assets(self):
        with patch.object(projects, "project_vectors", return_value=[(0,)]):
            self.client.post("/projects", json={
                "id": "alpha", "name": "Alpha", "repository": "owner/repo", "branch": "main", "paths": ["."],
            })
        rows = {}
        memory = SimpleNamespace()
        memory.add = lambda text, *, agent_id, metadata, infer: (
            rows.__setitem__(str(uuid4()), SimpleNamespace(id="m1", payload={"data": text, **metadata}))
            or {"results": [{"id": "m1"}]}
        )
        memory.delete = lambda memory_id: rows.pop(memory_id)
        memory.vector_store = SimpleNamespace(
            list=lambda **_: [list(rows.values())],
            update=lambda mid, payload: setattr(rows[mid], "payload", payload),
        )

        # First sync succeeds and populates 1 memory + 1 asset.
        real_client = httpx.Client
        mode = {"step": "ok"}

        def upstream(request):
            route = request.url.path.removeprefix("/repos/owner/repo/")
            if mode["step"] == "empty":
                return httpx.Response(
                    409,
                    json={"message": "Git Repository is empty.", "status": "409"},
                    headers={"x-github-request-id": "REQ-409", "content-type": "application/json"},
                )
            if mode["step"] == "outage":
                return httpx.Response(502, text="bad gateway", headers={"content-type": "text/plain"})
            if route == "commits/main":
                return httpx.Response(200, json={"sha": "c1", "commit": {"tree": {"sha": "t1"}}})
            if route == "git/trees/t1":
                return httpx.Response(200, json={"tree": [
                    {"type": "blob", "mode": "100644", "path": "README.md", "size": 5, "sha": "b1"},
                    {"type": "blob", "mode": "100644", "path": "brand.svg", "size": 20, "sha": "s1"},
                ]})
            return httpx.Response(200, json={"encoding": "base64", "content": base64.b64encode(b"Hello").decode()})

        with (
            patch.object(project_sync, "get_memory_instance", return_value=memory),
            patch.object(project_git, "REQUEST_RETRY_DELAYS", (0, 0)),
            patch.object(
                project_git.httpx,
                "Client",
                side_effect=lambda **kw: real_client(transport=httpx.MockTransport(upstream), **kw),
            ),
        ):
            self.client.post("/projects/alpha/sync")
            job1 = project_sync.claim_job()
            project_sync.run_job(job1, lambda: None)
            self.assertEqual(len(rows), 1)
            self.assertEqual(self.client.get("/projects/alpha/assets").json()["assets"][0]["path"], "brand.svg")

            # Subsequent empty-repo 409 sync fails without retrying and preserves memories & assets.
            mode["step"] = "empty"
            self.client.post("/projects/alpha/sync")
            job2 = project_sync.claim_job()
            with self.assertRaises(project_git.GitSyncError) as empty_err:
                project_sync.run_job(job2, lambda: None)
            project_sync.record_failure(
                job2.id,
                str(empty_err.exception),
                empty_err.exception.retryable,
                error_code=empty_err.exception.code,
                http_status=empty_err.exception.http_status,
                endpoint=empty_err.exception.endpoint,
                github_request_id=empty_err.exception.github_request_id,
                content_type=empty_err.exception.content_type,
                exception_type=type(empty_err.exception).__name__,
            )
            latest = self.client.get("/projects/alpha/sync").json()
            self.assertEqual(latest["status"], "failed")
            self.assertEqual(latest["result"]["code"], "empty_repository")
            self.assertIn("empty", latest["error"].lower())
            self.assertEqual(len(rows), 1)
            self.assertEqual(self.client.get("/projects/alpha/assets").json()["assets"][0]["path"], "brand.svg")

            # Transient 502 schedules a retry, then recovers when GitHub comes back.
            mode["step"] = "outage"
            self.client.post("/projects/alpha/sync")
            job3 = project_sync.claim_job()
            with self.assertRaises(project_git.GitSyncError) as outage_err:
                project_sync.run_job(job3, lambda: None)
            project_sync.record_failure(
                job3.id,
                str(outage_err.exception),
                outage_err.exception.retryable,
                error_code=outage_err.exception.code,
            )
            retrying = self.client.get(f"/projects/alpha/sync/{job3.id}").json()
            self.assertEqual(retrying["status"], "retrying")
            project_sync.checkpoint(job3.id, available_at=project_sync.now() - timedelta(seconds=1))
            mode["step"] = "ok"
            project_sync.run_job(project_sync.claim_job(), lambda: None)
            succeeded = self.client.get(f"/projects/alpha/sync/{job3.id}").json()
            self.assertEqual(succeeded["status"], "succeeded")
            self.assertEqual(len(rows), 1)


if __name__ == "__main__":
    unittest.main()
