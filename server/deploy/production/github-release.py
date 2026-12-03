#!/usr/bin/env python3
"""Receive a verified GitHub Actions release and deploy it using local Dokploy credentials."""

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path("/opt/mem0-production")
REPO = "https://github.com/amirho1/mem0.git"
BRANCH = "codex/mem0-projects"
COMPOSE = "server/deploy/production/compose.yaml"
DOKPLOY_ENV = Path("/etc/dokploy/compose/mcp-dokploy-sjeh5k/code/.env")
RELEASE = re.compile(r"deploy (mem0-production-[a-zA-Z0-9][a-zA-Z0-9._-]{0,80}) ([0-9a-f]{40})")
MAX_ARCHIVE_BYTES = 2 * 1024**3


def output(*args: str) -> str:
    return subprocess.check_output(args, text=True, timeout=30).strip()


def dokploy(name: str, data: dict | None = None, **query):
    key = next(
        line.partition("=")[2].strip("\"'")
        for line in DOKPLOY_ENV.read_text().splitlines()
        if line.startswith("DOKPLOY_API_KEY=")
    )
    req = Request(
        "http://127.0.0.1:3000/api/" + name + ("?" + urlencode(query) if query else ""),
        data=json.dumps(data).encode() if data is not None else None,
        headers={"x-api-key": key, "Content-Type": "application/json"},
    )
    with urlopen(req, timeout=20) as response:
        return json.load(response)


def load_images(source, expected: set[str], revision: str) -> None:
    with tempfile.TemporaryFile(dir=ROOT / "releases") as archive_file:
        total = 0
        while chunk := source.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_ARCHIVE_BYTES:
                raise ValueError("Image archive exceeds 2 GiB.")
            archive_file.write(chunk)
        archive_file.seek(0)
        metadata = {}
        with tarfile.open(fileobj=archive_file, mode="r|gz") as archive:
            for member in archive:
                if member.name in {"manifest.json", "index.json"}:
                    if not member.isfile() or not 1 <= member.size <= 1024 * 1024 or member.name in metadata:
                        raise ValueError("Invalid image archive metadata.")
                    metadata[member.name] = json.load(archive.extractfile(member))
        tags = [tag for item in metadata["manifest.json"] for tag in item["RepoTags"]]
        index = [item["annotations"]["io.containerd.image.name"] for item in metadata["index.json"]["manifests"]]
        if sorted(tags) != sorted(expected) or sorted(index) != sorted("docker.io/library/" + tag for tag in expected):
            raise ValueError("Archive tags must match the two Mem0 application images in the release Compose file.")
        archive_file.seek(0)
        subprocess.run(["docker", "load"], stdin=archive_file, check=True, timeout=300)
    for image in expected:
        image_data = json.loads(output("docker", "image", "inspect", image))[0]
        if (image_data["Config"]["Labels"] or {}).get("org.opencontainers.image.revision") != revision:
            raise ValueError("Image revision label does not match the GitHub release commit.")


def container(app_name: str, service: str) -> dict:
    return json.loads(output("docker", "inspect", f"{app_name}-{service}-1"))[0]


def verify_live_release(tag: str, revision: str, current: dict) -> bool:
    if current["customGitBranch"] != tag or current["composeStatus"] != "done":
        return False
    checkout = Path("/etc/dokploy/compose", current["appName"], "code")
    if output("git", "-C", str(checkout), "rev-parse", "HEAD") != revision:
        raise RuntimeError("Dokploy checked out an unexpected revision.")

    source = output("git", "-C", str(checkout), "show", f"{revision}:{COMPOSE}")
    services = ("api", "dashboard", "gateway")
    if re.search(r"^  sync-worker:", source, re.MULTILINE):
        services += ("sync-worker",)
    for service in services:
        data = container(current["appName"], service)
        if (
            data["State"].get("Health", {}).get("Status") != "healthy"
            or (data["Config"]["Labels"] or {}).get("org.opencontainers.image.revision") != revision
        ):
            return False
    probe = Request("https://mem.moftkhar.ir/api/health", headers={"User-Agent": "Mem0-Release-Health/1.0"})
    with urlopen(probe, timeout=10) as response:
        if json.load(response)["status"] != "ok":
            raise RuntimeError("The public dashboard health check failed.")

    (ROOT / "deploy" / "compose.yaml").write_text(source + "\n")
    print(f"Mem0 {tag} is healthy on production.", flush=True)
    return True


