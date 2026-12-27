"""Add this server to every AI app found on this PC. An entry that is already there is never changed."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import anyio

from . import engine
from .cli import generate_client_config

NAME = "stm32cubemx"
ADDED, THERE = "added", "already there, not changed"


def by_file() -> list[tuple[str, Path, str, dict]]:
    """App, its settings file, whose format it uses, extra keys. The app counts as installed if the folder exists."""
    home = Path.home()
    roaming = Path(os.environ.get("APPDATA") or home / ("Library/Application Support" if sys.platform == "darwin" else ".config"))
    local = Path(os.environ.get("LOCALAPPDATA") or home / ".local/share")
    code = roaming / "Code/User"
    return [
        ("Claude Desktop", roaming / "Claude/claude_desktop_config.json", "claude-desktop", {}),
        *(("Claude Desktop (Store)", d / "claude_desktop_config.json", "claude-desktop", {}) for d in local.glob("Packages/Claude_*/LocalCache/Roaming/Claude")),
        ("Cursor", home / ".cursor/mcp.json", "cursor", {}),
        ("VS Code", code / "mcp.json", "vscode", {}),
        ("Cline", code / "globalStorage/saoudrizwan.claude-dev/settings/cline_mcp_settings.json", "cline", {}),
        ("Cline CLI", home / ".cline/data/settings/cline_mcp_settings.json", "cline", {}),
        ("Roo Code", code / "globalStorage/rooveterinaryinc.roo-cline/settings/mcp_settings.json", "cline", {}),
        ("Gemini CLI", home / ".gemini/settings.json", "gemini", {}),
        ("Antigravity", home / ".gemini/config/mcp_config.json", "cursor", {}),
        ("Copilot CLI", home / ".copilot/mcp-config.json", "cursor", {"type": "local", "tools": ["*"]}),
        ("Windsurf", home / ".codeium/windsurf/mcp_config.json", "windsurf", {}),
        ("Kiro", home / ".kiro/settings/mcp.json", "cursor", {}),
        ("LM Studio", home / ".lmstudio/mcp.json", "cursor", {}),
    ]


def add_to_file(path: Path, client: str, extra: dict) -> str:
    [(key, new)] = json.loads(generate_client_config(client, server_name=NAME)).items()
    for _ in range(3):
        try:
            text = path.read_text(encoding="utf-8-sig") if path.is_file() else ""
            data = json.loads(text) if text.strip() else {}
            servers = data.setdefault(key, {})
            if NAME in servers:
                return THERE
            servers[NAME] = {**extra, **new[NAME]}
        except (ValueError, AttributeError, TypeError):  # comments in the file, or not the shape we know
            return f"NOT added, {path} is not plain JSON. Paste the entry below yourself"
        if text:
            shutil.copy2(path, path.with_name(f"{path.name}.before-{NAME}"))
        tmp = path.with_name(f"{path.name}.{NAME}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            if (path.read_text(encoding="utf-8-sig") if path.is_file() else "") != text:
                tmp.unlink(missing_ok=True)
                continue  # the app has saved its settings in between
            # ponytail: a save in the microseconds before the next line is lost; no replace of the standard library sees it
            os.replace(tmp, path)
            return ADDED
        except OSError:
            tmp.unlink(missing_ok=True)
            raise
    return f"NOT added, {path} kept changing while saving. Try again."


def by_command() -> list[tuple[str, str, list[str], list[Path], str]]:
    """App, its command, the arguments that add a server, its settings files, how our entry looks in them."""
    home = Path.home()
    codex = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    opencode = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "opencode"
    return [
        ("Claude Code", "claude", ["mcp", "add", "-s", "user", NAME, "--"], [], ""),  # it refuses a second entry itself
        ("Codex", "codex", ["mcp", "add", NAME, "--"], [codex / "config.toml"], rf"(?m)^\s*\[mcp_servers\.\"?{NAME}\"?\]"),
        ("OpenCode", "opencode", ["mcp", "add", NAME, "--global", "--"], [opencode / "opencode.json", opencode / "opencode.jsonc"], rf'"{NAME}"\s*:'),
    ]


def add_by_command(exe: str, args: list[str], files: list[Path], ours: str) -> str:
    if any(f.is_file() and re.search(ours, f.read_text(encoding="utf-8", errors="replace")) for f in files):
        return THERE
    entry = json.loads(generate_client_config("cursor", server_name=NAME))["mcpServers"][NAME]
    try:
        run = subprocess.run([exe, *args, entry["command"], *entry["args"]], capture_output=True, text=True, encoding="utf-8",
                             errors="replace", stdin=subprocess.DEVNULL, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"NOT added, {exc}"
    said = (run.stdout + run.stderr).strip()
    if run.returncode == 0:
        return ADDED
    return THERE if "already exists" in said else f"NOT added, it said: {said[-200:]}"


def install() -> int:
    results = [(app, add_by_command(exe, *rest)) for app, cmd, *rest in by_command() if (exe := shutil.which(cmd))]
    results += [(app, add_to_file(path, *rest)) for app, path, *rest in by_file() if path.parent.is_dir()]
    for app, result in results:
        print(f"  {app:<23} {result}")
    if not results:
        print("  No AI app found on this PC.")
    print("\nAny other app: add this to its MCP settings.\n" + generate_client_config("cursor", server_name=NAME))
    try:
        found = anyio.run(engine.call, "doctor")
    except RuntimeError as exc:
        print(f"\nNOT ready: {exc}")
        return 1
    print(f"\nstm32mx {found.get('version')}, STM32CubeMX: {found.get('cubemx')}")
    for hint in found.get("next", []):
        print(hint)
    print("\nRestart your AI app, then ask it for a project, for example:\n"
          "  Make a blinky with a UART console on the STM32F446RET6 in CubeMX. Compile it.")
    return 1 if any(result.startswith("NOT") for _, result in results) else 0
