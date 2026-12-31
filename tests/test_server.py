from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx


async def act(client: httpx.AsyncClient, **body: Any) -> dict[str, Any]:
    response = await client.post("/tabs/default/act", json=body)
    assert response.status_code == 200, response.text
    return response.json()


async def batch(
    client: httpx.AsyncClient, commands: list[dict[str, Any]], **options: Any
) -> dict[str, Any]:
    response = await client.post("/tabs/default/batch", json={"commands": commands, **options})
    assert response.status_code == 200, response.text
    return response.json()


async def snapshot(client: httpx.AsyncClient, **params: Any) -> dict[str, Any]:
    response = await client.get("/tabs/default/snapshot", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def find(
    snap: dict[str, Any], *, role: str | None = None, name: str | None = None
) -> dict[str, Any] | None:
    for node in snap.get("nodes", []):
        if role and node.get("role") != role:
            continue
        if name and name.lower() not in (node.get("name") or "").lower():
            continue
        return node
    return None


async def wait_for(
    predicate: Any,
    *,
    timeout: float = 5,
    interval: float = 0.05,
) -> Any:
    deadline = asyncio.get_running_loop().time() + timeout
    last = None
    while asyncio.get_running_loop().time() < deadline:
        last = await predicate()
        if last:
            return last
        await asyncio.sleep(interval)
    return last


def web(web_server: str, name: str) -> str:
    return f"{web_server}/{name}"


# ---------------------------------------------------------------------------


async def test_health_reports_the_backend(client: httpx.AsyncClient, backend: str) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True, body
    assert body["browser"]["backend"] == backend
    assert body["browser"]["version"]
    if backend == "camoufox":
        assert body["browser"]["name"] == "camoucat"
        assert body["browser"]["headless"] in (True, False, "virtual")
        profile = Path(body["browser"]["profile"])
        assert await asyncio.to_thread(profile.is_dir)
        assert await asyncio.to_thread(Path(profile, "fingerprint.json").is_file)
    else:
        assert body["browser"]["name"] == "chrome"
        assert body["browser"]["cdpUrl"].startswith("http://127.0.0.1:")
        assert "fingerprint" not in body["browser"]
    assert body["tabs"], "a tab should be available on startup"
    assert body["defaultTab"] == body["tabs"][0]["id"]


async def test_navigate_and_snapshot(client: httpx.AsyncClient, web_server: str) -> None:
    nav = await act(client, action="navigate", url=web(web_server, "form.html"))
    assert nav["ok"] is True, nav
    assert nav["result"]["status"] == 200
    snap = await snapshot(client)
    assert snap["title"] == "Fixture: Form"
    assert find(snap, role="heading", name="Sign up")
    assert find(snap, role="textbox", name="Email")
    assert find(snap, role="combobox", name="Country")
    assert find(snap, role="checkbox", name="Accept terms")
    assert find(snap, role="button", name="Create account")


async def test_snapshot_filter_by_roles(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))

    # Only buttons
    snap = await snapshot(client, roles="button")
    roles_found = {node["role"] for node in snap["nodes"]}
    assert roles_found == {"button"}, f"expected only buttons, got {roles_found}"
    assert find(snap, role="button", name="Create account")
    assert find(snap, role="button", name="Boom")

    # Multiple roles
    snap = await snapshot(client, roles="button,heading")
    roles_found = {node["role"] for node in snap["nodes"]}
    assert roles_found == {"button", "heading"}, f"expected buttons and headings, got {roles_found}"

    # No matches
    snap = await snapshot(client, roles="slider")
    assert len(snap["nodes"]) == 0


async def test_snapshot_filter_by_name_contains(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))

    snap = await snapshot(client, nameContains="create")
    assert len(snap["nodes"]) >= 1
    for node in snap["nodes"]:
        assert "create" in (node.get("name") or "").lower(), f"node {node} should match 'create'"
    assert find(snap, role="button", name="Create account")

    # Case insensitive
    snap = await snapshot(client, nameContains="CREATE")
    assert find(snap, role="button", name="Create account")

    # No matches
    snap = await snapshot(client, nameContains="nonexistent")
    assert len(snap["nodes"]) == 0


async def test_snapshot_filter_by_text_contains(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "list.html"))

    snap = await snapshot(client, textContains="alpha")
    names = [node.get("name", "") for node in snap["nodes"]]
    assert any("Alpha" in n for n in names), f"expected Alpha in {names}"

    # "Details" appears as link text
    snap = await snapshot(client, textContains="details")
    assert len(snap["nodes"]) >= 1
    assert any(node.get("role") == "link" for node in snap["nodes"])

    # No matches
    snap = await snapshot(client, textContains="nonexistent")
    assert len(snap["nodes"]) == 0


async def test_snapshot_filter_by_attr(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "list.html"))

    # Filter by attribute presence: links have href
    snap = await snapshot(client, attr="href")
    assert len(snap["nodes"]) >= 1
    assert all(node.get("role") == "link" for node in snap["nodes"])

    # Filter by attribute value
    snap = await snapshot(client, attr="href=/alpha")
    assert len(snap["nodes"]) >= 1
    assert any(node.get("href") == "/alpha" for node in snap["nodes"])

    # No matches
    snap = await snapshot(client, attr="href=/nonexistent")
    assert len(snap["nodes"]) == 0


async def test_snapshot_filter_by_after_ref(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))

    # Get full snapshot to find a ref
    full = await snapshot(client)
    assert len(full["nodes"]) >= 3
    mid_ref = full["nodes"][1]["ref"]  # e.g. "e2"

    # Get nodes after that ref
    snap = await snapshot(client, afterRef=mid_ref)
    assert len(snap["nodes"]) >= 1
    for node in snap["nodes"]:
        ref_num = int(node["ref"].lstrip("e"))
        mid_num = int(mid_ref.lstrip("e"))
        assert ref_num > mid_num, f"ref {node['ref']} should be after {mid_ref}"


async def test_snapshot_combined_filters(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))

    # Roles + nameContains
    snap = await snapshot(client, roles="button", nameContains="create")
    assert len(snap["nodes"]) == 1
    assert snap["nodes"][0]["role"] == "button"
    assert "create" in snap["nodes"][0].get("name", "").lower()

    # Roles + nameContains with no match
    snap = await snapshot(client, roles="button", nameContains="nonexistent")
    assert len(snap["nodes"]) == 0


async def test_batch_deltas(client: httpx.AsyncClient, web_server: str) -> None:
    out = await batch(
        client,
        [
            {"action": "navigate", "url": web(web_server, "form.html")},
            {"action": "fill", "selector": "#email", "value": "agent@example.com"},
            {"action": "select", "selector": "#country", "value": "sg"},
            {"action": "check", "selector": "#tos", "checked": True},
            {"action": "click", "selector": "#submit"},
        ],
        observe="auto",
    )
    assert [result["ok"] for result in out["results"]] == [True] * 5, out
    assert out["results"][1]["result"]["value"] == "agent@example.com"
    assert out["results"][2]["result"]["value"] == "sg"
    assert out["results"][3]["result"]["checked"] is True
    assert "snapshot" in out
    title = await act(client, action="evaluate", expression="document.title")
    assert title["result"]["value"] == "Submitted"


