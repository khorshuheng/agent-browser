"""Tests for the layered configuration: defaults < TOML < env < flags."""

from __future__ import annotations

from pathlib import Path

import pytest
import tomllib

from agent_browser.cli import build_parser, cli_layer, resolve_options
from agent_browser.config import (
    DEFAULT_PROFILE,
    FAST_SETTLE_MS,
    build_options,
    check_applicability,
    dumps_toml,
    env_layer,
    host_os,
    load_toml_layer,
    merge_layers,
)


def test_defaults() -> None:
    options = build_options({})
    assert options.browser.backend == "camoufox"
    assert options.browser.camoufox.profile == DEFAULT_PROFILE
    assert options.browser.cdp.cdp_url == "http://127.0.0.1:9222"
    assert options.http_port == 8787
    assert options.settle_ms == 250


def test_merge_precedence() -> None:
    merged = merge_layers(
        {"server": {"http_port": 1, "host": "a"}, "camoufox": {"headless": True}},
        {"server": {"http_port": 2}},
        {"server": {"host": "b"}},
    )
    assert merged == {
        "server": {"http_port": 2, "host": "b"},
        "camoufox": {"headless": True},
    }


def test_toml_layer_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "agent-browser.toml"
    path.write_text(
        'backend = "cdp"\n'
        "[server]\nhttp_port = 9000\n"
        '[camoufox]\nheadless = true\nos = "random"\n'
        '[cdp]\ncdp_url = "http://127.0.0.1:9333"\n',
        encoding="utf-8",
    )
    layer = load_toml_layer(path)
    assert layer["backend"] == "cdp"
    assert layer["server"]["http_port"] == 9000
    assert layer["camoufox"]["headless"] is True

    options = build_options(layer)
    assert options.browser.backend == "cdp"
    assert options.browser.cdp.cdp_url == "http://127.0.0.1:9333"
    assert options.http_port == 9000
    # The camoufox section is declarative: parsed but not honored under cdp.
    assert options.browser.camoufox.headless is True


def test_toml_unknown_key_rejected(tmp_path: Path) -> None:
    path = tmp_path / "agent-browser.toml"
    path.write_text("[server]\nhttp_prot = 9000\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unknown key"):
        load_toml_layer(path)


