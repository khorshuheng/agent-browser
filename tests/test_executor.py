from __future__ import annotations

from typing import Any

from agent_browser import executor as executor_module
from agent_browser.executor import Executor


class TargetClosedError(Exception):
    pass


class _Events:
    def mark(self) -> int:
        return 0

    def since(self, cursor: int) -> tuple[list[Any], int, bool]:
        return [], cursor, False


class FakeTab:
    """Just enough of a Tab for the executor's bookkeeping."""

    id = "t1"
    navigation_id = 1
    events = _Events()
    pending_count = 0


async def _boom(_tab: Any, _params: dict[str, Any]) -> Any:
    raise TargetClosedError("Target page, context or browser has been closed")


async def test_a_closed_browser_becomes_a_retryable_per_command_error(monkeypatch) -> None:
    monkeypatch.setitem(executor_module.ACTIONS, "boom", _boom)
    out = await Executor().run(
        FakeTab(),  # type: ignore[arg-type]
        [{"action": "boom"}],
        observe="never",
        events_mode="none",
    )

    entry = out["results"][0]
    assert entry["ok"] is False
    assert entry["error"]["code"] == "browser_closed"
    assert entry["error"]["details"]["retryable"] is True
    assert "browser/restart" in entry["error"]["details"]["hint"]


async def test_an_ordinary_failure_stays_action_failed(monkeypatch) -> None:
    async def fail(_tab: Any, _params: dict[str, Any]) -> Any:
        raise RuntimeError("Element is not attached to the DOM")

    monkeypatch.setitem(executor_module.ACTIONS, "fail", fail)
    out = await Executor().run(
        FakeTab(),  # type: ignore[arg-type]
        [{"action": "fail"}],
        observe="never",
        events_mode="none",
    )

    assert out["results"][0]["error"]["code"] == "action_failed"


class _NoisyEvents:
    """Event bus that always has something to report."""

    def mark(self) -> int:
        return 0

    def since(self, cursor: int) -> tuple[list[Any], int, bool]:
        return (
            [{"seq": 1, "ts": 0.0, "type": "console", "data": {"tabId": "t1", "text": "hi"}}],
            cursor,
            False,
        )


class _SnapshottingTab(FakeTab):
    """FakeTab that produces events and can snapshot."""

    events = _NoisyEvents()

    async def snapshot(self, _opts: dict[str, Any]) -> dict[str, Any]:
        return {"url": "https://example.com", "nodes": []}

    async def challenge(self) -> None:
        return None


async def test_compact_format_suppresses_snapshot_and_events(monkeypatch) -> None:
    async def noop(_tab: Any, _params: dict[str, Any]) -> Any:
        return {"done": True}

    monkeypatch.setitem(executor_module.ACTIONS, "noop", noop)
    out = await Executor().run(
        _SnapshottingTab(),  # type: ignore[arg-type]
        [{"action": "noop"}],
        format="compact",
    )

    entry = out["results"][0]
    assert entry["ok"] is True
    assert entry["result"] == {"done": True}
    assert "events" not in entry, "compact must suppress per-command events"
    assert "snapshot" not in out, "compact must suppress the trailing snapshot"


async def test_default_format_keeps_snapshot_and_events(monkeypatch) -> None:
    async def noop(_tab: Any, _params: dict[str, Any]) -> Any:
        return {"done": True}

    monkeypatch.setitem(executor_module.ACTIONS, "noop", noop)
    out = await Executor().run(
        _SnapshottingTab(),  # type: ignore[arg-type]
        [{"action": "noop"}],
        observe="always",
        events_mode="summary",
    )

    entry = out["results"][0]
    assert "events" in entry, "default mode should include event summaries"
    assert "snapshot" in out, "observe=always should include a snapshot"


async def test_compact_format_overrides_explicit_observe_and_events(monkeypatch) -> None:
    """format=compact wins even when observe/events ask for more."""

    async def noop(_tab: Any, _params: dict[str, Any]) -> Any:
        return {"done": True}

    monkeypatch.setitem(executor_module.ACTIONS, "noop", noop)
    out = await Executor().run(
        _SnapshottingTab(),  # type: ignore[arg-type]
        [{"action": "noop"}],
        observe="full",
        events_mode="full",
        format="compact",
    )

    entry = out["results"][0]
    assert "events" not in entry
    assert "snapshot" not in out
