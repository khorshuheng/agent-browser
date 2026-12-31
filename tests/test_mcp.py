"""The MCP interface served next to the HTTP API on the same port.

These tests connect a real MCP client (streamable HTTP) to the same uvicorn
server the HTTP tests use, so both interfaces are exercised against one
browser. The client is entered and exited inside the test body: anyio cancel
scopes are task-bound, and pytest-asyncio finalizes fixtures in a different
task than the test.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from mcp import Client
from mcp.types import CallToolResult

EXPECTED_TOOLS = {
    "health",
    "actions_catalog",
    "list_tabs",
    "new_tab",
    "close_tab",
    "focus_tab",
    "snapshot",
    "challenge",
    "act",
    "batch",
    "get_dialog",
    "handle_dialog",
    "events",
    "restart_browser",
}


@asynccontextmanager
async def connect(server_url: str) -> AsyncIterator[Client]:
    async with Client(f"{server_url}/mcp") as client:
        yield client


def payload(result: CallToolResult) -> dict[str, Any]:
    """The tool's data, from structured content or the JSON text fallback."""
    assert not result.is_error, result.content
    if result.structured_content is not None:
        return result.structured_content
    assert result.content, "tool returned no content"
    return json.loads(result.content[0].text)


def find_node(snap: dict[str, Any], *, role: str, name: str) -> dict[str, Any]:
    for node in snap.get("nodes", []):
        if node.get("role") == role and name in (node.get("name") or "").lower():
            return node
    raise AssertionError(f"no {role} named {name!r} in snapshot: {snap}")


async def test_mcp_lists_tools(server_url: str) -> None:
    async with connect(server_url) as mcp:
        tools = await mcp.list_tools()
    names = {tool.name for tool in tools.tools}
    assert EXPECTED_TOOLS <= names, f"missing: {EXPECTED_TOOLS - names}"


async def test_mcp_health(server_url: str, backend: str) -> None:
    async with connect(server_url) as mcp:
        body = payload(await mcp.call_tool("health", {}))
    assert body["ok"] is True, body
    assert body["browser"]["backend"] == backend


async def test_mcp_navigate_snapshot_and_act(server_url: str, web_server: str) -> None:
    async with connect(server_url) as mcp:
        out = payload(
            await mcp.call_tool(
                "batch",
                {
                    "commands": [
                        {"action": "navigate", "url": f"{web_server}/form.html"},
                    ]
                },
            )
        )
        assert out["results"][0]["ok"] is True, out

        snap = payload(await mcp.call_tool("snapshot", {}))
        assert snap["url"].endswith("/form.html"), snap.get("url")
        email = find_node(snap, role="textbox", name="email")
        submit = find_node(snap, role="button", name="create account")

        # Act on refs from the MCP snapshot, like an MCP client would.
        out = payload(
            await mcp.call_tool(
                "batch",
                {
                    "commands": [
                        {"action": "fill", "ref": email["ref"], "value": "agent@example.com"},
                        {"action": "click", "ref": submit["ref"]},
                    ]
                },
            )
        )
        assert all(result["ok"] for result in out["results"]), out

        snap = payload(await mcp.call_tool("snapshot", {}))
        assert snap["title"] == "Submitted", snap.get("title")


async def test_mcp_unknown_tab_is_a_tool_error(server_url: str) -> None:
    async with connect(server_url) as mcp:
        result = await mcp.call_tool("snapshot", {"tab_id": "t-missing"})
    assert result.is_error is True
    assert "unknown tab" in result.content[0].text


async def test_mcp_events_tool(server_url: str, web_server: str) -> None:
    async with connect(server_url) as mcp:
        payload(
            await mcp.call_tool(
                "batch",
                {"commands": [{"action": "navigate", "url": f"{web_server}/list.html"}]},
            )
        )
        out = payload(await mcp.call_tool("events", {"types": "navigation"}))
    assert out["order"] == "newest_first"
    assert any(event["type"] == "navigation" for event in out["events"]), out