def send_release(tag: str, revision: str, current: dict) -> None:
    if verify_live_release(tag, revision, current):
        return
    ref = f"refs/tags/{tag}"
    branch = f"refs/heads/{BRANCH}"
    refs = {
        ref_name: sha
        for sha, ref_name in (
            line.split() for line in output("git", "ls-remote", REPO, branch, ref, ref + "^{}").splitlines()
        )
    }
    if refs.get(branch) != revision or refs.get(ref + "^{}", refs.get(ref)) != revision:
        raise ValueError("The release tag must point to the current Mem0 production branch commit.")

    config = ROOT / "deploy" / "compose.yaml"
    release_dir = ROOT / "releases" / tag
    release_dir.mkdir(mode=0o700, exist_ok=True)
    release_compose = release_dir / "compose.yaml"
    with urlopen(f"https://raw.githubusercontent.com/amirho1/mem0/{revision}/{COMPOSE}", timeout=15) as result:
        release_compose.write_bytes(result.read(65_536))
    services = json.loads(
        output("docker", "compose", "-f", str(release_compose), "config", "--no-env-resolution", "--format", "json")
    )["services"]
    images = {name: services[name]["image"] for name in ("api", "dashboard", "gateway")}
    if (
        images["gateway"] != images["api"]
        or ("sync-worker" in services and services["sync-worker"]["image"] != images["api"])
        or not re.fullmatch(r"mem0-production-runtime:[a-zA-Z0-9][a-zA-Z0-9._-]{0,100}", images["api"])
        or not re.fullmatch(r"mem0-production-dashboard:[a-zA-Z0-9][a-zA-Z0-9._-]{0,100}", images["dashboard"])
    ):
        raise ValueError("Unexpected Mem0 release image names.")

    for service_name, image in images.items():
        if container(current["appName"], service_name)["Config"]["Image"] == image:
            raise ValueError(
                "Assign new image tags before starting a release. Refusing to replace an active image tag."
            )
    for image in set(images.values()):
        existing = subprocess.run(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                '{{index .Config.Labels "org.opencontainers.image.revision"}}',
                image,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if existing.returncode == 0 and existing.stdout.strip() != revision:
            raise ValueError("Image tags must be unique. Refusing to replace a retained release image.")
    print("Receiving Mem0 release images.", flush=True)
    load_images(sys.stdin.buffer, set(images.values()), revision)
    subprocess.run(["systemctl", "start", "mem0-production-backup.service"], check=True, timeout=180)
    previous = release_dir / "rollback"
    previous.mkdir(mode=0o700, exist_ok=True)
    rollback_source = previous / "dokploy-source.json"
    if not rollback_source.exists():
        shutil.copyfile(config, previous / "compose.yaml")
        rollback_source.write_text(
            json.dumps(
                {
                    key: current[key]
                    for key in ("composeId", "sourceType", "customGitUrl", "customGitBranch", "composePath")
                }
            )
        )

    compose_id = current["composeId"]
    dokploy("compose.update", {"composeId": compose_id, "customGitBranch": tag})
    dokploy(
        "compose.deploy",
        {"composeId": compose_id, "title": f"Mem0 GitHub Actions release {tag}", "freshVolumes": False},
    )
    print(f"Dokploy deployment queued for {tag}.", flush=True)
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        time.sleep(10)
        deployed = dokploy("compose.one", composeId=compose_id)
        if deployed["composeStatus"] == "error":
            raise RuntimeError(f"Dokploy failed. The previous source and Compose file are in {previous}.")
        if verify_live_release(tag, revision, deployed):
            return
    raise TimeoutError(f"Dokploy did not become healthy. Rollback files are in {previous}.")


def main() -> None:
    command = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    match = RELEASE.fullmatch(command)
    if command != "probe" and match is None:
        raise ValueError("This key accepts only a Mem0 production release or connectivity probe.")

    state = json.loads((ROOT / "dokploy.json").read_text())
    current = dokploy("compose.one", composeId=state["composeId"])
    if current["sourceType"] != "git" or current["customGitUrl"] != REPO or current["composePath"] != "./" + COMPOSE:
        raise ValueError("Dokploy is not configured for the Mem0 fork release.")
    if command == "probe":
        print("Mem0 deployment endpoint is ready.")
        return
    with (ROOT / "releases" / ".github-release.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        send_release(*match.groups(), current)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Mem0 release failed: {error}")
