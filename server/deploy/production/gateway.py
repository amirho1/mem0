"""Project-, user-, and agent-scoped REST and Streamable HTTP MCP for Mem0."""

import hashlib
import json
import os
import re
from asyncio import Lock
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated, NamedTuple
from uuid import UUID

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, StringConstraints
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, Response, StreamingResponse

NATIVE_URL = os.environ.get('MEM0_INTERNAL_URL', 'http://api:8000')
INTERNAL_KEY = os.environ['MEM0_INTERNAL_API_KEY']
KEYS_FILE = Path(os.environ['MEM0_SCOPE_KEYS_FILE'])
PUBLIC_HOST = os.environ['MEM0_PUBLIC_HOST']
SLUG = re.compile(r'[a-z0-9][a-z0-9_-]{0,47}\Z', re.ASCII)
TOKEN = re.compile(r'm0_[a-f0-9]{64}\Z', re.ASCII)
MAX_BODY_BYTES = 128 * 1024
MAX_INFERENCE_BYTES = 1600
ASSET_ID = re.compile(r'[a-f0-9]{64}\Z', re.ASCII)
ASSET_HEADERS = {'content-type', 'content-length', 'content-disposition', 'content-security-policy',
                 'cache-control', 'x-content-type-options'}
MCP_ASSET_READ = Lock()
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16_384)]
SearchText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]
Limit = Annotated[int, Query(ge=1, le=100)]


class Scope(NamedTuple):
    project: str
    user: str
    agent: str
    project_read: bool = False

    @property
    def user_id(self):
        return '~'.join((self.project, self.user, self.agent))


MCP_SCOPE = ContextVar('mem0_scope')
UPSTREAM = httpx.AsyncClient(base_url=NATIVE_URL, trust_env=False,
                             timeout=httpx.Timeout(85, connect=3),
                             limits=httpx.Limits(max_connections=30, max_keepalive_connections=10))


def authenticate(authorization: str) -> Scope:
    scheme, _, token = authorization.partition(' ')
    if scheme.lower() == 'bearer' and TOKEN.fullmatch(token):
        digest = hashlib.sha256(token.encode()).hexdigest()
        try:
            record = json.loads(KEYS_FILE.read_text()).get(digest)
            if record:
                scope = Scope(**record)
                if isinstance(scope.project_read, bool) and all(
                    SLUG.fullmatch(value) for value in (scope.project, scope.user, scope.agent)
                ):
                    return scope
        except (OSError, ValueError, TypeError) as error:
            raise HTTPException(503, 'Credential store unavailable') from error
    raise HTTPException(401, 'Valid scoped credential required', headers={'WWW-Authenticate': 'Bearer'})


def require_scope(authorization: Annotated[str, Header()] = '') -> Scope:
    return authenticate(authorization)


Scoped = Annotated[Scope, Depends(require_scope)]


async def upstream(method: str, path: str, **kwargs):
    try:
        return await UPSTREAM.request(method, path, **kwargs)
    except (httpx.TimeoutException, httpx.NetworkError) as error:
        raise HTTPException(502, 'Mem0 service unavailable') from error


async def native(method: str, path: str, **kwargs):
    response = await upstream(method, path, headers={'X-API-Key': INTERNAL_KEY}, **kwargs)
    if response.is_error:
        if response.status_code in {400, 404, 422}:
            raise HTTPException(response.status_code, 'Mem0 rejected the request')
        raise HTTPException(502, 'Mem0 operation failed')
    return response.json()


async def asset_response(path: str, **kwargs):
    try:
        request = UPSTREAM.build_request('GET', path, **kwargs)
        return await UPSTREAM.send(request, stream=True)
    except httpx.RequestError as error:
        raise HTTPException(502, 'Mem0 service unavailable') from error


def stream_asset(response):
    async def content():
        try:
            async for chunk in response.aiter_raw():
                yield chunk
        finally:
            await response.aclose()

    return StreamingResponse(
        content(), status_code=response.status_code,
        headers={key: value for key, value in response.headers.items() if key in ASSET_HEADERS},
        background=BackgroundTask(response.aclose),
    )


