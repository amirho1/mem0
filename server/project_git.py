"""Read selected documentation from a single immutable GitHub commit."""

import base64
import binascii
import json
import os
import re
from pathlib import Path, PurePosixPath
from time import monotonic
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
MAX_FILE_BYTES = 16_384
MAX_FILES = 24
MAX_CHUNKS = 64
CHUNK_LENGTH = 1000


class GitSyncError(Exception):
    pass


def selected_path(path: str, paths: list[str]) -> bool:
    parts = PurePosixPath(path).parts
    return (
        bool(parts)
        and not any(
            part.startswith(".") or part.casefold() in EXCLUDED_DIRS or SENSITIVE_NAME.search(part) for part in parts
        )
        and PurePosixPath(path).suffix.casefold() in DOC_EXTENSIONS
        and any(wanted == "." or path == wanted or path.startswith(wanted + "/") for wanted in paths)
    )


def chunks(blob: dict) -> list[str]:
    if blob.get("encoding") != "base64":
        raise GitSyncError("GitHub returned an unsupported blob encoding.")
    try:
        raw = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return []
    except (KeyError, binascii.Error) as error:
        raise GitSyncError("GitHub returned an invalid blob.") from error
    if len(raw) > MAX_FILE_BYTES or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text) or SENSITIVE_TEXT.search(text):
        return []
    result = []
    remaining = text.strip()
    while remaining:
        end = CHUNK_LENGTH
        if len(remaining) > end:
            boundary = max(remaining.rfind("\n", end // 2, end), remaining.rfind(" ", end // 2, end))
            if boundary != -1:
                end = boundary
        result.append(remaining[:end].rstrip())
        remaining = remaining[end:].lstrip()
    return result


def read_snapshot(repository: str, branch: str, paths: list[str], existing: dict, deadline: float):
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
        base_url=f"https://api.github.com/repos/{repository}/", headers=headers, trust_env=False
    ) as client:

        def get(path: str) -> dict:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise GitSyncError("GitHub sync timed out. Narrow the selected paths and try again.")
            try:
                response = client.get(path, timeout=min(remaining, 7))
                if response.status_code in {401, 403, 404, 429}:
                    raise GitSyncError(
                        "GitHub denied access. Check the repository, branch, read token, or API rate limit."
                    )
                response.raise_for_status()
                return response.json()
            except (ValueError, httpx.HTTPError) as error:
                raise GitSyncError("GitHub did not return a readable response. Try again.") from error

        commit = get(f"commits/{quote(branch, safe='')}")
        sha = commit["sha"]
        tree = get(f"git/trees/{commit['commit']['tree']['sha']}?recursive=1")
        if tree.get("truncated"):
            raise GitSyncError("GitHub truncated the repository tree. Sync stopped before changing any memories.")
        files = [
            item
            for item in tree["tree"]
            if item["type"] == "blob"
            and item["mode"] in {"100644", "100755"}
            and item.get("size", MAX_FILE_BYTES + 1) <= MAX_FILE_BYTES
            and selected_path(item["path"], paths)
        ]
        if len(files) > MAX_FILES:
            raise GitSyncError(f"Select up to {MAX_FILES} documentation files per project.")
        snapshot = {}
        for file in files:
            path, blob = file["path"], file["sha"]
            old = existing.get(path, {})
            if (
                old
                and set(old) == set(range(len(old)))
                and all(
                    (row.payload["git_source"]["blob"], row.payload["git_source"].get("parts")) == (blob, len(old))
                    for row in old.values()
                )
            ):
                contents = [row.payload["data"] for _, row in sorted(old.items())]
            else:
                contents = chunks(get(f"git/blobs/{blob}"))
            if contents:
                snapshot[path] = (blob, contents)
        if sum(len(contents) for _, contents in snapshot.values()) > MAX_CHUNKS:
            raise GitSyncError(f"Select a smaller set of files. This project supports up to {MAX_CHUNKS} Git chunks.")
        return sha, snapshot
