"""Tests for the CDP share proxy: one approved upstream connection, many clients.

The unit lane runs against a scripted fake Chrome; the integration lane runs
against a real (headless) Chrome through Playwright, and the server lane
exercises the full wiring — /health reporting and /browser/restart re-attaches
reusing the single upstream connection.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, WebSocket
from playwright.async_api import async_playwright
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

from agent_browser.cdp_share import PROXY_ID_BASE, CdpShareProxy
from agent_browser.config import BrowserOptions, CdpOptions, ServerOptions
from agent_browser.server import create_app

WS_KWARGS = {"compression": None, "max_size": None, "ping_interval": None, "proxy": None}


@asynccontextmanager
async def _run_uvicorn(app: FastAPI) -> AsyncIterator[tuple[str, int]]:
    """Serve an app on an ephemeral port, the way conftest's server_url does."""
    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, loop="asyncio", log_level="warning", lifespan="on"
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(400):
            if server.started:
                break
            if task.done():
                await task
            await asyncio.sleep(0.05)
        if not server.started:
            raise RuntimeError("server did not start within 20s")
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}", port
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=30)
        except asyncio.TimeoutError:
            task.cancel()


class FakeChrome:
    """A scripted stand-in for Chrome's remote debugging endpoint.

    Speaks just enough CDP: answers commands with empty results, emits a
    ``Target.attachedToTarget`` event (session ``S1``) when auto-attach is
    enabled, and records everything so tests can assert on connection counts
    and cleanup commands.
    """

    def __init__(self) -> None:
        self.port = 0
        self.connections = 0
        self.version_fetches = 0
        self.commands: list[dict[str, Any]] = []
        self.detached: list[str] = []
        self.auto_attach_values: list[bool] = []
        self.current_ws: WebSocket | None = None
        self.app = FastAPI()
        state = self

        @self.app.get("/json/version")
        async def version() -> dict[str, Any]:
            state.version_fetches += 1
            return {
                "Browser": "Fake/1.0",
                "webSocketDebuggerUrl": f"ws://127.0.0.1:{state.port}/devtools/browser/fake",
            }

        @self.app.websocket("/devtools/browser/{target_id}")
        async def browser_ws(ws: WebSocket, target_id: str) -> None:
            await ws.accept()
            state.connections += 1
            state.current_ws = ws
            try:
                while True:
                    message = json.loads(await ws.receive_text())
                    state.commands.append(message)
                    method = message.get("method")
                    if not isinstance(message.get("id"), int):
                        continue
                    result: dict[str, Any] = {}
                    if method == "Browser.getVersion":
                        result = {"product": "Chrome/159.0.0.0", "protocolVersion": "1.3"}
                    enabled = None
                    if method == "Target.setAutoAttach":
                        enabled = bool((message.get("params") or {}).get("autoAttach"))
                        state.auto_attach_values.append(enabled)
                    elif method == "Target.detachFromTarget":
                        state.detached.append((message.get("params") or {}).get("sessionId"))
                    await ws.send_json({"id": message["id"], "result": result})
                    if enabled:
                        await ws.send_json(
                            {
                                "method": "Target.attachedToTarget",
                                "params": {
                                    "sessionId": "S1",
                                    "targetInfo": {
                                        "targetId": "T1",
                                        "type": "page",
                                        "title": "",
                                        "url": "about:blank",
                                        "attached": True,
                                    },
                                    "waitingForDebugger": False,
                                },
                            }
                        )
            except Exception:  # noqa: BLE001 - the client going away ends the loop
                pass

    async def drop_upstream(self) -> None:
        if self.current_ws is not None:
            await self.current_ws.close()


@asynccontextmanager
async def _proxy(cdp_url: str) -> AsyncIterator[CdpShareProxy]:
    proxy = CdpShareProxy(cdp_url, port=0)
    await proxy.start()
    try:
        yield proxy
    finally:
        await proxy.stop()


@asynccontextmanager
async def _downstream(port: int) -> AsyncIterator[Any]:
    async with ws_connect(f"ws://127.0.0.1:{port}/devtools/browser", **WS_KWARGS) as ws:
        yield ws


async def _wait_for(predicate: Any, timeout: float = 10.0) -> None:
    for _ in range(int(timeout / 0.05)):
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met within timeout")


async def _get_version(ws: Any, message_id: int = 1) -> dict[str, Any]:
    await ws.send(json.dumps({"id": message_id, "method": "Browser.getVersion"}))
    return json.loads(await ws.recv())


# -- unit lane: scripted fake Chrome -----------------------------------------