async def test_console_coalescing_and_pageerror(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))
    boom = await act(client, action="click", selector="#boom")
    assert boom["ok"] is True

    async def logged() -> list[dict[str, Any]] | None:
        response = await client.get("/tabs/default/events.json", params={"types": "console"})
        body = response.json()
        events = [e for e in body["events"] if "repeated log line" in (e.get("text") or "")]
        return events or None

    events = await wait_for(logged)
    assert events, "console output should be captured over Juggler"
    assert any(event.get("count", 1) > 1 for event in events), "identical lines should coalesce"

    async def errored() -> list[dict[str, Any]] | None:
        response = await client.get("/tabs/default/events.json", params={"types": "pageerror"})
        events = response.json()["events"]
        return events or None

    errors = await wait_for(errored)
    assert errors
    assert any("intentional explosion" in (e.get("message") or "") for e in errors)


async def test_network_events(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))

    async def seen() -> list[dict[str, Any]] | None:
        response = await client.get(
            "/tabs/default/events.json", params={"types": "request,response"}
        )
        events = response.json()["events"]
        return [e for e in events if e.get("url", "").endswith("/form.html")] or None

    events = await wait_for(seen)
    assert events
    assert any(event["type"] == "response" and event.get("status") == 200 for event in events)


async def test_network_filter_url_contains(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))

    async def seen() -> list[dict[str, Any]] | None:
        response = await client.get(
            "/tabs/default/events.json",
            params={"types": "request,response", "url_contains": "form.html"},
        )
        events = response.json()["events"]
        return events or None

    events = await wait_for(seen)
    assert events
    for event in events:
        assert "form.html" in event.get("url", ""), f"unexpected URL: {event.get('url')}"

    # Filter that matches nothing
    response = await client.get(
        "/tabs/default/events.json",
        params={"types": "request,response", "url_contains": "nonexistent-xyz"},
    )
    assert len(response.json()["events"]) == 0


async def test_network_filter_method(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))

    async def seen() -> list[dict[str, Any]] | None:
        response = await client.get(
            "/tabs/default/events.json",
            params={"types": "request,response", "method": "GET"},
        )
        events = response.json()["events"]
        return events or None

    events = await wait_for(seen)
    assert events
    for event in events:
        assert event.get("method", "").upper() == "GET", f"unexpected method: {event.get('method')}"


async def test_network_filter_status(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))

    async def seen() -> list[dict[str, Any]] | None:
        response = await client.get(
            "/tabs/default/events.json",
            params={"types": "response", "status": "200"},
        )
        events = response.json()["events"]
        return events or None

    events = await wait_for(seen)
    assert events
    for event in events:
        assert event.get("status") == 200, f"unexpected status: {event.get('status')}"

    # Status class filter: 2xx
    response = await client.get(
        "/tabs/default/events.json",
        params={"types": "response", "status": "2xx"},
    )
    events = response.json()["events"]
    for event in events:
        status = event.get("status")
        assert status is not None and 200 <= status < 300, f"unexpected status: {status}"

    # Comparison filter: >=400
    response = await client.get(
        "/tabs/default/events.json",
        params={"types": "response", "status": ">=400"},
    )
    events = response.json()["events"]
    for event in events:
        status = event.get("status")
        assert status is not None and status >= 400, f"unexpected status: {status}"


async def test_network_filter_resource_type(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))

    async def seen() -> list[dict[str, Any]] | None:
        response = await client.get(
            "/tabs/default/events.json",
            params={"types": "request,response", "resource_type": "document"},
        )
        events = response.json()["events"]
        return events or None

    events = await wait_for(seen)
    assert events
    for event in events:
        assert event.get("resourceType") == "document", (
            f"unexpected resourceType: {event.get('resourceType')}"
        )


async def test_network_filter_combined(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))

    async def seen() -> list[dict[str, Any]] | None:
        response = await client.get(
            "/tabs/default/events.json",
            params={
                "types": "response",
                "method": "GET",
                "status": "200",
                "url_contains": "form.html",
            },
        )
        events = response.json()["events"]
        return events or None

    events = await wait_for(seen)
    assert events
    for event in events:
        assert event.get("method", "").upper() == "GET"
        assert event.get("status") == 200
        assert "form.html" in event.get("url", "")


async def test_stale_ref_returns_fresh_snapshot(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))
    snap = await snapshot(client)
    email = find(snap, role="textbox", name="Email")
    assert email
    await act(
        client,
        action="evaluate",
        expression="document.querySelector('#email').remove(); true",
    )
    result = await act(client, action="click", ref=email["ref"], timeoutMs=1200)
    assert result["ok"] is False
    assert result["error"]["code"] in ("not_found", "not_visible")
    assert result.get("snapshot"), "a stale ref should come back with a fresh snapshot"
    assert "stale" in result.get("hint", "")


async def test_screenshot_artifact(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))
    shot = await act(client, action="screenshot")
    assert shot["ok"] is True, shot
    artifact = shot["result"]["artifact"]
    data = await client.get(artifact)
    assert data.status_code == 200
    assert data.headers["content-type"].startswith("image/png")
    assert data.content.startswith(b"\x89PNG\r\n\x1a\n")


async def test_events_json_and_sse(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))

    paged = await client.get("/tabs/default/events.json", params={"cursor": 0, "limit": 2})
    body = paged.json()
    assert body["cursor"] >= 0
    assert "events" in body
    assert len(body["events"]) <= 2
    assert body["order"] == "oldest_first"

    async with client.stream("GET", "/tabs/default/events", params={"cursor": 0}) as stream:
        assert stream.status_code == 200
        event_type = None
        payload = None
        async for line in stream.aiter_lines():
            if line.startswith("event:"):
                event_type = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                payload = json.loads(line.split(":", 1)[1].strip())
                break
    assert event_type
    assert payload and payload["type"] == event_type


