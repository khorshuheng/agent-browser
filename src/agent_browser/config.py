"""Process-wide configuration for the server and browser.

Configuration is layered, lowest precedence first:

1. the declared defaults (the dataclasses below),
2. a TOML config file (``--config PATH``, else ``./agent-browser.toml``,
   else ``~/.config/agent-browser/config.toml`` when it exists),
3. environment variables (``AGENT_BROWSER_*``),
4. command-line flags.

Every layer is a nested mapping in the same shape::

    {
        "backend": "camoufox" | "cdp",
        "server":   {"host": ..., "http_port": ..., ...},   # common
        "camoufox": {"profile": ..., "headless": ..., ...},  # camoufox backend only
        "cdp":      {"cdp_url": ..., "share": ..., "share_port": ...},  # cdp backend only
    }

The TOML file uses exactly this shape: a top-level ``backend`` key plus
``[server]``, ``[camoufox]`` and ``[cdp]`` sections. Only the section of the
selected backend is honored; the other section is declarative and ignored, so
one file can describe both backends. CLI flags and env vars for the
non-selected backend are rejected instead (see :func:`check_applicability`),
because passing them for a single run is almost always a mistake.
"""

from __future__ import annotations

import os
import platform
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Literal

import tomllib

HeadlessMode = bool | Literal["virtual"]
Backend = Literal["camoufox", "cdp"]

DEFAULT_PROFILE = Path.home() / ".agent-browser" / "profile"
DEFAULT_CDP_URL = "http://127.0.0.1:9222"
DEFAULT_CDP_SHARE_PORT = 9333
DEFAULT_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8787
DEFAULT_SETTLE_MS = 250
FAST_SETTLE_MS = 100
DEFAULT_DIALOG_TIMEOUT_MS = 30_000
DEFAULT_ACTION_TIMEOUT_MS = 15_000
DEFAULT_EVENT_CAPACITY = 4_000
DEFAULT_COALESCE_MS = 400
DEFAULT_ARTIFACT_TTL_S = 600

BACKENDS: tuple[str, ...] = ("camoufox", "cdp")
ENV_PREFIX = "AGENT_BROWSER"
CONFIG_FILENAME = "agent-browser.toml"
XDG_CONFIG_PATH = Path.home() / ".config" / "agent-browser" / "config.toml"

#: Environment variables and the config keys they feed.
ENV_MAP: dict[str, tuple[str, ...]] = {
    "AGENT_BROWSER_BACKEND": ("backend",),
    "AGENT_BROWSER_HOST": ("server", "host"),
    "AGENT_BROWSER_PORT": ("server", "http_port"),
    "AGENT_BROWSER_SETTLE_MS": ("server", "settle_ms"),
    "AGENT_BROWSER_PROFILE": ("camoufox", "profile"),
    "AGENT_BROWSER_OS": ("camoufox", "os"),
    "AGENT_BROWSER_HEADLESS": ("camoufox", "headless"),
    "AGENT_BROWSER_CDP_URL": ("cdp", "cdp_url"),
    "AGENT_BROWSER_CDP_SHARE": ("cdp", "share"),
    "AGENT_BROWSER_CDP_SHARE_PORT": ("cdp", "share_port"),
    "AGENT_BROWSER_EXCLUDE_URL": ("server", "exclude_url_patterns"),
    "AGENT_BROWSER_EXCLUDE_CONSOLE_LEVEL": ("server", "exclude_console_levels"),
    "AGENT_BROWSER_MCP_ALLOW_WILDCARD": ("server", "mcp_allow_wildcard"),
}

Layer = dict[str, Any]


def host_os() -> str:
    """Camoucat's OS name for the machine we are running on."""
    system = platform.system().lower()
    if system == "darwin":
        return "macos"
    if system == "windows":
        return "windows"
    return "linux"


