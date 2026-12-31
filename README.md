# agent-browser

A local HTTP + SSE + MCP server that lets a coding agent drive a real browser
over a small agent-shaped API. Two backends: **Camoucat** (formerly Camoufox),
the stealth Firefox fork, launched as a persistent headed profile (default), or
**Chrome** attached over the DevTools protocol (CDP).

It is built for a **headed** workflow on purpose: the browser window stays
visible, so the user can step in for a captcha, a login, a 2FA prompt, or any
challenge an automation loop should not try to defeat. The agent keeps driving
the same persistent profile afterwards.

What you get:

- **Batched commands** — many actions in one request, one result per action.
- **Deltas, not dumps** — each result carries only what that action changed
  (console, network, navigation, errors), plus a fresh snapshot when the page
  moved.
- **Stable refs** — snapshots return a compact tree of actionable elements with
  `ref` handles, instead of raw HTML.
- **Resumable events** — SSE with per-frame sequence numbers and a cursor, so a
  reconnecting client never misses or duplicates an event.
- **Stale-ref recovery** — a failed ref comes back with a fresh snapshot in the
  same response.
- **Two backends** — launch a persistent Camoucat profile (default), or attach
  to a Chrome you already run via `--backend cdp`.
- **MCP alongside HTTP** — the same server also exposes an MCP streamable-HTTP
  endpoint at `/mcp` with the same capabilities as tools.
- **Camoucat stealth** (camoufox backend) — native C++ fingerprint patches,
  fpgen identity, human cursor movement, and a persistent profile whose
  identity is stable.