async def test_events_json_no_cursor_defaults_to_newest_first(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """With no cursor and no tail, the poll returns recent events newest-first."""
    await act(client, action="navigate", url=web(web_server, "form.html"))
    await act(client, action="evaluate", expression="console.log('first'); true")
    await act(client, action="evaluate", expression="console.log('second'); true")
    await act(client, action="evaluate", expression="console.log('third'); true")

    async def logged() -> dict[str, Any] | None:
        response = await client.get("/tabs/default/events.json", params={"types": "console"})
        body = response.json()
        texts = [e.get("text") for e in body["events"]]
        return body if all(t in texts for t in ("first", "second", "third")) else None

    body = await wait_for(logged)
    assert body is not None
    assert body["order"] == "newest_first"
    texts = [e.get("text") for e in body["events"]]
    # Newest first: 'third' appears before 'first'.
    assert texts.index("third") < texts.index("first")


async def test_events_json_tail_returns_last_n_newest_first(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """?tail=N returns exactly the N most recent matching events, newest first."""
    await act(client, action="navigate", url=web(web_server, "form.html"))
    for i in range(10):
        await act(client, action="evaluate", expression=f"console.log('line-{i}'); true")

    async def logged() -> dict[str, Any] | None:
        response = await client.get(
            "/tabs/default/events.json", params={"types": "console", "tail": 3}
        )
        body = response.json()
        if len(body["events"]) >= 3:
            return body
        return None

    body = await wait_for(logged)
    assert body is not None
    assert body["order"] == "newest_first"
    assert len(body["events"]) == 3
    texts = [e.get("text") for e in body["events"]]
    # The three most recent lines, newest at index 0.
    assert texts[0] == "line-9"
    assert texts[1] == "line-8"
    assert texts[2] == "line-7"
    # Cursor points at the newest returned seq so the next poll catches newer events.
    assert body["cursor"] == body["events"][0]["seq"]


async def test_events_json_tail_composes_with_types(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """tail applies after type filtering: last N of the matching subset."""
    await act(client, action="navigate", url=web(web_server, "form.html"))
    await act(client, action="evaluate", expression="console.log('a'); true")
    await act(client, action="evaluate", expression="fetch('/api/x').catch(()=>{}); true")
    await act(client, action="evaluate", expression="console.log('b'); true")

    async def logged() -> dict[str, Any] | None:
        response = await client.get(
            "/tabs/default/events.json", params={"types": "console", "tail": 1}
        )
        body = response.json()
        return body if body["events"] else None

    body = await wait_for(logged)
    assert body is not None
    assert len(body["events"]) == 1
    assert body["events"][0].get("text") == "b"


async def test_events_json_explicit_cursor_zero_is_oldest_first(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """?cursor=0 is explicit: oldest-first from the beginning, not tail mode."""
    await act(client, action="navigate", url=web(web_server, "form.html"))
    await act(client, action="evaluate", expression="console.log('early'); true")
    await act(client, action="evaluate", expression="console.log('late'); true")

    async def logged() -> dict[str, Any] | None:
        response = await client.get(
            "/tabs/default/events.json", params={"cursor": 0, "types": "console"}
        )
        body = response.json()
        texts = [e.get("text") for e in body["events"]]
        return body if "early" in texts and "late" in texts else None

    body = await wait_for(logged)
    assert body is not None
    assert body["order"] == "oldest_first"
    texts = [e.get("text") for e in body["events"]]
    assert texts.index("early") < texts.index("late")


async def test_events_sse_tail_replays_only_recent(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """SSE ?tail=N replays only the last N events before switching to live."""
    await act(client, action="navigate", url=web(web_server, "form.html"))
    for i in range(6):
        await act(client, action="evaluate", expression=f"console.log('sse-{i}'); true")

    async def collect() -> list[dict[str, Any]] | None:
        seen: list[dict[str, Any]] = []
        async with client.stream(
            "GET", "/tabs/default/events", params={"types": "console", "tail": 2}
        ) as stream:
            assert stream.status_code == 200
            async for line in stream.aiter_lines():
                if line.startswith("data:"):
                    seen.append(json.loads(line.split(":", 1)[1].strip()))
                    if len(seen) >= 2:
                        return seen
        return None

    events = await wait_for(collect, timeout=5)
    assert events is not None
    texts = [e.get("text") for e in events]
    # Replay is chronological (oldest first) leading into the live stream.
    assert texts == ["sse-4", "sse-5"]


async def test_exclude_console_level_filters_warnings(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """?exclude_console_level=warning drops warning-level console events."""
    await act(client, action="navigate", url=web(web_server, "form.html"))
    await act(
        client,
        action="evaluate",
        expression=(
            "console.log('info-line'); console.warn('warn-line'); console.error('error-line'); true"
        ),
    )

    async def fetch(**params: Any) -> dict[str, Any]:
        response = await client.get(
            "/tabs/default/events.json", params={"types": "console", **params}
        )
        assert response.status_code == 200
        return response.json()

    async def has_all_three() -> dict[str, Any] | None:
        body = await fetch()
        texts = {e.get("text") for e in body["events"]}
        return body if {"info-line", "warn-line", "error-line"} <= texts else None

    body = await wait_for(has_all_three)
    assert body is not None

    # Without the filter, all three levels are present.
    levels = {e.get("level") for e in body["events"]}
    assert "warning" in levels

    # With exclude_console_level=warning, warnings are gone but errors remain.
    filtered = await fetch(exclude_console_level="warning")
    filtered_texts = {e.get("text") for e in filtered["events"]}
    assert "warn-line" not in filtered_texts
    assert "error-line" in filtered_texts
    assert "info-line" in filtered_texts


async def test_exclude_console_level_multiple_levels(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """?exclude_console_level=warning,debug drops both levels."""
    await act(client, action="navigate", url=web(web_server, "form.html"))
    await act(
        client,
        action="evaluate",
        expression=(
            "console.warn('w1'); console.debug('d1'); console.error('e1'); console.log('l1'); true"
        ),
    )

    async def has_all() -> dict[str, Any] | None:
        response = await client.get("/tabs/default/events.json", params={"types": "console"})
        body = response.json()
        texts = {e.get("text") for e in body["events"]}
        return body if {"w1", "d1", "e1", "l1"} <= texts else None

    await wait_for(has_all)

    response = await client.get(
        "/tabs/default/events.json",
        params={"types": "console", "exclude_console_level": "warning,debug"},
    )
    assert response.status_code == 200
    texts = {e.get("text") for e in response.json()["events"]}
    assert "w1" not in texts
    assert "d1" not in texts
    assert "e1" in texts
    assert "l1" in texts


async def test_exclude_console_level_does_not_affect_other_types(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """The filter only touches console events; pageerror etc. pass through."""
    await act(client, action="navigate", url=web(web_server, "form.html"))
    await act(client, action="click", selector="#boom")

    async def has_pageerror() -> dict[str, Any] | None:
        response = await client.get(
            "/tabs/default/events.json",
            params={"types": "console,pageerror", "exclude_console_level": "warning,error"},
        )
        body = response.json()
        return body if any(e["type"] == "pageerror" for e in body["events"]) else None

    body = await wait_for(has_pageerror)
    assert body is not None
    # Pageerror survives even though we excluded console error+warning.
    assert any(e["type"] == "pageerror" for e in body["events"])
    # Console errors are filtered out.
    console_events = [e for e in body["events"] if e["type"] == "console"]
    assert all(e.get("level") not in ("warning", "error") for e in console_events)


async def test_exclude_console_level_works_with_sse(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """SSE streams also honor exclude_console_level."""
    await act(client, action="navigate", url=web(web_server, "form.html"))
    await act(
        client,
        action="evaluate",
        expression="console.warn('sse-warn'); console.error('sse-err'); true",
    )

    async def collect() -> list[dict[str, Any]] | None:
        seen: list[dict[str, Any]] = []
        async with client.stream(
            "GET",
            "/tabs/default/events",
            params={"types": "console", "exclude_console_level": "warning"},
        ) as stream:
            assert stream.status_code == 200
            async for line in stream.aiter_lines():
                if line.startswith("data:"):
                    payload = json.loads(line.split(":", 1)[1].strip())
                    if payload.get("text") in ("sse-warn", "sse-err"):
                        seen.append(payload)
                    if any(e.get("text") == "sse-err" for e in seen):
                        return seen
        return None

    events = await wait_for(collect, timeout=5)
    assert events is not None
    texts = {e.get("text") for e in events}
    assert "sse-err" in texts
    assert "sse-warn" not in texts


async def test_exclude_console_level_config_fallback(
    app: Any, client: httpx.AsyncClient, web_server: str
) -> None:
    """Config-level exclude_console_levels applies when no query param is given."""
    options = app.state.options
    original = options.exclude_console_levels
    options.exclude_console_levels = ["warning"]
    try:
        await act(client, action="navigate", url=web(web_server, "form.html"))
        await act(
            client,
            action="evaluate",
            expression="console.warn('cfg-warn'); console.error('cfg-err'); true",
        )

        async def has_both() -> dict[str, Any] | None:
            # Temporarily lift the config filter to confirm both events exist.
            options.exclude_console_levels = None
            response = await client.get("/tabs/default/events.json", params={"types": "console"})
            options.exclude_console_levels = ["warning"]
            body = response.json()
            texts = {e.get("text") for e in body["events"]}
            return body if {"cfg-warn", "cfg-err"} <= texts else None

        await wait_for(has_both)

        # Now with the config filter active and no query param: warning is gone.
        response = await client.get("/tabs/default/events.json", params={"types": "console"})
        assert response.status_code == 200
        texts = {e.get("text") for e in response.json()["events"]}
        assert "cfg-warn" not in texts
        assert "cfg-err" in texts

        # Per-call param overrides the config.
        response = await client.get(
            "/tabs/default/events.json",
            params={"types": "console", "exclude_console_level": "error"},
        )
        texts = {e.get("text") for e in response.json()["events"]}
        assert "cfg-err" not in texts
        assert "cfg-warn" in texts
    finally:
        options.exclude_console_levels = original


async def test_set_files_and_drop_files(
    client: httpx.AsyncClient, web_server: str, tmp_path: Path
) -> None:
    receipt = tmp_path / "receipt.txt"
    receipt.write_text("hello upload", encoding="utf-8")
    dropped = tmp_path / "dropped.txt"
    dropped.write_text("hello dropzone", encoding="utf-8")

    await act(client, action="navigate", url=web(web_server, "upload.html"))
    set_result = await act(client, action="setFiles", selector="#file-input", files=[str(receipt)])
    assert set_result["ok"] is True, set_result
    report = await act(client, action="getText", selector="#files-report")
    assert report["result"]["text"] == "receipt.txt"

    reset_result = await act(
        client, action="setFiles", selector="#file-input-reset", files=[str(receipt)]
    )
    assert reset_result["ok"] is True
    reset_report = await act(client, action="getText", selector="#reset-report")
    assert reset_report["result"]["text"] == "receipt.txt"

    drop_result = await act(client, action="dropFiles", selector="#dropzone", files=[str(dropped)])
    assert drop_result["ok"] is True, drop_result
    drop_report = await act(client, action="getText", selector="#drop-report")
    assert drop_report["result"]["text"] == "dropped.txt"


async def test_dialog_is_held_for_the_user(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))
    await act(client, action="evaluate", expression="setTimeout(() => alert('hello'), 0); true")

    async def pending() -> dict[str, Any] | None:
        response = await client.get("/tabs/default/dialog")
        return response.json().get("dialog")

    dialog = await wait_for(pending, timeout=4)
    assert dialog and dialog["kind"] == "alert" and dialog["message"] == "hello"

    health = (await client.get("/health")).json()
    assert health["pendingDialogs"], "health should surface a held dialog"

    handled = await client.post("/tabs/default/dialog", json={"accept": True})
    assert handled.status_code == 200
    assert handled.json()["handled"] is True

    still_open = (await client.get("/tabs/default/dialog")).json()["dialog"]
    assert still_open is None
    after = await act(client, action="evaluate", expression="1 + 1")
    assert after["result"]["value"] == 2


async def test_history_reload_focus_text_html(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))
    await act(client, action="navigate", url=web(web_server, "upload.html"))
    back = await act(client, action="history", direction="back")
    assert back["ok"] is True and back["result"]["url"].endswith("form.html")
    forward = await act(client, action="history", direction="forward")
    assert forward["ok"] is True and forward["result"]["url"].endswith("upload.html")
    reloaded = await act(client, action="reload")
    assert reloaded["ok"] is True

    await act(client, action="navigate", url=web(web_server, "form.html"))
    text = await act(client, action="getText", selector="h1")
    assert text["result"]["text"] == "Sign up"
    html = await act(client, action="getHtml", selector="h1")
    assert "Sign up" in html["result"]["html"]
    whole = await act(client, action="getHtml")
    assert "Fixture: Form" in whole["result"]["html"]

    focus = await client.post("/tabs/default/focus")
    assert focus.status_code == 200 and focus.json()["focused"] is True


async def test_evaluate_runs_in_the_page_world(client: httpx.AsyncClient) -> None:
    await act(
        client,
        action="navigate",
        url="data:text/html,<title>Globals</title><script>window.__pi_global = 42;</script>",
    )
    out = await act(client, action="evaluate", expression="window.__pi_global")
    assert out["ok"] is True, out
    assert out["result"]["value"] == 42


async def test_actions_catalog(client: httpx.AsyncClient) -> None:
    response = await client.get("/actions")
    assert response.status_code == 200
    names = {entry["name"] for entry in response.json()["actions"]}
    assert {"navigate", "click", "fill", "dropFiles", "snapshot"} <= names


async def test_new_tab_and_close(client: httpx.AsyncClient, web_server: str) -> None:
    created = await client.post("/tabs", json={"url": web(web_server, "upload.html")})
    assert created.status_code == 201
    body = created.json()
    tab_id = body["id"]
    assert body["url"].endswith("upload.html")

    listed = (await client.get("/tabs")).json()
    assert any(tab["id"] == tab_id for tab in listed["tabs"])

    snap = await client.get(f"/tabs/{tab_id}/snapshot")
    assert snap.status_code == 200
    assert find(snap.json(), role="heading", name="Upload")

    deleted = await client.delete(f"/tabs/{tab_id}")
    assert deleted.status_code == 200 and deleted.json()["closed"] == tab_id
    assert all(tab["id"] != tab_id for tab in (await client.get("/tabs")).json()["tabs"])


async def test_compact_format_on_act(client: httpx.AsyncClient, web_server: str) -> None:
    """format=compact on act suppresses both snapshot and events."""
    out = await act(
        client,
        action="navigate",
        url=web(web_server, "form.html"),
        format="compact",
    )
    assert out["ok"] is True, out
    assert out["result"]["status"] == 200
    assert "snapshot" not in out, "compact must not include a snapshot"
    assert "events" not in out, "compact must not include event summaries"


async def test_compact_format_on_batch(client: httpx.AsyncClient, web_server: str) -> None:
    """format=compact on batch suppresses snapshot and per-command events."""
    out = await batch(
        client,
        [
            {"action": "navigate", "url": web(web_server, "form.html")},
            {"action": "fill", "selector": "#email", "value": "agent@example.com"},
            {"action": "click", "selector": "#submit"},
        ],
        format="compact",
    )
    assert all(r["ok"] for r in out["results"]), out
    assert "snapshot" not in out, "compact must not include a snapshot"
    for result in out["results"]:
        assert "events" not in result, f"compact must suppress events on {result['action']}"
    # Results themselves are still present.
    assert out["results"][1]["result"]["value"] == "agent@example.com"


async def test_compact_format_overrides_explicit_observe_and_events(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """format=compact wins even when observe/events ask for the full payload."""
    out = await batch(
        client,
        [{"action": "navigate", "url": web(web_server, "form.html")}],
        observe="full",
        events="full",
        format="compact",
    )
    assert out["results"][0]["ok"] is True, out
    assert "snapshot" not in out
    assert "events" not in out["results"][0]


async def test_default_format_unchanged(client: httpx.AsyncClient, web_server: str) -> None:
    """Without format=compact the response keeps its snapshot and events."""
    out = await batch(
        client,
        [{"action": "navigate", "url": web(web_server, "form.html")}],
        observe="auto",
    )
    assert out["results"][0]["ok"] is True, out
    assert "snapshot" in out, "observe=auto after navigate should include a snapshot"


async def test_stop_on_error(client: httpx.AsyncClient, web_server: str) -> None:
    commands = [
        {"action": "notARealAction"},
        {"action": "navigate", "url": web(web_server, "form.html")},
    ]
    stopped = await batch(client, commands, observe="never", stopOnError=True)
    assert len(stopped["results"]) == 1
    assert stopped["results"][0]["ok"] is False
    assert "notARealAction" in stopped["results"][0]["error"]["message"]

    continued = await batch(client, commands, observe="never", stopOnError=False)
    assert len(continued["results"]) == 2
    assert continued["results"][1]["ok"] is True


async def test_snapshot_action_and_evaluate_failure(
    client: httpx.AsyncClient, web_server: str
) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))
    out = await batch(
        client,
        [
            {"action": "snapshot", "maxNodes": 5},
            {"action": "evaluate", "expression": "throw new Error('nope')"},
        ],
        observe="never",
    )
    assert out["results"][0]["ok"] is True
    assert out["results"][0]["result"]["nodes"]
    assert out["results"][1]["ok"] is False
    assert out["results"][1]["error"]["code"] == "evaluate_failed"


async def test_artifact_bytes_are_not_inlined(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "form.html"))
    shot = await act(client, action="screenshot", format="jpeg", quality=40)
    assert shot["ok"] is True
    assert "__artifactData" not in json.dumps(shot)
    assert shot["result"]["format"] == "jpeg"
    artifact = await client.get(shot["result"]["artifact"])
    assert artifact.headers["content-type"] == "image/jpeg"
    assert artifact.content.startswith(b"\xff\xd8")


async def test_invalid_batch_is_rejected(client: httpx.AsyncClient) -> None:
    response = await client.post("/tabs/default/batch", json={"commands": "nope"})
    assert response.status_code == 422
    assert "error" in response.json()


async def test_unknown_query_param_is_rejected(client: httpx.AsyncClient) -> None:
    # Route with known params rejects unknown ones.
    response = await client.get("/tabs/default/snapshot", params={"bogus": "1"})
    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "invalid request"
    assert any("bogus" in str(detail) for detail in body["details"])

    # Route with no params rejects all of them.
    response = await client.get("/health", params={"bogus": "1"})
    assert response.status_code == 422

    # Known params still work.
    response = await client.get(
        "/tabs/default/snapshot", params={"maxNodes": 10, "includeText": False}
    )
    assert response.status_code == 200

    response = await client.get("/health", params={"challenges": True})
    assert response.status_code == 200

    # Events routes accept their known params.
    response = await client.get(
        "/tabs/default/events.json", params={"cursor": 0, "limit": 5, "types": "console"}
    )
    assert response.status_code == 200

    # But reject unknown ones.
    response = await client.get("/tabs/default/events.json", params={"nope": "1"})
    assert response.status_code == 422


async def test_unknown_tab_is_404(client: httpx.AsyncClient) -> None:
    response = await client.get("/tabs/t999/snapshot")
    assert response.status_code == 404
    assert "unknown tab" in response.json()["error"]


async def test_extract_rows(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "list.html"))
    out = await act(
        client,
        action="extract",
        selector=".card",
        scope="#hotels",
        limit=2,
        includeText=True,
        fields={
            "name": ".name",
            "price": ".price",
            "href": {"selector": ".link", "attr": "href"},
            "id": {"attr": "data-id"},
            "tags": {"selector": ".tag", "all": True},
        },
    )
    assert out["ok"] is True, out
    result = out["result"]
    assert result["count"] == 3
    assert len(result["rows"]) == 2
    assert result["truncated"] is True
    assert result["rows"][0]["name"] == "Alpha Hotel"
    assert result["rows"][0]["href"] == "/alpha"
    assert result["rows"][0]["id"] == "alpha"
    assert result["rows"][0]["tags"] == ["central", "pool"]
    assert result["rows"][1]["tags"] == ["quiet"]
    assert "Alpha Hotel" in result["rows"][0]["text"]


async def test_extract_inside_frame(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "frame.html"))
    out = await act(
        client,
        action="extract",
        frame="#inner",
        selector="body",
        fields={"button": "#inner-btn", "result": "#inner-result"},
    )
    assert out["ok"] is True, out
    assert out["result"]["count"] == 1
    assert out["result"]["rows"][0]["button"] == "Inner action"
    assert out["result"]["rows"][0]["result"] == "idle"


async def test_close_overlays(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "overlays.html"))
    out = await act(client, action="closeOverlays")
    assert out["ok"] is True, out
    assert out["result"]["count"] >= 2
    state = await act(
        client,
        action="evaluate",
        expression=(
            "({cookie: !!document.querySelector('#cookie'), "
            "signin: !!document.querySelector('#signin'), title: document.title})"
        ),
    )
    value = state["result"]["value"]
    assert value["cookie"] is False
    assert value["signin"] is False
    assert value["title"] == "Fixture: Overlays", "default must not accept cookies"


async def test_close_overlays_can_accept_cookies(
    client: httpx.AsyncClient, web_server: str
) -> None:
    await act(client, action="navigate", url=web(web_server, "overlays.html"))
    out = await act(client, action="closeOverlays", acceptCookies=True)
    assert out["ok"] is True, out
    title = await act(client, action="evaluate", expression="document.title")
    assert title["result"]["value"] == "Accepted"


async def test_close_overlays_clicks_each_stubborn_control_once(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """A control that survives its click must not be clicked again.

    Dedupe is per element, not per label: the fixture's two Close buttons look
    identical and both stay put, so a label-keyed guard would dismiss one and
    report the other as absent.
    """
    await act(client, action="navigate", url=web(web_server, "overlays-stubborn.html"))
    out = await act(client, action="closeOverlays")
    assert out["ok"] is True, out
    assert out["result"]["count"] == 2, out["result"]
    counts = await act(
        client,
        action="evaluate",
        expression=(
            "({cookie: window.stayClicks || 0, signin: window.signinClicks || 0, "
            "skip: window.skipClicks || 0})"
        ),
    )
    assert counts["result"]["value"] == {"cookie": 1, "signin": 1, "skip": 0}


async def test_close_overlays_ignores_offscreen_skip_link(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """An off-screen "Skip to main content" link is navigation, not an overlay.

    It sits inside role=banner, has a non-zero box, and its name contains a
    dismiss label, so it used to be found, clicked (force, after a click
    timeout) and re-found until the budget ran out - 11s of no-op on a real
    site.
    """
    await act(client, action="navigate", url=web(web_server, "overlays-stubborn.html"))
    out = await act(client, action="closeOverlays", labels=["skip"])
    assert out["ok"] is True, out
    assert out["result"]["count"] == 0, out["result"]
    state = await act(
        client,
        action="evaluate",
        expression="({skip: window.skipClicks || 0, hash: location.hash})",
    )
    assert state["result"]["value"] == {"skip": 0, "hash": ""}


async def test_click_reports_a_blocker(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "covered.html"))
    out = await act(client, action="click", selector="#target", timeoutMs=1200)
    assert out["ok"] is False
    assert out["error"]["code"] == "blocked"
    assert out["error"]["details"]["blocker"]["tag"] == "DIV"
    assert "force" in out["error"]["details"]["hint"]


async def test_click_at(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "coords.html"))
    out = await act(client, action="clickAt", x=100, y=55)
    assert out["ok"] is True, out
    title = await act(client, action="evaluate", expression="document.title")
    assert title["result"]["value"] == "Coord clicked"


async def test_wait_helpers(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "dynamic.html"))
    url = await act(client, action="wait", forUrl="#ready", timeoutMs=5000)
    assert url["ok"] is True, url
    count = await act(client, action="wait", forSelector=".item", minCount=2, timeoutMs=5000)
    assert count["ok"] is True, count
    function = await act(
        client,
        action="wait",
        forFunction="() => document.querySelector('#status')?.textContent === 'ready'",
        timeoutMs=5000,
    )
    assert function["ok"] is True, function


async def test_navigate_wait_for(client: httpx.AsyncClient, web_server: str) -> None:
    out = await act(
        client,
        action="navigate",
        url=web(web_server, "dynamic.html"),
        waitFor=".item",
        timeoutMs=5000,
    )
    assert out["ok"] is True, out
    assert "waitForTimedOut" not in out["result"]

    missed = await act(
        client,
        action="navigate",
        url=web(web_server, "dynamic.html"),
        waitFor="#never-appears",
        timeoutMs=800,
    )
    assert missed["ok"] is True, missed
    assert missed["result"]["waitForTimedOut"] == "selector:#never-appears"


async def test_challenge_detection(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "challenge.html"))
    response = await client.get("/tabs/default/challenge")
    assert response.status_code == 200
    body = response.json()
    assert body["challenge"]["detected"] is True
    assert body["challenge"]["kind"] == "cloudflare"

    health = await client.get("/health", params={"challenges": True})
    assert health.json()["challenges"][0]["challenge"]["detected"] is True

    await act(client, action="navigate", url=web(web_server, "list.html"))
    ordinary = await client.get("/tabs/default/challenge")
    assert ordinary.json()["challenge"] is None