def asset_path(scope: Scope, asset_id: str) -> str:
    if not scope.project_read:
        raise HTTPException(403, 'A read-only project credential is required')
    if not ASSET_ID.fullmatch(asset_id):
        raise HTTPException(404, 'Asset not found')
    return f'/projects/{scope.project}/assets/{asset_id}'


async def project_assets(scope: Scope) -> dict:
    if not scope.project_read:
        raise HTTPException(403, 'A read-only project credential is required')
    data = await native('GET', f'/projects/{scope.project}/assets')
    return {'assets': [
        {**asset, 'resource_uri': f"mem0://project-assets/{scope.project}/{asset['id']}"}
        for asset in data['assets']
    ]}


def public_memory(memory: dict, scope: Scope) -> dict:
    result = {key: memory[key] for key in ('id', 'memory', 'created_at', 'updated_at', 'score', 'event') if key in memory}
    result['project'] = scope.project
    if scope.project_read:
        source = (memory.get('metadata') or {}).get('git_source')
        if source:
            result['metadata'] = {'git_source': source}
    else:
        result.update(user=scope.user, agent=scope.agent)
    return result


def require_write(scope: Scope) -> None:
    if scope.project_read:
        raise HTTPException(403, 'This project credential is read-only')


async def save(scope: Scope, text: str, infer: bool):
    require_write(scope)
    if infer and len(text.encode('utf-8')) > MAX_INFERENCE_BYTES:
        raise HTTPException(422, 'Automatic extraction accepts up to 1600 UTF-8 bytes per request. Split the input or use infer=false.')
    response = await native('POST', '/memories', json={
        'messages': [{'role': 'user', 'content': text}],
        'user_id': scope.user_id, 'agent_id': scope.agent, 'infer': infer,
    })
    return {'results': [public_memory(item, scope) for item in response['results']]}


async def list_scope(scope: Scope, limit: int):
    if scope.project_read:
        results = []
        while len(results) < limit:
            page = await native('GET', f'/projects/{scope.project}/memories', params={'offset': len(results)})
            results.extend(page['results'])
            if not page['results'] or not page['has_more']:
                break
        return {'results': [public_memory(item, scope) for item in results[:limit]]}
    response = await native('GET', '/memories', params={'user_id': scope.user_id, 'top_k': limit})
    return {'results': [public_memory(item, scope) for item in response['results'] if item.get('user_id') == scope.user_id]}


async def search_scope(scope: Scope, query: str, limit: int):
    if scope.project_read:
        response = await native('POST', f'/projects/{scope.project}/search', json={'query': query})
        return {'results': [public_memory(item, scope) for item in response['results'][:limit]]}
    response = await native('POST', '/search', json={
        'query': query, 'filters': {'user_id': scope.user_id}, 'top_k': limit,
    })
    return {'results': [public_memory(item, scope) for item in response['results'] if item.get('user_id') == scope.user_id]}


async def read_scope(scope: Scope, memory_id: UUID):
    if scope.project_read:
        item = await native('GET', f'/projects/{scope.project}/memories/{memory_id}')
        return public_memory(item, scope)
    item = await native('GET', f'/memories/{memory_id}')
    if not item or item.get('user_id') != scope.user_id:
        raise HTTPException(404, 'Memory not found')
    return public_memory(item, scope)


async def edit_scope(scope: Scope, memory_id: UUID, text: str):
    require_write(scope)
    await read_scope(scope, memory_id)
    await native('PUT', f'/memories/{memory_id}', json={'text': text})
    return await read_scope(scope, memory_id)


async def delete_scope(scope: Scope, memory_id: UUID):
    require_write(scope)
    await read_scope(scope, memory_id)
    return await native('DELETE', f'/memories/{memory_id}')


mcp = FastMCP('Mem0', instructions='Persistent memory private to the project, user and agent attached to your credential.',
              stateless_http=True, json_response=True, streamable_http_path='/',
              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
                  allowed_hosts=[PUBLIC_HOST, f'{PUBLIC_HOST}:443'], allowed_origins=[f'https://{PUBLIC_HOST}']))


