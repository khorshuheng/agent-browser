"""CLI: ``agent-browser [options]``."""

from __future__ import annotations

import argparse
import importlib.metadata
import logging
import sys
from urllib.parse import unquote, urlparse

import uvicorn

from .backends.camoufox import (
    display_available,
    locked_by,
    stop_profile_holder,
)
from .config import (
    FAST_SETTLE_MS,
    Layer,
    ServerOptions,
    build_options,
    check_applicability,
    default_config_path,
    dumps_toml,
    env_layer,
    load_toml_layer,
    merge_layers,
    options_to_layer,
)
from .mcp_interface import MCP_PATH, WILDCARD_HOSTS
from .server import create_app

log = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-browser",
        description=(
            "Agent control server for a real browser: launch a persistent headed "
            "Camoucat profile (default) or attach to Chrome over CDP "
            "(--backend cdp). The window stays visible so a user can solve "
            "captchas and log in."
        ),
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        help=(
            "TOML config file (default: ./agent-browser.toml or "
            "~/.config/agent-browser/config.toml when present)"
        ),
    )
    # Value flags use default=SUPPRESS so vars(args) contains exactly what the
    # user typed; layers are merged in resolve_options(). store_true flags
    # keep their False default, which already means "not passed".
    parser.add_argument(
        "--backend",
        choices=["camoufox", "cdp"],
        default=argparse.SUPPRESS,
        help=(
            "camoufox: launch a persistent Camoucat context (default); "
            "cdp: attach to an already-running Chrome over the DevTools protocol"
        ),
    )
    parser.add_argument(
        "--cdp-url",
        default=argparse.SUPPRESS,
        help=(
            "CDP endpoint of the Chrome to attach to: http(s):// for /json/version "
            "discovery, or a full ws(s):// browser websocket URL used as-is "
            "(backend=cdp only)"
        ),
    )
    share_group = parser.add_mutually_exclusive_group()
    share_group.add_argument(
        "--cdp-share",
        action="store_true",
        help=(
            "hold one approved CDP websocket to Chrome and re-serve it locally "
            "(default; kept for explicitness) so re-attaches do not re-trigger "
            "Chrome M144+'s per-connection 'Allow remote debugging?' prompt "
            "(backend=cdp only)"
        ),
    )
    share_group.add_argument(
        "--no-cdp-share",
        action="store_true",
        help=(
            "attach directly to Chrome instead of through the shared websocket; "
            "every re-attach then re-triggers Chrome's per-connection consent "
            "prompt (backend=cdp only)"
        ),
    )
    parser.add_argument(
        "--cdp-share-port",
        type=int,
        default=argparse.SUPPRESS,
        metavar="PORT",
        help="local port for --cdp-share (default 9333; backend=cdp only)",
    )
    parser.add_argument("--http-port", type=int, default=argparse.SUPPRESS)
    parser.add_argument("--host", default=argparse.SUPPRESS)
    parser.add_argument(
        "--headless",
        action="store_true",
        help="run without a window (user cannot intervene)",
    )
    parser.add_argument(
        "--virtual-display",
        action="store_true",
        help='Linux: headed browser on a private Xvfb display (Camoucat headless="virtual")',
    )
    parser.add_argument("--profile", default=argparse.SUPPRESS)
    parser.add_argument(
        "--os",
        default=argparse.SUPPRESS,
        choices=["host", "linux", "macos", "windows", "random"],
        help="OS to claim in the fingerprint (default: the host OS)",
    )
    parser.add_argument(
        "--locale", default=argparse.SUPPRESS, help="locale(s), e.g. en-US or en-US,fr-FR"
    )
    parser.add_argument(
        "--geoip",
        action="store_true",
        help="derive timezone/locale from the proxy exit IP",
    )
    parser.add_argument(
        "--proxy", default=argparse.SUPPRESS, help="proxy URL, e.g. http://user:pass@host:8080"
    )
    parser.add_argument(
        "--no-humanize",
        action="store_true",
        help="disable Camoucat human cursor movement",
    )
    parser.add_argument("--block-images", action="store_true")
    parser.add_argument("--block-webrtc", action="store_true")
    parser.add_argument("--block-webgl", action="store_true")
    parser.add_argument(
        "--disable-coop",
        action="store_true",
        help="disable COOP so cross-origin iframe widgets (e.g. Turnstile) can be clicked",
    )
    parser.add_argument("--enable-cache", action="store_true")
    parser.add_argument(
        "--fast",
        action="store_true",
        help=(
            "latency preset for bulk reading: enable the HTTP cache, light humanization "
            "and shorter settling (combine with --block-images when screenshots are not needed)"
        ),
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="stop an agent-browser server that still holds this profile, then start",
    )
    parser.add_argument(
        "--isolated-eval",
        action="store_true",
        help=(
            "run page JS in Camoucat's isolated world (maximum stealth; "
            "page globals are invisible and dropFiles is unavailable)"
        ),
    )
    parser.add_argument("--executable", default=argparse.SUPPRESS, help="path to a Camoucat binary")
    parser.add_argument(
        "--rotate-fingerprint",
        action="store_true",
        help="draw and store a new identity for this profile",
    )
    parser.add_argument(
        "--arg",
        action="append",
        default=argparse.SUPPRESS,
        metavar="FLAG",
        help="extra browser argument (repeatable)",
    )
    parser.add_argument("--settle-ms", type=int, default=argparse.SUPPRESS)
    parser.add_argument(
        "--exclude-url",
        default=argparse.SUPPRESS,
        metavar="PATTERNS",
        help=(
            "comma-separated URL substrings; matching request/response/requestfailed "
            "events are dropped from event streams and batch deltas"
        ),
    )
    parser.add_argument(
        "--exclude-console-level",
        default=argparse.SUPPRESS,
        metavar="LEVELS",
        help=(
            "comma-separated console levels (e.g. warning,debug); matching console "
            "events are dropped from event streams and batch deltas"
        ),
    )
    parser.add_argument(
        "--dialog-timeout",
        type=int,
        default=argparse.SUPPRESS,
        metavar="MS",
        help="auto-dismiss a JS dialog after MS (0 = never; default 30000)",
    )
    parser.add_argument(
        "--debug", action="store_true", help="include stack traces in error responses"
    )
    parser.add_argument(
        "--mcp-allow-wildcard",
        action="store_true",
        help=(
            "allow the MCP endpoint on a wildcard bind (--host 0.0.0.0/::); "
            "DNS-rebinding protection on /mcp is then disabled (default: refuse)"
        ),
    )
    parser.add_argument(
        "--print-config",
        action="store_true",
        help="print the resolved configuration (defaults + file + env + flags) as TOML and exit",
    )
    parser.add_argument("--version", action="store_true", help="print the package version")
    return parser


