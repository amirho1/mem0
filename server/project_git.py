"""Read project knowledge and asset metadata from an immutable GitHub commit."""

import base64
import binascii
import hashlib
import json
import logging
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields
from pathlib import Path, PurePosixPath
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)
_SYNC_CONTEXT: ContextVar[dict] = ContextVar("git_sync_context", default={})

REQUEST_RETRY_DELAYS = (0.5, 1.5)
MAX_INLINE_RETRY_SECONDS = 5
MAX_RETRY_AFTER_SECONDS = 300

DOC_EXTENSIONS = {".md", ".mdx", ".txt", ".rst", ".adoc", ".json", ".yaml", ".yml", ".toml"}
EXCLUDED_DIRS = {"node_modules", "vendor", "build", "dist", "coverage", "target", "secrets", "credentials", "fixtures"}
SENSITIVE_NAME = re.compile(r"(^|[._-])(env|credentials?|secrets?|tokens?|passwords?|private[-_]?key)([._-]|$)", re.I)
SENSITIVE_TEXT = re.compile(
    r"-----BEGIN [^-\r\n]*PRIVATE KEY-----|\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}|sk-(?:proj-)?[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{12,})\b"
    r"|://[^/\s:@]+:[^/\s@]+@"
    r"|(?im:^\s*[\x22\x27]?(?:[\w.-]*[_-])?(?:password|passwd|secret|api[_-]?key|token|credential)"
    r"[\x22\x27]?\s*[:=]\s*[\x22\x27]?[a-zA-Z0-9+/_.-]{8,})"
)
ASSET_TYPES = {
    ".png": ("image", "image/png"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".webp": ("image", "image/webp"),
    ".woff2": ("font", "font/woff2"),
    ".woff": ("font", "font/woff"),
    ".ttf": ("font", "font/ttf"),
    ".otf": ("font", "font/otf"),
    ".svg": ("design", "image/svg+xml"),
}


@dataclass(frozen=True)
class GitLimits:
    max_file_bytes: int = 16_384
    max_files: int = 24
    max_chunks: int = 64
    chunk_length: int = 1000
    max_asset_bytes: int = 5 * 1024 * 1024
    max_asset_files: int = 100

    @classmethod
    def from_env(cls):
        values = {}
        for field in fields(cls):
            name = f"MEM0_GIT_{field.name.upper()}"
            try:
                value = int(os.environ.get(name, field.default))
            except ValueError:
                value = 0
            if value <= 0:
                raise ValueError(f"{name} must be a positive integer.")
            values[field.name] = value
        return cls(**values)


class GitSyncError(Exception):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        code: str = "github_sync_error",
        http_status: int | None = None,
        endpoint: str | None = None,
        github_request_id: str | None = None,
        content_type: str | None = None,
        retry_after: int | None = None,
    ):
        super().__init__(message)
        self.retryable = retryable
        self.code = code
        self.http_status = http_status
        self.endpoint = endpoint
        self.github_request_id = github_request_id
        self.content_type = content_type
        self.retry_after = retry_after


def sanitize_log_value(value):
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = re.sub(r"[\r\n\x00-\x1f\x7f]+", " ", str(value))
    text = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[REDACTED]", text)
    text = SENSITIVE_TEXT.sub("[REDACTED]", text)
    return text[:500]


def log_git_event(level: int, event: str, **fields_to_log) -> None:
    ctx = _SYNC_CONTEXT.get()
    payload = {
        "event": event,
        "http_status": None,
        "endpoint": None,
        "github_request_id": None,
        "content_type": None,
        "repository": ctx.get("repository"),
        "branch": ctx.get("branch"),
        "job_id": ctx.get("job_id"),
        "exception_type": None,
        "retry_status": None,
    }
    payload.update(fields_to_log)
    sanitized = {key: sanitize_log_value(val) for key, val in payload.items()}
    logger.log(level, "git_sync_event %s", json.dumps(sanitized, sort_keys=True))


