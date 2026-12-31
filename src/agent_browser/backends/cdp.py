"""Chrome CDP backend: attach to an already-running Chrome.

We do not own this browser. No process is launched, no profile is locked, no
fingerprint is drawn — the user started Chrome themselves (with
``--remote-debugging-port``) and may be using it. Teardown therefore only
disconnects: verified against Chrome 159 that ``browser.close()`` over CDP
leaves the browser process and every one of its tabs running.
"""

from __future__ import annotations

import logging

from playwright.async_api import async_playwright

from ..browser import BrowserHandle, BrowserLaunchError
from ..cdp_share import APPROVAL_TIMEOUT_S
from ..config import ServerOptions

log = logging.getLogger(__name__)


async def launch(options: ServerOptions) -> BrowserHandle:
    """Attach to the Chrome listening on ``options.browser.cdp.cdp_url``."""
    cdp = options.browser.cdp
    if cdp.share:
        # The share proxy holds one approved upstream websocket to Chrome and
        # re-serves it locally; connecting through it means re-attaches reuse
        # that connection instead of triggering Chrome's per-connection
        # consent prompt. The proxy accepts any websocket path.
        url = f"ws://127.0.0.1:{cdp.share_port}/devtools/browser"
        # The upstream connect can wait for the user to approve Chrome's
        # dialog, so the Playwright timeout must outlast the approval window.
        timeout: float | None = (APPROVAL_TIMEOUT_S + 30.0) * 1000.0
    else:
        url = cdp.cdp_url
        timeout = None
    playwright = await async_playwright().start()
    try:
        browser = await playwright.chromium.connect_over_cdp(url, timeout=timeout)
    except Exception as error:  # noqa: BLE001 - any failure gets an actionable message
        await playwright.stop()
        hint = (
            "  * approve the 'Allow remote debugging?' dialog in the Chrome window, or\n"
            if cdp.share
            else ""
        )
        raise BrowserLaunchError(
            f"could not attach to Chrome at {cdp.cdp_url}: {error}\n"
            f"{hint}"
            "  * start Chrome with --remote-debugging-port=9222, or\n"
            "  * pass --cdp-url if it listens on a different address."
        ) from error
    except BaseException:
        # Cancelled while connecting: do not leak the driver process.
        await playwright.stop()
        raise
    contexts = browser.contexts
    if not contexts:
        try:
            await browser.close()
        finally:
            await playwright.stop()
        raise BrowserLaunchError(f"Chrome at {url} exposes no browser context over CDP")
    context = contexts[0]

    async def teardown() -> None:
        try:
            # Disconnect only: over CDP this clears our contexts and drops the
            # connection; the user's Chrome and its tabs keep running.
            await browser.close()
        finally:
            await playwright.stop()

    log.info("attached to Chrome over CDP at %s (version %s)", url, browser.version)
    return BrowserHandle(context=context, teardown=teardown)
