from __future__ import annotations

from agent_browser.challenge import detect_challenge


def test_shell_copy_still_wins() -> None:
    out = detect_challenge("Just a moment...", "Checking your browser before accessing")
    assert out is not None
    assert out["kind"] == "cloudflare"
    assert out["evidence"]


def test_ordinary_page_is_not_a_challenge() -> None:
    assert detect_challenge("Fixture: Form", "Sign up Email Country Accept terms") is None
    assert detect_challenge("", "") is None


def test_a_wordless_widget_shell_is_detected_from_its_frame_title() -> None:
    """The sealed case: no prose, only a cross-origin widget's own title."""
    out = detect_challenge(
        "example.com",
        "",
        frames=[{"title": "Widget containing a Cloudflare security challenge", "src": ""}],
    )
    assert out is not None
    assert out["kind"] == "cloudflare"
    assert any("frame" in item for item in out["evidence"])


def test_a_widget_is_detected_from_its_host_even_with_a_generic_title() -> None:
    out = detect_challenge(
        "Verifying",
        "",
        frames=[
            {"title": "", "src": "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b"}
        ],
    )
    assert out is not None
    assert out["kind"] == "cloudflare"

    hcaptcha = detect_challenge(
        "Sign in",
        "",
        frames=[{"title": "widget", "src": "https://newassets.hcaptcha.com/captcha/v1/x"}],
    )
    assert hcaptcha is not None
    assert hcaptcha["kind"] == "captcha"


def test_dom_markers_are_detected() -> None:
    out = detect_challenge("Sign in", "", markers=['[class*="cf-turnstile"]'])
    assert out is not None
    assert out["kind"] == "cloudflare"
    assert out["evidence"] == ['marker: [class*="cf-turnstile"]']


def test_a_wordless_blocked_document_is_detected_from_its_status() -> None:
    out = detect_challenge("", "", status=403)
    assert out is not None
    assert out["kind"] == "access"
    assert out["evidence"] == ["http 403"]

    cloudflare = detect_challenge(
        "", "", status=503, headers={"Server": "cloudflare", "cf-ray": "abc"}
    )
    assert cloudflare is not None
    assert cloudflare["kind"] == "cloudflare"
    assert "header: server cloudflare" in cloudflare["evidence"]


def test_a_challenge_header_is_enough_on_its_own() -> None:
    out = detect_challenge(
        "Blocked", "some text", status=403, headers={"cf-mitigated": "challenge"}
    )
    assert out is not None
    assert out["kind"] == "cloudflare"
    assert out["evidence"] == ["header: cf-mitigated challenge"]


def test_a_blocked_status_with_real_content_is_left_alone() -> None:
    """A 404 page or an app error is not a bot wall: it has prose to read."""
    body = "We could not find the page you were looking for. Try the search box instead."
    assert detect_challenge("Not found", body, status=404) is None
    assert detect_challenge("Not found", body, status=403) is None