def test_hot_path_skips_parsing_common_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    """The per-frame pre-filters keep common traffic out of json.loads."""
    import agent_browser.cdp_share as share_module

    real_loads = json.loads
    parsed: list[Any] = []

    def counting_loads(frame: Any) -> Any:
        parsed.append(frame)
        return real_loads(frame)

    monkeypatch.setattr(share_module.json, "loads", counting_loads)
    proxy = CdpShareProxy("http://127.0.0.1:1", port=0)

    # Common traffic needs no bookkeeping, so it is never parsed.
    assert proxy._track_upstream_frame('{"method":"Page.frameNavigated","params":{}}') is False
    assert proxy._track_upstream_frame('{"id":7,"result":{"data":"..."}}') is False
    proxy._track_downstream_frame('{"id":3,"method":"Runtime.evaluate","params":{}}')
    proxy._track_downstream_frame('{"id":4,"method":"Target.setAutoAttach","params":{}}')
    assert parsed == []

    # Frames that carry bookkeeping still get parsed and handled.
    assert proxy._track_upstream_frame('{"id":1000000000,"result":{}}') is True
    proxy._track_upstream_frame('{"method":"Target.attachedToTarget","params":{"sessionId":"S9"}}')
    assert "S9" in proxy._live_sessions
    proxy._track_downstream_frame('{"id":5,"method":"Target.attachToTarget","params":{}}')
    assert 5 in proxy._attach_ids
    # Binary frames bypass the pre-filter and are parsed as before.
    proxy._track_upstream_frame(b'{"method":"Target.attachedToTarget","params":{"sessionId":"SB"}}')
    assert "SB" in proxy._live_sessions
    assert len(parsed) == 4


async def test_reconnect_reuses_one_upstream_connection() -> None:
    fake = FakeChrome()
    async with _run_uvicorn(fake.app) as (base_url, port):
        fake.port = port
        async with _proxy(base_url) as proxy:
            async with _downstream(proxy.port) as ws:
                response = await _get_version(ws)
                assert response["result"]["product"] == "Chrome/159.0.0.0"
                await ws.send(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "Target.setAutoAttach",
                            "params": {
                                "autoAttach": True,
                                "waitForDebuggerOnStart": True,
                                "flatten": True,
                            },
                        }
                    )
                )
                assert json.loads(await ws.recv())["id"] == 2
                event = json.loads(await ws.recv())
                assert event["method"] == "Target.attachedToTarget"
                assert event["params"]["sessionId"] == "S1"

            # The client left: cleanup disables auto-attach and detaches S1,
            # but the upstream connection itself stays open.
            await _wait_for(lambda: fake.detached == ["S1"])
            assert fake.auto_attach_values == [True, False]
            assert proxy.status()["upstream"] == "connected"
            assert proxy.status()["liveSessions"] == 0

            # A second client reuses the same upstream connection.
            async with _downstream(proxy.port) as ws:
                response = await _get_version(ws)
                assert response["result"]["product"] == "Chrome/159.0.0.0"
            assert fake.connections == 1
            assert proxy.status()["upstreamConnects"] == 1


async def test_concurrent_second_downstream_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_browser.cdp_share.DOWNSTREAM_HANDOFF_TIMEOUT_S", 0.2)
    fake = FakeChrome()
    async with _run_uvicorn(fake.app) as (base_url, port):
        fake.port = port
        async with _proxy(base_url) as proxy:
            async with _downstream(proxy.port) as first:
                await _get_version(first)
                with pytest.raises(ConnectionClosed) as caught:
                    async with _downstream(proxy.port) as second:
                        await second.recv()
                assert caught.value.rcvd is not None and caught.value.rcvd.code == 1013
                # The first client is unaffected.
                response = await _get_version(first, message_id=9)
                assert response["id"] == 9
            assert fake.connections == 1


async def test_upstream_drop_closes_downstream_and_next_client_reconnects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_browser.cdp_share.RECONNECT_COOLDOWN_S", 0.1)
    fake = FakeChrome()
    async with _run_uvicorn(fake.app) as (base_url, port):
        fake.port = port
        async with _proxy(base_url) as proxy:
            async with _downstream(proxy.port) as ws:
                await _get_version(ws)
                await fake.drop_upstream()
                with pytest.raises(ConnectionClosed):
                    await ws.recv()
            await _wait_for(lambda: proxy.status()["upstream"] == "disconnected")

            # The next client triggers a fresh upstream connection.
            async with _downstream(proxy.port) as ws:
                response = await _get_version(ws)
                assert response["result"]["product"] == "Chrome/159.0.0.0"
            assert fake.connections == 2
            assert proxy.status()["upstreamConnects"] == 2


async def test_proxy_initiated_responses_are_never_forwarded() -> None:
    fake = FakeChrome()
    async with _run_uvicorn(fake.app) as (base_url, port):
        fake.port = port
        async with _proxy(base_url) as proxy:
            async with _downstream(proxy.port) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "id": 2,
                            "method": "Target.setAutoAttach",
                            "params": {"autoAttach": True, "flatten": True},
                        }
                    )
                )
                await ws.recv()
                await ws.recv()  # the attachedToTarget event
            await _wait_for(lambda: fake.detached == ["S1"])

            async with _downstream(proxy.port) as ws:
                response = await _get_version(ws, message_id=7)
                assert response["id"] == 7
                # No cleanup response (proxy ids) may leak to this client.
                try:
                    leaked = await asyncio.wait_for(ws.recv(), timeout=0.5)
                except asyncio.TimeoutError:
                    leaked = None
                if leaked is not None:
                    message = json.loads(leaked)
                    assert not (
                        isinstance(message.get("id"), int) and message["id"] >= PROXY_ID_BASE
                    ), f"proxy response leaked downstream: {message}"