def safe_path(path: str) -> bool:
    return (
        "\\" not in path
        and not any(ord(char) < 32 or ord(char) == 127 for char in path)
        and not any(
            not part or part.startswith(".") or part.casefold() in EXCLUDED_DIRS or SENSITIVE_NAME.search(part)
            for part in path.split("/")
        )
    )


def asset_id(path: str) -> str:
    return hashlib.sha256(path.encode("utf-8")).hexdigest()


def chunks(blob: dict, limits: GitLimits) -> tuple[list[str], str]:
    if blob.get("encoding") != "base64":
        raise GitSyncError("GitHub returned an unsupported blob encoding.")
    try:
        raw = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return [], "Not UTF-8 text"
    except (AttributeError, KeyError, TypeError, binascii.Error) as error:
        raise GitSyncError("GitHub returned an invalid blob.") from error
    if len(raw) > limits.max_file_bytes:
        return [], "Exceeds the knowledge file size limit"
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text):
        return [], "Contains binary data"
    if SENSITIVE_TEXT.search(text):
        return [], "Contains a credential pattern"
    if text.startswith("version https://git-lfs.github.com/spec/v1\n"):
        return [], "Git LFS pointer"
    result = []
    position = 0
    text = text.strip()
    while position < len(text):
        end = position + limits.chunk_length
        if len(text) > end:
            midpoint = position + limits.chunk_length // 2
            boundary = max(text.rfind("\n", midpoint, end), text.rfind(" ", midpoint, end))
            if boundary > position:
                end = boundary
        result.append(text[position:end].rstrip())
        position = end
        while position < len(text) and text[position].isspace():
            position += 1
        if len(result) > limits.max_chunks:
            raise GitSyncError(f"Select a smaller set of files. This project supports up to {limits.max_chunks} Git chunks.")
    return result, "" if result else "Empty text file"


@contextmanager
def github_client(repository: str, *, branch: str | None = None, job_id: str | None = None, guard=None):
    credential_file = os.environ.get("MEM0_GITHUB_TOKENS_FILE")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "Mem0-Projects"}
    ctx_token = _SYNC_CONTEXT.set(
        {"repository": repository, "branch": branch, "job_id": job_id, "guard": guard}
    )
    try:
        if credential_file:
            try:
                tokens = json.loads(Path(credential_file).read_text(encoding="utf-8"))
                if not isinstance(tokens, dict) or any(
                    value is not None and (not isinstance(value, str) or re.search(r"[^!-~]", value))
                    for value in tokens.values()
                ):
                    raise ValueError("Invalid GitHub credential map.")
                tokens = {name.casefold(): value for name, value in tokens.items()}
                token = tokens.get(repository.casefold()) or tokens.get("*")
                if token:
                    headers["Authorization"] = f"Bearer {token}"
            except (OSError, ValueError) as error:
                log_git_event(
                    logging.ERROR,
                    "github_credentials_error",
                    exception_type=type(error).__name__,
                    retry_status="non_retryable",
                    error_code="invalid_credentials_file",
                )
                raise GitSyncError(
                    "The server could not read its GitHub credentials.",
                    code="invalid_credentials_file",
                ) from None
        with httpx.Client(
            base_url=f"https://api.github.com/repos/{repository}/", headers=headers, trust_env=False, timeout=15
        ) as client:
            yield client
    finally:
        try:
            _SYNC_CONTEXT.reset(ctx_token)
        except ValueError:
            pass


def _endpoint_from_response(response: httpx.Response, endpoint: str | None) -> str | None:
    if endpoint:
        return endpoint
    request = getattr(response, "request", None)
    return request.url.path if request is not None else None


def _response_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return ""
    if isinstance(payload, dict):
        message = payload.get("message")
        return str(message) if isinstance(message, str) else ""
    return ""


