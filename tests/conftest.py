from __future__ import annotations

import asyncio
import functools
import os
import shutil
import subprocess
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from agent_browser.config import (
    BrowserOptions,
    CamoufoxOptions,
    CdpOptions,
    ServerOptions,
)
from agent_browser.server import create_app

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def web_server() -> str:
    handler = functools.partial(SimpleHTTPRequestHandler, directory=FIXTURES)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        thread.join(timeout=2)


def _find_chrome() -> str | None:
    """Locate a Chrome/Chromium binary, or None when there is none."""
    candidates = [os.environ.get("CHROME_BIN")]
    candidates += [
        shutil.which(name)
        for name in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser")
    ]
    candidates += [
        "/opt/google/chrome/chrome",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


@pytest.fixture(scope="session")
def cdp_chrome(tmp_path_factory: pytest.TempPathFactory) -> str:
    """A scratch headless Chrome with CDP enabled; skips when none is available.

    ``--remote-debugging-port=0`` lets Chrome pick a free port and write it to
    ``DevToolsActivePort`` inside the profile, so parallel runs never collide.
    The CDP lane is always headless: SMOKE_HEADED only affects Camoucat.
    """
    binary = _find_chrome()
    if binary is None:
        pytest.skip("no Chrome/Chromium binary found; set CHROME_BIN to run the CDP lane")
    profile = tmp_path_factory.mktemp("cdp-chrome")
    port_file = profile / "DevToolsActivePort"
    process = subprocess.Popen(
        [
            binary,
            "--headless=new",
            "--remote-debugging-port=0",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        port = None
        for _ in range(200):
            if port_file.exists():
                # The file can exist before Chrome finishes writing it.
                lines = port_file.read_text(encoding="utf-8").splitlines()
                if lines and lines[0].isdigit():
                    port = lines[0]
                    break
            if process.poll() is not None:
                pytest.skip(f"Chrome exited during startup (code {process.returncode})")
            time.sleep(0.1)
        if port is None:
            pytest.skip("Chrome did not expose a CDP port within 20s")
        yield f"http://127.0.0.1:{port}"
    finally:
        try:
            process.terminate()
        except ProcessLookupError:
            pass  # already reaped by poll() on the skip path
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()


@pytest.fixture(scope="session", params=["camoufox", "cdp"])
def browser_options(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
) -> ServerOptions:
    if request.param == "cdp":
        # Lazy: the camoufox lane must not depend on a Chrome being installed.
        cdp_chrome = request.getfixturevalue("cdp_chrome")
        # share=False on purpose: this lane exercises direct attach (and avoids
        # the fixed default share port colliding with a running server); the
        # shared-websocket mode has its own tests in test_cdp_share.py.
        return ServerOptions(
            browser=BrowserOptions(backend="cdp", cdp=CdpOptions(cdp_url=cdp_chrome, share=False)),
            settle_ms=60,
            dialog_timeout_ms=2_000,
        )
    profile = tmp_path_factory.mktemp("camoufox") / "profile"
    headed = os.environ.get("SMOKE_HEADED") == "1"
    return ServerOptions(
        browser=BrowserOptions(
            camoufox=CamoufoxOptions(profile=profile, headless=not headed, os="linux")
        ),
        settle_ms=60,
        dialog_timeout_ms=2_000,
    )


@pytest.fixture(scope="session")
def backend(browser_options: ServerOptions) -> str:
    return browser_options.browser.backend


@pytest.fixture(scope="session")
def app(browser_options: ServerOptions) -> Any:
    return create_app(browser_options)


@pytest.fixture(scope="session")
async def server_url(app: Any) -> str:
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        loop="asyncio",
        log_level="warning",
        lifespan="on",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(2400):
            if server.started:
                break
            if task.done():
                await task
            await asyncio.sleep(0.05)
        if not server.started:
            raise RuntimeError("server did not start within 120s")
        sockets = server.servers[0].sockets
        port = sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=30)
        except asyncio.TimeoutError:
            task.cancel()


@pytest.fixture
async def client(server_url: str) -> httpx.AsyncClient:
    async with httpx.AsyncClient(base_url=server_url, timeout=60) as http:
        yield http
