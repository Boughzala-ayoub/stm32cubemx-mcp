"""The tools in front of stm32mx: what they send to it, and what the AI gets back."""

import base64
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import Client
from mcp.types import ElicitResult

from stm32cubemx_mcp import engine, server as srv
from stm32cubemx_mcp.cli import CLIENT_CONFIG_METADATA, SUPPORTED_CLIENTS, generate_client_config, main

IOC = Path(__file__).parents[1] / "examples/RaceLogger/RaceLogger.ioc"
PNG = b"\x89PNG not really"
QUESTION = {
    "status": "needs_user_decision", "question": "Which supply?", "evidence": "PWR is at its default", "choices": ["proceed as configured", "change them first"], "question_id": "1a2b",
    "next": 'Then: stm32mx answer "<choice>" --question 1a2b --words "<what the user wrote>". The user may also click it; then: stm32mx run continue',
}


class Fake:
    """stm32mx without CubeMX: notes each command and gives the answers it was told."""

    def __init__(self, **answers):
        self.answers, self.calls, self.plans = {"status": {"status": "ok", "file": str(IOC)}, **answers}, [], []

    async def __call__(self, *args, stdin="", seconds=0):
        self.calls.append(args)
        if stdin:
            self.plans.append(stdin)
        if args[0] == "shot":
            Path(args[1]).write_bytes(PNG)
        return engine.in_our_words(self.answers.get(args[0], {"status": "ok"}))

    @property
    def last(self):
        return " ".join(self.calls[-1])


@pytest.fixture
def fake(monkeypatch):
    def make(**answers):
        f = Fake(**answers)
        monkeypatch.setattr(engine, "call", f)
        return f
    return make


async def use(client, tool, **args):
    res = await client.call_tool(tool, args)
    assert not res.is_error, res.content
    return json.loads(res.content[0].text), res.content


async def test_what_is_on_offer(fake):
    fake()
    async with Client(srv.create_server()) as c:
        assert {t.name for t in (await c.list_tools()).tools} == {"configure", "decide", "check", "project", "session", "observe", "press", "raw_input"}
        for r in (await c.list_resources()).resources:
            assert (await c.read_resource(str(r.uri))).contents[0].text
        assert "STM32U575ZITxQ" in (await c.read_resource("cubemx://project/ioc")).contents[0].text
        prompts = {p.name: p for p in (await c.list_prompts()).prompts}
        assert set(prompts) == {"new_stm32_project", "configure_peripheral", "configure_pin", "configure_clocks_and_generate", "debug_conflict"}
        for name, p in prompts.items():
            text = (await c.get_prompt(name, {a.name: f"<{a.name}>" for a in p.arguments})).messages[0].content.text
            assert all(f"<{a.name}>" in text for a in p.arguments), text
    assert len(srv.SERVER_INSTRUCTIONS) < 2100, "some apps cut longer ones off"


async def test_each_tool_sends_the_right_command(fake):
    f = fake()
    async with Client(srv.create_server()) as c:
        await use(c, "configure", plan="pin PA5=GPIO_Output\nbuild", seconds=400)
        assert f.last == "run - --seconds 400" and f.plans == ["pin PA5=GPIO_Output\nbuild"]
        await use(c, "decide", choice="Yes", question_id="1a2b", user_words="yes, do it")
        assert f.calls[-1] == ("answer", "Yes", "--question", "1a2b", "--words", "yes, do it", "--seconds", "35")
        await use(c, "decide", choice="Yes", question_id="1a2b")
        assert "--words" not in f.last
        await use(c, "check", ioc_path="a.ioc")
        assert f.last == "check a.ioc"
        await use(c, "check", ioc_path="a.ioc", plan="irq EXTI13")
        assert f.last == "check a.ioc -" and f.plans[-1] == "irq EXTI13"
        await use(c, "project", action="open", ioc_path="a.ioc")
        assert f.last == "open a.ioc --seconds 35"
        await use(c, "session", action="doctor")
        assert f.last == "doctor"
        await use(c, "observe", words="baud rate", tables=True)
        assert f.calls[-1] == ("look", "baud rate", "--tables")
        await use(c, "press", target="12", how="right")
        assert f.last == "click 12 --right --seconds 35"
        for args, sent in [({"kind": "type", "text": "a b"}, ("type", "a b")), ({"kind": "scroll", "text": "4", "ticks": -2}, ("scroll", "4", "-2")),
                           ({"kind": "drag", "x": 1, "y": 2, "x2": 3, "y2": 4}, ("drag", "1", "2", "3", "4"))]:
            await use(c, "raw_input", **args)
            assert f.calls[-1] == (*sent, "--seconds", "35")
        assert (await use(c, "project", action="read_ioc", section="mcu"))[0]


