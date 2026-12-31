"""Heuristic detection of bot-challenge pages.

The agent should hand these to the user instead of treating a challenge as a
selector problem. A captcha is built to defeat *solving*, not *noticing*: the
shell is same-origin HTML whose words are readable, the widget is a
cross-origin frame whose title and host are still readable, and the blocked
response carries a status and vendor headers. Detection therefore reads the
page's words, frames, DOM markers and the document response — never the
contents of the widget, which is the part that is actually sealed off.

Detection is biased toward recall: a missed challenge makes the agent click a
widget it can never satisfy, while a false positive costs the user one line of
"no, carry on".
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

TEXT_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "cloudflare",
        (
            "just a moment",
            "checking your browser",
            "verify you are human",
            "enable javascript and cookies to continue",
            "performance and security by cloudflare",
            "cloudflare ray id",
        ),
    ),
    (
        "captcha",
        (
            "verify you are not a bot",
            "verify you are a human",
            "are you a robot",
            "press & hold",
            "slide to verify",
            "unusual traffic",
            "complete the captcha",
            "captcha",
        ),
    ),
    (
        "access",
        (
            "access denied",
            "attention required",
            "request blocked",
            "ddos protection",
            "you have been blocked",
        ),
    ),
)

# Hosts and paths a challenge widget is served from. The frame body is
# unreachable cross-origin, but the `src` and `title` attributes are not, and a
# bare widget shell ("managed"/invisible mode) has no words at all — this is the
# only signal such a page offers besides the status code.
FRAME_VENDORS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "cloudflare",
        (
            "challenges.cloudflare.com",
            "cdn-cgi/challenge-platform",
            "turnstile",
            "cloudflare security challenge",
        ),
    ),
    (
        "captcha",
        (
            "hcaptcha.com",
            "recaptcha.net",
            "google.com/recaptcha",
            "captcha-delivery.com",
            "px-captcha",
            "funcaptcha",
            "arkoselabs",
            "datadome",
            "perimeterx",
            "incapsula",
        ),
    ),
)

# Elements the vendors leave behind in the shell's own DOM.
MARKER_VENDORS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("cloudflare", ("cf-turnstile", "cf-chl", "challenge-stage", "turnstile")),
    ("captcha", ("g-recaptcha", "h-captcha", "px-captcha", "dd-challenge", "captcha")),
)

# A blocked document. 401/403/429/503 is what a bot wall returns when it does
# not bother rendering prose at all.
BLOCK_STATUSES = frozenset({401, 403, 429, 503})

# Below this much visible text, a blocked status is treated as a wall rather
# than an ordinary error page (404s, app errors).
EMPTY_BODY_CHARS = 60

# Header names worth remembering: they name the vendor that issued the block.
HEADER_HINTS = (
    "cf-mitigated",
    "server",
    "x-datadome",
    "x-amzn-waf-action",
    "x-akamai",
    "x-px",
    "x-iinfo",
    "x-incap",
    "x-sucuri",
)


def detect_challenge(
    title: str | None,
    text: str | None,
    *,
    frames: Iterable[Any] = (),
    markers: Iterable[Any] = (),
    status: int | None = None,
    headers: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return a challenge descriptor, or None for an ordinary page."""
    title = (title or "").strip()
    body = (text or "").strip()
    haystack = f"{title}\n{body}".lower()

    if haystack:
        for kind, phrases in TEXT_PATTERNS:
            hits = [phrase for phrase in phrases if phrase in haystack]
            if hits:
                return _result(kind, hits, title)

    frame_blob = _frame_blob(frames)
    if frame_blob:
        for kind, needles in FRAME_VENDORS:
            hits = [needle for needle in needles if needle in frame_blob]
            if hits:
                return _result(kind, [f"frame: {hit}" for hit in hits], title)

    normalized_markers = [str(marker).lower() for marker in markers if marker]
    for kind, needles in MARKER_VENDORS:
        hits = [
            marker for marker in normalized_markers if any(needle in marker for needle in needles)
        ]
        if hits:
            return _result(kind, [f"marker: {hit}" for hit in hits], title)

    hints = _header_hints(headers)
    if any(value == "challenge" for value in hints.get("cf-mitigated", ())):
        return _result("cloudflare", ["header: cf-mitigated challenge"], title)
    if status in BLOCK_STATUSES and len(body) < EMPTY_BODY_CHARS:
        evidence = [f"http {status}"]
        if any("cloudflare" in value for value in hints.get("server", ())):
            return _result("cloudflare", [*evidence, "header: server cloudflare"], title)
        return _result("access", evidence, title)

    return None


def _result(kind: str, evidence: list[str], title: str) -> dict[str, Any]:
    return {
        "detected": True,
        "kind": kind,
        "evidence": evidence[:5],
        "title": title[:200],
    }


def _frame_blob(frames: Iterable[Any]) -> str:
    """Fold frame titles and srcs into one lowercase haystack."""
    parts: list[str] = []
    for frame in frames:
        if isinstance(frame, Mapping):
            parts.append(str(frame.get("title") or ""))
            parts.append(str(frame.get("src") or ""))
        else:
            parts.append(str(frame or ""))
    return " ".join(parts).lower()


def _header_hints(headers: Mapping[str, Any] | None) -> dict[str, tuple[str, ...]]:
    """Collect only the headers that name a bot-management vendor."""
    out: dict[str, tuple[str, ...]] = {}
    for name, value in (headers or {}).items():
        key = str(name).lower()
        if key in HEADER_HINTS or key.startswith("x-cf-"):
            out[key] = (str(value).lower(),)
    return out
