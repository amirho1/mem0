import hashlib
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient

with patch.dict(
    os.environ,
    {"MEM0_INTERNAL_API_KEY": "test-key", "MEM0_PUBLIC_HOST": "testserver", "MEM0_SCOPE_KEYS_FILE": "/unused"},
):
    import gateway


class ProjectCredentialTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        token_file = Path(temporary.name) / "tokens.json"
        project = "m0_" + "a" * 64
        namespace = "m0_" + "b" * 64
        scope = {"project": "personal", "user": "owner", "agent": "gpt"}
        token_file.write_text(
            json.dumps(
                {
                    hashlib.sha256(project.encode()).hexdigest(): {**scope, "project_read": True},
                    hashlib.sha256(namespace.encode()).hexdigest(): scope,
                }
            )
        )
        self.enterContext(patch.object(gateway, "KEYS_FILE", token_file))
        self.native = self.enterContext(patch.object(gateway, "native"))
        self.client = TestClient(gateway.app)
        self.project_headers = {"Authorization": f"Bearer {project}"}
        self.namespace_headers = {"Authorization": f"Bearer {namespace}"}

    def test_project_credential_reads_only_its_project_and_exposes_git_source(self):
        first, second = str(uuid4()), str(uuid4())
        source = {"repository": "owner/repo", "path": "notes.md", "commit": "abc"}
        self.native.side_effect = [
            {
                "results": [{"id": first, "memory": "First", "metadata": {"git_source": source, "internal": "hidden"}}],
                "has_more": True,
            },
            {"results": [{"id": second, "memory": "Second"}], "has_more": False},
            {"results": [{"id": first, "memory": "First"}]},
            HTTPException(404, "Memory not found"),
            {
                "id": "personal",
                "name": "Personal",
                "description": "",
                "instructions": "Project instructions",
                "memory_count": 2,
                "repository": "owner/repo",
                "paths": ["private"],
            },
        ]
        listed = self.client.get("/api/v1/memories?limit=2", headers=self.project_headers)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual([row["id"] for row in listed.json()["results"]], [first, second])
        self.assertEqual(listed.json()["results"][0]["metadata"], {"git_source": source})
        self.assertEqual(self.native.call_args_list[1].kwargs["params"], {"offset": 1})
        searched = self.client.post("/api/v1/search", headers=self.project_headers, json={"query": "Find first"})
        self.assertEqual(searched.json()["results"][0]["id"], first)
        other = self.client.get(f"/api/v1/memories/{uuid4()}", headers=self.project_headers)
        self.assertEqual(other.status_code, 404)
        details = self.client.get("/api/v1/project", headers=self.project_headers)
        self.assertEqual(details.json()["instructions"], "Project instructions")
        self.assertNotIn("paths", details.json())
        self.assertTrue(all(call.args[1].startswith("/projects/personal") for call in self.native.call_args_list))

    def test_project_credential_cannot_write_and_legacy_scope_stays_intact(self):
        path = f"/api/v1/memories/{uuid4()}"
        self.assertEqual(
            self.client.post("/api/v1/memories", headers=self.project_headers, json={"text": "new"}).status_code, 403
        )
        self.assertEqual(self.client.put(path, headers=self.project_headers, json={"text": "edit"}).status_code, 403)
        self.assertEqual(self.client.delete(path, headers=self.project_headers).status_code, 403)
        self.assertEqual(self.client.get("/api/v1/project", headers=self.namespace_headers).status_code, 403)
        self.native.assert_not_called()
        self.native.return_value = {
            "results": [
                {"id": "one", "memory": "Own memory", "user_id": "personal~owner~gpt"},
                {"id": "two", "memory": "Other memory", "user_id": "personal~other~gpt"},
            ]
        }
        legacy = self.client.get("/api/v1/memories", headers=self.namespace_headers)
        self.assertEqual([row["id"] for row in legacy.json()["results"]], ["one"])
        self.assertEqual(
            self.client.get("/api/v1", headers=self.namespace_headers).json(),
            {"project": "personal", "user": "owner", "agent": "gpt"},
        )
        self.native.assert_called_once_with("GET", "/memories", params={"user_id": "personal~owner~gpt", "top_k": 20})

    def test_assets_use_project_scope_and_gateway_streaming(self):
        import base64

        import httpx

        asset_id = "a" * 64
        font = b"wOF2-test"
        self.native.return_value = {"assets": [{"id": asset_id, "name": "Brand.woff2"}]}
        path = "/api/v1/project/assets"
        self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.get(path, headers=self.namespace_headers).status_code, 403)
        listed = self.client.get(path, headers=self.project_headers).json()["assets"][0]
        self.native.assert_called_once_with("GET", "/projects/personal/assets")

        def backend(request):
            self.assertEqual(request.url.path, f"/projects/personal/assets/{asset_id}")
            self.assertIn(request.headers.get("authorization") or request.headers.get("x-api-key"),
                          {"Bearer dashboard-session", "test-key"})
            return httpx.Response(200, stream=httpx.ByteStream(font), headers={
                "Content-Type": "font/woff2",
                "Content-Length": str(len(font)),
                "Content-Disposition": "attachment; filename=Brand.woff2",
            })

        upstream = httpx.AsyncClient(base_url="http://mem0", transport=httpx.MockTransport(backend))
        with patch.object(gateway, "UPSTREAM", upstream), TestClient(gateway.app) as client:
            response = client.get(f"{path}/{asset_id}", headers=self.project_headers)
            self.assertEqual(response.content, font)
            self.assertIn("attachment", response.headers["content-disposition"])
            self.assertEqual(response.headers["x-content-type-options"], "nosniff")
            self.assertEqual(client.get(f"{path}/{asset_id}", headers=self.namespace_headers).status_code, 403)
            admin = client.get(f"/admin-api/projects/personal/assets/{asset_id}",
                               headers={"Authorization": "Bearer dashboard-session"})
            self.assertEqual(admin.content, font)

            def read_resource(uri, headers):
                return client.post("/mcp", headers={
                    **headers, "Accept": "application/json, text/event-stream",
                }, json={"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": uri}})

            same_project = read_resource(listed["resource_uri"], self.project_headers)
            contents = same_project.json()["result"]["contents"]
            self.assertEqual(base64.b64decode(contents[0]["blob"]), font)
            self.assertIn("error", read_resource(
                listed["resource_uri"].replace("/personal/", "/other/"), self.project_headers,
            ).json())
            self.assertEqual(read_resource(listed["resource_uri"], {}).status_code, 401)