@dataclass
class CamoufoxOptions:
    """Everything that affects the Camoucat browser process and its identity.

    Only honored when ``backend == "camoufox"``; ignored otherwise.
    """

    profile: Path = DEFAULT_PROFILE
    headless: HeadlessMode = False
    os: str | None = field(default_factory=host_os)
    humanize: bool | float = True
    geoip: bool = False
    proxy: dict[str, str] | None = None
    locale: str | list[str] | None = None
    block_images: bool = False
    block_webrtc: bool = False
    block_webgl: bool = False
    disable_coop: bool = False
    enable_cache: bool = False
    main_world_eval: bool = True
    executable: str | None = None
    rotate_fingerprint: bool = False
    extra_args: list[str] = field(default_factory=list)

    def target_os(self) -> str | None:
        # None lets Camoucat pick from its real-world OS distribution.
        if self.os in (None, "", "random"):
            return None
        return self.os

    def camoucat_kwargs(self, fingerprint: dict[str, Any] | None) -> dict[str, Any]:
        """Keyword arguments for :class:`camoucat.AsyncCamoucat`.

        Kept in one place so the CLI, tests and ``--print-config`` all agree on
        what the browser actually receives.
        """
        kwargs: dict[str, Any] = {
            "persistent_context": True,
            "user_data_dir": str(self.profile),
            "headless": self.headless,
            "humanize": self.humanize,
            "geoip": self.geoip,
            "block_images": self.block_images,
            "block_webrtc": self.block_webrtc,
            "block_webgl": self.block_webgl,
            "disable_coop": self.disable_coop,
            "enable_cache": self.enable_cache,
            "main_world_eval": self.main_world_eval,
        }
        if self.target_os():
            kwargs["os"] = self.target_os()
        if self.proxy:
            kwargs["proxy"] = self.proxy
        if self.locale:
            kwargs["locale"] = self.locale
        if self.executable:
            kwargs["executable_path"] = self.executable
        if self.extra_args:
            kwargs["args"] = list(self.extra_args)
        if fingerprint is not None:
            kwargs["fingerprint"] = fingerprint
            # The persisted fpgen identity is deliberate, not a hand-written
            # fingerprint; suppress Camoucat's "custom fingerprint" warning.
            kwargs["i_know_what_im_doing"] = True
        return kwargs


@dataclass
class CdpOptions:
    """Options for the CDP backend: attach to an already-running Chrome.

    Only honored when ``backend == "cdp"``; ignored otherwise.
    """

    cdp_url: str = DEFAULT_CDP_URL
    #: Hold one approved upstream CDP websocket and re-serve it locally, so
    #: re-attaches do not re-trigger Chrome M144+'s per-connection
    #: "Allow remote debugging?" consent dialog. Default on: without it every
    #: attach (server start, restart, /health re-attach) is a fresh connection
    #: and a fresh prompt on any Chrome whose debugging port was not
    #: user-initiated at launch. Opt out with --no-cdp-share /
    #: AGENT_BROWSER_CDP_SHARE=false / share = false.
    share: bool = True
    #: Local port the share proxy listens on (loopback only).
    share_port: int = DEFAULT_CDP_SHARE_PORT


@dataclass
class BrowserOptions:
    """Which backend provides the browser, plus each backend's own options.

    Only the section matching ``backend`` is read; the other is ignored, so a
    single config file can describe both backends.
    """

    backend: Backend = "camoufox"
    camoufox: CamoufoxOptions = field(default_factory=CamoufoxOptions)
    cdp: CdpOptions = field(default_factory=CdpOptions)