async def test_ws_cdp_url_skips_the_http_lookup() -> None:
    fake = FakeChrome()
    async with _run_uvicorn(fake.app) as (base_url, port):
        fake.port = port
        async with httpx.AsyncClient() as http:
            ws_url = (await http.get(f"{base_url}/json/version")).json()["webSocketDebuggerUrl"]
        fetches_before = fake.version_fetches  # the test's own lookup above
        async with _proxy(ws_url) as proxy:
            async with _downstream(proxy.port) as ws:
                response = await _get_version(ws)
                assert response["result"]["product"] == "Chrome/159.0.0.0"
            assert fake.connections == 1
            assert fake.version_fetches == fetches_before  # no HTTP lookup by the proxy
            assert proxy.status()["upstreamUrl"] == ws_url


async def test_ws_cdp_url_without_path_is_rejected() -> None:
    proxy = CdpShareProxy("ws://127.0.0.1:9222", port=0)
    with pytest.raises(ValueError, match="webSocketDebuggerUrl"):
        await proxy._discover_ws_url()


# -- integration lane: real headless Chrome through Playwright ----------------


async def test_playwright_reconnects_through_the_proxy(cdp_chrome: str, web_server: str) -> None:
    async with _proxy(cdp_chrome) as proxy:
        url = f"ws://127.0.0.1:{proxy.port}/devtools/browser"
        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(url, timeout=30_000)
            assert browser.version
            context = browser.contexts[0]
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(f"{web_server}/list.html")
            assert await page.title()
            await browser.close()

        # The client left; the approved upstream connection must survive it.
        await _wait_for(lambda: proxy.status()["downstreamConnected"] is False)
        assert proxy.status()["upstream"] == "connected"
        assert proxy.status()["upstreamConnects"] == 1

        # A whole new Playwright session re-attaches through the same upstream.
        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(url, timeout=30_000)
            pages = browser.contexts[0].pages
            assert pages, "Chrome kept its tabs across the re-attach"
            await browser.close()
        assert proxy.status()["upstream"] == "connected"
        assert proxy.status()["upstreamConnects"] == 1


async def test_playwright_through_proxy_with_ws_cdp_url(cdp_chrome: str) -> None:
    async with httpx.AsyncClient() as http:
        ws_url = (await http.get(f"{cdp_chrome}/json/version")).json()["webSocketDebuggerUrl"]
    async with _proxy(ws_url) as proxy:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(
                f"ws://127.0.0.1:{proxy.port}/devtools/browser", timeout=30_000
            )
            assert browser.version
            await browser.close()
        assert proxy.status()["upstream"] == "connected"
        assert proxy.status()["upstreamConnects"] == 1
        assert proxy.status()["upstreamUrl"] == ws_url


# -- server lane: full wiring --------------------------------------------------


async def test_server_share_mode_health_and_restart(cdp_chrome: str) -> None:
    """Share mode is the default: no share=True needed, restart reuses upstream."""
    options = ServerOptions(
        browser=BrowserOptions(backend="cdp", cdp=CdpOptions(cdp_url=cdp_chrome, share_port=0)),
        settle_ms=60,
        dialog_timeout_ms=2_000,
    )
    app = create_app(options)
    async with _run_uvicorn(app) as (base_url, _port):
        async with httpx.AsyncClient(base_url=base_url, timeout=60) as client:
            health = (await client.get("/health")).json()
            assert health["ok"] is True, health
            share = health["browser"]["cdpShare"]
            assert share["upstream"] == "connected"
            assert share["downstreamConnected"] is True
            assert share["upstreamConnects"] == 1

            # A restart re-attaches through the proxy: same upstream connection.
            response = await client.post("/browser/restart")
            assert response.status_code == 200, response.text
            health = (await client.get("/health")).json()
            assert health["ok"] is True, health
            assert health["browser"]["cdpShare"]["upstream"] == "connected"
            assert health["browser"]["cdpShare"]["upstreamConnects"] == 1

            # And the browser genuinely works through the proxy.
            snapshot = (await client.get("/tabs/default/snapshot")).json()
            assert "nodes" in snapshot


async def test_server_accepts_ws_cdp_url_without_share(cdp_chrome: str) -> None:
    """The plain cdp backend passes a ws:// cdp_url straight to Playwright."""
    async with httpx.AsyncClient() as http:
        ws_url = (await http.get(f"{cdp_chrome}/json/version")).json()["webSocketDebuggerUrl"]
    options = ServerOptions(
        browser=BrowserOptions(backend="cdp", cdp=CdpOptions(cdp_url=ws_url, share=False)),
        settle_ms=60,
        dialog_timeout_ms=2_000,
    )
    app = create_app(options)
    async with _run_uvicorn(app) as (base_url, _port):
        async with httpx.AsyncClient(base_url=base_url, timeout=60) as client:
            health = (await client.get("/health")).json()
            assert health["ok"] is True, health
            assert health["browser"]["cdpUrl"] == ws_url
            assert "cdpShare" not in health["browser"]
