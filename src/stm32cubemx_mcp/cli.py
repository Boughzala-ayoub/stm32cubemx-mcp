"""Command-line interface for stm32cubemx-mcp (run, doctor, config)."""

from __future__ import annotations

import argparse
import ctypes
import importlib.metadata
import inspect
import json
import logging
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any, Literal, cast

import anyio

from . import __version__
from .config import SessionConfig, discover_cubemx_installation
from .models import CoordSpace, OverlayMode, VisionMode

logger = logging.getLogger("stm32cubemx_mcp.cli")

SUPPORTED_CLIENTS: tuple[str, ...] = (
    "claude-desktop",
    "claude-code",
    "cursor",
    "vscode",
    "codex",
    "gemini",
    "opencode",
    "t3code",
    "windsurf",
    "cline",
)

CLIENT_CONFIG_METADATA: dict[str, dict[str, str]] = {
    "claude-desktop": {
        "title": "Claude Desktop",
        "path": r"%APPDATA%\Claude\claude_desktop_config.json",
        "format": "json",
    },
    "claude-code": {
        "title": "Claude Code",
        "path": ".mcp.json (project) or ~/.claude.json (user)",
        "format": "json",
    },
    "cursor": {
        "title": "Cursor",
        "path": ".cursor/mcp.json (project) or ~/.cursor/mcp.json (user)",
        "format": "json",
    },
    "vscode": {
        "title": "VS Code Copilot",
        "path": ".vscode/mcp.json (workspace) or User mcp.json",
        "format": "json",
    },
    "codex": {
        "title": "OpenAI Codex CLI",
        "path": "~/.codex/config.toml",
        "format": "toml",
    },
    "gemini": {
        "title": "Google Gemini CLI",
        "path": "~/.gemini/settings.json or .gemini/settings.json",
        "format": "json",
    },
    "opencode": {
        "title": "OpenCode",
        "path": "opencode.json",
        "format": "json",
    },
    "t3code": {
        "title": "T3 Code",
        "path": "T3 Code MCP settings (mcpServers)",
        "format": "json",
    },
    "windsurf": {
        "title": "Windsurf",
        "path": "~/.codeium/windsurf/mcp_config.json",
        "format": "json",
    },
    "cline": {
        "title": "Cline / Roo Code",
        "path": "cline_mcp_settings.json",
        "format": "json",
    },
}