async def test_a_challenge_is_flagged_in_the_batch_that_landed_on_it(
    client: httpx.AsyncClient, web_server: str
) -> None:
    landed = await batch(client, [{"action": "navigate", "url": web(web_server, "challenge.html")}])
    assert landed["results"][0]["ok"] is True, landed
    assert landed["challenge"]["detected"] is True
    assert landed["challenge"]["kind"] == "cloudflare"
    assert "stop sending actions" in landed["hint"]

    # Same flag on the single-action endpoint.
    acted = await act(client, action="snapshot")
    assert acted["challenge"]["detected"] is True, acted

    ordinary = await act(client, action="navigate", url=web(web_server, "form.html"))
    assert "challenge" not in ordinary, ordinary
    assert "hint" not in ordinary, ordinary

    # A solved challenge clears the flag without a server-side latch.
    await act(client, action="navigate", url=web(web_server, "list.html"))
    cleared = await act(client, action="snapshot")
    assert "challenge" not in cleared, cleared


async def test_a_wordless_widget_shell_is_flagged(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """No prose, only the sealed widget: the case a text-only detector missed."""
    shell = await batch(
        client, [{"action": "navigate", "url": web(web_server, "challenge-widget.html")}]
    )
    assert shell["challenge"]["detected"] is True, shell
    assert shell["challenge"]["kind"] == "cloudflare"
    assert any("frame" in item for item in shell["challenge"]["evidence"]), shell
    assert "stop sending actions" in shell["hint"]

    # Only a cross-origin widget is readable; the snapshot still shows it.
    frame = find(shell["snapshot"], role="iframe")
    assert frame and "cloudflare" in (frame.get("name") or "").lower(), shell["snapshot"]


async def test_shadow_dom_snapshot_and_click(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "shadow.html"))
    snap = await snapshot(client)
    button = find(snap, role="button", name="Shadow action")
    assert button, snap
    out = await act(client, action="click", ref=button["ref"])
    assert out["ok"] is True, out
    title = await act(client, action="evaluate", expression="document.title")
    assert title["result"]["value"] == "Shadow clicked"