@dataclass
class ServerOptions:
    """Options for the HTTP server itself; independent of the backend."""

    browser: BrowserOptions = field(default_factory=BrowserOptions)
    host: str = DEFAULT_HOST
    http_port: int = DEFAULT_HTTP_PORT
    settle_ms: int = DEFAULT_SETTLE_MS
    dialog_timeout_ms: int = DEFAULT_DIALOG_TIMEOUT_MS
    action_timeout_ms: int = DEFAULT_ACTION_TIMEOUT_MS
    event_capacity: int = DEFAULT_EVENT_CAPACITY
    coalesce_ms: int = DEFAULT_COALESCE_MS
    artifact_ttl_s: int = DEFAULT_ARTIFACT_TTL_S
    exclude_url_patterns: list[str] | None = None
    exclude_console_levels: list[str] | None = None
    debug: bool = False
    fail_fast: bool = False
    #: Allow the MCP endpoint on a wildcard bind (0.0.0.0/::). Default False:
    #: DNS-rebinding protection cannot be configured for a wildcard host, so
    #: the endpoint refuses to start there unless this is set.
    mcp_allow_wildcard: bool = False


_SECTION_KEYS: dict[str, set[str]] = {
    "server": {f.name for f in fields(ServerOptions)} - {"browser"},
    "camoufox": {f.name for f in fields(CamoufoxOptions)},
    "cdp": {f.name for f in fields(CdpOptions)},
}
_TOP_KEYS = {"backend", *_SECTION_KEYS}


def default_config_path() -> Path | None:
    """The implicit config file: ./.agent-browser.toml or the XDG path."""
    local = Path.cwd() / CONFIG_FILENAME
    if local.is_file():
        return local
    if XDG_CONFIG_PATH.is_file():
        return XDG_CONFIG_PATH
    return None


def _validate_layer(layer: Mapping[str, Any], source: str) -> None:
    """Reject unknown keys so a typo in the TOML file never passes silently."""
    unknown_top = set(layer) - _TOP_KEYS
    if unknown_top:
        raise ValueError(f"{source}: unknown top-level key(s): {', '.join(sorted(unknown_top))}")
    for section, keys in _SECTION_KEYS.items():
        values = layer.get(section)
        if values is None:
            continue
        if not isinstance(values, Mapping):
            raise ValueError(f"{source}: [{section}] must be a table")
        unknown = set(values) - keys
        if unknown:
            raise ValueError(
                f"{source}: unknown key(s) in [{section}]: {', '.join(sorted(unknown))}"
            )


def load_toml_layer(path: str | Path) -> Layer:
    """Read a TOML config file into a layer, validating its shape."""
    path = Path(path)
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    _validate_layer(data, str(path))
    return dict(data)


def _coerce_env(name: str, raw: str) -> Any:
    if name.endswith(("_PORT", "_MS")):
        try:
            return int(raw)
        except ValueError:
            raise ValueError(f"{name}: expected an integer, got {raw!r}") from None
    if name.endswith("_HEADLESS") or name.endswith("_SHARE") or name.endswith("_WILDCARD"):
        lowered = raw.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
        if lowered == "virtual" and name.endswith("_HEADLESS"):
            return "virtual"
        expected = "a boolean or 'virtual'" if name.endswith("_HEADLESS") else "a boolean"
        raise ValueError(f"{name}: expected {expected}, got {raw!r}")
    return raw


def env_layer(environ: Mapping[str, str] | None = None) -> Layer:
    """The environment layer: ``AGENT_BROWSER_*`` variables as config keys."""
    environ = os.environ if environ is None else environ
    layer: Layer = {}
    for name, keys in ENV_MAP.items():
        raw = environ.get(name)
        if raw is None or raw == "":
            continue
        target = layer
        for key in keys[:-1]:
            target = target.setdefault(key, {})
        target[keys[-1]] = _coerce_env(name, raw)
    return layer


def merge_layers(*layers: Mapping[str, Any]) -> Layer:
    """Deep-merge layers; later layers win on conflicts."""
    merged: Layer = {}
    for layer in layers:
        for key, value in layer.items():
            if isinstance(value, Mapping) and isinstance(merged.get(key), dict):
                merged[key] = merge_layers(merged[key], value)
            else:
                merged[key] = value
    return merged


