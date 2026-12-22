"""MCP Resources, Prompts, and STM32CubeMX 6.x V2 operational guide."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import Field

from . import lessons, rules
from .models import UIElement, UIObservation, WindowInfo

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer


CUBEMX_WORKFLOW_GUIDE: str = """\
# STM32CubeMX 6.x V3 Turbo Computer-Use Operational Guide

This MCP server controls **STM32CubeMX** on Windows through an **11-tool verified UI loop**
powered by a strictly **read-only Java 21 Swing Observer** (~5–8 ms full snapshots with EDT-idle
barriers and automatic JAB fallback), designed for universal compatibility across **multimodal
vision models** and **text-only models**, with mandatory **Human-in-the-Loop (`needs_user_decision`)**
safety checkpoints.

---

## 1. The 11 V3 Turbo Tools at a Glance

1. **`session`** — Process, window, and runtime config (`action`: `status`, `launch`, `focus`, `maximize`, `restore`, `minimize`, `move_resize`, `list_windows`, `close_dialog`, `close_app`, `configure`).
2. **`observe`** — Capture scoped live UI state in ~5–8 ms (`scope`: `all`, `categories`, `mode`, `configuration`, `pinout`, `clock`, `project_manager`, `dialog`) returning Swing Observer / JAB (`eN`) + OCR (`tN`) refs, `truncated` flag, active dialogs, and optional annotated screenshot.
3. **`inspect`** — Deep read-only inspection (`kind`: `find`, `region`, `table`, `combo`, `conflicts`) for searching elements, cropping/zooming dense panes (`pinout_canvas`, `clock_canvas`), reading full Swing JTables and closed/scrolled JComboBox option lists, or listing active UI/pin/clock conflicts.
4. **`navigate`** — Switch tabs or search/open peripherals and pins (`scope`: `auto`, `tab`, `peripheral`, `pin`).
5. **`set_control`** — Semantic, **readback-verified** control editing (`action`: `auto`, `set_text`, `select_option`, `check`, `uncheck`, `toggle`, `set_context`) by label `name` or `ref`, returning an explicit verification receipt.
6. **`press`** — Activate buttons, menu items, or Swing tree paths by `ref`, visible `text`, or `path` (supports `button`, `clicks`, `modifiers`, `observe_after`).
7. **`raw_input`** — Low-level Win32 escape hatch (`kind`: `click`, `double_click`, `right_click`, `move`, `drag`, `scroll`, `type`, `keys`) for custom Java2D canvases (Pinout `Ctrl+Drag`, Clock Tree canvas, hotkeys).
8. **`project`** — Project lifecycle & verification (`action`: `new_mcu`, `new_board`, `load_ioc`, `save`, `generate`, `read_ioc`, `audit`), including TrustZone / board-default handling and pre-generate hardware audit.
9. **`wait`** — Poll until STM32CubeMX finishes loading, expected text appears, or modal dialogs clear.
10. **`decide`** — Human-in-the-Loop decision checkpoint (`action`: `status`, `answer`, `cancel`, `ask_user`).
11. **`configure`** — a whole job in one call: `configure(plan=...)`, one line per thing (`new`, `PERIPHERAL: name=value`, `pin`, `dma`, `irq`, `task`, `queue`, `clock`, `save`, `generate`). Every step is a real click, read back. The single inputs (`peripheral`, `mode`, `params`, `nvic`, `pin`, `hclk_mhz`) still work and become plan lines.

---

## 2. Verified Human-Like Loop & Truncation Rules

1. **Check / launch**: Call `session(action="status")` (and `session(action="launch")` if not running). Use `session(action="configure", ...)` to adjust `vision_mode`, `default_coord_space`, `default_overlay`, or `ocr_enabled`.
2. **Send the whole job as one plan**: `configure(plan=...)`. Do not explore first. Wrong names come back with the names on offer; resend only the lines under `not_done`, then the `save` line. `configure(plan="continue")` finishes a plan that stopped for time or for a question.
   ```
   new STM32F446RET6
   RCC: High Speed Clock (HSE)=Crystal/Ceramic Resonator
   SYS: Debug=Serial Wire
   pin PA5=GPIO_Output; label=LED
   USART2: Mode=Asynchronous; Baud Rate=57600
   dma USART2_RX; Mode=Circular
   irq USART2 global interrupt; priority=5
   clock hse=8; pll=HSE; source=PLL; hclk=180
   save C:/work/demo/demo.ioc
   ```
   Before saving, the plan looks for values CubeMX only paints pink and names them. After saving, `saved_file_says` lists what is really in the `.ioc`: check the job against it.
3. **Observe narrowly when inspecting**: Prefer scoped `observe(scope="categories"|"mode"|"configuration"|"pinout"|"clock"|"project_manager"|"dialog")` over `scope="all"` to keep responses fast and crisp.
4. **ALWAYS check `truncated`**: Whenever `observe` or `inspect` returns `"truncated": true`, do NOT assume missing elements don't exist — re-observe with a narrower `scope`, or call `inspect(kind="find"|"table"|"combo"|"region")` to inspect the exact table, dropdown, or pane completely.
5. **Edit semantically & check receipts**: Prefer `configure(...)` / `set_control(...)` over raw typing/clicking. Always verify the returned receipt `status`:
   - `applied` / `already_set`: Verified on screen via live readback — safe to proceed.
   - `not_applied` / `unverified` / `outcome_unknown`: Re-observe (`observe` / `inspect`) and retry or diagnose why the control rejected the value.
   - `ambiguous`: Disambiguate with `ref`, `panel`, or `column` (inspect the table/controls first).
   - `needs_user_decision` / `blocked`: STOP mutating immediately and follow Section 3 below!
