"""Run a whole CubeMX job (new project -> settings -> clock -> save) in one ``configure`` call.

Every step is a real click or keystroke in the visible CubeMX window, located with the read-only
Swing observer and read back afterwards. The plan is plain text, one line per thing::

    new STM32F446RET6
    RCC: High Speed Clock (HSE)=Crystal/Ceramic Resonator
    USART2: Mode=Asynchronous; Baud Rate=57600; Parity=Even
    pin PA5=GPIO_Output; label=LED
    dma USART2_RX; Mode=Circular; Priority=High
    irq USART2 global interrupt; priority=5
    clock HCLK=180; source=PLL; pll=HSE
    save C:/work/demo/demo.ioc

Running the same plan again is safe: a step that already holds is reported ``already_set``.
"""

from __future__ import annotations

import ctypes
import re
import time
from ctypes import wintypes
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from . import build, lessons, rules
from .decisions import in_practice_folder
from .ioc_parser import parse_ioc_file
from .models import UIElement

if TYPE_CHECKING:
    from .controller import CubeMXController

_KINDS = ("practice", "new", "pin", "dma", "irq", "clock", "save", "task", "queue", "toolchain", "generate", "build", "lesson")
#: CubeMX keeps a pin that already carries the signal, so pins go before modes; the clock goes after
#: the peripherals because the clock wizard also has to satisfy theirs (e.g. 48 MHz for USB).
_ORDER = {"practice": -1, "new": 0, "early": 1, "pin": 2, "set": 3, "task": 3.5, "queue": 3.5, "dma": 4, "irq": 5, "clock": 6, "toolchain": 6.5, "save": 7, "generate": 8, "build": 8.5, "lesson": 9}


_STUCK = re.compile(r"No page called|not on screen|red box|pink cross|could not be scrolled|No list opened")  # CubeMX itself may have lost track
_WRONG_VALUES = re.compile(r"not\s+configured\s+or\s+wrong\s+parameter\s+values", re.I)
_HOPELESS = re.compile(r"not one clear|fits several rows|Pages: \[|chip has no pin|has no context|No PLL1 dividers|is not an input of|is a tick box")  # a second try cannot help


def new_run() -> dict[str, Any]:
    return {"steps": 0, "calls": 0, "seconds": 0.0, "failed": []}


class PlanError(Exception):
    """A step could not be done; ``str(exc)`` says why and what was on offer."""


class Interrupted(PlanError):
    """The user moved the mouse or went to another window in the middle of a step: do the step again."""


class Busy(Exception):
    """The user keeps using the computer; the plan waits for 'continue'."""


class Hands:
    """Mouse and keyboard, shared with the user: whoever is there first has them."""

    def __init__(self, win32: Any, idle: float = 2.0, patience: float = 30.0) -> None:
        self._w, self._idle, self._patience = win32, idle, patience
        self._left: tuple[int, int] | None = None  # where our last action left the pointer, and when
        self._at = 0
        self.main: Any = None

    def __getattr__(self, name: str) -> Any:
        got = getattr(self._w, name)
        if name not in ("click", "type_text", "press_keys", "scroll", "drag"):
            return got

        def act(*args: Any, **kw: Any) -> Any:
            self.my_turn()
            try:
                return got(*args, **kw)
            finally:
                self._left, self._at = self.pointer(), self.last_input()

        return act

    # -- what Windows knows (replaced in the tests) --------------------------------------------
    def pointer(self) -> tuple[int, int]:
        at = wintypes.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(at))
        return at.x, at.y

    def last_input(self) -> int:
        """Tick of the last mouse or key event, ours included."""
        info = (ctypes.c_uint * 2)(8, 0)
        ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info))
        return int(info[1])

    def in_front(self) -> bool:
        pid, front = wintypes.DWORD(), ctypes.windll.user32.GetForegroundWindow()
        ctypes.windll.user32.GetWindowThreadProcessId(front, ctypes.byref(pid))
        return not front or not self.main or pid.value == self.main.pid

    def my_turn(self) -> None:
        if self._left is None:
            return
        now, front = self.pointer(), self.in_front()
        moved = abs(now[0] - self._left[0]) + abs(now[1] - self._left[1]) > 4
        if front and not moved:
            return
        if self.last_input() - self._at <= 50:  # not the user: a window of its own accord
            if not front:
                self._w.focus_window(self.main.hwnd)
            return
        if not self.main:
            return
        end, seen, since = time.monotonic() + self._patience, self.last_input(), time.monotonic()
        while time.monotonic() - since < self._idle:
            if time.monotonic() > end:
                raise Busy()
            time.sleep(0.05)
            if self.last_input() != seen:
                seen, since = self.last_input(), time.monotonic()
        self._w.focus_window(self.main.hwnd)
        self._left = None
        raise Interrupted("The mouse or keyboard was in use; the step was started again.")


class NeedsDecision(Exception):
    """CubeMX asked something; ``payload`` is the DecisionGate prompt."""

    def __init__(self, payload: dict[str, Any]) -> None:
        super().__init__(payload.get("question", ""))
        self.payload = payload


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9.+-]+", "", (text or "").lower()).strip(".")


def same_value(shown: str, wanted: str) -> bool:
    """``57600 Bits/s`` is ``57600``; ``47.5 Cycles`` is ``47.5``; ``n/a`` is nothing."""
    if norm(shown) == norm(wanted):
        return True
    num = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*(\S*)\s*", wanted or "")
    got = re.match(r"\s*(-?\d+(?:\.\d+)?)(?![\w.]*\d)", shown or "")
    if not num or not got or float(num[1]) != float(got[1]):
        return False
    return not num[2] or norm(num[2]) in norm(shown)


