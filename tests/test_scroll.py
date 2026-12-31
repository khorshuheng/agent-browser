from __future__ import annotations

import asyncio
from typing import Any

import pytest

from agent_browser.actions import ActionError, scroll


class FakeMouse:
    def __init__(self, hang: bool = False) -> None:
        self.hang = hang
        self.calls: list[tuple[float, float]] = []

    async def wheel(self, dx: float, dy: float) -> None:
        self.calls.append((dx, dy))
        if self.hang:
            await asyncio.sleep(10)


class FakePage:
    def __init__(self, hang: bool = False) -> None:
        self.mouse = FakeMouse(hang=hang)


class FakeTab:
    def __init__(self, hang: bool = False) -> None:
        self.page = FakePage(hang=hang)
        self.evaluated: list[tuple[str, int]] = []

    async def evaluate_fn(
        self, expression: str, arg: Any = None, *, timeout_ms: int = 20_000
    ) -> Any:
        self.evaluated.append((expression, timeout_ms))
        return {"x": 0, "y": 400, "maxY": 2000}

    async def scroll_position(self) -> dict[str, Any]:
        return {"x": 0, "y": 400, "maxY": 2000}


async def test_scroll_uses_wheel_when_it_responds() -> None:
    tab = FakeTab()
    position = await scroll(tab, {"dy": 600})  # type: ignore[arg-type]

    assert tab.page.mouse.calls == [(0.0, 600.0)]
    assert tab.evaluated == []
    assert position == {"x": 0, "y": 400, "maxY": 2000}


async def test_scroll_falls_back_to_js_when_wheel_stalls() -> None:
    tab = FakeTab(hang=True)
    position = await scroll(tab, {"dy": 600, "wheelTimeoutMs": 50})  # type: ignore[arg-type]

    assert tab.page.mouse.calls == [(0.0, 600.0)]
    assert len(tab.evaluated) == 1
    expression, timeout_ms = tab.evaluated[0]
    assert expression == "window.scrollBy(0.0, 600.0)"
    assert timeout_ms == 5_000
    assert position["fallback"] == "js"


async def test_scroll_mode_wheel_surfaces_timeout() -> None:
    tab = FakeTab(hang=True)
    with pytest.raises(ActionError) as caught:
        await scroll(tab, {"dy": 600, "mode": "wheel", "wheelTimeoutMs": 50})  # type: ignore[arg-type]

    assert caught.value.code == "timeout"
    assert tab.evaluated == []


async def test_scroll_mode_js_skips_wheel() -> None:
    tab = FakeTab()
    position = await scroll(tab, {"dy": 300, "mode": "js"})  # type: ignore[arg-type]

    assert tab.page.mouse.calls == []
    assert tab.evaluated[0][0] == "window.scrollBy(0.0, 300.0)"
    assert position["fallback"] == "js"
