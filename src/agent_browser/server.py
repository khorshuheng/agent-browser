"""HTTP + SSE API.

The interface is deliberately small and agent-shaped:

    GET  /health                    browser state, tabs, pending dialogs
    GET  /actions                   action vocabulary
    POST /browser/restart           relaunch a closed browser on the same profile
    GET  /tabs                      list tabs
    POST /tabs                      open a tab                 {url}
    DELETE /tabs/{id}               close a tab
    POST /tabs/{id}/focus           raise the headed window
    GET  /tabs/{id}/snapshot        compact tree with refs
    POST /tabs/{id}/act             run one action
    POST /tabs/{id}/batch           run N actions, get N deltas
    GET  /tabs/{id}/dialog          pending JavaScript dialog
    POST /tabs/{id}/dialog          accept/dismiss it
    GET  /tabs/{id}/events          SSE stream since ?cursor=
    GET  /tabs/{id}/events.json     polling variant
    GET  /events                    SSE stream across tabs
    GET  /artifacts/{id}            stowed screenshot bytes

Alongside the HTTP routes the same process serves an MCP interface
(streamable HTTP) at /mcp, exposing the same capabilities as tools; see
mcp_interface.py.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sse_starlette.sse import EventSourceResponse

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
from .events import Event, EventBus, frame
from .executor import Executor
from .manager import Manager, UnknownTab, resolve_tab
from .mcp_interface import MCP_PATH, create_mcp_app, create_mcp_server

log = logging.getLogger(__name__)

MAX_BATCH = 500
DEFAULT_TAIL = 100


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------


class NewTabRequest(BaseModel):
    url: str = "about:blank"


class BatchRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    commands: list[dict[str, Any]]
    observe: str = "auto"
    events: str = "summary"
    format: str = "default"
    settle_ms: int | None = Field(default=None, alias="settleMs")
    stop_on_error: bool = Field(default=False, alias="stopOnError")
    timeout_ms: int = Field(default=30_000, alias="timeoutMs")


class DialogRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    accept: bool = True
    prompt_text: str | None = Field(default=None, alias="promptText")


# ---------------------------------------------------------------------------
# Query parameters
# ---------------------------------------------------------------------------


class NoQuery(BaseModel):
    """Sentinel for routes that accept no query parameters."""

    model_config = ConfigDict(extra="forbid")


class HealthQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    challenges: bool = False


class SnapshotQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    maxNodes: int = Field(default=250, ge=1, le=2000)
    scope: str | None = None
    includeText: bool = True
    roles: str | None = None
    nameContains: str | None = None
    textContains: str | None = None
    attr: str | None = None
    afterRef: str | None = None


class EventsJsonQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cursor: int | None = Field(default=None, ge=0)
    tail: int | None = Field(default=None, ge=1, le=1000)
    limit: int = Field(default=200, ge=1, le=1000)
    types: str | None = None
    exclude_url: str | None = None
    exclude_console_level: str | None = None
    url_contains: str | None = None
    method: str | None = None
    status: str | None = None
    resource_type: str | None = None


class EventsQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cursor: int | None = Field(default=None, ge=0)
    tail: int | None = Field(default=None, ge=1, le=1000)
    types: str | None = None
    exclude_url: str | None = None
    exclude_console_level: str | None = None
    url_contains: str | None = None
    method: str | None = None
    status: str | None = None
    resource_type: str | None = None


def strict_query(model: type[BaseModel]) -> Any:
    """Validate query params against a Pydantic model, rejecting unknown keys.

    FastAPI filters query params against a model's fields before construction,
    so ``extra="forbid"`` alone never sees unknown keys. This dependency passes
    the raw query dict to the model so Pydantic rejects extras itself.
    """

    async def dependency(request: Request) -> BaseModel:
        try:
            return model.model_validate(dict(request.query_params))
        except ValidationError as e:
            raise RequestValidationError(e.errors()) from e

    return dependency


# ---------------------------------------------------------------------------
# Artifacts
# ---------------------------------------------------------------------------


class ArtifactStore:
    def __init__(self, ttl_s: int = 600) -> None:
        self.ttl_s = ttl_s
        self.items: dict[str, dict[str, Any]] = {}

    def put(self, data: bytes, media_type: str) -> str:
        artifact_id = uuid.uuid4().hex
        self.items[artifact_id] = {"data": data, "type": media_type, "ts": time.time()}
        return artifact_id

    def get(self, artifact_id: str) -> dict[str, Any] | None:
        return self.items.get(artifact_id)

    def gc(self) -> None:
        cutoff = time.time() - self.ttl_s
        for artifact_id in [key for key, value in self.items.items() if value["ts"] < cutoff]:
            self.items.pop(artifact_id, None)

    def stow(self, value: Any) -> Any:
        if isinstance(value, dict):
            encoded = value.pop("__artifactData", None)
            if encoded:
                image_format = "jpeg" if value.get("format") == "jpeg" else "png"
                artifact_id = self.put(base64.b64decode(encoded), f"image/{image_format}")
                value["artifact"] = f"/artifacts/{artifact_id}"
            for child in value.values():
                self.stow(child)
        elif isinstance(value, list):
            for child in value:
                self.stow(child)
        return value


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------


def create_app(options: ServerOptions | None = None) -> FastAPI:
    options = options or ServerOptions()
    manager = Manager(options)
    executor = Executor(
        default_settle_ms=options.settle_ms,
        exclude_url_patterns=options.exclude_url_patterns,
        exclude_console_levels=options.exclude_console_levels,
    )
    artifacts = ArtifactStore(options.artifact_ttl_s)
    share_proxy = None
    if options.browser.backend == "cdp" and options.browser.cdp.share:
        from .cdp_share import CdpShareProxy

        share_proxy = CdpShareProxy(
            options.browser.cdp.cdp_url, port=options.browser.cdp.share_port
        )
        manager.cdp_share = share_proxy

    # The MCP interface shares this process, port and browser with HTTP.
    mcp_server = create_mcp_server(manager, executor, artifacts, options)
    mcp_app = create_mcp_app(mcp_server, options)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if share_proxy is not None:
            # The proxy needs its own listener before the browser attaches:
            # uvicorn only serves this app once the lifespan yields.
            try:
                await share_proxy.start()
            except OSError as error:
                raise RuntimeError(
                    f"cannot start the CDP share proxy on port "
                    f"{options.browser.cdp.share_port}: {error}\n"
                    "  * pass --cdp-share-port to use a different port, or\n"
                    "  * pass --no-cdp-share to attach to Chrome directly"
                ) from error
            # Port 0 means "pick a free one"; the backend reads the port from
            # the options when it attaches, so write the bound port back.
            options.browser.cdp.share_port = share_proxy.port
        try:
            await manager.start()
        except Exception as error:  # noqa: BLE001 - /health can still explain the failure
            log.error("browser launch failed: %s", error)
            if options.fail_fast:
                raise
        gc_task = asyncio.create_task(_gc_loop(artifacts))
        try:
            # The mounted MCP app's lifespan runs its streamable-HTTP session
            # manager; Starlette does not run sub-app lifespans on its own.
            async with mcp_app.router.lifespan_context(mcp_app):
                yield
        finally:
            gc_task.cancel()
            await manager.close()
            if share_proxy is not None:
                await share_proxy.stop()

    app = FastAPI(
        title="agent-browser",
        version="0.1.0",
        description=(
            "Agent control server for a real browser: launch a persistent headed "
            "Camoucat profile (default backend) or attach to Chrome over CDP "
            "(--backend cdp). The window stays visible so a user can solve "
            "captchas and log in."
        ),
        lifespan=lifespan,
    )
    app.state.manager = manager
    app.state.executor = executor
    app.state.artifacts = artifacts
    app.state.options = options
    app.state.share_proxy = share_proxy
    app.state.mcp = mcp_server

    # Serve the MCP streamable-HTTP endpoint on the same port as the HTTP
    # API. The routes are added directly (not mounted) so /mcp keeps exact
    # path semantics, including the trailing-slash redirect.
    app.router.routes.extend(mcp_app.routes)

    # -- errors ------------------------------------------------------------

    @app.exception_handler(UnknownTab)
    async def _unknown_tab(_request: Request, exc: UnknownTab) -> JSONResponse:
        return JSONResponse(
            {"error": f"unknown tab {exc.args[0]!r}", "code": "unknown_tab"},
            status_code=404,
        )

    @app.exception_handler(BrowserUnavailable)
    async def _browser_unavailable(_request: Request, exc: BrowserUnavailable) -> JSONResponse:
        return JSONResponse(
            {
                "error": str(exc),
                "code": "browser_closed",
                "retryable": True,
                "hint": BROWSER_CLOSED_HINT,
            },
            status_code=503,
        )

    @app.exception_handler(ActionError)
    async def _action_error(_request: Request, exc: ActionError) -> JSONResponse:
        payload: dict[str, Any] = {"error": str(exc), "code": exc.code}
        if exc.details:
            payload["details"] = exc.details
        return JSONResponse(payload, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            {"error": "invalid request", "details": jsonable_encoder(exc.errors())},
            status_code=422,
        )

    @app.exception_handler(Exception)
    async def _unhandled(_request: Request, exc: Exception) -> JSONResponse:
        closed = is_closed_error(exc)
        if closed:
            log.warning("browser went away during a request: %s", exc)
        else:
            log.exception("unhandled request failure")
        payload: dict[str, Any] = {
            "error": str(exc) or exc.__class__.__name__,
            "code": "browser_closed" if closed else "internal",
        }
        if closed:
            payload["retryable"] = True
            payload["hint"] = BROWSER_CLOSED_HINT
        if options.debug:
            import traceback

            payload["stack"] = traceback.format_exc()
        return JSONResponse(payload, status_code=503 if closed else 500)

    # -- discovery ---------------------------------------------------------

    @app.get("/")
    async def index(_: NoQuery = Depends(strict_query(NoQuery))) -> dict[str, Any]:
        return {
            "name": "agent-browser",
            "browser": "camoucat" if options.browser.backend == "camoufox" else "chrome",
            "backend": options.browser.backend,
            "routes": [
                "GET /health",
                "GET /actions",
                "POST /browser/restart",
                "GET /tabs",
                "POST /tabs",
                "DELETE /tabs/{id}",
                "POST /tabs/{id}/focus",
                "GET /tabs/{id}/snapshot",
                "GET /tabs/{id}/challenge",
                "POST /tabs/{id}/act",
                "POST /tabs/{id}/batch",
                "GET|POST /tabs/{id}/dialog",
                "GET /tabs/{id}/events",
                "GET /tabs/{id}/events.json",
                "GET /events",
                "GET /artifacts/{id}",
                f"MCP (streamable HTTP) {MCP_PATH}",
            ],
        }

    @app.get("/health")
    async def health(q: HealthQuery = Depends(strict_query(HealthQuery))) -> dict[str, Any]:
        body = await manager.health()
        if q.challenges and body.get("ok"):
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

    @app.get("/actions")
    async def actions_catalog(_: NoQuery = Depends(strict_query(NoQuery))) -> dict[str, Any]:
        return {
            "actions": list_actions(),
            "usage": {
                "single": 'POST /tabs/default/act {"action":"click","ref":"e5"}',
                "batch": (
                    'POST /tabs/default/batch {"commands":'
                    '[{"action":"navigate","url":"https://example.com"},'
                    '{"action":"click","ref":"e5"}],"observe":"auto"}'
                ),
                "recovery": "POST /browser/restart",
            },
        }

    @app.post("/browser/restart")
    async def restart_browser(_: NoQuery = Depends(strict_query(NoQuery))) -> dict[str, Any]:
        """Restore a usable browser, dropping every tab.

        This is the recovery path for ``code: "browser_closed"``. On the
        Camoucat backend the browser is relaunched on the same profile, so
        logins survive but in-page state does not. On the CDP backend the
        server re-attaches to the Chrome listening on the configured URL —
        it never starts or stops a browser it does not own.
        """
        try:
            handle = await manager.restart("restart requested over HTTP")
        except BrowserLaunchError as error:
            raise BrowserUnavailable(str(error)) from error
        return {
            "restarted": True,
            "version": manager.version,
            "backend": options.browser.backend,
            "fingerprint": handle.fingerprint_meta,
            "tabs": await manager.list_tabs(),
        }

    # -- tabs --------------------------------------------------------------

    @app.get("/tabs")
    async def list_tabs(_: NoQuery = Depends(strict_query(NoQuery))) -> dict[str, Any]:
        return {"tabs": await manager.list_tabs(), "default": manager.mru_id}

    @app.post("/tabs", status_code=201)
    async def create_tab(
        _: NoQuery = Depends(strict_query(NoQuery)),
        body: NewTabRequest | None = None,
    ) -> dict[str, Any]:
        tab = await manager.new_tab(body.url if body else "about:blank")
        return {"id": tab.id, "url": tab.url, "title": await tab.title()}

    @app.delete("/tabs/{tab_id}")
    async def delete_tab(
        tab_id: str, _: NoQuery = Depends(strict_query(NoQuery))
    ) -> dict[str, Any]:
        resolved = await manager.ensure_tab(tab_id)
        await manager.close_tab(resolved.id)
        return {"closed": resolved.id}

    @app.post("/tabs/{tab_id}/focus")
    async def focus_tab(tab_id: str, _: NoQuery = Depends(strict_query(NoQuery))) -> dict[str, Any]:
        tab = await manager.focus_tab(tab_id)
        return {"focused": True, "id": tab.id, "url": tab.url}

    # -- observation and actions ------------------------------------------

    @app.get("/tabs/{tab_id}/snapshot")
    async def snapshot(
        tab_id: str, q: SnapshotQuery = Depends(strict_query(SnapshotQuery))
    ) -> dict[str, Any]:
        tab = await manager.ensure_tab(tab_id)
        async with tab.lock:
            return await tab.snapshot(
                {
                    "maxNodes": q.maxNodes,
                    "scope": q.scope,
                    "includeText": q.includeText,
                    "roles": q.roles,
                    "nameContains": q.nameContains,
                    "textContains": q.textContains,
                    "attr": q.attr,
                    "afterRef": q.afterRef,
                }
            )

    @app.get("/tabs/{tab_id}/challenge")
    async def challenge(tab_id: str, _: NoQuery = Depends(strict_query(NoQuery))) -> dict[str, Any]:
        tab = await manager.ensure_tab(tab_id)
        return {"id": tab.id, "url": tab.url, "challenge": await tab.challenge()}

    @app.post("/tabs/{tab_id}/act")
    async def act(
        tab_id: str,
        _: NoQuery = Depends(strict_query(NoQuery)),
        body: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        tab = await resolve_tab(manager, tab_id)
        async with tab.lock:
            out = await executor.run(
                tab,
                [body],
                observe=str(body.get("observe") or "auto"),
                events_mode=str(body.get("events") or "summary"),
                format=str(body.get("format") or "default"),
                settle_ms=_optional_int(body.get("settleMs")),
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

    @app.post("/tabs/{tab_id}/batch")
    async def batch(
        tab_id: str,
        _: NoQuery = Depends(strict_query(NoQuery)),
        body: BatchRequest = Body(...),
    ) -> dict[str, Any]:
        if len(body.commands) > MAX_BATCH:
            raise ActionError(
                f"too many commands ({len(body.commands)}); max {MAX_BATCH} per batch",
                code="bad_request",
            )
        tab = await resolve_tab(manager, tab_id)
        async with tab.lock:
            out = await executor.run(
                tab,
                body.commands,
                observe=body.observe,
                events_mode=body.events,
                format=body.format,
                settle_ms=body.settle_ms,
                stop_on_error=body.stop_on_error,
                timeout_ms=body.timeout_ms,
            )
        return artifacts.stow(out)

    # -- dialogs -----------------------------------------------------------

    @app.get("/tabs/{tab_id}/dialog")
    async def get_dialog(
        tab_id: str, _: NoQuery = Depends(strict_query(NoQuery))
    ) -> dict[str, Any]:
        tab = await manager.ensure_tab(tab_id)
        return {"id": tab.id, "dialog": tab.pending_dialog}

    @app.post("/tabs/{tab_id}/dialog")
    async def post_dialog(
        tab_id: str,
        _: NoQuery = Depends(strict_query(NoQuery)),
        body: DialogRequest = Body(...),
    ) -> dict[str, Any]:
        tab = await manager.ensure_tab(tab_id)
        async with tab.lock:
            return await tab.handle_dialog(accept=body.accept, prompt_text=body.prompt_text)

    # -- events ------------------------------------------------------------

    @app.get("/tabs/{tab_id}/events.json")
    async def events_json(
        tab_id: str, q: EventsJsonQuery = Depends(strict_query(EventsJsonQuery))
    ) -> dict[str, Any]:
        tab = await manager.ensure_tab(tab_id)
        wanted = parse_types(q.types)
        exclude = parse_exclude(q.exclude_url) or options.exclude_url_patterns
        no_console = parse_levels(q.exclude_console_level) or level_set(
            options.exclude_console_levels
        )
        methods = parse_types(q.method)
        status_pred = parse_status_filter(q.status)
        resource_types = parse_types(q.resource_type)

        def match(e: Event) -> bool:
            return matches(
                e,
                tab.id,
                wanted,
                exclude,
                no_console,
                q.url_contains,
                methods,
                status_pred,
                resource_types,
            )

        if q.tail is not None or q.cursor is None:
            # Tail mode: the most recent events, newest first. This is the
            # default when no cursor is given — an agent's first poll wants
            # "what just happened", not the entire retained buffer.
            n = q.tail if q.tail is not None else DEFAULT_TAIL
            all_events, last_seq, dropped = manager.events.since(0)
            matched = [e for e in all_events if match(e)]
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

        # Cursor mode: events since the cursor, oldest first (chronological).
        events, last_seq, dropped = manager.events.since(q.cursor)
        events = [event for event in events if match(event)]
        page = events[: q.limit]
        next_cursor = int(page[-1]["seq"]) if page else last_seq
        return {
            "cursor": next_cursor,
            "head": manager.events.seq,
            "dropped": dropped,
            "order": "oldest_first",
            "events": [frame(event) for event in page],
            "more": len(events) > len(page) or None,
        }

    @app.get("/tabs/{tab_id}/events")
    async def events_sse(
        tab_id: str, q: EventsQuery = Depends(strict_query(EventsQuery))
    ) -> EventSourceResponse:
        tab = await manager.ensure_tab(tab_id)
        exclude = parse_exclude(q.exclude_url) or options.exclude_url_patterns
        no_console = parse_levels(q.exclude_console_level) or level_set(
            options.exclude_console_levels
        )
        return EventSourceResponse(
            _event_stream(
                manager.events,
                q.cursor,
                tab.id,
                parse_types(q.types),
                exclude,
                tail=q.tail,
                exclude_console_levels=no_console,
                url_contains=q.url_contains,
                methods=parse_types(q.method),
                status_predicate=parse_status_filter(q.status),
                resource_types=parse_types(q.resource_type),
            ),
            ping=15,
        )

    @app.get("/events")
    async def all_events(
        q: EventsQuery = Depends(strict_query(EventsQuery)),
    ) -> EventSourceResponse:
        exclude = parse_exclude(q.exclude_url) or options.exclude_url_patterns
        no_console = parse_levels(q.exclude_console_level) or level_set(
            options.exclude_console_levels
        )
        return EventSourceResponse(
            _event_stream(
                manager.events,
                q.cursor,
                None,
                parse_types(q.types),
                exclude,
                tail=q.tail,
                exclude_console_levels=no_console,
                url_contains=q.url_contains,
                methods=parse_types(q.method),
                status_predicate=parse_status_filter(q.status),
                resource_types=parse_types(q.resource_type),
            ),
            ping=15,
        )

    # -- artifacts ---------------------------------------------------------

    @app.get("/artifacts/{artifact_id}")
    async def get_artifact(
        artifact_id: str, _: NoQuery = Depends(strict_query(NoQuery))
    ) -> Response:
        artifact = artifacts.get(artifact_id)
        if artifact is None:
            raise HTTPException(status_code=404, detail="artifact not found or expired")
        return Response(
            content=artifact["data"],
            media_type=artifact["type"],
            headers={"cache-control": "no-store"},
        )

    return app


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def _event_stream(
    bus: EventBus,
    cursor: int | None,
    tab_id: str | None,
    types: set[str] | None,
    exclude_patterns: list[str] | None = None,
    tail: int | None = None,
    exclude_console_levels: set[str] | None = None,
    url_contains: str | None = None,
    methods: set[str] | None = None,
    status_predicate: callable | None = None,
    resource_types: set[str] | None = None,
) -> AsyncIterator[dict[str, str]]:
    # Replay and subscribe without an await in between, so no event can slip
    # through the gap.
    if tail is not None:
        # Tail replay: only the last N matching events, oldest first so the
        # stream reads chronologically into live events.
        all_events, last_seq, dropped = bus.since(0)
        matched = [
            e
            for e in all_events
            if matches(
                e,
                tab_id,
                types,
                exclude_patterns,
                exclude_console_levels,
                url_contains,
                methods,
                status_predicate,
                resource_types,
            )
        ]
        events = matched[-tail:]
        cursor = 0
    else:
        effective_cursor = cursor if cursor is not None else 0
        events, last_seq, dropped = bus.since(effective_cursor)
        cursor = effective_cursor
        events = [
            e
            for e in events
            if matches(
                e,
                tab_id,
                types,
                exclude_patterns,
                exclude_console_levels,
                url_contains,
                methods,
                status_predicate,
                resource_types,
            )
        ]
    if dropped:
        yield {
            "event": "dropped",
            "data": json.dumps(
                {
                    "requestedCursor": cursor,
                    "oldestAvailable": int(bus.buffer[0]["seq"]) if bus.buffer else None,
                }
            ),
        }
    for event in events:
        yield _sse(event)

    queue = bus.subscribe()
    try:
        while True:
            event, meta = await queue.get()
            coalesced = bool(meta.get("coalesced"))
            if int(event["seq"]) <= last_seq and not coalesced:
                continue
            if not matches(
                event,
                tab_id,
                types,
                exclude_patterns,
                exclude_console_levels,
                url_contains,
                methods,
                status_predicate,
                resource_types,
            ):
                continue
            last_seq = max(last_seq, int(event["seq"]))
            yield _sse(event, coalesced=coalesced)
    finally:
        bus.unsubscribe(queue)


def _sse(event: Event, *, coalesced: bool = False) -> dict[str, str]:
    return {
        "event": event["type"],
        "id": str(event["seq"]),
        "data": json.dumps(frame(event, coalesced=coalesced), separators=(",", ":")),
    }


async def _gc_loop(artifacts: ArtifactStore) -> None:
    while True:
        await asyncio.sleep(60)
        artifacts.gc()


app = create_app()