@mcp.tool(description='Store a durable fact or preference that the user wants remembered.')
async def remember(text: Text, infer: bool = False) -> dict:
    return await save(MCP_SCOPE.get(), text, infer)


@mcp.tool(description='List recent stored memories in this credential’s scope.')
async def list_memories(limit: Annotated[int, Query(ge=1, le=100)] = 20) -> dict:
    return await list_scope(MCP_SCOPE.get(), limit)


@mcp.tool(description='Find relevant stored memories for a query.')
async def search_memories(query: SearchText, limit: Annotated[int, Query(ge=1, le=100)] = 10) -> dict:
    return await search_scope(MCP_SCOPE.get(), query, limit)


@mcp.tool(description='Retrieve a memory by ID.')
async def get_memory(memory_id: UUID) -> dict:
    return await read_scope(MCP_SCOPE.get(), memory_id)


@mcp.tool(description='Replace the text of one memory by ID.')
async def update_memory(memory_id: UUID, text: Text) -> dict:
    return await edit_scope(MCP_SCOPE.get(), memory_id, text)


@mcp.tool(description='Delete a memory by ID when the user asks to forget it.')
async def delete_memory(memory_id: UUID) -> dict:
    return await delete_scope(MCP_SCOPE.get(), memory_id)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
async def list_project_assets() -> dict:
    """List GitHub images, fonts, and design assets in this read-only project's catalog."""
    try:
        return await project_assets(MCP_SCOPE.get())
    except HTTPException as error:
        raise ToolError(error.detail) from None


@mcp.resource('mem0://project-assets/{project}/{asset_id}', mime_type='application/octet-stream')
async def read_project_asset(project: str, asset_id: str) -> bytes:
    """Read the binary contents of a registered GitHub project asset."""
    scope = MCP_SCOPE.get()
    if project != scope.project:
        raise ValueError('Asset not found in this project.')
    async with MCP_ASSET_READ:
        try:
            path = asset_path(scope, asset_id)
            response = await asset_response(path, headers={'X-API-Key': INTERNAL_KEY})
            try:
                if not response.is_success:
                    raise ValueError('Mem0 could not deliver this asset.')
                return await response.aread()
            finally:
                await response.aclose()
        except (HTTPException, httpx.RequestError):
            raise ValueError('Mem0 could not deliver this asset.') from None


MCP_APP = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(_application):
    async with mcp.session_manager.run():
        yield
    await UPSTREAM.aclose()


api = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)


