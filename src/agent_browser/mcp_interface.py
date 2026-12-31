"""MCP interface, served by the same process and port as the HTTP API.

``create_app`` (server.py) mounts the streamable-HTTP endpoint built here at
``/mcp``, so an MCP client and an HTTP client drive one and the same browser
through the same Manager/Executor. Tools mirror the HTTP routes one-to-one.

Errors the HTTP layer maps to status codes are raised as
:class:`ToolError` here, so the MCP client receives the message with
``isError: true`` instead of a masked crash.
"""

from __future__ import annotations

import asyncio
import functools
import importlib.metadata
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.applications import Starlette

from .actions import ActionError, list_actions
from .browser import BrowserLaunchError
from .config import ServerOptions
from .errors import BROWSER_CLOSED_HINT, BrowserUnavailable, is_closed_error
from .event_filters import (
    level_set,
    matches,
    parse_exclude,
    parse_levels,
    parse_status_filter,
    parse_types,
)
from .events import Event, frame
from .executor import Executor
from .manager import Manager, UnknownTab, resolve_tab

if TYPE_CHECKING:
    from .server import ArtifactStore

log = logging.getLogger(__name__)

MCP_PATH = "/mcp"

#: Bind addresses that listen on every interface. DNS-rebinding protection
#: cannot be configured for them (the Host header cannot be enumerated), so
#: the MCP endpoint refuses them unless explicitly allowed.
WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::"})

# Keep in sync with the HTTP layer (server.py).
MAX_BATCH = 500
DEFAULT_TAIL = 100

F = TypeVar("F", bound=Callable[..., Awaitable[Any]])


def _version() -> str:
    try:
        return importlib.metadata.version("agent-browser")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"


def _opt_int(value: Any) -> int | None:
    """Mirror of the HTTP layer's optional-int coercion for command keys."""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_tool_error(error: Exception) -> ToolError:
    """Translate an internal error into the message an MCP client should see."""
    if isinstance(error, UnknownTab):
        return ToolError(f"unknown tab {error.args[0]!r}")
    if isinstance(error, BrowserUnavailable):
        return ToolError(f"{error}\nhint: {BROWSER_CLOSED_HINT}")
    if isinstance(error, ActionError):
        message = f"{error} [code: {error.code}]"
        if error.details:
            message += f"\ndetails: {error.details}"
        return ToolError(message)
    if isinstance(error, BrowserLaunchError):
        return ToolError(f"browser launch failed: {error}")
    if is_closed_error(error):
        return ToolError(f"the browser is closed: {error}\nhint: {BROWSER_CLOSED_HINT}")
    return ToolError(f"{type(error).__name__}: {error}")


