"""The installer writes into other apps' settings, so nothing that is already in there may get lost."""

import json
import subprocess
import sys

import pytest

from stm32cubemx_mcp import install as inst


@pytest.fixture
def home(tmp_path, monkeypatch):
    for var, sub in (("USERPROFILE", ""), ("HOME", ""), ("APPDATA", "AppData/Roaming"), ("LOCALAPPDATA", "AppData/Local")):
        monkeypatch.setenv(var, str(tmp_path / sub))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(inst.shutil, "which", lambda *_: None)

    async def doctor(*_):
        return {"version": "0", "cubemx": "C:/mx", "next": []}
    monkeypatch.setattr(inst.engine, "call", doctor)
    return tmp_path


def test_only_installed_apps_get_an_entry_and_their_own_settings_stay(home, capsys):
    cursor, code = home / ".cursor/mcp.json", home / "AppData/Roaming/Code/User/mcp.json"
    for f in (cursor, code):
        f.parent.mkdir(parents=True)
    old = '\ufeff{"theme": "größe", "mcpServers": {"other": {"command": "x"}}}'
    cursor.write_text(old, encoding="utf-8")
    assert inst.install() == 0
    now = json.loads(cursor.read_text(encoding="utf-8"))
    assert now["theme"] == "größe" and now["mcpServers"]["other"] == {"command": "x"}
    assert now["mcpServers"]["stm32cubemx"] == {"command": sys.executable, "args": ["-m", "stm32cubemx_mcp.cli"]}
    assert (home / ".cursor/mcp.json.before-stm32cubemx").read_text(encoding="utf-8") == old
    assert json.loads(code.read_text(encoding="utf-8"))["servers"]["stm32cubemx"]["type"] == "stdio"
    assert not (home / ".gemini").exists() and "Gemini" not in capsys.readouterr().out


def test_what_the_app_saves_in_between_is_kept(home, monkeypatch):
    f = home / ".cursor/mcp.json"
    f.parent.mkdir()
    f.write_text('{"mcpServers": {"one": {}}}', encoding="utf-8")
    copy = inst.shutil.copy2

    def slow_copy(*args):
        copy(*args)
        if "two" not in f.read_text(encoding="utf-8"):
            f.write_text('{"mcpServers": {"one": {}, "two": {}}}', encoding="utf-8")
    monkeypatch.setattr(inst.shutil, "copy2", slow_copy)
    assert inst.install() == 0
    assert list(json.loads(f.read_text(encoding="utf-8"))["mcpServers"]) == ["one", "two", "stm32cubemx"]


def test_a_file_that_keeps_changing_stops_without_recursing_or_leaking_tmp(home, monkeypatch):
    f = home / ".cursor/mcp.json"
    f.parent.mkdir()
    f.write_text('{"mcpServers": {}}', encoding="utf-8")
    n = [0]

    def keep_changing(*_args):
        n[0] += 1
        f.write_text(json.dumps({"mcpServers": {}, "rev": n[0]}), encoding="utf-8")

    monkeypatch.setattr(inst.shutil, "copy2", keep_changing)
    res = inst.add_to_file(f, "cursor", {})
    assert res.startswith("NOT added")
    assert n[0] <= 4
    assert not list(f.parent.glob("*.tmp"))


def test_a_second_run_changes_nothing(home, capsys):
    f = home / ".cursor/mcp.json"
    f.parent.mkdir()
    f.write_text('{"mcpServers": {"stm32cubemx": {"command": "mine", "env": {"STM32MX_HOME": "D:/mx"}}}}', encoding="utf-8")
    before = f.read_bytes()
    assert inst.install() == 0 and f.read_bytes() == before and "already there" in capsys.readouterr().out


@pytest.mark.parametrize("text", ['{\n  // my note\n  "servers": {}\n}', "[]", '{"servers": []}', '{"servers": null}'])
def test_a_file_it_cannot_read_safely_is_left_alone(home, capsys, text):
    f = home / "AppData/Roaming/Code/User/mcp.json"
    f.parent.mkdir(parents=True)
    f.write_text(text, encoding="utf-8")
    assert inst.install() == 1 and f.read_text(encoding="utf-8") == text and "NOT added" in capsys.readouterr().out


def test_an_entry_in_codex_or_opencode_is_not_overwritten(home, monkeypatch):
    monkeypatch.setattr(inst.subprocess, "run", lambda *_, **__: pytest.fail("the command would overwrite the entry"))
    (home / ".codex").mkdir()
    (home / ".codex/config.toml").write_text("[mcp_servers.stm32cubemx]\ncommand = 'mine'\n", encoding="utf-8")
    (home / ".config/opencode").mkdir(parents=True)
    (home / ".config/opencode/opencode.jsonc").write_text('{"mcp": {"servers": {"stm32cubemx": {}}}}', encoding="utf-8")
    rows = {app: rest for app, _, *rest in inst.by_command()}
    assert inst.add_by_command("codex", *rows["Codex"]) == inst.add_by_command("opencode", *rows["OpenCode"]) == inst.THERE


def test_a_client_that_probes_and_then_falls_back_is_still_served():
    """OpenCode does this when the server starts slowly; the MCP library alone refuses the fallback."""
    new = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}}
    old = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
    lines = [{"id": 1, "method": "server/discover", "params": new}, {"id": 2, "method": "initialize", "params": old},
             {"method": "notifications/initialized"}, {"id": 3, "method": "tools/list", "params": {}}]
    with subprocess.Popen([sys.executable, "-m", "stm32cubemx_mcp.cli"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, encoding="utf-8") as server:
        server.stdin.write("".join(json.dumps({"jsonrpc": "2.0", **line}) + "\n" for line in lines))
        server.stdin.flush()
        answers = {}
        while 3 not in answers:
            answer = json.loads(server.stdout.readline())
            answers[answer.get("id")] = answer
        server.stdin.close()
    assert "error" in answers[1] and "result" in answers[2] and len(answers[3]["result"]["tools"]) == 8