def _parse_retry_after(response: httpx.Response) -> int | None:
    raw_retry_after = response.headers.get("retry-after")
    if raw_retry_after and raw_retry_after.strip().isdigit():
        return max(1, min(int(raw_retry_after.strip()), MAX_RETRY_AFTER_SECONDS))
    raw_reset = response.headers.get("x-ratelimit-reset")
    if raw_reset and raw_reset.strip().isdigit() and response.headers.get("x-ratelimit-remaining") == "0":
        delta = int(raw_reset.strip()) - int(time.time())
        if delta > 0:
            return max(1, min(delta, MAX_RETRY_AFTER_SECONDS))
    return None


def _is_rate_limited(response: httpx.Response, message: str) -> bool:
    if response.status_code == 429:
        return True
    if response.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in response.headers:
        return True
    lowered = message.casefold()
    return "rate limit" in lowered or "abuse" in lowered


def _is_object_endpoint(resolved_endpoint: str | None) -> bool:
    if not resolved_endpoint:
        return False
    return "/git/trees/" in resolved_endpoint or "/git/blobs/" in resolved_endpoint


def check_response(response: httpx.Response, *, endpoint: str | None = None) -> None:
    if response.is_success:
        return
    status = response.status_code
    resolved_endpoint = _endpoint_from_response(response, endpoint)
    request_id = response.headers.get("x-github-request-id")
    content_type = response.headers.get("content-type")
    gh_message = _response_message(response)
    common = {
        "http_status": status,
        "endpoint": resolved_endpoint,
        "github_request_id": request_id,
        "content_type": content_type,
    }

    if status == 409:
        if "empty" in gh_message.casefold():
            raise GitSyncError(
                "This GitHub repository is empty and has no commits yet. "
                "Push at least one commit and try syncing again.",
                retryable=False,
                code="empty_repository",
                **common,
            )
        raise GitSyncError(
            "GitHub reported a repository conflict (HTTP 409). Verify the repository state and try again.",
            retryable=False,
            code="github_conflict",
            **common,
        )

    if status == 401:
        raise GitSyncError(
            "GitHub authentication failed (HTTP 401). Verify or update the server's GitHub token for this repository.",
            retryable=False,
            code="auth_failed",
            **common,
        )

    if status == 429 or (status == 403 and _is_rate_limited(response, gh_message)):
        raise GitSyncError(
            "GitHub API rate limit reached. Sync will retry automatically or you can try again shortly.",
            retryable=True,
            code="rate_limited",
            retry_after=_parse_retry_after(response),
            **common,
        )

    if status == 403:
        raise GitSyncError(
            "GitHub denied permission for this repository (HTTP 403). "
            "Ensure the server token has Contents: read access.",
            retryable=False,
            code="insufficient_permissions",
            **common,
        )

    if status == 404:
        if _is_object_endpoint(resolved_endpoint):
            raise GitSyncError(
                "GitHub could not find the requested commit tree or file blob. "
                "The branch may have updated; try syncing again.",
                retryable=False,
                code="missing_git_object",
                **common,
            )
        raise GitSyncError(
            "GitHub could not find this repository or the server token lacks access to it. "
            "Verify the owner/repository name and token permissions.",
            retryable=False,
            code="missing_repository",
            **common,
        )

    if status == 422:
        if _is_object_endpoint(resolved_endpoint):
            raise GitSyncError(
                "GitHub rejected the git tree or blob request (HTTP 422). Try syncing again.",
                retryable=False,
                code="missing_git_object",
                **common,
            )
        raise GitSyncError(
            "GitHub could not find the configured branch or ref in this repository. "
            "Verify the branch name and try again.",
            retryable=False,
            code="missing_branch",
            **common,
        )

    if status >= 500:
        raise GitSyncError(
            f"GitHub is temporarily unavailable (HTTP {status}). Sync will retry automatically.",
            retryable=True,
            code="github_outage",
            **common,
        )

    raise GitSyncError(
        f"GitHub returned an unexpected HTTP {status} response. Check the repository settings and try again.",
        retryable=False,
        code=f"github_http_{status}",
        **common,
    )


def _resolved_endpoint(path: str) -> str:
    ctx = _SYNC_CONTEXT.get()
    repo = ctx.get("repository")
    clean_path = path.split("?", 1)[0].lstrip("/")
    return f"/repos/{repo}/{clean_path}" if repo else f"/{clean_path}"


