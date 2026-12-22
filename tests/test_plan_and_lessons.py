"""Plan runner, practice mode and lessons: the parts that work without CubeMX on screen."""

from __future__ import annotations

import json
import re
import time

import pytest
from PIL import Image

from stm32cubemx_mcp import lessons, rules, server
from stm32cubemx_mcp.controller import CubeMXController
from stm32cubemx_mcp.decisions import DecisionGate, in_practice_folder, must_ask_user
from stm32cubemx_mcp.models import Rect, UIElement
from stm32cubemx_mcp.plan import Busy, Hands, Interrupted, NeedsDecision, PlanError, PlanRunner, best, context_of, ioc_lines, new_run, not_in_file, parse_plan, pll_dividers, same_value


SHIPPED_RULES = rules._SHIPPED


@pytest.fixture(autouse=True)
def _own_folder(tmp_path, monkeypatch) -> None:
    """What the tests teach the tool must not reach the rules of this computer."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(rules, "_SHIPPED", tmp_path / "none.json")


def test_plan_is_put_in_the_order_that_avoids_rework() -> None:
    steps = parse_plan(
        "save C:/practice/a b/a b.ioc\nclock hse=8; hclk=180\nUSART2: Mode=Asynchronous; Baud Rate=57600\n"
        "# a remark\nirq USART2 global interrupt; priority=5\npin PA5=GPIO_Output; label=LED\nRCC: HSE=Crystal\ngenerate\nnew STM32F446RET6"
    )
    assert [s["kind"] for s in steps] == ["new", "set", "pin", "set", "irq", "clock", "save", "generate"]
    assert steps[1]["target"] == "RCC"
    assert steps[2] == {"kind": "pin", "line": "pin PA5=GPIO_Output; label=LED", "target": "PA5=GPIO_Output", "opts": [("label", "LED")], "rank": 2}
    assert steps[5]["opts"] == [("hse", "8"), ("hclk", "180")]
    assert steps[6]["target"] == "C:/practice/a b/a b.ioc"
    with pytest.raises(PlanError, match="not understood"):
        parse_plan("please configure the uart")


def test_values_and_names_are_matched_without_guessing() -> None:
    assert same_value("57600 Bits/s", "57600") and same_value("47.5 Cycles", "47.5")
    assert not same_value("115200 Bits/s", "11520") and not same_value("n/a", "0")
    assert best(["Disable", "Asynchronous", "Synchronous Master"], "asynchronous") == 1
    assert best(["/ 1", "/ 2", "/ 16"], "/ 1") == 0
    with pytest.raises(PlanError, match="On offer"):
        best(["Input Capture direct mode", "Input Capture indirect mode"], "Input Capture")
    names = ["Cortex-M33 secure", "Cortex-M33 non secure"]
    assert context_of(names, "secure") == names[0] and context_of(names, "M33NS") == context_of(names, "non_secure") == names[1]


def test_pll_dividers_hit_the_frequency_inside_the_limits() -> None:
    for src, sys_mhz, family, out in ((25, 400, "STM32H743ZITx", "P"), (8, 480, "STM32H743ZITx", "P"), (4, 160, "STM32U575ZITxQ", "R"), (4, 48, "STM32U575ZITxQ", "R")):
        d = pll_dividers(src, sys_mhz, family, out)
        assert d and src / d["M"] * d["N"] / d[out] == pytest.approx(sys_mhz)
        assert d[out] == 1 or d[out] % 2 == 0  # CubeMX offers no odd divider here
    assert pll_dividers(8, 479.123, "STM32H743ZITx", "P") is None
    assert pll_dividers(25, 550, "STM32H723ZGTx", "P")["P"] == 1 and pll_dividers(25, 550, "STM32H743ZITx", "P") is None


class _Answers:
    """A runner whose clicks do nothing, to see what a save does with a file that says otherwise."""

    def __init__(self, tmp_path, seen: str, now: str, ioc: str) -> None:
        path = tmp_path / "practice.ioc"
        path.write_text(ioc, encoding="utf-8")
        ctl = type("C", (), {"win32": None, "_plan_seen": parse_plan(seen), "_plan_failed": [], "_plan_all": [], "_plan_reopened": False, "_plan_learned": [], "_plan_run": new_run()})()
        self.run = PlanRunner(ctl)
        self.run.steps = parse_plan(now)
        self.redone: list[str] = []
        self.run.save = lambda target: "applied"
        for kind in ("pin", "irq", "clock"):
            setattr(self.run, f"op_{kind}", lambda s: self.redone.append(s["line"]))
        self.run.op_save({"kind": "save", "target": str(path), "opts": [], "line": "save"})
        self.status = [(r["status"], r["step"]) for r in self.run.receipts]


def test_a_save_never_undoes_what_was_changed_after_an_earlier_call(tmp_path) -> None:
    ioc = "RCC.HCLKFreq_Value=260000000\nPA5.Signal=GPIO_Output\n"
    old = _Answers(tmp_path, "clock hclk=130", "pin PA5=GPIO_Output", ioc)
    assert old.redone == [] and ("differs", "clock hclk=130 (HCLK is 260 MHz in the saved file)") in old.status
    assert _Answers(tmp_path, "clock hclk=130", "clock hclk=260", ioc).status == [("applied", old.status[0][1])]
    lost = _Answers(tmp_path, "", "pin PA6=GPIO_Output", ioc)  # a click of this call that got lost: once more
    assert lost.redone == ["pin PA6=GPIO_Output"] and lost.status[-1] == ("not_applied", "pin PA6=GPIO_Output")


def test_a_pin_line_may_be_written_the_way_the_answers_word_it() -> None:
    assert parse_plan("pin PB12: edge=both; pull=up")[0]["opts"] == [("edge", "both"), ("pull", "up")]
    assert parse_plan("pin PB12=GPIO_EXTI12: label=KEY")[0]["target"] == "PB12=GPIO_EXTI12"
    assert parse_plan("pin PB12=GPIO_Output; label=A:B")[0]["opts"] == [("label", "A:B")]


def test_pink_is_the_error_colour_only() -> None:
    img = Image.new("RGB", (40, 20), (57, 169, 220))
    assert not PlanRunner.pink(img, (0, 0, 40, 20))
    img.paste((255, 204, 0), (0, 0, 8, 8))  # the yellow warning sign is not an error
    assert not PlanRunner.pink(img, (0, 0, 40, 20))
    img.paste((230, 0, 126), (20, 5, 24, 9))
    assert PlanRunner.pink(img, (0, 0, 40, 20))


def test_saved_file_lines_cover_what_the_plan_touched() -> None:
    props = {
        "PA5.Signal": "GPIO_Output", "PA5.Locked": "true", "PA50.Signal": "x", "USART2.BaudRate": "57600", "USART2.IPParameters": "BaudRate",
        "USART3.BaudRate": "9600", "NVIC.USART2_IRQn": "true\\:5\\:0", "NVIC.HardFault_IRQn": "true", "RCC.HCLKFreq_Value": "180000000", "Dma.USART2_RX.0.Mode": "DMA_CIRCULAR",
    }
    got = ioc_lines(props, parse_plan("pin PA5=GPIO_Output\nUSART2: Baud Rate=57600\ndma USART2_RX"))
    assert got == ["PA5.Signal=GPIO_Output", "USART2.BaudRate=57600", "NVIC.USART2_IRQn=true\\:5\\:0", "RCC.HCLKFreq_Value=180000000", "Dma.USART2_RX.0.Mode=DMA_CIRCULAR"]


def test_practice_mode_is_off_and_stays_in_the_practice_folder(tmp_path) -> None:
    inside, outside = str(tmp_path / "practice" / "a" / "a.ioc"), str(tmp_path / "work" / "practice.ioc")
    assert in_practice_folder(inside) and not in_practice_folder(outside) and not in_practice_folder("")
    gate = DecisionGate()
    ask = ("Memory Protection Unit for Cortex-M7", "apply now such default configuration ?", ["Yes", "No"])
    assert gate.practice_answer(*ask, inside) == ""  # off by default
    gate.practice = True
    assert gate.practice_answer(*ask, inside) == "No"
    assert gate.practice_answer(*ask, outside) == ""
    assert gate.practice_answer("Question", "Some new dialog", ["Yes", "No"], inside) == ""
    for text in ("Download firmware package now?", "Accept the licence", "Sign in to your ST account", "Migrate the project"):
        assert must_ask_user(text) and gate.practice_answer("Clock Wizard", text, ["Yes", "OK", "Cancel"], inside) == ""


def test_practice_choices_are_never_logged_as_the_user(tmp_path) -> None:
    folder = tmp_path / "practice" / "a"
    folder.mkdir(parents=True)
    gate = DecisionGate()
    gate.practice = True
    gate.set_project_ioc(str(folder / "a.ioc"))
    gate.record_practice("Memory Protection Unit", "No")
    saved = (folder / ".stm32cubemx_decisions.json").read_text(encoding="utf-8")
    assert "ai_practice" in saved and "relayed" not in saved

    ctl = CubeMXController.__new__(CubeMXController)
    ctl.decision_gate, ctl._plan_rest, ctl._active_ioc_path = gate, None, str(folder / "a.ioc")
    pending = type("P", (), {"subject": "Clock Wizard", "evidence": ""})()
    assert ctl._is_practice_choice(pending)
    pending.evidence = "Download the firmware package?"
    assert not ctl._is_practice_choice(pending)  # that one is really the user's
    pending.evidence, ctl._active_ioc_path = "", str(tmp_path / "mine" / "a.ioc")
    assert not ctl._is_practice_choice(pending)


def test_shipped_lessons_are_complete_and_found_when_they_matter() -> None:
    rows = json.loads(lessons._SHIPPED.read_text(encoding="utf-8"))
    assert len(rows) == len(lessons._read(lessons._SHIPPED, 0)) >= 15
    for r in rows:
        assert r["cubemx"] and r["evidence"] and re.compile(r["when"]) and re.compile(r["family"])
    pink = "check values: CubeMX marks a value as wrong (pink cross): LPUART1: Baud Rate = 9600 Bits/s."
    assert "ClockPrescaler" in lessons.match(pink, "STM32U575ZITxQ")[0]["fix"]
    assert not any("ClockPrescaler" in r["fix"] for r in lessons.match(pink, "STM32F446RETx"))


def test_a_trap_is_shown_with_the_answer_once() -> None:
    server._shown_traps.clear()
    data = {"status": "not_applied", "project": "STM32CubeMX x.ioc: STM32U575ZITxQ", "steps": ["applied: RTC: WakeUp=on"],
            "not_done": [{"step": "PWR: Power Regulator=SMPS", "why": "PWR has no setting 'Power Regulator'."}]}
    first = json.loads(server._format_tool_response(data, None)[0].text)
    assert any("Power saving mode" in t for t in first["known_traps"]) and not any("LSI" in t for t in first["known_traps"])
    assert "known_traps" not in json.loads(server._format_tool_response(data, None)[0].text)


def test_a_new_lesson_needs_a_seen_trap_and_a_proof(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    props = {"SPI9.Mode": "MASTER", "Mcu.Family": "STM32F4", "MxCube.Version": "6.18.0"}
    new = {"when": "SPI9.*greyed", "trap": "SPI9 is greyed out", "fix": "free PZ1 first", "proof": "SPI9.Mode=MASTER"}
    with pytest.raises(ValueError, match="nothing that failed"):
        lessons.learn(new, [], props)
    failed = ["SPI9: Mode=Master: 'Mode' is greyed out"]
    with pytest.raises(ValueError, match="saved .ioc has"):
        lessons.learn({**new, "proof": "SPI9.Mode=SLAVE"}, failed, props)
    with pytest.raises(ValueError, match="missing: proof"):
        lessons.learn({**new, "proof": ""}, failed, props)
    assert not lessons.learned_path().exists()
    row = lessons.learn(new, failed, props)
    assert row["family"] == "STM32F4" and row["cubemx"] == "6.18.0"
    assert lessons.match("SPI9: Mode: it is greyed out", "STM32F407VGTx", limit=99)[-1]["fix"] == "free PZ1 first"
    with pytest.raises(ValueError, match="already known"):
        lessons.learn(new, failed, props)
    lessons.learned_path().write_text("{broken", encoding="utf-8")
    assert len(lessons.load()) >= 15  # a damaged file is ignored


def test_single_settings_become_plan_lines() -> None:
    as_plan = CubeMXController._as_plan
    text = as_plan("", "USART3", "M33NS", "Mode=Asynchronous", "Baud Rate=57600", "USART3 global interrupt=true", "PE2:GPIO_Output:M33S:RELAY; PA5:GPIO_Output", "160")
    assert text.splitlines() == [
        "pin PE2=GPIO_Output; context=M33S; label=RELAY", "pin PA5=GPIO_Output",
        "USART3: context=M33NS; Mode=Asynchronous; Baud Rate=57600", "irq USART3 global interrupt=true", "clock hclk=160",
    ]
    assert len(parse_plan(text)) == 5
    with pytest.raises(ValueError, match="needs a plan"):
        as_plan("", "", "", "", "", "", "", "")
    with pytest.raises(ValueError, match="need a peripheral"):
        as_plan("", "", "", "Mode=Asynchronous", "", "", "", "")


def test_the_saved_file_has_the_last_word() -> None:
    props = {
        "PA5.Signal": "GPIO_Output", "PA5.GPIO_Label": "LED", "PC14-OSC32_IN.Signal": "RCC_OSC32_IN", "NVIC.EXTI15_10_IRQn": "true:0:0:false",
        "NVIC1.EXTI13_IRQn": "true:0:0", "NVIC.USART2_IRQn": "true:5:0", "NVIC.OTG_FS_IRQn": "true:0:0", "NVIC.TIM2_IRQn": "false:0:0",
        "Dma.USART2_RX.0.Mode": "DMA_CIRCULAR", "FREERTOS.Tasks01": "defaultTask,24;commTask,40,512", "RCC.HCLKFreq_Value": "180000000",
    }
    for good in ("pin PA5=GPIO_Output; label=LED", "pin PC14=RCC_OSC32_IN", "irq EXTI13", "irq EXTI12", "irq USART2 global interrupt; priority=5",
                 "irq USB On The Go FS global interrupt", "irq TIM2 global interrupt=off", "dma USART2_RX; Mode=Circular", "task commTask", "clock hclk=180 MHz", "USART2: Baud Rate=1"):
        assert not_in_file(props, parse_plan(good)[0]) == "", good
    for bad in ("pin PA5=GPIO_Input", "pin PA5=GPIO_Output; label=LED2", "pin PA50=GPIO_Output", "pin PA6=SPI1_MISO", "irq EXTI3", "irq TIM2 global interrupt",
                "irq USART2 global interrupt; priority=4", "dma USART2_TX", "queue rxQueue", "clock sysclk=180; hclk=168"):
        assert not_in_file(props, parse_plan(bad)[0]), bad


class _Program(PlanRunner):
    """A stand-in for CubeMX: one setting only works after a DMA request exists, one name is unclear, one click gets lost."""

    def __init__(self, ioc) -> None:
        self.ioc, self.dma, self.lost, self.tries = ioc, False, True, []
        gate = type("G", (), {"practice": False})()
        super().__init__(type("C", (), {
            "win32": type("W", (), {"focus_window": lambda *_: None})(), "decision_gate": gate, "_ensure_swing_observer": lambda *_: True, "_plan_rest": None,
            "_plan_pages": [], "_plan_seen": [], "_plan_failed": [], "_plan_learned": [], "_plan_run": new_run(), "_plan_untitled": "", "_plan_all": [], "_plan_reopened": False,
        })())

    win = property(lambda self: type("V", (), {"title": "STM32CubeMX x.ioc: STM32F429ZITx", "hwnd": 1})())
    dialogs = lambda self: []  # noqa: E731
    els = lambda self, *_, **__: []  # noqa: E731
    settle = lambda self, pause=0.0: None  # noqa: E731
    wait = lambda self, test, *_: test()  # noqa: E731
    open_page = lambda self, ip: None  # noqa: E731
    trustzone_on = lambda self: False  # noqa: E731
    check_errors = lambda self, pages: "ok"  # noqa: E731
    save = lambda self, target: "applied"  # noqa: E731

    def op_dma(self, step) -> None:
        self.do("dma ADC1", lambda: setattr(self, "dma", True) or "applied", step)

    def one_setting(self, key, val) -> str:
        self.tries.append(key)
        if key == "Continuous Requests" and not self.dma:
            raise PlanError("'Continuous Requests' shows 'Disabled' after entering 'Enabled'; CubeMX did not take the value.")
        if key == "Ratio":
            raise PlanError("'Ratio' fits several rows: ['A Ratio', 'B Ratio']. Write 'Section > Ratio'; sections: ['A', 'B']")
        if key == "Mode" and self.lost:
            self.lost = False
            raise PlanError("No list opened for 'Mode'; it may be greyed out.")
        return "applied"

    def go(self, *plans):
        for text in plans:
            self.receipts = []
            assert self.run(text + f"\nsave {self.ioc}")
        return [(r["status"], r["step"]) for r in self.receipts if not r["step"].startswith(("save", "check"))]


def test_each_run_makes_the_next_one_better(tmp_path) -> None:
    ioc = tmp_path / "practice.ioc"
    ioc.write_text("Mcu.Family=STM32F4\nMcu.CPN=STM32F429ZIT6\nMxCube.Version=6.18.0\nDma.ADC1.0.Mode=DMA_NORMAL\n", encoding="utf-8")
    plan = "ADC1: Mode=x; Continuous Requests=Enabled; Ratio=3\ndma ADC1"

    first = _Program(ioc).go(plan)
    assert ("applied", "ADC1: Mode=x (second try)") in first  # a lost click: tried again at once, nothing to learn
    assert ("applied", "ADC1: Continuous Requests=Enabled (second try, at the end)") in first
    assert ("not_applied", "ADC1: Ratio=3") in first  # which of the two is meant is for the AI to say
    assert [rules.say(r) for r in rules.load()] == ["STM32F4 ADC: set 'Continuous Requests' after the rest of the plan"]

    fixed = _Program(ioc)
    fixed.go(plan, "ADC1: B > Ratio=3")
    assert any(r.get("as_key") == "B > Ratio" for r in rules.load())

    last = _Program(ioc)
    last.lost = False
    done = last.go(plan.replace("ADC1", "ADC2").replace("dma ADC2", "dma ADC1"))
    assert all(status == "applied" for status, _ in done) and len(last.tries) == 3  # everything right at the first try
    assert [len(r["failed"]) for r in rules.runs()] == [3, 2, 0, 0]
    assert _Program(ioc).go("ADC1: Mode=y") and "set 'Continuous Requests'" in rules.as_text()


def test_a_rule_that_does_not_hold_is_dropped_and_never_comes_back(tmp_path) -> None:
    props = {"Mcu.Family": "STM32F4", "MxCube.Version": "6.18.0"}
    wrong = {"do": "write", "ip": "ADC", "key": "Mode", "as_key": "Ratio"}
    assert rules.keep([wrong], props) and not rules.keep([wrong], props)
    ioc = tmp_path / "practice.ioc"
    ioc.write_text("Mcu.Family=STM32F4\n", encoding="utf-8")
    run = _Program(ioc)
    run.lost = False
    assert run.go("ADC1: Mode=x") == [("applied", "ADC1: Mode=x")]
    assert rules.load() == [] and not rules.keep([wrong], props)


def test_only_a_real_correction_becomes_a_rule() -> None:
    def rule(old: str, why: str, new: str):
        failed = {"redo": parse_plan(old)[0], "why": why}
        step = parse_plan(new)[0]
        return rules.reworded(failed, step["target"], *step["opts"][0])

    several = "'Prescaler' fits several rows: [...]"
    assert rule("TIM4: Prescaler=0", several, "TIM4: Counter Settings > Prescaler=0")["as_key"] == "Counter Settings > Prescaler"
    assert rule("TIM4: Prescaler=0", several, "TIM4: Counter Settings > Prescaler=7") is None  # the AI changed its mind
    assert rule("TIM4: Prescaler=0", several, "TIM4: Counter Period=0") is None
    assert rule("TIM4: Prescaler=0", several, "TIM3: Counter Settings > Prescaler=0") is None
    assert rule("ADC1: Edge=rising", "'rising' is not one clear choice. On offer: [...]", "ADC1: Edge=Trigger on rising edge")["as_value"] == "Trigger on rising edge"
    assert rule("ADC1: Edge=rising", "it is greyed out", "ADC1: Edge=Trigger on rising edge") is None
    a = {"do": "write", "ip": "TIM", "key": "Ratio", "as_key": "A > Ratio"}
    props = {"Mcu.Family": "STM32F4"}
    rules.keep([a], props)
    rules.keep([{**a, "as_key": "B > Ratio"}], props)
    assert rules.load() == []  # two meanings were seen, so it stays a question


def test_names_as_cubemx_writes_them_are_understood() -> None:
    for written, pin in (("PH0/OSC_IN=RCC_OSC_IN", "PH0=RCC_OSC_IN"), ("PC14-OSC32_IN=RCC_OSC32_IN", "PC14=RCC_OSC32_IN"), ("PA13(JTMS/SWDIO)=SYS_JTMS-SWDIO", "PA13=SYS_JTMS-SWDIO"), ("PA5 = GPIO_Output", "PA5= GPIO_Output"), ("PA4", "PA4")):
        assert parse_plan(f"pin {written}")[0]["target"] == pin
    run = PlanRunner(type("C", (), {"win32": None})())
    cell = lambda name, value="", edit=True: {"name": name, "text": name, "value": value, "role": "cell", "editable": edit, "checked_state": ""}  # noqa: E731
    run.table_rows = lambda header="": [[cell("Counter Settings"), cell("", edit=False)], [cell("Prescaler (PSC - 16 bits value)"), cell("0")], [cell("Prescaler Division Ratio"), cell("No division")]]
    assert run.param("Prescaler")[0] == "Prescaler (PSC - 16 bits value)"


def test_the_tool_waits_for_the_user_and_does_the_step_again(tmp_path) -> None:
    class Shared(Hands):
        spot, tick, front = (10, 10), 0, True
        pointer = lambda self: self.spot  # noqa: E731
        last_input = lambda self: self.tick  # noqa: E731
        in_front = lambda self: self.front  # noqa: E731

    done: list[str] = []
    win32 = type("W", (), {"click": lambda self, *a: done.append("click"), "focus_window": lambda self, h: done.append("focus")})()
    hands = Shared(win32, idle=0.05, patience=0.3)
    hands.main = type("V", (), {"hwnd": 1, "pid": 1})()
    hands.click(1, 1)
    hands.click(1, 1)
    assert done == ["click", "click"]
    hands.front = False  # a window that came up by itself is only put back
    hands.click(1, 1)
    assert done[2:] == ["focus", "click"]
    hands.front, hands.spot, hands.tick = True, (300, 10), 5000  # the user took the mouse
    with pytest.raises(Interrupted):
        hands.click(1, 1)
    assert done[4:] == ["focus"]
    hands.click(1, 1)
    hands.spot, type(hands).tick = (900, 10), property(lambda self: time.perf_counter_ns() // 1000 + 10**9)
    del hands.__dict__["tick"]
    with pytest.raises(Busy):  # still busy after the longest wait: the plan stops and says so
        hands.click(1, 1)

    ioc = tmp_path / "practice.ioc"
    ioc.write_text("Mcu.Family=STM32F4\n", encoding="utf-8")
    run, calls = _Program(ioc), []

    def setting(key, val):
        calls.append(key)
        if len(calls) < 3:
            raise Interrupted("in use")
        return "applied"

    run.one_setting = setting
    assert run.go("SPI1: Mode=x") == [("applied", "SPI1: Mode=x")]
    assert len(calls) == 3 and rules.runs()[-1]["failed"] == []  # the user in the way is not a mistake to learn from


def test_build_brings_what_it_needs_and_is_only_good_without_a_warning(tmp_path, monkeypatch) -> None:
    assert [s["line"] for s in parse_plan("save C:/a/a.ioc\nbuild")] == ["toolchain CMake", "save C:/a/a.ioc", "generate", "build"]
    assert [s["line"] for s in parse_plan("generate\nbuild\ntoolchain Makefile")] == ["toolchain Makefile", "generate", "build"]
    run = PlanRunner(type("C", (), {"win32": None, "_plan_run": new_run(), "_plan_failed": []})())
    run.project_path = lambda: str(tmp_path / "a.ioc")
    answer = {"ok": False, "errors": 0, "warnings": 1, "found": [{"kind": "warning", "where": "Core/Src/main.c:9", "what": "unused variable 'x'"}], "elf": "a.elf"}
    monkeypatch.setattr("stm32cubemx_mcp.build.compile_project", lambda folder: answer)
    run.op_build({"kind": "build"})
    assert run.receipts[-1]["status"] == "not_applied" and "0 errors, 1 warnings: warning Core/Src/main.c:9 unused variable" in run.receipts[-1]["message"]
    answer.update(ok=True, warnings=0, found=[])
    run.op_build({"kind": "build"})
    assert run.receipts[-1]["status"] == "applied"


def test_a_pane_that_is_too_narrow_is_made_wide_once() -> None:
    """A new F429 project opened with a 315 px pane: labels could not be typed and the interrupt priorities were cut off."""
    run, drags = _Program(None), []
    head = lambda name, y: UIElement(ref="e1", source="jab", role="label", name=name, screen_rect=Rect(314, y, run.wide, 18))  # noqa: E731
    run.wide = 315
    run.els = lambda *_, **__: [head("Mode", 203), head("Configuration", 639)]
    run._win = type("V", (), {"rect": Rect(-8, -8, 1936, 1096)})()

    def drag(x1, y1, x2, y2):
        drags.append((x1, y1, x2, y2))
        run.wide = x2 - 314

    run.w = type("W", (), {"drag": staticmethod(drag)})()
    assert run.panes()[1].width == 640 and drags == [(633, 599, 954, 599)]
    run.wide = 315  # it did not stay wide: no second drag, or the tool would do nothing else
    assert run.panes()[1].width == 315 and len(drags) == 1


def test_shipped_rules_put_a_high_baud_rate_after_the_clock(monkeypatch) -> None:
    """921600 baud is refused while a new U575 still runs from its 4 MHz start clock."""
    monkeypatch.setattr(rules, "_SHIPPED", SHIPPED_RULES)
    steps = rules.apply(parse_plan("USART1: Mode=Asynchronous; Baud Rate=921600\nclock hclk=160\nsave C:/practice/a/a.ioc\nbuild"), "STM32U575ZIT6Q")
    assert [(s["kind"], [k for k, _ in s["opts"]]) for s in steps[:3]] == [("set", ["Mode"]), ("clock", ["hclk"]), ("set", ["Baud Rate"])]
    assert [s["kind"] for s in steps[3:]] == ["toolchain", "save", "generate", "build"]


def test_no_code_is_generated_from_wrong_values(tmp_path) -> None:
    """CubeMX offers to generate anyway; that is never the answer, and the AI hears which part is wrong."""
    run, said = _Program(tmp_path / "x.ioc"), []
    run.guard = lambda answers=None, *_: said.append(answers)
    run.c.decision_gate.cancel_pending = lambda reason: said.append(reason)
    run.c._project_generate = lambda **_: ({"status": "needs_user_decision", "evidence": "These peripherals still have some not configured or wrong \n    parameter values:<br>[Clock, RCC] Do you still want to generate code ?"}, None)
    run.op_generate({"target": "", "opts": []})
    assert run.receipts[-1]["status"] == "not_applied" and "Clock, RCC" in run.receipts[-1]["message"]
    assert "No" in said[1].values()


def test_the_crystal_value_that_cubemx_spoiled_is_repaired(tmp_path) -> None:
    run, did = _Program(tmp_path / "x.ioc"), []
    state = {"lse": "0.03277", "mode": "Crystal/Ceramic Resonator", "HSE": "0.0000080"}
    run.osc_field = lambda osc: UIElement(ref="e1", source="jab", role="text", name=osc, value=state["lse" if osc == "LSE" else "HSE"], states=["enabled"])
    run.mode_controls = lambda key: [UIElement(ref="e2", source="jab", role="combo box", name=key, value=state["mode"])]
    run.one_setting = lambda key, val: did.append(val) or state.update(mode=val)
    run.type_into = lambda e, text: state.update(HSE=text) if e.name == "HSE" else state.update(lse=text) if "BYPASS" in state["mode"] else None
    run.tab = lambda name: True
    assert run.mend_units() and state == {"lse": "32.768", "mode": "Crystal/Ceramic Resonator", "HSE": "8"} and len(did) == 2
    assert not run.mend_units()  # good values are left alone
    state["HSE"] = "0.00002458"  # 24.576 MHz, shown rounded: not guessed
    assert not run.mend_units() and state["HSE"] == "0.00002458"


def test_a_frequency_without_a_source_goes_over_to_the_pll(tmp_path) -> None:
    """'clock hclk=84' on a new F446: the 16 MHz oscillator alone cannot do it."""
    run, state = _Program(tmp_path / "x.ioc"), {"mux": "HSI", "hclk": "16"}
    run.mend_units = lambda: False
    run.hclk_field = lambda: UIElement(ref="e1", source="jab", role="text", name="", value=state["hclk"])
    run.real_hclk = lambda: float(state["hclk"])
    run.set_mux = lambda mux, to: "already_set" if state["mux"] == to else state.update(mux=to) or "applied"
    run.w = type("W", (), {"type_text": lambda _, text: state.update(typed=text)})()
    run.click = lambda *_, **__: None
    run.keys = lambda *k: state.update(hclk="84") if k == ("enter",) and state["mux"] == "PLLCLK" and state["typed"] == "84" else None
    with pytest.raises(PlanError, match="found no way"):
        run.set_hclk("84")  # the plan named the source: it is not changed
    assert state["mux"] == "HSI"
    assert run.set_hclk("84", free=True) == "applied" and state["mux"] == "PLLCLK"


def test_when_cubemx_loses_track_the_project_is_opened_again(tmp_path) -> None:
    """An F429 project was saved with a red clock box and a page that did not open, though the file was right."""
    ioc = tmp_path / "practice.ioc"
    ioc.write_text("Mcu.Family=STM32F4\nMcu.CPN=STM32F429ZIT6\nMxCube.Version=6.18.0\n", encoding="utf-8")
    run, state = _Program(ioc), {"broken": True, "opened": 0}
    run.lost = False

    def one_setting(key, val):
        if state["broken"]:
            raise PlanError("No page called 'ADC1' on this chip (the page shown is 'NVIC').")
        return "applied"

    run.one_setting = one_setting
    run.c._project_load_ioc = lambda path, timeout_sec: (state.update(broken=False, opened=state["opened"] + 1) or {"status": "applied"}, None)
    type(run).win, was = property(lambda self: type("V", (), {"title": "STM32CubeMX practice.ioc: STM32F429ZITx", "hwnd": 1})()), type(run).win
    try:
        assert run.run(f"ADC1: Mode=x\nsave {ioc}") is False  # the answer says: call continue
        assert run.c._plan_rest[0][0]["kind"] == "reopen" and rules.runs() == []
        run.receipts = []
        assert run.run("continue") and state["opened"] == 1
    finally:
        type(run).win = was
    assert [r["status"] for r in run.receipts if r["step"].startswith("ADC1")] == ["applied"]
    assert [f["solved"] for f in rules.runs()[-1]["failed"]] == ["worked after the project was opened again"]
    state["broken"] = True  # a second time in the same plan would never end
    run.receipts = []
    run.c._plan_reopened = True
    assert run.stuck() is False


def test_the_search_box_is_clicked_where_it_is_visible() -> None:
    """In a narrow left pane the box reaches under its neighbour: 34..394 on screen, but only 34..193 can be clicked."""
    from stm32cubemx_mcp.models import Rect

    box = type("E", (), {"screen_rect": Rect(x=34, y=177, width=360, height=22), "value": "", "combo_items": []})()
    seen: dict = {"page": "GPIO", "typed": "", "focus": False}

    class P(PlanRunner):
        def __init__(self) -> None:
            self._last = {}
            self.w = type("W", (), {
                "click": lambda _, x, y, **k: seen.update(focus=34 <= x < 193),
                "type_text": lambda _, t: seen["focus"] and (seen.update(typed=t), setattr(box, "value", t)),
            })()

        tab = lambda self, name: True  # noqa: E731
        page = lambda self: seen["page"]  # noqa: E731
        els = lambda self, *r, **k: [box] if r == ("combo box",) else []  # noqa: E731
        settle = lambda self, pause=0.0: None  # noqa: E731
        wait = lambda self, test, *_: test()  # noqa: E731
        keys = lambda self, *k: k == ("enter",) and seen.update(page=seen["typed"])  # noqa: E731

    P().open_page("TIM4")
    assert seen["page"] == "TIM4"


@pytest.mark.parametrize("practice", [True, False])
def test_the_smps_warning_is_solved_in_practice_and_asked_about_elsewhere(tmp_path, practice) -> None:
    ioc, log = tmp_path / "practice" / "a" / "a.ioc", []
    asks = {"status": "needs_user_decision", "evidence": "WARNINGS: - SMPS must be enabled to reach the best consumption figure."}
    gate = type("G", (), {"practice": practice, "cancel_pending": lambda *_: None, "record_practice": lambda _, what, chosen: log.append(chosen)})()
    runner = PlanRunner.__new__(PlanRunner)
    runner.c = type("C", (), {"decision_gate": gate, "_project_generate": lambda *_, **__: (({"status": "applied"} if "set" in log else asks), None)})()
    runner.w = type("W", (), {})()
    runner.project_path = lambda *_: str(ioc)
    runner.guard = lambda *_: None
    runner.op_set = lambda step: log.append("set") if (step["target"], step["opts"]) == ("PWR", [("Power Regulator", "SMPS")]) else None
    runner.do = lambda name, go, *_: log.append(go())
    if practice:
        runner.op_generate({})
        assert log == ["set", "SMPS", "applied"]
    else:
        with pytest.raises(NeedsDecision):
            runner.op_generate({})
        assert log == []


def test_a_small_cubemx_window_still_gets_a_pane_that_holds_the_interrupt_table() -> None:
    """In a 1330 px window the pane got 541 px; the 630 px interrupt table did not fit and was not read."""
    run = _Program(None)
    run.wide = 518
    run.els = lambda *_, **__: [UIElement(ref="e1", source="jab", role="label", name="Configuration", screen_rect=Rect(1017, 643, run.wide, 18))]
    run._win = type("V", (), {"rect": Rect(593, 0, 1334, 1087)})()
    run.w = type("W", (), {"drag": staticmethod(lambda x1, y1, x2, y2: setattr(run, "wide", x2 - 1017))})()
    assert run.panes()[1].width == 640