def _tool_errors(fn: F) -> F:
    """Raise anticipated failures as ToolError so clients see the message."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except ToolError:
            raise
        except Exception as error:  # noqa: BLE001 - translated for the MCP client
            raise _as_tool_error(error) from error

    return wrapper  # type: ignore[return-value]


def create_mcp_server(
    manager: Manager,
    executor: Executor,
    artifacts: ArtifactStore,
    options: ServerOptions,
) -> MCPServer:
    """Build the MCP server whose tools drive the given browser manager."""
    mcp = MCPServer(
        name="agent-browser",
        version=_version(),
        description=(
            "Control a real browser (headed Camoucat profile, or Chrome over CDP): "
            "tabs, accessibility snapshots, actions, dialogs and events."
        ),
        instructions=(
            "Call snapshot to get element refs, then act or batch with those refs. "
            "tab_id 'default' resolves to the most recent tab. "
            "If a call reports the browser closed, call restart_browser and retry. "
            "Screenshot bytes are stowed server-side; the result carries an "
            "'artifact' path relative to the server base URL (the URL you "
            "connected to, without /mcp) — fetch it over HTTP."
        ),
    )

    @mcp.tool(description="Browser state, version, tabs and pending dialogs (GET /health).")
    @_tool_errors
    async def health(challenges: bool = False) -> dict[str, Any]:
        """Set challenges=true to also probe each tab for bot challenges."""
        body = await manager.health()
        if challenges and body.get("ok"):
            tabs = list(manager.tabs.items())
            results = await asyncio.gather(
                *(tab.challenge() for _tab_id, tab in tabs),
                return_exceptions=True,
            )
            body["challenges"] = [
                {"tabId": tab_id, "challenge": result}
                for (tab_id, _tab), result in zip(tabs, results, strict=True)
                if result and not isinstance(result, Exception)
            ]
        return body

    @mcp.tool(
        description=(
            "The action vocabulary accepted by act/batch, with per-action "
            "parameters (GET /actions)."
        )
    )
    @_tool_errors
    async def actions_catalog() -> dict[str, Any]:
        return {"actions": list_actions()}

    @mcp.tool(description="List open tabs with url, title and pending dialog (GET /tabs).")
    @_tool_errors
    async def list_tabs() -> dict[str, Any]:
        return {"tabs": await manager.list_tabs(), "default": manager.mru_id}

    @mcp.tool(description="Open a new tab and return its id (POST /tabs).")
    @_tool_errors
    async def new_tab(url: str = "about:blank") -> dict[str, Any]:
        tab = await manager.new_tab(url)
        return {"id": tab.id, "url": tab.url, "title": await tab.title()}

    @mcp.tool(description="Close a tab by id (DELETE /tabs/{id}).")
    @_tool_errors
    async def close_tab(tab_id: str) -> dict[str, Any]:
        resolved = await manager.ensure_tab(tab_id)
        await manager.close_tab(resolved.id)
        return {"closed": resolved.id}

    @mcp.tool(description="Raise the headed window for a tab (POST /tabs/{id}/focus).")
    @_tool_errors
    async def focus_tab(tab_id: str = "default") -> dict[str, Any]:
        tab = await manager.focus_tab(tab_id)
        return {"focused": True, "id": tab.id, "url": tab.url}

    @mcp.tool(
        description=(
            "Compact accessibility tree with element refs for acting (GET /tabs/{id}/snapshot)."
        )
    )
    @_tool_errors
    async def snapshot(
        tab_id: str = "default",
        max_nodes: Annotated[int, Field(ge=1, le=2000)] = 250,
        scope: str | None = None,
        include_text: bool = True,
        roles: str | None = None,
        name_contains: str | None = None,
        text_contains: str | None = None,
        attr: str | None = None,
        after_ref: str | None = None,
    ) -> dict[str, Any]:
        tab = await manager.ensure_tab(tab_id)
        async with tab.lock:
            return await tab.snapshot(
                {
                    "maxNodes": max_nodes,
                    "scope": scope,
                    "includeText": include_text,
                    "roles": roles,
                    "nameContains": name_contains,
                    "textContains": text_contains,
                    "attr": attr,
                    "afterRef": after_ref,
                }
            )

    @mcp.tool(description="Detect a bot challenge or captcha on a tab (GET /tabs/{id}/challenge).")
    @_tool_errors
    async def challenge(tab_id: str = "default") -> dict[str, Any]:
        tab = await manager.ensure_tab(tab_id)
        return {"id": tab.id, "url": tab.url, "challenge": await tab.challenge()}

    @mcp.tool(
        description=(
            "Run one action on a tab (POST /tabs/{id}/act). `command` is the action "
            'body, e.g. {"action": "click", "ref": "e5"} or '
            '{"action": "navigate", "url": "https://example.com"}; see '
            "actions_catalog for the vocabulary. Refs come from snapshot. "
            "As over HTTP, command may also carry observe/events/format/settleMs; "
            "an explicit parameter wins over the command key."
        )
    )
    @_tool_errors
    async def act(
        tab_id: str = "default",
        command: dict[str, Any] | None = None,
        observe: str | None = None,
        events: str | None = None,
        format: str | None = None,
        settle_ms: int | None = None,
    ) -> dict[str, Any]:
        body = dict(command or {})
        tab = await resolve_tab(manager, tab_id)
        async with tab.lock:
            out = await executor.run(
                tab,
                [body],
                observe=observe or str(body.get("observe") or "auto"),
                events_mode=events or str(body.get("events") or "summary"),
                format=format or str(body.get("format") or "default"),
                settle_ms=(
                    settle_ms
                    if settle_ms is not None
                    else _opt_int(body.get("settleMs", body.get("settle_ms")))
                ),
                stop_on_error=True,
            )
        result = out["results"][0]
        payload: dict[str, Any] = {"cursor": out["cursor"], **result}
        if "snapshot" in out:
            payload["snapshot"] = out["snapshot"]
        if "challenge" in out:
            payload["challenge"] = out["challenge"]
            payload["hint"] = out["hint"]
        return artifacts.stow(payload)

    @mcp.tool(description="Run N actions on a tab and get N deltas (POST /tabs/{id}/batch).")
    @_tool_errors
    async def batch(
        tab_id: str = "default",
        commands: list[dict[str, Any]] | None = None,
        observe: str = "auto",
        events: str = "summary",
        format: str = "default",
        settle_ms: int | None = None,
        stop_on_error: bool = False,
        timeout_ms: int = 30_000,
    ) -> dict[str, Any]:
        commands = commands or []
        if len(commands) > MAX_BATCH:
            raise ToolError(f"too many commands ({len(commands)}); max {MAX_BATCH} per batch")
        tab = await resolve_tab(manager, tab_id)
        async with tab.lock:
            out = await executor.run(
                tab,
                commands,
                observe=observe,
                events_mode=events,
                format=format,
                settle_ms=settle_ms,
                stop_on_error=stop_on_error,
                timeout_ms=timeout_ms,
            )
        return artifacts.stow(out)

    @mcp.tool(description="Get the pending JavaScript dialog on a tab (GET /tabs/{id}/dialog).")
    @_tool_errors
    async def get_dialog(tab_id: str = "default") -> dict[str, Any]:
        tab = await manager.ensure_tab(tab_id)
        return {"id": tab.id, "dialog": tab.pending_dialog}

    @mcp.tool(description="Accept or dismiss a pending JavaScript dialog (POST /tabs/{id}/dialog).")
    @_tool_errors
    async def handle_dialog(
        tab_id: str = "default",
        accept: bool = True,
        prompt_text: str | None = None,
    ) -> dict[str, Any]:
        tab = await manager.ensure_tab(tab_id)
        async with tab.lock:
            return await tab.handle_dialog(accept=accept, prompt_text=prompt_text)

    @mcp.tool(
        description=(
            "Poll browser events (the polling variant of GET /tabs/{id}/events.json). "
            "Without a cursor: the most recent matching events, newest first. "
            "With a cursor: events since that cursor, oldest first. "
            "Omit tab_id to get events across all tabs."
        )
    )
    @_tool_errors
    async def events(
        tab_id: str | None = None,
        cursor: Annotated[int | None, Field(ge=0)] = None,
        tail: Annotated[int | None, Field(ge=1, le=1000)] = None,
        limit: Annotated[int, Field(ge=1, le=1000)] = 200,
        types: str | None = None,
        exclude_url: str | None = None,
        exclude_console_level: str | None = None,
        url_contains: str | None = None,
        method: str | None = None,
        status: str | None = None,
        resource_type: str | None = None,
    ) -> dict[str, Any]:
        resolved_id: str | None = None
        if tab_id:
            resolved_id = (await manager.ensure_tab(tab_id)).id
        wanted = parse_types(types)
        exclude = parse_exclude(exclude_url) or options.exclude_url_patterns
        no_console = parse_levels(exclude_console_level) or level_set(
            options.exclude_console_levels
        )
        methods = parse_types(method)
        status_pred = parse_status_filter(status)
        resource_types = parse_types(resource_type)

        def match(event: Event) -> bool:
            return matches(
                event,
                resolved_id,
                wanted,
                exclude,
                no_console,
                url_contains,
                methods,
                status_pred,
                resource_types,
            )

        if tail is not None or cursor is None:
            # Tail mode: the most recent events, newest first — an agent's
            # first poll wants "what just happened", not the whole buffer.
            n = tail if tail is not None else DEFAULT_TAIL
            all_events, last_seq, dropped = manager.events.since(0)
            matched = [event for event in all_events if match(event)]
            page = list(reversed(matched[-n:]))
            next_cursor = int(page[0]["seq"]) if page else last_seq
            return {
                "cursor": next_cursor,
                "head": manager.events.seq,
                "dropped": dropped,
                "order": "newest_first",
                "events": [frame(event) for event in page],
                "more": len(matched) > len(page) or None,
            }

        since, last_seq, dropped = manager.events.since(cursor)
        filtered = [event for event in since if match(event)]
        page = filtered[:limit]
        next_cursor = int(page[-1]["seq"]) if page else last_seq
        return {
            "cursor": next_cursor,
            "head": manager.events.seq,
            "dropped": dropped,
            "order": "oldest_first",
            "events": [frame(event) for event in page],
            "more": len(filtered) > len(page) or None,
        }

    @mcp.tool(
        description=(
            "Relaunch a closed browser, dropping every tab (POST /browser/restart). "
            "Recovery path for browser_closed errors."
        )
    )
    @_tool_errors
    async def restart_browser() -> dict[str, Any]:
        try:
            handle = await manager.restart("restart requested over MCP")
        except BrowserLaunchError as error:
            raise BrowserUnavailable(str(error)) from error
        return {
            "restarted": True,
            "version": manager.version,
            "backend": options.browser.backend,
            "fingerprint": handle.fingerprint_meta,
            "tabs": await manager.list_tabs(),
        }

    return mcp


def _host_pattern(host: str) -> str:
    """Host:port wildcard pattern, brackets for IPv6 literals."""
    return f"[{host}]:*" if ":" in host else f"{host}:*"


def create_mcp_app(mcp: MCPServer, options: ServerOptions) -> Starlette:
    """Build the streamable-HTTP ASGI app serving the MCP endpoint at /mcp.

    DNS-rebinding protection allows the hosts this server can be reached
    on. A wildcard bind cannot be allowlisted (the Host header of a
    drive-by request cannot be enumerated), so it is refused unless the
    operator explicitly accepts the risk with ``mcp_allow_wildcard``.
    """
    host = options.host
    if host in WILDCARD_HOSTS:
        if not options.mcp_allow_wildcard:
            raise RuntimeError(
                f"MCP endpoint refuses the wildcard bind host {host or '(empty)'!r}: "
                "DNS-rebinding protection cannot be configured when every interface "
                "is bound, so any website could drive the browser.\n"
                "  * pass --host <address> to bind a specific interface, or\n"
                "  * pass --mcp-allow-wildcard to accept the risk (Host/Origin "
                "validation on /mcp is then disabled)"
            )
        log.warning(
            "MCP endpoint on wildcard host %r (--mcp-allow-wildcard): "
            "DNS-rebinding protection disabled",
            host or "(empty)",
        )
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    else:
        hosts = sorted({host, "127.0.0.1", "localhost", "::1"})
        security = TransportSecuritySettings(
            allowed_hosts=[_host_pattern(h) for h in hosts],
            allowed_origins=[f"http://{_host_pattern(h)}" for h in hosts]
            + [f"https://{_host_pattern(h)}" for h in hosts],
        )
    return mcp.streamable_http_app(
        streamable_http_path=MCP_PATH,
        transport_security=security,
        host=host,
    )
