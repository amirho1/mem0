import base64
import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import fastmcp
import httpx2
import pytest
from gateway import create_app
from starlette.testclient import TestClient

ORIGIN = "https://gateway.example.com"
ISSUER = f"{ORIGIN}/"
RESOURCE = f"{ORIGIN}/mcp"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
GOOGLE_SCOPE = "openid https://www.googleapis.com/auth/userinfo.email"
GOOGLE_CLIENT = "test.apps.googleusercontent.com"
FONT_ID = "a" * 64
FONT = b"wOF2-test-font"
VERIFIER = "test-pkce-verifier-value-for-this-gateway-and-test-client"


@pytest.fixture
def upstream(monkeypatch, tmp_path):
    settings = {
        "MCP_PUBLIC_ORIGIN": ORIGIN,
        "GOOGLE_CLIENT_ID": GOOGLE_CLIENT,
        "GOOGLE_CLIENT_SECRET": "fake-secret",
        "GOOGLE_ALLOWED_EMAIL": "owner@example.com",
        "GOOGLE_ALLOWED_SUBJECT": "100",
        "MCP_SIGNING_KEY": "test-key-not-for-production-abcdefghijklmnopqrstuvwxyz",
        "MEM0_INTERNAL_API_KEY": "test-backend-key",
        "MEM0_BACKEND_URL": "http://mem0:8000",
        "MEM0_LEGACY_USER": "owner",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(fastmcp.settings, "home", tmp_path)

    alpha, beta, legacy, other, synced = [str(uuid4()) for _ in range(5)]
    memories = {
        alpha: {"id": alpha, "memory": "Alpha", "agent_id": "project:alpha"},
        beta: {"id": beta, "memory": "Beta", "agent_id": "project:beta"},
        legacy: {"id": legacy, "memory": "Legacy", "user_id": "default~owner~assistant", "agent_id": "assistant"},
        other: {"id": other, "memory": "Private", "user_id": "alpha~other~agent", "agent_id": "project:alpha"},
        synced: {
            "id": synced,
            "memory": "Synced",
            "agent_id": "project:alpha",
            "metadata": {"git_source": {"path": "README.md"}},
        },
    }
    identity = {"sub": "100", "email": "owner@example.com", "email_verified": "true", "aud": GOOGLE_CLIENT}
    refresh = {"calls": 0}
    writes = []

    def handle(request):
        if request.url.host == "oauth2.googleapis.com":
            if request.url.path == "/token":
                form = parse_qs(request.content.decode())
                if form["grant_type"] == ["refresh_token"]:
                    refresh["calls"] += 1
                else:
                    assert form["redirect_uri"] == [f"{ORIGIN}/auth/callback"]
                    assert form["code_verifier"]
                return httpx2.Response(
                    200,
                    json={
                        "access_token": f"google-access-{refresh['calls']}",
                        "refresh_token": "google-refresh",
                        "expires_in": 3600,
                        "scope": GOOGLE_SCOPE,
                    },
                )
            assert request.url.path == "/tokeninfo"
            return httpx2.Response(200, json={**identity, "scope": GOOGLE_SCOPE, "expires_in": "3600"})
        if request.url.host == "www.googleapis.com":
            assert request.url.path == "/oauth2/v2/userinfo"
            return httpx2.Response(200, json={})
        assert request.url.host == "mem0"
        assert request.headers["x-api-key"] == settings["MEM0_INTERNAL_API_KEY"]
        path = request.url.path
        if path == "/projects":
            return httpx2.Response(200, json=[{"id": "alpha", "name": "Alpha"}, {"id": "beta", "name": "Beta"}])
        if path == "/projects/alpha/assets":
            return httpx2.Response(200, json={"assets": [{"id": FONT_ID, "name": "Brand.woff2"}]})
        if path == f"/projects/alpha/assets/{FONT_ID}":
            return httpx2.Response(200, content=FONT)
        if "/assets/" in path:
            return httpx2.Response(404)
        if path == "/search":
            filters = json.loads(request.content)["filters"]
            assert filters["agent_id"] == "*"
            assert filters["OR"][1]["user_id"]["contains"] in {"~owner~", "alpha~owner~"}
            # Include an unrelated result to verify the gateway checks every returned association.
            return httpx2.Response(200, json={"results": list(memories.values())})
        if path == "/projects/alpha/memories":
            memory_id = str(uuid4())
            text = json.loads(request.content)["text"]
            writes.append(("add", memory_id))
            memories[memory_id] = {"id": memory_id, "memory": text, "agent_id": "project:alpha"}
            return httpx2.Response(201, json={"results": [memories[memory_id]]})
        assert path.startswith("/memories/")
        memory_id = path.rsplit("/", 1)[-1]
        if request.method == "PUT":
            writes.append(("update", memory_id))
            memories[memory_id]["memory"] = json.loads(request.content)["text"]
        if request.method == "DELETE":
            writes.append(("delete", memory_id))
            del memories[memory_id]
            return httpx2.Response(204)
        return httpx2.Response(200, json=memories.get(memory_id))

    async_client = httpx2.AsyncClient
    monkeypatch.setattr(
        httpx2, "AsyncClient", lambda *a, **kw: async_client(*a, **{**kw, "transport": httpx2.MockTransport(handle)})
    )
    return identity, refresh, writes, legacy, other, synced


def register(client):
    response = client.post(
        "/register",
        json={
            "redirect_uris": [CALLBACK],
            "client_name": "MCP Test",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["client_id"]


def authorize(client, client_id):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
    response = client.get(
        "/authorize",
        params={
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": CALLBACK,
            "state": "client-state",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": RESOURCE,
            "scope": GOOGLE_SCOPE,
        },
    )
    assert response.status_code == 302, response.text
    consent = client.get(response.headers["location"])
    fields = dict(re.findall(r'name="(txn_id|csrf_token)" value="([^"]+)"', consent.text))
    approval = client.post("/consent", data={**fields, "action": "approve"})
    google_url = urlsplit(approval.headers["location"])
    assert google_url.hostname == "accounts.google.com"
    params = parse_qs(google_url.query)
    assert params["access_type"] == ["offline"] and params["code_challenge_method"] == ["S256"]
    callback = client.get("/auth/callback", params={"state": params["state"][0], "code": "google-code"})
    assert callback.status_code == 302, callback.text
    redirect = urlsplit(callback.headers["location"])
    assert f"{redirect.scheme}://{redirect.netloc}{redirect.path}" == CALLBACK
    values = parse_qs(redirect.query)
    assert values["iss"] == [ISSUER] and values["state"] == ["client-state"]
    return {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": values["code"][0],
        "redirect_uri": CALLBACK,
        "code_verifier": VERIFIER,
        "resource": RESOURCE,
    }


def rpc(client, token, method, params=None):
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params or {},
        },
    )


def tool(client, token, name, **arguments):
    response = rpc(client, token, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.text
    return response.json()["result"]


def test_oauth_discovery_pkce_and_refresh_after_restart(upstream):
    _, refresh, _, *_ = upstream
    with TestClient(create_app(), base_url=ORIGIN, follow_redirects=False) as client:
        unauthenticated = rpc(client, None, "tools/list")
        assert unauthenticated.status_code == 401
        assert f"{ORIGIN}/.well-known/oauth-protected-resource/mcp" in unauthenticated.headers["www-authenticate"]
        assert rpc(client, "invalid", "tools/list").status_code == 401
        protected = client.get("/.well-known/oauth-protected-resource/mcp").json()
        assert protected["resource"] == RESOURCE and protected["authorization_servers"] == [ISSUER]
        meta = client.get("/.well-known/oauth-authorization-server").json()
        assert meta["issuer"] == ISSUER and "S256" in meta["code_challenge_methods_supported"]
        assert meta["authorization_response_iss_parameter_supported"]
        assert meta["client_id_metadata_document_supported"]
        assert "private_key_jwt" in meta["token_endpoint_auth_methods_supported"]
        assert meta["registration_endpoint"] == f"{ORIGIN}/register"
        client_id = register(client)
        exchange = authorize(client, client_id)
        assert (
            client.post("/token", data={**exchange, "resource": f"{ORIGIN}/elsewhere"}).json()["error"]
            == "invalid_target"
        )
        assert client.post("/token", data={**exchange, "code_verifier": "wrong"}).json()["error"] == "invalid_grant"
        tokens = client.post("/token", data=exchange)
        assert tokens.status_code == 200, tokens.text
        token = tokens.json()
        assert rpc(client, token["refresh_token"], "tools/list").status_code == 401
        assert rpc(client, token["access_token"], "tools/list").status_code == 200

    with TestClient(create_app(), base_url=ORIGIN, follow_redirects=False) as restarted:
        assert rpc(restarted, token["access_token"], "tools/list").status_code == 200
        refresh_request = {
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": token["refresh_token"],
            "resource": RESOURCE,
        }
        assert (
            restarted.post(
                "/token",
                data={
                    **refresh_request,
                    "resource": f"{ORIGIN}/elsewhere",
                },
            ).json()["error"]
            == "invalid_target"
        )
        rotated = restarted.post("/token", data=refresh_request)
        assert rotated.status_code == 200, rotated.text
        assert rotated.json()["refresh_token"] != token["refresh_token"] and refresh["calls"] == 1
        assert rpc(restarted, rotated.json()["access_token"], "tools/list").status_code == 200


@pytest.mark.parametrize(
    "changes",
    [
        {"email": "different@example.com"},
        {"email_verified": "false"},
        {"sub": "999"},
        {"aud": "other.apps.googleusercontent.com"},
    ],
)
def test_wrong_google_identity_cannot_obtain_mcp_tokens(upstream, changes):
    identity, *_ = upstream
    identity.update(changes)
    with TestClient(create_app(), base_url=ORIGIN, follow_redirects=False) as client:
        exchange = authorize(client, register(client))
        denied = client.post("/token", data=exchange)
        assert denied.status_code == 401, denied.text
        assert denied.json()["error"] == "invalid_grant"


def test_refresh_and_access_recheck_the_google_identity(upstream):
    identity, *_ = upstream
    with TestClient(create_app(), base_url=ORIGIN, follow_redirects=False) as client:
        client_id = register(client)
        token = client.post("/token", data=authorize(client, client_id)).json()
        assert rpc(client, token["access_token"], "tools/list").status_code == 200
    identity["email"] = "different@example.com"
    with TestClient(create_app(), base_url=ORIGIN, follow_redirects=False) as restarted:
        assert rpc(restarted, token["access_token"], "tools/list").status_code == 401
        denied = restarted.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": token["refresh_token"],
                "resource": RESOURCE,
            },
        )
        assert denied.status_code == 401 and denied.json()["error"] == "invalid_grant"


