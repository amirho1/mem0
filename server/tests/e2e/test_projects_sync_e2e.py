"""Playwright end-to-end tests for Mem0 dashboard project GitHub synchronization."""

import json
import os
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

REPO_ROOT = Path(__file__).resolve().parents[3]
DASHBOARD_DIR = REPO_ROOT / "server" / "dashboard"
RUNTIME_IMAGE = os.environ.get("MEM0_TEST_RUNTIME_IMAGE", "mem0-production-runtime:2.2.1-projects-3")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def wait_http(url: str, timeout: float = 45.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with NO_PROXY_OPENER.open(url, timeout=2) as resp:
                if resp.status < 500:
                    return
        except Exception:
            time.sleep(0.3)
    raise TimeoutError(f"Service did not become ready at {url}")


def set_github_mode(api_url: str, mode: str) -> None:
    req = urllib.request.Request(
        f"{api_url}/_test/mode",
        data=json.dumps({"mode": mode}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with NO_PROXY_OPENER.open(req, timeout=5) as resp:
        assert resp.status == 200


@pytest.fixture(scope="module")
def e2e_stack(tmp_path_factory):
    log_dir = tmp_path_factory.mktemp("e2e_logs")
    api_port = free_port()
    dash_port = free_port()
    api_url = f"http://127.0.0.1:{api_port}"
    dash_url = f"http://127.0.0.1:{dash_port}"
    container_name = f"mem0-e2e-backend-{api_port}"
    backend_log = (log_dir / "backend.log").open("w")
    dash_log = (log_dir / "dashboard.log").open("w")

    backend = subprocess.Popen(
        [
            "docker",
            "run",
            "--rm",
            "--name",
            container_name,
            "-w",
            "/src",
            "-p",
            f"127.0.0.1:{api_port}:8000",
            "-v",
            f"{REPO_ROOT / 'server'}:/src:ro",
            "-e",
            "PYTHONPATH=/src:/src/deploy/production:/app",
            "--entrypoint",
            "python",
            RUNTIME_IMAGE,
            "/src/tests/e2e/e2e_backend.py",
        ],
        stdout=backend_log,
        stderr=subprocess.STDOUT,
        text=True,
    )

    env = {
        key: val
        for key, val in os.environ.items()
        if key.lower() not in {"http_proxy", "https_proxy", "all_proxy"}
    }
    env.update(
        {
            "NEXT_PUBLIC_API_URL": api_url,
            "API_INTERNAL_URL": api_url,
            "NEXT_TELEMETRY_DISABLED": "1",
            "PORT": str(dash_port),
            "NO_PROXY": "127.0.0.1,localhost",
            "NODE_OPTIONS": "--no-experimental-strip-types",
        }
    )
    dashboard = subprocess.Popen(
        ["pnpm", "exec", "next", "dev", "-H", "127.0.0.1", "-p", str(dash_port)],
        cwd=DASHBOARD_DIR,
        env=env,
        stdout=dash_log,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        wait_http(f"{api_url}/auth/setup-status", timeout=30)
        wait_http(f"{dash_url}/api/health", timeout=60)
        assert dashboard.poll() is None, (log_dir / "dashboard.log").read_text()
        yield {"api_url": api_url, "dash_url": dash_url, "log_dir": log_dir}
    finally:
        dashboard.terminate()
        try:
            dashboard.wait(timeout=10)
        except subprocess.TimeoutExpired:
            dashboard.kill()
        subprocess.run(["docker", "rm", "-f", container_name], check=False, capture_output=True)
        backend.terminate()
        try:
            backend.wait(timeout=5)
        except subprocess.TimeoutExpired:
            backend.kill()
        backend_log.close()
        dash_log.close()


def test_dashboard_project_sync_success_errors_and_preservation(e2e_stack):
    api_url = e2e_stack["api_url"]
    dash_url = e2e_stack["dash_url"]

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True, args=["--no-proxy-server"])
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(f"{dash_url}/login", wait_until="networkidle")
            page.get_by_label("Email").fill("admin@example.com")
            page.get_by_label("Password").fill("password123")
            page.get_by_role("button", name="Sign in").click()
            page.wait_for_url("**/dashboard/**")

            page.goto(f"{dash_url}/dashboard/projects", wait_until="networkidle")
            page.get_by_role("button", name="New project").click()
            page.get_by_label("Name").fill("E2E Sync Project")
            page.get_by_role("button", name="Create project").click()
            expect(page.get_by_role("tab", name="Project settings")).to_be_visible()

            page.get_by_role("tab", name="Project settings").click()
            page.get_by_label("Repository").fill("owner/repo")
            page.get_by_label("Branch").fill("main")
            page.get_by_label("Files and directories").fill(".")
            page.get_by_role("button", name="Save project").click()
            expect(page.get_by_role("button", name="Sync saved repository")).to_be_enabled()

            # 1. Successful sync registers assets and indexes knowledge.
            set_github_mode(api_url, "success_v1")
            page.get_by_role("button", name="Sync saved repository").click()
            status_region = page.locator('[role="status"]').filter(has_text="Synchronization")
            expect(status_region).to_contain_text("Synchronization completed", timeout=15000)
            expect(status_region).to_contain_text("1 knowledge file indexed · 1 asset registered")
            expect(page.get_by_text("logo.png", exact=True)).to_be_visible()

            page.get_by_role("tab", name="Memories").click()
            expect(page.get_by_text("Initial documentation chunk.")).to_be_visible(timeout=10000)

            # 2. Actionable error messages and preservation of assets & memories.
            page.get_by_role("tab", name="Project settings").click()
            for mode, expected_error in (
                ("empty_409", "This GitHub repository is empty and has no commits yet."),
                ("bad_auth_401", "GitHub authentication failed (HTTP 401)."),
                ("forbidden_403", "GitHub denied permission for this repository (HTTP 403)."),
                ("missing_branch_422", "GitHub could not find the configured branch or ref"),
                ("missing_repo_404", "GitHub could not find this repository"),
                ("malformed_json", "GitHub returned an invalid or malformed JSON response."),
            ):
                set_github_mode(api_url, mode)
                page.get_by_role("button", name="Sync saved repository").click()
                expect(status_region).to_contain_text("Synchronization failed", timeout=15000)
                expect(status_region).to_contain_text(expected_error, timeout=15000)
                expect(page.get_by_text("logo.png", exact=True)).to_be_visible()

            # Verify existing indexed memory was preserved across all failed sync attempts.
            page.get_by_role("tab", name="Memories").click()
            expect(page.get_by_text("Initial documentation chunk.")).to_be_visible(timeout=10000)

            # 3. Transient outage recovers via retry and updates indexed memory.
            page.get_by_role("tab", name="Project settings").click()
            set_github_mode(api_url, "outage_502_then_ok")
            page.get_by_role("button", name="Sync saved repository").click()
            expect(status_region).to_contain_text("Synchronization completed", timeout=15000)
            page.get_by_role("tab", name="Memories").click()
            expect(page.get_by_text("Updated documentation chunk after recovery.")).to_be_visible(timeout=10000)
        finally:
            browser.close()