def test_toml_unknown_top_level_key_rejected(tmp_path: Path) -> None:
    path = tmp_path / "agent-browser.toml"
    path.write_text('backendo = "cdp"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="unknown top-level"):
        load_toml_layer(path)


def test_env_layer_parsing() -> None:
    layer = env_layer(
        {
            "AGENT_BROWSER_BACKEND": "cdp",
            "AGENT_BROWSER_PORT": "9001",
            "AGENT_BROWSER_HEADLESS": "virtual",
            "AGENT_BROWSER_CDP_URL": "http://127.0.0.1:9444",
            "AGENT_BROWSER_PROFILE": "",
            "UNRELATED": "ignored",
        }
    )
    assert layer == {
        "backend": "cdp",
        "server": {"http_port": 9001},
        "camoufox": {"headless": "virtual"},
        "cdp": {"cdp_url": "http://127.0.0.1:9444"},
    }


def test_env_layer_rejects_bad_int() -> None:
    with pytest.raises(ValueError, match="AGENT_BROWSER_PORT"):
        env_layer({"AGENT_BROWSER_PORT": "abc"})


def test_env_layer_rejects_bad_headless() -> None:
    with pytest.raises(ValueError, match="AGENT_BROWSER_HEADLESS"):
        env_layer({"AGENT_BROWSER_HEADLESS": "maybe"})


def test_applicability_rejects_camoufox_flags_under_cdp() -> None:
    with pytest.raises(ValueError, match="camoufox"):
        check_applicability("cdp", ("command line", {"camoufox": {"headless": True}}))


def test_applicability_rejects_cdp_flags_under_camoufox() -> None:
    with pytest.raises(ValueError, match="cdp"):
        check_applicability("camoufox", ("environment", {"cdp": {"cdp_url": "x"}}))


def test_applicability_ignores_common_and_toml_sections() -> None:
    # server keys are common; a TOML layer is never passed here by the CLI.
    check_applicability("cdp", ("command line", {"server": {"http_port": 1}}))
    check_applicability("camoufox", ("command line", {"server": {"debug": True}}))


def test_applicability_rejects_unknown_backend() -> None:
    with pytest.raises(ValueError, match="unknown browser backend"):
        check_applicability("firefox", ("command line", {}))


def test_build_options_coercion(tmp_path: Path) -> None:
    options = build_options(
        {
            "camoufox": {
                "profile": str(tmp_path / "prof"),
                "os": "host",
                "locale": "en-US,fr-FR",
                "humanize": 0.4,
            }
        }
    )
    camoufox = options.browser.camoufox
    assert camoufox.profile == (tmp_path / "prof").resolve()
    assert camoufox.os == host_os()
    assert camoufox.humanize == 0.4


def test_build_options_rejects_wrong_types() -> None:
    with pytest.raises(ValueError, match="http_port"):
        build_options({"server": {"http_port": "8787"}})
    with pytest.raises(ValueError, match="headless"):
        build_options({"camoufox": {"headless": "yes"}})
    with pytest.raises(ValueError, match="humanize"):
        build_options({"camoufox": {"humanize": "fast"}})


def test_dumps_toml_round_trip() -> None:
    merged = {
        "backend": "camoufox",
        "server": {"http_port": 8787, "debug": False},
        "camoufox": {
            "profile": "/tmp/x",
            "headless": "virtual",
            "humanize": 0.4,
            "extra_args": ["--a", "--b"],
            "proxy": {"server": "http://proxy:8080"},
        },
        "cdp": {"cdp_url": "http://127.0.0.1:9222"},
    }
    parsed = tomllib.loads(dumps_toml(merged))
    assert parsed == merged


def test_print_config_round_trip(tmp_path: Path) -> None:
    """--print-config output must reload into the same options."""
    from agent_browser.config import options_to_layer

    options = build_options(
        {
            "backend": "cdp",
            "server": {"http_port": 9001},
            "camoufox": {"profile": str(tmp_path / "p"), "humanize": 0.4},
            "cdp": {"cdp_url": "http://127.0.0.1:9555"},
        }
    )
    reparsed = build_options(tomllib.loads(dumps_toml(options_to_layer(options))))
    assert reparsed == options


def _parse(*argv: str):
    return build_parser().parse_args(list(argv))


def test_cli_layer_only_contains_passed_flags() -> None:
    assert cli_layer(_parse()) == {}
    layer = cli_layer(_parse("--backend", "cdp", "--cdp-url", "http://x:1", "--http-port", "9"))
    assert layer == {
        "backend": "cdp",
        "cdp": {"cdp_url": "http://x:1"},
        "server": {"http_port": 9},
    }


def test_cli_layer_inverted_and_transformed_flags() -> None:
    layer = cli_layer(
        _parse("--no-humanize", "--isolated-eval", "--virtual-display", "--locale", "en-US,fr-FR")
    )
    assert layer["camoufox"] == {
        "humanize": False,
        "main_world_eval": False,
        "headless": "virtual",
        "locale": ["en-US", "fr-FR"],
    }


def test_cli_layer_fast_preset_and_explicit_flag_wins() -> None:
    layer = cli_layer(_parse("--fast"))
    assert layer["camoufox"]["enable_cache"] is True
    assert layer["camoufox"]["humanize"] == 0.4
    assert layer["server"]["settle_ms"] == FAST_SETTLE_MS

    layer = cli_layer(_parse("--fast", "--settle-ms", "500", "--no-humanize"))
    assert layer["server"]["settle_ms"] == 500
    assert layer["camoufox"]["humanize"] is False


def test_resolve_options_layering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    for name in (
        "AGENT_BROWSER_BACKEND",
        "AGENT_BROWSER_PORT",
        "AGENT_BROWSER_PROFILE",
        "AGENT_BROWSER_CDP_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "agent-browser.toml").write_text(
        "[server]\nhttp_port = 7000\nsettle_ms = 111\n", encoding="utf-8"
    )
    monkeypatch.setenv("AGENT_BROWSER_PORT", "8000")

    options, merged = resolve_options(_parse("--settle-ms", "222"))
    # flag beats env beats file beats default
    assert options.http_port == 8000
    assert options.settle_ms == 222
    assert merged["server"] == {"http_port": 8000, "settle_ms": 222}


def test_resolve_options_rejects_inapplicable_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENT_BROWSER_CDP_URL", raising=False)
    with pytest.raises(SystemExit, match="does not accept"):
        resolve_options(_parse("--backend", "cdp", "--headless"))


def test_resolve_options_rejects_inapplicable_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_BROWSER_CDP_URL", "http://127.0.0.1:9222")
    with pytest.raises(SystemExit, match="does not accept"):
        resolve_options(_parse())


def test_resolve_options_headless_virtual_exclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="mutually exclusive"):
        resolve_options(_parse("--headless", "--virtual-display"))


def test_env_layer_cdp_share() -> None:
    layer = env_layer({"AGENT_BROWSER_CDP_SHARE": "true", "AGENT_BROWSER_CDP_SHARE_PORT": "9444"})
    assert layer == {"cdp": {"share": True, "share_port": 9444}}


def test_env_layer_rejects_bad_share() -> None:
    with pytest.raises(ValueError, match="AGENT_BROWSER_CDP_SHARE"):
        env_layer({"AGENT_BROWSER_CDP_SHARE": "maybe"})


def test_cli_layer_cdp_share_flags() -> None:
    layer = cli_layer(_parse("--backend", "cdp", "--cdp-share", "--cdp-share-port", "9444"))
    assert layer == {"backend": "cdp", "cdp": {"share": True, "share_port": 9444}}
    assert cli_layer(_parse("--backend", "cdp")) == {"backend": "cdp"}
    # Share is the default; the opt-out flag is what reaches the config layer.
    assert cli_layer(_parse("--backend", "cdp", "--no-cdp-share")) == {
        "backend": "cdp",
        "cdp": {"share": False},
    }