def test_discovery_and_memory_tools_preserve_projects_and_ownership(upstream):
    _, _, writes, legacy, other, synced = upstream
    with TestClient(create_app(), base_url=ORIGIN, follow_redirects=False) as client:
        response = client.post("/token", data=authorize(client, register(client)))
        assert response.status_code == 200, response.text
        token = response.json()["access_token"]
        tools = rpc(client, token, "tools/list").json()["result"]["tools"]
        assert {item["name"] for item in tools} == {
            "search_memories",
            "get_memory",
            "add_memory",
            "update_memory",
            "delete_memory",
            "list_project_assets",
        }
        search = tool(client, token, "search_memories", query="memory")["structuredContent"]["results"]
        assert {item["project_id"] for item in search} == {"alpha", "beta", "default"}
        assert other not in {item["id"] for item in search}
        assert tool(client, token, "get_memory", memory_id=legacy)["structuredContent"]["project_id"] == "default"
        only_alpha = tool(client, token, "search_memories", project="ALPHA", query="memory")["structuredContent"][
            "results"
        ]
        assert {item["project_id"] for item in only_alpha} == {"alpha"}
        assert tool(client, token, "add_memory", text="Missing project")["isError"]
        for memory_id in (other, synced):
            assert tool(client, token, "update_memory", memory_id=memory_id, text="Denied")["isError"]
            assert tool(client, token, "delete_memory", memory_id=memory_id)["isError"]
        assert not writes
        item = tool(client, token, "add_memory", project="Alpha", text="Disposable")["structuredContent"]["results"][0]
        updated = tool(client, token, "update_memory", memory_id=item["id"], text="Changed")["structuredContent"]
        assert (updated["id"], updated["project_id"], updated["memory"]) == (item["id"], "alpha", "Changed")
        delete = tool(client, token, "delete_memory", memory_id=item["id"])["structuredContent"]
        assert delete["deleted"] and tool(client, token, "get_memory", memory_id=item["id"])["isError"]


def test_owner_can_discover_and_read_project_assets(upstream):
    with TestClient(create_app(), base_url=ORIGIN, follow_redirects=False) as client:
        response = client.post("/token", data=authorize(client, register(client)))
        token = response.json()["access_token"]
        assets = tool(client, token, "list_project_assets", project="Alpha")["structuredContent"]["assets"]
        link = {"uri": assets[0]["resource_uri"]}
        assert rpc(client, None, "resources/read", link).status_code == 401
        result = rpc(client, token, "resources/read", link).json()["result"]["contents"]
        assert base64.b64decode(result[0]["blob"]) == FONT
        other = rpc(client, token, "resources/read", {"uri": f"mem0://project-assets/beta/{FONT_ID}"})
        assert "error" in other.json()