def parse_proxy(raw: str | None) -> dict[str, str] | None:
    if not raw:
        return None
    parsed = urlparse(raw)
    if not parsed.hostname:
        raise SystemExit(f"invalid proxy URL: {raw!r}")
    server = f"{parsed.scheme or 'http'}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    proxy = {"server": server}
    if parsed.username:
        proxy["username"] = unquote(parsed.username)
    if parsed.password:
        proxy["password"] = unquote(parsed.password)
    return proxy


def parse_locale(raw: str) -> str | list[str]:
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts:
        raise SystemExit(f"invalid locale: {raw!r}")
    return parts[0] if len(parts) == 1 else parts


def cli_layer(args: argparse.Namespace) -> Layer:
    """Map the flags actually passed on the command line to a config layer.

    Value flags use ``default=argparse.SUPPRESS`` and store_true flags default
    to False, so ``vars(args)`` distinguishes what the user typed from
    defaults — no comparing values against declared defaults to guess.
    """
    passed = vars(args)
    layer: Layer = {}

    def put(section: str | None, key: str, value: object) -> None:
        target = layer if section is None else layer.setdefault(section, {})
        target[key] = value

    if "backend" in passed:
        put(None, "backend", passed["backend"])
    if "cdp_url" in passed:
        put("cdp", "cdp_url", passed["cdp_url"])
    if passed.get("no_cdp_share"):
        put("cdp", "share", False)
    elif passed.get("cdp_share"):
        put("cdp", "share", True)
    if "cdp_share_port" in passed:
        put("cdp", "share_port", passed["cdp_share_port"])
    if "http_port" in passed:
        put("server", "http_port", passed["http_port"])
    if "host" in passed:
        put("server", "host", passed["host"])
    if "settle_ms" in passed:
        put("server", "settle_ms", passed["settle_ms"])
    if "exclude_url" in passed:
        patterns = [p.strip() for p in passed["exclude_url"].split(",") if p.strip()]
        put("server", "exclude_url_patterns", patterns)
    if "exclude_console_level" in passed:
        levels = [p.strip() for p in passed["exclude_console_level"].split(",") if p.strip()]
        put("server", "exclude_console_levels", levels)
    if "dialog_timeout" in passed:
        put("server", "dialog_timeout_ms", passed["dialog_timeout"])
    if passed.get("debug"):
        put("server", "debug", True)
    if passed.get("mcp_allow_wildcard"):
        put("server", "mcp_allow_wildcard", True)

    cam: dict[str, object] = {}
    if "profile" in passed:
        cam["profile"] = passed["profile"]
    if passed.get("virtual_display"):
        cam["headless"] = "virtual"
    elif passed.get("headless"):
        cam["headless"] = True
    if "os" in passed:
        cam["os"] = passed["os"]
    if "locale" in passed:
        cam["locale"] = parse_locale(passed["locale"])
    if passed.get("geoip"):
        cam["geoip"] = True
    if "proxy" in passed:
        cam["proxy"] = parse_proxy(passed["proxy"])
    if passed.get("no_humanize"):
        cam["humanize"] = False
    if passed.get("block_images"):
        cam["block_images"] = True
    if passed.get("block_webrtc"):
        cam["block_webrtc"] = True
    if passed.get("block_webgl"):
        cam["block_webgl"] = True
    if passed.get("disable_coop"):
        cam["disable_coop"] = True
    if passed.get("enable_cache"):
        cam["enable_cache"] = True
    if passed.get("isolated_eval"):
        cam["main_world_eval"] = False
    if "executable" in passed:
        cam["executable"] = passed["executable"]
    if passed.get("rotate_fingerprint"):
        cam["rotate_fingerprint"] = True
    if passed.get("arg"):
        cam["extra_args"] = list(passed["arg"])

    if passed.get("fast"):
        # Latency preset; explicit flags above win over the preset.
        cam.setdefault("enable_cache", True)
        cam.setdefault("humanize", 0.4)
        put("server", "settle_ms", layer.get("server", {}).get("settle_ms", FAST_SETTLE_MS))

    if cam:
        layer["camoufox"] = cam
    return layer