def _configure_stderr_logging(level_name: str) -> None:
    """Configure logging strictly to ``sys.stderr`` so ``stdout`` stays clean for stdio MCP."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    logging.basicConfig(level=level, handlers=[handler], force=True)


def _resolve_python_exe(python_exe: str | None) -> str:
    """Resolve ``python_exe`` or default to the current interpreter path."""
    if python_exe and python_exe.strip() and python_exe.strip() != "<auto>":
        return python_exe.strip()
    try:
        return str(Path(sys.executable).resolve())
    except OSError:
        return sys.executable


def _package_version(dist_name: str) -> str | None:
    """Return installed distribution version or ``None`` if unavailable."""
    try:
        return importlib.metadata.version(dist_name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _probe_windows_ocr() -> dict[str, Any]:
    """Probe Windows built-in ``Windows.Media.Ocr.OcrEngine`` availability and languages."""
    if sys.platform != "win32":
        return {
            "available": False,
            "languages": [],
            "error": "Windows.Media.Ocr is only available on Windows.",
        }

    ps_script = (
        "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
        "$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]; "
        "$langs = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | "
        "ForEach-Object { $_.LanguageTag }; "
        "Write-Output ($langs -join ',')"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception as exc:
        return {
            "available": False,
            "languages": [],
            "error": f"Failed to probe Windows.Media.Ocr: {exc}",
        }

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return {
            "available": False,
            "languages": [],
            "error": err or f"PowerShell exited with code {proc.returncode}",
        }

    raw_langs = proc.stdout.strip()
    languages = [tag.strip() for tag in raw_langs.split(",") if tag.strip()]
    return {
        "available": bool(languages),
        "languages": languages,
        "error": "" if languages else "No Windows OCR recognizer language packs installed.",
    }


def _probe_monitors() -> dict[str, Any]:
    """Inspect connected displays and virtual desktop layout using ``mss``."""
    result: dict[str, Any] = {
        "available": False,
        "virtual_desktop": None,
        "monitors": [],
        "system_dpi": None,
        "error": "",
    }

    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            if hasattr(user32, "GetDpiForSystem"):
                result["system_dpi"] = int(user32.GetDpiForSystem())
        except Exception:
            pass

    try:
        import mss

        mss_cls = getattr(mss, "MSS", mss.mss)
        with mss_cls() as sct:
            raw_monitors = list(sct.monitors)
    except Exception as exc:
        result["error"] = f"Failed to query monitors via mss: {exc}"
        return result

    if not raw_monitors:
        result["error"] = "No monitors reported by mss."
        return result

    result["available"] = True
    vmon = raw_monitors[0]
    result["virtual_desktop"] = {
        "left": int(vmon.get("left", 0)),
        "top": int(vmon.get("top", 0)),
        "width": int(vmon.get("width", 0)),
        "height": int(vmon.get("height", 0)),
    }

    physical: list[dict[str, Any]] = []
    for idx, mon in enumerate(raw_monitors[1:], start=1):
        entry: dict[str, Any] = {
            "index": idx,
            "left": int(mon.get("left", 0)),
            "top": int(mon.get("top", 0)),
            "width": int(mon.get("width", 0)),
            "height": int(mon.get("height", 0)),
        }
        if "is_primary" in mon:
            entry["is_primary"] = bool(mon["is_primary"])
        if "name" in mon:
            entry["name"] = str(mon["name"])
        physical.append(entry)

    result["monitors"] = physical
    return result


def run_doctor(cubemx_dir: str | None = None) -> dict[str, Any]:
    """Run an environment & STM32CubeMX readiness diagnostic check."""
    installation = discover_cubemx_installation(override_dir=cubemx_dir)
    ocr_info = _probe_windows_ocr()
    monitor_info = _probe_monitors()

    packages = {
        "stm32cubemx-mcp": _package_version("stm32cubemx-mcp") or __version__,
        "mcp": _package_version("mcp"),
        "pillow": _package_version("pillow"),
        "mss": _package_version("mss"),
        "pydantic": _package_version("pydantic"),
        "pyperclip": _package_version("pyperclip"),
    }

    exe_found = bool(installation.get("exe_path"))
    jre_found = bool(installation.get("jre_dir"))
    jab_dll_found = bool(installation.get("jab_dll"))
    ocr_available = bool(ocr_info.get("available"))
    monitors_available = bool(monitor_info.get("available"))

    issues: list[str] = []
    warnings: list[str] = []

    if sys.version_info < (3, 11):
        issues.append(f"Python >= 3.11 required (detected {platform.python_version()}).")
    if packages["mcp"] is None:
        issues.append("Package 'mcp' is not installed in the active Python environment.")
    if packages["pillow"] is None:
        issues.append("Package 'pillow' is not installed.")
    if packages["mss"] is None:
        issues.append("Package 'mss' is not installed.")

    if not exe_found:
        issues.append(
            "STM32CubeMX.exe was not found automatically. Pass --cubemx-dir or set STM32MX_HOME."
        )
    if not jre_found:
        warnings.append(
            "Bundled STM32CubeMX JRE directory was not found; Java Access Bridge may rely on system DLL."
        )
    if not jab_dll_found:
        warnings.append(
            "WindowsAccessBridge-64.dll not found; semantic JAB tree will be unavailable (OCR + vision still work)."
        )
    if not ocr_available:
        warnings.append(
            f"Windows.Media.Ocr unavailable ({ocr_info.get('error', 'unknown reason')})."
        )
    if not monitors_available:
        warnings.append(
            f"Monitor layout detection failed ({monitor_info.get('error', 'unknown reason')})."
        )

    ready_vision = (
        packages["mcp"] is not None
        and packages["pillow"] is not None
        and packages["mss"] is not None
        and exe_found
        and monitors_available
    )
    ready_text_only = (
        packages["mcp"] is not None
        and exe_found
        and (jab_dll_found or ocr_available)
    )

    if issues:
        overall_status = "not_ready"
    elif warnings:
        overall_status = "degraded"
    else:
        overall_status = "ready"

    return {
        "python": {
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "executable": sys.executable,
            "platform": platform.platform(),
        },
        "packages": packages,
        "cubemx": {
            **installation,
            "exe_found": exe_found,
            "jre_found": jre_found,
            "jab_dll_found": jab_dll_found,
        },
        "windows_ocr": ocr_info,
        "monitors": monitor_info,
        "readiness": {
            "status": overall_status,
            "ready_vision_mode": ready_vision,
            "ready_text_only_mode": ready_text_only,
            "issues": issues,
            "warnings": warnings,
        },
    }


def format_doctor_report(report: dict[str, Any]) -> str:
    """Format a :func:`run_doctor` dict into a concise, human-readable report."""
    py = report["python"]
    pkgs = report["packages"]
    mx = report["cubemx"]
    ocr = report["windows_ocr"]
    mons = report["monitors"]
    ready = report["readiness"]

    lines: list[str] = [
        f"stm32cubemx-mcp doctor (v{__version__})",
        "=" * 56,
        f"Python          : {py['version']} ({py['implementation']})",
        f"Executable      : {py['executable']}",
        f"Platform        : {py['platform']}",
        f"MCP SDK         : {pkgs['mcp'] or 'MISSING'}",
        f"Dependencies    : pillow={pkgs['pillow'] or 'MISSING'}, mss={pkgs['mss'] or 'MISSING'}, "
        f"pydantic={pkgs['pydantic'] or 'MISSING'}, pyperclip={pkgs['pyperclip'] or 'MISSING'}",
        "",
        "STM32CubeMX Installation:",
        f"  install_dir   : {mx['install_dir'] or '(not found)'}",
        f"  exe_path      : {mx['exe_path'] or '(not found)'}",
        f"  jre_dir       : {mx['jre_dir'] or '(not found)'}",
        f"  jab_dll       : {mx['jab_dll'] or '(not found)'}",
        "",
        "Windows.Media.Ocr:",
        f"  available     : {'yes' if ocr['available'] else 'no'}",
        f"  languages     : {', '.join(ocr['languages']) if ocr['languages'] else '(none)'}",
    ]
    if ocr.get("error"):
        lines.append(f"  detail        : {ocr['error']}")

    lines.append("")
    lines.append("Monitors:")
    if mons.get("available"):
        vd = mons["virtual_desktop"]
        dpi_str = f", system_dpi={mons['system_dpi']}" if mons.get("system_dpi") else ""
        lines.append(
            f"  virtual       : {vd['width']}x{vd['height']} at ({vd['left']}, {vd['top']}){dpi_str}"
        )
        for m in mons.get("monitors", []):
            primary_tag = " [primary]" if m.get("is_primary") else ""
            lines.append(
                f"  display #{m['index']}    : {m['width']}x{m['height']} at ({m['left']}, {m['top']}){primary_tag}"
            )
    else:
        lines.append(f"  unavailable   : {mons.get('error', 'unknown')}")

    lines.extend(
        [
            "",
            "Readiness Summary:",
            f"  status        : {ready['status'].upper()}",
            f"  vision_mode   : {'READY' if ready['ready_vision_mode'] else 'NOT READY'}",
            f"  text_only     : {'READY' if ready['ready_text_only_mode'] else 'NOT READY'}",
        ]
    )
    for issue in ready.get("issues", []):
        lines.append(f"  [ISSUE]       : {issue}")
    for warn in ready.get("warnings", []):
        lines.append(f"  [WARN]        : {warn}")

    return "\n".join(lines)


def _build_stdio_args(text_only: bool) -> list[str]:
    """Build standard Python CLI arguments for launching the MCP server over stdio."""
    args = ["-m", "stm32cubemx_mcp.cli"]
    if text_only:
        args.append("--text-only")
    return args


def _build_env_dict(text_only: bool) -> dict[str, str]:
    """Build optional environment variables for client configs."""
    if text_only:
        return {"STM32MX_VISION_MODE": "off"}
    return {}


def _generate_single_client_config(
    client: str,
    *,
    transport: Literal["stdio", "http"],
    text_only: bool,
    host: str,
    port: int,
    path: str,
    python_exe: str,
    server_name: str,
) -> str:
    """Generate a single client's exact ready-to-paste JSON or TOML config snippet."""
    norm_path = path if path.startswith("/") else f"/{path}"
    http_url = f"http://{host}:{port}{norm_path}"
    stdio_args = _build_stdio_args(text_only)
    env_dict = _build_env_dict(text_only)

    if client == "codex":
        if transport == "stdio":
            toml_lines = [
                f"[mcp_servers.{server_name}]",
                f"command = {json.dumps(python_exe)}",
                f"args = {json.dumps(stdio_args)}",
            ]
            if env_dict:
                toml_lines.append("")
                toml_lines.append(f"[mcp_servers.{server_name}.env]")
                for k, v in env_dict.items():
                    toml_lines.append(f"{k} = {json.dumps(v)}")
            return "\n".join(toml_lines)
        return "\n".join(
            [
                f"[mcp_servers.{server_name}]",
                f"url = {json.dumps(http_url)}",
            ]
        )

    if client == "vscode":
        if transport == "stdio":
            entry: dict[str, Any] = {
                "type": "stdio",
                "command": python_exe,
                "args": stdio_args,
            }
            if env_dict:
                entry["env"] = env_dict
        else:
            entry = {
                "type": "http",
                "url": http_url,
            }
        return json.dumps({"servers": {server_name: entry}}, indent=2)

    if client == "opencode":
        if transport == "stdio":
            opencode_env = {"STM32MX_VISION_MODE": "off" if text_only else "on"}
            entry = {
                "type": "local",
                "command": [python_exe, *stdio_args],
                "environment": opencode_env,
            }
        else:
            entry = {
                "type": "remote",
                "url": http_url,
            }
        return json.dumps({"mcp": {"servers": {server_name: entry}}}, indent=2)

    if client == "gemini":
        if transport == "stdio":
            entry = {
                "command": python_exe,
                "args": stdio_args,
            }
            if env_dict:
                entry["env"] = env_dict
        else:
            entry = {
                "httpUrl": http_url,
            }
        return json.dumps({"mcpServers": {server_name: entry}}, indent=2)

    if client == "claude-code":
        if transport == "stdio":
            entry = {
                "type": "stdio",
                "command": python_exe,
                "args": stdio_args,
            }
            if env_dict:
                entry["env"] = env_dict
        else:
            entry = {
                "type": "http",
                "url": http_url,
            }
        return json.dumps({"mcpServers": {server_name: entry}}, indent=2)

    if client == "claude-desktop":
        if transport == "stdio":
            entry = {
                "command": python_exe,
                "args": stdio_args,
            }
            if env_dict:
                entry["env"] = env_dict
        else:
            entry = {
                "command": "npx",
                "args": ["-y", "mcp-remote", http_url],
            }
        return json.dumps({"mcpServers": {server_name: entry}}, indent=2)

    if client == "cursor":
        if transport == "stdio":
            entry = {
                "command": python_exe,
                "args": stdio_args,
            }
            if env_dict:
                entry["env"] = env_dict
        else:
            entry = {
                "url": http_url,
            }
        return json.dumps({"mcpServers": {server_name: entry}}, indent=2)

    if client == "t3code":
        if transport == "stdio":
            entry = {
                "command": python_exe,
                "args": stdio_args,
            }
            if env_dict:
                entry["env"] = env_dict
        else:
            entry = {
                "type": "streamable-http",
                "url": http_url,
            }
        return json.dumps({"mcpServers": {server_name: entry}}, indent=2)

    if client == "windsurf":
        if transport == "stdio":
            entry = {
                "command": python_exe,
                "args": stdio_args,
            }
            if env_dict:
                entry["env"] = env_dict
        else:
            entry = {
                "serverUrl": http_url,
            }
        return json.dumps({"mcpServers": {server_name: entry}}, indent=2)

    if client == "cline":
        if transport == "stdio":
            entry = {
                "command": python_exe,
                "args": stdio_args,
                "disabled": False,
            }
            if env_dict:
                entry["env"] = env_dict
        else:
            entry = {
                "type": "streamableHttp",
                "url": http_url,
                "disabled": False,
            }
        return json.dumps({"mcpServers": {server_name: entry}}, indent=2)

    raise ValueError(
        f"Unsupported client '{client}'. Choose 'all' or one of: {', '.join(SUPPORTED_CLIENTS)}"
    )


