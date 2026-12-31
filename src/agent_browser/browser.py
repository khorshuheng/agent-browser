"""Backend-agnostic browser handle and launch dispatch.

Each backend lives in :mod:`agent_browser.backends` and exposes
``async launch(options) -> BrowserHandle``. This module owns the shape every
backend returns and picks one from ``options.browser.backend``.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .config import ServerOptions

log = logging.getLogger(__name__)


class BrowserLaunchError(RuntimeError):
    pass


@dataclass
class BrowserHandle:
    """A live browser context, whatever backend produced it.

    ``teardown`` releases whatever the backend acquired (browser process,
    profile lock, CDP connection). It runs exactly once, on :meth:`close`.
    """

    context: Any
    fingerprint_meta: dict[str, Any] | None = None
    #: The browser behind this handle is gone (died, closed, or disconnected).
    closed: bool = False
    #: ``close()`` already ran. Separate from ``closed`` because a browser can
    #: die on its own and still need a teardown pass.
    torn_down: bool = False
    teardown: Callable[[], Awaitable[None]] | None = None

    async def close(self) -> None:
        if self.torn_down:
            return
        self.torn_down = True
        self.closed = True
        if self.teardown is not None:
            try:
                await self.teardown()
            except Exception:  # noqa: BLE001 - the browser may already have exited
                log.debug("browser teardown raised", exc_info=True)


async def launch(options: ServerOptions) -> BrowserHandle:
    """Dispatch to the configured backend.

    Applicability of per-run options (flags, env vars) is validated when the
    configuration is built; here only the backend selector is consulted.
    """
    backend = options.browser.backend
    if backend == "camoufox":
        from .backends import camoufox

        return await camoufox.launch(options)
    if backend == "cdp":
        from .backends import cdp

        return await cdp.launch(options)
    raise BrowserLaunchError(f"unknown browser backend: {backend!r}")