def _sleep_with_guard(seconds: float, sleep_fn) -> None:
    guard = _SYNC_CONTEXT.get().get("guard")
    if guard is not None:
        guard()
    sleep_fn(seconds)
    if guard is not None:
        guard()


def _to_sync_error(error: Exception, response: httpx.Response | None, endpoint: str) -> GitSyncError:
    if isinstance(error, GitSyncError):
        return error
    if isinstance(error, httpx.TimeoutException):
        return GitSyncError(
            "Timed out waiting for GitHub to respond. Sync will retry automatically.",
            retryable=True,
            code="network_timeout",
            endpoint=endpoint,
        )
    if isinstance(error, httpx.RequestError):
        return GitSyncError(
            "Could not connect to GitHub due to a network error. Sync will retry automatically.",
            retryable=True,
            code="network_error",
            endpoint=endpoint,
        )
    return GitSyncError(
        "GitHub returned an invalid or malformed JSON response. Try syncing again.",
        retryable=True,
        code="invalid_json",
        http_status=response.status_code if response is not None else None,
        endpoint=endpoint,
        github_request_id=response.headers.get("x-github-request-id") if response is not None else None,
        content_type=response.headers.get("content-type") if response is not None else None,
    )


def github_json(
    client: httpx.Client,
    path: str,
    *,
    max_attempts: int = 3,
    sleep_fn=None,
    **kwargs,
) -> dict:
    sleep = sleep_fn or time.sleep
    endpoint = _resolved_endpoint(path)
    for attempt in range(1, max_attempts + 1):
        response = None
        try:
            response = client.get(path, **kwargs)
            check_response(response, endpoint=endpoint)
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Expected JSON object from GitHub.")
            return data
        except (GitSyncError, httpx.RequestError, ValueError) as raw_error:
            sync_error = _to_sync_error(raw_error, response, endpoint)
            should_retry = (
                sync_error.retryable
                and attempt < max_attempts
                and (sync_error.retry_after is None or sync_error.retry_after <= MAX_INLINE_RETRY_SECONDS)
            )
            if should_retry:
                delay = (
                    sync_error.retry_after
                    if sync_error.retry_after is not None
                    else REQUEST_RETRY_DELAYS[min(attempt - 1, len(REQUEST_RETRY_DELAYS) - 1)]
                )
                log_git_event(
                    logging.WARNING,
                    "github_request_retrying",
                    http_status=sync_error.http_status,
                    endpoint=endpoint,
                    github_request_id=sync_error.github_request_id,
                    content_type=sync_error.content_type,
                    exception_type=type(raw_error).__name__,
                    retry_status=f"request_retry_scheduled (attempt {attempt}/{max_attempts}, delay={delay}s)",
                    error_code=sync_error.code,
                )
                _sleep_with_guard(delay, sleep)
                continue
            retry_status = (
                "job_retry_deferred"
                if sync_error.retryable and sync_error.retry_after and sync_error.retry_after > MAX_INLINE_RETRY_SECONDS
                else ("request_retries_exhausted" if sync_error.retryable else "non_retryable")
            )
            log_git_event(
                logging.WARNING if sync_error.retryable else logging.ERROR,
                "github_request_failed",
                http_status=sync_error.http_status,
                endpoint=endpoint,
                github_request_id=sync_error.github_request_id,
                content_type=sync_error.content_type,
                exception_type=type(raw_error).__name__,
                retry_status=retry_status,
                error_code=sync_error.code,
            )
            if raw_error is sync_error:
                raise
            raise sync_error from raw_error