def generate_client_config(
    client: str = "all",
    *,
    transport: Literal["stdio", "http"] = "stdio",
    text_only: bool = False,
    host: str = "127.0.0.1",
    port: int = 8765,
    path: str = "/mcp",
    python_exe: str | None = None,
    server_name: str = "stm32cubemx",
) -> str:
    """Generate ready-to-paste MCP client configuration snippet(s).

    When ``client`` is a single client name (e.g. ``"vscode"``, ``"codex"``), returns
    the exact valid JSON or TOML configuration snippet directly. When ``client`` is
    ``"all"``, returns a Markdown-formatted guide covering every supported client.
    """
    normalized_client = client.strip().lower()
    if transport not in ("stdio", "http"):
        raise ValueError(f"Unsupported transport '{transport}'. Expected 'stdio' or 'http'.")

    resolved_python = _resolve_python_exe(python_exe)

    if normalized_client != "all":
        return _generate_single_client_config(
            normalized_client,
            transport=transport,
            text_only=text_only,
            host=host,
            port=port,
            path=path,
            python_exe=resolved_python,
            server_name=server_name,
        )

    sections: list[str] = []
    if transport == "http":
        norm_path = path if path.startswith("/") else f"/{path}"
        start_cmd = (
            f'"{resolved_python}" -m stm32cubemx_mcp.cli --transport streamable-http '
            f"--host {host} --port {port} --path {norm_path}"
        )
        if text_only:
            start_cmd += " --text-only"
        sections.append(
            "# Start the local Streamable HTTP MCP server first:\n"
            f"```powershell\n{start_cmd}\n```"
        )

    for name in SUPPORTED_CLIENTS:
        meta = CLIENT_CONFIG_METADATA[name]
        snippet = _generate_single_client_config(
            name,
            transport=transport,
            text_only=text_only,
            host=host,
            port=port,
            path=path,
            python_exe=resolved_python,
            server_name=server_name,
        )
        lang = meta["format"]
        sections.append(
            f"## {meta['title']} (`{name}`)\n"
            f"Config file: `{meta['path']}`\n\n"
            f"```{lang}\n{snippet}\n```"
        )

    return "\n\n".join(sections)