def test_build_options_cdp_share() -> None:
    options = build_options({"backend": "cdp", "cdp": {"share": True, "share_port": 9444}})
    assert options.browser.cdp.share is True
    assert options.browser.cdp.share_port == 9444
    # Default on: one approved upstream connection per server run.
    defaults = build_options({"backend": "cdp"})
    assert defaults.browser.cdp.share is True
    opted_out = build_options({"backend": "cdp", "cdp": {"share": False}})
    assert opted_out.browser.cdp.share is False


def test_build_options_rejects_bad_share_types() -> None:
    with pytest.raises(ValueError, match="share"):
        build_options({"backend": "cdp", "cdp": {"share": "yes"}})
    with pytest.raises(ValueError, match="share_port"):
        build_options({"backend": "cdp", "cdp": {"share_port": True}})


def test_mcp_allow_wildcard_option() -> None:
    # Default: the MCP endpoint refuses a wildcard bind.
    assert build_options({}).mcp_allow_wildcard is False
    assert build_options({"server": {"mcp_allow_wildcard": True}}).mcp_allow_wildcard is True
    with pytest.raises(ValueError, match="mcp_allow_wildcard"):
        build_options({"server": {"mcp_allow_wildcard": "yes"}})


def test_env_layer_mcp_allow_wildcard() -> None:
    layer = env_layer({"AGENT_BROWSER_MCP_ALLOW_WILDCARD": "true"})
    assert layer == {"server": {"mcp_allow_wildcard": True}}
    with pytest.raises(ValueError, match="AGENT_BROWSER_MCP_ALLOW_WILDCARD"):
        env_layer({"AGENT_BROWSER_MCP_ALLOW_WILDCARD": "maybe"})


def test_cli_layer_mcp_allow_wildcard() -> None:
    assert cli_layer(_parse("--mcp-allow-wildcard")) == {"server": {"mcp_allow_wildcard": True}}
    assert cli_layer(_parse()) == {}


def test_applicability_rejects_cdp_share_under_camoufox() -> None:
    with pytest.raises(ValueError, match="cdp"):
        check_applicability("camoufox", ("command line", {"cdp": {"share": True}}))


def test_exclude_url_patterns_from_toml() -> None:
    options = build_options(
        {"server": {"exclude_url_patterns": ["datadoghq.com", "google-analytics.com"]}}
    )
    assert options.exclude_url_patterns == ["datadoghq.com", "google-analytics.com"]


def test_exclude_url_patterns_from_env_comma_separated() -> None:
    layer = env_layer({"AGENT_BROWSER_EXCLUDE_URL": "datadoghq.com, google-analytics.com"})
    assert layer == {"server": {"exclude_url_patterns": "datadoghq.com, google-analytics.com"}}
    options = build_options(layer)
    assert options.exclude_url_patterns == ["datadoghq.com", "google-analytics.com"]


def test_exclude_url_patterns_from_cli_flag() -> None:
    layer = cli_layer(_parse("--exclude-url", "datadoghq.com,google-analytics.com"))
    assert layer == {"server": {"exclude_url_patterns": ["datadoghq.com", "google-analytics.com"]}}


def test_exclude_url_patterns_default_is_none() -> None:
    options = build_options({})
    assert options.exclude_url_patterns is None


def test_exclude_url_patterns_empty_string_becomes_none() -> None:
    options = build_options({"server": {"exclude_url_patterns": ""}})
    assert options.exclude_url_patterns is None


def test_exclude_url_patterns_rejects_non_list() -> None:
    with pytest.raises(ValueError, match="exclude_url_patterns"):
        build_options({"server": {"exclude_url_patterns": 42}})


def test_exclude_console_levels_from_toml() -> None:
    options = build_options({"server": {"exclude_console_levels": ["warning", "debug"]}})
    assert options.exclude_console_levels == ["warning", "debug"]


def test_exclude_console_levels_from_env_comma_separated() -> None:
    layer = env_layer({"AGENT_BROWSER_EXCLUDE_CONSOLE_LEVEL": "warning, debug"})
    assert layer == {"server": {"exclude_console_levels": "warning, debug"}}
    options = build_options(layer)
    assert options.exclude_console_levels == ["warning", "debug"]


def test_exclude_console_levels_from_cli_flag() -> None:
    layer = cli_layer(_parse("--exclude-console-level", "warning,debug"))
    assert layer == {"server": {"exclude_console_levels": ["warning", "debug"]}}


def test_exclude_console_levels_default_is_none() -> None:
    options = build_options({})
    assert options.exclude_console_levels is None


def test_exclude_console_levels_empty_string_becomes_none() -> None:
    options = build_options({"server": {"exclude_console_levels": ""}})
    assert options.exclude_console_levels is None


def test_exclude_console_levels_rejects_non_list() -> None:
    with pytest.raises(ValueError, match="exclude_console_levels"):
        build_options({"server": {"exclude_console_levels": 42}})