def best(options: list[str], wanted: str) -> int:
    """Index of the one option meant by ``wanted``; raises with the full list when unclear."""
    w = norm(wanted)
    for test in (
        lambda o: norm(o) == w,
        lambda o: same_value(o, wanted),
        lambda o: norm(o).startswith(w),
        lambda o: w in norm(o),
        lambda o: set(re.findall(r"[a-z]+|\d+", wanted.lower())) <= set(re.findall(r"[a-z]+|\d+", o.lower())),
    ):
        hits = [i for i, o in enumerate(options) if o and test(o)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            break
    raise PlanError(f"{wanted!r} is not one clear choice. On offer: {[o for o in options if o]}")


def parse_plan(text: str) -> list[dict[str, Any]]:
    """Split the plan into steps, in the order that avoids rework."""
    steps: list[dict[str, Any]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line = re.sub(r"(?i)^(pin\s+\w+(?:\s*=\s*[\w-]+)?)\s*:", r"\1;", line)  # 'pin PB12: pull=up', as the answers word it
        word = re.match(r"(\w+)(?:[ \t]+(?!=)(.*))?$", line)
        if word and word[1].lower() in _KINDS:
            kind, rest = word[1].lower(), (word[2] or "").strip()
            parts = [rest] if kind == "save" else [p.strip() for p in rest.split(";") if p.strip()]
            step: dict[str, Any] = {"kind": kind, "line": line, "target": "", "opts": []}
            if kind not in ("clock", "lesson") and parts:
                step["target"] = parts.pop(0)
            if kind == "pin":  # PH0/OSC_IN, PC14-OSC32_IN and PA13(JTMS/SWDIO) are PH0, PC14 and PA13
                step["target"] = re.sub(r"(?i)^(P[A-Z]\d+)[^=]*?\s*(?==|$)", r"\1", step["target"])
            step["opts"] = [_pair(p) for p in parts]
        else:
            head, sep, rest = line.partition(":")
            if not sep or not head.strip():
                raise PlanError(
                    f"Plan line not understood: {line!r}. Use 'PERIPHERAL: name=value; name=value' or a line "
                    f"starting with {', '.join(_KINDS)}."
                )
            step = {
                "kind": "set",
                "line": line,
                "target": head.strip(),
                "opts": [_pair(p.strip()) for p in rest.split(";") if p.strip()],
            }
        rank = "early" if step["kind"] == "set" and step["target"].upper() in ("RCC", "SYS") else step["kind"]
        step["rank"] = _ORDER[rank]
        steps.append(step)
    kinds = {s["kind"] for s in steps}
    if "build" in kinds:  # the compiler on this computer reads CMake projects
        steps += [{"kind": k, "line": f"{k} {t}".strip(), "target": t, "opts": [], "rank": _ORDER[k]} for k, t in (("toolchain", "CMake"), ("generate", "")) if k not in kinds]
    return sorted(steps, key=lambda s: s["rank"])


def _pair(text: str) -> tuple[str, str]:
    key, sep, val = text.partition("=")
    return (key.strip(), val.strip()) if sep else (text.strip(), "on")


ON = {"on", "true", "1", "yes", "check", "checked", "enable", "enabled"}
EDGES = {"falling": "Falling", "rising": "Rising", **dict.fromkeys(("both", "risingfalling", "fallingrising", "risingandfalling", "fallingandrising"), "Rising/Falling")}
OFF = {"off", "false", "0", "no", "uncheck", "unchecked", "disable", "disabled"}


def pll_dividers(src: float, sysclk: float, family: str, out: str) -> dict[str, int] | None:
    """PLL1 M/N/P/Q/R for ``sysclk`` MHz, inside the limits of the family (wide VCO, no fraction)."""
    lo, hi, ref_min, n_max = (128, 544, 4, 512) if family.startswith("STM32U5") else (192, 960, 2, 512)
    # U5 PLL1R and H72x/H73x PLL1P take 1 or even, the other H7 PLL1P only even.
    for div in (*([1] if out == "R" or family.startswith(("STM32H72", "STM32H73")) else []), *range(2, 129, 2)):
        vco = sysclk * div
        if not lo <= vco <= hi:
            continue
        for m in range(1, 17 if family.startswith("STM32U5") else 64):
            ref = src / m
            n = vco / ref
            if ref_min <= ref <= 16 and abs(n - round(n)) < 1e-9 and 4 <= n <= n_max:
                side = next(d for d in range(1, 129) if vco / d <= 100)  # keep the kernel-clock outputs modest
                return {"M": m, "N": round(n), **{x: (side + side % 2 if x == "P" else side) for x in "PQR"}, out: div}
    return None


def context_of(options: list[str], wanted: str) -> str:
    """'secure' / 'non-secure' (TrustZone) or 'M7' / 'M4' (two cores) as CubeMX words it."""
    short = {"secure": "cortexm33secure", "s": "cortexm33secure", "m33s": "cortexm33secure", "m33ns": "cortexm33nonsecure", "nonsecure": "cortexm33nonsecure", "ns": "cortexm33nonsecure"}
    flat = lambda t: re.sub(r"[^a-z0-9]", "", t.lower())  # noqa: E731
    full = short.get(flat(wanted), flat(wanted))
    hit = [o for o in options if flat(o) == full] or [o for o in options if full and flat(o).endswith(full)]
    if len(hit) != 1:
        raise PlanError(f"No context {wanted!r}. On offer: {options}")
    return hit[0]


def _shown(cell: dict[str, Any]) -> str:
    if cell["role"] == "check box":
        return str(cell["checked_state"])
    return str(cell["value"] or cell["name"] or cell["text"])


class PlanRunner:
    def __init__(self, ctl: "CubeMXController") -> None:
        self.c = ctl
        self.w: Any = Hands(ctl.win32)
        self.busy = False
        self.built: dict[str, Any] = {}
        self.receipts: list[dict[str, Any]] = []
        self.choices: list[tuple[str, str]] = []  # dialogs answered by practice mode
        self.target = ""
        self.steps: list[dict[str, Any]] = []
        self.learned: list[str] = []  # new rules, for the answer
        self._second_round = ""
        self._widened = False
        self._mark = time.monotonic()
        self._db: Any = None
        self._last: dict[tuple[str, bool], tuple[float, Any]] = {}

    # -- looking -----------------------------------------------------------------------------
    @property
    def win(self) -> Any:
        win = self.w.get_main_window(self.w.find_cubemx_windows())
        if win is None:
            raise PlanError("The STM32CubeMX window is not open.")
        return win

    def look(self, title: str = "", tables: bool = False) -> Any:
        win = self._win
        at, snap = self._last.get((title, tables), (0.0, None))
        if snap is not None and time.monotonic() - at < 0.15:  # nothing was clicked, typed or waited for since
            return snap
        for _ in range(3):
            snap = self.c.swing_observer.snapshot(
                hwnd=win.hwnd, ref_window_rect=win.rect, window_title=title,
                include_tables=tables, max_elements=2000, max_table_rows=200,
            )
            if snap is not None:
                self._last[title, tables] = (time.monotonic(), snap)
                return snap
            time.sleep(0.2)
        raise PlanError("The Swing observer stopped answering.")

    def els(self, *roles: str, name: str | None = None, where: Callable[[UIElement], bool] | None = None,
            title: str = "") -> list[UIElement]:
        return [
            e for e in self.look(title).elements
            if (not roles or e.role in roles) and (name is None or norm(e.name) == norm(name))
            and (where is None or where(e))
        ]

    def wait(self, test: Callable[[], Any], timeout: float = 3.0, every: float = 0.03) -> Any:
        end = time.monotonic() + timeout
        while True:
            self._last.clear()
            got = test()
            if got or time.monotonic() > end:
                return got
            time.sleep(every)

    def settle(self, pause: float = 0.03) -> None:
        time.sleep(pause)
        self.c.swing_observer.wait_edt_idle(timeout=10)
        self._last.clear()

    # -- acting ------------------------------------------------------------------------------
    def click(self, e: UIElement, **kw: Any) -> None:
        self.w.click(e.screen_rect.center_x, e.screen_rect.center_y, **kw)
        self.settle()

    def keys(self, *keys: str) -> None:
        self.w.press_keys(list(keys), hold_ms=8)
        self._last.clear()

    def type_into(self, e: UIElement, text: str, commit: str = "enter") -> None:
        self.click(e)
        self.keys("ctrl", "a")
        self.w.type_text(text)
        self.settle()
        self.keys(commit)
        self.settle(0.05)

    def pick(self, opener: UIElement, wanted: str, opened: bool = False) -> str:
        """Open a drop-down and choose; long lists are scrolled straight to the item."""
        items: list[UIElement] = self.els("list item") if opened else []
        for _ in range(2):  # in some tables the first click only selects the row
            if not items:
                self.click(opener)
                items = self.wait(lambda: self.els("list item"), 0.4)
        if not items:
            raise PlanError(f"No list opened for {opener.row_label or opener.name!r}; it may be greyed out.")
        exact = lambda: next((i for i in items if norm(i.name) == norm(wanted)), None)  # noqa: E731
        num = lambda t: (m := re.search(r"\d+(?:\.\d+)?", t)) and float(m[0])  # noqa: E731
        seen: dict[int, str] = {i.row_index: i.name for i in items}
        way, at = -1, exact()
        for _ in range(60):
            if at:
                self.click(at)
                self.settle(0.05)
                return at.name
            first, last = items[0].row_index, items[-1].row_index
            ticks = 2
            if num(wanted) and num(items[0].name) is not None and len(items) > 1 and num(items[-1].name) != num(items[0].name):
                step = (num(items[-1].name) - num(items[0].name)) / max(1, last - first)
                rows = (num(wanted) - num(items[len(items) // 2].name)) / step
                way, ticks = (1 if rows > 0 else -1), max(1, min(40, round(abs(rows) / 3)))
            mid = items[len(items) // 2].screen_rect
            self.w.scroll(mid.center_x, mid.center_y, "down" if way > 0 else "up", ticks)
            self.settle()
            items = self.els("list item")
            if not items:
                break
            seen.update({i.row_index: i.name for i in items})
            at = exact()
            if not at and items[0].row_index == first:  # an end of the list
                if way > 0:
                    break
                way = 1
                if num(wanted):  # not a counting list after all: walk it once from the top
                    num = lambda t: None  # noqa: E731
        names = [seen[k] for k in sorted(seen)]
        try:
            choice = names[best(names, wanted)]
        except PlanError:
            self.keys("escape")
            self.settle()
            raise
        if norm(choice) == norm(wanted):
            raise PlanError(f"{choice!r} is in the list but could not be reached.")
        return self.pick(opener, choice, opened=True)

    # -- dialogs -----------------------------------------------------------------------------
    def dialogs(self) -> list[dict[str, Any]]:
        return [w for w in self.look().windows if w.get("is_dialog")]

    def guard(self, answers: dict[str, str] | None = None, wait_sec: float = 30.0) -> None:
        """Let progress bars finish; answer what the plan already answers; anything else is a question."""
        end = time.monotonic() + wait_sec
        while True:
            self._last.clear()
            opened = [d for d in self.dialogs() if not str(d["title"]).startswith("New Project")]
            if not opened:
                return
            title = str(opened[-1]["title"])
            els = self.look(title).elements
            buttons = [e for e in els if e.role == "push button" and e.name and "enabled" in e.states]
            text = " | ".join(e.name or e.value for e in els if e.role in ("label", "text") and (e.name or e.value))
            ready = [b for b in buttons if norm(b.name) not in ("cancel", "pause")]
            wanted = next((a for pat, a in (answers or {}).items() if re.search(pat, f"{title} | {text}", re.I)), "")
            if title and (ready or wanted):
                if not wanted:
                    wanted = self.c.decision_gate.practice_answer(title, text, [b.name for b in buttons], self.project_path(text))
                    if wanted:
                        self.choices.append((f"{title}: {text}"[:200], wanted))
                hit = next((b for b in buttons if norm(b.name) == norm(wanted)), None)
                if hit:
                    self.click(hit)
                    self.settle(0.1)
                    continue
                if ready:
                    self.ask(title)
            if time.monotonic() > end:
                raise PlanError(f"Still waiting for CubeMX after {wait_sec:.0f} s: {title} {text[:200]}")
            time.sleep(0.05)

    def project_path(self, text: str = "") -> str:
        """File of the open project; for one this plan has not saved yet, where it will be saved."""
        wins = self.w.find_cubemx_windows()
        if "untitled" in f"{self._win.title} {text}".lower() or self._win.title == self.c._plan_untitled:
            return self.target if self.c._plan_untitled else ""
        return self.c._detect_active_ioc_path(self.w.get_main_window(wins), wins)

    def ask(self, title: str) -> None:
        wins = self.w.find_cubemx_windows()
        dlg = next((d for d in self.c._get_open_dialogs(wins) if d.title == title), None)
        if dlg is None:
            return
        raise NeedsDecision(self.c._open_modal_decision(dlg, self.c._inspect_dialog(dlg)))

    # -- getting around ----------------------------------------------------------------------
    def tab(self, name: str) -> bool:
        got = self.els("page tab", name=name)
        if not got:
            return False
        if "selected" not in got[0].states:
            self.click(got[0])
            self.settle(0.05)
        return True

    def page(self) -> str:
        return next(
            (e.name[: -len(" Mode and Configuration")] for e in self.els("label")
             if e.name.endswith(" Mode and Configuration")), "",
        )

    def open_page(self, ip: str) -> None:
        self.tab("Pinout & Configuration")
        if norm(self.page()) == norm(ip):
            return
        box = self.wait(lambda: self.els("combo box", name="FindPeripheralComboBox"))
        if not box:
            raise PlanError("The peripheral list is not on screen.")

        def pages() -> list[str]:  # while a search is in the box only the hits are listed; the observer stops at 120
            now = self.els("combo box", name="FindPeripheralComboBox")
            items = [] if not now or now[0].value else now[0].combo_items or []
            return items if len(items) < 120 else []

        # just after a new project the list is still that of the last chip
        if not self.wait(lambda: not pages() or norm(ip) in map(norm, pages()), 2.0, 0.1):
            raise PlanError(f"No page called {ip!r} on this chip. Pages: {[p for p in pages() if '.' not in p]}")
        for by_click in (norm(ip) in ("nvics", "nvicns"), True, False, True):
            r = box[0].screen_rect  # in a narrow left pane its middle is cut off, and a click there misses it
            self.w.click(r.x + min(r.width // 2, 40), r.center_y, clicks=3)
            self.settle()
            self.keys("ctrl", "a")  # three clicks do not always select what is left from the last search
            self.w.type_text(ip)
            if not self.wait(lambda: any(norm(e.value) == norm(ip) for e in self.els("combo box", name="FindPeripheralComboBox")), 0.5):
                self.keys("escape")
                continue
            if by_click:  # Enter does nothing for NVIC_S and NVIC_NS, and now and then for others
                offer = self.wait(lambda: [e for e in self.els("list item") if e.name.upper() == ip.upper()], 1.0)
                if offer:
                    self.click(offer[0])
            else:
                self.settle(0.05)
                self.keys("enter")
            if self.wait(lambda: norm(self.page()) == norm(ip), 1.5):
                self.settle(0.05)
                return
        raise PlanError(f"No page called {ip!r} on this chip (the page shown is {self.page()!r}).")

    def panes(self) -> tuple[Any, Any]:
        """(Mode heading, Configuration heading) rectangles of the middle pane."""
        def find() -> Any:
            found = [e for e in self.els("label") if e.name in ("Mode", "Configuration") and e.screen_rect.width > 150]
            h = {e.name: e.screen_rect for e in sorted(found, key=lambda e: e.screen_rect.width)}  # the widest one is the heading
            return "Configuration" in h and h

        heads = self.wait(find, 1.5)
        if not heads:
            raise PlanError("The Mode/Configuration pane is not on screen.")
        # Some projects open with this pane so narrow that text boxes and table columns are cut off.
        conf = heads["Configuration"]
        want = min(640, self._win.rect.right - conf.x - 250)  # 250: the chip picture still needs room
        if conf.width < want - 40 and not self._widened:
            self._widened = True
            y = conf.y - 40 if "Mode" in heads else conf.y + 100
            self.w.drag(conf.right + 4, y, conf.x + want, y)
            self.settle(0.3)
            heads = self.wait(find, 1.5) or heads
        return heads.get("Mode", heads["Configuration"]), heads["Configuration"]  # U5's GPIO page has no Mode part

    # -- peripheral settings -----------------------------------------------------------------
    def op_set(self, step: dict[str, Any]) -> None:
        keys = {norm(k) for k, _ in step["opts"]}
        if norm(step["target"]) == "sys" and "debug" in keys and self.trustzone_on():
            # SYS is split in SYS_S and SYS_NS there, and Debug has a page of its own.
            step = {**step, "target": "DEBUG"}
        if not step["opts"]:
            self.do(f"open {step['target']}", lambda: self.open_page(step["target"]) or "applied")
        self.c._plan_pages.append(step["target"])
        for key, val in sorted(step["opts"], key=lambda o: norm(o[0]) != "context"):  # all is greyed out before it
            self.open_page(step["target"])
            rule, was_key, was_val = step.get("learned", {}).get((key, val), (None, key, val))
            self.one_line(step["target"], key, val, " (learned)" if rule else "")
            if rule and self.receipts[-1]["status"] == "not_applied":
                rules.drop(rule)
                if (was_key, was_val) != (key, val):
                    self.receipts.pop()
                    self.c._plan_failed.pop()
                    self.one_line(step["target"], was_key, was_val)

    def one_line(self, target: str, key: str, val: str, note: str = "") -> None:
        redo = {"kind": "set", "line": f"{target}: {key}={val}", "target": target, "opts": [(key, val)]}
        self.do(redo["line"] + note, lambda: self.one_setting(key, val), redo)

    def one_setting(self, key: str, val: str) -> str:
        page = norm(self.page())
        if key.lower().startswith("mode >"):  # the Mode pane, when a parameter has the same name
            key = key.partition(">")[2].strip()
        if norm(key) == "context":
            return self.set_context(val)
        found = self.mode_controls(key)
        if not found and norm(key) == "debug" and page == "sys":
            self.open_page("DEBUG")  # H7 and U5 have it on a page of its own
            found = self.wait(lambda: self.mode_controls(key), 1.0)
        if found:
            return self.set_mode(found, key, val)
        if self.find_param_tab(key):
            return self.set_param(key, val)
        if (page, norm(key)) in _NEEDS_FIRST:
            first, state = _NEEDS_FIRST[page, norm(key)]
            self.do(f"{self.page()}: {first}={state} (needed for {key})", lambda: self.one_setting(first, state))
            if self.wait(lambda: self.find_param_tab(key), 1.0):
                return self.set_param(key, val)
        if self.unfold_mode(key):
            return self.set_mode(self.mode_controls(key), key, val)
        raise PlanError(f"{self.page()} has no setting {key!r}. Mode pane: {self.mode_names()}. This tab: {self.param_names()}")

    def contexts(self) -> list[UIElement]:
        """The 'Runtime contexts' choice of this page (TrustZone or two-core projects only)."""
        return self.els("radio button", where=lambda e: e.row_label.startswith("Runtime context"))

    def set_context(self, val: str) -> str:
        offers = self.wait(self.contexts, 1.0)
        if not offers:
            raise PlanError(f"{self.page()} has no context to choose here; leave 'context' out.")
        name = context_of([e.name for e in offers], val)
        at = next(e for e in offers if e.name == name)
        if at.checked_state == "true":
            return "already_set"
        if "enabled" not in at.states:
            raise PlanError(f"{self.page()} cannot run in {name}.")
        self.click(at)
        self.settle(0.05)
        self.guard()
        if not self.wait(lambda: any(e.name == name and e.checked_state == "true" for e in self.contexts()), 1.5):
            raise PlanError(f"{self.page()} did not switch to {name}.")
        return "applied"

    def greyed(self, key: str) -> PlanError:
        if (c := self.contexts()) and not any(e.checked_state == "true" for e in c):
            return PlanError(f"{key!r} is greyed out until {self.page()} has a context: add context=… (one of {[e.name for e in c]}).")
        return PlanError(f"{key!r} is greyed out: another setting or pin blocks it.")

    def find_param_tab(self, key: str) -> bool:
        """Look for the setting on the open tab, then on the other parameter tabs of the page."""
        if self.param(key):
            return True
        conf = self.panes()[1]
        tabs = [t for t in self.els("page tab") if t.screen_rect.y > conf.bottom and norm(t.name) not in _OTHER_TABS]
        for t in sorted(tabs, key=lambda t: norm(t.name) != "parametersettings"):
            if "selected" not in t.states:
                self.click(t)
                self.settle(0.05)
                if self.param(key):
                    return True
        return False

    def mode_nodes(self) -> list[UIElement]:
        mode, conf = self.panes()
        return [e for e in self.els("tree item") if mode.bottom <= e.screen_rect.center_y < conf.y and "collapsed" in e.states]

    def unfold_mode(self, key: str) -> bool:
        """Open the folded groups of the Mode pane, likeliest name first, until the control shows up."""
        words = set(re.findall(r"[a-z]+", key.lower()))
        tried: set[str] = set()
        while True:
            nodes = [n for n in self.mode_nodes() if n.name not in tried]
            if not nodes:
                return False
            node = max(nodes, key=lambda n: len(words & set(re.findall(r"[a-z]+", n.name.lower()))))
            tried.add(node.name)
            self.w.click(node.screen_rect.x - 10, node.screen_rect.center_y)
            self.settle(0.08)
            if self.mode_controls(key):
                return True

    def mode_names(self) -> list[str]:
        mode, conf = self.panes()
        return [e.row_label or e.name for e in self.els("combo box", "check box", "radio button", "tree item")
                if mode.bottom <= e.screen_rect.center_y < conf.y and mode.x <= e.screen_rect.center_x <= mode.right][:40]

    def mode_controls(self, key: str) -> list[UIElement]:
        mode, conf = self.panes()
        inside = [
            e for e in self.els("combo box", "check box", "radio button", "tree item")
            if mode.bottom <= e.screen_rect.center_y < conf.y and mode.x <= e.screen_rect.center_x <= mode.right
        ]
        for test in (lambda t: norm(t) == norm(key), lambda t: norm(t).startswith(norm(key))):
            hits = [e for e in inside if e.role != "tree item" and (test(e.name) or test(e.row_label))]
            if hits:
                return hits
        return []

    def set_mode(self, found: list[UIElement], key: str, val: str) -> str:
        e = found[0]
        if len(found) > 1:
            raise PlanError(f"{key!r} matches several controls: {[x.name for x in found]}")
        if e.role == "combo box":
            if same_value(e.value, val):
                return "already_set"
            if "enabled" not in e.states:
                raise self.greyed(key)
            choice = e.combo_items[best(e.combo_items, val)] if e.combo_items else val
            if same_value(e.value, choice):
                return "already_set"
            self.pick(e, choice)
            self.guard()
            now = self.wait(lambda: next((x for x in self.mode_controls(key) if same_value(x.value, choice)), None), 1.5)
            if not now:
                shown = [x.value for x in self.mode_controls(key)]
                raise PlanError(f"CubeMX refused {choice!r} (it shows {shown}); a pin or another mode is in the way.")
            return "applied"
        want = "true" if norm(val) in ON else "false" if norm(val) in OFF else ""
        if not want:
            raise PlanError(f"{key!r} is a tick box: use on or off.")
        if e.checked_state == want:
            return "already_set"
        if "enabled" not in e.states:
            raise self.greyed(key)
        self.w.click(e.screen_rect.x + 10, e.screen_rect.center_y)
        self.settle(0.05)
        self.guard()
        if not self.wait(lambda: any(x.checked_state == want for x in self.mode_controls(key)), 1.5):
            raise PlanError(f"{key!r} did not change; it is probably greyed out.")
        return "applied"

    def table_rows(self, header: str = "") -> list[list[dict[str, Any]]]:
        """Every row of the tables in the Configuration pane, also those scrolled out of view."""
        _, conf = self.panes()
        return [
            row for t in self.look(tables=True).tables
            if t.table_rect.x >= conf.x - 5 and t.table_rect.right <= conf.right + 40 and t.table_rect.right > conf.x + 100
            and (not header or header in t.headers)
            for row in t.rows if row
        ]

    def reveal(self, want: Callable[[UIElement], bool], over: str = "table cell") -> UIElement | None:
        """Scroll the Configuration pane until the element is inside the window."""
        _, conf = self.panes()

        def bottom() -> int:  # the help box of the selected row lies over the last rows
            helps = [e.screen_rect.y for e in self.els("text") if e.value.startswith("<html") and conf.x <= e.screen_rect.x < conf.right and e.screen_rect.y > conf.bottom + 100]
            return min([self._win.rect.bottom - 24, *helps])

        def top() -> int:  # the pin form scrolls in a small box of its own under the table; what is above it is hidden
            tables = [e.screen_rect.bottom for e in self.els("table") if conf.x <= e.screen_rect.x + 5 and e.screen_rect.x < conf.right and e.screen_rect.y > conf.bottom]
            return max(tables, default=conf.bottom) if over == "combo box" else conf.bottom

        def seen() -> UIElement | None:
            high, low = top(), bottom() - 4
            return next((e for e in self.els(where=want) if high <= e.screen_rect.y + (over == "combo box") * 4 and e.screen_rect.center_y <= low), None)

        def inside() -> list[UIElement]:
            high, low = top(), bottom()
            return [e for e in self.els() if e.screen_rect.y > high and conf.x <= e.screen_rect.x < conf.right
                    and e.screen_rect.bottom <= low]

        hit = seen()
        for direction in ("down", "up", "down"):
            before: tuple[Any, ...] = ()
            for _ in range(40):
                if hit:
                    return hit
                # Over a row, not the pane's foot: a help box covers the foot once a row is selected.
                rows = [e for e in inside() if e.role == over] or inside()
                at = rows[len(rows) // 2].screen_rect
                self.w.scroll(at.x + 20, at.center_y, direction, 3)
                self.settle()
                hit = seen()
                now = tuple((e.name, e.screen_rect.y) for e in inside())
                if now == before:
                    break
                before = now
        return hit

    def set_param(self, key: str, val: str) -> str:
        row = self.wait(lambda: self.param(key), 0.6)
        if not row:
            raise PlanError(f"No setting called {key!r}. On this page: {self.param_names()}")
        label, value = row

        def now() -> str:
            got = self.param(key)
            return _shown(got[1]) if got else ""

        tick = value["role"] == "check box"
        if tick:
            val = "true" if norm(val) in ON else "false"
        if same_value(_shown(value), val):
            return "already_set"
        y_of = lambda: (self.param(key) or row)[1]["screen_y"]  # noqa: E731
        cell = lambda e: e.row_label == label and e.col_index == 1 and abs(e.screen_rect.center_y - y_of()) < 6  # noqa: E731
        at = self.reveal(cell)
        if at is None:
            raise PlanError(f"{label!r} exists but could not be scrolled into view.")
        if tick:
            self.w.click(at.screen_rect.x + 10, at.screen_rect.center_y)
            self.settle(0.05)
        else:
            self.click(at)
            if self.wait(lambda: self.els("list item"), 0.12):
                val = self.pick(at, val, opened=True)
            else:
                val = self.type_cell(cell, _shown(value), val)
        self.guard()
        if not self.wait(lambda: same_value(now(), val), 1.5):
            raise PlanError(f"{label!r} shows {now()!r} after entering {val!r}; CubeMX did not take the value.")
        return "applied"

    def type_cell(self, cell: Callable[[UIElement], bool], old: str, val: str) -> str:
        # The first click may open a help box over the foot of the list, which moves the rows: type only
        # when the cursor is in this very cell.
        for _ in range(4):
            focus, at = self.c.swing_observer.get_focused() or {}, self.reveal(cell)
            box = focus.get("rect") or {}
            if at and focus.get("role") == "text" and abs(box["y"] + box["height"] // 2 - at.screen_rect.center_y) < 10 and box["x"] >= at.screen_rect.x - 5:
                break
            if at:  # a small spinner: it ignores typed digits but obeys the arrow keys
                self.w.click(at.screen_rect.x + 16, at.screen_rect.center_y)
                self.settle(0.05)
                if self.els("list item"):
                    return self.pick(at, val, opened=True)
        else:
            if focus.get("role") == "text":
                raise PlanError("The cursor went to another field, so nothing was typed. Send the line again.")
        if "Spinner" in str(focus.get("name", "")) and re.fullmatch(r"\d+", old) and re.fullmatch(r"\d+", val):
            step = int(val) - int(old)
            for _ in range(min(abs(step), 200)):
                self.keys("up" if step > 0 else "down")
        else:
            self.keys("ctrl", "a")
            self.w.type_text(val)
        self.settle()
        self.keys("enter")
        self.settle(0.05)
        return val

    def param(self, key: str) -> tuple[str, dict[str, Any]] | None:
        """(row name, value cell) for ``Name``, ``Section > Name`` or ``Rank 2 > Sampling Time``."""
        rows = [r for r in self.table_rows() if len(r) == 2]
        names = [r[0]["name"] or r[0]["text"] for r in rows]
        parent, sep, name = (s.strip() for s in key.rpartition(">"))
        start, stop = 0, len(rows)
        if sep:
            whole = [norm(n + _shown(r[1])) if norm(n) == "rank" else norm(n) for n, r in zip(names, rows)]
            heads = [i for i, w in enumerate(whole) if w == norm(parent)] or [i for i, w in enumerate(whole) if norm(parent) in w]
            if len(heads) != 1:
                raise PlanError(f"{parent!r} is not one clear section: {sorted(set(names[i] for i in heads)) or names}")
            start = heads[0] + 1
            is_rank = norm(names[heads[0]]) == "rank"
            stop = next((i for i in range(start, len(rows)) if (norm(names[i]) == "rank" if is_rank else not _shown(rows[i][1]) and not rows[i][1]["editable"])), len(rows))
            if is_rank and (start == len(rows) or norm(names[start]) != "channel"):
                self.unfold(names[heads[0]], rows[heads[0]])
                return self.param(key) if self.wait(lambda: any(norm(n) == "channel" for n in self.param_names()), 1.0) else None
        bare = lambda n: norm(re.sub(r"\s*\(.*", "", n))  # noqa: E731  'Prescaler (PSC - 16 bits value)'
        for test in (lambda n: norm(n) == norm(name), lambda n: bare(n) == norm(name), lambda n: norm(n).startswith(norm(name)), lambda n: norm(name) in norm(n)):
            hits = [i for i in range(start, stop) if test(names[i]) and rows[i][1]["editable"]]
            if len(hits) == 1 or (hits and sep):
                return names[hits[0]], rows[hits[0]][1]
            if hits:
                raise PlanError(f"{name!r} fits several rows: {[names[i] for i in hits]}. Write 'Section > {name}'; "
                                f"sections: {[n for n, r in zip(names, rows) if not r[1]['editable']] + ['Rank 1', 'Rank 2']}")
        return None

    def unfold(self, name: str, row: list[dict[str, Any]]) -> None:
        y = row[0]["screen_y"]
        at = self.reveal(lambda e: e.row_label == name and e.col_index == 0 and e.value == "" and abs(e.screen_rect.center_y - self._rank_y(row)) < 6)
        if at is None:
            raise PlanError(f"{name!r} at {y} could not be scrolled into view.")
        self.w.click(at.screen_rect.x + 8, at.screen_rect.center_y)
        self.settle(0.08)

    def _rank_y(self, row: list[dict[str, Any]]) -> int:
        """Where the row with this name and value is now (it moves while scrolling)."""
        return next((r[0]["screen_y"] for r in self.table_rows() if len(r) == 2 and r[0]["name"] == row[0]["name"] and _shown(r[1]) == _shown(row[1])), -1)

    def param_names(self) -> list[str]:
        return [r[0]["name"] or r[0]["text"] for r in self.table_rows() if len(r) == 2 and r[1]["editable"]]

    # -- pins --------------------------------------------------------------------------------
    @property
    def db(self) -> Any:
        """ST's own chip file: pin positions, for clicking a pin without reading the picture."""
        if self._db is None:
            import xml.etree.ElementTree as ET

            part = self._win.title.rsplit(":", 1)[-1].strip().rstrip("*")
            root = Path(self.c.config.installation.get("install_dir", "")) / "db" / "mcu"
            fam = (root / "families.xml").read_text(encoding="utf-8", errors="replace")
            m = re.search(rf'<Mcu Name="([^"]+)"[^>]*RefName="{re.escape(part)}"', fam)
            if not m:
                raise PlanError(f"Chip {part!r} is not in the CubeMX database.")
            tree = ET.parse(root / f"{m[1]}.xml").getroot()
            ns = "{" + tree.tag.partition("}")[0].strip("{") + "}"
            pins = [(p.get("Name", ""), p.get("Position", ""), [s.get("Name", "") for s in p.iter(ns + "Signal")]) for p in tree.iter(ns + "Pin")]
            self._db = {"package": tree.get("Package", ""), "pins": pins, "part": part, "file": m[1]}
        return self._db

    def picture(self) -> Any:
        win = self._win
        return self.c.capture.capture_window(win.hwnd, win.rect, prefer_desktop=False)[0].convert("RGB")

    def canvas(self) -> tuple[int, int, int, int]:
        fit = self.els("push button", name="Best fit")
        top = self.els("toggle button", name="Pinout view")
        if not fit or not top:
            raise PlanError("The pinout picture is not on screen.")
        win = self._win.rect
        return (fit[0].screen_rect.x - 4 - win.x - 70, top[0].screen_rect.bottom + 6 - win.y,
                win.width - 32, fit[0].screen_rect.y - 4 - win.y)

    @staticmethod
    def _mask(img: Any, colours: tuple[tuple[int, int, int], ...]) -> Any:
        from PIL import Image, ImageChops

        out = Image.new("L", img.size, 0)
        for col in colours:
            diff = ImageChops.difference(img, Image.new("RGB", img.size, col)).split()
            same = ImageChops.lighter(ImageChops.lighter(diff[0], diff[1]), diff[2]).point(lambda v: 255 if v == 0 else 0)
            out = ImageChops.lighter(out, same)
        return out

    def pin_point(self, pin: str) -> tuple[int, int]:
        """Screen point of a pin on an LQFP-style package, from ST's pin number and the drawn square."""
        # ponytail: four-sided packages only; BGA/CSP parts keep the older OCR path in the controller.
        pkg = self.db["package"]
        count = re.search(r"QFP\w*?(\d+)|QFN\w*?(\d+)|QFPN(\d+)", pkg)
        if not count:
            raise PlanError(f"Pins of a {pkg} package cannot be clicked by position.")
        n = int(next(g for g in count.groups() if g))
        pos = next((int(p) for name, p, _ in self.db["pins"] if re.split(r"[-/ (_]", name)[0] == pin and p.isdigit()), 0)
        if not pos:
            raise PlanError(f"This {pkg} chip has no pin {pin}.")
        box = self.canvas()
        got = self._mask(self.picture().crop(box), _PIN_COLOURS).getbbox()
        if not got:
            raise PlanError("The chip drawing was not recognised.")
        x0, y0, x1, y1 = got
        side = n // 4
        pitch = ((x1 - x0) + (y1 - y0)) / 2 / (side + 3.5)
        depth = 1.75 * pitch
        i = (pos - 1) % side
        along = depth + (i + 0.5) * pitch
        where = (pos - 1) // side
        px, py = {0: (x0 + depth / 2, y0 + along), 1: (x0 + along, y1 - depth / 2),
                  2: (x1 - depth / 2, y1 - along), 3: (x1 - along, y0 + depth / 2)}[where]
        return round(px) + box[0] + self._win.rect.x, round(py) + box[1] + self._win.rect.y

    def pin_menu(self, pin: str, choice: str) -> str:
        """Left-click the pin and choose from the list CubeMX draws inside the picture."""
        self.tab("Pinout & Configuration")
        box = self.canvas()
        left, top = box[0] + self._win.rect.x, box[1] + self._win.rect.y
        for _ in range(2):  # a menu left open swallows the first click
            self.w.click(*self.pin_point(pin))
            labels = self.wait(lambda: self.els("label", where=lambda e: len(e.name) < 40 and re.split(r"[-/ (_]", e.name)[0] == pin), 0.8)
            if labels:
                break
        items = self.els("list item")
        if not labels or not items:
            raise PlanError(f"Clicking {pin} did not open its list.")
        self.settle(0.05)
        try:
            index = best([e.name for e in items], choice)
        except PlanError:
            self.w.click(left + 30, top + 12)  # an empty spot closes the list; Escape does not
            raise
        # The list's own coordinates are canvas units, not screen pixels: find its title bar instead
        # (grey, or green when the pin already has a function).
        img = self.picture().crop(box)
        run = b"\xff" * (items[0].screen_rect.width - 4)
        for colour in (_MENU_TITLE, _PIN_COLOURS[2]):
            mask = self._mask(img, (colour,))
            hits = ((x, y) for y in range(mask.height) if (x := mask.crop((0, y, mask.width, y + 1)).tobytes().find(run)) >= 0)
            at = next(hits, None)
            if at:
                break
        else:
            raise PlanError(f"The list of {pin} was not recognised in the picture.")
        x, y = at[0], at[1] + 18 * (index + 1) + 9
        if y < img.height and img.getpixel((x + 6, y)) != (255, 255, 255):  # the current function is shaded
            self.w.click(left + 30, top + 12)
            self.settle()
            return "already_set"
        self.w.click(x + 40 + left, y + top)
        self.settle(0.05)
        self.guard()
        return "applied"

    def op_pin(self, step: dict[str, Any]) -> None:
        pin, _, func = (s.strip() for s in step["target"].partition("="))
        pin = pin.upper()
        num = pin[2:]
        func = {"output": "GPIO_Output", "input": "GPIO_Input", "analog": "GPIO_Analog", "exti": f"GPIO_EXTI{num}"}.get(norm(func), func)
        if func:
            self.do(f"pin {pin}={func}", lambda: self.pin_menu(pin, func), {**step, "opts": []})
        opts = [(k, v) for k, v in step["opts"]]
        if opts:
            self.open_page("GPIO")
            for key, val in opts:
                if norm(key) == "context" and func and not func.upper().startswith("GPIO"):
                    continue  # it follows its peripheral and has no choice of its own
                self.do(f"pin {pin}: {key}={val}", lambda k=key, v=val: self.set_gpio(pin, k, v), {**step, "target": pin, "opts": [(key, val)]})

    def gpio_row(self, pin: str) -> dict[str, str]:
        for row in self.table_rows("Pin Name"):
            if re.split(r"[-/ (_]", row[0]["text"] or row[0]["name"])[0] == pin:
                return {c["col_header"]: c["name"] or c["value"] or c["text"] for c in row}
        return {}

    def set_gpio(self, pin: str, key: str, val: str) -> str:
        if not self.gpio_row(pin):
            for t in self.els("page tab", where=lambda e: e.screen_rect.x > 340 and e.screen_rect.y > self.panes()[1].y):
                if norm(t.name) != "nvic":
                    self.tab(t.name)
                    if self.wait(lambda: self.gpio_row(pin), 0.3):
                        break
        row = self.gpio_row(pin)
        if not row:
            raise PlanError(f"{pin} is not in the GPIO list; give it a function first.")
        names = {"label": "User Label", "level": "GPIO output level", "mode": "GPIO mode", "pull": "GPIO Pull-up/Pull-down",
                 "speed": "Maximum output speed", "edge": "GPIO mode", "context": "Pin Context Assignement"}
        col = names.get(norm(key), key)
        short = {"up": "Pull-up", "down": "Pull-down",
                 "none": "No pull-up and no pull-down", "pushpull": "Output Push Pull", "opendrain": "Output Open Drain"}
        edge = re.sub(r"edges?$|[^a-z]", "", val.lower().strip())
        if col == "GPIO mode" and edge in EDGES:
            val = f"External Interrupt Mode with {EDGES[edge]} edge trigger detection"
        elif col != "User Label":
            val = short.get(norm(val).replace("-", ""), val)
        if norm(key) == "context":
            val = context_of(["Free", "Cortex-M33 secure", "Cortex-M33 non secure"], val)
            col = next((k for k in row if k.startswith("Pin Context")), col)  # the heading is spelt differently
        if same_value(row.get(col, ""), val):
            return "already_set"
        at = self.reveal(lambda e: e.role == "table cell" and e.col_header == "Pin Name" and re.split(r"[-/ (_]", e.name)[0] == pin)
        if at is None:
            raise PlanError(f"{pin} could not be scrolled into view.")
        if "selected" not in at.states:
            self.click(at)
        self.wait(lambda: self.els("combo box", name="GPIO mode") or self.els("label", name="User Label"), 1.0)
        if col == "User Label":
            lab = self.reveal(lambda e: e.role == "label" and norm(e.name) == "userlabel", over="combo box")
            box = lambda: lab and next((e for e in self.els("text") if abs(e.screen_rect.center_y - lab.screen_rect.center_y) < 14 and e.screen_rect.x > lab.screen_rect.right), None)  # noqa: E731
            if not box():
                raise PlanError("The User Label field is not on screen.")
            for _ in range(3):  # the field rebuilds the table on every key and drops keys sent meanwhile
                if not self.wait(box, 1.0):
                    raise PlanError("The User Label field went away while typing.")
                self.click(box())
                self.keys("ctrl", "a")
                if all(self.w.type_text(val[i]) or self.wait(lambda: box() and box().value == val[: i + 1], 0.4) for i in range(len(val))):
                    break
            self.keys("enter")
            self.settle(0.05)
        else:
            form = self.reveal(lambda e: e.role == "combo box" and norm(e.name)[:18] == norm(col)[:18], over="combo box")
            if form is None:
                raise PlanError(f"{pin} has no setting {key!r}. It has: {[k for k, v in row.items() if v not in ('n/a', '')]}")
            val = self.pick(form, form.combo_items[best(form.combo_items, val)])
        self.guard()
        if not self.wait(lambda: same_value(self.gpio_row(pin).get(col, ""), val), 1.0):
            raise PlanError(f"{pin} {col} shows {self.gpio_row(pin).get(col, '')!r} after entering {val!r}.")
        return "applied"

    # -- DMA and interrupts ------------------------------------------------------------------
    def op_dma(self, step: dict[str, Any]) -> None:
        req = step["target"]
        ip = req.split("_")[0] if "/" not in req else req.split("/")[0]
        self.do(f"dma {req}", lambda: self.add_dma(ip, req), step)
        for key, val in step["opts"]:
            self.do(f"dma {req}: {key}={val}", lambda k=key, v=val: self.set_dma(req, k, v), step)

    def dma_row(self, req: str) -> UIElement | None:
        return next((e for e in self.els("table cell") if e.col_header == "DMA Request" and norm(e.name) == norm(req)), None)

    def add_dma(self, ip: str, req: str) -> str:
        self.open_page(ip)
        if not self.tab("DMA Settings"):
            raise PlanError(f"{ip} has no DMA Settings tab. On chips with GPDMA (U5, H5) use the GPDMA1 page instead.")
        if self.dma_row(req):
            return "already_set"
        add = self.els("push button", name="Add")
        if not add:
            raise PlanError("The DMA Add button is not on screen.")
        self.click(add[0])
        cell = self.wait(lambda: self.dma_row("Select"), 1.0)
        if not cell:
            raise PlanError("Add did not create a DMA row.")
        self.pick(cell, req)
        self.guard()
        if not self.wait(lambda: self.dma_row(req), 1.0):
            raise PlanError(f"The DMA request did not become {req!r}.")
        return "applied"

    def set_dma(self, req: str, key: str, val: str) -> str:
        row = self.dma_row(req)
        if not row:
            raise PlanError(f"There is no DMA row for {req}.")
        if "selected" not in row.states:
            self.click(row)
        cells = [e for e in self.els("table cell") if e.row_label == row.row_label and abs(e.screen_rect.y - row.screen_rect.y) < 4]
        combos = [e for e in self.els("combo box", name=key) if e.screen_rect.y > row.screen_rect.bottom]
        cell = next((e for e in cells if norm(e.col_header) == norm(key)), None) or (combos[0] if combos else None)
        if cell is None:
            raise PlanError(f"DMA has no {key!r}. It has: {[e.col_header for e in cells] + [e.name for e in self.els('combo box') if e.screen_rect.y > row.screen_rect.bottom]}")

        def shown() -> str:
            if cell.role == "combo box":
                return next((e.value for e in self.els("combo box", name=key) if e.screen_rect.y > row.screen_rect.bottom), "")
            return next((e.name for e in self.els("table cell") if e.row_label == row.row_label and norm(e.col_header) == norm(key)), "")

        if same_value(shown(), val):
            return "already_set"
        choice = self.pick(cell, val)
        self.guard()
        if not self.wait(lambda: same_value(shown(), choice), 1.0):
            raise PlanError(f"DMA {key} shows {shown()!r} instead of {choice!r}.")
        return "applied"

    def op_irq(self, step: dict[str, Any]) -> None:
        opts = {norm(k): v for k, v in step["opts"]}
        name, _, state = step["target"].partition("=")
        self.nvic = self.nvic_page(name.strip(), opts.get("context", ""))
        self.do(f"irq {name.strip()}", lambda: self.set_irq(name.strip(), state.strip() or "on"), step)
        for key, col in (("priority", "Preemption Priority"), ("subpriority", "Sub Priority")):
            if key in opts:
                self.do(f"irq {name.strip()}: {key}={opts[key]}", lambda c=col, v=opts[key]: self.set_irq_priority(name.strip(), c, v), step)

    def trustzone_on(self) -> bool:
        self.tab("Pinout & Configuration")
        return bool(self.els("radio button", where=lambda e: e.name.endswith("[Cortex-M33 non secure]")))

    def nvic_page(self, name: str, context: str) -> str:
        """TrustZone projects have two interrupt pages; use the one that lists this interrupt."""
        if not self.trustzone_on():
            return "NVIC"
        pages = ["NVIC_NS", "NVIC_S"]
        if context:
            return pages[context_of(["Cortex-M33 non secure", "Cortex-M33 secure"], context).endswith("M33 secure")]
        for p in pages:
            self.open_page(p)
            try:
                self.find_irq(name)
                return p
            except PlanError:
                continue
        raise PlanError(f"{name!r} is on none of {pages}; its peripheral must be switched on first.")

    def irq_rows(self) -> list[list[dict[str, Any]]]:
        return self.table_rows("Preemption Priority") or self.table_rows("NVIC Interrupt Table")

    def find_irq(self, name: str) -> list[dict[str, Any]]:
        rows = self.irq_rows()
        if not rows:
            raise PlanError("The interrupt table is not on screen.")
        names = [r[0]["text"] or r[0]["name"] for r in rows]
        exti = re.fullmatch(r"(?i)exti\s*(?:line)?\s*(\d+)", name.strip())
        if exti:
            line = int(exti[1])
            for i, n in enumerate(names):
                m = re.search(r"EXTI [Ll]ine\s*\[?(\d+)(?::(\d+))?\]?", n)
                if m and int(m[2] or m[1]) <= line <= int(m[1]):
                    return rows[i]
        return rows[best(names, name)]

    def set_irq(self, name: str, state: str) -> str:
        self.open_page(self.nvic)
        row = self.find_irq(name)
        want = "true" if norm(state) in ON else "false"
        if row[1]["checked_state"] == want:
            return "already_set"
        label = row[0]["text"] or row[0]["name"]
        at = self.reveal(lambda e: e.role == "check box" and e.row_label == label)
        if at is None:
            raise PlanError(f"{label!r} could not be scrolled into view.")
        self.click(at)
        self.guard()
        if not self.wait(lambda: self.find_irq(label)[1]["checked_state"] == want, 1.0):
            self.click(at)  # the first click on another row may only select it
            if not self.wait(lambda: self.find_irq(label)[1]["checked_state"] == want, 1.0):
                raise PlanError(f"{label!r} did not change; it may be forced by another setting.")
        return "applied"

    def set_irq_priority(self, name: str, col: str, val: str) -> str:
        self.open_page(self.nvic)

        def shown() -> str:
            return next((c["name"] or c["value"] or c["text"] for c in self.find_irq(name) if c["col_header"] == col), "")

        if same_value(shown(), val):
            return "already_set"
        label = self.find_irq(name)[0]["text"] or self.find_irq(name)[0]["name"]
        at = self.reveal(lambda e: e.col_header == col and e.row_label == label)
        if at is None:
            raise PlanError(f"{label!r} could not be scrolled into view.")
        self.pick(at, val)
        self.guard()
        if not self.wait(lambda: same_value(shown(), val), 1.0):
            raise PlanError(f"{label!r} {col} shows {shown()!r} instead of {val!r}.")
        return "applied"

    # -- FreeRTOS ----------------------------------------------------------------------------
    def op_task(self, step: dict[str, Any]) -> None:
        self.do(f"task {step['target']}", lambda: self.rtos_item(0, "Task Name", step))

    def op_queue(self, step: dict[str, Any]) -> None:
        self.do(f"queue {step['target']}", lambda: self.rtos_item(1, "Queue Name", step))

    def rtos_item(self, which: int, column: str, step: dict[str, Any]) -> str:
        """Add a task or queue, or edit the one that has this name already."""
        names = {"stack": "Stack Size (Words)", "entry": "Entry Function", "size": "Queue Size", "items": "Queue Size",
                 "item": "Item Size", "type": "Item Size"}
        name = step["target"]
        want = {column: name} | {names.get(norm(k), k): v for k, v in step["opts"]}
        if "Priority" in {k.title() for k in want}:
            key = next(k for k in want if k.title() == "Priority")
            level = want.pop(key)
            want["Priority"] = level if level.lower().startswith("ospriority") else "osPriority" + level.replace(" ", "")
        self.open_page("FREERTOS")
        self.tab("Tasks and Queues")

        def row() -> dict[str, str]:
            return next(({c["col_header"]: c["text"] or c["name"] for c in r} for r in self.table_rows(column)
                         if (r[0]["text"] or r[0]["name"]) == name), {})

        have = row()
        if have and all(same_value(have.get(k, ""), v) for k, v in want.items()):
            return "already_set"
        if have:
            at = self.reveal(lambda e: e.role == "table cell" and e.name == name and e.col_header == column)
            if at is None:
                raise PlanError(f"{name!r} could not be scrolled into view.")
            self.click(at, clicks=2)
        else:
            adds = self.els("push button", name="Add")
            if len(adds) < 2:
                raise PlanError("The FreeRTOS Add buttons are not on screen; enable FREERTOS Interface first.")
            self.click(adds[which])
        kind = column.split()[0]
        got = self.wait(lambda: [d for d in self.dialogs() if kind in str(d["title"])], 2.0)
        if not got:
            raise PlanError(f"The {kind} dialog did not open.")
        title = str(got[0]["title"])
        for key, val in want.items():
            lab = next(iter(self.els("label", name=key, title=title)), None)
            field = lab and next((e for e in self.els("text", "combo box", title=title) if abs(e.screen_rect.y - lab.screen_rect.y) < 6), None)
            if not field:
                self.click(self.els("push button", name="Cancel", title=title)[0])
                raise PlanError(f"A {kind.lower()} has no {key!r}.")
            if same_value(field.value, val):
                continue
            if field.role == "combo box":
                self.pick(field, field.combo_items[best(field.combo_items, val)])
            else:
                self.click(field)
                self.keys("ctrl", "a")
                self.w.type_text(val)
                self.settle()
        self.click(self.els("push button", name="OK", title=title)[0])
        self.guard()
        got = self.wait(lambda: (h := row()) and all(same_value(h.get(k, ""), v) for k, v in want.items()) and h, 1.5)
        if not got:
            raise PlanError(f"{kind} {name!r} reads {row()} after OK.")
        return "applied"

    # -- clock -------------------------------------------------------------------------------
    def near(self, at: UIElement, role: str, dx: tuple[int, int], dy: tuple[int, int]) -> UIElement | None:
        """Nearest control of that role; dx between left edges (labels are much wider than their text)."""
        s = at.screen_rect
        got = [
            e for e in self.els(role) if dx[0] <= e.screen_rect.x - s.x <= dx[1]
            and dy[0] <= e.screen_rect.center_y - s.center_y <= dy[1]
        ]
        return min(got, key=lambda e: abs(e.screen_rect.x - s.x) + abs(e.screen_rect.center_y - s.center_y), default=None)

    def op_clock(self, step: dict[str, Any]) -> None:
        opts = {norm(k): v for k, v in step["opts"]}
        self.tab("Clock Configuration")
        # The automatic solver is free to change the sources the plan asks for, so it is declined.
        no_solver = {"automatic clock issues solver": "No"}
        self.settle(0.1)
        self.guard(no_solver)
        if not self.wait(lambda: self.els("label", name="System Clock Mux"), 8.0):
            raise PlanError("The clock tree did not appear.")
        self.guard(no_solver)
        self.settle(0.1)
        self.mend_units()
        for osc in ("hse", "lse"):
            if osc in opts:
                self.do(f"clock {osc.upper()} input={opts[osc]}", lambda o=osc: self.set_input(o.upper(), opts[o]), step)
        pll = opts.get("pll") or opts.get("pllsource")
        if pll:
            self.do(f"clock PLL source={pll}", lambda: self.set_mux(r"PLL1? Source Mux", pll), step)
        if "rtc" in opts:
            self.do(f"clock RTC source={opts['rtc']}", lambda: self.set_mux("RTC Clock Mux", opts["rtc"]), step)
        source = opts.get("source") or opts.get("sysclksource") or ("PLLCLK" if pll else "")
        free = not source  # the plan names no source, so any that gives the frequency will do
        if free and self.pll1() and (goal := opts.get("hclk") or opts.get("sysclk")) and not self.at_hclk(goal):
            source = "PLLCLK"
        if source:
            self.do(f"clock system source={source}", lambda: self.set_mux(r"System Clock Mux", "PLLCLK" if norm(source).startswith("pll") else source), step)
        self.mend_units()  # it can also happen a moment after the page opened
        sysclk, hclk = (re.sub(r"(?i)\s*mhz", "", opts.get(k, "")) for k in ("sysclk", "hclk"))
        if hclk and (sysclk or self.pll1()):
            ratio = float(sysclk or hclk) / float(hclk)
            self.do(f"clock AHB prescaler=/{ratio:g}", lambda: self.set_ahb(f"/ {ratio:g}"), step)
        if (hclk or sysclk) and self.pll1():
            # Big trees (H7, U5): the built-in search takes a minute and may move the AHB prescaler.
            if norm(source or "pll").startswith("pll"):
                self.do(f"clock PLL1 dividers for {sysclk or hclk} MHz", lambda: self.set_pll(float(sysclk or hclk)), step)
            self.do(f"clock HCLK={hclk or sysclk}", lambda: self.check_hclk(hclk or sysclk), step)
            self.do("clock APB prescalers within limits", self.fix_apb, step)
        elif hclk or sysclk:
            self.do(f"clock HCLK={hclk or sysclk}", lambda: self.set_hclk(hclk or sysclk, free), step)
        if sysclk and hclk:
            self.do(f"clock SYSCLK={sysclk}", lambda: self.check_sysclk(sysclk), step)
        self.do("clock check", self.clock_issues, step)

    def set_input(self, osc: str, val: str) -> str:
        val = re.sub(r"(?i)\s*[mk]?hz", "", val)
        box = self.els("text", where=lambda e: e.value == osc)
        field = box and self.near(box[0], "text", (-150, -50), (-9, 9))
        if not field:
            raise PlanError(f"{osc} has no input frequency; switch its crystal on in RCC first.")
        if same_value(field.value, val):
            return "already_set"
        if "enabled" not in field.states:
            raise PlanError(f"The {osc} input frequency is greyed out; switch its crystal on in RCC first.")
        self.type_into(field, val)
        self.guard()
        if not self.wait(lambda: same_value((self.near(box[0], "text", (-150, -50), (-9, 9)) or field).value, val), 1.5):
            raise PlanError(f"The {osc} input frequency did not become {val}.")
        return "applied"

    def mux_radio(self, head: UIElement, source: str) -> UIElement | None:
        top = head.screen_rect
        labels = [e for e in self.els("label", name=source) if 0 < e.screen_rect.y - top.y < 140 and abs(e.screen_rect.x - top.x) < 140]
        labels.sort(key=lambda e: e.screen_rect.y)
        return self.near(labels[0], "radio button", (10, 90), (2, 30)) if labels else None  # 25 below on U5A5, the next one 45

    def set_mux(self, mux: str, source: str) -> str:
        heads = [e for e in self.els("label") if re.fullmatch(mux, e.name, re.I)]
        if not heads:
            raise PlanError(f"No {mux!r} in this clock tree.")
        radio = lambda: self.mux_radio(heads[0], source)  # noqa: E731
        at = radio()
        if at is None:
            raise PlanError(f"{source!r} is not an input of {heads[0].name}.")
        if at.checked_state == "true":
            return "already_set"
        if "enabled" not in at.states:
            raise PlanError(f"{source} is greyed out in {heads[0].name}; switch that oscillator on in RCC first.")
        self.click(at)
        self.guard()
        if not self.wait(lambda: (radio() or at).checked_state == "true", 1.5):
            raise PlanError(f"{heads[0].name} did not switch to {source}.")
        return "applied"

    def ahb(self) -> UIElement:
        got = [e for e in self.els("label") if e.name in ("AHB Prescaler", "HPRE Prescaler")]
        if not got:
            raise PlanError("No AHB prescaler in this clock tree.")
        return got[0]

    def set_ahb(self, val: str) -> str:
        combo = lambda: self.near(self.ahb(), "combo box", (-20, 20), (8, 45))  # noqa: E731
        at = combo()
        if at is None:
            raise PlanError("The AHB prescaler is not on screen.")
        if same_value(at.value, val):
            return "already_set"
        self.pick(at, at.combo_items[best(at.combo_items, val)])
        self.guard()
        if not self.wait(lambda: same_value((combo() or at).value, val), 1.5):
            raise PlanError(f"The AHB prescaler did not become {val}.")
        return "applied"

    def hclk_field(self) -> UIElement | None:
        """The box under 'HCLK (MHz)'; H7 trees have no such label, there it follows the HPRE prescaler."""
        lab = self.els("label", name="HCLK (MHz)")
        if lab:
            return self.near(lab[0], "text", (-20, 20), (8, 45))
        return self.near(self.ahb(), "text", (60, 130), (8, 45))

    def at_hclk(self, val: str) -> bool:
        at = self.hclk_field()
        return at is not None and same_value(at.value, re.sub(r"(?i)\s*mhz", "", val))

    def set_hclk(self, val: str, free: bool = False) -> str:
        at = self.hclk_field()
        if at is None:
            raise PlanError("No HCLK field in this clock tree.")
        if same_value(at.value, val):
            return "already_set"
        for _ in range(3):  # a lost digit would start a search for another frequency
            self.click(at)
            self.keys("ctrl", "a")
            self.w.type_text(val)
            self.settle()
            if self.wait(lambda: same_value((self.hclk_field() or at).value, val), 0.4):
                break
        self.keys("enter")
        self.settle(0.15)

        def reached() -> bool:  # the search has a window of its own that may open late, and its answer comes in another one
            self.guard({"no solution found using the current selected sources": "Cancel", "frequency searched for is out of range": "OK"})
            return self.real_hclk() is None or abs((self.real_hclk() or 0) - float(val)) < 0.01

        # After a failed search the box keeps the typed number although nothing changed: check it upstream.
        if not self.wait(reached, 4.0):
            if self.mend_units():
                return self.set_hclk(val, free)
            real = self.real_hclk()
            self.click(self.hclk_field() or at)
            self.keys("ctrl", "a")
            self.w.type_text(f"{real:g}")
            self.keys("enter")
            self.settle(0.1)
            self.guard({"no solution found": "Cancel"})
            if free and self.set_mux("System Clock Mux", "PLLCLK") == "applied":
                return self.set_hclk(val)
            raise PlanError(f"CubeMX found no way to HCLK={val} with these sources; it is still {real:g} MHz. "
                            "Try another PLL source or input frequency.")
        return "applied"

    def pll1(self) -> dict[str, UIElement]:
        """PLL1 divider drop-downs of the big trees (H7, H5, U5): M, N and the first output share a row,
        the other outputs hang below the first."""
        head = next(iter(e for e in self.els("label") if e.name in ("DIVM1", "PLLM")), None)
        if not head or not any(e.name in ("DIVM1", "PLL1 Source Mux") for e in self.els("label")):
            return {}
        m = self.near(head, "combo box", (-20, 20), (10, 28))
        combos = self.els("combo box")
        row = sorted((e for e in combos if m and abs(e.screen_rect.y - m.screen_rect.y) < 4 and 0 <= e.screen_rect.x - m.screen_rect.x < 180), key=lambda e: e.screen_rect.x)
        if len(row) < 3:
            return {}
        outs = sorted((e for e in combos if abs(e.screen_rect.x - row[2].screen_rect.x) < 4 and 0 <= e.screen_rect.y - row[2].screen_rect.y < 100), key=lambda e: e.screen_rect.y)
        return dict(zip("MN", row)) | dict(zip("RQP" if head.name == "PLLM" else "PQR", outs))

    def set_pll(self, sysclk: float) -> str:
        lab = next(e for e in self.els("label") if re.fullmatch(r"PLL1? Source Mux", e.name))
        src = next((n for n in ("HSE", "HSI", "CSI", "MSIS", "MSI") if self.mux_radio(lab, n) and self.mux_radio(lab, n).checked_state == "true"), "")
        box = next(iter(self.els("text", where=lambda e: e.value == src)), None)
        rate = box and self.near(box, "text", (-150, -50), (-9, 9))
        rc = next((e for e in self.els("label") if e.name == f"{src} RC"), None)
        rate = rate or (rc and self.near(rc, "text", (-20, 20), (10, 40)))
        msi = next((e for e in self.els("label", name="MSIS") if (c := self.near(e, "combo box", (-20, 20), (10, 30))) and c.value.isdigit()), None)
        mhz = float(rate.value) if rate else float(self.near(msi, "combo box", (-20, 20), (10, 30)).value) / 1000 if src == "MSIS" and msi else 0.0
        if not mhz:
            raise PlanError(f"The frequency of the PLL source {src or '(none chosen)'} was not found.")
        out = "R" if self.family.startswith("STM32U5") else "P"
        choice = pll_dividers(mhz, sysclk, self.family, out)
        if choice is None:
            raise PlanError(f"No PLL1 dividers give {sysclk:g} MHz from {src} {mhz:g} MHz.")
        changed = False
        for letter in ("M", "N", *(x for x in "PQR" if x != out), out):
            if letter not in choice:
                continue
            at = self.pll1().get(letter)
            if at is None:
                raise PlanError(f"PLL1 divider {letter} is not on screen.")
            if "enabled" not in at.states or same_value(at.value.strip("/Xx "), str(choice[letter])):
                continue
            self.pick(at, at.value[:2] + str(choice[letter]))
            self.guard()
            changed = True
        self.settle(0.1)
        return "applied" if changed else "already_set"

    @property
    def family(self) -> str:
        return self._win.title.rsplit(":", 1)[-1].strip()

    def check_hclk(self, val: str) -> str:
        if not self.wait(lambda: abs((self.real_hclk() or 0) - float(val)) < 0.01, 1.5):
            raise PlanError(f"HCLK is {self.real_hclk()} instead of {val}.")
        return "already_set"

    def sysclk_box(self) -> UIElement | None:
        """Under its name, or above it on U5."""
        lab = self.els("label", name="SYSCLK (MHz)")
        return (self.near(lab[0], "text", (-20, 20), (8, 45)) or self.near(lab[0], "text", (-20, 20), (-45, -8))) if lab else None

    def real_hclk(self) -> float | None:
        """HCLK computed from SYSCLK and the prescalers on screen."""
        box = self.sysclk_box()
        if not box:
            return None
        value = float(box.value)
        for name in ("D1CPRE Prescaler", "AHB Prescaler", "HPRE Prescaler"):
            for at in self.els("label", name=name):
                combo = self.near(at, "combo box", (-20, 20), (8, 45))
                if combo:
                    value /= float(combo.value.strip("/ "))
        return value

    def check_sysclk(self, val: str) -> str:
        at = self.sysclk_box()
        if not at or not same_value(at.value, val):
            raise PlanError(f"SYSCLK shows {at.value if at else 'nothing'} instead of {val}.")
        return "already_set"

    def fix_apb(self) -> str:
        """Entering the dividers by hand leaves the APB buses at HCLK, on H7 far above their limit."""
        done = "already_set"
        for lab in self.els("label", where=lambda e: re.fullmatch(r"[\d.]+ MHz max", e.name) is not None):
            combo = self.near(lab, "combo box", (-100, -40), (-16, 16))
            hclk = self.real_hclk()
            if not combo or not hclk or "enabled" not in combo.states:
                continue
            fits = [i for i in combo.combo_items if hclk / float(i.strip("/ ")) <= float(lab.name.split()[0])]
            if fits and hclk / float(combo.value.strip("/ ")) > float(lab.name.split()[0]):
                self.pick(combo, min(fits, key=lambda i: float(i.strip("/ "))))
                self.guard()
                done = "applied"
        self.settle(0.1)
        return done

    def clock_issues(self) -> str:
        """CubeMX saves a tree with red boxes without a word; say so."""
        red = lambda: any("enabled" in b.states for b in self.els("push button", name="Resolve Clock Issues"))  # noqa: E731
        if not self.wait(lambda: not red(), 1.5):  # the button goes grey a moment after the last value
            if self.mend_units() and self.wait(lambda: not red(), 1.5):
                return "applied"
            raise PlanError("The clock tree still has a value out of range (red box; 'Resolve Clock Issues' is active).")
        return "already_set"

    def osc_field(self, osc: str) -> UIElement | None:
        box = self.els("text", where=lambda e: e.value == osc)
        return self.near(box[0], "text", (-150, -50), (-9, 9)) if box else None

    def mend_units(self) -> bool:
        """Now and then CubeMX 6.18 loses the unit of the input frequencies by itself when the clock page opens:
        8 MHz becomes 8 Hz and 32.768 kHz becomes 0.03277 (seen on an F429 and a U575). True when something was repaired."""
        mended = False
        at = self.osc_field("HSE")
        # ponytail: a frequency with more than three digits is shown rounded, so it is left to the plan's hse=
        if at and "enabled" in at.states and re.fullmatch(r"0?\.0000\d*", at.value.strip()) and len(f"{float(at.value) * 1e6:.6g}".replace(".", "")) <= 3:
            self.type_into(at, f"{float(at.value) * 1e6:.6g}")
            self.guard({"automatic clock issues solver": "No"})
            mended = True
        mended = self.mend_lse() or mended
        if mended:
            self.c._plan_run["failed"].append({"step": "clock input frequencies", "why": f"CubeMX lost their unit after: {self.receipts[-1]['step'] if self.receipts else 'opening the page'}"[:200], "solved": "typed again"})
        return mended

    def mend_lse(self) -> bool:
        """The box is locked for a crystal and 'reset clock' makes it worse; in bypass mode it takes the right value."""
        at = self.osc_field("LSE")
        if at is None or not re.fullmatch(r"0?\.0\d*", at.value.strip()):  # 0.03277, and 0.00003 when it happened twice
            return False
        key = "Low Speed Clock (LSE)"
        self.open_page("RCC")
        found = self.mode_controls(key)
        was = found[0].value if found else ""
        if not was or norm(was) == "disable":
            return False
        self.one_setting(key, "BYPASS Clock Source")
        self.tab("Clock Configuration")
        self.guard({"automatic clock issues solver": "No"})
        if at := self.wait(lambda: self.osc_field("LSE")):
            self.type_into(at, "32.768")
        self.open_page("RCC")
        self.one_setting(key, was)
        self.tab("Clock Configuration")
        self.guard({"automatic clock issues solver": "No"})
        return bool((at := self.wait(lambda: self.osc_field("LSE"))) and same_value(at.value, "32.768"))

    # -- errors CubeMX only paints -----------------------------------------------------------
    @staticmethod
    def pink(img: Any, box: tuple[int, int, int, int]) -> bool:
        """CubeMX's error colour (a small cross, or the text of a bad value) inside ``box``."""
        raw = img.crop(box).tobytes()
        return sum(r > 225 and r - g > 30 and b - g > 15 for r, g, b in zip(raw[::3], raw[1::3], raw[2::3])) >= 4

    def param_tab_box(self) -> tuple[int, int, int, int]:
        """Where 'Parameter Settings' of the open page is painted; it has a cross when one of its rows has."""
        tab = next(iter(self.els("page tab", name="Parameter Settings")), None)
        return (tab.window_rect.x + 2, tab.window_rect.y + 2, tab.window_rect.right, tab.window_rect.bottom - 2) if tab else (0, 0, 1, 1)

    def check_errors(self, pages: list[str]) -> str:
        """A value out of range is saved without a word; only a pink cross on the tab tells."""
        self.settle(0.1)
        self._win = self.win
        img = self.picture()
        tabs = {e.name: e.window_rect for e in self.els("page tab") if e.name in ("Pinout & Configuration", "Clock Configuration", "Project Manager")}
        wrong = [n for n, r in tabs.items() if self.pink(img, (r.x + 20, r.y + 2, r.x + r.width // 2, r.bottom - 2))]
        if not wrong:
            return "ok"
        if "Clock Configuration" in wrong:
            self.tab("Clock Configuration")
            self.guard({"automatic clock issues solver": "No"})
            if self.mend_units():
                return self.check_errors(pages)
        if wrong[0] != "Pinout & Configuration":
            raise PlanError(f"CubeMX marks a value as wrong (pink cross) on the tab {' and '.join(wrong)}.")
        bad = []
        for ip in dict.fromkeys([*reversed(pages), "RCC"]):  # the clock changes values on the RCC page
            try:
                self.open_page(ip)
            except PlanError:
                continue
            self.settle(0.15)
            for down in range(4):
                img, rows = self.picture(), self.els("table cell", where=lambda e: e.col_header == "A" and e.row_label != "")
                values = {e.row_label: e.value or e.name for e in self.els("table cell", where=lambda e: e.col_header == "B")}
                for row in rows:  # a wrong value may be no more than the cross: then there is no cell to read
                    r = row.window_rect
                    if self.pink(img, (r.right + 1, r.y + 2, r.right + r.width - 4, r.bottom - 2)):
                        bad.append(f"{self.page()}: {row.row_label} = {values.get(row.row_label) or '(empty)'}")
                if not rows or down == 3 or not self.pink(img, self.param_tab_box()):
                    break
                self.w.scroll(rows[0].screen_rect.center_x, rows[0].screen_rect.center_y, "down", 4)
                self.settle(0.15)
        raise PlanError("CubeMX marks a value as wrong (pink cross): " + ("; ".join(dict.fromkeys(bad)) or "look for the pink cross in the peripheral list") + ".")

    # -- project -----------------------------------------------------------------------------
    def op_new(self, step: dict[str, Any]) -> None:
        self.do(f"new {step['target']}", lambda: self.new_project(step["target"].upper(), {norm(k): v for k, v in step["opts"]}))

    def new_project(self, part: str, opts: dict[str, str]) -> str:
        self._db = None
        self._widened = False
        here = self._win.title
        if part[:9] in here and ("untitled" in here.lower() and self.c._plan_untitled
                                 or self.target and Path(self.target).exists() and Path(self.project_path() or ".").resolve() == Path(self.target).resolve()):
            return "already_set"  # the same plan sent again continues where it stopped
        if not any(str(d["title"]).startswith("New Project") for d in self.dialogs()):
            self.keys("ctrl", "n")
        # CubeMX starts a 44 MB catalogue download each time; declining it opens the selector at once.
        started = time.monotonic()
        end, again = started + 30, started + 4
        while True:
            self._last.clear()
            titles = [str(d["title"]) for d in self.dialogs()]
            if titles and titles[-1].startswith("New Project"):
                break
            if titles and titles[-1] in _REFRESH:
                hit = next((b for b in self.els("push button", title=titles[-1]) if norm(b.name) == _REFRESH[titles[-1]] and "enabled" in b.states), None)
                if hit:
                    self.click(hit)
            elif titles and titles[-1]:
                self.guard(_REFRESH)  # one of those may have come up since
            elif not titles and time.monotonic() > again:
                self.keys("ctrl", "n")  # nothing at all opened: the key press was lost
                again = end
            if time.monotonic() > end:
                raise PlanError(f"The chip selector did not open; open windows: {titles}")
            time.sleep(0.05)
        title = titles[-1]
        search = self.wait(lambda: self.els("combo box", "text", name="PN_search", title=title), 10.0)
        if not search:
            raise PlanError("The chip selector has no part number box.")

        def row() -> UIElement | None:
            hits = [e for e in self.els("table cell", title=title) if e.name.upper() == part and "Commercial" in e.col_header]
            return hits[0] if hits else None

        for _ in range(3):  # a refresh window that opens late swallows the keys
            if (titles := [str(d["title"]) for d in self.dialogs()]) and titles[-1] in _REFRESH:
                self.guard(_REFRESH)
            r = search[0].screen_rect
            self.w.click(r.x + 40, r.center_y)
            self.keys("ctrl", "a")
            self.w.type_text(part)
            if self.wait(row, 4.0):
                break
        else:
            near = sorted({e.name for e in self.els("table cell", "list item", title=title) if e.name.upper().startswith(part[:9])})
            raise PlanError(f"{part} is not in the chip list. Similar: {near[:8]}")
        if self.els("list item", title=title):
            self.keys("escape")
            self.settle(0.05)
        hit = self.wait(row, 2.0)
        self.click(hit)
        start = self.wait(lambda: [b for b in self.els("push button", name="Start Project", title=title) if "enabled" in b.states], 6.0)
        if not start:
            raise PlanError("Start Project stayed greyed out after choosing the chip.")
        self.click(start[0])
        self.c._plan_untitled = self._win.title or "-"  # still the old project's title until this one has loaded
        asked = {"memory protection unit": "Yes" if norm(opts.get("mpu", "")) in ON else "No"} if "mpu" in opts else {}
        end = time.monotonic() + 60
        while time.monotonic() < end:
            snap = self.look()
            open_ = [w for w in snap.windows if w.get("is_dialog")]
            if not open_ and any(e.name == "FindPeripheralComboBox" for e in snap.elements):
                break
            if open_ and open_[-1]["title"] and not str(open_[-1]["title"]).startswith("New Project"):
                self._win = self.win
                if not self.trustzone(str(open_[-1]["title"]), opts.get("trustzone", "")):
                    self.guard(asked)
            time.sleep(0.05)
        else:
            raise PlanError("The new project did not finish loading.")
        self.settle(0.2)
        self._win = self.win
        if part[:9] not in self._win.title:
            raise PlanError(f"The open project is {self._win.title!r}, not {part}.")
        self.c._plan_untitled = "-"
        self.c._plan_pages, self.c._plan_seen, self.c._plan_failed, self.c._plan_learned = [], [], [], []
        return "applied"

    def trustzone(self, title: str, choice: str) -> bool:
        els = self.look(title).elements
        if not any("trustzone" in norm(e.name) for e in els) and "trustzone" not in norm(title):
            return False
        if not choice:
            return False
        want = "with trustzone" if norm(choice) in ON else "without trustzone"
        radio = next((e for e in els if e.role == "radio button" and e.name.lower().startswith(want)), None)
        button = next((e for e in els if e.role == "push button" and norm(e.name) == ("ok" if radio else ("yes" if want[4] == " " else "no"))), None)
        if radio:
            self.click(radio)
        if button:
            self.click(button)
        return bool(radio or button)

    def op_save(self, step: dict[str, Any]) -> None:
        self.do(f"save {step['target']}", lambda: self.save(step["target"]))
        if self.receipts[-1]["status"] != "applied":
            return
        failed = [r["step"] for r in self.receipts if r["status"] == "not_applied"]  # already reported
        key = lambda s: f"{s['kind']} {s['target'].split('=')[0].strip()}".strip()  # noqa: E731
        kinds = ("pin", "irq", "dma", "task", "queue", "clock")
        latest = {key(s): s for s in self.steps if s["kind"] in kinds}
        earlier = {key(s): s for s in self.c._plan_seen if s["kind"] in kinds and key(s) not in latest}

        def wrong(among: dict[str, dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
            props = parse_ioc_file(Path(step["target"]))
            return [(s, why) for k, s in among.items() if (why := not_in_file(props, s)) and not any(re.match(re.escape(k) + r"\b", d) for d in failed)]

        if missing := wrong(latest):
            # A click can be lost although the screen shows it; the file has the last word.
            for s, _ in missing:
                if s["kind"] == "irq":  # the box is ticked on screen, so tick it afresh
                    self.op_irq({**s, "target": s["target"].split("=")[0] + "=off", "opts": [o for o in s["opts"] if norm(o[0]) == "context"]})
                getattr(self, "op_" + s["kind"])(s)
            self.do(f"save {step['target']} (again)", lambda: self.save(step["target"]))
            for s, why in wrong(latest):
                self.receipts.append({"step": s["line"], "status": "not_applied", "message": f"{why}, although the screen shows it. Send the line and the save line again."})
        if not self.stuck():
            self.finish_run(parse_ioc_file(Path(step["target"])))
        for s, why in wrong(earlier):  # may have been changed on purpose since: say it, never undo it
            self.receipts.append({"step": f"{s['line']} ({why})", "status": "differs"})

    def stuck(self) -> bool:
        """Saved, but something still fails that points to CubeMX and not to the plan. In a long session with large projects
        it can stop updating its own pages; opening the saved file again is the cure (once per plan)."""
        if self.c._plan_reopened or not self.target:
            return False
        whys = [f["why"] for f in self.c._plan_failed if not f.get("old")] + [r.get("message", "") for r in self.receipts if r["status"] == "not_applied"]
        saved = next((r["status"] == "applied" for r in reversed(self.receipts) if r["step"].startswith("save ")), False)
        return saved and any(_STUCK.search(w) for w in whys)

    def op_reopen(self, step: dict[str, Any]) -> None:
        def go() -> str:
            got, _ = self.c._project_load_ioc(step["target"], timeout_sec=60.0)
            self.w._left = None  # the controller moved the pointer itself
            if got.get("status") == "needs_user_decision":
                raise NeedsDecision(got)
            if got["status"] != "applied":
                raise PlanError(got.get("message", "The project could not be opened again."))
            self.wait(lambda: Path(step["target"]).name in self.win.title and not self.dialogs(), 30.0, 0.1)
            self.settle(0.3)
            self._win, self._widened = self.win, False
            return "applied"

        self.do("open the saved project again", go)

    def save(self, target: str) -> str:
        path = Path(target)
        if path.suffix.lower() != ".ioc" or path.parent.name != path.stem:
            raise PlanError("CubeMX always saves as <Name>/<Name>.ioc: give a path like C:/work/demo/demo.ioc.")
        self.tab("Pinout & Configuration")
        before = path.stat().st_mtime_ns if path.exists() else 0
        opened = re.search(r"STM32CubeMX (.*?)\*?: ", self._win.title + " ")
        titled = opened and opened[1] == path.name
        self.keys("ctrl", "s")
        box = self.wait(lambda: [d for d in self.dialogs() if "Save Project As" in str(d["title"])], 0.4 if titled else 5.0)
        if box:
            if before:
                self.keys("escape")
                raise PlanError(f"{path} already exists and is another project; choose a new name.")
            field = next(e for e in self.els("text", title="Save Project As"))
            self.type_into(field, str(path.parent))
        elif not titled:
            raise PlanError(f"The open project already has its own file ({self.win.title}); it was saved there, not as {path}.")
        self.guard()
        if not self.wait(lambda: path.exists() and path.stat().st_mtime_ns != before and len(self.look().windows) >= 1, 10.0, 0.05):
            raise PlanError(f"CubeMX did not write {path}.")
        self._win = self.win
        self.c._plan_untitled = ""
        self.c._active_ioc_path = str(path)
        self.c.decision_gate.set_project_ioc(str(path))
        for subject, chosen in self.choices:
            self.c.decision_gate.record_practice(subject, chosen)
        self.choices.clear()
        return "applied"

    def op_generate(self, step: dict[str, Any]) -> None:
        def go(supply: bool = True) -> str:
            got, _ = self.c._project_generate(ioc_path="", timeout_sec=180.0)
            self.w._left = None  # the controller moved the pointer itself
            if got.get("status") == "needs_user_decision":
                if _WRONG_VALUES.search(text := str(got.get("evidence", ""))):  # code from wrong values is of no use to anyone
                    self.c.decision_gate.cancel_pending("Answered No by the server: CubeMX listed wrong values.")
                    self.guard({_WRONG_VALUES.pattern: "No"})
                    where = re.findall(r"\[([^]]+)\]", text.rpartition("values")[2])
                    raise PlanError(f"Not generated: CubeMX says that values are missing or wrong in {', '.join(where) or 'this project'}. Correct them first.")
                gate = self.c.decision_gate
                if supply and "SMPS must be enabled" in text and gate.practice and in_practice_folder(self.project_path()):
                    gate.cancel_pending("Practice project: the AI chose SMPS and generates again.")
                    self.guard({"SMPS must be enabled": "No"})
                    self.op_set(parse_plan("PWR: Power Regulator=SMPS")[0])
                    gate.record_practice("Power supply of the chip (CubeMX warned that SMPS is off)", "SMPS")
                    return go(supply=False)
                raise NeedsDecision(got)
            if got["status"] != "applied":
                raise PlanError(got.get("message", "The code was not generated."))
            return "applied"

        self.do("generate", go)

    def op_toolchain(self, step: dict[str, Any]) -> None:
        self.do(f"toolchain {step['target']}", lambda: self.set_toolchain(step["target"]), step)

    def set_toolchain(self, name: str) -> str:
        self.tab("Project Manager")
        self.settle(0.1)
        box = lambda: next((e for e in self.els("combo box") if any("cmake" in norm(i) for i in e.combo_items or [])), None)  # noqa: E731
        at = self.wait(box, 3.0)
        if not at:
            raise PlanError("The Toolchain / IDE list is not on screen.")
        if norm(at.value) == norm(name):
            return "already_set"
        choice = at.combo_items[best(at.combo_items, name)]
        self.pick(at, choice)
        self.guard()
        if not self.wait(lambda: (now := box()) and norm(now.value) == norm(choice), 1.5):
            raise PlanError(f"The toolchain did not become {choice}.")
        return "applied"

    def op_build(self, step: dict[str, Any]) -> None:
        """Compile what was generated; one error or warning is enough to say 'not clean'."""
        if any(r["step"] == "generate" and r["status"] == "not_applied" for r in self.receipts):
            raise PlanError("Not compiled: the code was not generated.")

        def go() -> str:
            try:
                got = build.compile_project(Path(self.project_path()).parent)
            except ValueError as exc:
                raise PlanError(str(exc)) from exc
            self.built = got
            if not got["ok"]:
                raise PlanError(f"{got['errors']} errors, {got['warnings']} warnings: " + " | ".join(f"{f['kind']} {f['where']} {f['what']}".replace("  ", " ") for f in got["found"][:12]))
            return "applied"

        self.do("build", go)

    # -- running -----------------------------------------------------------------------------
    def do(self, name: str, action: Callable[[], str], redo: dict[str, Any] | None = None) -> None:
        """One step with its receipt; ``redo`` is the plan step that does just this, for a second try."""
        t0 = time.perf_counter()
        rec: dict[str, Any] = {"step": name}
        entry: dict[str, Any] = {}
        self.c._plan_run["steps"] += 1
        try:
            tries = [redo is None, True]
            while tries:
                final = tries.pop(0)
                try:
                    rec["status"] = action()
                    if rec.pop("message", None):
                        rec["step"] += " (second try)"
                        entry["solved"] = "tried again at once"
                    break
                except Interrupted:
                    tries.insert(0, final)
                except PlanError as exc:
                    if "message" not in rec:
                        entry = self.note_failure(name, str(exc))
                    rec["status"], rec["message"] = "not_applied", str(exc)
                    if final or _HOPELESS.search(str(exc)):
                        break
                    self.settle(0.3)
                    if self.els("list item"):  # a list left open would take the next click
                        self.keys("escape")
            if redo:
                self.remember(rec, redo, entry)
        except NeedsDecision:
            rec["status"] = "needs_user_decision"
            raise
        except Busy:
            rec["status"] = "waiting"
            raise
        finally:
            rec["ms"] = round((time.perf_counter() - t0) * 1000)
            self.receipts.append(rec)
        if rec["status"] == "not_applied" and name.startswith("new "):
            raise PlanError(rec["message"])

    # -- learning ----------------------------------------------------------------------------
    def note_failure(self, name: str, why: str) -> dict[str, Any]:
        """For the log: what failed at first. Labels and paths are the user's and stay out of it."""
        name = re.sub(r"(?i)(label=).*", r"\1...", name)
        entry = {"step": name[:120], "why": "" if "label=" in name.lower() else why[:200]}
        if not name.startswith("save ") and not self._second_round:
            self.c._plan_run["failed"].append(entry)
        return entry

    def remember(self, rec: dict[str, Any], redo: dict[str, Any], entry: dict[str, Any]) -> None:
        if rec["status"] == "not_applied":
            self.c._plan_failed.append({"step": rec["step"], "why": rec["message"], "redo": redo, "tried": bool(self._second_round), "log": entry})
            return
        if redo["kind"] != "set":
            return
        key, val = redo["opts"][0]
        if self._second_round == "one setting":  # failed twice in its place and works now: it was too early
            self.c._plan_learned.append(rules.late(redo["target"], key))
            return
        for f in [f for f in self.c._plan_failed if f.get("old")]:  # the AI's own correction, a call later
            rule = rules.reworded(f, redo["target"], key, val)
            if rule is not None:
                self.c._plan_failed.remove(f)
                self.c._plan_learned += [rule] if rule else []
                f["log"]["solved"] = "the AI sent it differently" if rule else "the AI sent it again"

    def second_round(self, over: Callable[[], bool]) -> bool:
        """Before the save: once more what failed, now that the rest of the plan is in place."""
        while f := next((f for f in self.c._plan_failed if not f.get("old") and not f["tried"] and not _HOPELESS.search(f["why"])), None):
            if over():
                return False
            n, self._second_round = len(self.receipts), "one setting" if f["redo"]["kind"] == "set" and len(f["redo"]["opts"]) == 1 else "a line"
            try:
                getattr(self, "op_" + f["redo"]["kind"])(f["redo"])
            except PlanError as exc:
                self.receipts.append({"step": f["step"], "status": "not_applied", "message": str(exc)})
            finally:
                self._second_round = ""
            line = [x for x in self.c._plan_failed if x["redo"] is f["redo"] and not x["tried"]]  # one line, several receipts
            self.c._plan_failed = [x for x in self.c._plan_failed if x not in line]
            names = {x["step"] for x in line}
            before = [r for r in self.receipts[:n] if r["step"] in names and r["status"] == "not_applied"]
            if any(r["status"] == "not_applied" for r in self.receipts[n:]):
                if before:  # said already
                    del self.receipts[n:]
                if not any(x["tried"] for x in self.c._plan_failed if x["step"] == f["step"]):
                    self.c._plan_failed.append({**f, "tried": True})
                continue
            for r in self.receipts[n:]:
                r["step"] += " (second try, at the end)"
            for r in before:
                self.receipts.remove(r)
            for x in line:
                x["log"]["solved"] = "worked after the rest of the plan"
        return True

    def finish_run(self, props: dict[str, str]) -> None:
        """The project is saved: keep what was learned and write the log line."""
        self.learned += rules.keep(self.c._plan_learned, props)
        run, now = self.c._plan_run, time.monotonic()
        still = {r["step"] for r in self.receipts if r["status"] == "not_applied"}
        for f in run["failed"] if self.c._plan_reopened else []:
            if not f.get("solved") and f["step"] not in still:
                f["solved"] = "worked after the project was opened again"
        rules.log({"date": time.strftime("%Y-%m-%d %H:%M"), "chip": props.get("Mcu.CPN", ""), "cubemx": props.get("MxCube.Version", ""), "steps": run["steps"],
                   "seconds": round(run["seconds"] + now - self._mark), "calls": run["calls"], "failed": run["failed"], "learned": self.learned[:]})
        self._mark = now
        self.c._plan_learned, self.c._plan_run = [], new_run()

    def run(self, text: str, budget: float = 45.0) -> bool:
        """Do the plan; False when the time is up first ('continue' does the rest, also after a question)."""
        self._mark = time.monotonic()
        self.c._plan_run["calls"] += 1
        try:
            return self._run(text, budget)
        except Busy:
            self.busy = True
            return False
        finally:
            self.c._plan_run["seconds"] += time.monotonic() - self._mark

    def _run(self, text: str, budget: float) -> bool:
        if norm(text) == "continue":
            if not self.c._plan_rest:
                raise PlanError("Nothing to continue; send a plan.")
            steps, self.target = self.c._plan_rest
        else:
            steps = parse_plan(text)
            practice = any(s["kind"] == "practice" for s in steps)
            steps = [s for s in steps if s["kind"] != "practice"]
            self.target = next((s["target"] for s in steps if s["kind"] == "save"), "")
            for f in self.c._plan_failed:
                f["old"] = True  # the AI decides about those; a second try belongs to its own plan
            chip = next((s["target"] for s in steps if s["kind"] == "new"), "") or self.win.title.rsplit(":", 1)[-1].strip()
            steps = rules.apply(steps, chip)
            self.c._plan_all, self.c._plan_reopened = [s for s in steps if s["kind"] not in ("new", "lesson")], False
        self.steps = steps
        self._win = self.win
        if not self.c._ensure_swing_observer([self._win]):
            raise PlanError("The Swing observer could not attach to CubeMX.")
        if norm(text) != "continue" and practice:
            if not in_practice_folder(self.target or self.project_path()):
                raise PlanError("'practice on' only works for a project saved inside a folder called 'practice'.")
            self.c.decision_gate.practice = True
        self.w.main = self._win
        self.c._plan_rest = (steps, self.target)
        started = time.monotonic()
        self.w.focus_window(self._win.hwnd)
        time.sleep(0.1)
        self.wait(lambda: not [d for d in self.dialogs() if not d["title"]], 30.0, 0.1)  # a project still loading
        self._win = self.win
        open_ = [d["title"] for d in self.dialogs()]
        if open_ and not (steps and steps[0]["kind"] == "new" and open_[-1] in _REFRESH):
            self.guard()  # an answered question may let a new project load
            self.wait(lambda: not self.dialogs(), 30.0, 0.1)
            self.settle(0.2)
            self._win = self.win
        for i, step in enumerate(steps):
            self.c._plan_rest = (steps[i:], self.target)
            if i and time.monotonic() - started > budget:
                return False
            if step["kind"] == "save" and not self.second_round(lambda: time.monotonic() - started > budget):
                return False
            if step["kind"] == "save":
                self.do("check values", lambda: self.check_errors(self.c._plan_pages))
            entry: dict[str, Any] = {}
            tries = [step["kind"] == "new", True]
            while tries:
                final = tries.pop(0)
                n = len(self.receipts)
                try:
                    getattr(self, "op_" + step["kind"])(step)
                    if entry:
                        entry["solved"] = "tried again at once"
                    break
                except Interrupted:
                    tries.insert(0, final)
                except PlanError as exc:
                    if self.receipts and self.receipts[-1].get("message") == str(exc):
                        break
                    entry = entry or self.note_failure(step["line"], str(exc))
                    if not final and not _HOPELESS.search(str(exc)):  # a page that did not open, mostly
                        del self.receipts[n:]
                        self.settle(0.3)
                        continue
                    self.receipts.append({"step": step["line"], "status": "not_applied", "message": str(exc)})
                    if step["kind"] in ("set", "pin"):
                        self.c._plan_failed.append({"step": step["line"], "why": str(exc), "redo": step, "tried": False, "log": entry})
            if step["kind"] == "new" and self.receipts and self.receipts[-1]["status"] == "not_applied":
                break  # everything after this would land in the wrong project
            if step["kind"] == "save" and self.stuck():
                again = {"kind": "reopen", "target": step["target"], "opts": [], "line": "open the saved project again and check every line", "rank": 0}
                self.c._plan_reopened, self.c._plan_failed = True, []
                self.c._plan_rest = ([again, *self.c._plan_all], self.target)
                return False
        else:
            if not self.second_round(lambda: time.monotonic() - started > budget):
                self.c._plan_rest = ([], self.target)
                return False
        self.c._plan_rest = None
        return True

    def op_lesson(self, step: dict[str, Any]) -> None:
        def go() -> str:
            path = self.project_path()
            try:
                lessons.learn({norm(k): v for k, v in step["opts"]}, self.c._plan_failures, parse_ioc_file(Path(path)) if path else {})
            except ValueError as exc:
                raise PlanError(str(exc)) from exc
            return "applied"

        self.do("lesson", go)


def not_in_file(props: dict[str, str], step: dict[str, Any]) -> str:
    """Why the saved file contradicts this step ('' when it does not). Defaults are not written, so
    only things CubeMX always writes are looked at."""
    kind, opts = step["kind"], {norm(k): v for k, v in step["opts"]}
    name, _, func = (x.strip() for x in step["target"].partition("="))
    if kind == "pin":
        own = {k.rsplit(".", 1)[1]: v for k, v in props.items() if re.match(rf"{re.escape(name.upper())}(?!\d)[^.]*\.", k)}
        if func and not own.get("Signal"):
            return f"{name} has no function in the saved file"
        if func.upper().startswith("GPIO_") and "EXTI" not in func.upper() and norm(own["Signal"]) != norm(func):
            return f"{name} is {own['Signal']} in the saved file"
        if "label" in opts and own.get("GPIO_Label", "").split(" [")[0] != opts["label"]:
            return f"{name} has the label {own.get('GPIO_Label', '')!r} in the saved file"
    elif kind == "irq" and norm(func or "on") in ON:
        lines = {k: v for k, v in props.items() if re.match(r"NVIC\d?\..*_IRQn$", k) and v.startswith("true")}
        exti = re.fullmatch(r"(?i)exti\s*(?:line)?\s*(\d+)", name)
        if exti:
            hits = [v for k, v in lines.items() if (m := re.search(r"EXTI(\d+)(?:_(\d+))?_", k)) and int(m[2] or m[1]) <= int(exti[1]) <= int(m[1]) or
                    (m and int(m[1]) <= int(exti[1]) <= int(m[2] or m[1]))]
        else:
            words = [w for w in re.findall(r"[A-Z0-9]{2,}", name.upper()) if w not in ("GLOBAL", "INTERRUPT", "INTERRUPTS", "THE", "ON", "GO", "THROUGH", "LINE")]
            hits = [v for k, v in lines.items() if any(w in k.upper() for w in words)]
        if not hits:
            return f"the interrupt {name!r} is not on in the saved file"
        if "priority" in opts and not any(v.split(":")[1:2] == [opts["priority"]] for v in hits):
            return f"the interrupt {name!r} does not have priority {opts['priority']} in the saved file"
    elif kind == "dma" and not any(k.startswith("Dma.") and norm(name) in norm(k + v) for k, v in props.items()):
        return f"there is no DMA request {name} in the saved file"
    elif kind in ("task", "queue") and not any(k.startswith("FREERTOS.") and re.search(rf"\b{re.escape(name)}\b", v) for k, v in props.items()):
        return f"there is no {kind} {name} in the saved file"
    elif kind == "clock":
        for key, line in (("hclk", "RCC.HCLKFreq_Value"), ("sysclk", "RCC.SYSCLKFreq_VALUE")):
            want = re.sub(r"(?i)\s*mhz", "", opts.get(key, ""))
            if want and line in props and abs(float(props[line]) - float(want) * 1e6) > 1:
                return f"{key.upper()} is {float(props[line]) / 1e6:g} MHz in the saved file"
    return ""


def ioc_lines(props: dict[str, str], steps: list[dict[str, Any]]) -> list[str]:
    """What the saved file says about the things the plan touched."""
    heads = {"RCC.SYSCLKFreq_VALUE", "RCC.HCLKFreq_Value", "RCC.SYSCLKSource", "RCC.PLLSourceVirtual", "RCC.HSE_VALUE", "RCC.RTCClockSelection"}
    starts = tuple(
        t for s in steps for t in (
            [f"{s['target'].split('=')[0].strip().upper()}{c}" for c in ".-("] if s["kind"] == "pin"
            else [f"{s['target'].upper()}.", f"VP_{s['target'].upper()}_"] if s["kind"] == "set" and s["target"].upper() != "RCC"
            else ["FREERTOS."] if s["kind"] in ("task", "queue") else ["Dma."] if s["kind"] == "dma" else []
        )
    )
    owners = "|".join(re.escape(s["target"].upper()) for s in steps if s["kind"] == "set")
    signal = re.compile(rf"(S_)?({owners})_") if owners else None  # the pins a peripheral landed on
    noise = re.compile(r"IPParameters|GPIOParameters|^VP_.*\.Signal$|^NVIC\d?\.SecureFault|\.Locked$|(BusFault|DebugMonitor|HardFault|MemoryManagement|NonMaskableInt|PendSV|SVCall|UsageFault|SysTick)_IRQn|^Dma\.Request|RequestParameters$")
    mine = {s["target"].upper() for s in steps if s["kind"] == "set"}
    sides = [  # which TrustZone side a peripheral is on
        f"{k}={','.join(x for x in v.split(',') if x.split(':')[0] in mine)}" for k, v in props.items()
        if re.fullmatch(r"CortexM\w+\.IPs", k)
    ]
    heads |= {f"RCC.{t}Freq_Value" for t in mine}
    if any(t.startswith("USB") for t in mine):
        heads |= {"RCC.48MHZClocksFreq_Value", "RCC.USBFreq_Value"}
    return sides + [
        f"{k}={v}" for k, v in props.items()
        if not noise.search(k) and (k in heads or (starts and k.startswith(starts)) or (signal and k.endswith(".Signal") and signal.match(v)) or (re.match(r"NVIC\d?\..*_IRQn", k) and v.startswith("true")))
    ]


#: exact fills CubeMX 6.18 uses for pins: free, power, assigned, reset/boot
_PIN_COLOURS = ((185, 196, 202), (255, 246, 204), (0, 204, 68), (187, 204, 0))
_MENU_TITLE = (226, 230, 233)
_OTHER_TABS = {"nvicsettings", "dmasettings", "gpiosettings", "userconstants"}
#: settings that stay invisible until another one is on: (page, setting) -> what to set first
_NEEDS_FIRST = {("pwr", "powerregulator"): ("Power saving mode", "on")}
_REFRESH = {
    "Download selected Files": "cancel",
    "Error during Data Refresh": "ok",
    "Problem during Download and/or Unzip of selected Files": "ok",
}