def resolve_options(args: argparse.Namespace) -> tuple[ServerOptions, Layer]:
    """Merge defaults < TOML file < env < flags into the final options.

    Returns the options and the merged layer (for ``--print-config``).
    """
    if args.headless and args.virtual_display:
        raise SystemExit("--headless and --virtual-display are mutually exclusive")

    layers: list[tuple[str, Layer]] = []
    config_path = args.config or default_config_path()
    if config_path:
        layers.append((str(config_path), load_toml_layer(config_path)))
    env = env_layer()
    if env:
        layers.append(("environment", env))
    cli = cli_layer(args)
    if cli:
        layers.append(("command line", cli))

    merged = merge_layers(*(layer for _, layer in layers))
    backend = merged.get("backend", "camoufox")
    try:
        # Only per-run layers (env, flags) are checked; TOML sections are
        # declarative and may describe both backends.
        per_run = layers[1:] if config_path else layers
        check_applicability(backend, *per_run)
        options = build_options(merged)
    except ValueError as error:
        raise SystemExit(f"invalid configuration: {error}") from error
    if backend == "cdp" and args.replace:
        raise SystemExit(
            "--replace only applies to the camoufox backend (it stops a profile holder)"
        )
    options.fail_fast = True
    return options, merged


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        try:
            print(importlib.metadata.version("agent-browser"))
        except importlib.metadata.PackageNotFoundError:
            print("0.1.0")
        return 0

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    options, _merged = resolve_options(args)
    if args.print_config:
        sys.stdout.write(dumps_toml(options_to_layer(options)))
        return 0

    if options.host in WILDCARD_HOSTS and not options.mcp_allow_wildcard:
        print(
            f"MCP endpoint refuses the wildcard bind host "
            f"{options.host or '(empty)'!r}: DNS-rebinding protection cannot be "
            "configured when every interface is bound.\n"
            "  * pass --host <address> to bind a specific interface, or\n"
            "  * pass --mcp-allow-wildcard to accept the risk.",
            file=sys.stderr,
        )
        return 1

    if options.browser.backend == "camoufox":
        # Pre-flight checks only mean something for a browser we launch.
        camoufox = options.browser.camoufox
        if camoufox.headless is False and not display_available():
            print(
                "no display detected (DISPLAY/WAYLAND_DISPLAY unset).\n"
                "  * run from a desktop session, or\n"
                "  * pass --headless, or\n"
                "  * pass --virtual-display (Linux).",
                file=sys.stderr,
            )
            return 1
        holder = locked_by(camoufox.profile)
        if holder is not None and args.replace:
            print(f"stopping agent-browser (pid {holder}) that holds this profile", file=sys.stderr)
            stop_profile_holder(camoufox.profile)
            holder = locked_by(camoufox.profile)
        if holder is not None:
            print(
                f"profile {camoufox.profile} is already in use by agent-browser "
                f"(pid {holder}).\n"
                "  * stop that server first, or\n"
                "  * restart it with --replace, or\n"
                "  * use a different profile with --profile.",
                file=sys.stderr,
            )
            return 1

    app = create_app(options)

    print(f"agent-browser listening on http://{options.host}:{options.http_port}")
    print(f"MCP endpoint (streamable HTTP): http://{options.host}:{options.http_port}{MCP_PATH}")
    if options.host in WILDCARD_HOSTS:
        print(
            "warning: wildcard bind accepted via --mcp-allow-wildcard; "
            "/mcp has no Host/Origin validation",
            file=sys.stderr,
        )
    if options.browser.backend == "camoufox":
        camoufox = options.browser.camoufox
        print(f"profile: {camoufox.profile}")
        mode = "headless" if camoufox.headless is True else camoufox.headless
        print(f"mode: {mode or 'headed'}")
        if camoufox.headless is False:
            print("the browser window is visible; the user can take over for captchas and logins")
    else:
        cdp = options.browser.cdp
        print(f"attaching to Chrome at {cdp.cdp_url} (backend=cdp)")
        if cdp.share:
            print(
                f"cdp-share: one approved upstream connection, re-served on "
                f"127.0.0.1:{cdp.share_port} — approve Chrome's prompt once "
                f"(--no-cdp-share to attach directly)"
            )
        print("this server does not own that browser; stopping it detaches without closing Chrome")
    sys.stdout.flush()

    uvicorn.run(
        app,
        host=options.host,
        port=options.http_port,
        loop="asyncio",
        workers=1,
        log_level="debug" if options.debug else "info",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