def resolve_ref(client: httpx.Client, ref: str) -> tuple[str, str]:
    endpoint = _resolved_endpoint(f"commits/{quote(ref, safe='')}")
    commit = github_json(client, f"commits/{quote(ref, safe='')}")
    try:
        sha = commit["sha"]
        tree_sha = commit["commit"]["tree"]["sha"]
        if not isinstance(sha, str) or not isinstance(tree_sha, str):
            raise TypeError("Commit SHA values must be strings.")
        return sha, tree_sha
    except (KeyError, TypeError) as error:
        log_git_event(
            logging.ERROR,
            "github_payload_invalid",
            http_status=200,
            endpoint=endpoint,
            exception_type=type(error).__name__,
            retry_status="non_retryable",
            error_code="invalid_commit_payload",
        )
        raise GitSyncError(
            "GitHub returned an unexpected commit response format.",
            retryable=False,
            code="invalid_commit_payload",
            endpoint=endpoint,
        ) from error


@dataclass
class Snapshot:
    knowledge: dict
    assets: list[dict]
    skipped: list[dict]
    total_chunks: int


def read_snapshot(client, repository, commit, tree_sha, paths, existing, limits, progress) -> Snapshot:
    tree_path = f"git/trees/{tree_sha}"
    tree = github_json(client, tree_path, params={"recursive": "1"})
    if tree.get("truncated"):
        raise GitSyncError("GitHub truncated the repository tree. Narrow the selected paths.")
    entries = tree.get("tree")
    if not isinstance(entries, list):
        raise GitSyncError(
            "GitHub returned an unexpected repository tree format.",
            code="invalid_tree_payload",
            endpoint=_resolved_endpoint(tree_path),
        )

    snapshot = Snapshot({}, [], [], 0)
    candidates = []
    for item in sorted(entries, key=lambda entry: entry["path"]):
        path = item["path"]
        if item["type"] == "tree" or not any(
            wanted == "." or path == wanted or path.startswith(wanted + "/") for wanted in paths
        ):
            continue
        extension = PurePosixPath(path).suffix.casefold()
        size = item.get("size", -1)
        if not safe_path(path):
            reason = "Hidden, sensitive, excluded, or unsafe path"
        elif item["type"] != "blob" or item["mode"] not in {"100644", "100755"}:
            reason = "Symlink, submodule, or unsupported Git entry"
        elif extension in DOC_EXTENSIONS:
            if 0 < size <= limits.max_file_bytes:
                candidates.append(item)
                continue
            reason = "Empty file" if size == 0 else "Exceeds the knowledge file size limit or has no size"
        elif extension in ASSET_TYPES:
            if not 0 < size <= limits.max_asset_bytes:
                reason = "Empty asset" if size == 0 else "Exceeds the asset size limit or has no size"
            elif len(snapshot.assets) >= limits.max_asset_files:
                reason = "Exceeds the project asset count limit"
            else:
                kind, mime = ASSET_TYPES[extension]
                snapshot.assets.append({
                    "name": PurePosixPath(path).name, "path": path, "type": kind, "mime_type": mime,
                    "size": size, "repository": repository, "commit": commit, "blob": item["sha"],
                })
                continue
        else:
            reason = "Unsupported file type"
        snapshot.skipped.append({"path": path, "reason": reason})

    if len(candidates) > limits.max_files:
        raise GitSyncError(f"Select up to {limits.max_files} documentation files per project.")
    progress(0, len(candidates))
    for index, item in enumerate(candidates, 1):
        path, blob = item["path"], item["sha"]
        old = existing.get(path, {})
        if (
            old
            and set(old) == set(range(len(old)))
            and all(
                (source["blob"], source.get("parts"), source.get("chunk_length", 1000))
                == (blob, len(old), limits.chunk_length)
                for source in (row.payload["git_source"] for row in old.values())
            )
        ):
            contents = [row.payload["data"] for _, row in sorted(old.items())]
            reason = ""
        else:
            contents, reason = chunks(github_json(client, f"git/blobs/{blob}"), limits)
        if reason:
            snapshot.skipped.append({"path": path, "reason": reason})
        else:
            snapshot.knowledge[path] = (blob, contents)
            snapshot.total_chunks += len(contents)
            if snapshot.total_chunks > limits.max_chunks:
                raise GitSyncError(
                    f"Select a smaller set of files. This project supports up to {limits.max_chunks} Git chunks."
                )
        if index % 8 == 0 or index == len(candidates):
            progress(index, len(candidates))
    snapshot.skipped.sort(key=lambda entry: entry["path"])
    return snapshot