class CreateMemory(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: Text
    infer: bool = False


class UpdateMemory(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: Text


class SearchMemories(BaseModel):
    model_config = ConfigDict(extra='forbid')
    query: SearchText
    limit: Limit = 10


@api.get('/health')
async def health():
    return {'status': 'ok'}


@api.get('/api/v1')
async def scope_info(scope: Scoped):
    if scope.project_read:
        return {'project': scope.project, 'access': 'read_only'}
    return {'project': scope.project, 'user': scope.user, 'agent': scope.agent}


@api.get('/api/v1/project')
async def project_details(scope: Scoped):
    if not scope.project_read:
        raise HTTPException(403, 'A read-only project credential is required')
    project = await native('GET', f'/projects/{scope.project}')
    return {key: project[key] for key in ('id', 'name', 'description', 'instructions', 'memory_count')}


@api.get('/api/v1/project/assets')
async def project_assets_api(scope: Scoped):
    return await project_assets(scope)


@api.get('/api/v1/project/assets/{asset_id}')
async def project_asset_api(asset_id: str, scope: Scoped):
    response = await asset_response(asset_path(scope, asset_id), headers={'X-API-Key': INTERNAL_KEY})
    return stream_asset(response)


@api.post('/api/v1/memories', status_code=201)
async def create(body: CreateMemory, scope: Scoped):
    return await save(scope, body.text, body.infer)


@api.get('/api/v1/memories')
async def list_memories_api(scope: Scoped, limit: Limit = 20):
    return await list_scope(scope, limit)


@api.post('/api/v1/search')
async def search(body: SearchMemories, scope: Scoped):
    return await search_scope(scope, body.query, body.limit)


@api.get('/api/v1/memories/{memory_id}')
async def get(memory_id: UUID, scope: Scoped):
    return await read_scope(scope, memory_id)


@api.put('/api/v1/memories/{memory_id}')
async def update(memory_id: UUID, body: UpdateMemory, scope: Scoped):
    return await edit_scope(scope, memory_id, body.text)


@api.delete('/api/v1/memories/{memory_id}')
async def remove(memory_id: UUID, scope: Scoped):
    return await delete_scope(scope, memory_id)


@api.api_route('/admin-api/{path:path}', methods=['GET', 'POST', 'PATCH', 'PUT', 'DELETE'])
async def admin_proxy(request: Request, path: str):
    # The dashboard signs in with native JWTs. Its native keys, bootstrap,
    # and deployment-wide provider resets are unavailable at this ingress.
    first = path.partition('/')[0]
    if (
        not re.fullmatch(r'[a-zA-Z0-9_~/\-]+', path)
        or first not in {'auth', 'projects', 'memories', 'search', 'entities', 'requests', 'configure', 'generate-instructions', 'api-keys'}
        or path in {'auth/register', 'auth/refresh'}
        or (first in {'configure', 'api-keys'} and request.method != 'GET')
    ):
        raise HTTPException(404, 'Route not found')
    token = request.headers.get('authorization', '')
    if (request.method, path) not in {('GET', 'auth/setup-status'), ('POST', 'auth/login')} and not token.lower().startswith('bearer '):
        raise HTTPException(401, 'Dashboard session required')
    if request.method == 'GET' and re.fullmatch(r'projects/[a-z0-9_-]+/assets/[a-f0-9]{64}', path):
        response = await asset_response(
            f'/{path}', params=request.query_params.multi_items(), headers={'Authorization': token},
        )
        return stream_asset(response)
    response = await upstream(request.method, f'/{path}', params=request.query_params.multi_items(),
                              headers={'Authorization': token, 'Content-Type': request.headers.get('content-type', 'application/json')},
                              content=await request.body())
    headers = {k: v for k, v in response.headers.items() if k in {'content-type', 'www-authenticate', 'x-request-id'}}
    if response.status_code == 202 and 'location' in response.headers:
        headers['location'] = '/admin-api' + response.headers['location']
    return Response(content=response.content, status_code=response.status_code, headers=headers)


async def app(scope, receive, send):
    if scope['type'] != 'http':
        await api(scope, receive, send)
        return
    request = Request(scope, receive)

    async def send_private(message):
        if message['type'] == 'http.response.start':
            headers = [(key, value) for key, value in message.get('headers', []) if key != b'cache-control']
            headers.extend([(b'cache-control', b'no-store'), (b'x-content-type-options', b'nosniff')])
            message = dict(message, headers=headers)
        await send(message)

    is_mcp = scope['path'] == '/mcp'
    try:
        credential = authenticate(request.headers.get('authorization', '')) if is_mcp else None
        body = bytearray()
        if scope['method'] in {'POST', 'PUT', 'PATCH'}:
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_BODY_BYTES:
                    raise HTTPException(413, 'Request exceeds 128 KiB')
                body.extend(chunk)
    except HTTPException as error:
        await JSONResponse({'detail': error.detail}, error.status_code, headers=error.headers)(scope, receive, send_private)
        return

    sent = False

    async def buffered():
        nonlocal sent
        if not sent:
            sent = True
            return {'type': 'http.request', 'body': bytes(body), 'more_body': False}
        return await receive()

    if is_mcp:
        context = MCP_SCOPE.set(credential)
        try:
            await MCP_APP(dict(scope, path='/', raw_path=b'/'), buffered, send_private)
        finally:
            MCP_SCOPE.reset(context)
    else:
        await api(scope, buffered, send_private)