def check_applicability(backend: str, *named_layers: tuple[str, Mapping[str, Any]]) -> None:
    """Reject per-run options (flags, env vars) the selected backend cannot honor.

    TOML sections are declarative and never rejected — a file may describe
    both backends. Flags and env vars are choices for one run, so passing a
    camoufox option with ``--backend cdp`` (or a cdp option without it) is
    treated as a mistake and listed back to the caller.
    """
    if backend not in BACKENDS:
        raise ValueError(f"unknown browser backend: {backend!r} (expected one of {BACKENDS})")
    rejected = "camoufox" if backend == "cdp" else "cdp"
    offenders = [
        f"{source}: {key}" for source, layer in named_layers for key in layer.get(rejected, {})
    ]
    if offenders:
        raise ValueError(
            f"backend {backend!r} does not accept {rejected}-backend options; "
            "drop them or select the other backend: " + ", ".join(offenders)
        )


def _expect(section: str, key: str, value: Any, *types: type) -> Any:
    # bool is a subclass of int; reject it unless bool is an expected type.
    valid = isinstance(value, types) and (bool in types or not isinstance(value, bool))
    if not valid:
        names = " or ".join(t.__name__ for t in types)
        raise ValueError(f"[{section}] {key}: expected {names}, got {value!r}")
    return value


def build_options(merged: Mapping[str, Any]) -> ServerOptions:
    """Construct :class:`ServerOptions` from a merged layer mapping."""
    _validate_layer(merged, "configuration")
    backend = merged.get("backend", "camoufox")
    if backend not in BACKENDS:
        raise ValueError(f"unknown browser backend: {backend!r} (expected one of {BACKENDS})")

    server_values = dict(merged.get("server", {}))
    for key in (
        "http_port",
        "settle_ms",
        "dialog_timeout_ms",
        "action_timeout_ms",
        "event_capacity",
        "coalesce_ms",
        "artifact_ttl_s",
    ):
        if key in server_values:
            server_values[key] = _expect("server", key, server_values[key], int)
    for key in ("debug", "fail_fast", "mcp_allow_wildcard"):
        if key in server_values:
            server_values[key] = _expect("server", key, server_values[key], bool)
    if "host" in server_values:
        server_values["host"] = _expect("server", "host", server_values["host"], str)
    if "exclude_url_patterns" in server_values:
        raw = server_values["exclude_url_patterns"]
        if isinstance(raw, str):
            raw = [p.strip() for p in raw.split(",") if p.strip()]
        if not isinstance(raw, list):
            raise ValueError(
                f"[server] exclude_url_patterns: expected a list or comma-separated string, "
                f"got {raw!r}"
            )
        server_values["exclude_url_patterns"] = [
            _expect("server", "exclude_url_patterns", p, str) for p in raw
        ] or None
    if "exclude_console_levels" in server_values:
        raw = server_values["exclude_console_levels"]
        if isinstance(raw, str):
            raw = [p.strip() for p in raw.split(",") if p.strip()]
        if not isinstance(raw, list):
            raise ValueError(
                f"[server] exclude_console_levels: expected a list or comma-separated string, "
                f"got {raw!r}"
            )
        server_values["exclude_console_levels"] = [
            _expect("server", "exclude_console_levels", p, str) for p in raw
        ] or None

    camoufox_values = dict(merged.get("camoufox", {}))
    for key in (
        "geoip",
        "block_images",
        "block_webrtc",
        "block_webgl",
        "disable_coop",
        "enable_cache",
        "main_world_eval",
        "rotate_fingerprint",
    ):
        if key in camoufox_values:
            camoufox_values[key] = _expect("camoufox", key, camoufox_values[key], bool)
    if "headless" in camoufox_values:
        headless = camoufox_values["headless"]
        if headless != "virtual":
            camoufox_values["headless"] = _expect("camoufox", "headless", headless, bool)
    if "humanize" in camoufox_values:
        camoufox_values["humanize"] = _expect(
            "camoufox", "humanize", camoufox_values["humanize"], bool, int, float
        )
    for key in ("os", "executable"):
        if key in camoufox_values and camoufox_values[key] is not None:
            camoufox_values[key] = _expect("camoufox", key, camoufox_values[key], str)
    if "locale" in camoufox_values and camoufox_values["locale"] is not None:
        locale = camoufox_values["locale"]
        if isinstance(locale, list):
            camoufox_values["locale"] = [
                _expect("camoufox", "locale", item, str) for item in locale
            ]
        else:
            camoufox_values["locale"] = _expect("camoufox", "locale", locale, str)
    if "proxy" in camoufox_values and camoufox_values["proxy"] is not None:
        camoufox_values["proxy"] = _expect("camoufox", "proxy", camoufox_values["proxy"], dict)
    if "extra_args" in camoufox_values:
        extra = _expect("camoufox", "extra_args", camoufox_values["extra_args"], list)
        camoufox_values["extra_args"] = [
            _expect("camoufox", "extra_args", item, str) for item in extra
        ]
    if "profile" in camoufox_values:
        profile = _expect("camoufox", "profile", camoufox_values["profile"], str, Path)
        camoufox_values["profile"] = Path(profile).expanduser().resolve()
    if camoufox_values.get("os") == "host":
        camoufox_values["os"] = host_os()

    cdp_values = dict(merged.get("cdp", {}))
    if "cdp_url" in cdp_values:
        cdp_values["cdp_url"] = _expect("cdp", "cdp_url", cdp_values["cdp_url"], str)
    if "share" in cdp_values:
        cdp_values["share"] = _expect("cdp", "share", cdp_values["share"], bool)
    if "share_port" in cdp_values:
        cdp_values["share_port"] = _expect("cdp", "share_port", cdp_values["share_port"], int)

    browser = BrowserOptions(
        backend=backend,  # type: ignore[arg-type]
        camoufox=CamoufoxOptions(**camoufox_values),
        cdp=CdpOptions(**cdp_values),
    )
    return ServerOptions(browser=browser, **server_values)