def matches_signature(mime: str, head: bytes) -> bool:
    signatures = {
        "image/png": (b"\x89PNG\r\n\x1a\n",),
        "image/jpeg": (b"\xff\xd8\xff",),
        "font/woff": (b"wOFF",),
        "font/woff2": (b"wOF2",),
        "font/ttf": (b"\x00\x01\x00\x00", b"true"),
        "font/otf": (b"OTTO",),
    }
    if mime == "image/webp":
        return head.startswith(b"RIFF") and head[8:12] == b"WEBP"
    if mime == "image/svg+xml":
        return not head.startswith(b"version ")
    return head.startswith(signatures.get(mime, ()))


@contextmanager
def open_asset(asset: dict, max_bytes: int):
    size = asset["size"]
    if not 0 < size <= max_bytes:
        raise GitSyncError("Asset exceeds the current size limit. Resync the project.", code="asset_too_large")
    blob_path = f"git/blobs/{asset['blob']}"
    endpoint = f"/repos/{asset['repository']}/{blob_path}"
    try:
        with github_client(asset["repository"]) as client, client.stream(
            "GET", blob_path,
            headers={"Accept": "application/vnd.github.raw+json", "Accept-Encoding": "identity"},
        ) as response:
            check_response(response, endpoint=endpoint)
            content_length = response.headers.get("content-length")
            if content_length is not None and content_length != str(size):
                raise GitSyncError("GitHub returned an unexpected asset size.", code="invalid_asset_size", endpoint=endpoint)
            parts = response.iter_bytes(chunk_size=64 * 1024)
            head = next(parts, b"")
            if not head or len(head) > size or not matches_signature(asset["mime_type"], head):
                raise GitSyncError("GitHub returned unsupported asset content.", code="invalid_asset_content", endpoint=endpoint)

            def checked_parts():
                digest = hashlib.sha1(f"blob {size}\x00".encode())
                total = 0
                part = head
                for following in parts:
                    total += len(part)
                    if total >= size:
                        raise GitSyncError("GitHub returned an unexpected asset size.", code="invalid_asset_size", endpoint=endpoint)
                    digest.update(part)
                    yield part
                    part = following
                digest.update(part)
                if total + len(part) != size or digest.hexdigest() != asset["blob"]:
                    raise GitSyncError("GitHub returned an unexpected asset blob.", code="invalid_asset_digest", endpoint=endpoint)
                yield part

            yield checked_parts()
    except GitSyncError as error:
        log_git_event(
            logging.WARNING,
            "github_asset_failed",
            http_status=error.http_status,
            endpoint=endpoint,
            github_request_id=error.github_request_id,
            content_type=error.content_type,
            repository=asset.get("repository"),
            exception_type=type(error).__name__,
            retry_status="on_demand_failed",
            error_code=error.code,
        )
        raise
    except httpx.TimeoutException as error:
        log_git_event(
            logging.WARNING,
            "github_asset_failed",
            endpoint=endpoint,
            repository=asset.get("repository"),
            exception_type=type(error).__name__,
            retry_status="on_demand_failed",
            error_code="network_timeout",
        )
        raise GitSyncError(
            "Timed out waiting for GitHub to deliver the asset.",
            retryable=True,
            code="network_timeout",
            endpoint=endpoint,
        ) from error
    except httpx.RequestError as error:
        log_git_event(
            logging.WARNING,
            "github_asset_failed",
            endpoint=endpoint,
            repository=asset.get("repository"),
            exception_type=type(error).__name__,
            retry_status="on_demand_failed",
            error_code="network_error",
        )
        raise GitSyncError(
            "Could not connect to GitHub to deliver the asset.",
            retryable=True,
            code="network_error",
            endpoint=endpoint,
        ) from error
