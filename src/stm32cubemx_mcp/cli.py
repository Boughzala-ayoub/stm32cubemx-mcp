"""Command-line interface for stm32cubemx-mcp (run, doctor, config)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Literal

import anyio

from . import __version__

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
    return os.path.abspath(sys.executable)  # not resolve(): on Linux that leaves the environment that has this package


def run_doctor() -> int:
    """What is installed. The exit code is 1 when something is missing."""
    from . import engine

    try:
        report = anyio.run(engine.call, "doctor")
    except RuntimeError as exc:
        report = {"status": "not_ready", "next": [str(exc)]}
    print(json.dumps({"stm32cubemx-mcp": __version__, "stm32mx": report.pop("version", None), "python": sys.executable, **report}, indent=2, ensure_ascii=False))
    return int(report["status"] != "ok")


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
        "--text-only",
        action="store_true",
        default=_d(os.environ.get("STM32MX_VISION_MODE", "").lower() == "off"),
        help="Never send images.",
    )
    parser.add_argument(
        "--cubemx-dir",
        default=_d(None),
        help="Folder of STM32CubeMX, if it is not found by itself.",
    )
    # version 0.1 had these; entries in the settings of AI apps may still use them
    for old in ("--vision-mode", "--coord-space", "--overlay"):
        parser.add_argument(old, default=_d(None), help=argparse.SUPPRESS)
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
            "Sets up STM32 projects in the real STM32CubeMX window. "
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
        help="Show what is installed: CubeMX, compiler, firmware packages.",
    )
    doctor_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help=argparse.SUPPRESS,  # it always is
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
        help="Configure client for text-only mode (no images).",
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
    if folder := getattr(args, "cubemx_dir", None):
        os.environ["STM32MX_HOME"] = str(folder)  # stm32mx reads it
    elif not os.environ.get("STM32MX_HOME") and (exe := os.environ.get("STM32MX_EXE")):
        os.environ["STM32MX_HOME"] = str(Path(exe).parent)
    from .server import create_server

    server = create_server(images=not (args.text_only or args.vision_mode == "off"))

    transport: str = getattr(args, "transport", "stdio")
    host: str = getattr(args, "host", "127.0.0.1")
    port: int = int(getattr(args, "port", 8765))
    raw_path: str | None = getattr(args, "path", None)

    logger.info("Starting stm32cubemx-mcp v%s (transport=%s)", __version__, transport)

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
        return run_doctor()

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
    "generate_client_config",
    "main",
    "run_doctor",
]
