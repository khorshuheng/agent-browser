"""Share one approved Chrome CDP connection across agent-browser re-attaches.

Chrome M144+ asks the user to approve **every new websocket connection** to the
remote debugging port ("Allow remote debugging?"), and offers no way to remember
the choice. The ``cdp`` backend opens a new connection on every attach — server
start, ``POST /browser/restart``, the ``/health`` re-attach — so each one used
to mean another dialog, and retry loops could stack several.

:class:`CdpShareProxy` removes that repetition. It holds **one** upstream
websocket to Chrome for its whole lifetime — approved once — and re-serves it
locally. The backend's Playwright driver connects to the proxy instead of to
Chrome directly, so every re-attach is a new *downstream* connection that
reuses the already-approved upstream one. Frames are forwarded verbatim; the
proxy only tracks CDP session ids so it can clean up after a client leaves.

One downstream client at a time (the backend's driver is the only client).
If the upstream connection itself dies — Chrome quit, network drop — a new
upstream connection is unavoidable and Chrome will ask once more.

The proxy is enabled by default for the ``cdp`` backend
(``CdpOptions.share``); ``--no-cdp-share`` / ``share = false`` opts out and
attaches directly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

log = logging.getLogger(__name__)

#: How long an upstream connect waits for the user to approve Chrome's
#: "Allow remote debugging?" dialog — the handshake pends until they act.
APPROVAL_TIMEOUT_S = 120.0
#: Pause after a failed upstream attempt so agent retry loops cannot stack
#: several consent dialogs in Chrome.
RECONNECT_COOLDOWN_S = 5.0
#: How long a new downstream client waits for the previous one to finish closing.
DOWNSTREAM_HANDOFF_TIMEOUT_S = 5.0
#: Per-call timeout for the proxy's own cleanup commands.
CLEANUP_TIMEOUT_S = 5.0
#: Proxy-initiated CDP requests use ids from this base up; responses in that
#: range are consumed by the proxy and never forwarded downstream. CDP clients
#: (Playwright, DevTools) use small incremental ids.
PROXY_ID_BASE = 1_000_000_000

#: Pre-filters for the per-frame bookkeeping below. Every frame used to be
#: JSON-parsed in both directions; these patterns let the common case —
#: page-domain events and commands, small-id responses — skip parsing
#: entirely, which matters for large frames (screenshots, snapshots).
#: A frame that needs bookkeeping always matches one of them:
#: upstream — a ``Target.*`` event (session attach/detach) or a 10-digit
#: response id (proxy calls use ids >= PROXY_ID_BASE; client ids never
#: reach ten digits); downstream — the two ``Target`` methods whose
#: sessions we track. False positives only cost a parse; the patterns
#: have no false negatives for the frames that matter.
_UPSTREAM_TRACK_RE = re.compile(r'"Target\.|"id":\s*\d{10}')
_DOWNSTREAM_TRACK_RE = re.compile(r'"Target\.(?:at|de)')


class CdpShareProxy:
    """Hold one approved upstream CDP websocket and re-serve it on localhost."""

    def __init__(self, cdp_url: str, port: int, host: str = "127.0.0.1") -> None:
        self._cdp_url = cdp_url
        self._host = host
        self._port = port
        self._server: Any = None
        self._stopping = False
        self._upstream_connects = 0

        # Upstream (Chrome) side.
        self._upstream: Any = None
        self._upstream_state = "disconnected"
        self._upstream_ws_url: str | None = None
        self._upstream_send_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._connect_future: asyncio.Future[None] | None = None
        self._connect_task: asyncio.Task[None] | None = None
        self._retry_after = 0.0
        self._pump_task: asyncio.Task[None] | None = None

        # Downstream (local client) side — one at a time.
        self._downstream: Any = None
        self._downstream_lock = asyncio.Lock()
        self._downstream_clear = asyncio.Event()
        self._downstream_clear.set()

        # CDP session bookkeeping on the upstream connection.
        self._live_sessions: set[str] = set()
        self._attach_ids: set[int] = set()
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_proxy_id = PROXY_ID_BASE

    # -- lifecycle ---------------------------------------------------------

    @property
    def port(self) -> int:
        """The bound port (resolved from 0 once :meth:`start` has run)."""
        return self._port

    async def start(self) -> None:
        """Bind the local websocket listener; the upstream connects lazily."""
        self._server = await serve(
            self._handle_downstream,
            self._host,
            self._port,
            compression=None,
            max_size=None,
            ping_interval=None,
        )
        if self._port == 0:
            self._port = self._server.sockets[0].getsockname()[1]
        log.info(
            "CDP share proxy listening on ws://%s:%d (upstream %s)",
            self._host,
            self._port,
            self._cdp_url,
        )

    async def stop(self) -> None:
        self._stopping = True
        if self._server is not None:
            self._server.close()  # stop accepting; handlers still drain below
        downstream, self._downstream = self._downstream, None
        if downstream is not None:
            try:
                await downstream.close(1001, "agent-browser shutting down")
            except Exception:  # noqa: BLE001 - best effort on shutdown
                pass
        if self._server is not None:
            await self._server.wait_closed()
            self._server = None
        if self._connect_task is not None and not self._connect_task.done():
            self._connect_task.cancel()
        await self._close_upstream()

    def status(self) -> dict[str, Any]:
        """State for ``/health``."""
        return {
            "port": self._port,
            "upstream": self._upstream_state,
            "upstreamUrl": self._upstream_ws_url,
            "upstreamConnects": self._upstream_connects,
            "downstreamConnected": self._downstream is not None,
            "liveSessions": len(self._live_sessions),
        }

    # -- upstream connection ------------------------------------------------

    async def _ensure_upstream(self) -> None:
        """Connect the upstream websocket once; concurrent callers share one attempt.

        Sharing the in-flight attempt matters: every upstream connection attempt
        can raise a fresh consent dialog in Chrome, and parallel attempts would
        stack them.
        """
        async with self._connect_lock:
            if self._upstream is not None:
                return
            if self._connect_future is None:
                self._connect_future = asyncio.get_running_loop().create_future()
                self._connect_task = asyncio.create_task(self._run_connect(self._connect_future))
            future = self._connect_future
        await future

    async def _run_connect(self, future: asyncio.Future[None]) -> None:
        try:
            await self._connect_upstream()
        except Exception as error:  # noqa: BLE001 - delivered to the waiter
            if not future.done():
                future.set_exception(error)
        else:
            if not future.done():
                future.set_result(None)
        finally:
            async with self._connect_lock:
                self._connect_future = None

    async def _connect_upstream(self) -> None:
        delay = self._retry_after - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        self._upstream_state = "connecting"
        try:
            ws_url = await self._discover_ws_url()
            log.info(
                "opening upstream CDP websocket %s — if Chrome shows an "
                "'Allow remote debugging?' dialog, approve it once",
                ws_url,
            )
            upstream = await ws_connect(
                ws_url,
                open_timeout=APPROVAL_TIMEOUT_S,
                compression=None,
                max_size=None,
                ping_interval=None,
                proxy=None,
            )
        except Exception as error:
            self._upstream_state = "disconnected"
            self._retry_after = time.monotonic() + RECONNECT_COOLDOWN_S
            raise ConnectionError(
                f"could not open the upstream CDP connection to {self._cdp_url}: {error}"
            ) from error
        self._upstream = upstream
        self._upstream_ws_url = ws_url
        self._upstream_state = "connected"
        self._upstream_connects += 1
        self._retry_after = 0.0
        self._pump_task = asyncio.create_task(self._pump(upstream))
        log.info("upstream CDP connection established; re-attaches will not prompt again")

    async def _discover_ws_url(self) -> str:
        """The upstream browser websocket URL.

        A ``ws://`` or ``wss://`` ``cdp_url`` already is that URL — the same
        convention as Playwright's ``connect_over_cdp`` — and is used as-is,
        skipping the HTTP lookup. Anything else is an HTTP(S) endpoint whose
        ``/json/version`` declares the websocket URL.
        """
        parsed = urlparse(self._cdp_url)
        if parsed.scheme in ("ws", "wss"):
            if not parsed.path or parsed.path == "/":
                raise ValueError(
                    f"cdp_url {self._cdp_url!r} is a websocket URL without a path; "
                    "pass the full browser websocket URL (the webSocketDebuggerUrl "
                    "from /json/version)"
                )
            return self._cdp_url
        async with httpx.AsyncClient(timeout=10.0) as http:
            response = await http.get(f"{self._cdp_url.rstrip('/')}/json/version")
            response.raise_for_status()
        return response.json()["webSocketDebuggerUrl"]

    async def _close_upstream(self) -> None:
        upstream, self._upstream = self._upstream, None
        self._upstream_state = "disconnected"
        self._upstream_ws_url = None
        pump, self._pump_task = self._pump_task, None
        if pump is not None and not pump.done():
            pump.cancel()
        self._fail_pending(ConnectionError("CDP share proxy stopping"))
        if upstream is not None:
            try:
                await upstream.close()
            except Exception:  # noqa: BLE001 - best effort on shutdown
                pass

    async def _pump(self, upstream: Any) -> None:
        """Forward upstream frames downstream; notice when the upstream dies."""
        try:
            while True:
                frame = await upstream.recv()
                if self._track_upstream_frame(frame):
                    continue  # consumed by the proxy itself
                downstream = self._downstream
                if downstream is not None:
                    try:
                        await downstream.send(frame)
                    except ConnectionClosed:
                        pass
        except ConnectionClosed:
            pass
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - any pump failure means the upstream is suspect
            log.exception("upstream CDP pump failed")
        finally:
            if self._upstream is upstream:
                self._upstream = None
                self._upstream_state = "disconnected"
                self._upstream_ws_url = None
                self._retry_after = time.monotonic() + RECONNECT_COOLDOWN_S
            self._fail_pending(ConnectionError("upstream CDP connection lost"))
            downstream = self._downstream
            if downstream is not None and not self._stopping:
                log.warning(
                    "upstream CDP connection lost; closing the downstream client "
                    "so the server re-attaches (Chrome will ask once more)"
                )
                try:
                    await downstream.close(1011, "upstream CDP connection lost")
                except Exception:  # noqa: BLE001 - already closing
                    pass

    # -- downstream client ---------------------------------------------------

    async def _handle_downstream(self, connection: Any) -> None:
        if not await self._claim_downstream(connection):
            return
        try:
            try:
                await self._ensure_upstream()
            except Exception as error:
                log.warning("upstream CDP connect failed: %s", error)
                await connection.close(1011, "upstream CDP connect failed; see server log")
                return
            while True:
                frame = await connection.recv()
                self._track_downstream_frame(frame)
                upstream = self._upstream
                if upstream is None:
                    await connection.close(1011, "upstream CDP connection lost")
                    return
                async with self._upstream_send_lock:
                    await upstream.send(frame)
        except ConnectionClosed:
            pass
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - drop the client on any forward failure
            log.exception("downstream CDP forward failed")
        finally:
            # Clean up while still holding the slot: a new client must not
            # attach before the previous client's sessions are detached.
            await self._cleanup_sessions()
            async with self._downstream_lock:
                if self._downstream is connection:
                    self._downstream = None
                self._downstream_clear.set()

    async def _claim_downstream(self, connection: Any) -> bool:
        """Take the single downstream slot, waiting briefly for a predecessor."""
        for attempt in range(2):
            async with self._downstream_lock:
                if self._downstream is None:
                    self._downstream = connection
                    self._downstream_clear.clear()
                    return True
            if attempt == 0:
                # A restart race: the previous client may still be closing.
                try:
                    await asyncio.wait_for(
                        self._downstream_clear.wait(), DOWNSTREAM_HANDOFF_TIMEOUT_S
                    )
                except asyncio.TimeoutError:
                    pass
        await connection.close(1013, "another CDP client is already connected")
        return False

    # -- CDP session bookkeeping ---------------------------------------------

    def _track_downstream_frame(self, frame: Any) -> None:
        """Watch client commands so sessions can be cleaned up on disconnect."""
        if isinstance(frame, str) and not _DOWNSTREAM_TRACK_RE.search(frame):
            return
        try:
            message = json.loads(frame)
        except (ValueError, TypeError):
            return
        if not isinstance(message, dict):
            return
        method = message.get("method")
        if method == "Target.attachToTarget" and isinstance(message.get("id"), int):
            self._attach_ids.add(message["id"])
        elif method == "Target.detachFromTarget":
            session_id = (message.get("params") or {}).get("sessionId")
            if session_id:
                self._live_sessions.discard(session_id)

    def _track_upstream_frame(self, frame: Any) -> bool:
        """Track sessions; return True when the proxy consumed the frame."""
        if isinstance(frame, str) and not self._attach_ids and not _UPSTREAM_TRACK_RE.search(frame):
            return False
        try:
            message = json.loads(frame)
        except (ValueError, TypeError):
            return False
        if not isinstance(message, dict):
            return False
        message_id = message.get("id")
        if isinstance(message_id, int) and message_id >= PROXY_ID_BASE:
            # Proxy-initiated request/response — never forward downstream.
            future = self._pending.pop(message_id, None)
            if future is not None and not future.done():
                future.set_result(message)
            return True
        if isinstance(message_id, int) and message_id in self._attach_ids:
            self._attach_ids.discard(message_id)
            session_id = (message.get("result") or {}).get("sessionId")
            if session_id:
                self._live_sessions.add(session_id)
        method = message.get("method")
        if method == "Target.attachedToTarget":
            session_id = (message.get("params") or {}).get("sessionId")
            if session_id:
                self._live_sessions.add(session_id)
        elif method == "Target.detachedFromTarget":
            session_id = (message.get("params") or {}).get("sessionId")
            if session_id:
                self._live_sessions.discard(session_id)
        return False

    async def _call_upstream(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Send a proxy-initiated CDP command and await its response."""
        upstream = self._upstream
        if upstream is None:
            raise ConnectionError("no upstream CDP connection")
        message_id = self._next_proxy_id
        self._next_proxy_id += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[message_id] = future
        try:
            async with self._upstream_send_lock:
                await upstream.send(
                    json.dumps({"id": message_id, "method": method, "params": params})
                )
            return await asyncio.wait_for(future, CLEANUP_TIMEOUT_S)
        finally:
            self._pending.pop(message_id, None)

    def _fail_pending(self, error: Exception) -> None:
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(error)

    async def _cleanup_sessions(self) -> None:
        """Return the upstream connection to a clean root state after a client leaves.

        Disables auto-attach and detaches every session the departed client
        created. Without this the user's Chrome would keep auto-attaching new
        tabs with ``waitForDebuggerOnStart`` — leaving them paused — and the
        next client would inherit stale sessions instead of the fresh state a
        real reconnect would give it. The upstream connection itself stays open.
        """
        if self._upstream is None:
            self._live_sessions.clear()
            self._attach_ids.clear()
            return
        try:
            await self._call_upstream(
                "Target.setAutoAttach",
                {"autoAttach": False, "waitForDebuggerOnStart": False, "flatten": True},
            )
            for session_id in sorted(self._live_sessions):
                await self._call_upstream("Target.detachFromTarget", {"sessionId": session_id})
        except Exception as error:  # noqa: BLE001 - best effort; the next client re-attaches anyway
            log.debug("CDP session cleanup after client disconnect failed: %s", error)
        finally:
            self._live_sessions.clear()
            self._attach_ids.clear()