def _add_server_options(
    parser: argparse.ArgumentParser,
    *,
    suppress_defaults: bool = False,
) -> None:
    """Attach MCP server runtime flags to a root or ``run`` parser."""
    def _d(val: Any) -> Any:
        return argparse.SUPPRESS if suppress_defaults else val

    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http", "sse"),
        default=_d("stdio"),
        help="MCP transport protocol (default: stdio).",
    )
    parser.add_argument(
        "--host",
        default=_d("127.0.0.1"),
        help="Bind host for HTTP/SSE transports (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_d(8765),
        help="Bind port for HTTP/SSE transports (default: 8765).",
    )
    parser.add_argument(
        "--path",
        default=_d(None),
        help="HTTP endpoint path (default: /mcp for streamable-http, /sse for sse).",
    )
    parser.add_argument(
        "--vision-mode",
        choices=("on", "off", "auto"),
        default=_d(None),
        help="Override vision mode (on, off, auto). Defaults to STM32MX_VISION_MODE env or 'on'.",
    )
    parser.add_argument(
        "--text-only",
        action="store_true",
        default=_d(False),
        help="Shorthand for --vision-mode off (no screenshots returned; JAB + OCR only).",
    )
    parser.add_argument(
        "--coord-space",
        choices=("normalized", "image", "window", "screen"),
        default=_d(None),
        help="Override default coordinate space (normalized, image, window, screen).",
    )
    parser.add_argument(
        "--overlay",
        choices=("som", "grid", "som+grid", "none"),
        default=_d(None),
        help="Override default visual annotation overlay (som, grid, som+grid, none).",
    )
    parser.add_argument(
        "--cubemx-dir",
        default=_d(None),
        help="Optional override path to the STM32CubeMX installation directory.",
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        type=str.upper,
        default=_d("INFO"),
        help="Logging verbosity sent strictly to stderr (default: INFO).",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="stm32cubemx-mcp",
        description=(
            "Universal Computer-Use MCP Server for STM32CubeMX on Windows. "
            "Run with no subcommand (or 'run') to start the MCP server."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    _add_server_options(parser, suppress_defaults=False)

    subparsers = parser.add_subparsers(dest="command")

    run_parser = subparsers.add_parser(
        "run",
        help="Run the STM32CubeMX MCP server (default action when no subcommand is given).",
    )
    _add_server_options(run_parser, suppress_defaults=True)

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Inspect Python, MCP, STM32CubeMX install, Windows OCR, and monitors.",
    )
    doctor_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output health check report as JSON.",
    )
    doctor_parser.add_argument(
        "--cubemx-dir",
        default=None,
        help="Optional STM32CubeMX installation directory override.",
    )

    subparsers.add_parser(
        "install",
        help="Add this server to every AI app found on this PC. Existing entries are not changed.",
    )

    config_parser = subparsers.add_parser(
        "config",
        help="Generate ready-to-paste MCP client configuration snippets.",
    )
    config_parser.add_argument(
        "--client",
        choices=("all", *SUPPORTED_CLIENTS),
        default="all",
        help="Target AI client (default: all).",
    )
    config_parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default="stdio",
        help="Client transport format (default: stdio).",
    )
    config_parser.add_argument(
        "--text-only",
        action="store_true",
        default=False,
        help="Configure client for text-only mode (no images; JAB + OCR only).",
    )
    config_parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host used in HTTP config URLs (default: 127.0.0.1).",
    )
    config_parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Port used in HTTP config URLs (default: 8765).",
    )
    config_parser.add_argument(
        "--path",
        default="/mcp",
        help="Endpoint path used in HTTP config URLs (default: /mcp).",
    )
    config_parser.add_argument(
        "--python-exe",
        default="<auto>",
        help="Python interpreter path for stdio configs (default: auto-detected).",
    )

    return parser