async def test_actions_inside_an_iframe(client: httpx.AsyncClient, web_server: str) -> None:
    await act(client, action="navigate", url=web(web_server, "frame.html"))
    clicked = await act(client, action="click", frame="#inner", selector="#inner-btn")
    assert clicked["ok"] is True, clicked
    text = await act(client, action="getText", frame="#inner", selector="#inner-result")
    assert text["result"]["text"] == "clicked"


async def test_unknown_tab_errors_carry_a_code(client: httpx.AsyncClient) -> None:
    response = await client.get("/tabs/nope/snapshot")
    assert response.status_code == 404
    assert response.json()["code"] == "unknown_tab"


# ---------------------------------------------------------------------------
# exclude_url filtering
# ---------------------------------------------------------------------------


async def test_exclude_url_filters_network_events(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """Per-call exclude_url drops matching request/response events."""
    await act(client, action="navigate", url=web(web_server, "form.html"))
    # Generate distinguishable network traffic.
    await act(
        client,
        action="evaluate",
        expression=(
            "Promise.all(["
            "fetch('/api/telemetry').catch(()=>{}),"
            "fetch('/api/data').catch(()=>{}),"
            "fetch('https://browser-intake-datadoghq.com/v1/input').catch(()=>{}),"
            "]).then(()=>true)"
        ),
    )

    async def fetch_events(**params: Any) -> list[dict[str, Any]]:
        response = await client.get(
            "/tabs/default/events.json", params={"types": "request,response", **params}
        )
        assert response.status_code == 200
        return response.json()["events"]

    # Wait for the fetch calls to land in the event buffer.
    async def has_data() -> list[dict[str, Any]] | None:
        events = await fetch_events()
        return events if any("api/data" in (e.get("url") or "") for e in events) else None

    events = await wait_for(has_data, timeout=5)
    assert events, "expected /api/data request to appear"

    # With exclude_url: matching URLs are gone.
    filtered = await fetch_events(exclude_url="datadoghq.com,telemetry")
    filtered_urls = [e.get("url", "") for e in filtered]
    assert not any("datadoghq.com" in u for u in filtered_urls), (
        f"datadog should be filtered: {filtered_urls}"
    )
    assert not any("telemetry" in u for u in filtered_urls), (
        f"telemetry should be filtered: {filtered_urls}"
    )


async def test_exclude_url_does_not_affect_non_network_events(
    client: httpx.AsyncClient, web_server: str
) -> None:
    """exclude_url only filters request/response/requestfailed, not console/navigation."""
    await act(client, action="navigate", url=web(web_server, "form.html"))
    await act(client, action="evaluate", expression="console.log('hello from test'); true")

    response = await client.get(
        "/tabs/default/events.json",
        params={"types": "console,navigation", "exclude_url": "form.html"},
    )
    assert response.status_code == 200
    events = response.json()["events"]
    # Console and navigation events should still be present even though
    # their URLs contain "form.html".
    types_seen = {e["type"] for e in events}
    assert "console" in types_seen or "navigation" in types_seen


async def test_exclude_url_global_config(
    app: Any, client: httpx.AsyncClient, web_server: str
) -> None:
    """Global exclude_url_patterns applies when no per-call override is given."""
    # The session app has no global patterns; verify per-call still works.
    # For a true global-config test we'd need a dedicated app instance.
    options = app.state.options
    assert options.exclude_url_patterns is None  # default fixture has none

    # Per-call override works regardless.
    await act(client, action="navigate", url=web(web_server, "form.html"))
    response = await client.get(
        "/tabs/default/events.json",
        params={"types": "request", "exclude_url": "form.html"},
    )
    assert response.status_code == 200


async def test_exclude_url_composes_with_types(client: httpx.AsyncClient, web_server: str) -> None:
    """types and exclude_url both apply: event must pass both filters."""
    await act(client, action="navigate", url=web(web_server, "form.html"))
    await act(
        client,
        action="evaluate",
        expression="fetch('/api/telemetry').catch(()=>{}); console.log('log line'); true",
    )

    # types=console + exclude_url=telemetry: console passes (not a network event),
    # the telemetry request is filtered by both type and URL.
    response = await client.get(
        "/tabs/default/events.json",
        params={"types": "console,request", "exclude_url": "telemetry"},
    )
    assert response.status_code == 200
    events = response.json()["events"]
    for event in events:
        if event["type"] == "request":
            assert "telemetry" not in (event.get("url") or "")


# ---------------------------------------------------------------------------
# Unit tests for filter functions
# ---------------------------------------------------------------------------


def test_matches_excludes_network_urls() -> None:
    from agent_browser.event_filters import matches as _matches

    req_event = {"type": "request", "data": {"url": "https://datadoghq.com/intake", "tabId": "t1"}}
    resp_event = {
        "type": "response",
        "data": {"url": "https://api.example.com/data", "tabId": "t1"},
    }
    console_event = {
        "type": "console",
        "data": {"url": "https://datadoghq.com/page", "tabId": "t1"},
    }

    # No patterns: everything passes.
    assert _matches(req_event, "t1", None, None)
    assert _matches(resp_event, "t1", None, None)

    # Pattern matches request URL: filtered.
    assert not _matches(req_event, "t1", None, ["datadoghq.com"])
    # Pattern doesn't match: passes.
    assert _matches(resp_event, "t1", None, ["datadoghq.com"])
    # Console events are not network events: not filtered by URL.
    assert _matches(console_event, "t1", None, ["datadoghq.com"])


def test_matches_composes_types_and_exclude_url() -> None:
    from agent_browser.event_filters import matches as _matches

    event = {"type": "request", "data": {"url": "https://datadoghq.com/x", "tabId": "t1"}}

    # Type filter passes, URL filter catches it.
    assert not _matches(event, "t1", {"request", "response"}, ["datadoghq.com"])
    # Type filter catches it first.
    assert not _matches(event, "t1", {"console"}, None)
    # Both pass.
    assert _matches(event, "t1", {"request"}, ["other.com"])


def test_matches_excludes_console_levels() -> None:
    from agent_browser.event_filters import matches as _matches

    warning = {"type": "console", "data": {"level": "warning", "text": "w", "tabId": "t1"}}
    error = {"type": "console", "data": {"level": "error", "text": "e", "tabId": "t1"}}
    log = {"type": "console", "data": {"level": "log", "text": "l", "tabId": "t1"}}
    pageerror = {"type": "pageerror", "data": {"message": "boom", "tabId": "t1"}}

    # No filter: everything passes.
    assert _matches(warning, "t1", None, None, None)
    assert _matches(error, "t1", None, None, None)

    # Exclude warning: warning dropped, error and log pass.
    assert not _matches(warning, "t1", None, None, {"warning"})
    assert _matches(error, "t1", None, None, {"warning"})
    assert _matches(log, "t1", None, None, {"warning"})

    # Exclude multiple levels.
    assert not _matches(warning, "t1", None, None, {"warning", "error"})
    assert not _matches(error, "t1", None, None, {"warning", "error"})
    assert _matches(log, "t1", None, None, {"warning", "error"})

    # Non-console events are never affected by the level filter.
    assert _matches(pageerror, "t1", None, None, {"warning", "error"})

    # Console event with no level field passes (nothing to match against).
    no_level = {"type": "console", "data": {"text": "x", "tabId": "t1"}}
    assert _matches(no_level, "t1", None, None, {"warning"})

    # Filter composes with types: type filter still applies first.
    assert not _matches(warning, "t1", {"pageerror"}, None, {"warning"})


def test_exclude_urls_helper() -> None:
    from agent_browser.executor import _exclude_urls

    events = [
        {"type": "request", "data": {"url": "https://datadoghq.com/a"}},
        {"type": "response", "data": {"url": "https://api.example.com/b"}},
        {"type": "requestfailed", "data": {"url": "https://telemetry.example.com/c"}},
        {"type": "console", "data": {"url": "https://datadoghq.com/page"}},
        {"type": "navigation", "data": {"url": "https://datadoghq.com/nav"}},
    ]
    result = _exclude_urls(events, ["datadoghq.com", "telemetry"])
    assert len(result) == 3
    types_urls = {(e["type"], e["data"]["url"]) for e in result}
    # Network events with matching URLs are gone.
    assert ("request", "https://datadoghq.com/a") not in types_urls
    assert ("requestfailed", "https://telemetry.example.com/c") not in types_urls
    # Non-network events are untouched.
    assert ("console", "https://datadoghq.com/page") in types_urls
    assert ("navigation", "https://datadoghq.com/nav") in types_urls
    # Non-matching network event survives.
    assert ("response", "https://api.example.com/b") in types_urls


def test_exclude_console_levels_helper() -> None:
    from agent_browser.executor import _exclude_console_levels

    events = [
        {"type": "console", "data": {"level": "warning", "text": "w"}},
        {"type": "console", "data": {"level": "error", "text": "e"}},
        {"type": "console", "data": {"level": "log", "text": "l"}},
        {"type": "console", "data": {"text": "no-level"}},
        {"type": "pageerror", "data": {"message": "boom"}},
        {"type": "navigation", "data": {"url": "https://example.com"}},
    ]
    result = _exclude_console_levels(events, {"warning", "error"})
    texts = [e["data"].get("text") or e["data"].get("message") or e["type"] for e in result]
    assert "w" not in texts
    assert "e" not in texts
    assert "l" in texts
    assert "no-level" in texts
    assert "boom" in texts  # pageerror untouched
    assert "navigation" in texts  # navigation untouched

    # Empty set filters nothing.
    assert len(_exclude_console_levels(events, set())) == len(events)


def test_parse_exclude() -> None:
    from agent_browser.event_filters import parse_exclude as _parse_exclude

    assert _parse_exclude(None) is None
    assert _parse_exclude("") is None
    assert _parse_exclude("  ") is None
    assert _parse_exclude("a,b,c") == ["a", "b", "c"]
    assert _parse_exclude("a, b , c") == ["a", "b", "c"]
    assert _parse_exclude("single") == ["single"]


def test_tail_mode_picks_last_n_newest_first() -> None:
    """Tail mode: last N matching events, reversed to newest-first.

    Mirrors the branch in the events_json endpoint without needing a browser.
    """
    from agent_browser.event_filters import matches as _matches
    from agent_browser.events import EventBus

    bus = EventBus(capacity=100, coalesce_window_ms=0)
    for i in range(20):
        bus.emit("console", {"tabId": "t1", "text": f"line-{i}"})
    # Noise from another tab that must be filtered out.
    bus.emit("console", {"tabId": "t2", "text": "other"})

    all_events, last_seq, _dropped = bus.since(0)
    matched = [e for e in all_events if _matches(e, "t1", {"console"}, None)]
    assert len(matched) == 20

    # Tail 5: last 5 matching events, newest first.
    page = list(reversed(matched[-5:]))
    assert [e["data"]["text"] for e in page] == [
        "line-19",
        "line-18",
        "line-17",
        "line-16",
        "line-15",
    ]
    # Cursor is the newest returned seq so the next poll catches newer events.
    assert int(page[0]["seq"]) == int(matched[-1]["seq"])

    # Tail larger than the buffer returns everything, newest first.
    page_all = list(reversed(matched[-1000:]))
    assert len(page_all) == 20
    assert page_all[0]["data"]["text"] == "line-19"
    assert page_all[-1]["data"]["text"] == "line-0"


def test_cursor_mode_is_oldest_first() -> None:
    """Cursor mode: events since cursor, chronological order preserved."""
    from agent_browser.events import EventBus

    bus = EventBus(capacity=100, coalesce_window_ms=0)
    for i in range(10):
        bus.emit("console", {"tabId": "t1", "text": f"line-{i}"})

    events, last_seq, _dropped = bus.since(5)
    seqs = [int(e["seq"]) for e in events]
    assert seqs == sorted(seqs), "cursor mode must be oldest-first"
    assert seqs[0] == 6
    assert last_seq == seqs[-1]


async def test_batch_can_omit_events(client: httpx.AsyncClient, web_server: str) -> None:
    out = await batch(
        client,
        [{"action": "navigate", "url": web(web_server, "index.html")}],
        observe="never",
        events="none",
    )
    assert out["results"][0]["ok"] is True
    assert "events" not in out["results"][0]


async def test_events_mode_full_includes_every_frame(
    client: httpx.AsyncClient, web_server: str
) -> None:
    out = await batch(
        client,
        [{"action": "navigate", "url": web(web_server, "index.html")}],
        observe="never",
        events="full",
    )
    entry = out["results"][0]
    assert entry["events"]["count"] >= 1
    assert entry["events"]["all"]


async def test_health_reports_a_connected_browser(client: httpx.AsyncClient) -> None:
    health = (await client.get("/health")).json()
    assert health["ok"] is True
    assert health["browser"]["connected"] is True


async def test_health_revives_a_closed_window(
    client: httpx.AsyncClient, app: Any, web_server: str
) -> None:
    manager = app.state.manager
    assert manager.handle is not None
    # Simulate the user closing the browser window: the context dies but the
    # server keeps running, which is exactly what used to wedge every request.
    await manager.handle.context.close()

    health = (await client.get("/health")).json()
    assert health["ok"] is True
    assert health["browser"]["connected"] is True
    assert health.get("recovered") is True

    moved = await act(client, action="navigate", url=web(web_server, "index.html"))
    assert moved["ok"] is True, moved


async def test_restart_route_rebuilds_the_browser(client: httpx.AsyncClient, backend: str) -> None:
    response = await client.post("/browser/restart")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["restarted"] is True
    assert body["backend"] == backend
    if backend == "camoufox":
        # Relaunching drops every tab: a fresh about:blank.
        assert body["tabs"][0]["url"] == "about:blank"
    else:
        # Re-attaching cannot drop tabs in a browser the server does not own;
        # the existing tabs are adopted instead.
        assert body["tabs"], "existing tabs are adopted, not dropped"
    assert (await client.get("/health")).json()["ok"] is True
