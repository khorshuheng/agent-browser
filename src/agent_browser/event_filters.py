"""Event matching shared by the HTTP routes and the MCP tools.

Both surfaces filter the same :class:`EventBus` buffer, so the predicates
live here once: tab scoping, type sets, URL/console exclusions and the
network-field filters (method, status, resource type).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .events import Event

# Event types whose data carries a URL that exclude_url_patterns can match.
NETWORK_EVENT_TYPES = frozenset({"request", "response", "requestfailed"})


def parse_types(raw: str | None) -> set[str] | None:
    """Parse a comma-separated list into a set, or None when empty."""
    if not raw:
        return None
    values = {part.strip() for part in raw.split(",") if part.strip()}
    return values or None


def parse_levels(raw: str | None) -> set[str] | None:
    """Parse a comma-separated list of console levels to exclude."""
    return parse_types(raw)


def level_set(levels: list[str] | None) -> set[str] | None:
    """Convert a config-list of console levels to a set for matches()."""
    return set(levels) if levels else None


def parse_exclude(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    values = [part.strip() for part in raw.split(",") if part.strip()]
    return values or None


def parse_status_filter(raw: str | None) -> Callable[[Any], bool] | None:
    """Parse a status filter string into a predicate function.

    Supports: exact code ("200"), class ("4xx"), comparison (">=400", "<300").
    """
    if not raw:
        return None
    raw = raw.strip()
    if raw.endswith("xx") and raw[:1].isdigit():
        prefix = raw[0]
        return lambda s: str(s).startswith(prefix)
    if raw.startswith(">="):
        threshold = int(raw[2:])
        return lambda s: s is not None and s >= threshold
    if raw.startswith("<="):
        threshold = int(raw[2:])
        return lambda s: s is not None and s <= threshold
    if raw.startswith(">"):
        threshold = int(raw[1:])
        return lambda s: s is not None and s > threshold
    if raw.startswith("<"):
        threshold = int(raw[1:])
        return lambda s: s is not None and s < threshold
    try:
        code = int(raw)
        return lambda s: s == code
    except ValueError:
        return None


def matches(
    event: Event,
    tab_id: str | None,
    types: set[str] | None,
    exclude_patterns: list[str] | None = None,
    exclude_console_levels: set[str] | None = None,
    url_contains: str | None = None,
    methods: set[str] | None = None,
    status_predicate: Callable[[Any], bool] | None = None,
    resource_types: set[str] | None = None,
) -> bool:
    if tab_id is not None and event["data"].get("tabId") != tab_id:
        return False
    if types and event["type"] not in types:
        return False
    is_network = event["type"] in NETWORK_EVENT_TYPES
    if is_network:
        url = event["data"].get("url") or ""
        if exclude_patterns and any(pattern in url for pattern in exclude_patterns):
            return False
        if url_contains and url_contains not in url:
            return False
        if methods and (event["data"].get("method") or "").upper() not in methods:
            return False
        if resource_types and (event["data"].get("resourceType") or "") not in resource_types:
            return False
        if status_predicate is not None:
            status = event["data"].get("status")
            if status is None or not status_predicate(status):
                return False
    if exclude_console_levels and event["type"] == "console":
        if (event["data"].get("level") or "") in exclude_console_levels:
            return False
    return True
