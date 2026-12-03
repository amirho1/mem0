"""Read project knowledge and asset metadata from an immutable GitHub commit."""

import base64
import binascii
import hashlib
import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path, PurePosixPath
from urllib.parse import quote

import httpx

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
    def __init__(self, message, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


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
def github_client(repository: str):
    credential_file = os.environ.get("MEM0_GITHUB_TOKENS_FILE")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "Mem0-Projects"}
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
        except (OSError, ValueError):
            raise GitSyncError("The server could not read its GitHub credentials.") from None
    with httpx.Client(
        base_url=f"https://api.github.com/repos/{repository}/", headers=headers, trust_env=False, timeout=15
    ) as client:
        yield client


def check_response(response: httpx.Response) -> None:
    status = response.status_code
    if status in {401, 403, 404, 429}:
        raise GitSyncError(
            "GitHub denied access. Check the repository, ref, read token, or API rate limit.",
            retryable=status == 429 or response.headers.get("x-ratelimit-remaining") == "0"
            or "retry-after" in response.headers,
        )
    if not response.is_success:
        raise GitSyncError("GitHub did not return a readable response.", retryable=status >= 500)


def github_json(client: httpx.Client, path: str, **kwargs) -> dict:
    try:
        response = client.get(path, **kwargs)
        check_response(response)
        return response.json()
    except httpx.RequestError as error:
        raise GitSyncError("GitHub could not be reached.", retryable=True) from error
    except ValueError as error:
        raise GitSyncError("GitHub did not return a readable response.") from error


def resolve_ref(client: httpx.Client, ref: str) -> tuple[str, str]:
    commit = github_json(client, f"commits/{quote(ref, safe='')}")
    return commit["sha"], commit["commit"]["tree"]["sha"]


@dataclass
class Snapshot:
    knowledge: dict
    assets: list[dict]
    skipped: list[dict]
    total_chunks: int


def read_snapshot(client, repository, commit, tree_sha, paths, existing, limits, progress) -> Snapshot:
    tree = github_json(client, f"git/trees/{tree_sha}", params={"recursive": "1"})
    if tree.get("truncated"):
        raise GitSyncError("GitHub truncated the repository tree. Narrow the selected paths.")

    snapshot = Snapshot({}, [], [], 0)
    candidates = []
    for item in sorted(tree["tree"], key=lambda entry: entry["path"]):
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
        raise GitSyncError("Asset exceeds the current size limit. Resync the project.")
    try:
        with github_client(asset["repository"]) as client, client.stream(
            "GET", f"git/blobs/{asset['blob']}",
            headers={"Accept": "application/vnd.github.raw+json", "Accept-Encoding": "identity"},
        ) as response:
            check_response(response)
            content_length = response.headers.get("content-length")
            if content_length is not None and content_length != str(size):
                raise GitSyncError("GitHub returned an unexpected asset size.")
            parts = response.iter_bytes(chunk_size=64 * 1024)
            head = next(parts, b"")
            if not head or len(head) > size or not matches_signature(asset["mime_type"], head):
                raise GitSyncError("GitHub returned unsupported asset content.")

            def checked_parts():
                digest = hashlib.sha1(f"blob {size}\x00".encode())
                total = 0
                part = head
                for following in parts:
                    total += len(part)
                    if total >= size:
                        raise GitSyncError("GitHub returned an unexpected asset size.")
                    digest.update(part)
                    yield part
                    part = following
                digest.update(part)
                if total + len(part) != size or digest.hexdigest() != asset["blob"]:
                    raise GitSyncError("GitHub returned an unexpected asset blob.")
                yield part

            yield checked_parts()
    except httpx.RequestError as error:
        raise GitSyncError("GitHub could not be reached.", retryable=True) from error