async def test_the_time_that_the_user_takes_for_a_form_counts_too(fake, monkeypatch):
    f, clock = fake(run=QUESTION), iter([0.0, 20.0])
    monkeypatch.setattr(srv, "time", SimpleNamespace(monotonic=lambda: next(clock)))

    async def form(_ctx, _params):
        return ElicitResult(action="accept", content={"choice": "change them first"})

    async with Client(srv.create_server(), mode="legacy", elicitation_callback=form) as c:
        await use(c, "configure", plan="build")
    assert f.last.startswith("answer change them first") and f.last.endswith("--seconds 15")


async def test_a_picture_only_when_wanted_and_allowed(fake):
    fake()
    async with Client(srv.create_server()) as c:
        assert len((await use(c, "observe"))[1]) == 1
        assert base64.b64decode((await use(c, "observe", image=True))[1][1].data) == PNG
    async with Client(srv.create_server(images=False)) as c:
        assert len((await use(c, "observe", image=True))[1]) == 1


async def test_errors_reach_the_ai(fake):
    fake(run={"status": "error", "error": "CubeMX is not running. stm32mx run starts it."})
    async with Client(srv.create_server()) as c:
        for tool, args, say in [("configure", {"plan": "x"}, "configure(plan=...) starts it"), ("raw_input", {"kind": "keys"}, "needs text"), ("project", {"action": "open"}, "Which file")]:
            res = await c.call_tool(tool, args)
            assert res.is_error and say in res.content[0].text


async def test_without_forms_the_ai_gets_the_question(fake):
    f = fake(run=QUESTION)
    async with Client(srv.create_server()) as c:
        got, _ = await use(c, "configure", plan="build")
    assert got["choices"] == QUESTION["choices"] and 'decide(choice=..., question_id="1a2b", user_words=' in got["next"] and "stm32mx" not in got["next"]
    assert f.calls[-1][0] == "run"


@pytest.mark.parametrize(("reply", "sent"), [
    (ElicitResult(action="accept", content={"choice": "proceed as configured", "notes": "LDO board"}), "answer proceed as configured --question 1a2b --words LDO board --seconds 35"),
    (ElicitResult(action="accept", content={"choice": "proceed as configured"}), "answer proceed as configured --question 1a2b --words proceed as configured --seconds 35"),
    (ElicitResult(action="accept", content={"choice": "something else"}), None),
    (ElicitResult(action="decline"), None),
])
async def test_a_form_answers_only_when_the_user_chose(fake, reply, sent):
    f, seen = fake(run=QUESTION), []

    async def form(_ctx, params):
        seen.append((params.message, params.requested_schema["properties"]["choice"]["enum"]))
        return reply

    async with Client(srv.create_server(), mode="legacy", elicitation_callback=form) as c:
        got, _ = await use(c, "configure", plan="build")
    assert "Which supply?" in seen[0][0] and "PWR is at its default" in seen[0][0] and seen[0][1] == QUESTION["choices"]
    assert got["status"] == ("ok" if sent else "needs_user_decision") and (f.last == sent if sent else f.calls[-1][0] == "run")


# ---- the real program ----


async def test_the_real_program_checks_a_project_and_reads_every_line_of_the_guide():
    data = await engine.call("check", str(IOC))
    assert data["chip"].startswith("STM32U575") and data["rates"], data
    plan = srv.PLAN.split("```")[1].strip()
    data = await engine.call("check", str(IOC), "-", stdin=plan)
    assert "error" not in data and data["status"] == "differs" and data["compared"] >= 30, data


async def test_a_plan_with_a_mistake_is_refused_before_anything_is_clicked():
    data = await engine.call("check", str(IOC), "-", stdin="pni PA5=GPIO_Output")
    assert data["status"] == "error" and "pni" in data["error"]