5. **Confirm durable state**: Save (`project(action="save")`) and inspect the saved `.ioc` via `project(action="read_ioc", section=...)` or `cubemx://project/ioc`.

---

## 3. Mandatory Human-in-the-Loop (`needs_user_decision`) Protocol

STM32CubeMX frequently surfaces hardware-critical decisions (modal warning dialogs, TrustZone selection, Board default modes, SMPS vs LDO supply, missing SWD debug pins, RTOS + SysTick timebase, unrequested configuration loss, overwrite/download prompts).

- Whenever ANY tool returns `"status": "needs_user_decision"` (or `"writes_locked": true`), **all mutating tools are write-locked** until the decision is resolved.
- **NEVER guess, fabricate, or attempt to click around a pending decision.**
- **Pause immediately**, present the `question`, `evidence`, and numbered `options` clearly to the user in chat, and wait for the user's real answer.
- Once the user responds, call:
  ```
  decide(action="answer", decision_id="<id>", choice="<key>", user_words="<user's reply>")
  ```
- If a CubeMX modal dialog is open on screen and the user clicks it directly in STM32CubeMX, calling `observe()` or `decide(action="status")` automatically reconciles the closed dialog and unlocks writes (`source="direct_click"`).
- When you encounter an engineering trade-off not yet triggered by CubeMX (e.g., remapping vs disabling an existing peripheral to resolve a pin conflict), proactively pause with `decide(action="ask_user", question=..., options_csv=..., reason=..., risk=...)`.
- Inspect all pending and persisted approvals anytime via the **`cubemx://decisions`** resource.

---

## 4. Dual-Mode Operating Strategy & Coordinate Spaces

### Vision Mode (`vision_mode="on"` / `"auto"`)
- `observe` and `inspect(kind="region")` return an annotated screenshot plus structured JSON.
- Overlay modes:
  - `som` (default): Set-of-Mark numbered badges (`e1` = JAB Swing widget, `t1` = Windows OCR text anchor).
  - `grid`: 0–1000 normalized coordinate grid for dense canvases (MCU pin diagram, Clock Tree).
  - `som+grid`: both badges and grid.
  - `none`: clean screenshot without overlays.

### Text-Only Mode (`vision_mode="off"` or `--text-only`)
- Zero images are returned; rely on `observe`, `inspect(kind="find"|"table"|"combo"|"conflicts")`, `navigate`, `set_control`, `press`, `System View`, and `project(action="read_ioc")` / `cubemx://project/ioc`.

### Coordinate Spaces (for `raw_input` and `inspect(kind="region")`)
1. `normalized` **(default, recommended)**: `0..1000` along X and Y relative to the active STM32CubeMX window (`[0,0]` top-left to `[1000,1000]` bottom-right). DPI-independent.
2. `image`: pixel coordinates within the most recently captured screenshot.
3. `window`: pixel coordinates relative to the active CubeMX window origin.
4. `screen`: absolute virtual-desktop pixel coordinates across multi-monitor setups.

---

## 5. STM32CubeMX 6.x Workspace Playbook

- **New Project**: plan line `new STM32F407VGT6; trustzone=on|off`, or `project(action="new_mcu"|"new_board", ...)`. Leave TrustZone and board defaults to the user unless they already said.
- **Essential System Core Settings**:
  - `navigate(destination="SYS", scope="peripheral")` -> `set_control(name="Debug", value="Serial Wire")` so SWD stays accessible!
  - If using FreeRTOS/ThreadX, set `Timebase Source` to a spare hardware timer (e.g. `TIM6` or `TIM7`) instead of `SysTick`.
  - `navigate(destination="RCC", scope="peripheral")` -> configure HSE/LSE as required by the board.
- **Pinout View Tips**:
  - `navigate(destination="PA5", scope="pin")` highlights the exact pin on dense packages.
  - Left-click pin -> assign signal; Right-click pin -> `Enter User Label` / `Pin Reservation`.
  - `raw_input(kind="drag", modifiers="ctrl", ...)` remaps an assigned signal to a compatible blue alternate-function pin without losing peripheral parameters.
  - Pin colors: Gray (unused), Yellow (signal set, peripheral disabled), Green (active), Orange (warning), Red (conflict).
- **Clock Configuration**:
  - `navigate(destination="clock_config", scope="tab")` -> `observe(scope="clock")`.
  - Plan line: `clock hse=8; pll=HSE; source=PLL; sysclk=400; hclk=200; rtc=LSE`. It sets sources first and PLL dividers directly on H7 and U5, where typing HCLK starts a slow search that moves other dividers.
  - Use `inspect(kind="conflicts")` and `press(text="Resolve Clock Issues")` if red/pink violations remain.
- **Save, Audit & Generate**:
  - `project(action="save")` -> `project(action="audit")` -> `project(action="generate")`.
  - Always honor any `needs_user_decision` returned by pre-generate hardware audit or CubeMX warning dialogs using `decide(action="answer", ...)`.
  - Verify final configuration with `project(action="read_ioc", section="summary")` or `cubemx://project/ioc`.