def _build_session_config_from_args(args: argparse.Namespace) -> SessionConfig:
    """Create a ``SessionConfig`` from environment variables overlaid with CLI flags."""
    config = SessionConfig.from_env()

    if getattr(args, "text_only", False):
        config.vision_mode = "off"
    elif getattr(args, "vision_mode", None) is not None:
        config.vision_mode = cast(VisionMode, args.vision_mode)

    if getattr(args, "coord_space", None) is not None:
        config.default_coord_space = cast(CoordSpace, args.coord_space)

    if getattr(args, "overlay", None) is not None:
        config.default_overlay = cast(OverlayMode, args.overlay)

    cubemx_dir = getattr(args, "cubemx_dir", None)
    if cubemx_dir:
        config.installation = discover_cubemx_installation(override_dir=cubemx_dir)

    return config


async def _serve_stdio(server: Any) -> None:
    """Speak only the ``initialize`` handshake, which every client knows.

    ``server.run`` settles on the 2026 protocol as soon as a client probes for it. A client that stops
    waiting for the answer (OpenCode, on a slow first start) falls back to ``initialize`` and is refused.
    """
    from mcp.server.runner import serve_loop
    from mcp.server.stdio import stdio_server

    low = server._lowlevel_server
    async with stdio_server() as (read, write), low.lifespan(low) as state:
        await serve_loop(low, read, write, lifespan_state=state, init_options=low.create_initialization_options())