The default backend is deliberately different from the CDP-based
[`browser-agent-server`](../browser-agent-server): Camoucat is Firefox and
speaks **Juggler**, so this server uses the official Python `camoucat` package
and `playwright` async directly, with no Node launcher. The optional `cdp`
backend attaches to Chrome over the DevTools protocol instead — same HTTP API,
different browser ownership model (see [Backends](#backends)).

## Requirements

- Linux or macOS (Windows works for the browser, but the server is tested on
  Linux).
- Python 3.11+ and [uv](https://docs.astral.sh/uv/).
- The Camoucat browser build (one-time download, ~1.3 GB) for the default
  backend, or a Chrome/Chromium started with `--remote-debugging-port` for the
  `cdp` backend (no download needed).

## Install

```bash
uv sync
uv run camoucat fetch      # or: make browser
```

If you already installed the `camoucat` CLI with `uv tool install camoucat`,
its browser cache under `~/.cache/camoucat` is shared. You only need one copy
of the browser, and the project and tool use the same Camoucat/Playwright
versions.

## Quick start

```bash
uv run agent-browser          # headed, http://127.0.0.1:8787
```

Or use the Makefile:

```bash
make install
make browser
make start
```

`make start` launches a **visible** Camoucat window against a dedicated profile
at `~/.agent-browser/profile` (created on first run) and serves the API on
`http://127.0.0.1:8787`.

```bash
make start-headless         # no window
make start-virtual          # Linux: headed browser on a private Xvfb display
```

Attach to a Chrome you already run (CDP backend):

```bash
# Chrome 136+ ignores --remote-debugging-port on the default profile,
# so give it a dedicated data dir:
google-chrome --remote-debugging-port=9222 --user-data-dir="$HOME/.chrome-agent" &
uv run agent-browser --backend cdp --cdp-url http://127.0.0.1:9222
# the shared websocket is on by default, so Chrome's per-connection debugging
# prompt is approved only once per server run (--no-cdp-share to opt out)
```

See [Backends](#backends) for what changes when the server does not own the
browser.

### Use it from an agent

```bash
# 1. Observe: a compact tree with refs
curl -s localhost:8787/tabs/default/snapshot
# {"url": "...", "title": "...",
#  "nodes": [{"ref": "e1", "role": "link", "name": "Docs", "href": "/docs"}]}

# 2. Act in bulk: one round trip, per-step deltas
curl -s -X POST localhost:8787/tabs/default/batch \
  -H 'content-type: application/json' -d '{
    "commands": [
      {"action": "navigate", "url": "https://example.com"},
      {"action": "fill", "ref": "e3", "value": "agent@example.com"},
      {"action": "click", "ref": "e6", "waitForNav": true}
    ],
    "observe": "auto"
  }'
```

Each result looks like:

```json
{
  "i": 2, "action": "click", "ok": true, "ms": 87,
  "result": { "clicked": true, "at": { "x": 506, "y": 92 } },
  "events": {
    "count": 3,
    "byType": { "response": 1, "pageerror": 1, "navigation": 1 },
    "highlights": ["[pageerror] Error: intentional explosion"]
  }
}
```

`observe` controls the trailing snapshot: `"auto"` (only after a page-changing
step), `"always"`, `"never"`, or `"full"` (also include every raw event).
Pass `"format": "compact"` to skip both the snapshot and event summaries —
just the raw per-action results.

### Linux and no display

Headed is the default. Without `DISPLAY`/`WAYLAND_DISPLAY` the CLI refuses to
start and tells you to use one of:

```bash
uv run agent-browser --headless
uv run agent-browser --virtual-display    # Xvfb; requires Xvfb + setpriv
```

`--virtual-display` is a **headed** browser on a private display, which is
still useful for rendering-sensitive sites but leaves no window on your
desktop. The user cannot intervene there.

## Backends

`--backend` selects who provides the browser:

| | `camoufox` (default) | `cdp` |
| --- | --- | --- |
| Browser | Camoucat (Firefox fork), launched by the server | Chrome/Chromium you started, attached over CDP |
| Ownership | the server owns the process | the server does not own the browser |
| Profile | `--profile`, locked with `server.pid`, stable fingerprint | Chrome's own profile; no lock, no fingerprint |
| Stop / restart | teardown closes the browser; `/browser/restart` relaunches it | teardown only disconnects; `/browser/restart` re-attaches and adopts the existing tabs |
| Launch options | all Camoucat flags apply | Camoucat-only flags are rejected with an error, not silently ignored |
| Stealth | fingerprint spoofing, humanized cursor | stock Chrome; treat as detectable (see [Stealth notes](#stealth-notes)) |

With `cdp`, the API acts on *your* Chrome: `DELETE /tabs/:id`, dialog
auto-dismiss and `closeOverlays` affect the tabs you see. `/health` reports
which backend is live (`browser.backend`, `browser.name`).

`--cdp-url` takes an `http(s)://` endpoint — the browser websocket URL is
discovered via `/json/version` — or a full `ws(s)://` browser websocket URL
(the `webSocketDebuggerUrl` from `/json/version`), which is used directly
with no HTTP lookup. The latter works with and without `--cdp-share`, and is
handy when you already know the URL or only the websocket is reachable.

### Chrome's per-connection consent prompt (M144+) and the share proxy

Chrome M144+ asks you to approve **every new websocket connection** to the
remote debugging port ("Allow remote debugging?"), and offers no way to
remember the choice. This applies to any Chrome whose debugging port was not
user-initiated at launch — e.g. the port was opened by tooling rather than by
starting Chrome with `--remote-debugging-port` yourself. (A Chrome *launched*
with the port plus a dedicated `--user-data-dir` bypasses the dialog
entirely.) Without the share proxy, every attach — server start,
`/browser/restart`, the `/health` recovery — is a fresh connection and a fresh
dialog, and retry loops can stack several.

The share proxy is **on by default** for the `cdp` backend: the server holds
**one** upstream CDP websocket to Chrome — approved once — and re-serves it on
`127.0.0.1:9333`. The backend's Playwright driver connects to the proxy instead
of to Chrome directly, so every re-attach is a new *local* connection that
reuses the already-approved upstream one:

```bash
uv run agent-browser --backend cdp
# approve the Chrome dialog once; re-attaches no longer prompt
# --no-cdp-share attaches directly (prompt on every re-attach)
```

- One approval per **server run**: restarting agent-browser — or Chrome
  itself — needs one new approval; the upstream connection cannot outlive its
  process.
- One local client at a time (the backend's driver is the only one); the proxy
  binds loopback only.
- When a client disconnects, the proxy detaches its CDP sessions and disables
  auto-attach, so your Chrome keeps working normally between agent sessions
  (no tabs left paused on `waitForDebuggerOnStart`).
- `/health` reports the proxy state under `browser.cdpShare` (`upstream`,
  `upstreamConnects`, `downstreamConnected`, `liveSessions`).
- Configuration: `[cdp]` keys `share` (default `true`) and `share_port`, env vars
  `AGENT_BROWSER_CDP_SHARE` / `AGENT_BROWSER_CDP_SHARE_PORT`, flags
  `--cdp-share` / `--no-cdp-share` / `--cdp-share-port`.

## The captcha / login workflow

This is the reason the server is headed. A captcha is built to defeat *solving*,
not *noticing*, so the server tells the agent on the same response that landed
on the wall: every `act`/`batch` result carries `challenge` when one is showing.

1. The batch response comes back with `challenge` (captcha, login wall, 2FA,
   "verify you are human", cookie consent that blocks the page) plus a `hint`.
2. The agent **stops issuing actions** and calls:
   ```bash
   curl -s -X POST localhost:8787/tabs/default/focus
   ```
3. The agent asks the user to solve it in the visible browser window.
4. The user solves it — clicks, types, opens a password manager, whatever.
5. The user says it is solved. The agent takes one snapshot to confirm, then
   resumes the loop.

Do not reload, navigate, or close the tab while the user is working, and do not
poll in a loop: the user reports when the challenge is gone. The profile is
persistent, so a login survives restarts.

JavaScript dialogs are handled separately: they block the page until accepted
or dismissed. The server holds the dialog open and exposes it:

```bash
curl -s localhost:8787/tabs/default/dialog
# {"id":"t1","dialog":{"kind":"alert","message":"hello",...}}
curl -s -X POST localhost:8787/tabs/default/dialog \
  -H 'content-type: application/json' -d '{"accept": true}'
```

A pending dialog also appears in `GET /health` under `pendingDialogs`, and can
be handled with the `acceptDialog` action. To avoid a permanently frozen page,
dialogs are auto-dismissed after `--dialog-timeout` (default 30 s, `0` = never).

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | Route index |
| `GET` | `/health` | Backend, browser version, connection state, profile (camoufox), tabs, pending dialogs, cursor (`?challenges=1` also checks each tab); relaunches or re-attaches a dead browser and reports `recovered` |
| `GET` | `/actions` | Action vocabulary |
| `POST` | `/browser/restart` | Recovery from `browser_closed`: relaunch on the same profile (`camoufox`) or re-attach (`cdp`) |
| `GET` | `/tabs` | List tabs (most-recently-used marked `active`) |
| `POST` | `/tabs` | Open a tab `{"url": "..."}` |
| `DELETE` | `/tabs/:id` | Close a tab |
| `POST` | `/tabs/:id/focus` | Raise the headed window |
| `GET` | `/tabs/:id/snapshot` | Compact snapshot (`?maxNodes=&scope=&includeText=`) |
| `GET` | `/tabs/:id/challenge` | Heuristic challenge/captcha detection (also flagged in every `act`/`batch` result) |
| `POST` | `/tabs/:id/act` | Run one action |
| `POST` | `/tabs/:id/batch` | **Run N actions → N deltas** (hot path) |
| `GET` | `/tabs/:id/dialog` | Pending JavaScript dialog, if any |
| `POST` | `/tabs/:id/dialog` | Accept/dismiss it |
| `GET` | `/tabs/:id/events` | SSE stream since `?cursor=`, or last N with `?tail=`; filters: `types`, `exclude_url`, `exclude_console_level` |
| `GET` | `/tabs/:id/events.json` | Poll events: newest-first by default, or since `?cursor=` oldest-first; `?tail=&limit=&types=&exclude_url=&exclude_console_level=` |
| `GET` | `/events` | SSE stream across tabs |
| `GET` | `/artifacts/:id` | Fetch stowed bytes (screenshots) |
| `GET`/`POST` | `/mcp` | **MCP interface** (streamable HTTP) — same capabilities as tools |

Tab ids are stable and human-sized (`t1`, `t2`, ...).
`/tabs/default/...` targets the most recently used tab, creating one if none is
open. New tabs (including popups) are adopted automatically.

### MCP interface

The same process and port also serve an [MCP](https://modelcontextprotocol.io)
endpoint (streamable HTTP) at `/mcp`, so an MCP client drives the same browser
as the HTTP API. Point any MCP client at `http://127.0.0.1:8787/mcp`; the tools
mirror the routes above one-to-one:

| Tool | HTTP equivalent |
| --- | --- |
| `health` | `GET /health` |
| `actions_catalog` | `GET /actions` |
| `list_tabs`, `new_tab`, `close_tab`, `focus_tab` | `GET/POST/DELETE /tabs`, `POST /tabs/:id/focus` |
| `snapshot`, `challenge` | `GET /tabs/:id/snapshot`, `GET /tabs/:id/challenge` |
| `act`, `batch` | `POST /tabs/:id/act`, `POST /tabs/:id/batch` |
| `get_dialog`, `handle_dialog` | `GET/POST /tabs/:id/dialog` |
| `events` | `GET /tabs/:id/events.json` (polling) |
| `restart_browser` | `POST /browser/restart` |

Errors that HTTP maps to status codes come back as tool errors
(`isError: true`) carrying the same message and hint, and numeric parameters
carry the same range limits as the HTTP query models (out-of-range values are
rejected with a validation error). Screenshot bytes are stowed server-side like
over HTTP; the tool result carries an `artifact` path **relative to the server
base URL** (the URL you connected to, without `/mcp`) — fetch it over HTTP.

The endpoint validates the `Host`/`Origin` headers (DNS-rebinding protection)
for the addresses the server is bound to. A wildcard bind (`--host 0.0.0.0`)
cannot be allowlisted, so the server **refuses to start** there unless you
explicitly pass `--mcp-allow-wildcard` (env `AGENT_BROWSER_MCP_ALLOW_WILDCARD`,
config `server.mcp_allow_wildcard`), which disables that validation on `/mcp`.

### Snapshots

```json
{
  "url": "https://example.com/signup",
  "title": "Sign up",
  "scroll": {"y": 0, "maxY": 1240},
  "counts": {"heading": 1, "textbox": 2, "button": 1},
  "nodes": [
    {"ref": "e3", "role": "textbox", "name": "Email"},
    {"ref": "e6", "role": "button", "name": "Create account"}
  ],
  "truncated": true
}
```

Refs are stored on the element as `data-cf-ref`. They are handles, not CSS:
act on them with `{"ref": "e6"}`. If the page changed and an element is gone,
the action fails with `code: "not_found"` and the response includes a fresh
snapshot so the agent can re-target in the same turn. Open shadow roots are
included in snapshots and in ref-based actions.

### Batch response

```json
{
  "cursor": 42,
  "results": [
    {"i": 0, "action": "navigate", "ok": true, "ms": 112, "result": {...}, "events": {...}}
  ],
  "snapshot": {...}
}
```

A command-level failure is still HTTP 200; it is data, not a transport error.
Malformed requests, unknown tabs and invalid bodies use 4xx. Two knobs keep the
payload small: `events` (`none` | `summary` | `full`, default `summary`) and
`observe` (`auto` | `always` | `never` | `full`). Event highlights are clipped
to ~200 characters so one tracker URL cannot dominate the response.

For the smallest possible payload, pass `"format": "compact"` on `act` or
`batch`. It is a single opt-in switch that forces `observe: "never"` and
`events: "none"` — no trailing snapshot, no per-command event summaries, just
the raw per-action results. It overrides whatever `observe`/`events` say.

A closed browser is the one failure worth special-casing: it returns HTTP 503
with `code: "browser_closed"`, `retryable: true`, and a hint pointing at
`POST /browser/restart`. Inside a batch it appears as a per-command
`error.code`, and `/health` heals it automatically.

## Actions

| Action | What it does |
| --- | --- |
| `navigate` | Go to a URL (`waitUntil`: `commit`, `domcontentloaded`, `load`, `networkidle`, `none`); `waitFor`/`waitForText`/`waitForUrl` | 
| `click` | Click a ref/selector (`button`, `clickCount`, `waitForNav`, `force`) |
| `fill` | Focus and replace a field (`value`, `clear`, `pressEnter`, `delay`) |
| `type` | Type without clearing (`text`, `delay`) |
| `press` | Press a key (`Enter`, `Tab`, `Control+a`, ...) |
| `select` | Choose an option by `value`, `label`, or `index` |
| `hover` | Move the pointer over an element |
| `scroll` | Scroll to a ref/selector, or by `dx`/`dy`; returns the new position. `mode`: `auto` (wheel, JS `scrollBy` fallback if the wheel stalls), `js` (skip wheel), `wheel` (wheel only, surface timeout). `wheelTimeoutMs` bounds the wheel call (default 3000). Fallback results carry `"fallback": "js"`. |
| `check` | Set a checkbox/radio (`checked: true/false`) and verify it |
| `setFiles` | Set files on an `<input type="file">` |
| `dropFiles` | Drop files on a dropzone via dragenter/dragover/drop |
| `screenshot` | Capture PNG/JPEG; returns an artifact handle |
| `wait` | Wait for `ms`, `forSelector` (+`minCount`/`state`), `forText`, `forUrl`, `forFunction`, or `forNetworkIdle` |
| `evaluate` | Evaluate a JS expression in the page |
| `getText` | Read `innerText` from a ref/selector |
| `getHtml` | Read `innerHTML` (or the whole page with no target) |
| `snapshot` | Return a snapshot as the action result |
| `extract` | Extract compact rows from repeated elements with a selector + field map |
| `closeOverlays` | Close cookie/login/dialog overlays (`acceptCookies`, `labels`, `max`) |
| `clickAt` | Click viewport coordinates (`x`, `y`); useful for canvas and iframe widgets |
| `history` | `direction: "back"` or `"forward"` |
| `reload` | Reload the page |
| `acceptDialog` | Accept/dismiss the pending JS dialog |

Actions accept either a `ref` from a snapshot or a CSS `selector`. Playwright
dispatches input through the browser's native input pipeline (Juggler on
Camoucat, the CDP `Input` domain on Chrome), so pages see trusted events, not
synthetic DOM calls.
Add `"frame": "#iframe-selector"` (or a list for nested frames) to target a
control inside an iframe. `clickAt` is the coordinate fallback for canvas and
cross-origin widgets. `dropFiles` is main-document only; use `setFiles` for a
file input inside an iframe.

`extract` is the fast path for list pages:

```json
{"action":"extract","selector":"[data-testid=property-card]",
 "fields":{"title":"[data-testid=title]",
           "price":"[data-testid=price-and-discounted-price]",
           "link":{"selector":"a","attr":"href"}},
 "limit":30}
```

A field is a selector string, or an object with `selector` plus `attr`, `html`,
`value`, or `all`. `includeText` adds the row's collapsed text. `scope`
restricts the row search, `timeoutMs` optionally waits for rows, and `required`
turns an empty result into a `not_found` error.

`closeOverlays` only clicks controls inside dialog/cookie/modal-looking
containers. It does not accept cookies unless `acceptCookies: true`. If a click
is covered, it fails immediately with `code: "blocked"` and a `blocker`
description rather than waiting out the action timeout.

`setFiles` and `dropFiles` accept absolute host paths. `dropFiles` builds real
`File` objects in the page's main world, which is why it needs main-world
evaluation (the default).

Screenshots are stored out-of-band: the JSON contains
`{"artifact": "/artifacts/<id>", "format": "png", "bytes": 12345}` instead of
hundreds of KB of base64.

## Events

Event types: `console`, `pageerror`, `request`, `response`, `requestfailed`,
`navigation`, `load`, `domcontentloaded`, `dialog`, `dialogtimeout`, `download`,
`popup`, `tab`, `tabclosed`, `crash`, `browser`.

Per-command deltas are scoped to the current tab and navigation epoch: tracker
failures from the previous document and messages from browser extensions
(`moz-extension://`, `chrome-extension://`) are filtered out.

### Challenge detection

The detector is heuristic, and deliberately biased toward recall: a missed
challenge makes the agent click a widget it can never satisfy, while a false
positive costs one line of "no, carry on". It runs on every `act`/`batch` and
uses the signals a bot wall leaks without being defeated:

- the shell's words and `<title>` ("Just a moment…", "Verify you are human")
- challenge frames: their `title`/`aria-label` and `src` host
  (`challenges.cloudflare.com`, `hcaptcha.com`, `captcha-delivery.com`, …) —
  the frame *body* stays sealed, the attributes do not
- vendor markers left in the DOM (`cf-turnstile`, `g-recaptcha`, `#challenge-stage`)
- the document response: `401/403/429/503` with a near-empty body, plus
  `cf-mitigated: challenge` and vendor `server`/WAF headers

```bash
curl -s localhost:8787/tabs/default/challenge
# {"id":"t1","url":"...","challenge":{"detected":true,"kind":"cloudflare",...}}
curl -s 'localhost:8787/health?challenges=1'
```

When it fires, stop acting, call `/focus`, ask the user to solve it, and resume
once they say it is done — do not poll, reload or re-navigate.

```bash
curl -N 'localhost:8787/tabs/default/events?cursor=0'
```

Frames are `event: <type>` with `id: <seq>`. Reconnect with
`?cursor=<lastSeq>` to resume. If the cursor predates the retained buffer, the
stream emits an `event: dropped` frame instead of silently skipping. Filter by
type with `?types=navigation,pageerror,response`. Use `?tail=N` to replay only
the last N events before switching to the live stream.

High-frequency identical events (console lines, repeated requests) coalesce
within a 400 ms window; the frame carries a `count`.

Prefer polling? `GET /tabs/:id/events.json` has two modes:

- **No cursor** (the default): returns the most recent events, **newest
  first**, capped at 100. Use `?tail=N` to change the count. The response
  includes `"order": "newest_first"` and a `cursor` pointing at the newest
  event returned, so the next poll can pass `?cursor=<that>` to catch newer
  events.
- **`?cursor=N`**: returns events after that sequence, **oldest first**
  (chronological), paged by `?limit=`. The response includes
  `"order": "oldest_first"`, the next `cursor`, and a `more` flag.

Both modes accept `?types=` and `?exclude_url=` filters. Use
`?exclude_console_level=warning,debug` to drop console events at specific
levels (comma-separated; only affects `console` events, not `pageerror`).

`exclude_url` and `exclude_console_level` can also be set server-wide via
`--exclude-url` / `--exclude-console-level`, the `AGENT_BROWSER_EXCLUDE_URL` /
`AGENT_BROWSER_EXCLUDE_CONSOLE_LEVEL` env vars, or `exclude_url_patterns` /
`exclude_console_levels` under `[server]` in the TOML config. A per-request
query param overrides the server-wide value. Server-wide filters also apply
to batch/act result deltas.

## Profile and identity

Applies to the `camoufox` backend; with `cdp` the browser is Chrome and the
profile is Chrome's own.

- Default profile: `~/.agent-browser/profile` (`--profile`, `AGENT_BROWSER_PROFILE`).
- It is a real persistent Firefox profile: cookies, logins, local storage,
  history and `about:config` state survive restarts.
- A fingerprint is drawn once and stored in `fingerprint.json` beside the
  profile. Camoucat would otherwise draw a new identity on every launch, which
  makes a persistent profile incoherent. Override the target OS with `--os`
  (default: the host OS); changing it draws a new identity. `--rotate-fingerprint`
  forces a new one.
- The fingerprint is a normal fpgen fingerprint generated by Camoucat itself.

### Keeping the profile consistent

Use the same `--profile` across runs; that is the whole point. A stable profile
keeps cookies, logins, history, and the exact identity (UA, screen, WebGL,
canvas, audio and font metrics stay put across restarts). `/health` reports
`browser.fingerprint.reused: true` from the second launch onward.

A brand-new profile still looks brand-new. Warm it with ordinary browsing
before putting it to work:

```bash
make warm        # or: uv run python scripts/warm_profile.py http://127.0.0.1:8787
```

The helper visits Google, Wikipedia, GitHub, YouTube, Reddit, Hacker News,
Stack Overflow and BBC News, and accepts an obvious cookie-consent screen. It
does not log in anywhere. Pass `--site URL` (repeatable) to choose your own.

One server per profile: the profile contains a `server.pid` lock. A second
server pointed at the same profile refuses to start with an actionable message
instead of corrupting the profile. If a server was killed hard, the next start
sees a dead pid and reclaims the lock; a recycled pid is checked against the
process command line.

Do not change `--os` on an established profile unless you intend to rotate the
identity, and do not run `--rotate-fingerprint` casually: both make the profile
look like a different machine.

## Stealth notes

Camoucat spoofs values in C++, so `navigator`, headers, fonts, WebGL, audio and
canvas agree without page-world JavaScript overrides. Defaults here:

- headed (`--headless` disables),
- human cursor movement (on by default; `--no-humanize` is ~5x faster for
  mouse-driven clicks, which matters in long agent loops),
- host-OS identity (not a random OS mixture),
- a persistent profile and stable fingerprint,
- uBlock Origin, enabled by Camoucat by default.

**Main-world evaluation is enabled by default.** Camoucat's isolated world is a
stealth feature, but it hides page globals from `evaluate` and makes page-owned
objects (notably a `DataTransfer` with files) invisible to the page's own event
listeners. Agents need both. If maximum isolation matters more, pass
`--isolated-eval`; `evaluate` then cannot see page globals and `dropFiles` is
unavailable.

No browser is undetectable. Camoucat presents Firefox; sites that require
Chromium features will behave differently, and anti-bot vendors still look for
inconsistencies.

The `cdp` backend is stock Chrome driven over the DevTools protocol: no
fingerprint spoofing, no humanized cursor, and automation tells (CDP runtime
enablement, `navigator.webdriver`) are visible to anti-bot vendors. Use it for
convenience and Chromium compatibility, not for stealth.

## CLI

```
agent-browser [options]

  --config <path>       TOML config file (default: ./agent-browser.toml or
                        ~/.config/agent-browser/config.toml when present)
  --backend <name>      camoufox (default) or cdp
  --cdp-url <url>       CDP endpoint for --backend cdp (default http://127.0.0.1:9222)
  --cdp-share           Share one approved CDP websocket across re-attaches
                        (default on; see the consent-prompt section below)
  --no-cdp-share        Attach directly; every re-attach then re-triggers
                        Chrome's per-connection consent prompt
  --cdp-share-port <n>  Local port for the share proxy (default 9333)
  --http-port <n>       HTTP port (default 8787)
  --host <addr>         Bind address (default 127.0.0.1)
  --headless            No window
  --virtual-display     Linux: headed on a private Xvfb display
  --profile <dir>       Profile directory (default ~/.agent-browser/profile)
  --os <name>           host|linux|macos|windows|random (default host)
  --locale <tags>       Comma-separated locale(s), e.g. en-US,fr-FR
  --geoip               Derive timezone/locale from the proxy exit IP
  --proxy <url>         http://user:pass@host:8080
  --no-humanize         Disable human cursor movement
  --block-images / --block-webrtc / --block-webgl
  --disable-coop        Allow clicking cross-origin iframe widgets (e.g. Turnstile)
  --enable-cache
  --fast                Latency preset for bulk reading: cache + light humanize + short settle
  --replace             Stop a server that still holds this profile, then start
  --isolated-eval       Run page JS in Camoucat's isolated world
  --executable <path>   Custom Camoucat binary
  --rotate-fingerprint  Draw and store a new identity
  --arg <flag>          Extra browser argument (repeatable)
  --settle-ms <n>       Default settle budget after mutating actions (250)
  --exclude-url <list>  Comma-separated URL substrings; matching network
                        events are dropped from streams and batch deltas
  --exclude-console-level <list>
                        Comma-separated console levels (e.g. warning,debug);
                        matching console events are dropped from streams and
                        batch deltas
  --dialog-timeout <ms> Auto-dismiss JS dialogs after this (30000; 0 = never)
  --mcp-allow-wildcard  Allow the MCP endpoint on a wildcard bind (refused by
                        default; disables Host/Origin validation on /mcp)
  --debug               Include stack traces in error responses
  --print-config        Print the resolved configuration as TOML and exit
  --version
```

Environment: `AGENT_BROWSER_BACKEND`, `AGENT_BROWSER_HOST`, `AGENT_BROWSER_PORT`,
`AGENT_BROWSER_SETTLE_MS`, `AGENT_BROWSER_PROFILE`, `AGENT_BROWSER_OS`,
`AGENT_BROWSER_HEADLESS` (`1`/`true`/`virtual`), `AGENT_BROWSER_CDP_URL`,
`AGENT_BROWSER_CDP_SHARE`, `AGENT_BROWSER_CDP_SHARE_PORT`,
`AGENT_BROWSER_MCP_ALLOW_WILDCARD`,
`AGENT_BROWSER_EXCLUDE_URL`, `AGENT_BROWSER_EXCLUDE_CONSOLE_LEVEL`.

## Configuration

Options are layered, lowest precedence first: **defaults < TOML file <
environment < command-line flags**. `--print-config` shows the resolved result.

The TOML file (passed with `--config`, or found implicitly at
`./agent-browser.toml` / `~/.config/agent-browser/config.toml`) mirrors the
code structure — common server options, then one section per backend:

```toml
backend = "camoufox"        # or "cdp"

[server]                    # common: host, port, timeouts, debug
http_port = 8787
settle_ms = 250

[camoufox]                  # only honored when backend = "camoufox"
profile = "~/.agent-browser/profile"
headless = false            # or "virtual"
os = "host"                 # or linux|macos|windows|random
humanize = true

[cdp]                       # only honored when backend = "cdp"
cdp_url = "http://127.0.0.1:9222"
share = true                # one approved upstream websocket per server run
```

Only the section of the selected backend is honored; the other is declarative,
so one file can describe both backends. Unknown keys are rejected so typos
never pass silently. Flags and env vars for the *non-selected* backend are
rejected with an error (passing `--headless` with `--backend cdp` is almost
always a mistake); `[camoufox]`/`[cdp]` sections in the file are not.

## Make targets

`make` / `make help` lists everything.

| Target | Purpose |
| --- | --- |
| `install` / `deps` | `uv sync` |
| `browser` | Download the Camoucat build |
| `doctor` | Show uv, Camoucat, Playwright and browser state |
| `start` / `start-headless` / `start-virtual` | Run the server |
| `warm` | Visit common sites to seed profile cookies/history |
| `demo` | Run the example agent loop |
| `lint` / `format` / `format-check` / `check` | Ruff and syntax checks |
| `test` / `test-headed` | Hermetic browser tests |
| `ci` | install + check + test |
| `clean` / `clean-profile` | Housekeeping |

Override variables, e.g. `make start HTTP_PORT=8790 PROFILE=/tmp/p`.

## Testing

```bash
uv run pytest                 # headless
SMOKE_HEADED=1 uv run pytest  # headed (opens a window)
```

The suite runs every test against **both backends**: the `camoufox` lane
launches a real Camoucat with a temporary profile, and the `cdp` lane launches
a scratch headless Chrome (`--remote-debugging-port=0`; skipped with an
explicit message when no Chrome is found — set `CHROME_BIN` to point at one).
The `cdp` lane attaches directly (`share = false`); the shared-websocket mode
has its own tests in `tests/test_cdp_share.py`.
Both lanes start the server in-process and drive it against local HTTP
fixtures — no network required. It covers snapshots and refs, batched
fill/select/check/click, console coalescing, page errors, network events,
stale-ref recovery, screenshots and artifacts, event paging and SSE, dialogs,
`setFiles`, `dropFiles`, history/reload, tab lifecycle, challenge detection,
and stop-on-error.

## Layout

```
src/agent_browser/
  browser.py     backend dispatcher + shared BrowserHandle
  backends/      camoufox.py (launch, profile, fingerprint) and cdp.py (attach)
  manager.py     context and tab lifecycle, MRU tab, health
  session.py     one page: Playwright event wiring, evaluation, dialogs
  observe.py     in-page snapshot JS (refs, roles, names)
  actions.py     Playwright action vocabulary
  executor.py    batch runner, per-command deltas, settling
  events.py      bounded coalescing event bus + summarizer
  server.py      FastAPI routes, SSE, artifacts
  challenge.py   heuristic captcha/challenge detection
  config.py      layered configuration (defaults < TOML < env < flags)
  cli.py         agent-browser entry point
tests/           pytest suite (both backend lanes) + local fixtures
examples/        agent loop example
scripts/         warm_profile.py (seed a new profile)
```

## Security

The API grants full control of a real browser profile. It binds to
`127.0.0.1` and ships no authentication. Do not expose it to a network.
`setFiles`/`dropFiles` accept arbitrary local paths, and `evaluate` runs
arbitrary JavaScript in the page. Under `--backend cdp` that control extends
to whatever Chrome you attached to, including your daily-driver tabs.

## Known limitations

- **One browser per server.** The context lives in-process; do not run
  multiple uvicorn workers.
- **`cdp` acts on your real Chrome.** Tab closes, dialog dismissals and
  overlay clicks land in the browser you see; use a dedicated Chrome profile
  for agent work.
- **Backend differences leak through.** Camoucat-only launch flags are
  rejected under `cdp`; history navigation settles by polling rather than
  load events there.
- **Firefox or Chromium, depending on backend.** Chromium-only features
  differ under `camoufox`; Firefox-only behavior differs under `cdp`.
- **Action timeouts cancel the waiter, not necessarily the browser-side work.**
- **Coalescing is lossy at cursor boundaries**, as with any merged stream.
- **`--virtual-display` needs Xvfb and `setpriv`**, and has no GPU.
- **Headless is less useful for this project** by design; use it for tests or
  unattended work, not captcha flows.