"""


async def _call_off_loop(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Invoke a sync or async callable cleanly without blocking the event loop."""
    if inspect.iscoroutinefunction(func):
        return await func(*args, **kwargs)
    result = await asyncio.to_thread(func, *args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


def _unescape_java_property_value(raw: str) -> str:
    """Unescape common Java ``.properties`` escape sequences (``\\:``, ``\\=``, ``\\\\``)."""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in (":", "=", "\\", "#", "!"):
                out.append(nxt)
                i += 2
                continue
            if nxt == "t":
                out.append("\t")
                i += 2
                continue
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _extract_ioc_path_from_title(title: str) -> str:
    """Best-effort extraction of an ``.ioc`` file path from an STM32CubeMX window title."""
    if not title or ".ioc" not in title.lower():
        return ""
    try:
        from .ioc_parser import extract_ioc_path_from_title

        extracted = extract_ioc_path_from_title(title)
        if extracted:
            return extracted
    except Exception:
        pass
    match = re.search(r"([A-Za-z]:\\[^|*?\"<>]+?\.ioc)", title, flags=re.IGNORECASE)
    if match:
        candidate = match.group(1).strip()
        if Path(candidate).is_file():
            return candidate
    return ""


def _parse_ioc_file_fallback(ioc_path: Path) -> dict[str, Any]:
    """Parse an STM32CubeMX ``.ioc`` Java-properties file into a structured summary."""
    props: dict[str, str] = {}
    with ioc_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or line.startswith("#") or line.startswith("!"):
                continue
            if "=" not in line:
                continue
            key_raw, val_raw = line.split("=", 1)
            key = key_raw.strip()
            val = _unescape_java_property_value(val_raw.strip())
            if key:
                props[key] = val

    ip_entries: list[tuple[int, str]] = []
    pin_entries: list[tuple[int, str]] = []
    for k, v in props.items():
        if k.startswith("Mcu.IP") and k[6:].isdigit():
            ip_entries.append((int(k[6:]), v))
        elif k.startswith("Mcu.Pin") and k[7:].isdigit():
            pin_entries.append((int(k[7:]), v))

    ip_entries.sort(key=lambda item: item[0])
    pin_entries.sort(key=lambda item: item[0])

    enabled_peripherals = [ip for _, ip in ip_entries]
    configured_pins: list[dict[str, str]] = []
    for _, pin_name in pin_entries:
        pin_info: dict[str, str] = {"pin": pin_name}
        signal = props.get(f"{pin_name}.Signal", "")
        label = props.get(f"{pin_name}.GPIO_Label", "")
        mode = props.get(f"{pin_name}.Mode", "")
        locked = props.get(f"{pin_name}.Locked", "")
        if signal:
            pin_info["signal"] = signal
        if label:
            pin_info["label"] = label
        if mode:
            pin_info["mode"] = mode
        if locked:
            pin_info["locked"] = locked
        configured_pins.append(pin_info)

    def _first_prop(*keys: str) -> str:
        for k in keys:
            if k in props and props[k]:
                return props[k]
        return ""

    clocks: dict[str, str] = {}
    clock_keys = {
        "sysclk_hz": ("RCC.SYSCLKFreq_VALUE", "RCC.SYSCLKFreq_Value"),
        "hclk_hz": ("RCC.HCLKFreq_Value", "RCC.HCLKFreq_VALUE"),
        "apb1_hz": ("RCC.APB1Freq_Value", "RCC.APB1Freq_VALUE"),
        "apb2_hz": ("RCC.APB2Freq_Value", "RCC.APB2Freq_VALUE"),
        "hse_hz": ("RCC.HSE_VALUE", "RCC.HSE_Value"),
        "hsi_hz": ("RCC.HSI_VALUE", "RCC.HSI_Value"),
        "pll_source": ("RCC.PLLSourceVirtual", "RCC.PLLSource"),
    }
    for out_key, candidates in clock_keys.items():
        val = _first_prop(*candidates)
        if val:
            clocks[out_key] = val

    return {
        "open": True,
        "ioc_path": str(ioc_path),
        "mcu": {
            "name": props.get("Mcu.Name", ""),
            "user_name": props.get("Mcu.UserName", ""),
            "cpn": props.get("Mcu.CPN", ""),
            "family": props.get("Mcu.Family", ""),
            "package": props.get("Mcu.Package", ""),
        },
        "project": {
            "name": props.get("ProjectManager.ProjectName", ""),
            "toolchain": props.get("ProjectManager.TargetToolchain", ""),
            "firmware_package": props.get("ProjectManager.FirmwarePackage", ""),
            "cubemx_version": props.get("MxCube.Version", ""),
        },
        "clocks": clocks,
        "enabled_peripherals": enabled_peripherals,
        "configured_pins": configured_pins,
        "total_keys": len(props),
    }


def _parse_ioc_file(ioc_path: Path) -> dict[str, Any]:
    """Parse an ``.ioc`` file, preferring ``ioc_parser.summarize_ioc`` when available."""
    try:
        from .ioc_parser import summarize_ioc

        parsed = summarize_ioc(ioc_path, section="summary")
        if isinstance(parsed, dict):
            return {"open": True, **parsed}
    except Exception:
        pass

    return _parse_ioc_file_fallback(ioc_path)


def _serialize_window(win: Any) -> dict[str, Any] | None:
    """Convert a ``WindowInfo`` or dict into a JSON-serializable dict."""
    if win is None:
        return None
    if isinstance(win, WindowInfo):
        return win.to_dict()
    if isinstance(win, dict):
        return win
    if hasattr(win, "to_dict") and callable(win.to_dict):
        return dict(win.to_dict())
    return None


def _serialize_elements(raw_elements: Any) -> list[dict[str, Any]]:
    """Convert a sequence of ``UIElement`` objects or dicts into compact dicts."""
    if not isinstance(raw_elements, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_elements:
        if isinstance(item, UIElement):
            out.append(item.to_compact_dict())
        elif isinstance(item, dict):
            out.append(item)
        elif hasattr(item, "to_compact_dict") and callable(item.to_compact_dict):
            out.append(dict(item.to_compact_dict()))
    return out


async def _collect_status(controller: Any) -> dict[str, Any]:
    """Gather current STM32CubeMX window and session status from ``controller``."""
    if controller is None:
        return {
            "running": False,
            "message": "No STM32CubeMX controller is attached.",
        }

    session_fn = getattr(controller, "session", None)
    if callable(session_fn):
        try:
            result = await _call_off_loop(session_fn, action="status")
            if isinstance(result, tuple) and result and isinstance(result[0], dict):
                return result[0]
            if isinstance(result, dict):
                return result
        except Exception as exc:
            return {
                "running": False,
                "error": f"session(action='status') failed: {exc}",
            }

    for method_name in ("get_status", "get_session_status", "status"):
        method = getattr(controller, method_name, None)
        if callable(method):
            try:
                result = await _call_off_loop(method)
                if isinstance(result, dict):
                    return result
            except Exception as exc:
                return {
                    "running": False,
                    "error": f"{method_name} failed: {exc}",
                }

    status: dict[str, Any] = {}
    config = getattr(controller, "config", None)
    if config is not None and hasattr(config, "to_dict"):
        status["session_config"] = config.to_dict()

    last_obs = getattr(controller, "last_observation", None)
    if isinstance(last_obs, UIObservation):
        status.update(
            {
                "running": True,
                "screen_type": last_obs.screen_type,
                "active_window": last_obs.active_window.to_dict(),
                "window_count": len(last_obs.windows),
                "dialogs_and_popups": [
                    w.to_dict() for w in last_obs.windows if w.is_dialog or w.is_popup
                ],
                "jab_available": last_obs.jab_available,
                "jab_element_count": last_obs.jab_element_count,
                "ocr_element_count": last_obs.ocr_element_count,
                "active_ioc_path": last_obs.active_ioc_path,
            }
        )
        return status

    active_win = _serialize_window(getattr(controller, "active_window", None))
    windows_raw: list[Any] = []
    for win_method in ("list_windows", "find_windows", "get_windows"):
        fn = getattr(controller, win_method, None)
        if callable(fn):
            try:
                res = await _call_off_loop(fn)
                if isinstance(res, list):
                    windows_raw = res
                    break
            except Exception:
                pass

    serialized_windows = [w for w in (_serialize_window(x) for x in windows_raw) if w]
    if active_win is None and serialized_windows:
        active_win = serialized_windows[0]

    running = active_win is not None or bool(serialized_windows)
    status.update(
        {
            "running": running,
            "active_window": active_win,
            "window_count": len(serialized_windows),
            "active_ioc_path": str(getattr(controller, "active_ioc_path", "") or ""),
        }
    )
    if not running:
        status["message"] = (
            "STM32CubeMX window not currently detected or no observation cached yet."
        )
    return status


async def _collect_ui_tree(controller: Any) -> dict[str, Any]:
    """Gather the current cached semantic UI element tree from ``controller``."""
    if controller is None:
        return {
            "cached": False,
            "element_count": 0,
            "elements": [],
            "message": "No STM32CubeMX controller is attached.",
        }

    for method_name in ("get_cached_ui_tree", "get_ui_tree"):
        method = getattr(controller, method_name, None)
        if callable(method):
            try:
                result = await _call_off_loop(method)
                if isinstance(result, dict):
                    return result
                if isinstance(result, list):
                    elems = _serialize_elements(result)
                    return {
                        "cached": bool(elems),
                        "element_count": len(elems),
                        "elements": elems,
                    }
            except Exception as exc:
                return {
                    "cached": False,
                    "element_count": 0,
                    "elements": [],
                    "error": f"{method_name} failed: {exc}",
                }

    last_obs = getattr(controller, "last_observation", None)
    if isinstance(last_obs, UIObservation):
        summary = last_obs.to_summary_dict()
        summary["cached"] = True
        summary["element_count"] = len(last_obs.elements)
        return summary

    for attr_name in ("cached_elements", "elements"):
        raw = getattr(controller, attr_name, None)
        if isinstance(raw, (list, tuple)) and raw:
            elems = _serialize_elements(raw)
            return {
                "cached": True,
                "element_count": len(elems),
                "elements": elems,
            }

    return {
        "cached": False,
        "element_count": 0,
        "elements": [],
        "message": (
            "No UI element tree is cached yet. Call observe() on the STM32CubeMX window first."
        ),
    }


async def _collect_project_ioc(controller: Any) -> dict[str, Any]:
    """Gather a parsed summary of the currently open ``.ioc`` project."""
    if controller is not None:
        for method_name in (
            "get_project_ioc_summary",
            "get_ioc_summary",
            "read_active_ioc",
            "parse_active_ioc",
        ):
            method = getattr(controller, method_name, None)
            if callable(method):
                try:
                    result = await _call_off_loop(method)
                    if isinstance(result, dict):
                        return result
                except Exception as exc:
                    return {
                        "open": False,
                        "error": f"{method_name} failed: {exc}",
                    }

    ioc_path_str = ""
    if controller is not None:
        ioc_path_str = str(getattr(controller, "active_ioc_path", "") or "").strip()
        last_obs = getattr(controller, "last_observation", None)
        if not ioc_path_str and isinstance(last_obs, UIObservation):
            ioc_path_str = (last_obs.active_ioc_path or "").strip()
            if not ioc_path_str:
                ioc_path_str = _extract_ioc_path_from_title(last_obs.active_window.title)
        if not ioc_path_str:
            active_win = getattr(controller, "active_window", None)
            if isinstance(active_win, WindowInfo):
                ioc_path_str = _extract_ioc_path_from_title(active_win.title)

    if ioc_path_str:
        ioc_path = Path(ioc_path_str)
        if not ioc_path.is_file():
            return {
                "open": False,
                "active_ioc_path": ioc_path_str,
                "message": f"Detected .ioc path does not exist on disk: {ioc_path_str}",
            }
        try:
            return _parse_ioc_file(ioc_path)
        except Exception as exc:
            return {
                "open": False,
                "active_ioc_path": ioc_path_str,
                "error": f"Failed to parse .ioc file: {exc}",
            }

    if controller is not None:
        project_fn = getattr(controller, "project", None)
        if callable(project_fn):
            try:
                result = await _call_off_loop(project_fn, action="read_ioc", section="summary")
                if isinstance(result, tuple) and result and isinstance(result[0], dict):
                    result = result[0]
                if isinstance(result, dict):
                    if "open" not in result:
                        has_ioc = bool(result.get("ioc_path") or result.get("mcu"))
                        return {"open": has_ioc, **result}
                    return result
            except Exception:
                pass

    return {
        "open": False,
        "active_ioc_path": "",
        "message": (
            "No saved .ioc project is currently detected. Open an existing .ioc "
            "file via project(action='load_ioc') or save via project(action='save') first."
        ),
    }


async def _collect_decisions(controller: Any) -> dict[str, Any]:
    """Gather pending HITL decision state and audit summary from ``controller``."""
    empty_default: dict[str, Any] = {
        "writes_locked": False,
        "pending": None,
        "history_count": 0,
        "history": [],
        "persisted_approvals": 0,
        "ledger_path": "",
    }
    if controller is None:
        return {
            **empty_default,
            "message": "No STM32CubeMX controller is attached.",
        }

    gate = getattr(controller, "decision_gate", None)
    get_summary = getattr(gate, "get_audit_summary", None) if gate is not None else None
    if callable(get_summary):
        try:
            result = await _call_off_loop(get_summary)
            if isinstance(result, dict):
                return result
        except Exception as exc:
            return {
                **empty_default,
                "error": f"decision_gate.get_audit_summary failed: {exc}",
            }

    decide_fn = getattr(controller, "decide", None)
    if callable(decide_fn):
        try:
            result = await _call_off_loop(decide_fn, action="status")
            if isinstance(result, tuple) and result and isinstance(result[0], dict):
                result = result[0]
            if isinstance(result, dict):
                return result
        except Exception as exc:
            return {
                **empty_default,
                "error": f"decide(action='status') failed: {exc}",
            }

    return {
        **empty_default,
        "message": "Decision gate audit summary is not exposed by this controller.",
    }


def register_resources_and_prompts(server: MCPServer, controller: Any) -> None:
    """Register STM32CubeMX V2 MCP Resources (5) and Prompts (5) on ``server``.

    Resources registered:
    - ``cubemx://status`` — Live CubeMX window/session status JSON
    - ``cubemx://ui-tree`` — Cached semantic UI element tree JSON
    - ``cubemx://guide`` — Operational STM32CubeMX 6.x V2 workflow guide (Markdown)
    - ``cubemx://project/ioc`` — Parsed summary of the active ``.ioc`` project
    - ``cubemx://decisions`` — Pending HITL decision, write-lock state, and audit ledger

    Prompts registered:
    - ``new_stm32_project``
    - ``configure_peripheral``
    - ``configure_pin``
    - ``configure_clocks_and_generate``
    - ``debug_conflict``
    """

    @server.resource(
        "cubemx://status",
        name="cubemx_status",
        title="STM32CubeMX Status",
        description="Current STM32CubeMX window state, dialogs, JAB/OCR availability, and session configuration.",
        mime_type="application/json",
    )
    async def resource_status() -> str:
        data = await _collect_status(controller)
        return json.dumps(data, indent=2)

    @server.resource(
        "cubemx://ui-tree",
        name="cubemx_ui_tree",
        title="STM32CubeMX Semantic UI Tree",
        description="Current cached semantic UI element tree (JAB eN + OCR tN elements with normalized bboxes).",
        mime_type="application/json",
    )
    async def resource_ui_tree() -> str:
        data = await _collect_ui_tree(controller)
        return json.dumps(data, indent=2)

    @server.resource(
        "cubemx://guide",
        name="cubemx_workflow_guide",
        title="STM32CubeMX 6.x V2 Workflow Guide",
        description="STM32CubeMX 6.x plan format, 11-tool verified loop, tested lessons, HITL decision protocol, and dual-mode playbook.",
        mime_type="text/markdown",
    )
    def resource_guide() -> str:
        return f"{CUBEMX_WORKFLOW_GUIDE}\n---\n\n## 6. What practice on the real program taught\n\n{lessons.as_text()}\n\n## 7. What the tool learned by itself (it uses these rules without being asked)\n\n{rules.as_text()}\n"

    @server.resource(
        "cubemx://project/ioc",
        name="cubemx_project_ioc",
        title="Active STM32CubeMX .ioc Project Summary",
        description="Parsed MCU, peripheral, pinout, clock, and toolchain summary for the active .ioc file.",
        mime_type="application/json",
    )
    async def resource_project_ioc() -> str:
        data = await _collect_project_ioc(controller)
        return json.dumps(data, indent=2)

    @server.resource(
        "cubemx://decisions",
        name="cubemx_decisions",
        title="STM32CubeMX Human-in-the-Loop Decision Ledger",
        description="Pending user decision checkpoint, write-lock status, session decision history, and persisted approvals.",
        mime_type="application/json",
    )
    async def resource_decisions() -> str:
        data = await _collect_decisions(controller)
        return json.dumps(data, indent=2)

    @server.prompt(
        name="new_stm32_project",
        title="New STM32CubeMX Project",
        description="Step-by-step V2 workflow to create and initialize a new STM32CubeMX project for an MCU or ST board.",
    )
    def new_stm32_project(
        target: Annotated[
            str,
            Field(description="Exact STM32 MCU part number (e.g. STM32F407VGT6) or board name (e.g. NUCLEO-H743ZI2)."),
        ],
        mode: Annotated[
            str,
            Field(description="Selector mode: 'mcu' for MCU Selector or 'board' for Board Selector."),
        ] = "mcu",
        toolchain: Annotated[
            str,
            Field(description="Target IDE/toolchain in Project Manager (e.g. STM32CubeIDE, CMake, Makefile, MDK-ARM)."),
        ] = "STM32CubeIDE",
        hclk_mhz: Annotated[
            str,
            Field(description="Optional target HCLK frequency in MHz (e.g. '168'). Leave empty to keep default clock."),
        ] = "",
    ) -> str:
        selector_mode = mode.strip().lower()
        project_action = "new_board" if selector_mode == "board" else "new_mcu"
        clock_step = (
            f"5. Call `navigate(destination='clock_config', scope='tab')` and `observe(scope='clock')`. "
            f"Use `set_control` on the **HCLK (MHz)** field with `value='{hclk_mhz.strip()}'` and `press_enter=True`, "
            "verify the receipt, handle any `needs_user_decision` clock-solver prompt via `decide`, and resolve any red boxes via `inspect(kind='conflicts')` + `press(text='Resolve Clock Issues')`.\n"
            if hclk_mhz.strip()
            else "5. Call `navigate(destination='clock_config', scope='tab')` and `inspect(kind='conflicts')` to confirm no red clock errors exist.\n"
        )
        return (
            f"Create a new STM32CubeMX project for `{target}` (mode: `{mode}`, toolchain: `{toolchain}`).\n\n"
            "If you already know the settings, put them all in one `configure(plan=...)` call instead (see `cubemx://guide`). Step by step:\n"
            "1. Call `session(action='status')`. If STM32CubeMX is not running, call `session(action='launch')`; then call `observe(scope='all')` and check `truncated`.\n"
            f"2. Call `project(action='{project_action}', target='{target}', trustzone='ask', board_default_modes='ask')`.\n"
            "   - **HITL rule**: If the tool returns `status='needs_user_decision'` (e.g. TrustZone or Board default-mode confirmation), STOP, present the question & options clearly to the user, and call `decide(action='answer', decision_id=..., choice=..., user_words=...)` after they reply. Never guess!\n"
            "3. Call `wait(wait_for_no_dialog=True)` and `observe(scope='categories')` to verify the workspace finished loading.\n"
            "4. Enable SWD debug so the chip is not locked out: call `navigate(destination='SYS', scope='peripheral')`, `observe(scope='mode')`, and `set_control(name='Debug', value='Serial Wire')` — confirm the receipt reports `status` = `applied` or `already_set`.\n"
            f"{clock_step}"
            f"6. Call `navigate(destination='project_manager', scope='tab')`, `observe(scope='project_manager')`, and use `set_control` to set Project Name, Project Location, and **Toolchain / IDE** = `{toolchain}` (verify every receipt).\n"
            "7. Call `project(action='save')` and verify the saved configuration via `project(action='read_ioc', section='summary')` or `cubemx://project/ioc`."
        )

    @server.prompt(
        name="configure_peripheral",
        title="Configure STM32 Peripheral",
        description="Locate and configure a peripheral's mode, parameters, NVIC/DMA, and pins using verified V2 tools.",
    )
    def configure_peripheral(
        peripheral: Annotated[
            str,
            Field(description="Peripheral name in CubeMX Categories (e.g. USART2, SPI1, I2C1, TIM2, ADC1, CAN1)."),
        ],
        mode: Annotated[
            str,
            Field(description="Desired Mode selection (e.g. 'Asynchronous', 'Full-Duplex Master', 'I2C', 'Internal Clock')."),
        ],
        parameters: Annotated[
            str,
            Field(description="Optional comma-separated settings to apply (e.g. 'Baud Rate=115200, NVIC=enabled, DMA=TX+RX')."),
        ] = "",
    ) -> str:
        params_block = (
            f"5. Call `observe(scope='configuration')` (and `inspect(kind='table')` if `truncated=true` or inside Parameter Settings). "
            f"Apply these settings via `set_control(...)`: {parameters}. Verify every receipt reports `applied` or `already_set`.\n"
            "   Check **Parameter Settings**, **NVIC Settings**, **DMA Settings**, and **GPIO Settings** tabs as needed.\n"
            if parameters.strip()
            else "5. Call `observe(scope='configuration')` (and `inspect(kind='table')` if `truncated=true`) to verify defaults across **Parameter Settings**, **NVIC Settings**, **DMA Settings**, and **GPIO Settings**.\n"
        )
        return (
            f"Configure peripheral `{peripheral}` in STM32CubeMX with mode `{mode}`.\n\n"
            "Verified V2 Workflow:\n"
            "1. Call `session(action='status')` and ensure **Pinout & Configuration** is active via `navigate(destination='pinout_config', scope='tab')`.\n"
            f"2. Call `navigate(destination='{peripheral}', scope='peripheral', select_first=True)` to locate and open `{peripheral}` in the Categories sidebar.\n"
            f"3. Call `observe(scope='mode')` (and `inspect(kind='combo', ref=...)` if you need to see scrolled dropdown choices), then call `set_control(...)` to select mode `{mode}`.\n"
            "   - Confirm the receipt `status` is `applied` or `already_set`. If `needs_user_decision` is returned (e.g. unrequested pin/peripheral loss or modal dialog), pause, ask the user, and call `decide(action='answer', ...)`.\n"
            "4. Call `inspect(kind='conflicts')` to confirm no red/orange pin or peripheral conflicts were introduced.\n"
            f"{params_block}"
            "6. If any assigned pin needs remapping, inspect `observe(scope='pinout')` / `inspect(kind='region', pane='pinout_canvas')` and use `raw_input(kind='drag', modifiers='ctrl', ...)` to move the signal to a compatible blue alternate pin.\n"
            "7. Call `project(action='save')` and verify the exact settings via `project(action='read_ioc', section='peripherals')` or `cubemx://project/ioc`."
        )

    @server.prompt(
        name="configure_pin",
        title="Configure MCU Pin",
        description="Locate a specific MCU pin on Pinout View, assign its signal, and optionally set a User Label.",
    )
    def configure_pin(
        pin: Annotated[
            str,
            Field(description="MCU pin identifier (e.g. PA5, PC13, PB6)."),
        ],
        signal: Annotated[
            str,
            Field(description="Target pin signal/function (e.g. GPIO_Output, GPIO_Input, USART2_TX, Reset_State)."),
        ],
        user_label: Annotated[
            str,
            Field(description="Optional C macro User Label to assign via right-click -> Enter User Label (e.g. LD2, USER_BTN)."),
        ] = "",
    ) -> str:
        label_step = (
            f"5. Right-click pin `{pin}` via `press(..., button='right')` (or `raw_input(kind='right_click', ...)`), choose **Enter User Label** via `press(text='Enter User Label')`, enter `{user_label.strip()}` with `raw_input(kind='type', text='{user_label.strip()}')` + `raw_input(kind='keys', keys='enter')`, and verify.\n"
            if user_label.strip()
            else "5. Skip setting a User Label unless needed.\n"
        )
        return (
            f"Configure MCU pin `{pin}` to signal `{signal}`"
            + (f" with User Label `{user_label}`" if user_label.strip() else "")
            + ".\n\n"
            "Verified V2 Workflow:\n"
            "1. Call `navigate(destination='pinout_view', scope='tab')` to ensure **Pinout View** is open.\n"
            f"2. Call `navigate(destination='{pin}', scope='pin')` to highlight `{pin}` on the MCU package diagram.\n"
            "   - On dense LQFP/BGA packages, call `inspect(kind='region', pane='pinout_canvas', run_ocr=True, overlay='som+grid')` to zoom in and verify exact pin coordinates/refs.\n"
            f"3. Left-click pin `{pin}` via `press(ref=...)` or `raw_input(kind='click', ...)` to open its signal popup menu, then `observe(scope='dialog')` (or `inspect(kind='find', query='{signal}')`).\n"
            f"4. Select `{signal}` from the popup menu via `press(ref=...)` or `press(text='{signal}')`. If a confirmation or conflict dialog returns `needs_user_decision`, pause and ask the user before calling `decide(action='answer', ...)`.\n"
            f"{label_step}"
            "6. If configuring GPIO attributes (output level, pull-up/pull-down, speed, EXTI edge), call `navigate(destination='GPIO', scope='peripheral')`, `observe(scope='configuration')`, and apply verified edits via `set_control(...)`.\n"
            "7. Call `project(action='save')` and verify the pin assignment via `project(action='read_ioc', section='pins')` or `cubemx://project/ioc`."
        )

    @server.prompt(
        name="configure_clocks_and_generate",
        title="Configure Clocks and Generate Code",
        description="Set target HCLK frequency in Clock Configuration, audit hardware defaults, and generate code safely.",
    )
    def configure_clocks_and_generate(
        target_hclk_mhz: Annotated[
            str,
            Field(description="Target HCLK frequency in MHz (e.g. '168', '84', '480')."),
        ],
        toolchain: Annotated[
            str,
            Field(description="Target toolchain in Project Manager (e.g. CMake, STM32CubeIDE, Makefile, MDK-ARM)."),
        ] = "CMake",
    ) -> str:
        return (
            f"Configure STM32CubeMX clocks to `{target_hclk_mhz}` MHz HCLK, select `{toolchain}`, audit hardware settings, and generate code.\n\n"
            "Verified V2 Workflow:\n"
            "1. Call `navigate(destination='clock_config', scope='tab')` and `observe(scope='clock')` (use `inspect(kind='region', pane='clock_canvas', overlay='grid')` if any clock box is dense).\n"
            "2. Confirm input clock sources (HSE/HSI frequency, PLL Source Mux, System Clock Mux).\n"
            f"3. Use `set_control` on the **HCLK (MHz)** box with `value='{target_hclk_mhz}'`, `clear_first=True`, `press_enter=True` so CubeMX auto-solves PLL multipliers and prescalers.\n"
            "4. If CubeMX raises a clock-solver confirmation or warning (`status='needs_user_decision'`), pause, ask the user, and resolve with `decide(action='answer', ...)`. Then call `inspect(kind='conflicts')`; if red/pink clock violations remain, click `press(text='Resolve Clock Issues')` and re-observe.\n"
            f"5. Call `navigate(destination='project_manager', scope='tab')`, `observe(scope='project_manager')`, and use `set_control` to confirm Project Name, Project Location, and **Toolchain / IDE** = `{toolchain}` (verify every receipt).\n"
            "6. Review **Code Generator** options via `navigate(destination='code_generator', scope='tab')` and `observe(scope='project_manager')`.\n"
            "7. Call `project(action='save')`, then run `project(action='audit')` to inspect any silent critical hardware defaults (SMPS vs LDO, SWD debug pins, TrustZone SAU, RTOS SysTick timebase, 0% PWM pulse).\n"
            "8. Call `project(action='generate')`:\n"
            "   - **MANDATORY HITL RULE**: NEVER attempt to bypass warnings or hardware-audit checkpoints. Whenever `project(action='generate')` returns `status='needs_user_decision'` (pre-generate hardware audit, RTOS timebase warning, firmware download prompt, or any warning dialog), STOP, explain the issue & options to the user, and call `decide(action='answer', decision_id=..., choice=..., user_words=...)` only after the user replies.\n"
            "   - Safe progress bars and the final 'Code Generation Completed' dialog are handled cleanly without launching an external IDE.\n"
            "9. Verify the final state via `project(action='read_ioc', section='summary')`, `cubemx://project/ioc`, and `cubemx://decisions`."
        )

    @server.prompt(
        name="debug_conflict",
        title="Debug STM32CubeMX Conflict",
        description="Diagnose and resolve pinout, peripheral mode, DMA/NVIC, or clock conflicts using V2 inspection tools.",
    )
    def debug_conflict(
        symptom: Annotated[
            str,
            Field(description="Observed error, warning, red/orange highlight, disabled mode, or code-generation failure."),
        ],
    ) -> str:
        return (
            f"Diagnose and resolve this STM32CubeMX conflict/issue: {symptom}\n\n"
            "Systematic V2 Triage Checklist:\n"
            "1. Gather full ground truth: call `observe(scope='all')`, `inspect(kind='conflicts')`, and read `cubemx://status`, `cubemx://project/ioc`, and `cubemx://decisions` (if `truncated=true`, drill in with `inspect(kind='find'|'table'|'region')`).\n"
            "2. **Pin / Peripheral Conflict (Red/Orange or greyed-out Mode)**:\n"
            "   - Hover over the conflicting peripheral mode via `raw_input(kind='move', ...)` and `observe(scope='mode')` to read the blocking pin/resource tooltip.\n"
            "   - Locate the contended pin with `navigate(destination='<PIN>', scope='pin')` and `inspect(kind='region', pane='pinout_canvas', overlay='som+grid')`.\n"
            "   - Prefer non-destructive remapping via `raw_input(kind='drag', modifiers='ctrl', ...)` onto a compatible blue alternate-function pin.\n"
            "   - **HITL rule**: Before disabling, resetting, or sacrificing an existing peripheral or pin assignment, call `decide(action='ask_user', question=..., options_csv=..., reason=..., risk='hardware')` so the user approves the trade-off.\n"
            "3. **Clock Violation (Red/Pink boxes on Clock Configuration)**:\n"
            "   - Call `navigate(destination='clock_config', scope='tab')`, `observe(scope='clock')`, and `inspect(kind='conflicts')`.\n"
            "   - Check PLL input limits, max SYSCLK/HCLK/APB1/APB2 limits, and fixed peripheral clocks (e.g. 48 MHz USB/RNG/SDIO).\n"
            "   - Try `press(text='Resolve Clock Issues')` or re-enter a valid HCLK via `set_control(..., press_enter=True)`.\n"
            "4. **DMA / NVIC / Timebase Conflict**:\n"
            "   - Inspect shared DMA streams via `navigate(destination='DMA', scope='peripheral')` + `inspect(kind='table')`.\n"
            "   - If FreeRTOS/ThreadX conflicts with SysTick, call `navigate(destination='SYS', scope='peripheral')` and `set_control(name='Timebase Source', value='TIM6')` (confirm receipt).\n"
            "5. After applying the fix, run `inspect(kind='conflicts')` and `project(action='audit')` to confirm all warnings are resolved, save via `project(action='save')`, and verify via `project(action='read_ioc')` / `cubemx://project/ioc`."
        )


__all__ = [
    "CUBEMX_WORKFLOW_GUIDE",
    "register_resources_and_prompts",
]