def options_to_layer(options: ServerOptions) -> Layer:
    """Serialize resolved options back into layer shape (for ``--print-config``).

    Keys whose value is None are omitted: TOML has no null, and the dataclass
    default applies when the key is absent.
    """

    def section(values: Any, names: list[str]) -> dict[str, Any]:
        return {name: getattr(values, name) for name in names if getattr(values, name) is not None}

    return {
        "backend": options.browser.backend,
        "server": section(options, [f.name for f in fields(ServerOptions) if f.name != "browser"]),
        "camoufox": section(options.browser.camoufox, [f.name for f in fields(CamoufoxOptions)]),
        "cdp": section(options.browser.cdp, [f.name for f in fields(CdpOptions)]),
    }


def dumps_toml(merged: Mapping[str, Any]) -> str:
    """Serialize a merged layer back to TOML (used by ``--print-config``)."""

    def format_value(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, str):
            return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, Path):
            return format_value(str(value))
        if isinstance(value, list):
            return "[" + ", ".join(format_value(item) for item in value) + "]"
        if isinstance(value, Mapping):
            items = ", ".join(f"{k} = {format_value(v)}" for k, v in value.items())
            return "{" + items + "}"
        raise ValueError(f"cannot serialize {value!r} to TOML")

    lines: list[str] = []
    for key, value in merged.items():
        if not isinstance(value, Mapping):
            lines.append(f"{key} = {format_value(value)}")
    for section in ("server", "camoufox", "cdp"):
        values = merged.get(section)
        if not values:
            continue
        lines.append("")
        lines.append(f"[{section}]")
        for key, value in values.items():
            lines.append(f"{key} = {format_value(value)}")
    return "\n".join(lines) + "\n"