def _run_server(args: argparse.Namespace) -> int:
    """Instantiate and run the STM32CubeMX MCP server."""
    _configure_stderr_logging(getattr(args, "log_level", "INFO"))
    session_config = _build_session_config_from_args(args)

    try:
        from .server import create_server
    except ImportError as exc:
        logger.error("Failed to import stm32cubemx_mcp.server.create_server: %s", exc)
        return 1

    sig = inspect.signature(create_server)
    if len(sig.parameters) > 0:
        created = create_server(session_config)
    else:
        created = create_server()

    server = created[0] if isinstance(created, tuple) else created

    transport: str = getattr(args, "transport", "stdio")
    host: str = getattr(args, "host", "127.0.0.1")
    port: int = int(getattr(args, "port", 8765))
    raw_path: str | None = getattr(args, "path", None)

    logger.info(
        "Starting stm32cubemx-mcp v%s (transport=%s, vision_mode=%s, coord_space=%s, overlay=%s)",
        __version__,
        transport,
        session_config.vision_mode,
        session_config.default_coord_space,
        session_config.default_overlay,
    )

    if transport == "stdio":
        anyio.run(_serve_stdio, server)
    elif transport == "streamable-http":
        endpoint_path = raw_path if raw_path is not None else "/mcp"
        logger.info("Listening on http://%s:%d%s", host, port, endpoint_path)
        server.run(
            transport="streamable-http",
            host=host,
            port=port,
            streamable_http_path=endpoint_path,
        )
    elif transport == "sse":
        sse_path = raw_path if raw_path is not None else "/sse"
        logger.info("Listening (SSE) on http://%s:%d%s", host, port, sse_path)
        server.run(
            transport="sse",
            host=host,
            port=port,
            sse_path=sse_path,
        )
    else:
        logger.error("Unsupported transport: %s", transport)
        return 2

    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``stm32cubemx-mcp``."""
    parser = build_parser()
    args = parser.parse_args(argv)

    command = getattr(args, "command", None)
    if command == "doctor":
        report = run_doctor(cubemx_dir=getattr(args, "cubemx_dir", None))
        if getattr(args, "as_json", False):
            print(json.dumps(report, indent=2))
        else:
            print(format_doctor_report(report))
        return 0 if report["readiness"]["status"] != "not_ready" else 1

    if command == "install":
        from .install import install  # it imports this module

        return install()

    if command == "config":
        snippet = generate_client_config(
            client=args.client,
            transport=args.transport,
            text_only=bool(args.text_only),
            host=args.host,
            port=args.port,
            path=args.path,
            python_exe=args.python_exe,
        )
        print(snippet)
        return 0

    return _run_server(args)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "CLIENT_CONFIG_METADATA",
    "SUPPORTED_CLIENTS",
    "build_parser",
    "format_doctor_report",
    "generate_client_config",
    "main",
    "run_doctor",
]