async def test_mcp_and_http_share_one_browser(server_url: str, client: httpx.AsyncClient) -> None:
    """A tab opened over MCP is visible over HTTP, and closed again."""
    async with connect(server_url) as mcp:
        created = payload(await mcp.call_tool("new_tab", {"url": "about:blank"}))
        tab_id = created["id"]

        response = await client.get("/tabs")
        assert response.status_code == 200
        http_ids = {tab["id"] for tab in response.json()["tabs"]}
        assert tab_id in http_ids

        payload(await mcp.call_tool("close_tab", {"tab_id": tab_id}))

    response = await client.get("/tabs")
    http_ids = {tab["id"] for tab in response.json()["tabs"]}
    assert tab_id not in http_ids


async def test_mcp_failed_action_is_data_not_a_transport_error(server_url: str) -> None:
    # A stale/unknown ref is a command-level failure: HTTP 200 with ok:false,
    # so over MCP it is data in the result, not a tool error.
    async with connect(server_url) as mcp:
        result = await mcp.call_tool("act", {"command": {"action": "click", "ref": "e999"}})
    out = payload(result)
    assert out["ok"] is False


async def test_mcp_events_rejects_out_of_range_params(server_url: str) -> None:
    """HTTP validates these ranges with 422; MCP must reject them, not mis-slice."""
    async with connect(server_url) as mcp:
        for args in (
            {"tail": 0},
            {"tail": -2},
            {"limit": 0},
            {"limit": -1},
            {"limit": 10**9},
            {"cursor": -5},
            {"cursor": 0, "limit": -1},
        ):
            result = await mcp.call_tool("events", args)
            assert result.is_error is True, f"{args} was accepted: {result.content}"
            assert "validation error" in result.content[0].text


async def test_mcp_snapshot_rejects_out_of_range_max_nodes(server_url: str) -> None:
    """HTTP caps maxNodes to 1..2000; MCP must not silently mis-slice either."""
    async with connect(server_url) as mcp:
        for max_nodes in (0, -5, 10**9):
            result = await mcp.call_tool("snapshot", {"max_nodes": max_nodes})
            assert result.is_error is True, f"max_nodes={max_nodes} was accepted"
            assert "validation error" in result.content[0].text


async def test_mcp_act_honors_command_control_keys(server_url: str, web_server: str) -> None:
    """An HTTP act body ported into `command` keeps its control keys (parity)."""
    async with connect(server_url) as mcp:
        # command-embedded observe=never: no trailing snapshot, like HTTP
        out = payload(
            await mcp.call_tool(
                "act",
                {
                    "command": {
                        "action": "navigate",
                        "url": f"{web_server}/form.html",
                        "observe": "never",
                    }
                },
            )
        )
        assert out["ok"] is True, out
        assert "snapshot" not in out

        # an explicit parameter wins over the command key
        out = payload(
            await mcp.call_tool(
                "act",
                {
                    "command": {"action": "reload", "observe": "never"},
                    "observe": "always",
                },
            )
        )
        assert out["ok"] is True, out
        assert "snapshot" in out


async def test_mcp_artifact_path_is_relative_and_fetchable(
    server_url: str, client: httpx.AsyncClient, web_server: str
) -> None:
    """Artifact paths are relative to the server base URL, exactly like HTTP."""
    async with connect(server_url) as mcp:
        out = payload(
            await mcp.call_tool(
                "batch",
                {
                    "commands": [
                        {"action": "navigate", "url": f"{web_server}/form.html"},
                        {"action": "screenshot"},
                    ]
                },
            )
        )
    artifact = out["results"][1]["result"]["artifact"]
    assert artifact.startswith("/artifacts/"), artifact
    response = await client.get(artifact)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/")


def test_mcp_refuses_wildcard_bind_unless_allowed() -> None:
    """A wildcard bind must not silently disable DNS-rebinding protection."""
    from agent_browser.config import BrowserOptions, CdpOptions, ServerOptions
    from agent_browser.server import create_app

    browser = BrowserOptions(
        backend="cdp", cdp=CdpOptions(cdp_url="http://127.0.0.1:1", share=False)
    )
    with pytest.raises(RuntimeError, match="wildcard"):
        create_app(ServerOptions(host="0.0.0.0", browser=browser))
    app = create_app(ServerOptions(host="0.0.0.0", browser=browser, mcp_allow_wildcard=True))
    assert app.state.mcp is not None