def test_a_damaged_download_is_never_used(monkeypatch, tmp_path):
    monkeypatch.delenv("STM32MX_ENGINE", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(engine.urllib.request, "urlopen", lambda *_, **__: open(IOC, "rb"))
    with pytest.raises(RuntimeError, match="damaged"):
        engine.program()
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


def test_every_hint_of_stm32mx_becomes_a_tool():
    for theirs in ["stm32mx run continue", "stm32mx run build", "stm32mx run starts it.", "stm32mx look", "stm32mx status", "(stm32mx open)", "stm32mx check a.ioc", 'then add --words "<what they wrote>".',
                   'Run stm32mx look "Mode" and click its number.', QUESTION["next"]]:
        ours = engine.in_our_words({"next": [theirs]})["next"][0]
        assert "stm32mx" not in ours and "--words" not in ours, ours


def test_engine_hash_is_verified_on_every_call(monkeypatch, tmp_path):
    monkeypatch.delenv("STM32MX_ENGINE", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    here = sys.platform if sys.platform == "win32" else f"{sys.platform} {engine.platform.machine()}"
    name, _ = engine.FILES[here]
    payload = b"fake-stm32mx-binary"
    want = engine.hashlib.sha256(payload).hexdigest()
    monkeypatch.setitem(engine.FILES, here, (name, want))
    exe = tmp_path / "stm32cubemx_mcp" / "bin" / f"{engine.VERSION}-{name}"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(payload)
    hashes = []
    real_sha = engine.hashlib.sha256

    def counting_sha(data):
        hashes.append(len(data))
        return real_sha(data)

    monkeypatch.setattr(engine.hashlib, "sha256", counting_sha)
    assert engine.program() == str(exe)
    assert engine.program() == str(exe)
    assert len(hashes) == 2
    # Tampering with the file is immediately rejected
    exe.write_bytes(payload + b"!")
    monkeypatch.setattr(engine.urllib.request, "urlopen", lambda *_, **__: (_ for _ in ()).throw(OSError("offline")))
    with pytest.raises(RuntimeError, match="could not be downloaded"):
        engine.program()
    assert len(hashes) == 3


def test_stm32mx_exe_sets_stm32mx_home_like_0_2_3(monkeypatch, tmp_path):
    from stm32cubemx_mcp import cli

    home_dir = str(tmp_path / "preferred_mx")
    exe_dir = tmp_path / "other_mx"
    exe_path = str(exe_dir / "STM32CubeMX.exe")
    monkeypatch.setenv("STM32MX_HOME", home_dir)
    monkeypatch.setenv("STM32MX_EXE", exe_path)
    monkeypatch.setattr(cli.anyio, "run", lambda *_, **__: None)
    args = SimpleNamespace(cubemx_dir=None, log_level="ERROR", text_only=True, vision_mode="off", transport="stdio", host="127.0.0.1", port=8765, path="/mcp")
    assert cli._run_server(args) == 0
    assert os.environ["STM32MX_HOME"] == str(exe_dir)
    # Explicit --cubemx-dir still overrides STM32MX_EXE
    cli_dir = tmp_path / "cli_mx"
    args_dir = SimpleNamespace(cubemx_dir=cli_dir, log_level="ERROR", text_only=True, vision_mode="off", transport="stdio", host="127.0.0.1", port=8765, path="/mcp")
    assert cli._run_server(args_dir) == 0
    assert os.environ["STM32MX_HOME"] == str(cli_dir)


# ---- the command ----


@pytest.mark.parametrize("client", SUPPORTED_CLIENTS)
@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("text_only", [False, True])
def test_the_entry_for_every_app_is_valid(client, transport, text_only, capsys):
    assert main(["config", "--client", client, "--transport", transport, *(["--text-only"] if text_only else [])]) == 0
    out = capsys.readouterr().out
    data = tomllib.loads(out) if CLIENT_CONFIG_METADATA[client]["format"] == "toml" else json.loads(out)
    assert "stm32cubemx" in str(data) and (("--text-only" in str(data)) == (text_only and transport == "stdio"))
    assert f"`{client}`" in generate_client_config(client="all")


def test_doctor_and_an_entry_of_version_0_1_still_work():
    run = [sys.executable, "-m", "stm32cubemx_mcp.cli"]
    done = subprocess.run([*run, "doctor", "--json"], capture_output=True, encoding="utf-8", timeout=60, check=False)
    report = json.loads(done.stdout)
    assert done.returncode == (report["status"] != "ok") and report["stm32mx"] == engine.VERSION
    old = [*run, "--text-only", "--overlay", "som", "--coord-space", "image", "--vision-mode", "off"]
    done = subprocess.run(old, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=60, check=False, env={**os.environ, "STM32MX_JAB_ENABLED": "true"})
    assert done.returncode == 0 and "Starting" in done.stderr, done.stderr
