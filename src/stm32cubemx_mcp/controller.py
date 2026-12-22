"""Thread-safe verified on-screen STM32CubeMX GUI controller and Decision Gate engine.

Architectural invariants:
- **Single Physical Input Executor**: Every click, drag, scroll, keystroke, and text
  entry executes strictly through ``self.win32`` hardware ``SendInput``. Java Access
  Bridge (``self.jab``) is strictly read-only (never invokes JAB mutating actions or
  direct text injection).
- **Mandatory Server-Side DecisionGate**: Every mutating operation reconciles direct
  on-screen dialog closes, enforces ``self.decision_gate.is_locked``, and blocks any
  unapproved modal dialog (zero silent warning/confirmation auto-accept).
- **Honest Verified Receipts**: Every mutation reads back post-action state (using
  ``normalize_numeric_value`` for numeric comparisons and disk mtime/file diffing for
  code generation) and never fabricates ``ok: True`` without verification.
"""

from __future__ import annotations

import difflib
import inspect
import logging
import math
import os
import re
import shutil
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, cast

from PIL import Image

from .capture_vision import (
    PANE_NORMALIZED_RECTS,
    CaptureEngine,
    CoordinateMapper,
    WinRTOCRWorker,
    ocr_items_to_ui_elements,
)
from .config import SessionConfig
from .decisions import AI_PRACTICE, DecisionGate, classify_dialog, in_practice_folder, must_ask_user, normalize_numeric_value, in_practice_folder
from .ioc_parser import extract_ioc_path_from_title, parse_ioc_file, summarize_ioc
from .jab_bridge import JABBridge
from .swing_observer import SwingObserverClient
from .plan import NeedsDecision, PlanError, PlanRunner, ioc_lines
from .models import (
    ActionStatus,
    CaptureResult,
    CoordSpace,
    DecisionOption,
    DecisionRisk,
    ImageDetail,
    ImageFormat,
    MouseButton,
    OverlayMode,
    Rect,
    ScrollDirection,
    UIElement,
    UIObservation,
    VisionMode,
    WindowInfo,
)
from .win32_backend import Win32Backend, enable_dpi_awareness

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Validation sets, pane geometry & STM32CubeMX GUI constants
# ---------------------------------------------------------------------------

_VALID_VISION_MODES = frozenset({"on", "off", "auto"})
_VALID_COORD_SPACES = frozenset({"normalized", "image", "window", "screen"})
_VALID_OVERLAYS = frozenset({"som", "grid", "som+grid", "none"})
_VALID_DETAILS = frozenset({"standard", "high"})
_VALID_FORMATS = frozenset({"jpeg", "png"})
_VALID_BUTTONS = frozenset({"left", "right", "middle"})
_VALID_SCROLL_DIRECTIONS = frozenset({"up", "down", "left", "right"})
_VALID_DECISION_RISKS = frozenset({"info", "hardware", "security", "destructive", "modal"})

_VALID_SESSION_ACTIONS = frozenset(
    {
        "status",
        "launch",
        "focus",
        "maximize",
        "restore",
        "minimize",
        "move_resize",
        "list_windows",
        "close_dialog",
        "close_app",
        "configure",
    }
)
_SESSION_ACTION_ALIASES: dict[str, str] = {
    "list": "list_windows",
    "close": "close_app",
}

_SCOPE_NORMALIZED_RECTS: dict[str, tuple[int, int, int, int] | None] = {
    "all": None,
    "dialog": None,
    "mode": (110, 165, 540, 610),
    "configuration": (110, 580, 540, 990),
    "mode_config": (200, 140, 560, 980),
    "categories": (0, 140, 220, 980),
    "pinout": (145, 140, 995, 980),
    "clock": (0, 140, 1000, 980),
    "project_manager": (0, 140, 1000, 980),
}
_VALID_OBSERVE_SCOPES = frozenset(_SCOPE_NORMALIZED_RECTS.keys())

_REGION_PANE_RECTS: dict[str, tuple[int, int, int, int]] = {
    **PANE_NORMALIZED_RECTS,
    "mode": (110, 165, 540, 610),
    "configuration": (110, 580, 540, 990),
    "pinout": (145, 140, 995, 980),
    "clock": (0, 140, 1000, 980),
    "project_manager": (0, 140, 1000, 980),
}
_VALID_REGION_PANES = frozenset(set(_REGION_PANE_RECTS.keys()) | {"active_dialog"})

_VALID_INSPECT_KINDS = frozenset({"find", "region", "table", "combo", "conflicts"})
_VALID_NAVIGATE_SCOPES = frozenset({"auto", "tab", "peripheral", "pin"})
_NAVIGATE_SCOPE_ALIASES: dict[str, str] = {
    "categories": "peripheral",
    "category": "peripheral",
    "ip": "peripheral",
}

_VALID_SET_ACTIONS = frozenset(
    {"auto", "set_text", "select_option", "check", "uncheck", "toggle", "set_context"}
)

_VALID_RAW_KINDS = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "middle_click",
        "move",
        "drag",
        "scroll",
        "type",
        "key",
        "keys",
    }
)
_RAW_KIND_ALIASES: dict[str, str] = {
    "hover": "move",
    "move_mouse": "move",
    "type_text": "type",
    "press_keys": "keys",
    "hotkey": "keys",
    "mouse_click": "click",
}

_VALID_PROJECT_ACTIONS = frozenset(
    {"read_ioc", "audit", "save", "new_mcu", "new_board", "load_ioc", "generate"}
)
_PROJECT_ACTION_ALIASES: dict[str, str] = {
    "mcu": "new_mcu",
    "board": "new_board",
    "ioc": "load_ioc",
    "open": "load_ioc",
    "generate_code": "generate",
}

_VALID_TRUSTZONE_CHOICES = frozenset({"ask", "enabled", "disabled", "with", "without", "yes", "no"})
_VALID_BOARD_DEFAULT_MODES = frozenset({"ask", "yes", "no"})
_VALID_DECIDE_ACTIONS = frozenset({"status", "ask_user", "answer", "cancel"})

_TEXT_INPUT_ROLES = frozenset({"text", "password text", "editbar", "spin box"})
_TOGGLE_ROLES = frozenset({"check box", "radio button", "toggle button"})

_TAB_ALIASES: dict[str, str] = {
    "pinout": "pinout_config",
    "pinout & configuration": "pinout_config",
    "pinout_and_configuration": "pinout_config",
    "clock": "clock_config",
    "clock configuration": "clock_config",
    "project": "project_manager",
    "project manager": "project_manager",
    "code generator": "code_generator",
    "advanced settings": "advanced_settings",
    "pinout view": "pinout_view",
    "system view": "system_view",
}
_TAB_LABELS: dict[str, tuple[str, ...]] = {
    "home": ("Home",),
    "pinout_config": ("Pinout & Configuration", "Pinout &amp; Configuration", "Pinout"),
    "clock_config": ("Clock Configuration",),
    "project_manager": ("Project Manager",),
    "tools": ("Tools",),
    "pinout_view": ("Pinout View",),
    "system_view": ("System View",),
    "code_generator": ("Code Generator",),
    "advanced_settings": ("Advanced Settings",),
}

_COMMIT_KEYS = frozenset({"enter", "return", "space", "spacebar", " "})
_COMMIT_BUTTON_NAMES = frozenset(
    {
        "ok",
        "yes",
        "continue",
        "overwrite",
        "save",
        "don't save",
        "dont save",
        "accept",
        "apply",
        "proceed",
        "download",
        "delete",
        "discard",
        "replace",
        "confirm",
        "yes to all",
        "with trustzone",
        "without trustzone",
    }
)
_KNOWN_DIALOG_BUTTON_LABELS = frozenset(
    {
        "ok",
        "yes",
        "no",
        "cancel",
        "close",
        "continue",
        "overwrite",
        "save",
        "don't save",
        "dont save",
        "open folder",
        "open project",
        "accept",
        "ignore",
        "retry",
        "abort",
        "apply",
        "discard",
        "download",
        "proceed",
        "next",
        "back",
        "finish",
        "with trustzone",
        "without trustzone",
    }
)

_OFFLINE_REFRESH_MARKERS = (
    "connection",
    "offline",
    "cannot connect",
    "server",
    "internet",
    "proxy",
    "updater",
    "refresh",
    "download failed",
    "network",
)
_TRUSTZONE_DIALOG_MARKERS = (
    "trustzone",
    "without trustzone",
    "with trustzone",
    "secure/non-secure",
)
_BOARD_DEFAULT_MARKERS = (
    "default mode",
    "initialize all peripherals",
)
_CONFLICT_BANNER_MARKERS = (
    "conflict",
    "error",
    "warning",
    "not valid",
    "clock issue",
    "cannot be",
    "unconfigured",
    "incompatible",
    "out of range",
    "invalid value",
)
_PROGRESS_KEYWORDS = (
    "progress",
    "loading",
    "generating",
    "please wait",
    "searching solution",
    "initializing",
    "migrating",
    "downloading",
    "copying",
)

_IOC_BASENAME_RE = re.compile(r"([^\s\\/:*?\"<>|]+\.ioc)\b", re.IGNORECASE)
_CMDLINE_IOC_RE = re.compile(
    r'(?:"([^"]+?\.ioc)"|([A-Za-z]:\\[^\s"]+?\.ioc|\\\\[^\s"]+?\.ioc))',
    re.IGNORECASE,
)
_STM32_PIN_QUERY_RE = re.compile(
    r"^(?:P[A-K]\d{1,2}(?:_[A-Z0-9]+)?|NRST|BOOT\d|SWDIO|SWCLK|VBAT|VDD[A-Z0-9_]*|VSS[A-Z0-9_]*|VREF[+-]?|OSC\d*_(?:IN|OUT))$",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_NUMERIC_RE = re.compile(r"^[+-]?\d+(?:,\d{3})*(?:\.\d+)?$")
_TRUTHY_STRINGS = frozenset({"true", "1", "yes", "on", "checked", "enable", "enabled"})
_FALSY_STRINGS = frozenset({"false", "0", "no", "off", "unchecked", "disable", "disabled"})
_IGNORED_SNAPSHOT_DIRS = frozenset({".git", ".svn", ".hg", ".venv", "node_modules", "__pycache__"})


# ---------------------------------------------------------------------------
# Pure helper functions
# ---------------------------------------------------------------------------


def _normalize_text(text: str) -> str:
    """Collapse whitespace and lowercase text for robust GUI label matching."""
    return _WHITESPACE_RE.sub(" ", (text or "").strip().lower())


def _trim_field(text: str, limit: int = 160) -> str:
    """Trim whitespace and cap overly verbose Swing labels/tooltips."""
    cleaned = _WHITESPACE_RE.sub(" ", (text or "").strip())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _normalize_image_format(fmt: str) -> ImageFormat:
    """Validate and normalize an image format string (accepting 'jpg' as 'jpeg')."""
    low = (fmt or "").strip().lower()
    if low == "jpg":
        low = "jpeg"
    if low not in _VALID_FORMATS:
        raise ValueError(
            f"Invalid image_format {fmt!r}; expected one of: {', '.join(sorted(_VALID_FORMATS))}"
        )
    return cast(ImageFormat, low)


def _norm_center(el: UIElement) -> tuple[float, float]:
    """Return element center in 0..1000 normalized coordinates."""
    if len(el.norm_rect) == 4:
        return (
            (el.norm_rect[0] + el.norm_rect[2]) / 2.0,
            (el.norm_rect[1] + el.norm_rect[3]) / 2.0,
        )
    return 0.0, 0.0


def _parse_flat_tokens(raw: str) -> list[str]:
    """Parse flat modifier/key strings like 'ctrl,shift' or 'ctrl+shift+s' cleanly."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return []
    if cleaned == " ":
        return ["space"]
    parts: list[str] = []
    for chunk in cleaned.split(","):
        tok = chunk.strip()
        if not tok:
            continue
        if tok == "+":
            parts.append("+")
        elif "+" in tok and len(tok) > 1:
            trailing_plus = tok.endswith("++")
            core = tok[:-2] if trailing_plus else tok
            sub = [p.strip() for p in core.split("+") if p.strip()]
            if trailing_plus:
                sub.append("+")
            parts.extend(sub)
        else:
            parts.append(tok)
    return parts


def _get_checked_state(el: UIElement) -> Literal["true", "false", "unknown"]:
    """Return tri-state checked status (NEVER assumes 'unknown' means unchecked)."""
    if el.checked_state in ("true", "false"):
        return el.checked_state
    states = {s.strip().lower() for s in el.states}
    if "checked" in states:
        return "true"
    role_low = el.role.strip().lower()
    if role_low in {"radio button", "toggle button", "page tab"} and "selected" in states:
        return "true"
    return "unknown"


def _values_equivalent(actual: str, expected: str) -> bool:
    """Compare readback values with numeric formatting normalization."""
    na = normalize_numeric_value(actual)
    ne = normalize_numeric_value(expected)
    if not na or not ne:
        return na == ne
    if na == ne:
        return True
    # Match bare numeric target against unit-suffixed readback (e.g. '160' vs '160 mhz')
    parts_a = na.split(" ", 1)
    parts_e = ne.split(" ", 1)
    if len(parts_a) == 2 and len(parts_e) == 1 and parts_a[0] == parts_e[0]:
        return True
    if len(parts_e) == 2 and len(parts_a) == 1 and parts_e[0] == parts_a[0]:
        return True
    return False


def _score_element_match(el: UIElement, query: str) -> float:
    """Compute a relevance score in ``[0.0, 1.1]`` for ``el`` against ``query``."""
    q = _normalize_text(query)
    if not q:
        return 1.0

    fields: tuple[tuple[str, float], ...] = (
        (_normalize_text(el.name), 1.0),
        (_normalize_text(el.row_label), 0.98),
        (_normalize_text(el.value), 0.94),
        (_normalize_text(el.description), 0.90),
    )

    best = 0.0
    for text, weight in fields:
        if not text:
            continue
        score = 0.0
        if text == q:
            score = 1.0
        elif text.startswith(q):
            score = 0.90 - min(0.06, (len(text) - len(q)) / 250.0)
        elif re.search(rf"\b{re.escape(q)}\b", text):
            score = 0.85 - min(0.08, (len(text) - len(q)) / 250.0)
        elif q in text:
            score = 0.78 - min(0.10, (len(text) - len(q)) / 250.0)
        elif len(text) >= 3 and text in q:
            score = 0.60
        else:
            ratio = difflib.SequenceMatcher(None, q, text).ratio()
            if ratio >= 0.58:
                score = ratio * 0.72
        weighted = score * weight
        if weighted > best:
            best = weighted

    if best < 0.42:
        return 0.0

    if el.source in ("swing", "jab"):
        best += 0.04
    if el.is_interactive:
        best += 0.02
    return best


def _snapshot_project_files(project_dir: Path, max_files: int = 6000) -> dict[str, tuple[int, int]]:
    """Snapshot ``relpath -> (mtime_ns, size)`` under ``project_dir`` for disk verification."""
    snap: dict[str, tuple[int, int]] = {}
    if not project_dir.is_dir():
        return snap
    count = 0
    try:
        for root, dirs, files in os.walk(project_dir):
            dirs[:] = [d for d in dirs if d not in _IGNORED_SNAPSHOT_DIRS]
            root_path = Path(root)
            for fname in files:
                if fname == ".stm32cubemx_decisions.json" or ".mcp_backup_" in fname:
                    continue
                fpath = root_path / fname
                try:
                    st = fpath.stat()
                    rel = str(fpath.relative_to(project_dir))
                    snap[rel] = (st.st_mtime_ns, st.st_size)
                except OSError:
                    continue
                count += 1
                if count >= max_files:
                    return snap
    except OSError:
        pass
    return snap


def _diff_file_snapshots(
    before: dict[str, tuple[int, int]],
    after: dict[str, tuple[int, int]],
) -> tuple[list[str], list[str]]:
    """Return ``(added_files, modified_files)`` between two project directory snapshots."""
    added: list[str] = []
    modified: list[str] = []
    for rel, meta in after.items():
        prev = before.get(rel)
        if prev is None:
            added.append(rel)
        elif prev != meta:
            modified.append(rel)
    added.sort()
    modified.sort()
    return added, modified


def _call_with_supported_kwargs(fn: Callable[..., Any], **kwargs: Any) -> Any:
    """Invoke ``fn`` passing only keyword arguments present in its signature."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(**kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(**filtered)


# ---------------------------------------------------------------------------
# CubeMXController (V2 Verified Human-Like Controller)
# ---------------------------------------------------------------------------


class CubeMXController:
    """Verified, human-like STM32CubeMX on-screen GUI automation controller.

    Exposes the 11-tool public API:
    ``session``, ``observe``, ``inspect``, ``navigate``, ``set_control``, ``press``,
    ``raw_input``, ``project``, ``wait``, and ``decide`` (plus ``get_status`` and ``close``).
    """

    def __init__(
        self,
        config: SessionConfig | None = None,
        win32: Win32Backend | None = None,
        jab: JABBridge | None = None,
        capture: CaptureEngine | None = None,
        ocr: WinRTOCRWorker | None = None,
        decision_gate: DecisionGate | None = None,
        swing_observer: SwingObserverClient | None = None,
    ) -> None:
        enable_dpi_awareness()
        self.config: SessionConfig = config if config is not None else SessionConfig.from_env()
        self.win32: Win32Backend = (
            win32
            if win32 is not None
            else Win32Backend(install_dir=self.config.installation.get("install_dir", ""))
        )
        self.jab: JABBridge = jab if jab is not None else JABBridge()
        self.capture: CaptureEngine = capture if capture is not None else CaptureEngine()
        self.ocr: WinRTOCRWorker = ocr if ocr is not None else WinRTOCRWorker()
        self.decision_gate: DecisionGate = (
            decision_gate if decision_gate is not None else DecisionGate()
        )
        self.swing_observer: SwingObserverClient = (
            swing_observer
            if swing_observer is not None
            else SwingObserverClient(jre_dir=self.config.installation.get("jre_dir", ""))
        )

        self.last_observation: UIObservation | None = None
        self.last_capture: CaptureResult | None = None
        self._element_index: dict[str, UIElement] = {}
        self._last_swing_tables: list[Any] = []
        self._lock = threading.RLock()
        self._jab_failed_dll: str = ""
        self._active_ioc_path: str = ""
        self._plan_untitled: str = ""  # set while a project started by a plan has no file yet
        self._plan_rest: Any = None  # what configure(plan='continue') still has to do
        self._plan_pages: list[str] = []  # peripherals set in the open project
        self._plan_seen: list[dict[str, Any]] = []  # steps since the last save
        self._plan_failed: list[dict[str, Any]] = []  # steps for a second try, and to learn from
        self._plan_all: list[dict[str, Any]] = []  # every line of the plan, for the case that the project must be opened again
        self._plan_reopened = False
        self._plan_learned: list[dict[str, Any]] = []  # rules waiting for the project to be saved
        self._plan_run: dict[str, Any] = {"steps": 0, "calls": 0, "seconds": 0.0, "failed": []}
        self._plan_failures: list[str] = []  # what a new lesson may refer to
        self._backed_up_iocs: dict[str, str] = {}
        self._revision: int = 0

    def __enter__(self) -> CubeMXController:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Cleanly stop JAB and OCR workers without ever closing STM32CubeMX."""
        with self._lock:
            try:
                self.jab.stop()
            except Exception as exc:
                logger.debug("Ignoring error stopping JABBridge: %s", exc)
            try:
                self.ocr.close()
            except Exception as exc:
                logger.debug("Ignoring error closing WinRTOCRWorker: %s", exc)
            try:
                self.swing_observer.close()
            except Exception as exc:
                logger.debug("Ignoring error closing SwingObserverClient: %s", exc)

    def _ensure_swing_observer(
        self, windows: list[WindowInfo], *, allow_dynamic_attach: bool = True
    ) -> bool:
        """Connect to the read-only Swing Observer inside STM32CubeMX (~1 ms cached, <1s attach)."""
        if not isinstance(self.win32, Win32Backend):
            return bool(self.swing_observer.is_connected)
        jre_dir = self.config.installation.get("jre_dir", "")
        if not jre_dir:
            return False
        self.swing_observer.set_jre_dir(jre_dir)
        for win in windows:
            if win.pid > 0:
                if self.swing_observer.ensure_connected(
                    win.pid, allow_dynamic_attach=allow_dynamic_attach
                ):
                    return True
                break
        return False

    def _settle_ui(self, min_sleep: float = 0.025, fallback_sleep: float = 0.22) -> None:
        """Wait for STM32CubeMX Swing EDT to drain pending input events (fast barrier vs blind sleep)."""
        if self.swing_observer.is_connected:
            if min_sleep > 0:
                time.sleep(min_sleep)
            wait_ms = self.swing_observer.wait_edt_idle(timeout=2.0)
            if wait_ms >= 0:
                return
        time.sleep(fallback_sleep)

    def get_status(self) -> dict[str, Any]:
        """Return live STM32CubeMX status (delegates to ``session('status')``)."""
        return self.session("status")

    # ------------------------------------------------------------------
    # Single Physical Input Executor (100% Win32 SendInput, ZERO JAB writes)
    # ------------------------------------------------------------------

    def _focus_for_input(self, win: WindowInfo) -> None:
        if win.hwnd <= 0:
            return
        self.win32.focus_window(win.hwnd)
        if not win.is_foreground or win.is_minimized:
            time.sleep(0.08)

    def _exec_click(
        self,
        win: WindowInfo,
        sx: int,
        sy: int,
        *,
        button: MouseButton = "left",
        clicks: int = 1,
        modifiers: list[str] | None = None,
    ) -> None:
        self._focus_for_input(win)
        self.win32.click(sx, sy, button=button, clicks=max(1, int(clicks)), modifiers=modifiers)

    def _exec_move(self, win: WindowInfo, sx: int, sy: int) -> None:
        self._focus_for_input(win)
        self.win32.move_mouse(sx, sy)

    def _exec_drag(
        self,
        win: WindowInfo,
        sx1: int,
        sy1: int,
        sx2: int,
        sy2: int,
        *,
        button: MouseButton = "left",
        modifiers: list[str] | None = None,
        duration_ms: int = 250,
        steps: int = 16,
    ) -> None:
        self._focus_for_input(win)
        self.win32.drag(
            sx1,
            sy1,
            sx2,
            sy2,
            button=button,
            modifiers=modifiers,
            duration_ms=max(0, int(duration_ms)),
            steps=max(1, int(steps)),
        )

    def _exec_scroll(
        self,
        win: WindowInfo,
        sx: int,
        sy: int,
        *,
        direction: ScrollDirection = "down",
        amount: int = 3,
    ) -> None:
        self._focus_for_input(win)
        self.win32.scroll(sx, sy, direction=direction, amount=max(1, int(amount)))

    def _exec_type(self, win: WindowInfo, text: str, *, use_clipboard: bool = False) -> None:
        self._focus_for_input(win)
        if text:
            self.win32.type_text(text, use_clipboard=use_clipboard)

    def _exec_keys(
        self,
        win: WindowInfo,
        keys: list[str],
        *,
        repeat: int = 1,
        hold_ms: int = 40,
    ) -> None:
        self._focus_for_input(win)
        self.win32.press_keys(keys, repeat=max(1, int(repeat)), hold_ms=max(0, int(hold_ms)))

    # ------------------------------------------------------------------
    # Read-only JAB wrappers (NEVER call any JAB mutating methods)
    # ------------------------------------------------------------------

    def _ensure_jab_started(self, force: bool = False) -> bool:
        if self.jab.is_ready:
            return True
        if not (self.config.jab_enabled or force):
            return False
        jab_dll = self.config.installation.get("jab_dll", "").strip()
        if not jab_dll:
            return False
        if not force and self._jab_failed_dll == jab_dll:
            return False
        try:
            started = bool(self.jab.start(jab_dll))
        except Exception as exc:
            logger.debug("JAB start failed: %s", exc)
            started = False
        if started:
            self._jab_failed_dll = ""
            return True
        self._jab_failed_dll = jab_dll
        return False

    def _wait_for_jab_attach(self, hwnd: int, timeout_sec: float = 3.0) -> bool:
        if not self.jab.is_ready or hwnd <= 0:
            return False
        deadline = time.monotonic() + max(0.1, float(timeout_sec))
        while True:
            try:
                if self.jab.is_java_window(hwnd):
                    return True
            except Exception:
                return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.15)

    def _call_jab_walk(
        self,
        hwnd: int,
        ref_window_rect: Rect,
        *,
        max_depth: int,
        max_nodes: int,
        max_elements: int,
        interactive_only: bool,
        scope_rect: Rect | None = None,
    ) -> tuple[list[UIElement], bool, str]:
        """Invoke ``jab.walk_tree_detailed`` when available, falling back to ``walk_tree``."""
        walk_detailed = getattr(self.jab, "walk_tree_detailed", None)
        truncated = False
        trunc_reason = ""
        elements: list[UIElement] = []

        if callable(walk_detailed):
            try:
                raw = _call_with_supported_kwargs(
                    walk_detailed,
                    hwnd=hwnd,
                    ref_window_rect=ref_window_rect,
                    max_depth=max_depth,
                    max_nodes=max_nodes,
                    max_elements=max_elements,
                    interactive_only=interactive_only,
                    scope_rect=scope_rect,
                )
            except Exception as exc:
                logger.debug("JAB walk_tree_detailed failed for hwnd=%s: %s", hwnd, exc)
                raw = None

            if isinstance(raw, tuple):
                if len(raw) == 3:
                    elements = list(raw[0] or [])
                    truncated = bool(raw[1])
                    trunc_reason = str(raw[2] or "")
                elif len(raw) == 2:
                    elements = list(raw[0] or [])
                    meta = raw[1]
                    if isinstance(meta, dict):
                        truncated = bool(meta.get("truncated", False))
                        trunc_reason = str(meta.get("truncation_reason") or meta.get("reason") or "")
                    elif isinstance(meta, bool):
                        truncated = meta
                        trunc_reason = "JAB walk truncated" if truncated else ""
                    else:
                        truncated = bool(meta)
                        trunc_reason = str(meta or "")
                elif len(raw) == 1:
                    elements = list(raw[0] or [])
            elif isinstance(raw, dict):
                elements = list(raw.get("elements") or [])
                truncated = bool(raw.get("truncated", False))
                trunc_reason = str(raw.get("truncation_reason") or raw.get("reason") or "")
            elif raw is not None and hasattr(raw, "elements"):
                elements = list(getattr(raw, "elements", []) or [])
                truncated = bool(getattr(raw, "truncated", False))
                trunc_reason = str(getattr(raw, "truncation_reason", "") or "")
            elif isinstance(raw, list):
                elements = raw
        else:
            try:
                elements = list(
                    _call_with_supported_kwargs(
                        self.jab.walk_tree,
                        hwnd=hwnd,
                        ref_window_rect=ref_window_rect,
                        max_depth=max_depth,
                        max_nodes=max_nodes,
                        max_elements=max_elements,
                        interactive_only=interactive_only,
                        scope_rect=scope_rect,
                    )
                    or []
                )
            except Exception as exc:
                logger.debug("JAB walk_tree failed for hwnd=%s: %s", hwnd, exc)
                elements = []

        if scope_rect is not None and scope_rect.is_valid:
            elements = [
                el
                for el in elements
                if el.screen_rect.is_valid and el.screen_rect.intersect(scope_rect).is_valid
            ]

        if not truncated and len(elements) >= max_elements:
            truncated = True
            trunc_reason = f"Reached max_elements={max_elements}"

        return elements, truncated, trunc_reason

    def _walk_jab_windows(
        self,
        target: WindowInfo,
        main_win: WindowInfo | None,
        windows: list[WindowInfo],
        *,
        interactive_only: bool,
        scope_rect: Rect | None = None,
        max_depth: int = 28,
        max_nodes: int = 1200,
        max_elements: int = 220,
    ) -> tuple[list[UIElement], bool, bool, str]:
        """Extract Swing controls via fast in-process Swing Observer (~15 ms), falling back to JAB."""
        if self._ensure_swing_observer(windows):
            snap = self.swing_observer.snapshot(
                hwnd=target.hwnd,
                ref_window_rect=target.rect,
                window_title=target.title if target.is_dialog else "",
                scope_rect=None if target.is_dialog else scope_rect,
                include_tables=True,
                interactive_only=interactive_only,
                max_elements=max(max_elements, 450),
                max_table_rows=80,
            )
            if snap is not None:
                self._last_swing_tables = snap.tables
                for el in snap.elements:
                    el.name = _trim_field(el.name, 160)
                    el.description = _trim_field(el.description, 160)
                    el.value = _trim_field(el.value, 200)
                return snap.elements, True, snap.truncated, snap.truncation_reason

        if not self._ensure_jab_started():
            return [], False, False, ""

        walk_queue: list[WindowInfo] = []
        seen_hwnds: set[int] = set()

        def _add_win(w: WindowInfo | None) -> None:
            if w is None or w.hwnd <= 0 or w.hwnd in seen_hwnds:
                return
            if not w.is_visible or w.is_minimized:
                return
            seen_hwnds.add(w.hwnd)
            walk_queue.append(w)

        for w in windows:
            if w.is_popup:
                _add_win(w)
        _add_win(target)
        if not target.is_dialog:
            for w in windows:
                if w.is_dialog:
                    _add_win(w)
        if main_win is not None and main_win.hwnd != target.hwnd and not target.is_dialog:
            _add_win(main_win)

        jab_available = False
        collected: list[UIElement] = []
        seen_paths: set[tuple[int, tuple[int, ...]]] = set()
        any_truncated = False
        trunc_reasons: list[str] = []

        for win in walk_queue:
            try:
                is_java = bool(self.jab.is_java_window(win.hwnd))
            except Exception:
                is_java = False
            if not is_java:
                continue
            jab_available = True

            remaining = max(1, max_elements - len(collected))
            eff_scope = None if (win.is_popup or win.is_dialog) else scope_rect
            raw_elements, was_trunc, reason = self._call_jab_walk(
                hwnd=win.hwnd,
                ref_window_rect=target.rect,
                max_depth=max_depth,
                max_nodes=max_nodes,
                max_elements=remaining,
                interactive_only=interactive_only,
                scope_rect=eff_scope,
            )
            if was_trunc:
                any_truncated = True
                if reason and reason not in trunc_reasons:
                    trunc_reasons.append(reason)

            for el in raw_elements:
                path_key = (el.hwnd or win.hwnd, tuple(el.jab_path))
                if el.jab_path and path_key in seen_paths:
                    continue
                if el.jab_path:
                    seen_paths.add(path_key)

                el.name = _trim_field(el.name, 160)
                el.description = _trim_field(el.description, 160)
                el.value = _trim_field(el.value, 200)
                if not el.hwnd:
                    el.hwnd = win.hwnd

                if el.name and el.screen_rect.is_valid and any(
                    prev.hwnd != el.hwnd
                    and prev.name == el.name
                    and prev.screen_rect.is_valid
                    and prev.screen_rect.iou(el.screen_rect) >= 0.85
                    for prev in collected
                ):
                    continue

                collected.append(el)
                if len(collected) >= max_elements:
                    any_truncated = True
                    if not trunc_reasons:
                        trunc_reasons.append(f"Reached max_elements={max_elements}")
                    break
            if len(collected) >= max_elements:
                break

        if not jab_available and main_win is not None and main_win.hwnd not in seen_hwnds:
            try:
                jab_available = bool(self.jab.is_java_window(main_win.hwnd))
            except Exception:
                jab_available = False

        for idx, el in enumerate(collected, start=1):
            el.ref = f"e{idx}"

        return collected, jab_available, any_truncated, "; ".join(trunc_reasons)

    def _read_table_snapshot(
        self,
        hwnd: int,
        jab_path: list[int],
        ref_window_rect: Rect,
        max_rows: int = 80,
    ) -> dict[str, Any] | None:
        fn = getattr(self.jab, "read_table", None)
        if not callable(fn) or hwnd <= 0 or not self._ensure_jab_started():
            return None
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            kwargs: dict[str, Any] = {}
            if "hwnd" in params or has_var_kw:
                kwargs["hwnd"] = hwnd
            if "table_path" in params or has_var_kw:
                kwargs["table_path"] = list(jab_path)
            elif "jab_path" in params:
                kwargs["jab_path"] = list(jab_path)
            if "ref_window_rect" in params or has_var_kw:
                kwargs["ref_window_rect"] = ref_window_rect
            if "max_rows" in params or has_var_kw:
                kwargs["max_rows"] = max_rows
            if kwargs:
                snap = fn(**kwargs)
            else:
                snap = fn(hwnd, list(jab_path), ref_window_rect)
        except Exception as exc:
            logger.debug("JAB read_table failed for hwnd=%s: %s", hwnd, exc)
            return None
        if snap is None:
            return None
        if hasattr(snap, "to_dict") and callable(snap.to_dict):
            return cast(dict[str, Any], snap.to_dict())
        if isinstance(snap, dict):
            return snap
        return None

    def _read_combo_snapshot(
        self,
        hwnd: int,
        jab_path: list[int],
        max_items: int = 120,
    ) -> dict[str, Any] | None:
        fn = getattr(self.jab, "read_combo_items", None)
        if not callable(fn) or hwnd <= 0 or not self._ensure_jab_started():
            return None
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            kwargs: dict[str, Any] = {}
            if "hwnd" in params or has_var_kw:
                kwargs["hwnd"] = hwnd
            if "combo_path" in params or has_var_kw:
                kwargs["combo_path"] = list(jab_path)
            elif "jab_path" in params:
                kwargs["jab_path"] = list(jab_path)
            if "max_items" in params or has_var_kw:
                kwargs["max_items"] = max_items
            if kwargs:
                snap = fn(**kwargs)
            else:
                snap = fn(hwnd, list(jab_path))
        except Exception as exc:
            logger.debug("JAB read_combo_items failed for hwnd=%s: %s", hwnd, exc)
            return None
        if snap is None:
            return None
        if hasattr(snap, "to_dict") and callable(snap.to_dict):
            return cast(dict[str, Any], snap.to_dict())
        if isinstance(snap, dict):
            return snap
        if isinstance(snap, list):
            items = [str(x) for x in snap]
            return {
                "hwnd": hwnd,
                "name": "",
                "selected": "",
                "item_count": len(items),
                "items": items,
                "truncated": False,
            }
        return None

    # ------------------------------------------------------------------
    # Window, IOC, Backup & DecisionGate helpers
    # ------------------------------------------------------------------

    def _require_cubemx_windows(self) -> list[WindowInfo]:
        windows = self.win32.find_cubemx_windows()
        if not windows:
            raise RuntimeError(
                "STM32CubeMX is not running (no CubeMX windows found). "
                "Call session(action='launch') first."
            )
        return windows

    @staticmethod
    def _get_open_dialogs(windows: list[WindowInfo]) -> list[WindowInfo]:
        dlgs = [
            w
            for w in windows
            if (w.is_dialog or w.class_name == "SunAwtDialog")
            and w.is_visible
            and not w.is_minimized
        ]
        # Always put the frontmost / foreground modal dialog first so stacked dialogs
        # (e.g. error popup over a progress dialog) are inspected top-down.
        dlgs.sort(key=lambda w: (0 if w.is_foreground else 1))
        return dlgs

    def _resolve_window_by_hwnd(
        self, windows: list[WindowInfo], target_hwnd: int
    ) -> WindowInfo | None:
        if not target_hwnd:
            return None
        for w in windows:
            if w.hwnd == target_hwnd:
                return w
        return self.win32.get_window_info(target_hwnd)

    def _wait_until_window_closed(self, hwnd: int, timeout_sec: float = 0.6) -> bool:
        deadline = time.monotonic() + max(0.05, timeout_sec)
        while time.monotonic() < deadline:
            info = self.win32.get_window_info(hwnd)
            if info is None or not info.is_visible:
                return True
            time.sleep(0.08)
        info = self.win32.get_window_info(hwnd)
        return info is None or not info.is_visible

    def _resolve_save_path(self, explicit_save_path: str, prefix: str, fmt: ImageFormat) -> str:
        cleaned = (explicit_save_path or "").strip()
        if cleaned:
            return cleaned
        if not self.config.screenshot_dir:
            return ""
        ext = "jpg" if fmt == "jpeg" else "png"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        return str(Path(self.config.screenshot_dir) / f"{prefix}_{stamp}.{ext}")

    def _detect_active_ioc_path(
        self,
        main_win: WindowInfo | None,
        windows: list[WindowInfo],
    ) -> str:
        titles: list[str] = []
        if main_win is not None and main_win.title:
            titles.append(main_win.title)
        for win in windows:
            if win.title and win.title not in titles:
                titles.append(win.title)

        for title in titles:
            found = extract_ioc_path_from_title(title)
            if found:
                self._active_ioc_path = found
                self.decision_gate.set_project_ioc(found)
                return found

        title_basenames: list[str] = []
        for title in titles:
            for match in _IOC_BASENAME_RE.finditer(title):
                base = match.group(1).strip().lower()
                if base and base not in title_basenames:
                    title_basenames.append(base)

        if self._active_ioc_path:
            tracked = Path(self._active_ioc_path)
            if tracked.is_file():
                if not title_basenames or tracked.name.lower() in title_basenames:
                    resolved = str(tracked.resolve())
                    self.decision_gate.set_project_ioc(resolved)
                    return resolved

        seen_pids: set[int] = set()
        get_cmdline = getattr(self.win32, "get_process_cmdline", None)
        if callable(get_cmdline):
            for win in ([main_win] if main_win is not None else []) + list(windows):
                if win.pid <= 0 or win.pid in seen_pids:
                    continue
                seen_pids.add(win.pid)
                try:
                    cmdline = str(get_cmdline(win.pid) or "")
                except Exception:
                    cmdline = ""
                if not cmdline or ".ioc" not in cmdline.lower():
                    continue
                for m in _CMDLINE_IOC_RE.finditer(cmdline):
                    raw = (m.group(1) or m.group(2) or "").strip()
                    if not raw:
                        continue
                    try:
                        p = Path(raw)
                        if p.is_file():
                            if not title_basenames or p.name.lower() in title_basenames:
                                resolved = str(p.resolve())
                                self._active_ioc_path = resolved
                                self.decision_gate.set_project_ioc(resolved)
                                return resolved
                    except OSError:
                        continue

        if title_basenames:
            props_file = Path.home() / ".stm32cubemx" / "STM32CubeMX.properties"
            if props_file.is_file():
                try:
                    content = props_file.read_text(encoding="utf-8", errors="replace")
                    for line in content.splitlines():
                        if ".ioc" not in line.lower() or "=" not in line:
                            continue
                        _, val = line.split("=", 1)
                        val_unesc = val.strip().replace(r"\:", ":").replace(r"\\", "\\")
                        try:
                            p = Path(val_unesc)
                            if p.is_file() and p.name.lower() in title_basenames:
                                resolved = str(p.resolve())
                                self._active_ioc_path = resolved
                                self.decision_gate.set_project_ioc(resolved)
                                return resolved
                        except OSError:
                            continue
                except OSError:
                    pass

        return ""

    def _ensure_ioc_backup(self, windows: list[WindowInfo] | None = None) -> str:
        """Create one timestamped backup of the active ``.ioc`` before the first mutation."""
        try:
            wins = windows if windows is not None else self.win32.find_cubemx_windows()
            main_win = self.win32.get_main_window(wins) if wins else None
            ioc_str = self._detect_active_ioc_path(main_win, wins)
        except Exception:
            ioc_str = self._active_ioc_path
        if not ioc_str:
            return ""
        src = Path(ioc_str)
        if not src.is_file():
            return ""
        resolved_key = str(src.resolve())
        existing = self._backed_up_iocs.get(resolved_key)
        if existing and Path(existing).is_file():
            return existing
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = src.with_name(f"{src.name}.mcp_backup_{stamp}")
        try:
            shutil.copy2(src, backup)
            self._backed_up_iocs[resolved_key] = str(backup)
            logger.info("Created pre-mutation .ioc backup: %s", backup)
            return str(backup)
        except OSError as exc:
            logger.debug("Could not create .ioc backup %s: %s", backup, exc)
            return ""

    def _safe_capture_thumbnail(self, win: WindowInfo) -> Image.Image | None:
        if win.is_minimized or not win.rect.is_valid:
            return None
        try:
            img, _ = self.capture.capture_window(win.hwnd, win.rect, prefer_desktop=False)
            return img
        except Exception:
            return None

    def _compute_diff_safe(
        self, before: Image.Image | None, after: Image.Image | None
    ) -> float:
        if before is None or after is None:
            return 0.0
        try:
            return float(self.capture.compute_visual_diff(before, after))
        except Exception:
            return 0.0

    def _inspect_dialog(self, dlg: WindowInfo) -> dict[str, Any]:
        """Inspect an open CubeMX dialog via Swing Observer / JAB (+ OCR fallback) without clobbering cache."""
        elements: list[UIElement] = []
        # Asked for a window without a title, the observer describes the main window instead, which turned
        # the splash of a loading project into a question.
        if dlg.title.strip() and dlg.pid > 0 and self._ensure_swing_observer([dlg], allow_dynamic_attach=False):
            snap = self.swing_observer.snapshot(
                hwnd=dlg.hwnd,
                ref_window_rect=dlg.rect,
                window_title=dlg.title,
                scope_rect=None,
                include_tables=False,
                interactive_only=False,
                max_elements=160,
            )
            if snap is not None and snap.elements:
                elements = snap.elements

        if not elements and self._ensure_jab_started():
            try:
                if self.jab.is_java_window(dlg.hwnd):
                    elements, _, _ = self._call_jab_walk(
                        hwnd=dlg.hwnd,
                        ref_window_rect=dlg.rect,
                        max_depth=22,
                        max_nodes=500,
                        max_elements=120,
                        interactive_only=False,
                    )
                    for el in elements:
                        if not el.hwnd:
                            el.hwnd = dlg.hwnd
            except Exception as exc:
                logger.debug("Dialog JAB inspection failed for hwnd=%s: %s", dlg.hwnd, exc)

        # OCR fallback if JAB found no buttons or no text
        has_jab_buttons = any(
            el.role.strip().lower() in {"push button", "toggle button"} and el.name
            for el in elements
        )
        if (not elements or not has_jab_buttons) and self.config.ocr_enabled and dlg.rect.is_valid:
            try:
                dlg_img, _ = self.capture.capture_window(dlg.hwnd, dlg.rect, prefer_desktop=False)
                ocr_items = self.ocr.recognize_image(dlg_img)
                sx = dlg.rect.width / float(max(1, dlg_img.width))
                sy = dlg.rect.height / float(max(1, dlg_img.height))
                ocr_els = ocr_items_to_ui_elements(
                    ocr_items,
                    source_rect=dlg.rect,
                    window_rect=dlg.rect,
                    existing_jab_elements=elements,
                    start_index=1,
                    scale_x=sx,
                    scale_y=sy,
                )
                for oel in ocr_els:
                    oel.hwnd = dlg.hwnd
                elements.extend(ocr_els)
            except Exception as exc:
                logger.debug("Dialog OCR inspection failed for hwnd=%s: %s", dlg.hwnd, exc)

        button_elements: list[UIElement] = []
        button_labels: list[str] = []
        seen_btn_low: set[str] = set()
        radio_elements: list[UIElement] = []
        radio_labels: list[str] = []
        seen_radio_low: set[str] = set()
        texts: list[str] = []
        seen_txt_low: set[str] = set()

        for el in elements:
            role_low = el.role.strip().lower()
            label = (el.name or el.value or "").strip()
            if not label:
                continue
            low = _normalize_text(label)
            is_btn = role_low in {"push button", "toggle button"} or (
                el.source == "ocr" and low in _KNOWN_DIALOG_BUTTON_LABELS
            )
            if is_btn:
                if low not in seen_btn_low:
                    seen_btn_low.add(low)
                    button_elements.append(el)
                    button_labels.append(label)
            elif role_low == "radio button":
                if low not in seen_radio_low:
                    seen_radio_low.add(low)
                    radio_elements.append(el)
                    radio_labels.append(label)
                if low not in seen_txt_low:
                    seen_txt_low.add(low)
                    texts.append(label)
            else:
                if low not in seen_txt_low and low != _normalize_text(dlg.title):
                    seen_txt_low.add(low)
                    texts.append(label)

        has_progress_bar = any(
            el.role.strip().lower() == "progress bar" for el in elements
        )
        enabled_non_progress_btns = {
            _normalize_text(el.name)
            for el in button_elements
            if (not el.states or "enabled" in el.states)
            and _normalize_text(el.name) not in {"cancel", "pause", ""}
        }
        classification = classify_dialog(dlg.title, texts, button_labels)
        if has_progress_bar and not enabled_non_progress_btns:
            classification = "progress"

        return {
            "hwnd": dlg.hwnd,
            "title": dlg.title,
            "rect": dlg.rect.to_dict(),
            "classification": classification,
            "texts": texts,
            "buttons": button_labels,
            "button_elements": button_elements,
            "radio_labels": radio_labels,
            "radio_elements": radio_elements,
            "elements": elements,
            "has_progress_bar": has_progress_bar,
        }

    def _open_modal_decision(self, dlg: WindowInfo, dlg_info: dict[str, Any]) -> dict[str, Any]:
        """Open a write-locking ``modal_dialog`` decision listing exact text, radios, and buttons."""
        title = dlg.title or "STM32CubeMX Dialog"
        texts: list[str] = dlg_info.get("texts", [])
        buttons: list[str] = dlg_info.get("buttons", [])
        radios: list[str] = dlg_info.get("radio_labels", [])
        joined_low = _normalize_text(" | ".join([title, *texts]))

        risk: DecisionRisk = "modal"
        if any(k in joined_low for k in ("overwrite", "delete", "discard", "don't save", "replace")):
            risk = "destructive"
        elif any(k in joined_low for k in ("smps", "ldo", "voltage", "clock", "systick", "trustzone")):
            risk = "hardware"

        options: list[DecisionOption] = []
        if radios:
            for rad in radios:
                options.append(
                    DecisionOption(
                        key=rad,
                        label=rad,
                        effect=f"Select radio '{rad}' and confirm dialog '{title}'",
                    )
                )
            for btn in buttons:
                if _normalize_text(btn) not in {"ok", "finish", "apply"}:
                    options.append(
                        DecisionOption(
                            key=btn,
                            label=btn,
                            effect=f"Click '{btn}' in STM32CubeMX dialog '{title}'",
                        )
                    )
        else:
            options = [
                DecisionOption(
                    key=btn,
                    label=btn,
                    effect=f"Click '{btn}' in STM32CubeMX dialog '{title}'",
                )
                for btn in buttons
            ]
        if not options:
            options = [
                DecisionOption(
                    key="Cancel",
                    label="Cancel / Dismiss",
                    effect="Close/cancel the dialog without confirming",
                )
            ]

        evidence_parts = [f"Dialog title: {title}"]
        if texts:
            evidence_parts.append("Message: " + _trim_field(" | ".join(texts), 500))
        if radios:
            evidence_parts.append("Choices: " + ", ".join(radios))
        if buttons:
            evidence_parts.append("Buttons: " + ", ".join(buttons))

        rec = self.decision_gate.open_decision(
            kind="modal_dialog",
            risk=risk,
            subject=title,
            question=(
                f"STM32CubeMX opened a modal dialog ({title}). "
                "Please choose which option/button to apply."
            ),
            evidence="\n".join(evidence_parts),
            options=options,
            binding_key="",
            dialog_hwnd=dlg.hwnd,
            dialog_title=title,
            metadata={"texts": texts, "buttons": buttons, "radios": radios},
        )
        return self._pending_decision_payload(rec.to_prompt_dict())

    def _pending_decision_payload(
        self, prompt_dict: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if prompt_dict is None:
            pending = self.decision_gate.pending
            assert pending is not None
            prompt_dict = pending.to_prompt_dict()
        payload = dict(prompt_dict)
        payload["revision"] = self._revision
        return payload

    def _guard_mutation(
        self,
        windows: list[WindowInfo] | None = None,
        *,
        allow_modal_non_commit: bool = False,
        raw_commit_check: Callable[[WindowInfo, dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Enforce DecisionGate before any mutating operation.

        Returns a ``needs_user_decision`` dict if blocked, or ``None`` if permitted.
        """
        wins = windows if windows is not None else self.win32.find_cubemx_windows()
        open_dialogs = self._get_open_dialogs(wins)
        self.decision_gate.reconcile_direct_dialog_close(open_dialogs)

        if self.decision_gate.is_locked:
            return self._pending_decision_payload()

        for dlg in open_dialogs:
            dlg_info = self._inspect_dialog(dlg)
            if dlg_info["classification"] != "decision_required":
                continue
            if allow_modal_non_commit and raw_commit_check is not None:
                if not raw_commit_check(dlg, dlg_info):
                    continue
            return self._open_modal_decision(dlg, dlg_info)

        return None

    def _check_post_action_dialog(
        self,
        *,
        wait_progress_sec: float = 25.0,
        initial_poll_sec: float = 0.0,
        ignore_hwnds: set[int] | None = None,
    ) -> dict[str, Any] | None:
        """Inspect dialogs appearing after an action; wait on safe progress, gate decisions."""
        poll_deadline = time.monotonic() + max(0.0, initial_poll_sec)
        progress_deadline = time.monotonic() + max(1.0, wait_progress_sec)

        while True:
            wins = self.win32.find_cubemx_windows()
            dialogs = [
                d
                for d in self._get_open_dialogs(wins)
                if not ignore_hwnds or d.hwnd not in ignore_hwnds
            ]
            if not dialogs:
                if time.monotonic() >= poll_deadline:
                    return None
                time.sleep(0.12)
                continue

            dlg = dialogs[0]
            dlg_info = self._inspect_dialog(dlg)
            cls = dlg_info["classification"]
            if cls == "progress":
                if time.monotonic() >= progress_deadline:
                    return {
                        "hwnd": dlg.hwnd,
                        "title": dlg.title,
                        "classification": "progress",
                        "texts": dlg_info["texts"],
                        "buttons": dlg_info["buttons"],
                    }
                time.sleep(0.25)
                continue

            if cls == "decision_required":
                prompt = self._open_modal_decision(dlg, dlg_info)
                return {
                    "hwnd": dlg.hwnd,
                    "title": dlg.title,
                    "classification": "decision_required",
                    "texts": dlg_info["texts"],
                    "buttons": dlg_info["buttons"],
                    "decision_prompt": prompt,
                }

            return {
                "hwnd": dlg.hwnd,
                "title": dlg.title,
                "classification": cls,
                "texts": dlg_info["texts"],
                "buttons": dlg_info["buttons"],
            }

    # ------------------------------------------------------------------
    # Screen classification & element search / ambiguity resolution
    # ------------------------------------------------------------------

    def _select_observation_target(
        self,
        windows: list[WindowInfo],
        target_hwnd: int,
        *,
        prefer_dialog: bool = True,
    ) -> tuple[WindowInfo, WindowInfo | None]:
        main_win = self.win32.get_main_window(windows)
        if target_hwnd:
            for w in windows:
                if w.hwnd == target_hwnd:
                    return w, main_win
            direct = self.win32.get_window_info(target_hwnd)
            if direct is not None:
                return direct, main_win
            raise ValueError(
                f"Window handle {target_hwnd} was not found among open STM32CubeMX windows."
            )

        if prefer_dialog:
            active_dialog = next(
                (w for w in windows if w.is_dialog and w.is_visible and not w.is_minimized),
                None,
            )
            if active_dialog is not None:
                return active_dialog, main_win

        if main_win is not None:
            return main_win, main_win

        active = self.win32.get_active_window(windows)
        return (active if active is not None else windows[0]), main_win

    @staticmethod
    def _classify_screen_type(
        active_win: WindowInfo | None,
        main_win: WindowInfo | None,
        elements: list[UIElement],
        extra_texts: list[str] | None = None,
    ) -> str:
        if active_win is None:
            return "not_running"

        active_title = _normalize_text(active_win.title)
        main_title = _normalize_text(main_win.title if main_win is not None else active_win.title)

        text_chunks: list[str] = []
        selected_tabs: list[str] = []
        for el in elements:
            el_name = _normalize_text(el.name)
            el_val = _normalize_text(el.value)
            if el_name:
                text_chunks.append(el_name)
            if el_val and el_val != el_name:
                text_chunks.append(el_val)
            role_low = el.role.strip().lower()
            if role_low in {"page tab", "toggle button", "radio button"} and "selected" in el.states:
                if el_name:
                    selected_tabs.append(el_name)

        if extra_texts:
            for txt in extra_texts:
                norm = _normalize_text(txt)
                if norm:
                    text_chunks.append(norm)

        joined = " | ".join(text_chunks)

        for tab_txt in selected_tabs:
            if "board selector" in tab_txt:
                return "board_selector"
            if ("mcu" in tab_txt or "mpu" in tab_txt) and "selector" in tab_txt:
                return "mcu_selector"

        if "board selector" in active_title:
            return "board_selector"
        if "mcu/mpu selector" in active_title or "mcu selector" in active_title:
            return "mcu_selector"
        if "commercial part number" in joined and "start project" in joined:
            if "board name" in joined or "board selector" in active_title:
                return "board_selector"
            return "mcu_selector"

        if active_win.is_dialog:
            return "modal_dialog"

        for tab_txt in selected_tabs:
            if "clock configuration" in tab_txt:
                return "clock_config"
            if "project manager" in tab_txt:
                return "project_manager"
            if "pinout" in tab_txt:
                return "pinout_config"
            if tab_txt == "tools" or "power consumption" in tab_txt:
                return "tools"

        if any(
            k in joined
            for k in (
                "access to mcu selector",
                "access to board selector",
                "access to example selector",
                "start my project from",
            )
        ):
            return "home"

        if (
            "resolve clock issues" in joined
            or "hclk (mhz)" in joined
            or ("sysclk" in joined and ("pll" in joined or "apb1" in joined))
        ):
            return "clock_config"

        pm_hits = sum(
            1
            for k in (
                "code generator",
                "advanced settings",
                "toolchain / ide",
                "toolchain/ide",
                "project location",
                "application structure",
                "firmware package",
            )
            if k in joined
        )
        if pm_hits >= 2 or "toolchain / ide" in joined or "toolchain/ide" in joined:
            return "project_manager"

        if "power consumption calculator" in joined or (
            "battery" in joined and "step sequence" in joined
        ):
            return "tools"

        if any(
            k in joined
            for k in (
                "pinout view",
                "system view",
                "system core",
                "keep current signals placement",
                "clear pinouts",
            )
        ) or ("connectivity" in joined and "timers" in joined):
            return "pinout_config"

        if "stm32cubemx" in main_title:
            if ".ioc" in main_title or ":" in main_title:
                return "pinout_config"
            return "home"

        return "unknown"

    def _find_scored_elements(
        self,
        query: str,
        *,
        elements: list[UIElement] | None = None,
        roles: set[str] | None = None,
        exclude_refs: set[str] | None = None,
        min_score: float = 0.45,
        predicate: Callable[[UIElement], bool] | None = None,
    ) -> list[tuple[float, UIElement]]:
        pool = list(self._element_index.values()) if elements is None else elements
        scored: list[tuple[float, UIElement]] = []
        for el in pool:
            if not el.screen_rect.is_valid:
                continue
            if exclude_refs and el.ref in exclude_refs:
                continue
            if roles is not None and el.role.strip().lower() not in roles:
                continue
            if predicate is not None and not predicate(el):
                continue
            score = _score_element_match(el, query)
            if score >= min_score:
                scored.append((score, el))
        scored.sort(
            key=lambda item: (
                -item[0],
                0 if item[1].source in ("swing", "jab") else 1,
                item[1].window_rect.y,
                item[1].window_rect.x,
            )
        )
        return scored

    def _find_best_element(
        self,
        query: str,
        *,
        elements: list[UIElement] | None = None,
        roles: set[str] | None = None,
        exclude_refs: set[str] | None = None,
        min_score: float = 0.45,
        predicate: Callable[[UIElement], bool] | None = None,
    ) -> UIElement | None:
        scored = self._find_scored_elements(
            query,
            elements=elements,
            roles=roles,
            exclude_refs=exclude_refs,
            min_score=min_score,
            predicate=predicate,
        )
        return scored[0][1] if scored else None

    def _window_for_element(
        self, el: UIElement, windows: list[WindowInfo], fallback: WindowInfo
    ) -> WindowInfo:
        by_hwnd = {w.hwnd: w for w in windows}
        if el.hwnd and el.hwnd in by_hwnd:
            return by_hwnd[el.hwnd]
        if el.hwnd:
            queried = self.win32.get_window_info(el.hwnd)
            if queried is not None:
                return queried
        for w in windows:
            if w.rect.contains(el.screen_rect.center_x, el.screen_rect.center_y):
                return w
        return fallback

    def _find_tab_element(self, tab: str, elements: list[UIElement]) -> UIElement | None:
        labels = _TAB_LABELS[tab]
        tab_roles = {"page tab", "push button", "toggle button", "radio button", "label", "ocr_text"}
        for label in labels:
            el = self._find_best_element(
                label,
                elements=elements,
                roles=tab_roles,
                min_score=0.65,
                predicate=lambda e: _norm_center(e)[1] <= 260.0,
            )
            if el is not None:
                return el
        for label in labels:
            el = self._find_best_element(
                label,
                elements=elements,
                roles=tab_roles,
                min_score=0.60,
            )
            if el is not None:
                return el
        return None

    def _find_hclk_input(self, elements: list[UIElement]) -> UIElement | None:
        editable_inputs = [
            el
            for el in elements
            if el.screen_rect.is_valid
            and (
                el.role.strip().lower() in {"text", "spin box", "editbar"}
                or ("editable" in el.states and el.source in ("swing", "jab"))
            )
        ]

        for el in editable_inputs:
            if "hclk" in _normalize_text(f"{el.name} {el.description}"):
                return el

        anchor = self._find_best_element(
            "HCLK (MHz)", elements=elements, min_score=0.58
        ) or self._find_best_element("HCLK", elements=elements, min_score=0.65)
        if anchor is None:
            return None

        if editable_inputs:
            best_el: UIElement | None = None
            best_dist = float("inf")
            for cand in editable_inputs:
                dx = cand.screen_rect.center_x - anchor.screen_rect.center_x
                dy = cand.screen_rect.center_y - anchor.screen_rect.center_y
                if -25 <= dy <= 160 and -80 <= dx <= 260:
                    dist = math.hypot(dx * 0.7, dy)
                    if dist < best_dist:
                        best_dist = dist
                        best_el = cand
            if best_el is not None:
                return best_el

        numeric_ocr = [
            el
            for el in elements
            if el.source == "ocr"
            and el.ref != anchor.ref
            and el.screen_rect.is_valid
            and _NUMERIC_RE.match(el.name.strip())
        ]
        if numeric_ocr:
            best_num: UIElement | None = None
            best_dist = float("inf")
            for cand in numeric_ocr:
                dx = cand.screen_rect.center_x - anchor.screen_rect.center_x
                dy = cand.screen_rect.center_y - anchor.screen_rect.center_y
                if -15 <= dy <= 140 and -40 <= dx <= 220:
                    dist = math.hypot(dx * 0.7, dy)
                    if dist < best_dist:
                        best_dist = dist
                        best_num = cand
            if best_num is not None:
                return best_num

        if self.last_observation is not None and self.last_observation.active_window.rect.is_valid:
            wrect = self.last_observation.active_window.rect
            est_w = max(40, anchor.screen_rect.width)
            est_h = max(18, round(wrect.height * 0.022))
            est_x = anchor.screen_rect.center_x - est_w // 2
            est_y = anchor.screen_rect.bottom + max(6, round(wrect.height * 0.008))
            est_rect = Rect(est_x, est_y, est_w, est_h)
            return UIElement(
                ref="__hclk_anchor_offset__",
                source="ocr",
                role="text",
                name="HCLK (MHz)",
                screen_rect=est_rect,
                window_rect=est_rect.relative_to(wrect),
                norm_rect=est_rect.to_normalized(wrect),
                hwnd=self.last_observation.active_window.hwnd,
            )
        return None

    def _find_selector_part_number_field(self, elements: list[UIElement]) -> UIElement | None:
        text_inputs = [
            el
            for el in elements
            if el.screen_rect.is_valid
            and (
                el.role.strip().lower() in {"text", "editbar"}
                or ("editable" in el.states and el.role.strip().lower() == "combo box")
            )
            and "search for a filter" not in _normalize_text(f"{el.name} {el.description}")
        ]
        for el in text_inputs:
            combined = _normalize_text(f"{el.name} {el.description}")
            if "commercial part number" in combined or "part number" in combined:
                return el

        anchor = self._find_best_element("Commercial Part Number", elements=elements, min_score=0.55)
        if anchor is not None and text_inputs:
            # Prefer editable input on the exact same row directly to the right of the label.
            same_row = [
                cand
                for cand in text_inputs
                if abs(cand.screen_rect.center_y - anchor.screen_rect.center_y) <= 28
                and cand.screen_rect.center_x > anchor.screen_rect.x
                and (cand.screen_rect.center_x - anchor.screen_rect.center_x) <= 320
            ]
            if same_row:
                same_row.sort(key=lambda c: c.screen_rect.x)
                return same_row[0]

            best_el: UIElement | None = None
            best_dist = float("inf")
            for cand in text_inputs:
                dx = cand.screen_rect.center_x - anchor.screen_rect.center_x
                dy = cand.screen_rect.center_y - anchor.screen_rect.center_y
                if -20 <= dy <= 120 and abs(dx) <= 260:
                    dist = math.hypot(dx * 0.5, dy)
                    if dist < best_dist:
                        best_dist = dist
                        best_el = cand
            if best_el is not None:
                return best_el

        left_inputs = [
            el
            for el in text_inputs
            if _norm_center(el)[0] < 450.0 and _norm_center(el)[1] < 450.0
        ]
        if left_inputs:
            left_inputs.sort(key=lambda e: (e.window_rect.y, e.window_rect.x))
            return left_inputs[0]
        return anchor

    @staticmethod
    def _is_progress_animating(dialogs: list[WindowInfo], elements: list[UIElement]) -> bool:
        if not dialogs:
            return False
        dialog_hwnds = {d.hwnd for d in dialogs}
        for el in elements:
            if el.hwnd in dialog_hwnds and el.role.strip().lower() == "progress bar":
                return True
        for d in dialogs:
            title_low = _normalize_text(d.title)
            if any(k in title_low for k in _PROGRESS_KEYWORDS):
                return True
        return False

    @staticmethod
    def _match_text_in_elements_and_titles(
        needle: str,
        active_win: WindowInfo,
        main_win: WindowInfo | None,
        elements: list[UIElement],
    ) -> str:
        for el in elements:
            for raw in (el.name, el.value, el.description):
                if raw and needle in _normalize_text(raw):
                    return raw.strip()
        for win in (active_win, main_win):
            if win is not None and win.title and needle in _normalize_text(win.title):
                return win.title.strip()
        return ""

    # ------------------------------------------------------------------
    # TOOL 1: session(...)
    # ------------------------------------------------------------------

    def session(
        self,
        action: str,
        target_hwnd: int = 0,
        ioc_path: str = "",
        maximize: bool = False,
        enable_jab: bool = True,
        x: int = 0,
        y: int = 0,
        width: int = 0,
        height: int = 0,
        vision_mode: str = "",
        default_coord_space: str = "",
        default_overlay: str = "",
        image_detail: str = "",
        image_format: str = "",
        ocr_enabled: bool | None = None,
        timeout_sec: float = 35.0,
    ) -> dict[str, Any]:
        """Manage STM32CubeMX lifecycle, session configuration, status, and windows."""
        with self._lock:
            raw_action = (action or "").strip().lower()
            norm_action = _SESSION_ACTION_ALIASES.get(raw_action, raw_action)
            if norm_action not in _VALID_SESSION_ACTIONS:
                raise ValueError(
                    f"Invalid session action {action!r}; expected one of: "
                    f"{', '.join(sorted(_VALID_SESSION_ACTIONS))}"
                )

            if norm_action == "status":
                return self._session_status()
            if norm_action == "configure":
                return self._session_configure(
                    vision_mode=vision_mode,
                    default_coord_space=default_coord_space,
                    default_overlay=default_overlay,
                    image_detail=image_detail,
                    image_format=image_format,
                    ocr_enabled=ocr_enabled,
                )
            if norm_action == "launch":
                return self._session_launch(
                    ioc_path=ioc_path,
                    timeout_sec=timeout_sec,
                    maximize=maximize,
                    enable_jab=enable_jab,
                )
            if norm_action == "list_windows":
                windows = self.win32.find_cubemx_windows()
                main_win = self.win32.get_main_window(windows)
                active_win = self.win32.get_active_window(windows)
                return {
                    "status": "applied",
                    "action": "list_windows",
                    "revision": self._revision,
                    "window_count": len(windows),
                    "windows": [w.to_dict() for w in windows],
                    "dialogs_and_popups": [
                        w.to_dict() for w in windows if w.is_dialog or w.is_popup
                    ],
                    "main_window": main_win.to_dict() if main_win is not None else None,
                    "active_window": active_win.to_dict() if active_win is not None else None,
                }

            windows = self._require_cubemx_windows()
            main_win = self.win32.get_main_window(windows)
            active_win = self.win32.get_active_window(windows) or windows[0]

            if norm_action in ("close_dialog", "close_app"):
                self.decision_gate.reconcile_direct_dialog_close(self._get_open_dialogs(windows))
                if self.decision_gate.is_locked:
                    return self._pending_decision_payload()

            if norm_action == "close_dialog":
                dlg: WindowInfo | None = None
                if target_hwnd:
                    dlg = next(
                        (
                            w
                            for w in windows
                            if w.hwnd == target_hwnd and (w.is_dialog or w.is_popup)
                        ),
                        None,
                    )
                    if dlg is None:
                        raise RuntimeError(
                            f"Window {target_hwnd} is not an open STM32CubeMX dialog or popup."
                        )
                else:
                    dlg = next(
                        (
                            w
                            for w in windows
                            if (w.is_dialog or w.is_popup) and w.is_visible and not w.is_minimized
                        ),
                        None,
                    )
                    if dlg is None:
                        raise RuntimeError(
                            "No STM32CubeMX dialog or popup window is currently open."
                        )

                method = "wm_close"
                self.win32.close_window(dlg.hwnd)
                closed = self._wait_until_window_closed(dlg.hwnd, timeout_sec=0.6)
                if not closed:
                    method = "escape_fallback"
                    self._exec_keys(dlg, ["escape"])
                    closed = self._wait_until_window_closed(dlg.hwnd, timeout_sec=0.5)

                self._revision += 1
                post_dialogs = self._get_open_dialogs(self.win32.find_cubemx_windows())
                self.decision_gate.reconcile_direct_dialog_close(post_dialogs)
                return {
                    "status": "applied" if closed else "not_applied",
                    "action": "close_dialog",
                    "closed": closed,
                    "method": method,
                    "target_hwnd": dlg.hwnd,
                    "window": dlg.to_dict(),
                    "revision": self._revision,
                }

            if norm_action == "close_app":
                target = (
                    self._resolve_window_by_hwnd(windows, target_hwnd) or main_win or windows[0]
                )
                ok = bool(self.win32.close_window(target.hwnd))
                time.sleep(0.2)
                self._revision += 1
                remaining = self.win32.find_cubemx_windows()
                confirm_dialogs = self._get_open_dialogs(remaining)
                if confirm_dialogs:
                    dlg_info = self._inspect_dialog(confirm_dialogs[0])
                    if dlg_info["classification"] == "decision_required":
                        return self._open_modal_decision(confirm_dialogs[0], dlg_info)
                return {
                    "status": "applied" if ok else "not_applied",
                    "action": "close_app",
                    "target_hwnd": target.hwnd,
                    "window": target.to_dict(),
                    "confirmation_dialog_open": bool(confirm_dialogs),
                    "dialogs": [w.to_dict() for w in confirm_dialogs],
                    "revision": self._revision,
                }

            # focus / maximize / restore / minimize / move_resize
            if target_hwnd:
                target = self._resolve_window_by_hwnd(windows, target_hwnd)
                if target is None:
                    raise ValueError(f"Window handle {target_hwnd} not found.")
            elif norm_action == "focus":
                target = active_win
            else:
                target = main_win or active_win

            if norm_action == "focus":
                ok = bool(self.win32.focus_window(target.hwnd))
            elif norm_action == "maximize":
                ok = bool(self.win32.maximize_window(target.hwnd))
            elif norm_action == "restore":
                ok = bool(self.win32.restore_window(target.hwnd))
            elif norm_action == "minimize":
                ok = bool(self.win32.minimize_window(target.hwnd))
            else:
                if width <= 0 or height <= 0:
                    raise ValueError(
                        f"move_resize requires positive width and height, got width={width}, height={height}."
                    )
                ok = bool(
                    self.win32.move_resize_window(
                        target.hwnd, int(x), int(y), int(width), int(height)
                    )
                )

            time.sleep(0.08)
            updated = self.win32.get_window_info(target.hwnd) or target
            return {
                "status": "applied" if ok else "not_applied",
                "action": norm_action,
                "window": updated.to_dict(),
                "revision": self._revision,
            }

    def _session_status(self) -> dict[str, Any]:
        windows = self.win32.find_cubemx_windows()
        main_win = self.win32.get_main_window(windows)
        active_win = self.win32.get_active_window(windows)
        self.decision_gate.reconcile_direct_dialog_close(self._get_open_dialogs(windows))

        if self.config.jab_enabled:
            self._ensure_jab_started()
        jab_ready = bool(self.jab.is_ready)

        jab_attached = False
        jab_version_info: dict[str, str] | None = None
        if jab_ready and windows:
            probe_hwnds: list[int] = []
            if active_win is not None:
                probe_hwnds.append(active_win.hwnd)
            if main_win is not None and main_win.hwnd not in probe_hwnds:
                probe_hwnds.append(main_win.hwnd)
            for hwnd in probe_hwnds:
                try:
                    if self.jab.is_java_window(hwnd):
                        jab_attached = True
                        jab_version_info = self.jab.get_version_info(hwnd)
                        break
                except Exception:
                    continue

        try:
            ocr_status = self.ocr.check_available()
        except Exception as exc:
            ocr_status = {"available": False, "error": str(exc)}

        cached_elements: list[UIElement] = []
        if (
            active_win is not None
            and self.last_observation is not None
            and self.last_observation.active_window.hwnd == active_win.hwnd
            and self.last_observation.active_window.title == active_win.title
        ):
            cached_elements = self.last_observation.elements

        screen_type = self._classify_screen_type(active_win, main_win, cached_elements)
        active_ioc_path = self._detect_active_ioc_path(main_win, windows)

        swing_attached = self._ensure_swing_observer(windows, allow_dynamic_attach=False) if windows else False

        return {
            "status": "applied",
            "running": bool(windows),
            "revision": self._revision,
            "active_ioc_path": active_ioc_path,
            "ioc_backup_path": self._backed_up_iocs.get(active_ioc_path, ""),
            "installation": dict(self.config.installation),
            "swing_observer": {
                "attached": swing_attached,
                "pid": self.swing_observer.pid,
                "port": self.swing_observer.port,
                "last_error": self.swing_observer.last_error,
            },
            "jab": {
                "enabled": self.config.jab_enabled,
                "ready": jab_ready,
                "dll_path": self.jab.dll_path or self.config.installation.get("jab_dll", ""),
                "attached": jab_attached,
                "version_info": jab_version_info,
                "last_error": self.jab.last_error,
            },
            "ocr": ocr_status,
            "window_count": len(windows),
            "windows": [w.to_dict() for w in windows],
            "dialogs_and_popups": [w.to_dict() for w in windows if w.is_dialog or w.is_popup],
            "main_window": main_win.to_dict() if main_win is not None else None,
            "active_window": active_win.to_dict() if active_win is not None else None,
            "screen_type": screen_type,
            "decision_gate": self.decision_gate.get_audit_summary(),
            "session_config": self.config.to_dict(),
        }

    def _session_configure(
        self,
        *,
        vision_mode: str = "",
        default_coord_space: str = "",
        default_overlay: str = "",
        image_detail: str = "",
        image_format: str = "",
        ocr_enabled: bool | None = None,
    ) -> dict[str, Any]:
        new_vision: VisionMode | None = None
        new_coord: CoordSpace | None = None
        new_overlay: OverlayMode | None = None
        new_detail: ImageDetail | None = None
        new_format: ImageFormat | None = None

        if vision_mode:
            low = vision_mode.strip().lower()
            if low not in _VALID_VISION_MODES:
                raise ValueError(
                    f"Invalid vision_mode {vision_mode!r}; expected one of: "
                    f"{', '.join(sorted(_VALID_VISION_MODES))}"
                )
            new_vision = cast(VisionMode, low)

        if default_coord_space:
            low = default_coord_space.strip().lower()
            if low not in _VALID_COORD_SPACES:
                raise ValueError(
                    f"Invalid default_coord_space {default_coord_space!r}; expected one of: "
                    f"{', '.join(sorted(_VALID_COORD_SPACES))}"
                )
            new_coord = cast(CoordSpace, low)

        if default_overlay:
            low = default_overlay.strip().lower()
            if low not in _VALID_OVERLAYS:
                raise ValueError(
                    f"Invalid default_overlay {default_overlay!r}; expected one of: "
                    f"{', '.join(sorted(_VALID_OVERLAYS))}"
                )
            new_overlay = cast(OverlayMode, low)

        if image_detail:
            low = image_detail.strip().lower()
            if low not in _VALID_DETAILS:
                raise ValueError(
                    f"Invalid image_detail {image_detail!r}; expected one of: "
                    f"{', '.join(sorted(_VALID_DETAILS))}"
                )
            new_detail = cast(ImageDetail, low)

        if image_format:
            new_format = _normalize_image_format(image_format)

        if new_vision is not None:
            self.config.vision_mode = new_vision
        if new_coord is not None:
            self.config.default_coord_space = new_coord
        if new_overlay is not None:
            self.config.default_overlay = new_overlay
        if new_detail is not None:
            self.config.image_detail = new_detail
        if new_format is not None:
            self.config.image_format = new_format
        if ocr_enabled is not None:
            self.config.ocr_enabled = bool(ocr_enabled)

        cfg_dict = self.config.to_dict()
        return {
            "status": "applied",
            "action": "configure",
            "revision": self._revision,
            **cfg_dict,
            "session_config": cfg_dict,
        }

    def _session_launch(
        self,
        *,
        ioc_path: str = "",
        timeout_sec: float = 35.0,
        maximize: bool = False,
        enable_jab: bool = True,
    ) -> dict[str, Any]:
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be greater than 0.")

        cleaned_ioc = (ioc_path or "").strip()
        notes: list[str] = []

        if not cleaned_ioc:
            existing = self.win32.find_cubemx_windows()
            if existing:
                target = (
                    self.win32.get_main_window(existing)
                    or self.win32.get_active_window(existing)
                    or existing[0]
                )
                self.win32.focus_window(target.hwnd)
                if maximize:
                    self.win32.maximize_window(target.hwnd)
                    time.sleep(0.15)
                    refreshed = self.win32.get_window_info(target.hwnd)
                    if refreshed is not None:
                        target = refreshed

                swing_attached = self._ensure_swing_observer(existing)
                jab_attached = False
                if enable_jab and not swing_attached:
                    self._jab_failed_dll = ""
                    if self._ensure_jab_started(force=True):
                        jab_attached = self._wait_for_jab_attach(target.hwnd, timeout_sec=1.5)

                detected = self._detect_active_ioc_path(target, existing)
                notes.append("Focused already-running STM32CubeMX window.")
                if swing_attached:
                    notes.append("Connected read-only Swing Observer (~15 ms UI inspection).")
                elif enable_jab and not jab_attached:
                    notes.append(
                        "Java Access Bridge did not attach to this already-running "
                        "STM32CubeMX instance (OCR + vision remain active)."
                    )

                return {
                    "status": "already_set",
                    "action": "launch",
                    "launched": False,
                    "pid": target.pid,
                    "window": target.to_dict(),
                    "swing_observer_attached": swing_attached,
                    "jab_attached": jab_attached,
                    "active_ioc_path": detected,
                    "revision": self._revision,
                    "notes": notes,
                }

        if enable_jab:
            self._jab_failed_dll = ""
            self._ensure_jab_started(force=True)

        extra_jvm_flags: list[str] = []
        agent_prep = None
        if isinstance(self.win32, Win32Backend):
            jre_dir = self.config.installation.get("jre_dir", "")
            if jre_dir:
                self.swing_observer.set_jre_dir(jre_dir)
                agent_prep = self.swing_observer.prepare_launch_agent()
                if agent_prep is not None:
                    extra_jvm_flags.append(agent_prep[0])

        launch_kwargs: dict[str, Any] = {
            "installation": self.config.installation,
            "ioc_path": cleaned_ioc,
            "enable_jab": enable_jab,
            "timeout_sec": timeout_sec,
            "maximize": maximize,
        }
        if extra_jvm_flags:
            launch_kwargs["extra_jvm_flags"] = extra_jvm_flags
        pid, main_win = _call_with_supported_kwargs(self.win32.launch_cubemx, **launch_kwargs)
        self.win32.focus_window(main_win.hwnd)

        swing_attached = False
        if agent_prep is not None:
            _, obs_port, obs_token, obs_info = agent_prep
            swing_attached = self.swing_observer.register_launched(
                pid, obs_port, obs_token, obs_info
            )
            if swing_attached:
                notes.append(f"Read-only Swing Observer active on 127.0.0.1:{obs_port}.")

        jab_attached = False
        if enable_jab:
            if self._ensure_jab_started(force=True):
                jab_wait = 1.0 if swing_attached else 5.0
                jab_attached = self._wait_for_jab_attach(main_win.hwnd, timeout_sec=jab_wait)
            if not jab_attached and not swing_attached:
                err_hint = f" ({self.jab.last_error})" if self.jab.last_error else ""
                notes.append(
                    f"STM32CubeMX launched, but JAB handshake did not complete yet{err_hint}. "
                    "OCR + vision fallback remain available."
                )

        if cleaned_ioc:
            try:
                resolved_ioc = Path(cleaned_ioc).resolve()
                if resolved_ioc.is_file():
                    self._active_ioc_path = str(resolved_ioc)
                    self.decision_gate.set_project_ioc(self._active_ioc_path)
            except OSError:
                pass
            notes.append(f"Launched STM32CubeMX with project: {cleaned_ioc}")
        else:
            self._active_ioc_path = ""
            notes.append("Launched STM32CubeMX.")

        self._revision += 1
        return {
            "status": "applied",
            "action": "launch",
            "launched": True,
            "pid": pid,
            "window": main_win.to_dict(),
            "swing_observer_attached": swing_attached,
            "jab_attached": jab_attached,
            "active_ioc_path": self._active_ioc_path,
            "revision": self._revision,
            "notes": notes,
        }

    # ------------------------------------------------------------------
    # TOOL 2: observe(...)
    # ------------------------------------------------------------------

    def observe(
        self,
        scope: str = "all",
        include_image: bool | None = None,
        overlay: str = "",
        detail: str = "",
        include_ocr: bool | None = None,
        include_all_elements: bool = False,
        target_hwnd: int = 0,
        save_path: str = "",
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        """Capture and fuse scoped JAB + OCR + Win32 state and optional annotated screenshot."""
        with self._lock:
            norm_scope = (scope or "all").strip().lower()
            if norm_scope not in _VALID_OBSERVE_SCOPES:
                raise ValueError(
                    f"Invalid scope {scope!r}; expected one of: "
                    f"{', '.join(sorted(_VALID_OBSERVE_SCOPES))}"
                )

            eff_overlay_raw = (overlay or self.config.default_overlay).strip().lower()
            if eff_overlay_raw not in _VALID_OVERLAYS:
                raise ValueError(
                    f"Invalid overlay {overlay!r}; expected one of: {', '.join(sorted(_VALID_OVERLAYS))}"
                )
            eff_overlay = cast(OverlayMode, eff_overlay_raw)

            eff_detail_raw = (detail or self.config.image_detail).strip().lower()
            if eff_detail_raw not in _VALID_DETAILS:
                raise ValueError(
                    f"Invalid detail {detail!r}; expected one of: {', '.join(sorted(_VALID_DETAILS))}"
                )
            max_dim = 1536 if eff_detail_raw == "high" else 1280
            eff_ocr = self.config.ocr_enabled if include_ocr is None else bool(include_ocr)
            want_image = self.config.should_include_image(include_image)

            windows = self._require_cubemx_windows()
            open_dialogs = self._get_open_dialogs(windows)
            self.decision_gate.reconcile_direct_dialog_close(open_dialogs)

            prefer_dialog = norm_scope in ("all", "dialog")
            target, main_win = self._select_observation_target(
                windows, target_hwnd, prefer_dialog=prefer_dialog
            )
            notes: list[str] = []

            if norm_scope == "dialog" and not target.is_dialog:
                notes.append("No modal dialog is currently open; observing active window.")

            if target.is_minimized:
                self.win32.restore_window(target.hwnd)
                time.sleep(0.15)
                refreshed = self.win32.get_window_info(target.hwnd)
                if refreshed is not None:
                    target = refreshed
                notes.append("Restored minimized STM32CubeMX window prior to capture.")

            scope_norm_box = _SCOPE_NORMALIZED_RECTS[norm_scope]
            scope_rect: Rect | None = None
            if scope_norm_box is not None and not target.is_dialog and target.rect.is_valid:
                nx1, ny1, nx2, ny2 = scope_norm_box
                scope_rect = CoordinateMapper.to_screen_rect(
                    nx1, ny1, nx2, ny2, "normalized", target.rect
                )

            popups_present = any(w.is_popup for w in windows)
            overlapping_dialogs = any(
                w.is_dialog
                and w.hwnd != target.hwnd
                and w.is_visible
                and not w.is_minimized
                and w.rect.intersect(target.rect).is_valid
                for w in windows
            )
            prefer_desktop = bool(popups_present or overlapping_dialogs)

            jab_elements, jab_available, truncated, truncation_reason = self._walk_jab_windows(
                target=target,
                main_win=main_win,
                windows=windows,
                interactive_only=not include_all_elements,
                scope_rect=scope_rect,
            )
            if self.config.jab_enabled and not jab_available:
                notes.append(
                    "JAB tree unavailable for this window; relying on OCR and visual coordinates."
                )

            # Fast path: when the in-process Swing Observer already returned rich Swing widgets
            # and we are NOT observing a Java2D canvas (pinout/clock), skip slow WinRT OCR unless
            # the caller explicitly passed include_ocr=True.
            used_swing_observer = any(el.source == "swing" for el in jab_elements)
            prelim_screen = self._classify_screen_type(target, main_win, jab_elements)
            need_ocr = eff_ocr
            if (
                include_ocr is None
                and used_swing_observer
                and len(jab_elements) >= 3
                and norm_scope not in ("pinout", "clock")
                and prelim_screen not in ("clock_config",)
            ):
                need_ocr = False

            pil_img: Image.Image | None = None
            capture_method = ""
            cap_latency_ms = 0.0
            if want_image or need_ocr:
                t0 = time.monotonic()
                pil_img, capture_method = self.capture.capture_window(
                    target.hwnd,
                    target.rect,
                    prefer_desktop=prefer_desktop,
                )
                cap_latency_ms = (time.monotonic() - t0) * 1000.0

            ocr_elements: list[UIElement] = []
            if need_ocr and pil_img is not None:
                try:
                    if scope_rect is not None and scope_rect.is_valid and target.rect.is_valid:
                        sx_r = pil_img.width / float(max(1, target.rect.width))
                        sy_r = pil_img.height / float(max(1, target.rect.height))
                        cx1 = max(0, min(pil_img.width - 1, round((scope_rect.x - target.rect.x) * sx_r)))
                        cy1 = max(0, min(pil_img.height - 1, round((scope_rect.y - target.rect.y) * sy_r)))
                        cx2 = max(
                            cx1 + 1,
                            min(pil_img.width, round((scope_rect.right - target.rect.x) * sx_r)),
                        )
                        cy2 = max(
                            cy1 + 1,
                            min(pil_img.height, round((scope_rect.bottom - target.rect.y) * sy_r)),
                        )
                        ocr_crop = pil_img.crop((cx1, cy1, cx2, cy2))
                        ocr_items = self.ocr.recognize_image(ocr_crop)
                        ocr_scale_x = scope_rect.width / float(max(1, ocr_crop.width))
                        ocr_scale_y = scope_rect.height / float(max(1, ocr_crop.height))
                        ocr_src_rect = scope_rect
                    else:
                        ocr_items = self.ocr.recognize_image(pil_img)
                        ocr_scale_x = target.rect.width / float(max(1, pil_img.width))
                        ocr_scale_y = target.rect.height / float(max(1, pil_img.height))
                        ocr_src_rect = target.rect

                    ocr_elements = ocr_items_to_ui_elements(
                        ocr_items,
                        source_rect=ocr_src_rect,
                        window_rect=target.rect,
                        existing_jab_elements=jab_elements,
                        start_index=1,
                        scale_x=ocr_scale_x,
                        scale_y=ocr_scale_y,
                    )
                    for el in ocr_elements:
                        el.hwnd = target.hwnd
                except Exception as exc:
                    logger.warning("WinRT OCR failed during observe: %s", exc)
                    notes.append(f"OCR skipped due to error: {exc}")

            all_elements = [*jab_elements, *ocr_elements]
            screen_type = self._classify_screen_type(target, main_win, all_elements)
            active_ioc_path = self._detect_active_ioc_path(main_win, windows)
            if active_ioc_path:
                self.decision_gate.set_project_ioc(active_ioc_path)

            self._revision += 1
            self._element_index = {el.ref: el for el in all_elements}
            pending_dict = (
                self.decision_gate.pending.to_prompt_dict()
                if self.decision_gate.is_locked and self.decision_gate.pending is not None
                else None
            )

            obs = UIObservation(
                screen_type=screen_type,
                active_window=target,
                windows=windows,
                elements=all_elements,
                jab_available=jab_available,
                jab_element_count=len(jab_elements),
                ocr_element_count=len(ocr_elements),
                active_ioc_path=active_ioc_path,
                capture=None,
                notes=notes,
                revision=self._revision,
                scope=norm_scope,
                truncated=truncated,
                truncation_reason=truncation_reason,
                pending_decision=pending_dict,
            )
            self.last_observation = obs

            if not want_image or pil_img is None:
                return obs.to_summary_dict(), None

            annotated = self.capture.render_overlay(
                pil_img,
                all_elements,
                target.rect,
                target.rect,
                eff_overlay,
            )
            eff_save = self._resolve_save_path(
                save_path, prefix=f"observe_{norm_scope}", fmt=self.config.image_format
            )
            cap_result = self.capture.encode_capture(
                annotated,
                source_rect=target.rect,
                window_rect=target.rect,
                capture_method=capture_method,
                max_dim=max_dim,
                fmt=self.config.image_format,
                quality=self.config.image_quality,
                save_path=eff_save,
                latency_ms=cap_latency_ms,
            )
            obs.capture = cap_result
            self.last_capture = cap_result
            return obs.to_summary_dict(), cap_result

    # ------------------------------------------------------------------
    # TOOL 3: inspect(...)
    # ------------------------------------------------------------------

    def inspect(
        self,
        kind: str,
        query: str = "",
        role: str = "",
        ref: str = "",
        pane: str = "",
        x1: float = -1.0,
        y1: float = -1.0,
        x2: float = -1.0,
        y2: float = -1.0,
        coord_space: str = "",
        run_ocr: bool = True,
        overlay: str = "none",
        image_format: str = "png",
        save_path: str = "",
        include_image: bool | None = None,
        max_results: int = 30,
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        """Read-only deep inspection: find elements, region crop, table, combo items, or conflicts."""
        with self._lock:
            norm_kind = (kind or "").strip().lower()
            if norm_kind not in _VALID_INSPECT_KINDS:
                raise ValueError(
                    f"Invalid inspect kind {kind!r}; expected one of: "
                    f"{', '.join(sorted(_VALID_INSPECT_KINDS))}"
                )

            if norm_kind == "find":
                return self._inspect_find(query=query, role=role, max_results=max_results), None
            if norm_kind == "region":
                return self._inspect_region(
                    pane=pane,
                    x1=x1,
                    y1=y1,
                    x2=x2,
                    y2=y2,
                    coord_space=coord_space,
                    run_ocr=run_ocr,
                    overlay=overlay,
                    image_format=image_format,
                    save_path=save_path,
                    include_image=include_image,
                )
            if norm_kind == "table":
                return self._inspect_table(ref=ref, query=query, pane=pane), None
            if norm_kind == "combo":
                return self._inspect_combo(ref=ref, query=query, pane=pane), None
            return self._inspect_conflicts(), None

    def _inspect_find(self, *, query: str, role: str, max_results: int) -> dict[str, Any]:
        limit = max(1, int(max_results))
        role_filter = _normalize_text(role)

        if not self._element_index:
            self.observe(include_image=False, include_all_elements=True)

        def _search(pool: list[UIElement]) -> list[tuple[float, UIElement]]:
            out: list[tuple[float, UIElement]] = []
            for el in pool:
                if role_filter and role_filter not in _normalize_text(el.role):
                    continue
                score = _score_element_match(el, query)
                if score > 0.0:
                    out.append((score, el))
            if query.strip():
                out.sort(
                    key=lambda item: (
                        -item[0],
                        0 if item[1].source in ("swing", "jab") else 1,
                        item[1].window_rect.y,
                        item[1].window_rect.x,
                    )
                )
            return out

        cached = list(self._element_index.values())
        scored = _search(cached)
        if not scored and query.strip():
            self.observe(include_image=False, include_all_elements=True)
            cached = list(self._element_index.values())
            scored = _search(cached)

        return {
            "kind": "find",
            "revision": self._revision,
            "query": query,
            "role": role,
            "total_cached": len(cached),
            "match_count": len(scored),
            "matches": [el.to_compact_dict() for _, el in scored[:limit]],
        }

    def _inspect_region(
        self,
        *,
        pane: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        coord_space: str,
        run_ocr: bool,
        overlay: str,
        image_format: str,
        save_path: str,
        include_image: bool | None,
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        eff_overlay_raw = (overlay or "none").strip().lower()
        if eff_overlay_raw not in _VALID_OVERLAYS:
            raise ValueError(
                f"Invalid overlay {overlay!r}; expected one of: {', '.join(sorted(_VALID_OVERLAYS))}"
            )
        eff_overlay = cast(OverlayMode, eff_overlay_raw)
        eff_fmt = _normalize_image_format(image_format or "png")

        eff_cs_raw = (coord_space or self.config.default_coord_space).strip().lower()
        if eff_cs_raw not in _VALID_COORD_SPACES:
            raise ValueError(
                f"Invalid coord_space {coord_space!r}; expected one of: "
                f"{', '.join(sorted(_VALID_COORD_SPACES))}"
            )
        eff_cs = cast(CoordSpace, eff_cs_raw)

        windows = self._require_cubemx_windows()
        main_win = self.win32.get_main_window(windows)
        active_win = self.win32.get_active_window(windows) or main_win or windows[0]

        norm_pane = (pane or "").strip().lower()
        if norm_pane:
            if norm_pane not in _VALID_REGION_PANES:
                raise ValueError(
                    f"Unknown pane {pane!r}; valid panes: {', '.join(sorted(_VALID_REGION_PANES))}"
                )
            if norm_pane == "active_dialog":
                dlg = next(
                    (w for w in windows if w.is_dialog and w.is_visible and not w.is_minimized),
                    None,
                )
                if dlg is None:
                    raise RuntimeError(
                        "No active STM32CubeMX dialog is open for pane='active_dialog'."
                    )
                ref_win = dlg
                region_rect = dlg.rect
            else:
                ref_win = main_win or active_win
                if ref_win.is_minimized:
                    self.win32.restore_window(ref_win.hwnd)
                    time.sleep(0.15)
                    ref_win = self.win32.get_window_info(ref_win.hwnd) or ref_win
                nx1, ny1, nx2, ny2 = _REGION_PANE_RECTS[norm_pane]
                region_rect = CoordinateMapper.to_screen_rect(
                    nx1, ny1, nx2, ny2, "normalized", ref_win.rect
                )
        else:
            if x1 == -1.0 and y1 == -1.0 and x2 == -1.0 and y2 == -1.0:
                raise ValueError(
                    "Specify either a named 'pane' or explicit box coordinates (x1, y1, x2, y2)."
                )
            ref_win = active_win if active_win.is_dialog else (main_win or active_win)
            if ref_win.is_minimized:
                self.win32.restore_window(ref_win.hwnd)
                time.sleep(0.15)
                ref_win = self.win32.get_window_info(ref_win.hwnd) or ref_win
            region_rect = CoordinateMapper.to_screen_rect(
                x1, y1, x2, y2, eff_cs, ref_win.rect, self.last_capture
            )
            if not region_rect.is_valid:
                raise ValueError(
                    f"Capture region has zero or negative area: {region_rect.to_dict()}."
                )

        has_overlap = any(
            (w.is_popup or (w.is_dialog and w.hwnd != ref_win.hwnd))
            and w.is_visible
            and not w.is_minimized
            and w.rect.intersect(region_rect).is_valid
            for w in windows
        )
        inside_ref = (
            region_rect.x >= ref_win.rect.x
            and region_rect.y >= ref_win.rect.y
            and region_rect.right <= ref_win.rect.right
            and region_rect.bottom <= ref_win.rect.bottom
        )

        t0 = time.monotonic()
        if not has_overlap and inside_ref and ref_win.rect.is_valid:
            full_img, base_method = self.capture.capture_window(
                ref_win.hwnd, ref_win.rect, prefer_desktop=False
            )
            sx_ratio = full_img.width / float(max(1, ref_win.rect.width))
            sy_ratio = full_img.height / float(max(1, ref_win.rect.height))
            cx1 = max(0, min(full_img.width - 1, round((region_rect.x - ref_win.rect.x) * sx_ratio)))
            cy1 = max(0, min(full_img.height - 1, round((region_rect.y - ref_win.rect.y) * sy_ratio)))
            cx2 = max(
                cx1 + 1,
                min(full_img.width, round((region_rect.right - ref_win.rect.x) * sx_ratio)),
            )
            cy2 = max(
                cy1 + 1,
                min(full_img.height, round((region_rect.bottom - ref_win.rect.y) * sy_ratio)),
            )
            region_img = full_img.crop((cx1, cy1, cx2, cy2))
            capture_method = f"{base_method}_crop"
        else:
            region_img, capture_method = self.capture.capture_screen_rect(region_rect)
        cap_latency_ms = (time.monotonic() - t0) * 1000.0

        region_elements: list[UIElement] = []
        notes: list[str] = []
        if run_ocr:
            ocr_scale_x = region_rect.width / float(max(1, region_img.width))
            ocr_scale_y = region_rect.height / float(max(1, region_img.height))
            try:
                try:
                    ocr_items = self.ocr.recognize_image(region_img, upscale=2.0)
                except TypeError:
                    ocr_items = self.ocr.recognize_image(region_img)
                converted = ocr_items_to_ui_elements(
                    ocr_items,
                    source_rect=region_rect,
                    window_rect=ref_win.rect,
                    existing_jab_elements=[],
                    start_index=1,
                    scale_x=ocr_scale_x,
                    scale_y=ocr_scale_y,
                )
                for idx, el in enumerate(converted, start=1):
                    el.ref = f"r{idx}"
                    el.hwnd = ref_win.hwnd
                    region_elements.append(el)
            except Exception as exc:
                logger.warning("Region OCR failed: %s", exc)
                notes.append(f"Region OCR error: {exc}")

            for key in [k for k in self._element_index if k.startswith("r")]:
                del self._element_index[key]
            for el in region_elements:
                self._element_index[el.ref] = el

        want_image = self.config.should_include_image(include_image)
        cap_result: CaptureResult | None = None
        if want_image:
            overlay_elements = list(region_elements)
            if eff_overlay in ("som", "som+grid"):
                for cached in self._element_index.values():
                    if cached.ref.startswith("e") and cached.screen_rect.intersect(region_rect).is_valid:
                        overlay_elements.append(cached)
            rendered = self.capture.render_overlay(
                region_img, overlay_elements, region_rect, ref_win.rect, eff_overlay
            )
            eff_save = self._resolve_save_path(
                save_path, prefix=f"region_{norm_pane or 'box'}", fmt=eff_fmt
            )
            cap_result = self.capture.encode_capture(
                rendered,
                source_rect=region_rect,
                window_rect=ref_win.rect,
                capture_method=capture_method,
                max_dim=0,
                fmt=eff_fmt,
                quality=self.config.image_quality,
                save_path=eff_save,
                latency_ms=cap_latency_ms,
            )
            self.last_capture = cap_result

        summary: dict[str, Any] = {
            "kind": "region",
            "revision": self._revision,
            "pane": norm_pane,
            "coord_space": eff_cs,
            "region_rect": region_rect.to_dict(),
            "window_rect": ref_win.rect.to_dict(),
            "norm_bbox": region_rect.to_normalized(ref_win.rect),
            "native_width": region_img.width,
            "native_height": region_img.height,
            "capture_method": capture_method,
            "ocr_ran": bool(run_ocr),
            "ocr_element_count": len(region_elements),
            "elements": [el.to_compact_dict() for el in region_elements],
        }
        if cap_result is not None:
            summary["capture"] = cap_result.to_meta_dict()
        if notes:
            summary["notes"] = notes
        return summary, cap_result

    def _inspect_table(self, *, ref: str, query: str, pane: str) -> dict[str, Any]:
        windows = self._require_cubemx_windows()
        main_win = self.win32.get_main_window(windows)
        active_win = self.win32.get_active_window(windows) or main_win or windows[0]
        ref_win = active_win if active_win.is_dialog else (main_win or active_win)

        pane_rect: Rect | None = None
        norm_pane = (pane or "").strip().lower()
        if norm_pane and norm_pane in _REGION_PANE_RECTS and ref_win.rect.is_valid:
            nx1, ny1, nx2, ny2 = _REGION_PANE_RECTS[norm_pane]
            pane_rect = CoordinateMapper.to_screen_rect(
                nx1, ny1, nx2, ny2, "normalized", ref_win.rect
            )

        target_el: UIElement | None = None
        ref_key = (ref or "").strip()

        def _try_direct_table_probe() -> dict[str, Any] | None:
            # Tier-0: in-process Swing Observer (~3 ms, exact getCellRect & true model values!)
            if self._ensure_swing_observer(windows) and ref_win.rect.is_valid:
                probe_pts: list[tuple[int, int]] = []
                if pane_rect is not None and pane_rect.is_valid:
                    if norm_pane == "categories":
                        fracs = ((0.65, 0.35), (0.50, 0.35), (0.65, 0.65), (0.30, 0.35))
                    elif norm_pane in {"mode_config", "configuration"}:
                        fracs = ((0.50, 0.75), (0.50, 0.86), (0.50, 0.62), (0.50, 0.35))
                    else:
                        fracs = ((0.50, 0.50), (0.50, 0.72), (0.50, 0.30))
                    for fx, fy in fracs:
                        pt = (
                            pane_rect.x + int(pane_rect.width * fx),
                            pane_rect.y + int(pane_rect.height * fy),
                        )
                        if pt not in probe_pts:
                            probe_pts.append(pt)
                else:
                    for nx, ny in ((350, 760), (350, 680), (145, 420), (110, 420), (350, 320)):
                        pt = CoordinateMapper.to_screen_point(nx, ny, "normalized", ref_win.rect)
                        if pt not in probe_pts:
                            probe_pts.append(pt)
                for px, py in probe_pts:
                    sw_snap = self.swing_observer.read_table_at(
                        hwnd=ref_win.hwnd,
                        screen_x=px,
                        screen_y=py,
                        ref_window_rect=ref_win.rect,
                        max_rows=80,
                    )
                    if sw_snap is not None:
                        return {
                            "kind": "table",
                            "status": "applied",
                            "revision": self._revision,
                            "found": True,
                            "table_ref": "",
                            "probe_method": "swing_observer_hit_test",
                            "table": sw_snap.to_dict(),
                        }

            read_table_at = getattr(self.jab, "read_table_at", None)
            if not (callable(read_table_at) and self._ensure_jab_started() and ref_win.rect.is_valid):
                return None
            probe_points: list[tuple[int, int]] = []
            if pane_rect is not None and pane_rect.is_valid:
                # Probe pane-specific interior hotspots (covers split TrustZone IPContextTable
                # on the right half of categories and Parameter/NVIC tables in mode_config).
                if norm_pane == "categories":
                    fracs = ((0.65, 0.35), (0.50, 0.35), (0.65, 0.65), (0.30, 0.35))
                elif norm_pane in {"mode_config", "configuration"}:
                    fracs = ((0.50, 0.72), (0.50, 0.84), (0.50, 0.55), (0.50, 0.32))
                else:
                    fracs = ((0.50, 0.50), (0.50, 0.72), (0.50, 0.30))
                for fx, fy in fracs:
                    pt = (
                        pane_rect.x + int(pane_rect.width * fx),
                        pane_rect.y + int(pane_rect.height * fy),
                    )
                    if pt not in probe_points:
                        probe_points.append(pt)
            else:
                for nx, ny in ((350, 760), (350, 680), (145, 420), (110, 420), (350, 320)):
                    pt = CoordinateMapper.to_screen_point(nx, ny, "normalized", ref_win.rect)
                    if pt not in probe_points:
                        probe_points.append(pt)
            for px, py in probe_points:
                try:
                    direct_snap = read_table_at(ref_win.hwnd, px, py, ref_win.rect, max_rows=80)
                except Exception as exc:
                    logger.debug("read_table_at(%s,%s) failed: %s", px, py, exc)
                    direct_snap = None
                if direct_snap is not None:
                    snap_dict = (
                        direct_snap.to_dict()
                        if hasattr(direct_snap, "to_dict")
                        else direct_snap
                    )
                    return {
                        "kind": "table",
                        "status": "applied",
                        "revision": self._revision,
                        "found": True,
                        "table_ref": "",
                        "probe_method": "direct_point_hit_test",
                        "table": snap_dict,
                    }
            return None

        direct_probed = False
        if ref_key:
            if not self._element_index:
                self.observe(include_image=False, include_all_elements=True)
            target_el = self._element_index.get(ref_key) or self._element_index.get(ref_key.lower())
            if target_el is None:
                raise ValueError(f"Element ref {ref!r} not found in current observation.")
            if target_el.role.strip().lower() != "table":
                # Try finding the enclosing table element if a cell ref was given
                enclosing = [
                    e
                    for e in self._element_index.values()
                    if e.role.strip().lower() == "table"
                    and e.hwnd == target_el.hwnd
                    and e.screen_rect.intersect(target_el.screen_rect).is_valid
                ]
                if enclosing:
                    target_el = enclosing[0]
        else:
            # Fast path: when a specific pane is requested without a query, hit-test directly
            # so we avoid slow full-window BFS when CubeMX's EDT is sluggish.
            if norm_pane and not query.strip():
                direct_probed = True
                direct_result = _try_direct_table_probe()
                if direct_result is not None:
                    return direct_result

            scope = norm_pane if norm_pane in _VALID_OBSERVE_SCOPES else "all"
            self.observe(scope=scope, include_image=False, include_all_elements=True)
            tables = [
                e
                for e in self._element_index.values()
                if e.role.strip().lower() == "table" and e.screen_rect.is_valid
            ]
            if pane_rect is not None:
                in_pane = [t for t in tables if t.screen_rect.intersect(pane_rect).is_valid]
                if in_pane:
                    tables = in_pane
            if query.strip() and tables:
                scored = self._find_scored_elements(query, elements=tables, min_score=0.42)
                if scored:
                    target_el = scored[0][1]
            if target_el is None and tables:
                tables.sort(key=lambda e: -e.screen_rect.area)
                target_el = tables[0]

        if target_el is None:
            if not direct_probed:
                direct_result = _try_direct_table_probe()
                if direct_result is not None:
                    return direct_result

            return {
                "kind": "table",
                "status": "not_applied",
                "revision": self._revision,
                "found": False,
                "message": "No visible JAB table element found on the current screen/pane.",
                "table": None,
            }

        snap = self._read_table_snapshot(
            target_el.hwnd or ref_win.hwnd,
            target_el.jab_path,
            ref_win.rect,
        )
        if snap is not None:
            return {
                "kind": "table",
                "status": "applied",
                "revision": self._revision,
                "found": True,
                "table_ref": target_el.ref,
                "element": target_el.to_compact_dict(),
                "table": snap,
            }

        # Fallback: synthesize table rows from visible JAB table cells
        cells = [
            e
            for e in self._element_index.values()
            if e.role.strip().lower() == "table cell"
            and e.screen_rect.is_valid
            and e.screen_rect.intersect(target_el.screen_rect).is_valid
        ]
        rows_by_idx: dict[int, list[dict[str, Any]]] = {}
        headers_by_col: dict[int, str] = {}
        for cell in cells:
            r_idx = cell.row_index if cell.row_index >= 0 else cell.window_rect.y // 18
            if cell.col_header and cell.col_index >= 0:
                headers_by_col[cell.col_index] = cell.col_header
            rows_by_idx.setdefault(r_idx, []).append(
                {
                    "ref": cell.ref,
                    "row": cell.row_index,
                    "col": cell.col_index,
                    "col_header": cell.col_header,
                    "row_label": cell.row_label,
                    "name": cell.name,
                    "value": cell.value,
                    "text": cell.name or cell.value,
                    "checked_state": _get_checked_state(cell),
                    "screen_rect": cell.screen_rect.to_dict(),
                    "screen_x": cell.screen_rect.center_x,
                    "screen_y": cell.screen_rect.center_y,
                    "norm_bbox": cell.norm_rect,
                }
            )
        ordered_rows = [
            sorted(row_cells, key=lambda c: (c["col"], c["screen_x"]))
            for _, row_cells in sorted(rows_by_idx.items())
        ]
        headers = [headers_by_col[i] for i in sorted(headers_by_col)]
        return {
            "kind": "table",
            "status": "applied",
            "revision": self._revision,
            "found": True,
            "table_ref": target_el.ref,
            "element": target_el.to_compact_dict(),
            "table": {
                "hwnd": target_el.hwnd or ref_win.hwnd,
                "table_rect": target_el.screen_rect.to_dict(),
                "row_count": len(ordered_rows),
                "col_count": max((len(r) for r in ordered_rows), default=len(headers)),
                "headers": headers,
                "rows": ordered_rows,
                "truncated": False,
                "truncation_reason": "",
            },
        }

    def _inspect_combo(self, *, ref: str, query: str, pane: str) -> dict[str, Any]:
        windows = self._require_cubemx_windows()
        main_win = self.win32.get_main_window(windows)
        active_win = self.win32.get_active_window(windows) or main_win or windows[0]
        ref_win = active_win if active_win.is_dialog else (main_win or active_win)

        pane_rect: Rect | None = None
        norm_pane = (pane or "").strip().lower()
        if norm_pane and norm_pane in _REGION_PANE_RECTS and ref_win.rect.is_valid:
            nx1, ny1, nx2, ny2 = _REGION_PANE_RECTS[norm_pane]
            pane_rect = CoordinateMapper.to_screen_rect(
                nx1, ny1, nx2, ny2, "normalized", ref_win.rect
            )

        target_el: UIElement | None = None
        ref_key = (ref or "").strip()
        if ref_key:
            if not self._element_index:
                self.observe(include_image=False, include_all_elements=True)
            target_el = self._element_index.get(ref_key) or self._element_index.get(ref_key.lower())
            if target_el is None:
                raise ValueError(f"Element ref {ref!r} not found in current observation.")
        else:
            scope = norm_pane if norm_pane in _VALID_OBSERVE_SCOPES else "all"
            self.observe(scope=scope, include_image=False, include_all_elements=True)
            combos = [
                e
                for e in self._element_index.values()
                if e.role.strip().lower() == "combo box" and e.screen_rect.is_valid
            ]
            if pane_rect is not None:
                in_pane = [c for c in combos if c.screen_rect.intersect(pane_rect).is_valid]
                if in_pane:
                    combos = in_pane
            if query.strip():
                scored = self._find_scored_elements(query, elements=combos, min_score=0.42)
                if scored:
                    target_el = scored[0][1]
                else:
                    # Try label matching query with adjacent combo box on same row
                    label_el = self._find_best_element(query, min_score=0.50)
                    if label_el is not None and combos:
                        adj = [
                            c
                            for c in combos
                            if abs(c.screen_rect.center_y - label_el.screen_rect.center_y) <= 24
                            and c.screen_rect.center_x >= label_el.screen_rect.x - 10
                        ]
                        if adj:
                            adj.sort(
                                key=lambda c: abs(
                                    c.screen_rect.center_x - label_el.screen_rect.right
                                )
                            )
                            target_el = adj[0]
            elif combos:
                target_el = combos[0]

        if target_el is None:
            return {
                "kind": "combo",
                "status": "not_applied",
                "revision": self._revision,
                "found": False,
                "message": f"No visible combo box matched ref={ref!r}, query={query!r}.",
                "items": [],
            }

        if target_el.combo_items:
            return {
                "kind": "combo",
                "status": "applied",
                "revision": self._revision,
                "found": True,
                "combo_ref": target_el.ref,
                "name": target_el.name,
                "selected": target_el.value,
                "selected_index": target_el.selected_index,
                "item_count": len(target_el.combo_items),
                "items": list(target_el.combo_items),
                "truncated": False,
                "element": target_el.to_compact_dict(),
            }

        snap = self._read_combo_snapshot(target_el.hwnd or ref_win.hwnd, target_el.jab_path)
        if snap is not None:
            return {
                "kind": "combo",
                "status": "applied",
                "revision": self._revision,
                "found": True,
                "combo_ref": target_el.ref,
                "name": snap.get("name") or target_el.name,
                "selected": snap.get("selected") or target_el.value,
                "item_count": len(snap.get("items", [])),
                "items": list(snap.get("items", [])),
                "truncated": bool(snap.get("truncated", False)),
                "element": target_el.to_compact_dict(),
            }

        return {
            "kind": "combo",
            "status": "unverified",
            "revision": self._revision,
            "found": True,
            "combo_ref": target_el.ref,
            "name": target_el.name,
            "selected": target_el.value or target_el.name,
            "item_count": 0,
            "items": [],
            "truncated": False,
            "element": target_el.to_compact_dict(),
            "message": "JAB read_combo_items unavailable for this control.",
        }

    def _inspect_conflicts(self) -> dict[str, Any]:
        windows = self.win32.find_cubemx_windows()
        open_dialogs = self._get_open_dialogs(windows)
        self.decision_gate.reconcile_direct_dialog_close(open_dialogs)
        main_win = self.win32.get_main_window(windows) if windows else None

        dialog_reports: list[dict[str, Any]] = []
        for dlg in open_dialogs:
            info = self._inspect_dialog(dlg)
            dialog_reports.append(
                {
                    "hwnd": info["hwnd"],
                    "title": info["title"],
                    "classification": info["classification"],
                    "texts": info["texts"],
                    "buttons": info["buttons"],
                }
            )

        ui_warnings: list[dict[str, Any]] = []
        if windows:
            if not self._element_index:
                try:
                    self.observe(include_image=False, include_all_elements=True)
                except Exception:
                    pass
            seen_warn: set[str] = set()
            for el in self._element_index.values():
                combined = _normalize_text(f"{el.name} {el.value} {el.description}")
                if not combined or combined in seen_warn:
                    continue
                if any(marker in combined for marker in _CONFLICT_BANNER_MARKERS):
                    seen_warn.add(combined)
                    ui_warnings.append(
                        {
                            "ref": el.ref,
                            "source": el.source,
                            "role": el.role,
                            "text": el.display_label,
                            "norm_bbox": el.norm_rect,
                        }
                    )

        active_ioc = self._detect_active_ioc_path(main_win, windows)
        ioc_findings: list[dict[str, str]] = []
        if active_ioc and Path(active_ioc).is_file():
            try:
                raw_props = parse_ioc_file(active_ioc)
                summary = summarize_ioc(active_ioc, section="summary")
                ioc_findings = self.decision_gate.audit_project_for_generate(summary, raw_props)
            except Exception as exc:
                logger.debug("IOC audit failed during inspect(conflicts): %s", exc)

        total = (
            sum(1 for d in dialog_reports if d["classification"] == "decision_required")
            + len(ui_warnings)
            + len(ioc_findings)
        )
        return {
            "kind": "conflicts",
            "status": "applied",
            "revision": self._revision,
            "active_ioc_path": active_ioc,
            "conflict_count": total,
            "open_dialogs": dialog_reports,
            "ui_warnings": ui_warnings[:40],
            "ioc_audit_findings": ioc_findings,
            "pending_decision": (
                self.decision_gate.pending.to_prompt_dict()
                if self.decision_gate.is_locked and self.decision_gate.pending is not None
                else None
            ),
        }

    # ------------------------------------------------------------------
    # TOOL 4: navigate(...)
    # ------------------------------------------------------------------

    def navigate(
        self,
        destination: str,
        scope: str = "auto",
        select_first: bool = True,
        observe_after: bool = True,
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        """Navigate to a CubeMX workspace tab, peripheral in Categories, or pin in Pinout."""
        with self._lock:
            dest = (destination or "").strip()
            if not dest:
                raise ValueError("destination must be non-empty.")

            raw_scope = (scope or "auto").strip().lower()
            norm_scope = _NAVIGATE_SCOPE_ALIASES.get(raw_scope, raw_scope)
            if norm_scope not in _VALID_NAVIGATE_SCOPES:
                raise ValueError(
                    f"Invalid navigate scope {scope!r}; expected one of: "
                    f"{', '.join(sorted(_VALID_NAVIGATE_SCOPES))}"
                )

            windows = self._require_cubemx_windows()
            blocked = self._guard_mutation(windows)
            if blocked is not None:
                return blocked, None

            # Auto-classify destination scope
            dest_low = _normalize_text(dest)
            resolved_tab = _TAB_ALIASES.get(dest_low, dest_low)
            if norm_scope == "auto":
                if resolved_tab in _TAB_LABELS:
                    eff_scope = "tab"
                elif _STM32_PIN_QUERY_RE.match(dest):
                    eff_scope = "pin"
                else:
                    eff_scope = "peripheral"
            else:
                eff_scope = norm_scope

            if eff_scope == "tab":
                return self._navigate_tab(dest, observe_after=observe_after)
            if eff_scope == "pin":
                return self._navigate_pin(dest, observe_after=observe_after)
            return self._navigate_peripheral(
                dest, select_first=select_first, observe_after=observe_after
            )

    def _navigate_tab(
        self, tab: str, *, observe_after: bool
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        raw_tab = _normalize_text(tab)
        norm_tab = _TAB_ALIASES.get(raw_tab, raw_tab)
        if norm_tab not in _TAB_LABELS:
            raise ValueError(
                f"Unknown tab {tab!r}; expected one of: {', '.join(sorted(_TAB_LABELS))}"
            )

        obs_pre, _ = self.observe(include_image=False, include_all_elements=True)
        windows = self._require_cubemx_windows()
        active_win = self.win32.get_active_window(windows) or windows[0]
        elements = list(self._element_index.values())
        target_el = self._find_tab_element(norm_tab, elements)

        if target_el is None and norm_tab in ("pinout_view", "system_view"):
            parent_el = self._find_tab_element("pinout_config", elements)
            if parent_el is not None:
                pwin = self._window_for_element(parent_el, windows, active_win)
                self._exec_click(pwin, parent_el.screen_rect.center_x, parent_el.screen_rect.center_y)
                time.sleep(0.3)
                self.observe(include_image=False, include_all_elements=True)
                target_el = self._find_tab_element(norm_tab, list(self._element_index.values()))
        elif target_el is None and norm_tab in ("code_generator", "advanced_settings"):
            parent_el = self._find_tab_element("project_manager", elements)
            if parent_el is not None:
                pwin = self._window_for_element(parent_el, windows, active_win)
                self._exec_click(pwin, parent_el.screen_rect.center_x, parent_el.screen_rect.center_y)
                time.sleep(0.3)
                self.observe(include_image=False, include_all_elements=True)
                target_el = self._find_tab_element(norm_tab, list(self._element_index.values()))

        if target_el is None:
            screen = str(obs_pre.get("screen_type", "unknown"))
            return (
                {
                    "status": "not_applied",
                    "scope": "tab",
                    "destination": norm_tab,
                    "changed": [],
                    "unrequested": [],
                    "new_conflicts": [],
                    "dialog": None,
                    "revert_hint": "",
                    "revision": self._revision,
                    "message": (
                        f"Could not find tab {tab!r} ({_TAB_LABELS[norm_tab][0]!r}) on screen "
                        f"(screen_type={screen!r})."
                    ),
                },
                None,
            )

        # Idempotency check
        already_selected = "selected" in target_el.states or (
            norm_tab in ("pinout_config", "clock_config", "project_manager", "tools", "home")
            and str(obs_pre.get("screen_type", "")) == norm_tab
        )
        if already_selected:
            obs_dict: dict[str, Any] | None = None
            cap_res: CaptureResult | None = None
            if observe_after:
                obs_dict, cap_res = self.observe()
            out: dict[str, Any] = {
                "status": "already_set",
                "scope": "tab",
                "destination": norm_tab,
                "clicked": target_el.to_compact_dict(),
                "changed": [],
                "unrequested": [],
                "new_conflicts": [],
                "dialog": None,
                "revert_hint": "",
                "revision": self._revision,
            }
            if obs_dict is not None:
                out["observation"] = obs_dict
            return out, cap_res

        target_win = self._window_for_element(target_el, windows, active_win)
        before_img = self._safe_capture_thumbnail(target_win)
        self._exec_click(
            target_win, target_el.screen_rect.center_x, target_el.screen_rect.center_y
        )
        time.sleep(0.28)
        self._revision += 1

        dlg_after = self._check_post_action_dialog(initial_poll_sec=0.15)
        if dlg_after is not None and dlg_after.get("decision_prompt"):
            return cast(dict[str, Any], dlg_after["decision_prompt"]), None

        after_img = self._safe_capture_thumbnail(target_win)
        vdiff = self._compute_diff_safe(before_img, after_img)

        cap_res = None
        obs_dict = None
        if observe_after:
            obs_dict, cap_res = self.observe()
        else:
            obs_dict, _ = self.observe(include_image=False, include_all_elements=True)

        new_screen = str((obs_dict or {}).get("screen_type", "unknown"))
        post_tab = self._find_tab_element(norm_tab, list(self._element_index.values()))
        verified = (
            new_screen == norm_tab
            or (post_tab is not None and "selected" in post_tab.states)
            or vdiff >= 0.002
        )
        status: ActionStatus = "applied" if verified else "not_applied"
        receipt: dict[str, Any] = {
            "status": status,
            "scope": "tab",
            "destination": norm_tab,
            "clicked": target_el.to_compact_dict(),
            "visual_diff": round(vdiff, 5),
            "changed": (
                [{"tab": norm_tab, "from_screen": obs_pre.get("screen_type"), "to_screen": new_screen}]
                if verified
                else []
            ),
            "unrequested": [],
            "new_conflicts": [],
            "dialog": dlg_after,
            "revert_hint": (
                f"navigate(destination={obs_pre.get('screen_type')!r}, scope='tab')"
                if obs_pre.get("screen_type") in _TAB_LABELS
                else ""
            ),
            "revision": self._revision,
        }
        if observe_after and obs_dict is not None:
            receipt["observation"] = obs_dict
        return receipt, cap_res

    def _navigate_peripheral(
        self, query: str, *, select_first: bool, observe_after: bool
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        obs_pre, _ = self.observe(include_image=False, include_all_elements=True)
        if obs_pre.get("screen_type") not in ("pinout_config", "unknown"):
            nav_res, _ = self._navigate_tab("pinout_config", observe_after=False)
            if nav_res.get("status") == "needs_user_decision":
                return nav_res, None
            self.observe(include_image=False, include_all_elements=True)

        windows = self._require_cubemx_windows()
        active_win = self.win32.get_active_window(windows) or windows[0]
        elements = list(self._element_index.values())

        # 0. Turbo direct-click fast-path: if the exact peripheral row is already visible
        # in the left Categories pane (strictly within the visible viewport, not scrolled
        # off the bottom edge!), click it directly (~40 ms instead of typing into search)!
        if select_first:
            q_norm = _normalize_text(query)
            direct_match = self._find_best_element(
                query,
                elements=elements,
                min_score=0.92,
                predicate=lambda e: e.source in ("swing", "jab")
                and e.role.strip().lower() in {"table cell", "label", "tree item"}
                and e.screen_rect.is_valid
                and e.screen_rect.width >= 10
                and e.screen_rect.height >= 8
                and _norm_center(e)[0] < 210.0
                and 200.0 <= _norm_center(e)[1] <= 950.0
                and _normalize_text(e.name) == q_norm,
            )
            if direct_match is not None:
                dwin = self._window_for_element(direct_match, windows, active_win)
                before_img = self._safe_capture_thumbnail(dwin)
                self._exec_click(
                    dwin,
                    direct_match.screen_rect.center_x,
                    direct_match.screen_rect.center_y,
                )
                self._settle_ui(min_sleep=0.04, fallback_sleep=0.25)
                self._revision += 1
                dlg_after = self._check_post_action_dialog(initial_poll_sec=0.05)
                if dlg_after is not None and dlg_after.get("decision_prompt"):
                    return cast(dict[str, Any], dlg_after["decision_prompt"]), None
                after_img = self._safe_capture_thumbnail(dwin)
                vdiff = self._compute_diff_safe(before_img, after_img)
                cap_res_d: CaptureResult | None = None
                obs_d: dict[str, Any] | None = None
                if observe_after:
                    obs_d, cap_res_d = self.observe()
                receipt_d: dict[str, Any] = {
                    "status": "applied",
                    "scope": "peripheral",
                    "destination": query,
                    "method": "direct_category_click",
                    "selected": direct_match.to_compact_dict(),
                    "visual_diff": round(vdiff, 5),
                    "changed": [{"peripheral": direct_match.display_label}],
                    "unrequested": [],
                    "new_conflicts": [],
                    "dialog": dlg_after,
                    "revert_hint": "",
                    "revision": self._revision,
                }
                if obs_d is not None:
                    receipt_d["observation"] = obs_d
                return receipt_d, cap_res_d

        # 1. Swing/JAB search box in top-left Categories header (supports FindPeripheralComboBox!)
        # If the workspace just finished loading an MCU project, retry briefly for the
        # left Categories panel to finish painting (~5 ms per Swing Observer check).
        def _find_peripheral_search_box(els: list[UIElement]) -> UIElement | None:
            cands = [
                el
                for el in els
                if el.source in ("swing", "jab")
                and (
                    el.role.strip().lower() in {"text", "editbar"}
                    or (
                        el.role.strip().lower() == "combo box"
                        and (
                            "editable" in el.states
                            or "findperipheral" in _normalize_text(el.name).replace(" ", "")
                        )
                    )
                )
                and el.screen_rect.is_valid
                and _norm_center(el)[0] < 300.0
                and _norm_center(el)[1] < 320.0
            ]
            if cands:
                cands.sort(
                    key=lambda e: (
                        0
                        if "findperipheral" in _normalize_text(e.name).replace(" ", "")
                        else (1 if "search" in _normalize_text(f"{e.name} {e.description}") else 2),
                        e.window_rect.y,
                        e.window_rect.x,
                    )
                )
                return cands[0]
            return self._find_best_element(
                "Find Peripheral",
                elements=els,
                min_score=0.55,
                predicate=lambda e: _norm_center(e)[0] < 300.0 and _norm_center(e)[1] < 320.0,
            ) or self._find_best_element(
                "Search",
                elements=els,
                min_score=0.55,
                predicate=lambda e: _norm_center(e)[0] < 300.0 and _norm_center(e)[1] < 320.0,
            )

        search_box: UIElement | None = _find_peripheral_search_box(elements)
        if search_box is None:
            for _ in range(6):
                time.sleep(0.25)
                self.observe(include_image=False, include_all_elements=True)
                elements = list(self._element_index.values())
                search_box = _find_peripheral_search_box(elements)
                if search_box is not None:
                    break

        # 2. OCR fallback right above 'Categories'
        if search_box is None:
            cat_anchor = self._find_best_element(
                "Categories",
                elements=elements,
                min_score=0.65,
                predicate=lambda e: _norm_center(e)[0] < 240.0
                and 130.0 <= _norm_center(e)[1] <= 270.0,
            )
            if cat_anchor is not None and self.last_observation is not None:
                wrect = self.last_observation.active_window.rect
                sx, sy = CoordinateMapper.to_screen_point(
                    max(30.0, cat_anchor.norm_rect[0] + 45.0),
                    max(145.0, cat_anchor.norm_rect[1] - 16.0),
                    "normalized",
                    wrect,
                )
                box_rect = Rect(sx - 45, sy - 10, 90, 20)
                search_box = UIElement(
                    ref="__ocr_peripheral_search__",
                    source="ocr",
                    role="text",
                    name="Find Peripheral",
                    screen_rect=box_rect,
                    window_rect=box_rect.relative_to(wrect),
                    norm_rect=box_rect.to_normalized(wrect),
                    hwnd=active_win.hwnd,
                )

        if search_box is None:
            return (
                {
                    "status": "not_applied",
                    "scope": "peripheral",
                    "destination": query,
                    "changed": [],
                    "unrequested": [],
                    "new_conflicts": [],
                    "dialog": None,
                    "revert_hint": "",
                    "revision": self._revision,
                    "message": (
                        "Could not find the top-left 'Find Peripheral' box. "
                        "Ensure you are on 'Pinout & Configuration'."
                    ),
                },
                None,
            )

        target_win = self._window_for_element(search_box, windows, active_win)
        before_img = self._safe_capture_thumbnail(target_win)
        self._exec_click(
            target_win, search_box.screen_rect.center_x, search_box.screen_rect.center_y
        )
        time.sleep(0.03)
        self._exec_keys(target_win, ["ctrl", "a"])
        time.sleep(0.02)
        self._exec_keys(target_win, ["backspace"])
        time.sleep(0.02)
        self._exec_type(target_win, query)
        self._settle_ui(min_sleep=0.05, fallback_sleep=0.30)
        self._revision += 1

        selected_el: UIElement | None = None
        if select_first:
            # Observe popup list (~5 ms via Swing Observer) to pick the EXACT peripheral match!
            obs_scope = "all" if self.swing_observer.is_connected else "categories"
            self.observe(scope=obs_scope, include_image=False, include_all_elements=True)
            box_y = _norm_center(search_box)[1]
            q_norm = _normalize_text(query)
            # Prefer exact name match in the dropdown list (e.g. 'TIM2' over 'LPTIM2')
            selected_el = self._find_best_element(
                query,
                min_score=0.90,
                predicate=lambda e: e.role.strip().lower() in {"list item", "menu item", "label", "table cell"}
                and e.screen_rect.iou(search_box.screen_rect) < 0.5
                and _norm_center(e)[0] < 320.0
                and _norm_center(e)[1] > box_y
                and _normalize_text(e.name) == q_norm,
            ) or self._find_best_element(
                query,
                min_score=0.50,
                predicate=lambda e: e.role.strip().lower() not in {"text", "editbar", "combo box"}
                and e.screen_rect.iou(search_box.screen_rect) < 0.5
                and _norm_center(e)[0] < 320.0
                and _norm_center(e)[1] > box_y,
            )
            if selected_el is not None:
                sel_win = self._window_for_element(selected_el, windows, target_win)
                self._exec_click(
                    sel_win, selected_el.screen_rect.center_x, selected_el.screen_rect.center_y
                )
                self._settle_ui(min_sleep=0.05, fallback_sleep=0.25)
                self._revision += 1

        dlg_after = self._check_post_action_dialog(initial_poll_sec=0.12)
        if dlg_after is not None and dlg_after.get("decision_prompt"):
            return cast(dict[str, Any], dlg_after["decision_prompt"]), None

        after_img = self._safe_capture_thumbnail(target_win)
        vdiff = self._compute_diff_safe(before_img, after_img)

        cap_res: CaptureResult | None = None
        obs_dict: dict[str, Any] | None = None
        if observe_after:
            obs_dict, cap_res = self.observe()

        if select_first:
            status: ActionStatus = "applied" if selected_el is not None else "not_applied"
        else:
            status = "applied" if vdiff >= 0.001 else "unverified"

        receipt: dict[str, Any] = {
            "status": status,
            "scope": "peripheral",
            "destination": query,
            "search_box": search_box.to_compact_dict(),
            "selected": selected_el.to_compact_dict() if selected_el is not None else None,
            "visual_diff": round(vdiff, 5),
            "changed": (
                [{"peripheral": selected_el.display_label}]
                if selected_el is not None
                else []
            ),
            "unrequested": [],
            "new_conflicts": [],
            "dialog": dlg_after,
            "revert_hint": "",
            "revision": self._revision,
        }
        if obs_dict is not None:
            receipt["observation"] = obs_dict
        return receipt, cap_res

    def _navigate_pin(
        self, query: str, *, observe_after: bool
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        obs_pre, _ = self.observe(include_image=False, include_all_elements=True)
        if obs_pre.get("screen_type") != "pinout_config":
            nav_res, _ = self._navigate_tab("pinout_config", observe_after=False)
            if nav_res.get("status") == "needs_user_decision":
                return nav_res, None
            self.observe(include_image=False, include_all_elements=True)

        windows = self._require_cubemx_windows()
        active_win = self.win32.get_active_window(windows) or windows[0]

        pinout_view_tab = self._find_tab_element("pinout_view", list(self._element_index.values()))
        if (
            pinout_view_tab is not None
            and pinout_view_tab.source in ("swing", "jab")
            and "selected" not in pinout_view_tab.states
            and pinout_view_tab.role.strip().lower() in {"page tab", "toggle button", "radio button"}
        ):
            pwin = self._window_for_element(pinout_view_tab, windows, active_win)
            self._exec_click(
                pwin, pinout_view_tab.screen_rect.center_x, pinout_view_tab.screen_rect.center_y
            )
            self._settle_ui(min_sleep=0.04, fallback_sleep=0.22)
            self.observe(include_image=False, include_all_elements=True)

        def _locate_pin_box(elems: list[UIElement]) -> UIElement | None:
            boxes = [
                el
                for el in elems
                if el.source in ("swing", "jab")
                and el.role.strip().lower() in {"text", "editbar"}
                and el.screen_rect.is_valid
                and _norm_center(el)[0] > 550.0
                and _norm_center(el)[1] > 800.0
            ]
            if boxes:
                boxes.sort(
                    key=lambda e: (
                        0 if "search" in _normalize_text(f"{e.name} {e.description}") else 1,
                        -e.window_rect.y,
                        -e.window_rect.x,
                    )
                )
                return boxes[0]

            named = self._find_best_element(
                "Search",
                elements=elems,
                min_score=0.55,
                predicate=lambda e: _norm_center(e)[0] > 550.0 and _norm_center(e)[1] > 800.0,
            )
            if named is not None:
                return named

            # OCR fallback left of 'Unused GPIOs:'
            unused_anchor = self._find_best_element(
                "Unused GPIOs:",
                elements=elems,
                min_score=0.55,
                predicate=lambda e: _norm_center(e)[1] > 820.0,
            ) or self._find_best_element(
                "Unused GPIOs",
                elements=elems,
                min_score=0.55,
                predicate=lambda e: _norm_center(e)[1] > 820.0,
            )
            if unused_anchor is not None and self.last_observation is not None:
                wrect = self.last_observation.active_window.rect
                est_w = max(80, round(wrect.width * 0.08))
                est_h = max(18, unused_anchor.screen_rect.height)
                est_x = max(wrect.x + 10, unused_anchor.screen_rect.x - est_w - 16)
                est_y = unused_anchor.screen_rect.center_y - est_h // 2
                box_rect = Rect(est_x, est_y, est_w, est_h)
                return UIElement(
                    ref="__ocr_pin_search__",
                    source="ocr",
                    role="text",
                    name="Pinout Search",
                    screen_rect=box_rect,
                    window_rect=box_rect.relative_to(wrect),
                    norm_rect=box_rect.to_normalized(wrect),
                    hwnd=active_win.hwnd,
                )
            return None

        pin_box = _locate_pin_box(list(self._element_index.values()))
        if pin_box is None and pinout_view_tab is not None:
            pwin = self._window_for_element(pinout_view_tab, windows, active_win)
            self._exec_click(
                pwin, pinout_view_tab.screen_rect.center_x, pinout_view_tab.screen_rect.center_y
            )
            time.sleep(0.25)
            self.observe(include_image=False, include_all_elements=True)
            pin_box = _locate_pin_box(list(self._element_index.values()))

        if pin_box is None:
            return (
                {
                    "status": "not_applied",
                    "scope": "pin",
                    "destination": query,
                    "changed": [],
                    "unrequested": [],
                    "new_conflicts": [],
                    "dialog": None,
                    "revert_hint": "",
                    "revision": self._revision,
                    "message": (
                        "Could not find the bottom-right Pinout search box. "
                        "Ensure Pinout View is visible."
                    ),
                },
                None,
            )

        target_win = self._window_for_element(pin_box, windows, active_win)
        before_img = self._safe_capture_thumbnail(target_win)
        self._exec_click(target_win, pin_box.screen_rect.center_x, pin_box.screen_rect.center_y)
        time.sleep(0.05)
        self._exec_keys(target_win, ["ctrl", "a"])
        time.sleep(0.03)
        self._exec_keys(target_win, ["backspace"])
        time.sleep(0.03)
        self._exec_type(target_win, query)
        time.sleep(0.04)
        self._exec_keys(target_win, ["enter"])
        time.sleep(0.35)
        self._revision += 1

        dlg_after = self._check_post_action_dialog(initial_poll_sec=0.12)
        if dlg_after is not None and dlg_after.get("decision_prompt"):
            return cast(dict[str, Any], dlg_after["decision_prompt"]), None

        after_img = self._safe_capture_thumbnail(target_win)
        vdiff = self._compute_diff_safe(before_img, after_img)

        cap_res: CaptureResult | None = None
        obs_dict: dict[str, Any] | None = None
        if observe_after:
            obs_dict, cap_res = self.observe()

        receipt: dict[str, Any] = {
            "status": "applied" if vdiff >= 0.0005 else "unverified",
            "scope": "pin",
            "destination": query,
            "search_box": pin_box.to_compact_dict(),
            "visual_diff": round(vdiff, 5),
            "changed": [{"pin_search": query}],
            "unrequested": [],
            "new_conflicts": [],
            "dialog": dlg_after,
            "revert_hint": "",
            "revision": self._revision,
        }
        if obs_dict is not None:
            receipt["observation"] = obs_dict
        return receipt, cap_res

    # ------------------------------------------------------------------
    # TOOL 5: set_control(...)
    # ------------------------------------------------------------------

    def set_control(
        self,
        name: str = "",
        value: str = "",
        ref: str = "",
        panel: str = "",
        column: str = "",
        action: str = "auto",
        clear_first: bool = True,
        press_enter: bool = True,
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        """Set a CubeMX control via physical SendInput with ambiguity, idempotency & readback."""
        with self._lock:
            norm_action = (action or "auto").strip().lower()
            if norm_action not in _VALID_SET_ACTIONS:
                raise ValueError(
                    f"Invalid set_control action {action!r}; expected one of: "
                    f"{', '.join(sorted(_VALID_SET_ACTIONS))}"
                )

            windows = self._require_cubemx_windows()
            blocked = self._guard_mutation(windows)
            if blocked is not None:
                return blocked, None

            self._ensure_ioc_backup(windows)

            # Specialized TrustZone context radio driver
            if norm_action == "set_context":
                return self._driver_set_context(name=name, value=value, panel=panel, windows=windows)

            if not (ref or "").strip() and not (name or "").strip():
                raise ValueError("set_control requires either 'ref' or 'name'.")

            target_el, target_win, ambig_receipt = self._resolve_control_target(
                name=name,
                ref=ref,
                panel=panel,
                column=column,
                windows=windows,
                desired_action=norm_action,
            )
            if ambig_receipt is not None:
                return ambig_receipt, None
            if target_el is None or target_win is None:
                return (
                    {
                        "status": "not_applied",
                        "target": ref or name,
                        "from_value": "",
                        "to_value": "",
                        "changed": [],
                        "unrequested": [],
                        "new_conflicts": [],
                        "dialog": None,
                        "revert_hint": "",
                        "revision": self._revision,
                        "message": f"Control not found for ref={ref!r}, name={name!r}, panel={panel!r}.",
                    },
                    None,
                )

            eff_action = self._infer_control_action(target_el, norm_action, value)

            if eff_action in ("check", "uncheck", "toggle"):
                return self._driver_toggle(target_el, target_win, eff_action)
            if eff_action == "select_option":
                return self._driver_select_option(target_el, target_win, value)
            return self._driver_set_text(
                target_el,
                target_win,
                value,
                clear_first=clear_first,
                press_enter=press_enter,
                original_name=name,
            )

    def _resolve_control_target(
        self,
        *,
        name: str,
        ref: str,
        panel: str,
        column: str,
        windows: list[WindowInfo],
        desired_action: str = "auto",
    ) -> tuple[UIElement | None, WindowInfo | None, dict[str, Any] | None]:
        active_win = self.win32.get_active_window(windows) or windows[0]
        main_win = self.win32.get_main_window(windows) or active_win

        # Priority 1: Explicit ref
        ref_key = (ref or "").strip()
        if ref_key:
            if not self._element_index:
                self.observe(include_image=False, include_all_elements=True)
            el = self._element_index.get(ref_key) or self._element_index.get(ref_key.lower())
            if el is None:
                raise ValueError(
                    f"Element ref {ref!r} not found in current observation "
                    f"({len(self._element_index)} cached elements)."
                )
            return el, self._window_for_element(el, windows, active_win), None

        # Priority 2: Semantic name (with ambiguity guard)
        norm_panel = (panel or "").strip().lower()
        obs_scope = norm_panel if norm_panel in _VALID_OBSERVE_SCOPES else "all"
        self.observe(scope=obs_scope, include_image=False, include_all_elements=True)
        elements = list(self._element_index.values())

        # Special-case Clock HCLK (MHz) anchor-offset resolution
        name_low = _normalize_text(name)
        if name_low in ("hclk", "hclk (mhz)", "hclk mhz") and not column:
            hclk_el = self._find_hclk_input(elements)
            if hclk_el is not None:
                return hclk_el, self._window_for_element(hclk_el, windows, main_win), None

        pane_rect: Rect | None = None
        if norm_panel and norm_panel in _REGION_PANE_RECTS and main_win.rect.is_valid:
            nx1, ny1, nx2, ny2 = _REGION_PANE_RECTS[norm_panel]
            pane_rect = CoordinateMapper.to_screen_rect(
                nx1, ny1, nx2, ny2, "normalized", main_win.rect
            )

        pool = [
            e
            for e in elements
            if e.screen_rect.is_valid
            and (pane_rect is None or e.screen_rect.intersect(pane_rect).is_valid)
        ]

        # If column is specified, prefer table cells matching column header
        col_low = _normalize_text(column)
        if col_low:
            col_cells = [
                e
                for e in pool
                if e.col_header and col_low in _normalize_text(e.col_header)
            ]
            if col_cells:
                col_scored = self._find_scored_elements(name, elements=col_cells, min_score=0.48)
                if col_scored:
                    tied = self._collect_ambiguous_ties(col_scored)
                    if len(tied) >= 2:
                        return None, None, self._build_ambiguous_receipt(name, tied)
                    chosen = col_scored[0][1]
                    return chosen, self._window_for_element(chosen, windows, active_win), None

        scored: list[tuple[float, UIElement]] = []
        if desired_action in {"check", "uncheck", "toggle"}:
            # Prefer real toggleable widgets (e.g. NVIC 'Add'/'Enabled' check box)
            # over plain row-label table cells so rows like 'USART1 global interrupt'
            # resolve unambiguously straight to their checkbox!
            scored = self._find_scored_elements(
                name,
                elements=pool,
                roles={"check box", "radio button", "toggle button"},
                min_score=0.50,
            )
            if not scored:
                scored = self._find_scored_elements(
                    name, elements=pool, roles={"table cell"}, min_score=0.50
                )
        elif desired_action == "select_option":
            scored = self._find_scored_elements(
                name, elements=pool, roles={"combo box", "table cell"}, min_score=0.50
            )
        elif desired_action == "set_text":
            scored = self._find_scored_elements(
                name, elements=pool, roles={"text", "editbar", "spin box", "table cell"}, min_score=0.50
            )
        if not scored:
            # For explicit checkbox/toggle actions, never fuzzy-match an unrelated
            # collapsed JTree branch label (e.g. 'Low Power' for 'Power saving mode').
            fallback_min = 0.85 if desired_action in {"check", "uncheck", "toggle"} else 0.50
            scored = self._find_scored_elements(name, elements=pool, min_score=fallback_min)
        if not scored:
            return None, None, None

        # Map label/col-0 table-cell matches to their right-hand value widget when applicable
        resolved_candidates: list[tuple[float, UIElement]] = []
        for score, cand in scored:
            mapped = self._map_label_to_value_control(cand, pool, col_low)
            resolved_candidates.append((score, mapped))

        # Deduplicate overlapping/same-control candidates keeping highest score
        deduped: list[tuple[float, UIElement]] = []
        for score, cand in resolved_candidates:
            is_dup = False
            for _, prev in deduped:
                dist = math.hypot(
                    cand.screen_rect.center_x - prev.screen_rect.center_x,
                    cand.screen_rect.center_y - prev.screen_rect.center_y,
                )
                if cand.ref == prev.ref or cand.screen_rect.iou(prev.screen_rect) >= 0.5 or dist < 14.0:
                    is_dup = True
                    break
            if not is_dup:
                deduped.append((score, cand))

        tied = self._collect_ambiguous_ties(deduped)
        if len(tied) >= 2:
            return None, None, self._build_ambiguous_receipt(name, tied)

        best_el = deduped[0][1]
        return best_el, self._window_for_element(best_el, windows, active_win), None

    @staticmethod
    def _collect_ambiguous_ties(scored: list[tuple[float, UIElement]]) -> list[UIElement]:
        """Return all distinct controls whose score ties within 0.04 of the top match."""
        if len(scored) < 2:
            return []
        top_score, top_el = scored[0]
        tied: list[UIElement] = [top_el]
        for score, cand in scored[1:]:
            if (top_score - score) > 0.04:
                break
            dist = math.hypot(
                cand.screen_rect.center_x - top_el.screen_rect.center_x,
                cand.screen_rect.center_y - top_el.screen_rect.center_y,
            )
            if dist >= 16.0 or cand.role.strip().lower() != top_el.role.strip().lower():
                tied.append(cand)
        return tied

    def _build_ambiguous_receipt(
        self, target_name: str, candidates: list[UIElement]
    ) -> dict[str, Any]:
        return {
            "status": "ambiguous",
            "target": target_name,
            "from_value": "",
            "to_value": "",
            "changed": [],
            "unrequested": [],
            "new_conflicts": [],
            "dialog": None,
            "revert_hint": "",
            "revision": self._revision,
            "candidates": [c.to_compact_dict() for c in candidates[:10]],
            "message": (
                f"Ambiguous control name {target_name!r} matched {len(candidates)} distinct "
                "controls. Specify ref='<eN>', panel='...', or column='...' to disambiguate."
            ),
        }

    @staticmethod
    def _map_label_to_value_control(
        cand: UIElement, pool: list[UIElement], col_low: str
    ) -> UIElement:
        """If ``cand`` is a row label / col-0 cell, resolve its adjacent interactive value cell."""
        role_low = cand.role.strip().lower()
        # Interactive standalone controls (combo/text/check/radio/spin) are already targets
        if role_low in _TEXT_INPUT_ROLES or role_low in _TOGGLE_ROLES or role_low == "combo box":
            return cand

        # Row cell in column 0 -> look for value cell on same row_index
        if role_low == "table cell" and cand.row_index >= 0 and cand.col_index == 0:
            same_row = [
                e
                for e in pool
                if e.ref != cand.ref
                and e.role.strip().lower() == "table cell"
                and e.row_index == cand.row_index
                and e.col_index > 0
            ]
            if col_low:
                col_match = [e for e in same_row if col_low in _normalize_text(e.col_header)]
                if col_match:
                    return col_match[0]
            if same_row:
                same_row.sort(key=lambda e: e.col_index)
                return same_row[0]
            return cand

        # Label / OCR label -> look for interactive control immediately to the right on same row
        if role_low in {"label", "ocr_text"}:
            right_controls = [
                e
                for e in pool
                if e.ref != cand.ref
                and e.role.strip().lower()
                in (_TEXT_INPUT_ROLES | _TOGGLE_ROLES | {"combo box", "table cell"})
                and abs(e.screen_rect.center_y - cand.screen_rect.center_y) <= 18
                and e.screen_rect.x >= cand.screen_rect.right - 8
                and (e.screen_rect.x - cand.screen_rect.right) <= 280
            ]
            if right_controls:
                right_controls.sort(key=lambda e: e.screen_rect.x)
                return right_controls[0]
        return cand

    @staticmethod
    def _infer_control_action(el: UIElement, requested: str, value: str) -> str:
        if requested != "auto":
            return requested
        role_low = el.role.strip().lower()
        val_low = _normalize_text(value)
        if role_low in _TOGGLE_ROLES:
            if val_low in _TRUTHY_STRINGS:
                return "check"
            if val_low in _FALSY_STRINGS:
                return "uncheck"
            return "toggle"
        if role_low == "combo box":
            return "select_option"
        if role_low == "table cell":
            if el.checked_state in ("true", "false") and (
                not val_low or val_low in _TRUTHY_STRINGS or val_low in _FALSY_STRINGS
            ):
                if val_low in _TRUTHY_STRINGS:
                    return "check"
                if val_low in _FALSY_STRINGS:
                    return "uncheck"
                return "toggle"
            return "set_text"
        if role_low in _TEXT_INPUT_ROLES or "editable" in el.states or value != "":
            return "set_text"
        return "toggle"

    def _reread_element(self, orig: UIElement, target_win: WindowInfo) -> UIElement | None:
        """Re-walk target window via Swing Observer (~5 ms) or JAB and locate the updated element."""
        windows = self.win32.find_cubemx_windows()
        if not windows:
            return None
        main_win = self.win32.get_main_window(windows)
        local_scope: Rect | None = None
        if self.swing_observer.is_connected and orig.screen_rect.is_valid:
            # Use a wider vertical band for table/tree rows so post-Enter layout
            # shifts or auto-scroll never push the updated cell outside the window!
            pad_y = 180 if orig.row_label else 50
            local_scope = Rect(
                max(0, orig.screen_rect.x - 60),
                max(0, orig.screen_rect.y - pad_y),
                orig.screen_rect.width + 120,
                orig.screen_rect.height + pad_y * 2,
            )
        fresh, _, _, _ = self._walk_jab_windows(
            target=target_win,
            main_win=main_win,
            windows=windows,
            interactive_only=False,
            scope_rect=local_scope,
        )
        # 1. Exact JAB path match
        if orig.jab_path:
            for el in fresh:
                if el.hwnd == orig.hwnd and el.jab_path == orig.jab_path:
                    return el
        # 2. Exact Swing table/tree semantic match by (row_label, col_header, role)
        if orig.row_label:
            orig_row = _normalize_text(orig.row_label)
            orig_col = _normalize_text(orig.col_header)
            orig_role = orig.role.strip().lower()
            sem_matches = [
                el
                for el in fresh
                if _normalize_text(el.row_label) == orig_row
                and (not orig_col or _normalize_text(el.col_header) == orig_col)
                and el.role.strip().lower() == orig_role
            ]
            if len(sem_matches) == 1:
                return sem_matches[0]
            if len(sem_matches) > 1:
                sem_matches.sort(
                    key=lambda el: math.hypot(
                        el.screen_rect.center_x - orig.screen_rect.center_x,
                        el.screen_rect.center_y - orig.screen_rect.center_y,
                    )
                )
                return sem_matches[0]
        # 3. Geometric center match with same role
        best: UIElement | None = None
        best_dist = 24.0
        for el in fresh:
            if el.role.strip().lower() != orig.role.strip().lower():
                continue
            dist = math.hypot(
                el.screen_rect.center_x - orig.screen_rect.center_x,
                el.screen_rect.center_y - orig.screen_rect.center_y,
            )
            if dist < best_dist:
                best_dist = dist
                best = el
        return best

    def _ocr_read_rect(self, win: WindowInfo, rect: Rect) -> str:
        """Read displayed text in a small screen rectangle via 2x upscaled OCR."""
        if not self.config.ocr_enabled or not rect.is_valid:
            return ""
        try:
            pad_rect = Rect(
                max(0, rect.x - 4),
                max(0, rect.y - 3),
                rect.width + 8,
                rect.height + 6,
            )
            img, _ = self.capture.capture_screen_rect(pad_rect)
            try:
                items = self.ocr.recognize_image(img, upscale=2.0)
            except TypeError:
                items = self.ocr.recognize_image(img)
            return " ".join(it.text.strip() for it in items if it.text.strip()).strip()
        except Exception:
            return ""

    def _driver_set_context(
        self,
        *,
        name: str,
        value: str,
        panel: str,
        windows: list[WindowInfo],
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        """TrustZone Cortex-M33 secure / non-secure context radio selector."""
        val_low = _normalize_text(value)
        if val_low in {"secure", "m33s", "s", "cortex-m33 secure", "cortex m33 secure"}:
            want_non_secure = False
            header_label = "Cortex-M33 secure"
        elif val_low in {
            "non_secure",
            "non-secure",
            "nonsecure",
            "m33ns",
            "ns",
            "cortex-m33 non secure",
            "cortex m33 non secure",
        }:
            want_non_secure = True
            header_label = "Cortex-M33 non secure"
        else:
            raise ValueError(
                f"Invalid TrustZone context value {value!r}; expected 'secure'/'M33S' or 'non_secure'/'M33NS'."
            )

        scope = panel.strip().lower() if panel.strip().lower() in _VALID_OBSERVE_SCOPES else "mode"
        self.observe(scope=scope, include_image=False, include_all_elements=True)
        elements = list(self._element_index.values())
        active_win = self.win32.get_active_window(windows) or windows[0]
        main_win = self.win32.get_main_window(windows) or active_win

        def _matches_ctx_header(txt: str) -> bool:
            low = _normalize_text(txt)
            if want_non_secure:
                return "non secure" in low or "non-secure" in low or "m33ns" in low
            return ("secure" in low or "m33s" in low) and "non" not in low

        # Strategy 1: JAB IPContextTable via read_table()
        tables = [e for e in elements if e.role.strip().lower() == "table" and e.screen_rect.is_valid]
        for tbl in tables:
            snap = self._read_table_snapshot(tbl.hwnd or main_win.hwnd, tbl.jab_path, main_win.rect)
            if not snap:
                continue
            headers = [str(h) for h in snap.get("headers", [])]
            target_col = next((i for i, h in enumerate(headers) if _matches_ctx_header(h)), -1)
            if target_col < 0:
                continue
            rows = snap.get("rows", [])
            chosen_cell: dict[str, Any] | None = None
            for row in rows:
                if not isinstance(row, list) or target_col >= len(row):
                    continue
                if name.strip():
                    row_txt = " ".join(
                        f"{c.get('row_label', '')} {c.get('name', '')} {c.get('value', '')} {c.get('text', '')}"
                        for c in row
                        if isinstance(c, dict)
                    )
                    if _normalize_text(name) not in _normalize_text(row_txt):
                        continue
                cell = row[target_col]
                if isinstance(cell, dict):
                    chosen_cell = cell
                    break
            if chosen_cell is not None:
                pre_checked = str(chosen_cell.get("checked_state", "unknown"))
                if pre_checked == "true":
                    return (
                        {
                            "status": "already_set",
                            "target": header_label,
                            "from_value": header_label,
                            "to_value": header_label,
                            "changed": [],
                            "unrequested": [],
                            "new_conflicts": [],
                            "dialog": None,
                            "revert_hint": "",
                            "revision": self._revision,
                        },
                        None,
                    )
                srect = chosen_cell.get("screen_rect")
                if isinstance(srect, dict) and int(srect.get("width", 0)) > 0 and int(srect.get("height", 0)) > 0:
                    cx = int(srect["x"]) + int(srect["width"]) // 2
                    cy = int(srect["y"]) + int(srect["height"]) // 2
                else:
                    cx = int(chosen_cell.get("screen_x", 0))
                    cy = int(chosen_cell.get("screen_y", 0))
                if cx > 0 and cy > 0:
                    before_img = self._safe_capture_thumbnail(main_win)
                    self._exec_click(main_win, cx, cy)
                    self._settle_ui(min_sleep=0.04, fallback_sleep=0.22)
                    self._revision += 1
                    dlg_after = self._check_post_action_dialog(initial_poll_sec=0.05)
                    if dlg_after is not None and dlg_after.get("decision_prompt"):
                        return cast(dict[str, Any], dlg_after["decision_prompt"]), None
                    post_snap = None
                    if self.swing_observer.is_connected:
                        sw_t = self.swing_observer.read_table_at(
                            hwnd=main_win.hwnd,
                            screen_x=cx,
                            screen_y=cy,
                            ref_window_rect=main_win.rect,
                            max_rows=20,
                        )
                        if sw_t is not None:
                            post_snap = sw_t.to_dict()
                    if post_snap is None:
                        post_snap = self._read_table_snapshot(
                            tbl.hwnd or main_win.hwnd, tbl.jab_path, main_win.rect
                        )
                    post_checked = "unknown"
                    if post_snap and rows:
                        row_idx = int(chosen_cell.get("row", 0))
                        post_rows = post_snap.get("rows", [])
                        if 0 <= row_idx < len(post_rows) and target_col < len(post_rows[row_idx]):
                            post_checked = str(post_rows[row_idx][target_col].get("checked_state", "unknown"))
                    vdiff = self._compute_diff_safe(before_img, self._safe_capture_thumbnail(main_win))
                    status: ActionStatus = (
                        "applied"
                        if post_checked == "true" or (post_checked == "unknown" and vdiff >= 0.0008)
                        else ("not_applied" if post_checked == "false" else "unverified")
                    )
                    return (
                        {
                            "status": status,
                            "target": header_label,
                            "from_value": pre_checked,
                            "to_value": header_label if status == "applied" else post_checked,
                            "changed": (
                                [{"control": "context", "from": pre_checked, "to": header_label}]
                                if status == "applied"
                                else []
                            ),
                            "unrequested": [],
                            "new_conflicts": [],
                            "dialog": dlg_after,
                            "revert_hint": (
                                f"set_control(action='set_context', value={'secure' if want_non_secure else 'non_secure'!r})"
                            ),
                            "visual_diff": round(vdiff, 5),
                            "revision": self._revision,
                        },
                        None,
                    )

        # Strategy 0: Direct Swing Observer radio/checkbox inside 'Runtime contexts:' row!
        ctx_radio = next(
            (
                e
                for e in elements
                if e.source == "swing"
                and e.role.strip().lower() in {"radio button", "check box", "table cell"}
                and e.screen_rect.is_valid
                and (
                    _matches_ctx_header(e.name)
                    or _matches_ctx_header(e.col_header)
                )
                and _norm_center(e)[0] >= 140.0
                and _norm_center(e)[1] <= 320.0
            ),
            None,
        )
        if ctx_radio is not None:
            pre_chk = _get_checked_state(ctx_radio)
            if pre_chk == "true":
                return (
                    {
                        "status": "already_set",
                        "target": header_label,
                        "from_value": header_label,
                        "to_value": header_label,
                        "changed": [],
                        "unrequested": [],
                        "new_conflicts": [],
                        "dialog": None,
                        "revert_hint": "",
                        "revision": self._revision,
                    },
                    None,
                )
            rwin = self._window_for_element(ctx_radio, windows, main_win)
            before_img = self._safe_capture_thumbnail(rwin)
            self._exec_click(rwin, ctx_radio.screen_rect.center_x, ctx_radio.screen_rect.center_y)
            self._settle_ui(min_sleep=0.04, fallback_sleep=0.22)
            self._revision += 1
            dlg_after = self._check_post_action_dialog(initial_poll_sec=0.05)
            if dlg_after is not None and dlg_after.get("decision_prompt"):
                return cast(dict[str, Any], dlg_after["decision_prompt"]), None
            post_el = self._reread_element(ctx_radio, rwin)
            post_chk = _get_checked_state(post_el) if post_el is not None else "unknown"
            vdiff = self._compute_diff_safe(before_img, self._safe_capture_thumbnail(rwin))
            status_r: ActionStatus = (
                "applied"
                if post_chk == "true" or (post_chk == "unknown" and vdiff >= 0.0002)
                else ("not_applied" if post_chk == "false" else "unverified")
            )
            return (
                {
                    "status": status_r,
                    "target": header_label,
                    "from_value": pre_chk,
                    "to_value": header_label if status_r == "applied" else post_chk,
                    "changed": (
                        [{"control": "context", "from": pre_chk, "to": header_label}]
                        if status_r == "applied"
                        else []
                    ),
                    "unrequested": [],
                    "new_conflicts": [],
                    "dialog": dlg_after,
                    "revert_hint": "",
                    "visual_diff": round(vdiff, 5),
                    "revision": self._revision,
                },
                None,
            )

        # Strategy 2: Locate header text ('Cortex-M33 secure' / 'Cortex-M33 non secure') in Mode pane
        header_el = next(
            (
                e
                for e in elements
                if e.screen_rect.is_valid and _matches_ctx_header(e.name or e.value)
            ),
            None,
        )
        if header_el is None:
            return (
                {
                    "status": "not_applied",
                    "target": header_label,
                    "from_value": "",
                    "to_value": "",
                    "changed": [],
                    "unrequested": [],
                    "new_conflicts": [],
                    "dialog": None,
                    "revert_hint": "",
                    "revision": self._revision,
                    "message": (
                        f"Could not locate TrustZone header {header_label!r} in the Mode pane."
                    ),
                },
                None,
            )

        # Look for radio button / table cell aligned directly below the header
        radio_cands = [
            e
            for e in elements
            if e.ref != header_el.ref
            and e.role.strip().lower() in {"radio button", "table cell", "check box"}
            and e.screen_rect.is_valid
            and e.screen_rect.y >= header_el.screen_rect.bottom - 4
            and e.screen_rect.y <= header_el.screen_rect.bottom + 120
            and abs(e.screen_rect.center_x - header_el.screen_rect.center_x)
            <= max(40, header_el.screen_rect.width // 2)
        ]
        radio_cands.sort(key=lambda e: e.screen_rect.y)

        click_x = header_el.screen_rect.center_x
        click_y = header_el.screen_rect.bottom + 16
        radio_el: UIElement | None = radio_cands[0] if radio_cands else None
        if radio_el is not None:
            pre_state = _get_checked_state(radio_el)
            if pre_state == "true":
                return (
                    {
                        "status": "already_set",
                        "target": header_label,
                        "from_value": header_label,
                        "to_value": header_label,
                        "changed": [],
                        "unrequested": [],
                        "new_conflicts": [],
                        "dialog": None,
                        "revert_hint": "",
                        "revision": self._revision,
                    },
                    None,
                )
            click_x = radio_el.screen_rect.center_x
            click_y = radio_el.screen_rect.center_y

        target_win = self._window_for_element(header_el, windows, main_win)
        before_img = self._safe_capture_thumbnail(target_win)
        self._exec_click(target_win, click_x, click_y)
        time.sleep(0.22)
        self._revision += 1

        dlg_after = self._check_post_action_dialog(initial_poll_sec=0.15)
        if dlg_after is not None and dlg_after.get("decision_prompt"):
            return cast(dict[str, Any], dlg_after["decision_prompt"]), None

        after_img = self._safe_capture_thumbnail(target_win)
        vdiff = self._compute_diff_safe(before_img, after_img)
        post_state: str = "unknown"
        if radio_el is not None:
            updated = self._reread_element(radio_el, target_win)
            if updated is not None:
                post_state = _get_checked_state(updated)

        if post_state == "true":
            status = "applied"
        elif post_state == "false":
            status = "not_applied"
        elif vdiff >= 0.0005:
            status = "applied"
        else:
            status = "unverified"

        return (
            {
                "status": status,
                "target": header_label,
                "from_value": _get_checked_state(radio_el) if radio_el else "unknown",
                "to_value": header_label if status == "applied" else post_state,
                "changed": (
                    [{"control": "context", "to": header_label}] if status == "applied" else []
                ),
                "unrequested": [],
                "new_conflicts": [],
                "dialog": dlg_after,
                "revert_hint": (
                    f"set_control(action='set_context', value={'secure' if want_non_secure else 'non_secure'!r})"
                ),
                "visual_diff": round(vdiff, 5),
                "revision": self._revision,
            },
            None,
        )

    def _driver_toggle(
        self, el: UIElement, target_win: WindowInfo, action: str
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        """Tri-state aware checkbox / radio / toggle driver (100% physical SendInput)."""
        pre_state = _get_checked_state(el)
        # NEVER treat 'unknown' as already unchecked!
        if action == "check" and pre_state == "true":
            return (
                {
                    "status": "already_set",
                    "target": el.to_compact_dict(),
                    "from_value": "true",
                    "to_value": "true",
                    "changed": [],
                    "unrequested": [],
                    "new_conflicts": [],
                    "dialog": None,
                    "revert_hint": "",
                    "revision": self._revision,
                },
                None,
            )
        if action == "uncheck" and pre_state == "false":
            return (
                {
                    "status": "already_set",
                    "target": el.to_compact_dict(),
                    "from_value": "false",
                    "to_value": "false",
                    "changed": [],
                    "unrequested": [],
                    "new_conflicts": [],
                    "dialog": None,
                    "revert_hint": "",
                    "revision": self._revision,
                },
                None,
            )

        role_low = el.role.strip().lower()
        if role_low == "check box" and el.screen_rect.width > 30:
            click_x = el.screen_rect.x + min(12, el.screen_rect.width // 4)
        else:
            click_x = el.screen_rect.center_x
        click_y = el.screen_rect.center_y

        before_img = self._safe_capture_thumbnail(target_win)
        self._exec_click(target_win, click_x, click_y)
        self._settle_ui(min_sleep=0.035, fallback_sleep=0.20)
        self._revision += 1

        dlg_after = self._check_post_action_dialog(initial_poll_sec=0.05)
        if dlg_after is not None and dlg_after.get("decision_prompt"):
            return cast(dict[str, Any], dlg_after["decision_prompt"]), None

        after_img = self._safe_capture_thumbnail(target_win)
        vdiff = self._compute_diff_safe(before_img, after_img)
        post_el = self._reread_element(el, target_win)
        post_state = _get_checked_state(post_el) if post_el is not None else "unknown"

        if action == "check":
            if post_state == "true":
                status: ActionStatus = "applied"
            elif post_state == "false":
                status = "not_applied"
            else:
                status = "unverified" if vdiff >= 0.0005 else "not_applied"
        elif action == "uncheck":
            if post_state == "false":
                status = "applied"
            elif post_state == "true":
                status = "not_applied"
            else:
                status = "unverified" if vdiff >= 0.0005 else "not_applied"
        else:  # toggle
            if pre_state != "unknown" and post_state != "unknown":
                status = "applied" if post_state != pre_state else "not_applied"
            else:
                status = "unverified" if vdiff >= 0.0005 else "not_applied"

        revert_action = "uncheck" if post_state == "true" else "check"
        return (
            {
                "status": status,
                "target": el.to_compact_dict(),
                "from_value": pre_state,
                "to_value": post_state,
                "changed": (
                    [{"control": el.display_label or el.ref, "from": pre_state, "to": post_state}]
                    if status == "applied"
                    else []
                ),
                "unrequested": [],
                "new_conflicts": [],
                "dialog": dlg_after,
                "revert_hint": f"set_control(ref={el.ref!r}, action={revert_action!r})",
                "visual_diff": round(vdiff, 5),
                "revision": self._revision,
            },
            None,
        )

    def _collect_visible_combo_items(
        self,
        combo_el: UIElement,
        target_win: WindowInfo,
        windows: list[WindowInfo],
    ) -> list[tuple[UIElement, WindowInfo]]:
        """Collect visible dropdown items from open popup windows (JAB + OCR fallback)."""
        items: list[tuple[UIElement, WindowInfo]] = []
        seen_keys: set[tuple[str, int, int]] = set()
        popups = [w for w in windows if w.is_popup and w.is_visible and not w.is_minimized]
        item_roles = {"list item", "menu item", "label", "table cell"}

        def _add(el: UIElement, owner: WindowInfo) -> None:
            txt = (el.name or el.value or "").strip()
            if not txt or not el.screen_rect.is_valid:
                return
            key = (_normalize_text(txt), el.screen_rect.center_x // 8, el.screen_rect.center_y // 8)
            if key in seen_keys:
                return
            seen_keys.add(key)
            items.append((el, owner))

        # 0. Ultra-fast Swing Observer popup list read (~5 ms)
        if self.swing_observer.is_connected:
            snap = self.swing_observer.snapshot(
                hwnd=target_win.hwnd,
                ref_window_rect=target_win.rect,
                include_tables=False,
                interactive_only=False,
                max_elements=200,
            )
            if snap is not None:
                pop_owner = popups[0] if popups else target_win
                for sel in snap.elements:
                    if sel.role.strip().lower() in {"list item", "menu item"}:
                        _add(sel, pop_owner)
                if items:
                    items.sort(key=lambda pair: (pair[0].screen_rect.y, pair[0].screen_rect.x))
                    return items

        # 1. Inspect open Swing popup windows first (the actual JComboBox popup list!)
        for pop in popups:
            pop_els: list[UIElement] = []
            if self._ensure_jab_started():
                try:
                    if self.jab.is_java_window(pop.hwnd):
                        pop_els, _, _ = self._call_jab_walk(
                            hwnd=pop.hwnd,
                            ref_window_rect=pop.rect,
                            max_depth=16,
                            max_nodes=400,
                            max_elements=120,
                            interactive_only=False,
                        )
                except Exception:
                    pop_els = []
            for pel in pop_els:
                if pel.role.strip().lower() in item_roles:
                    if not pel.hwnd:
                        pel.hwnd = pop.hwnd
                    _add(pel, pop)
            # OCR fallback for popup if JAB returned no list items
            if not pop_els and self.config.ocr_enabled and pop.rect.is_valid:
                try:
                    p_img, _ = self.capture.capture_screen_rect(pop.rect)
                    ocr_items = self.ocr.recognize_image(p_img)
                    sx = pop.rect.width / float(max(1, p_img.width))
                    sy = pop.rect.height / float(max(1, p_img.height))
                    for oel in ocr_items_to_ui_elements(
                        ocr_items,
                        source_rect=pop.rect,
                        window_rect=target_win.rect,
                        existing_jab_elements=[],
                        scale_x=sx,
                        scale_y=sy,
                    ):
                        oel.hwnd = pop.hwnd
                        _add(oel, pop)
                except Exception:
                    pass

        # 2. Also inspect target_win in case Swing rendered an in-frame lightweight popup
        if not items and self._ensure_jab_started():
            try:
                if self.jab.is_java_window(target_win.hwnd):
                    win_els, _, _ = self._call_jab_walk(
                        hwnd=target_win.hwnd,
                        ref_window_rect=target_win.rect,
                        max_depth=24,
                        max_nodes=800,
                        max_elements=180,
                        interactive_only=False,
                    )
                    for wel in win_els:
                        if wel.role.strip().lower() not in {"list item", "menu item"}:
                            continue
                        if not wel.screen_rect.is_valid:
                            continue
                        if abs(wel.screen_rect.center_x - combo_el.screen_rect.center_x) <= max(
                            220, combo_el.screen_rect.width
                        ):
                            _add(wel, target_win)
            except Exception:
                pass

        items.sort(key=lambda pair: (pair[0].screen_rect.y, pair[0].screen_rect.x))
        return items

    def _driver_select_option(
        self,
        el: UIElement,
        target_win: WindowInfo,
        value: str,
        *,
        already_open: bool = False,
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        """Real ComboBox driver: inspect all items, open, scroll up to 6x, click, read back."""
        cleaned_val = (value or "").strip()
        if not cleaned_val:
            raise ValueError("select_option requires a non-empty 'value'.")

        combo_hwnd = el.hwnd or target_win.hwnd
        combo_snap: dict[str, Any] | None = None
        if el.combo_items:
            combo_snap = {
                "selected": el.value,
                "items": list(el.combo_items),
            }
        elif el.source == "jab" and el.jab_path and el.role.strip().lower() == "combo box":
            combo_snap = self._read_combo_snapshot(combo_hwnd, el.jab_path)
        pre_val = (
            (str(combo_snap.get("selected", "")) if combo_snap else "")
            or el.value
            or (el.name if el.role.strip().lower() == "table cell" else "")
        )

        # Idempotency check
        if pre_val and _values_equivalent(pre_val, cleaned_val):
            return (
                {
                    "status": "already_set",
                    "target": el.to_compact_dict(),
                    "from_value": pre_val,
                    "to_value": pre_val,
                    "changed": [],
                    "unrequested": [],
                    "new_conflicts": [],
                    "dialog": None,
                    "revert_hint": "",
                    "revision": self._revision,
                },
                None,
            )

        exact_target = cleaned_val
        available_options: list[str] = []
        if combo_snap and combo_snap.get("items"):
            available_options = [str(x) for x in combo_snap["items"]]
            exact_hits = [
                opt
                for opt in available_options
                if _normalize_text(opt) == _normalize_text(cleaned_val)
                or _values_equivalent(opt, cleaned_val)
            ]
            if exact_hits:
                exact_target = exact_hits[0]
            else:
                sub_hits = [
                    opt
                    for opt in available_options
                    if _normalize_text(cleaned_val) in _normalize_text(opt)
                ]
                if len(sub_hits) == 1:
                    exact_target = sub_hits[0]
                elif len(sub_hits) > 1:
                    return (
                        {
                            "status": "ambiguous",
                            "target": el.to_compact_dict(),
                            "from_value": pre_val,
                            "to_value": pre_val,
                            "changed": [],
                            "unrequested": [],
                            "new_conflicts": [],
                            "dialog": None,
                            "revert_hint": "",
                            "revision": self._revision,
                            "candidates": sub_hits,
                            "available_options": available_options,
                            "message": f"Option {cleaned_val!r} matched multiple combo items.",
                        },
                        None,
                    )
                else:
                    return (
                        {
                            "status": "not_applied",
                            "target": el.to_compact_dict(),
                            "from_value": pre_val,
                            "to_value": pre_val,
                            "changed": [],
                            "unrequested": [],
                            "new_conflicts": [],
                            "dialog": None,
                            "revert_hint": "",
                            "revision": self._revision,
                            "available_options": available_options,
                            "message": (
                                f"Option {cleaned_val!r} is not in combo box {el.display_label!r}."
                            ),
                        },
                        None,
                    )

        # Open dropdown via physical click
        if not already_open:
            self._exec_click(target_win, el.screen_rect.center_x, el.screen_rect.center_y)
            time.sleep(0.20)

        target_norm = _normalize_text(exact_target)
        val_norm = _normalize_text(cleaned_val)
        prev_sig: tuple[str, ...] | None = None
        seen_options: list[str] = []
        seen_low: set[str] = set()
        clicked_option = False
        scroll_steps_used = 0

        for step in range(7):  # initial view + up to 6 scrolls down
            cur_wins = self.win32.find_cubemx_windows()
            vis_pairs = self._collect_visible_combo_items(el, target_win, cur_wins)

            for item_el, _ in vis_pairs:
                lbl = (item_el.name or item_el.value or "").strip()
                low = _normalize_text(lbl)
                if lbl and low not in seen_low:
                    seen_low.add(low)
                    seen_options.append(lbl)

            if not vis_pairs:
                # Popup never opened (e.g. disabled combo box); bail fast instead of looping 7x
                if step >= 1:
                    break
                time.sleep(0.06)
                continue

            sig = tuple(_normalize_text(it.name or it.value) for it, _ in vis_pairs)

            # Match exact option first, then unambiguous substring when full list wasn't known
            matched_pair: tuple[UIElement, WindowInfo] | None = None
            for item_el, item_win in vis_pairs:
                lbl = (item_el.name or item_el.value or "").strip()
                if _normalize_text(lbl) == target_norm or _values_equivalent(lbl, exact_target):
                    matched_pair = (item_el, item_win)
                    break
            if matched_pair is None and not available_options:
                sub_pairs = [
                    pair
                    for pair in vis_pairs
                    if val_norm in _normalize_text(pair[0].name or pair[0].value)
                ]
                if len(sub_pairs) == 1:
                    matched_pair = sub_pairs[0]

            if matched_pair is not None:
                opt_el, opt_win = matched_pair
                self._exec_click(
                    opt_win, opt_el.screen_rect.center_x, opt_el.screen_rect.center_y
                )
                clicked_option = True
                break

            if step > 0 and sig == prev_sig:
                # Visible list stopped changing -> end of scroll container
                break
            prev_sig = sig

            if step < 6:
                if vis_pairs:
                    mid_el = vis_pairs[len(vis_pairs) // 2][0]
                    scroll_x = mid_el.screen_rect.center_x
                    scroll_y = mid_el.screen_rect.center_y
                else:
                    popups = [w for w in cur_wins if w.is_popup and w.is_visible]
                    if popups:
                        scroll_x = popups[0].rect.center_x
                        scroll_y = popups[0].rect.center_y
                    else:
                        scroll_x = el.screen_rect.center_x
                        scroll_y = el.screen_rect.bottom + max(36, el.screen_rect.height * 2)
                self._exec_scroll(target_win, scroll_x, scroll_y, direction="down", amount=5)
                scroll_steps_used += 1
                time.sleep(0.15)

        self._revision += 1

        if not clicked_option:
            self._exec_keys(target_win, ["escape"])
            time.sleep(0.10)
            return (
                {
                    "status": "not_applied",
                    "target": el.to_compact_dict(),
                    "from_value": pre_val,
                    "to_value": pre_val,
                    "changed": [],
                    "unrequested": [],
                    "new_conflicts": [],
                    "dialog": None,
                    "revert_hint": "",
                    "scroll_steps": scroll_steps_used,
                    "available_options": available_options,
                    "seen_options": seen_options,
                    "revision": self._revision,
                    "message": (
                        f"Could not locate visible dropdown option {exact_target!r} after "
                        f"{scroll_steps_used} scroll step(s)."
                    ),
                },
                None,
            )

        # Wait for popup close and focus settle
        self._settle_ui(min_sleep=0.04, fallback_sleep=0.22)
        dlg_after = self._check_post_action_dialog(initial_poll_sec=0.05)
        if dlg_after is not None and dlg_after.get("decision_prompt"):
            return cast(dict[str, Any], dlg_after["decision_prompt"]), None

        # Read back committed value
        post_val = ""
        if el.source == "jab" and el.jab_path and el.role.strip().lower() == "combo box":
            post_snap = self._read_combo_snapshot(combo_hwnd, el.jab_path)
            if post_snap:
                post_val = str(post_snap.get("selected", "")).strip()
        if not post_val:
            post_el = self._reread_element(el, target_win)
            if post_el is not None:
                post_val = (
                    post_el.value
                    or (post_el.name if post_el.role.strip().lower() == "table cell" else "")
                ).strip()
        if not post_val:
            post_val = self._ocr_read_rect(target_win, el.screen_rect)

        if post_val and (
            _values_equivalent(post_val, exact_target) or _values_equivalent(post_val, cleaned_val)
        ):
            status: ActionStatus = "applied"
        elif post_val:
            status = "not_applied"
        else:
            status = "unverified"

        return (
            {
                "status": status,
                "target": el.to_compact_dict(),
                "from_value": pre_val,
                "to_value": post_val,
                "changed": (
                    [{"control": el.display_label or el.ref, "from": pre_val, "to": post_val}]
                    if status == "applied"
                    else []
                ),
                "unrequested": [],
                "new_conflicts": [],
                "dialog": dlg_after,
                "scroll_steps": scroll_steps_used,
                "revert_hint": (
                    f"set_control(ref={el.ref!r}, value={pre_val!r}, action='select_option')"
                    if pre_val
                    else ""
                ),
                "revision": self._revision,
            },
            None,
        )

    def _driver_set_text(
        self,
        el: UIElement,
        target_win: WindowInfo,
        value: str,
        *,
        clear_first: bool,
        press_enter: bool,
        original_name: str,
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        """Physical text/table-cell/Clock-HCLK input driver with modal gating & numeric readback."""
        role_low = el.role.strip().lower()
        pre_val = (
            el.value
            or (el.name if role_low == "table cell" else "")
            or (el.name if el.source == "ocr" and _NUMERIC_RE.match(el.name.strip()) else "")
        ).strip()

        if pre_val and value and _values_equivalent(pre_val, value):
            return (
                {
                    "status": "already_set",
                    "target": el.to_compact_dict(),
                    "from_value": pre_val,
                    "to_value": pre_val,
                    "changed": [],
                    "unrequested": [],
                    "new_conflicts": [],
                    "dialog": None,
                    "revert_hint": "",
                    "revision": self._revision,
                },
                None,
            )

        before_img = self._safe_capture_thumbnail(target_win)
        self._exec_click(target_win, el.screen_rect.center_x, el.screen_rect.center_y)
        time.sleep(0.08)

        # If clicking a table cell opened a dropdown popup, delegate to combo driver!
        if role_low == "table cell":
            cur_wins = self.win32.find_cubemx_windows()
            if any(w.is_popup and w.is_visible and not w.is_minimized for w in cur_wins):
                return self._driver_select_option(el, target_win, value, already_open=True)

        if clear_first:
            self._exec_keys(target_win, ["ctrl", "a"])
            time.sleep(0.03)
            self._exec_keys(target_win, ["backspace"])
            time.sleep(0.03)

        if value:
            self._exec_type(target_win, value)
            time.sleep(0.04)

        if press_enter:
            self._exec_keys(target_win, ["enter"])
        elif role_low == "table cell":
            self._exec_keys(target_win, ["tab"])

        self._revision += 1

        # Monitor for Clock Wizard / progress / validation modal dialogs
        is_hclk = "hclk" in _normalize_text(f"{original_name} {el.name}")
        dlg_after = self._check_post_action_dialog(
            wait_progress_sec=25.0,
            initial_poll_sec=0.55 if is_hclk else 0.25,
        )
        if dlg_after is not None and dlg_after.get("decision_prompt"):
            return cast(dict[str, Any], dlg_after["decision_prompt"]), None

        after_img = self._safe_capture_thumbnail(target_win)
        vdiff = self._compute_diff_safe(before_img, after_img)

        # Read back committed value
        post_val = ""
        if el.source in ("swing", "jab"):
            post_el = self._reread_element(el, target_win)
            if post_el is not None:
                post_val = (
                    post_el.value
                    or (post_el.name if post_el.role.strip().lower() == "table cell" else "")
                ).strip()
        if not post_val:
            post_val = self._ocr_read_rect(target_win, el.screen_rect)

        if post_val and _values_equivalent(post_val, value):
            status: ActionStatus = "applied"
        elif post_val and not _values_equivalent(post_val, value):
            status = "not_applied"
        else:
            status = "unverified"

        return (
            {
                "status": status,
                "target": el.to_compact_dict(),
                "from_value": pre_val,
                "to_value": post_val,
                "changed": (
                    [{"control": el.display_label or el.ref, "from": pre_val, "to": post_val}]
                    if status == "applied"
                    else []
                ),
                "unrequested": [],
                "new_conflicts": [],
                "dialog": dlg_after,
                "visual_diff": round(vdiff, 5),
                "revert_hint": (
                    f"set_control(ref={el.ref!r}, value={pre_val!r}, action='set_text')"
                    if pre_val and not el.ref.startswith("__")
                    else ""
                ),
                "revision": self._revision,
            },
            None,
        )

    # ------------------------------------------------------------------
    # TOOL 6: press(...)
    # ------------------------------------------------------------------

    def press(
        self,
        ref: str = "",
        text: str = "",
        path: str = "",
        button: str = "left",
        clicks: int = 1,
        modifiers: str = "",
        observe_after: bool = False,
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        """Click an element by ref/text or step through a cascading menu ``path`` ('A > B')."""
        with self._lock:
            norm_button = (button or "left").strip().lower()
            if norm_button not in _VALID_BUTTONS:
                raise ValueError(
                    f"Invalid mouse button {button!r}; expected one of: {', '.join(sorted(_VALID_BUTTONS))}"
                )
            click_count = max(1, int(clicks))
            mod_list = _parse_flat_tokens(modifiers) or None

            windows = self._require_cubemx_windows()
            blocked = self._guard_mutation(windows)
            if blocked is not None:
                return blocked, None

            self._ensure_ioc_backup(windows)

            if (path or "").strip():
                return self._press_menu_path(
                    path=path,
                    button=cast(MouseButton, norm_button),
                    modifiers=mod_list,
                    observe_after=observe_after,
                    windows=windows,
                )

            ref_key = (ref or "").strip()
            text_q = (text or "").strip()
            if not ref_key and not text_q:
                raise ValueError("press requires 'ref', 'text', or 'path'.")

            active_win = self.win32.get_active_window(windows) or windows[0]
            el: UIElement | None = None
            if ref_key:
                if not self._element_index:
                    self.observe(include_image=False, include_all_elements=True)
                el = self._element_index.get(ref_key) or self._element_index.get(ref_key.lower())
                if el is None:
                    raise ValueError(
                        f"Element ref {ref!r} not found in current observation "
                        f"({len(self._element_index)} cached elements)."
                    )
            else:
                el = self._find_best_element(text_q, min_score=0.65) if self._element_index else None
                if el is None:
                    self.observe(include_image=False, include_all_elements=True)
                    el = self._find_best_element(text_q, min_score=0.45)
                if el is None:
                    return (
                        {
                            "status": "not_applied",
                            "target": text_q,
                            "changed": [],
                            "unrequested": [],
                            "new_conflicts": [],
                            "dialog": None,
                            "revert_hint": "",
                            "revision": self._revision,
                            "message": f"No visible UI element matched text {text!r}.",
                        },
                        None,
                    )

            target_win = self._window_for_element(el, windows, active_win)
            before_img = self._safe_capture_thumbnail(target_win)
            self._exec_click(
                target_win,
                el.screen_rect.center_x,
                el.screen_rect.center_y,
                button=cast(MouseButton, norm_button),
                clicks=click_count,
                modifiers=mod_list,
            )
            time.sleep(0.18)
            self._revision += 1

            dlg_after = self._check_post_action_dialog(initial_poll_sec=0.15)
            if dlg_after is not None and dlg_after.get("decision_prompt"):
                prompt = dict(cast(dict[str, Any], dlg_after["decision_prompt"]))
                prompt["clicked"] = el.to_compact_dict()
                return prompt, None

            after_img = self._safe_capture_thumbnail(target_win)
            vdiff = self._compute_diff_safe(before_img, after_img)

            cap_res: CaptureResult | None = None
            obs_dict: dict[str, Any] | None = None
            if observe_after:
                obs_dict, cap_res = self.observe()

            status: ActionStatus = "applied" if (vdiff >= 0.0005 or dlg_after is not None) else "unverified"
            out: dict[str, Any] = {
                "status": status,
                "clicked": el.to_compact_dict(),
                "screen_x": el.screen_rect.center_x,
                "screen_y": el.screen_rect.center_y,
                "button": norm_button,
                "clicks": click_count,
                "visual_diff": round(vdiff, 5),
                "changed": [{"pressed": el.display_label or el.ref}] if status == "applied" else [],
                "unrequested": [],
                "new_conflicts": [],
                "dialog": dlg_after,
                "revert_hint": "",
                "revision": self._revision,
            }
            if obs_dict is not None:
                out["observation"] = obs_dict
            return out, cap_res

    def _press_menu_path(
        self,
        *,
        path: str,
        button: MouseButton,
        modifiers: list[str] | None,
        observe_after: bool,
        windows: list[WindowInfo],
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        steps = [seg.strip() for seg in path.split(">") if seg.strip()]
        if not steps:
            raise ValueError("path must contain at least one menu step.")

        active_win = self.win32.get_active_window(windows) or windows[0]
        before_img = self._safe_capture_thumbnail(active_win)
        completed: list[dict[str, Any]] = []
        menu_roles = {
            "menu",
            "menu item",
            "check box menu item",
            "radio button menu item",
            "push button",
            "toggle button",
            "label",
            "ocr_text",
        }

        for idx, step_label in enumerate(steps):
            self.observe(include_image=False, include_all_elements=True)
            cur_wins = self.win32.find_cubemx_windows()
            cur_active = self.win32.get_active_window(cur_wins) or active_win

            step_el = self._find_best_element(
                step_label, roles=menu_roles, min_score=0.52
            ) or self._find_best_element(step_label, min_score=0.52)

            if step_el is None:
                if completed:
                    self._exec_keys(cur_active, ["escape"])
                return (
                    {
                        "status": "not_applied",
                        "path": path,
                        "steps_completed": completed,
                        "failed_step": step_label,
                        "changed": [],
                        "unrequested": [],
                        "new_conflicts": [],
                        "dialog": None,
                        "revert_hint": "",
                        "revision": self._revision,
                        "message": f"Menu item {step_label!r} not found at step {idx + 1}/{len(steps)}.",
                    },
                    None,
                )

            step_win = self._window_for_element(step_el, cur_wins, cur_active)
            is_last = idx == len(steps) - 1
            if not is_last:
                # Hover first for cascading submenus inside popups; click top-level menus or if no submenu opened
                pre_popup_hwnds = {w.hwnd for w in cur_wins if w.is_popup}
                if step_win.is_popup:
                    self._exec_move(
                        step_win, step_el.screen_rect.center_x, step_el.screen_rect.center_y
                    )
                    time.sleep(0.22)
                    post_popup_hwnds = {
                        w.hwnd for w in self.win32.find_cubemx_windows() if w.is_popup
                    }
                    if post_popup_hwnds <= pre_popup_hwnds:
                        self._exec_click(
                            step_win, step_el.screen_rect.center_x, step_el.screen_rect.center_y
                        )
                        time.sleep(0.18)
                else:
                    self._exec_click(
                        step_win, step_el.screen_rect.center_x, step_el.screen_rect.center_y
                    )
                    time.sleep(0.22)
            else:
                self._exec_click(
                    step_win,
                    step_el.screen_rect.center_x,
                    step_el.screen_rect.center_y,
                    button=button,
                    clicks=1,
                    modifiers=modifiers,
                )
                time.sleep(0.20)

            completed.append(step_el.to_compact_dict())

        self._revision += 1
        dlg_after = self._check_post_action_dialog(initial_poll_sec=0.15)
        if dlg_after is not None and dlg_after.get("decision_prompt"):
            prompt = dict(cast(dict[str, Any], dlg_after["decision_prompt"]))
            prompt["steps_completed"] = completed
            return prompt, None

        after_img = self._safe_capture_thumbnail(active_win)
        vdiff = self._compute_diff_safe(before_img, after_img)

        cap_res: CaptureResult | None = None
        obs_dict: dict[str, Any] | None = None
        if observe_after:
            obs_dict, cap_res = self.observe()

        out: dict[str, Any] = {
            "status": "applied",
            "path": path,
            "steps_completed": completed,
            "visual_diff": round(vdiff, 5),
            "changed": [{"menu_path": path}],
            "unrequested": [],
            "new_conflicts": [],
            "dialog": dlg_after,
            "revert_hint": "",
            "revision": self._revision,
        }
        if obs_dict is not None:
            out["observation"] = obs_dict
        return out, cap_res

    # ------------------------------------------------------------------
    # TOOL 7: raw_input(...)
    # ------------------------------------------------------------------

    def raw_input(
        self,
        kind: str,
        x: float = -1.0,
        y: float = -1.0,
        x2: float = -1.0,
        y2: float = -1.0,
        coord_space: str = "",
        text: str = "",
        keys: str = "",
        modifiers: str = "",
        direction: str = "down",
        amount: int = 3,
        duration_ms: int = 250,
    ) -> dict[str, Any]:
        """Low-level Win32 physical input guarded by DecisionGate, returning unverified + diff."""
        with self._lock:
            raw_kind = (kind or "").strip().lower()
            norm_kind = _RAW_KIND_ALIASES.get(raw_kind, raw_kind)
            if norm_kind not in _VALID_RAW_KINDS:
                raise ValueError(
                    f"Invalid raw_input kind {kind!r}; expected one of: "
                    f"{', '.join(sorted(_VALID_RAW_KINDS))}"
                )

            eff_cs_raw = (coord_space or self.config.default_coord_space).strip().lower()
            if eff_cs_raw not in _VALID_COORD_SPACES:
                raise ValueError(
                    f"Invalid coord_space {coord_space!r}; expected one of: "
                    f"{', '.join(sorted(_VALID_COORD_SPACES))}"
                )
            eff_cs = cast(CoordSpace, eff_cs_raw)

            windows = self._require_cubemx_windows()
            active_win = self.win32.get_active_window(windows) or windows[0]
            ref_rect = (
                self.last_capture.window_rect
                if (eff_cs == "image" and self.last_capture is not None)
                else active_win.rect
            )

            mod_tokens = _parse_flat_tokens(modifiers)
            key_tokens = _parse_flat_tokens(keys)

            # Pre-compute screen point for click/move/scroll/drag so modal guard can inspect it
            sx = sy = sx2 = sy2 = 0
            has_xy = not (x == -1.0 and y == -1.0)
            if norm_kind in {"click", "double_click", "right_click", "middle_click", "move"}:
                if not has_xy:
                    raise ValueError(f"raw_input(kind={norm_kind!r}) requires (x, y) coordinates.")
                sx, sy = CoordinateMapper.to_screen_point(x, y, eff_cs, ref_rect, self.last_capture)
            elif norm_kind == "drag":
                if not has_xy or (x2 == -1.0 and y2 == -1.0):
                    raise ValueError("raw_input(kind='drag') requires (x, y) and (x2, y2).")
                sx, sy = CoordinateMapper.to_screen_point(x, y, eff_cs, ref_rect, self.last_capture)
                sx2, sy2 = CoordinateMapper.to_screen_point(
                    x2, y2, eff_cs, ref_rect, self.last_capture
                )
            elif norm_kind == "scroll":
                if has_xy:
                    sx, sy = CoordinateMapper.to_screen_point(
                        x, y, eff_cs, ref_rect, self.last_capture
                    )
                else:
                    sx, sy = active_win.rect.center_x, active_win.rect.center_y

            # Modal commit-action guard for raw_input
            def _is_raw_commit_on_modal(dlg: WindowInfo, dlg_info: dict[str, Any]) -> bool:
                if norm_kind in {"key", "keys"}:
                    all_low = {t.lower() for t in (*mod_tokens, *key_tokens)}
                    if all_low & _COMMIT_KEYS:
                        return True
                    return False
                if norm_kind == "type":
                    if "\n" in text or "\r" in text:
                        return True
                    return False
                if norm_kind in {"click", "double_click", "right_click", "middle_click"}:
                    btn_els: list[UIElement] = dlg_info.get("button_elements", [])
                    for btn in btn_els:
                        lbl_low = _normalize_text(btn.name)
                        if lbl_low in _COMMIT_BUTTON_NAMES:
                            r = btn.screen_rect
                            if (r.x - 4) <= sx <= (r.right + 4) and (r.y - 4) <= sy <= (r.bottom + 4):
                                return True
                    # If no buttons could be parsed, block clicks inside the modal dialog itself
                    if not btn_els and dlg.rect.contains(sx, sy):
                        return True
                    return False
                return False

            blocked = self._guard_mutation(
                windows,
                allow_modal_non_commit=True,
                raw_commit_check=_is_raw_commit_on_modal,
            )
            if blocked is not None:
                return blocked

            if norm_kind not in {"move", "scroll"}:
                self._ensure_ioc_backup(windows)

            target_win = active_win
            if has_xy:
                for w in windows:
                    if w.is_visible and not w.is_minimized and w.rect.contains(sx, sy):
                        target_win = w
                        break

            pre_dialog_hwnds = {d.hwnd for d in self._get_open_dialogs(windows)}
            before_img = self._safe_capture_thumbnail(target_win)

            meta: dict[str, Any] = {}
            if norm_kind in {"click", "double_click", "right_click", "middle_click"}:
                btn_map: dict[str, tuple[MouseButton, int]] = {
                    "click": ("left", 1),
                    "double_click": ("left", 2),
                    "right_click": ("right", 1),
                    "middle_click": ("middle", 1),
                }
                btn, cnt = btn_map[norm_kind]
                self._exec_click(target_win, sx, sy, button=btn, clicks=cnt, modifiers=mod_tokens or None)
                meta.update({"screen_x": sx, "screen_y": sy, "button": btn, "clicks": cnt})
            elif norm_kind == "move":
                self._exec_move(target_win, sx, sy)
                meta.update({"screen_x": sx, "screen_y": sy})
            elif norm_kind == "drag":
                self._exec_drag(
                    target_win,
                    sx,
                    sy,
                    sx2,
                    sy2,
                    modifiers=mod_tokens or None,
                    duration_ms=duration_ms,
                )
                meta.update({"start": {"x": sx, "y": sy}, "end": {"x": sx2, "y": sy2}})
            elif norm_kind == "scroll":
                norm_dir = (direction or "down").strip().lower()
                if norm_dir not in _VALID_SCROLL_DIRECTIONS:
                    raise ValueError(
                        f"Invalid scroll direction {direction!r}; expected one of: "
                        f"{', '.join(sorted(_VALID_SCROLL_DIRECTIONS))}"
                    )
                self._exec_scroll(
                    target_win,
                    sx,
                    sy,
                    direction=cast(ScrollDirection, norm_dir),
                    amount=max(1, int(amount)),
                )
                meta.update(
                    {"screen_x": sx, "screen_y": sy, "direction": norm_dir, "amount": max(1, int(amount))}
                )
            elif norm_kind == "type":
                self._exec_type(target_win, text)
                meta.update({"typed_length": len(text)})
            else:  # key / keys
                combined_keys = [*mod_tokens, *key_tokens]
                if not combined_keys:
                    raise ValueError("raw_input(kind='keys') requires non-empty 'keys'.")
                self._exec_keys(target_win, combined_keys)
                meta.update({"keys": combined_keys})

            time.sleep(0.12)
            self._revision += 1

            dlg_after = self._check_post_action_dialog(
                initial_poll_sec=0.10, ignore_hwnds=pre_dialog_hwnds
            )
            after_img = self._safe_capture_thumbnail(target_win)
            vdiff = self._compute_diff_safe(before_img, after_img)

            if dlg_after is not None and dlg_after.get("decision_prompt"):
                prompt = dict(cast(dict[str, Any], dlg_after["decision_prompt"]))
                prompt["visual_diff"] = round(vdiff, 5)
                prompt["input_kind"] = norm_kind
                return prompt

            return {
                "status": "unverified",
                "kind": norm_kind,
                "window_hwnd": target_win.hwnd,
                "visual_diff": round(vdiff, 5),
                "changed": [],
                "unrequested": [],
                "new_conflicts": [],
                "dialog": dlg_after,
                "revert_hint": "",
                "revision": self._revision,
                **meta,
            }

    # ------------------------------------------------------------------
    # TOOL 8: project(...)
    # ------------------------------------------------------------------

    def project(
        self,
        action: str,
        target: str = "",
        ioc_path: str = "",
        section: str = "summary",
        trustzone: str = "ask",
        board_default_modes: str = "ask",
        timeout_sec: float = 60.0,
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        """Project lifecycle: read_ioc, audit, save, new_mcu, new_board, load_ioc, generate."""
        with self._lock:
            raw_act = (action or "").strip().lower()
            norm_act = _PROJECT_ACTION_ALIASES.get(raw_act, raw_act)
            if norm_act not in _VALID_PROJECT_ACTIONS:
                raise ValueError(
                    f"Invalid project action {action!r}; expected one of: "
                    f"{', '.join(sorted(_VALID_PROJECT_ACTIONS))}"
                )

            # Strictly read-only actions (work even while DecisionGate is locked)
            if norm_act == "read_ioc":
                return self._project_read_ioc(ioc_path=ioc_path, section=section), None
            if norm_act == "audit":
                return self._project_audit(ioc_path=ioc_path), None

            # All remaining actions are mutating and gated by DecisionGate
            if norm_act in ("save", "generate"):
                windows = self._require_cubemx_windows()
                blocked = self._guard_mutation(windows)
                if blocked is not None:
                    return blocked, None
            else:
                # new_mcu / new_board / load_ioc may launch CubeMX if not running
                wins = self.win32.find_cubemx_windows()
                blocked = self._guard_mutation(wins)
                if blocked is not None:
                    return blocked, None

            if norm_act == "save":
                if (ioc_path or target).strip():
                    return self.configure(plan=f"save {(ioc_path or target).strip()}")
                return self._project_save()
            if norm_act == "load_ioc":
                return self._project_load_ioc(ioc_path or target, timeout_sec=timeout_sec)
            if norm_act == "new_mcu" and wins and self._ensure_swing_observer(wins):
                return self.configure(plan=f"new {target}" + {"enabled": "; trustzone=on", "disabled": "; trustzone=off"}.get(trustzone, ""))
            if norm_act in ("new_mcu", "new_board"):
                return self._project_new_selector(
                    mode=norm_act,
                    target=target,
                    trustzone=trustzone,
                    board_default_modes=board_default_modes,
                    timeout_sec=timeout_sec,
                )
            return self._project_generate(ioc_path=ioc_path, timeout_sec=timeout_sec)

    def _resolve_ioc_path_or_raise(self, ioc_path: str) -> Path:
        cleaned = (ioc_path or "").strip()
        if cleaned:
            resolved = Path(cleaned)
            if not resolved.is_file():
                raise ValueError(f"IOC file not found: {resolved}")
            resolved = resolved.resolve()
            self.decision_gate.set_project_ioc(str(resolved))
            return resolved

        windows = self.win32.find_cubemx_windows()
        main_win = self.win32.get_main_window(windows) if windows else None
        detected = self._detect_active_ioc_path(main_win, windows)
        if not detected:
            raise ValueError(
                "No saved .ioc project path could be detected from the active STM32CubeMX "
                "window title. Save the project in STM32CubeMX or pass ioc_path explicitly."
            )
        resolved = Path(detected).resolve()
        self.decision_gate.set_project_ioc(str(resolved))
        return resolved

    def _project_read_ioc(self, *, ioc_path: str, section: str) -> dict[str, Any]:
        resolved = self._resolve_ioc_path_or_raise(ioc_path)
        data = summarize_ioc(resolved, section=section)
        data["revision"] = self._revision
        return data

    def _project_audit(self, *, ioc_path: str) -> dict[str, Any]:
        resolved = self._resolve_ioc_path_or_raise(ioc_path)
        raw_props = parse_ioc_file(resolved)
        summary = summarize_ioc(resolved, section="summary")
        findings = self.decision_gate.audit_project_for_generate(summary, raw_props)
        return {
            "status": "applied",
            "action": "audit",
            "ioc_path": str(resolved),
            "finding_count": len(findings),
            "findings": findings,
            "decision_audit": self.decision_gate.get_audit_summary(),
            "revision": self._revision,
        }

    def _project_save(self) -> tuple[dict[str, Any], CaptureResult | None]:
        windows = self._require_cubemx_windows()
        main_win = self.win32.get_main_window(windows) or windows[0]
        active_ioc = self._detect_active_ioc_path(main_win, windows)
        backup_path = self._ensure_ioc_backup(windows)

        pre_mtime = 0
        if active_ioc and Path(active_ioc).is_file():
            try:
                pre_mtime = Path(active_ioc).stat().st_mtime_ns
            except OSError:
                pre_mtime = 0

        self._exec_keys(main_win, ["ctrl", "s"])
        time.sleep(0.45)
        self._revision += 1

        dlg_after = self._check_post_action_dialog(initial_poll_sec=0.15)
        if dlg_after is not None and dlg_after.get("decision_prompt"):
            obs_dict, cap_res = self.observe()
            prompt = dict(cast(dict[str, Any], dlg_after["decision_prompt"]))
            prompt["observation"] = obs_dict
            return prompt, cap_res

        mtime_changed = False
        post_ioc = self._detect_active_ioc_path(main_win, self.win32.find_cubemx_windows()) or active_ioc
        if post_ioc and Path(post_ioc).is_file():
            try:
                post_mtime = Path(post_ioc).stat().st_mtime_ns
                mtime_changed = post_mtime != pre_mtime
            except OSError:
                mtime_changed = False

        now = self.win32.get_main_window(self.win32.find_cubemx_windows())
        main_title = now.title if now is not None else "*"  # CubeMX marks unsaved changes with a star
        status: ActionStatus = "applied" if mtime_changed else "already_set" if post_ioc and "*" not in main_title else "unverified"
        return (
            {
                "status": status,
                "action": "save",
                "ioc_path": post_ioc,
                "backup_path": backup_path,
                "mtime_changed": mtime_changed,
                "changed": [{"saved_ioc": post_ioc}] if mtime_changed else [],
                "unrequested": [],
                "new_conflicts": [],
                "dialog": dlg_after,
                "revert_hint": f"Restore backup from {backup_path}" if backup_path else "",
                "revision": self._revision,
            },
            None,
        )

    def _project_load_ioc(
        self, raw_ioc_path: str, *, timeout_sec: float
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        cleaned = (raw_ioc_path or "").strip()
        if not cleaned:
            raise ValueError("action='load_ioc' requires a non-empty 'ioc_path'.")
        resolved = Path(cleaned).resolve()
        if not resolved.is_file():
            raise ValueError(f"IOC file not found: {resolved}")
        abs_ioc = str(resolved)
        self._active_ioc_path = abs_ioc
        self.decision_gate.set_project_ioc(abs_ioc)

        existing = self.win32.find_cubemx_windows()
        if not existing:
            self.session("launch", ioc_path=abs_ioc, timeout_sec=timeout_sec)
            self.wait(timeout_sec=min(timeout_sec, 15.0))
            obs_dict, cap_res = self.observe()
            return (
                {
                    "status": "applied",
                    "action": "load_ioc",
                    "method": "launch_with_ioc",
                    "ioc_path": abs_ioc,
                    "changed": [{"loaded_ioc": abs_ioc}],
                    "unrequested": [],
                    "new_conflicts": [],
                    "dialog": None,
                    "revert_hint": "",
                    "revision": self._revision,
                    "observation": obs_dict,
                },
                cap_res,
            )

        main_win = self.win32.get_main_window(existing) or existing[0]
        self._exec_keys(main_win, ["ctrl", "l"])
        self._revision += 1

        dlg_deadline = time.monotonic() + min(timeout_sec, 8.0)
        load_dlg: WindowInfo | None = None
        while time.monotonic() < dlg_deadline:
            wins = self.win32.find_cubemx_windows()
            dialogs = self._get_open_dialogs(wins)
            if dialogs:
                load_dlg = dialogs[0]
                break
            time.sleep(0.2)

        if load_dlg is not None:
            dlg_info = self._inspect_dialog(load_dlg)
            joined_low = _normalize_text(" | ".join([load_dlg.title, *dlg_info["texts"]]))
            # If CubeMX asks "Save current project before loading?", gate on DecisionGate!
            if "save" in joined_low and ("yes" in {_normalize_text(b) for b in dlg_info["buttons"]}):
                return self._open_modal_decision(load_dlg, dlg_info), None

            text_fields = [
                el
                for el in dlg_info["elements"]
                if el.source in ("swing", "jab")
                and el.role.strip().lower() in {"text", "editbar"}
                and el.screen_rect.is_valid
            ]
            if text_fields:
                text_fields.sort(key=lambda e: -e.window_rect.y)
                tf = text_fields[0]
                self._exec_click(load_dlg, tf.screen_rect.center_x, tf.screen_rect.center_y)
                time.sleep(0.05)
                self._exec_keys(load_dlg, ["ctrl", "a"])
                time.sleep(0.03)
                self._exec_keys(load_dlg, ["backspace"])
                time.sleep(0.03)
                self._exec_type(load_dlg, abs_ioc)
                time.sleep(0.05)
                self._exec_keys(load_dlg, ["enter"])
            else:
                self._exec_keys(load_dlg, ["ctrl", "a"])
                time.sleep(0.03)
                self._exec_type(load_dlg, abs_ioc)
                time.sleep(0.05)
                self._exec_keys(load_dlg, ["enter"])
        else:
            time.sleep(0.3)
            self._exec_type(main_win, abs_ioc)
            time.sleep(0.05)
            self._exec_keys(main_win, ["enter"])

        # Wait for progress / check for migration or warning dialog
        dlg_after = self._check_post_action_dialog(
            wait_progress_sec=min(timeout_sec, 25.0), initial_poll_sec=0.5
        )
        if dlg_after is not None and dlg_after.get("decision_prompt"):
            obs_dict, cap_res = self.observe()
            prompt = dict(cast(dict[str, Any], dlg_after["decision_prompt"]))
            prompt["observation"] = obs_dict
            return prompt, cap_res

        self.wait(timeout_sec=min(timeout_sec, 15.0), wait_for_no_dialog=True)
        obs_dict, cap_res = self.observe()
        loaded_ok = (
            resolved.name.lower() in str(obs_dict.get("active_window", {}).get("title", "")).lower()
            or obs_dict.get("active_ioc_path", "") == abs_ioc
            or obs_dict.get("screen_type") == "pinout_config"
        )
        return (
            {
                "status": "applied" if loaded_ok else "unverified",
                "action": "load_ioc",
                "method": "ctrl_l_dialog",
                "ioc_path": abs_ioc,
                "changed": [{"loaded_ioc": abs_ioc}] if loaded_ok else [],
                "unrequested": [],
                "new_conflicts": [],
                "dialog": dlg_after,
                "revert_hint": "",
                "revision": self._revision,
                "observation": obs_dict,
            },
            cap_res,
        )

    def _is_offline_refresh_popup(self, dlg_info: dict[str, Any]) -> bool:
        """Identify ONLY safe offline network/refresh error popups during Selector load."""
        joined = _normalize_text(" | ".join([dlg_info["title"], *dlg_info["texts"]]))
        btns = {_normalize_text(b) for b in dlg_info["buttons"]}
        if any(m in joined for m in _TRUSTZONE_DIALOG_MARKERS):
            return False
        if any(m in joined for m in _BOARD_DEFAULT_MARKERS):
            return False
        if not any(m in joined for m in _OFFLINE_REFRESH_MARKERS):
            return False
        return bool(btns & {"ok", "close"}) and "yes" not in btns and "overwrite" not in btns

    def _project_new_selector(
        self,
        *,
        mode: str,
        target: str,
        trustzone: str,
        board_default_modes: str,
        timeout_sec: float,
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        cleaned_target = (target or "").strip()
        if not cleaned_target:
            raise ValueError(
                f"action={mode!r} requires a non-empty 'target' part number or board name."
            )
        norm_tz = (trustzone or "ask").strip().lower()
        if norm_tz not in _VALID_TRUSTZONE_CHOICES:
            raise ValueError(
                f"Invalid trustzone {trustzone!r}; expected one of: "
                f"{', '.join(sorted(_VALID_TRUSTZONE_CHOICES))}"
            )
        norm_board = (board_default_modes or "ask").strip().lower()
        if norm_board not in _VALID_BOARD_DEFAULT_MODES:
            raise ValueError(
                f"Invalid board_default_modes {board_default_modes!r}; expected one of: "
                f"{', '.join(sorted(_VALID_BOARD_DEFAULT_MODES))}"
            )
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be > 0.")

        steps: list[str] = []
        deadline = time.monotonic() + float(timeout_sec)

        if not self.win32.find_cubemx_windows():
            self.session("launch", timeout_sec=min(timeout_sec, 35.0))
            self.wait(timeout_sec=min(timeout_sec, 12.0))
            steps.append("launched STM32CubeMX")

        obs_summary, _ = self.observe(include_image=False, include_all_elements=True)
        screen_type = str(obs_summary.get("screen_type", "unknown"))
        windows = self._require_cubemx_windows()
        active_win = self.win32.get_active_window(windows) or windows[0]

        # 1. Open Selector if not already open
        if screen_type not in ("mcu_selector", "board_selector"):
            btn_label = (
                "ACCESS TO BOARD SELECTOR" if mode == "new_board" else "ACCESS TO MCU SELECTOR"
            )
            access_btn = self._find_best_element(btn_label, min_score=0.58)
            if access_btn is not None:
                awin = self._window_for_element(access_btn, windows, active_win)
                self._exec_click(
                    awin, access_btn.screen_rect.center_x, access_btn.screen_rect.center_y
                )
                steps.append(f"clicked {access_btn.name!r}")
            else:
                self._exec_keys(active_win, ["ctrl", "n"])
                steps.append("pressed Ctrl+N")

            # Wait for selector to appear, dismissing ONLY offline refresh error popups if needed
            sel_start = time.monotonic()
            retried_open = False
            sel_deadline = min(deadline, sel_start + 45.0)
            while time.monotonic() < sel_deadline:
                wins_now = self.win32.find_cubemx_windows()
                open_dlgs = self._get_open_dialogs(wins_now)
                if not open_dlgs and not retried_open and (time.monotonic() - sel_start) >= 2.5:
                    retried_open = True
                    mwin_retry = self.win32.get_main_window(wins_now) or wins_now[0]
                    self._exec_keys(mwin_retry, ["ctrl", "n"])
                    steps.append("retried Ctrl+N to open MCU Selector")
                for dlg in open_dlgs:
                    dinfo = self._inspect_dialog(dlg)
                    if dinfo["classification"] == "selector":
                        break
                    if dinfo["classification"] == "progress":
                        continue
                    if self._is_offline_refresh_popup(dinfo):
                        dismiss = next(
                            (
                                b
                                for b in dinfo["button_elements"]
                                if _normalize_text(b.name) in {"ok", "close"}
                            ),
                            None,
                        )
                        if dismiss is not None:
                            self._exec_click(
                                dlg, dismiss.screen_rect.center_x, dismiss.screen_rect.center_y
                            )
                            steps.append(f"dismissed offline refresh popup ({dlg.title!r})")
                            time.sleep(0.25)
                    elif dinfo["classification"] == "decision_required":
                        return self._open_modal_decision(dlg, dinfo), None

                obs_summary, _ = self.observe(include_image=False, include_all_elements=True)
                screen_type = str(obs_summary.get("screen_type", "unknown"))
                if screen_type in ("mcu_selector", "board_selector"):
                    break
                time.sleep(0.35)

        # 2. Switch Selector tab if needed
        desired_screen = "board_selector" if mode == "new_board" else "mcu_selector"
        if screen_type != desired_screen:
            tab_label = "Board Selector" if mode == "new_board" else "MCU/MPU Selector"
            tab_el = self._find_best_element(
                tab_label,
                roles={"page tab", "push button", "toggle button", "label", "ocr_text"},
                min_score=0.60,
            )
            if tab_el is not None:
                wins_now = self._require_cubemx_windows()
                twin = self._window_for_element(tab_el, wins_now, wins_now[0])
                self._exec_click(twin, tab_el.screen_rect.center_x, tab_el.screen_rect.center_y)
                steps.append(f"switched to {tab_label!r}")
                time.sleep(0.45)
                self.observe(include_image=False, include_all_elements=True)

        # 3. Type part number / board name into Commercial Part Number field
        elements = list(self._element_index.values())
        cpn_el = self._find_selector_part_number_field(elements)
        if cpn_el is None:
            raise RuntimeError(
                "Could not locate the 'Commercial Part Number' input field in the STM32CubeMX Selector."
            )
        wins_now = self._require_cubemx_windows()
        cpn_win = self._window_for_element(cpn_el, wins_now, wins_now[0])
        if cpn_el.role.strip().lower() in {"text", "editbar", "combo box"}:
            cx, cy = cpn_el.screen_rect.center_x, cpn_el.screen_rect.center_y
        else:
            cx, cy = cpn_el.screen_rect.center_x, cpn_el.screen_rect.bottom + 16
        self._exec_click(cpn_win, cx, cy)
        time.sleep(0.05)
        self._exec_keys(cpn_win, ["ctrl", "a"])
        time.sleep(0.03)
        self._exec_keys(cpn_win, ["backspace"])
        time.sleep(0.03)
        self._exec_type(cpn_win, cleaned_target)
        steps.append(f"typed part number {cleaned_target!r}")
        time.sleep(0.7)

        # 4. Select matching row in filtered list
        self.observe(include_image=False, include_all_elements=True)
        elements = list(self._element_index.values())
        target_norm = _normalize_text(cleaned_target)
        row_candidates = [
            el
            for el in elements
            if el.role.strip().lower() not in {"text", "editbar"}
            and el.screen_rect.is_valid
            and el.screen_rect.iou(cpn_el.screen_rect) < 0.5
            and _norm_center(el)[0] >= 220.0
            and _norm_center(el)[1] >= 160.0
            and (
                target_norm in _normalize_text(el.name)
                or target_norm in _normalize_text(el.value)
            )
        ]
        if row_candidates:
            row_candidates.sort(
                key=lambda e: (
                    0 if _normalize_text(e.name) == target_norm else 1,
                    0 if e.role.strip().lower() in {"table cell", "list item"} else 1,
                    e.window_rect.y,
                    e.window_rect.x,
                )
            )
            chosen_row = row_candidates[0]
        else:
            chosen_row = self._find_best_element(
                cleaned_target,
                elements=elements,
                min_score=0.55,
                predicate=lambda e: e.role.strip().lower() not in {"text", "editbar"}
                and e.screen_rect.iou(cpn_el.screen_rect) < 0.5
                and _norm_center(e)[1] >= 160.0,
            )

        if chosen_row is None:
            return (
                {
                    "status": "not_applied",
                    "action": mode,
                    "target": cleaned_target,
                    "steps": steps,
                    "changed": [],
                    "unrequested": [],
                    "new_conflicts": [],
                    "dialog": None,
                    "revert_hint": "",
                    "revision": self._revision,
                    "message": f"No matching MCU/Board entry found for {cleaned_target!r}.",
                },
                None,
            )

        wins_now = self._require_cubemx_windows()
        rwin = self._window_for_element(chosen_row, wins_now, wins_now[0])
        self._exec_click(rwin, chosen_row.screen_rect.center_x, chosen_row.screen_rect.center_y)
        steps.append(f"selected {chosen_row.display_label!r}")
        time.sleep(0.3)

        # 5. Click 'Start Project'
        self.observe(include_image=False, include_all_elements=False)
        start_btn = self._find_best_element(
            "Start Project", roles={"push button", "ocr_text", "label"}, min_score=0.60
        )
        if start_btn is None:
            raise RuntimeError(
                "Could not find the 'Start Project' button in the STM32CubeMX Selector."
            )
        wins_now = self._require_cubemx_windows()
        swin = self._window_for_element(start_btn, wins_now, wins_now[0])
        self._exec_click(swin, start_btn.screen_rect.center_x, start_btn.screen_rect.center_y)
        steps.append("clicked 'Start Project'")
        self._revision += 1

        # 6. Monitor TrustZone / Board Default Modes / progress dialogs (NEVER silently guess 'ask'!)
        popup_deadline = min(deadline, time.monotonic() + 18.0)
        while time.monotonic() < popup_deadline:
            time.sleep(0.35)
            wins_now = self.win32.find_cubemx_windows()
            dialogs = self._get_open_dialogs(wins_now)
            if not dialogs:
                obs_check, _ = self.observe(include_image=False, include_all_elements=False)
                if obs_check.get("screen_type") == "pinout_config":
                    break
                continue

            dlg = dialogs[0]
            dinfo = self._inspect_dialog(dlg)
            if dinfo["classification"] in ("progress", "selector"):
                continue

            joined_low = _normalize_text(" | ".join([dlg.title, *dinfo["texts"], *dinfo["buttons"]]))

            # TrustZone prompt
            if any(m in joined_low for m in _TRUSTZONE_DIALOG_MARKERS):
                if norm_tz == "ask":
                    obs_dlg, cap_dlg = self.observe()
                    prompt = self._open_modal_decision(dlg, dinfo)
                    prompt["steps"] = steps
                    prompt["observation"] = obs_dlg
                    return prompt, cap_dlg
                want_with = norm_tz in ("enabled", "with", "yes")
                btn = next(
                    (
                        b
                        for b in dinfo["button_elements"]
                        if (
                            ("with trustzone" in _normalize_text(b.name) or _normalize_text(b.name) == "yes")
                            if want_with
                            else ("without trustzone" in _normalize_text(b.name) or _normalize_text(b.name) == "no")
                        )
                    ),
                    None,
                )
                if btn is not None:
                    self._exec_click(dlg, btn.screen_rect.center_x, btn.screen_rect.center_y)
                    steps.append(f"clicked {btn.name!r} for trustzone={norm_tz}")
                    if btn.role.strip().lower() == "radio button":
                        ok_btn = next(
                            (b for b in dinfo["button_elements"] if _normalize_text(b.name) == "ok"),
                            None,
                        )
                        if ok_btn is not None:
                            time.sleep(0.2)
                            self._exec_click(
                                dlg, ok_btn.screen_rect.center_x, ok_btn.screen_rect.center_y
                            )
                            steps.append("clicked 'OK' to confirm TrustZone selection")
                    continue
                return self._open_modal_decision(dlg, dinfo), None

            # Board default modes prompt
            if any(m in joined_low for m in _BOARD_DEFAULT_MARKERS):
                if norm_board == "ask":
                    obs_dlg, cap_dlg = self.observe()
                    prompt = self._open_modal_decision(dlg, dinfo)
                    prompt["steps"] = steps
                    prompt["observation"] = obs_dlg
                    return prompt, cap_dlg
                desired = "yes" if norm_board == "yes" else "no"
                btn = next(
                    (b for b in dinfo["button_elements"] if _normalize_text(b.name) == desired),
                    None,
                )
                if btn is not None:
                    self._exec_click(dlg, btn.screen_rect.center_x, btn.screen_rect.center_y)
                    steps.append(f"clicked {btn.name!r} for board_default_modes={norm_board}")
                    continue
                return self._open_modal_decision(dlg, dinfo), None

            # Any other unrecognized modal -> DecisionGate!
            if dinfo["classification"] == "decision_required":
                obs_dlg, cap_dlg = self.observe()
                prompt = self._open_modal_decision(dlg, dinfo)
                prompt["steps"] = steps
                prompt["observation"] = obs_dlg
                return prompt, cap_dlg

        wait_left = max(1.0, min(15.0, deadline - time.monotonic()))
        self.wait(timeout_sec=wait_left, wait_for_no_dialog=True)
        obs_dict, cap_res = self.observe()
        entered = obs_dict.get("screen_type") == "pinout_config"
        return (
            {
                "status": "applied" if entered else "unverified",
                "action": mode,
                "target": cleaned_target,
                "trustzone": norm_tz,
                "board_default_modes": norm_board,
                "steps": steps,
                "changed": [{"new_project": cleaned_target}] if entered else [],
                "unrequested": [],
                "new_conflicts": [],
                "dialog": None,
                "revert_hint": "",
                "revision": self._revision,
                "observation": obs_dict,
            },
            cap_res,
        )

    def _project_generate(
        self, *, ioc_path: str, timeout_sec: float
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        """Hardware-audited, modal-gated, disk-verified GENERATE CODE workflow."""
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be > 0.")

        windows = self._require_cubemx_windows()
        main_win = self.win32.get_main_window(windows) or windows[0]

        # 1. Pre-generate hardware audit if a saved .ioc exists
        active_ioc = (ioc_path or "").strip() or self._detect_active_ioc_path(main_win, windows)
        project_dir: Path | None = None
        if active_ioc and Path(active_ioc).is_file():
            ioc_file = Path(active_ioc).resolve()
            active_ioc = str(ioc_file)
            project_dir = ioc_file.parent
            self.decision_gate.set_project_ioc(active_ioc)
            self._ensure_ioc_backup(windows)

            try:
                raw_props = parse_ioc_file(ioc_file)
                ioc_summary = summarize_ioc(ioc_file, section="summary")
                findings = self.decision_gate.audit_project_for_generate(ioc_summary, raw_props)
                if findings and self.decision_gate.practice and in_practice_folder(active_ioc):
                    for f in findings:
                        self.decision_gate.record_practice(f["title"], "proceed_as_configured")
                    findings = []
            except Exception as exc:
                logger.debug("Pre-generate IOC audit skipped: %s", exc)
                findings = []

            if findings:
                evidence_lines = [
                    f"- [{f['id']}] {f['title']}: {f['detail']}" for f in findings
                ]
                rec = self.decision_gate.open_decision(
                    kind="hardware_audit",
                    risk="hardware",
                    subject=f"Pre-generate hardware audit ({len(findings)} finding(s))",
                    question=(
                        "Pre-generate hardware audit found unconfirmed critical defaults. "
                        "Should we proceed with code generation as configured, or pause to fix them first?"
                    ),
                    evidence="\n".join(evidence_lines),
                    options=[
                        DecisionOption(
                            key="proceed_as_configured",
                            label="Proceed as configured",
                            effect="Approve these audit items for this project and unlock GENERATE CODE",
                        ),
                        DecisionOption(
                            key="pause_to_fix",
                            label="Pause to fix settings first",
                            effect="Unlock writes without approving audit items so you can modify settings",
                        ),
                    ],
                    binding_key="",
                    metadata={
                        "batch_binding_keys": [f["binding_key"] for f in findings],
                        "findings": findings,
                        "ioc_path": active_ioc,
                    },
                )
                prompt = self._pending_decision_payload(rec.to_prompt_dict())
                prompt["findings"] = findings
                prompt["ioc_path"] = active_ioc
                return prompt, None

        # 2. Snapshot project directory files & mtimes BEFORE clicking GENERATE CODE
        pre_snapshot: dict[str, tuple[int, int]] = (
            _snapshot_project_files(project_dir) if project_dir is not None else {}
        )

        # 3. Click 'GENERATE CODE' button on screen (fallback: Alt+K)
        t0 = time.monotonic()
        deadline = t0 + float(timeout_sec)

        self.observe(include_image=False, include_all_elements=False, target_hwnd=main_win.hwnd)
        gen_btn = self._find_best_element(
            "GENERATE CODE", roles={"push button", "ocr_text"}, min_score=0.65
        )
        if gen_btn is not None:
            gwin = self._window_for_element(gen_btn, windows, main_win)
            self._exec_click(gwin, gen_btn.screen_rect.center_x, gen_btn.screen_rect.center_y)
            trigger_method = "button_click"
        else:
            self._exec_keys(main_win, ["alt", "k"])
            trigger_method = "alt_k_fallback"
        self._revision += 1

        # 4. Monitor dialogs (ZERO blind warning acceptance!)
        seen_progress = False
        completion_dialog_seen = False
        completion_dialog_closed = False

        while time.monotonic() < deadline:
            remaining_s = deadline - time.monotonic()
            if remaining_s <= 0:
                break
            time.sleep(min(0.35, remaining_s))

            wins = self.win32.find_cubemx_windows()
            dialogs = self._get_open_dialogs(wins)

            if not dialogs:
                elapsed_s = time.monotonic() - t0
                if seen_progress:
                    break
                if elapsed_s >= 3.0:
                    # Re-check disk before exiting in case generation finished silently
                    break
                continue

            dlg = dialogs[0]
            dinfo = self._inspect_dialog(dlg)
            cls = dinfo["classification"]

            if cls == "progress":
                seen_progress = True
                continue

            if cls == "completion":
                completion_dialog_seen = True
                close_btn = next(
                    (
                        b
                        for b in dinfo["button_elements"]
                        if _normalize_text(b.name) == "close"
                    ),
                    None,
                )
                if close_btn is not None:
                    self._exec_click(
                        dlg, close_btn.screen_rect.center_x, close_btn.screen_rect.center_y
                    )
                else:
                    self.win32.close_window(dlg.hwnd)
                completion_dialog_closed = self._wait_until_window_closed(dlg.hwnd, timeout_sec=2.0)
                break

            if cls == "decision_required":
                obs_dlg, cap_dlg = self.observe()
                prompt = self._open_modal_decision(dlg, dinfo)
                prompt["trigger_method"] = trigger_method
                prompt["elapsed_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
                prompt["decision_audit"] = self.decision_gate.get_audit_summary()
                prompt["observation"] = obs_dlg
                return prompt, cap_dlg

            # Selector or other transient dialog -> keep waiting briefly
            seen_progress = True

        # 5. DISK VERIFICATION (eliminates false silent-success bug!)
        post_snapshot: dict[str, tuple[int, int]] = (
            _snapshot_project_files(project_dir) if project_dir is not None else {}
        )
        added_files, modified_files = _diff_file_snapshots(pre_snapshot, post_snapshot)
        files_changed_count = len(added_files) + len(modified_files)

        verified = completion_dialog_seen or files_changed_count > 0
        status: ActionStatus = "applied" if verified else "not_applied"
        diagnostic = ""
        if not verified:
            diagnostic = (
                "Code generation could not be verified: neither a Code Generation completion "
                "dialog nor any file additions/modifications were detected on disk"
                + (f" under {project_dir}." if project_dir is not None else " (no saved .ioc path detected).")
            )

        obs_dict, cap_res = self.observe()
        receipt: dict[str, Any] = {
            "status": status,
            "action": "generate",
            "trigger_method": trigger_method,
            "ioc_path": active_ioc,
            "project_dir": str(project_dir) if project_dir is not None else "",
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "completion_dialog_seen": completion_dialog_seen,
            "completion_dialog_closed": completion_dialog_closed,
            "files_changed_count": files_changed_count,
            "added_files": added_files[:40],
            "modified_files": modified_files[:40],
            "changed": (
                [{"generated_files_changed": files_changed_count, "completion_dialog": completion_dialog_seen}]
                if verified
                else []
            ),
            "unrequested": [],
            "new_conflicts": [],
            "dialog": None,
            "revert_hint": "",
            "decision_audit": self.decision_gate.get_audit_summary(),
            "revision": self._revision,
            "observation": obs_dict,
        }
        if diagnostic:
            receipt["message"] = diagnostic
        return receipt, cap_res

    # ------------------------------------------------------------------
    # TOOL 9: wait(...)
    # ------------------------------------------------------------------

    def wait(
        self,
        timeout_sec: float = 20.0,
        wait_for_text: str = "",
        wait_for_no_dialog: bool = False,
        poll_interval_sec: float = 0.4,
    ) -> dict[str, Any]:
        """Wait until STM32CubeMX is visually stable and meets optional text/dialog conditions."""
        with self._lock:
            if timeout_sec < 0:
                raise ValueError("timeout_sec must be >= 0.")
            if poll_interval_sec <= 0:
                raise ValueError("poll_interval_sec must be > 0.")

            interval = max(0.01, float(poll_interval_sec))
            needle = _normalize_text(wait_for_text)
            t0 = time.monotonic()
            deadline = t0 + float(timeout_sec)

            prev_img: Image.Image | None = None
            prev_hwnd: int = 0
            stable_checks = 0
            matched_text = ""
            last_screen_type = "not_running"
            last_dialog_count = 0
            last_active_win: WindowInfo | None = None

            while True:
                windows = self.win32.find_cubemx_windows()
                open_dialogs = self._get_open_dialogs(windows)
                self.decision_gate.reconcile_direct_dialog_close(open_dialogs)

                if not windows:
                    prev_img = None
                    prev_hwnd = 0
                    stable_checks = 0
                    last_screen_type = "not_running"
                    last_dialog_count = 0
                    last_active_win = None
                else:
                    main_win = self.win32.get_main_window(windows)
                    active_win, _ = self._select_observation_target(windows, 0)
                    last_active_win = active_win
                    if active_win.hwnd != prev_hwnd:
                        prev_img = None
                        stable_checks = 0
                        prev_hwnd = active_win.hwnd

                    last_dialog_count = len(open_dialogs)
                    no_dialog_ok = (not wait_for_no_dialog) or (last_dialog_count == 0)

                    jab_elements, _, _, _ = self._walk_jab_windows(
                        target=active_win,
                        main_win=main_win,
                        windows=windows,
                        interactive_only=False,
                        max_depth=20,
                        max_nodes=600,
                        max_elements=150,
                    )
                    has_progress_bar = self._is_progress_animating(open_dialogs, jab_elements)

                    img: Image.Image | None = None
                    if not active_win.is_minimized and active_win.rect.is_valid:
                        popups_present = any(w.is_popup for w in windows)
                        try:
                            img, _ = self.capture.capture_window(
                                active_win.hwnd,
                                active_win.rect,
                                prefer_desktop=popups_present,
                            )
                        except Exception as exc:
                            logger.debug("wait capture failed: %s", exc)
                            img = None

                    if img is not None:
                        if prev_img is not None:
                            diff = self.capture.compute_visual_diff(prev_img, img)
                            if diff < 0.004 and not has_progress_bar:
                                stable_checks += 1
                            else:
                                stable_checks = 0
                        prev_img = img
                    elif not has_progress_bar:
                        stable_checks += 1
                    else:
                        stable_checks = 0

                    extra_ocr_texts: list[str] = []
                    matched_text = ""
                    text_ok = True
                    if needle:
                        matched_text = self._match_text_in_elements_and_titles(
                            needle, active_win, main_win, jab_elements
                        )
                        if not matched_text and self.config.ocr_enabled and img is not None:
                            try:
                                ocr_items = self.ocr.recognize_image(img)
                            except Exception:
                                ocr_items = []
                            for item in ocr_items:
                                extra_ocr_texts.append(item.text)
                                if not matched_text and needle in _normalize_text(item.text):
                                    matched_text = item.text.strip()
                        text_ok = bool(matched_text)

                    last_screen_type = self._classify_screen_type(
                        active_win, main_win, jab_elements, extra_texts=extra_ocr_texts
                    )

                    if stable_checks >= 2 and no_dialog_ok and text_ok and not has_progress_bar:
                        return {
                            "status": "applied",
                            "ready": True,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                            "screen_type": last_screen_type,
                            "matched_text": matched_text,
                            "dialog_count": last_dialog_count,
                            "active_window": active_win.to_dict(),
                            "pending_decision": (
                                self.decision_gate.pending.to_prompt_dict()
                                if self.decision_gate.is_locked
                                and self.decision_gate.pending is not None
                                else None
                            ),
                            "revision": self._revision,
                        }

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {
                        "status": "not_applied",
                        "ready": False,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                        "screen_type": last_screen_type,
                        "matched_text": matched_text,
                        "dialog_count": last_dialog_count,
                        "active_window": last_active_win.to_dict() if last_active_win else None,
                        "pending_decision": (
                            self.decision_gate.pending.to_prompt_dict()
                            if self.decision_gate.is_locked
                            and self.decision_gate.pending is not None
                            else None
                        ),
                        "revision": self._revision,
                    }
                time.sleep(min(interval, remaining))

    # ------------------------------------------------------------------
    # TOOL 10: decide(...)
    # ------------------------------------------------------------------

    def decide(
        self,
        action: str,
        decision_id: str = "",
        choice: str = "",
        user_words: str = "",
        question: str = "",
        options_csv: str = "",
        reason: str = "",
        risk: str = "hardware",
        source: str = "relayed",
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        """Manage the mandatory Human-in-the-Loop DecisionGate (status, ask_user, answer, cancel)."""
        with self._lock:
            norm_act = (action or "").strip().lower()
            if norm_act not in _VALID_DECIDE_ACTIONS:
                raise ValueError(
                    f"Invalid decide action {action!r}; expected one of: "
                    f"{', '.join(sorted(_VALID_DECIDE_ACTIONS))}"
                )

            windows = self.win32.find_cubemx_windows()
            open_dialogs = self._get_open_dialogs(windows)

            if norm_act == "status":
                self.decision_gate.reconcile_direct_dialog_close(open_dialogs)
                return (
                    {
                        "status": "applied",
                        "action": "status",
                        "revision": self._revision,
                        **self.decision_gate.get_audit_summary(),
                    },
                    None,
                )

            if norm_act == "ask_user":
                cleaned_q = (question or "").strip()
                if not cleaned_q:
                    raise ValueError("decide(action='ask_user') requires a non-empty 'question'.")
                norm_risk = (risk or "hardware").strip().lower()
                if norm_risk not in _VALID_DECISION_RISKS:
                    raise ValueError(
                        f"Invalid risk {risk!r}; expected one of: "
                        f"{', '.join(sorted(_VALID_DECISION_RISKS))}"
                    )

                options: list[DecisionOption] = []
                raw_opts = (options_csv or "").strip()
                if raw_opts:
                    sep = "|" if "|" in raw_opts else ","
                    for part in raw_opts.split(sep):
                        seg = part.strip()
                        if not seg:
                            continue
                        options.append(DecisionOption(key=seg, label=seg))

                rec = self.decision_gate.open_decision(
                    kind="agent_question",
                    risk=cast(DecisionRisk, norm_risk),
                    subject=(reason or cleaned_q)[:120],
                    question=cleaned_q,
                    evidence=(reason or "").strip(),
                    options=options,
                )
                return self._pending_decision_payload(rec.to_prompt_dict()), None

            if norm_act == "cancel":
                cancelled = self.decision_gate.cancel_pending(reason=reason or user_words)
                return (
                    {
                        "status": "applied" if cancelled is not None else "already_set",
                        "action": "cancel",
                        "cancelled": cancelled.to_audit_dict() if cancelled is not None else None,
                        "writes_locked": self.decision_gate.is_locked,
                        "revision": self._revision,
                    },
                    None,
                )

            # norm_act == "answer"
            pending = self.decision_gate.pending
            if pending is None or pending.status != "pending":
                self.decision_gate.reconcile_direct_dialog_close(open_dialogs)
                raise ValueError("There is no pending user decision to answer.")

            was_modal = pending.kind == "modal_dialog"
            modal_hwnd = pending.dialog_hwnd
            pending_kind = pending.kind
            option_labels = {o.key.lower(): o.label for o in pending.options}

            # Do NOT persist modal clicks or 'pause_to_fix' audit rejections into the ledger
            persist = True
            if pending_kind == "modal_dialog":
                persist = False
            elif pending_kind == "hardware_audit" and choice.strip().lower() == "pause_to_fix":
                persist = False

            resolved = self.decision_gate.resolve(
                decision_id=decision_id,
                choice=choice,
                source=AI_PRACTICE if self._is_practice_choice(pending) else (source or "relayed").strip() or "relayed",
                user_words=user_words,
                persist=persist,
            )

            # If this answered an open CubeMX modal dialog, physically click the approved
            # option/button — INCLUDING when the user explicitly chose a 'Cancel'/'Abort'
            # button on the modal itself!
            if was_modal and modal_hwnd > 0:
                dlg_win = self.win32.get_window_info(modal_hwnd)
                if dlg_win is not None and dlg_win.is_visible and not dlg_win.is_minimized:
                    dinfo = self._inspect_dialog(dlg_win)
                    target_label = option_labels.get(resolved.chosen.lower(), resolved.chosen)
                    target_norm = _normalize_text(target_label)
                    chosen_norm = _normalize_text(resolved.chosen)

                    # Support radio-button modal choices (e.g. TrustZone 'with TrustZone activated ?'):
                    # select the chosen radio button first, then click the modal's confirm button.
                    matched_radio: UIElement | None = None
                    for rad in dinfo.get("radio_elements", []):
                        r_norm = _normalize_text(rad.name)
                        if r_norm == target_norm or r_norm == chosen_norm:
                            matched_radio = rad
                            break
                    if matched_radio is None and dinfo.get("radio_elements"):
                        matched_radio = self._find_best_element(
                            target_label,
                            elements=dinfo["radio_elements"],
                            min_score=0.60,
                        )

                    if matched_radio is not None:
                        self._exec_click(
                            dlg_win,
                            matched_radio.screen_rect.center_x,
                            matched_radio.screen_rect.center_y,
                        )
                        time.sleep(0.18)
                        ok_btn = next(
                            (
                                b
                                for b in dinfo["button_elements"]
                                if _normalize_text(b.name) in {"ok", "finish", "yes", "continue", "apply"}
                            ),
                            dinfo["button_elements"][0] if dinfo["button_elements"] else None,
                        )
                        matched_btn = ok_btn or matched_radio
                        if ok_btn is not None:
                            self._exec_click(
                                dlg_win,
                                ok_btn.screen_rect.center_x,
                                ok_btn.screen_rect.center_y,
                            )
                        time.sleep(0.35)
                        self._revision += 1
                    else:
                        matched_btn = None
                        for btn in dinfo["button_elements"]:
                            b_norm = _normalize_text(btn.name)
                            if b_norm == target_norm or b_norm == chosen_norm:
                                matched_btn = btn
                                break
                        if matched_btn is None:
                            matched_btn = self._find_best_element(
                                target_label,
                                elements=dinfo["button_elements"] or dinfo["elements"],
                                min_score=0.60,
                            )

                        if matched_btn is None:
                            obs_dict, cap_res = self.observe()
                            return (
                                {
                                    "status": "not_applied",
                                    "action": "answer",
                                    "decision": resolved.to_audit_dict(),
                                    "writes_locked": self.decision_gate.is_locked,
                                    "revision": self._revision,
                                    "message": (
                                        f"Decision {resolved.decision_id!r} resolved as {resolved.chosen!r}, "
                                        f"but button {target_label!r} could not be located in modal "
                                        f"'{dlg_win.title}'."
                                    ),
                                    "observation": obs_dict,
                                },
                                cap_res,
                            )

                        self._exec_click(
                            dlg_win,
                            matched_btn.screen_rect.center_x,
                            matched_btn.screen_rect.center_y,
                        )
                        time.sleep(0.35)
                        self._revision += 1

                    # Wait for any follow-up progress bar and gate any follow-up modal
                    follow_dlg = self._check_post_action_dialog(
                        wait_progress_sec=25.0, initial_poll_sec=0.20
                    )
                    waiting = bool(self._plan_rest)  # a plan goes on by itself; no need for a picture of the window
                    obs_dict, cap_res = ({}, None) if waiting else self.observe()

                    if follow_dlg is not None and follow_dlg.get("decision_prompt"):
                        prompt = dict(cast(dict[str, Any], follow_dlg["decision_prompt"]))
                        prompt["previous_decision"] = resolved.to_audit_dict()
                        prompt["modal_button_clicked"] = matched_btn.to_compact_dict()
                        prompt["observation"] = obs_dict
                        return prompt, cap_res

                    return (
                        {
                            "status": "applied",
                            "action": "answer",
                            "decision": resolved.to_audit_dict(),
                            "modal_button_clicked": matched_btn.to_compact_dict(),
                            "writes_locked": self.decision_gate.is_locked,
                            "changed": [
                                {
                                    "modal": dlg_win.title,
                                    "clicked_button": matched_btn.name,
                                }
                            ],
                            "unrequested": [],
                            "new_conflicts": [],
                            "dialog": follow_dlg,
                            "revert_hint": "",
                            "revision": self._revision,
                            **({"next": "Now call configure(plan='continue')."} if waiting else {"observation": obs_dict}),
                        },
                        cap_res,
                    )

            return (
                {
                    "status": "applied",
                    "action": "answer",
                    "decision": resolved.to_audit_dict(),
                    "writes_locked": self.decision_gate.is_locked,
                    "revision": self._revision,
                },
                None,
            )

    def _is_practice_choice(self, pending: Any) -> bool:
        """In practice mode the AI answers for itself; the log must not say the user did."""
        path = (self._plan_rest and self._plan_rest[1]) or self._active_ioc_path
        return self.decision_gate.practice and in_practice_folder(path) and not must_ask_user(f"{pending.subject} | {pending.evidence}")

    # ------------------------------------------------------------------
    # TOOL 11: configure(...) — Turbo Batched On-Screen Hardware Configuration
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_kv_semicolon(raw: str) -> list[tuple[str, str]]:
        """Parse ``'Key1=Val1; Key2=Val2'`` into ordered ``(key, value)`` pairs."""
        pairs: list[tuple[str, str]] = []
        for seg in (raw or "").split(";"):
            s = seg.strip()
            if not s:
                continue
            if "=" in s:
                k, v = s.split("=", 1)
                k, v = k.strip(), v.strip()
                if k:
                    pairs.append((k, v))
            else:
                pairs.append((s, "true"))
        return pairs

    @classmethod
    def _as_plan(
        cls, plan: str, peripheral: str, context: str, mode: str, params: str, nvic: str, pin: str, hclk_mhz: str
    ) -> str:
        """The single settings of configure() as plan lines."""
        lines = [plan.strip()] if (plan or "").strip() else []
        settings = [
            *([("context", context.strip())] if (context or "").strip() else []),
            *cls._parse_kv_semicolon(mode),
            *cls._parse_kv_semicolon(params),
        ]
        if settings and not (peripheral or "").strip():
            raise ValueError("context, mode and params need a peripheral.")
        for spec in (x.strip() for x in (pin or "").split(";") if x.strip()):
            name, func, ctx, label = (*(x.strip() for x in spec.split(":", 3)), "", "", "")[:4]
            lines.append(f"pin {name}={func}" + (f"; context={ctx}" if ctx else "") + (f"; label={label}" if label else ""))
        if (peripheral or "").strip():
            lines.append(f"{peripheral.strip()}: " + "; ".join(f"{k}={v}" for k, v in settings))
        lines += [f"irq {k}={v}" for k, v in cls._parse_kv_semicolon(nvic)]
        if (hclk_mhz or "").strip():
            lines.append(f"clock hclk={hclk_mhz.strip()}")
        if not lines:
            raise ValueError("configure needs a plan, or at least one of: peripheral, nvic, pin, hclk_mhz.")
        return "\n".join(lines)

    def configure(
        self,
        peripheral: str = "",
        context: str = "",
        mode: str = "",
        params: str = "",
        nvic: str = "",
        pin: str = "",
        hclk_mhz: str = "",
        observe_after: bool = False,
        plan: str = "",
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        """Run a plan (a whole job as text) on screen; the single settings become plan lines too."""
        text = self._as_plan(plan, peripheral, context, mode, params, nvic, pin, hclk_mhz)
        with self._lock:
            t0 = time.perf_counter()
            windows = self._require_cubemx_windows()
            self.decision_gate.reconcile_direct_dialog_close(self._get_open_dialogs(windows))
            if self.decision_gate.is_locked:
                return self._pending_decision_payload(), None
            self._ensure_ioc_backup(windows)

            runner = PlanRunner(self)
            finished, out = True, {}
            try:
                finished = runner.run(text)
            except NeedsDecision as exc:
                out = dict(exc.payload)
                out["next"] = f"{out.get('next', '')} Then call configure(plan='continue'): finished steps are kept.".strip()
            except PlanError as exc:
                raise ValueError(str(exc)) from exc
            self._revision += 1

            bad = [x for x in runner.receipts if x["status"] == "not_applied"]
            self._plan_failures = (self._plan_failures + [f"{x['step']}: {x['message']}" for x in bad])[-60:]
            if not out:
                out["status"] = "not_applied" if bad else "applied"
                if runner.busy:
                    out["next"] = "The user is using the mouse or keyboard, so nothing more was clicked. Tell them, then call configure(plan='continue') to go on."
                elif not finished and self._plan_rest:
                    out["next"] = "Not finished yet: call configure(plan='continue') now for: " + (" | ".join(x["line"] for x in self._plan_rest[0]) or "a second try of the failed lines")
                elif bad:
                    out["next"] = "Everything else is done. Correct the lines under not_done and send only those, then the save line again."
                elif any(x["status"] == "differs" for x in runner.receipts):
                    out["next"] = "The saved file differs from a line you sent in an earlier call (see 'differs'). Send that line again unless you changed it on purpose since."
            out["steps"] = [f"{x['status']}: {x['step']}" for x in runner.receipts]
            if bad:
                out["not_done"] = [{"step": x["step"], "why": x["message"]} for x in bad]
            if any(x["step"].startswith("save ") and x["status"] == "applied" for x in runner.receipts):
                self._plan_seen = [*self._plan_seen, *runner.steps]
                out["saved_file"] = self._active_ioc_path
                out["saved_file_says"] = ioc_lines(parse_ioc_file(Path(self._active_ioc_path)), self._plan_seen)
                out["note"] = (
                    "saved_file_says is read from the disk. A setting that is applied or already_set above but missing here "
                    "equals ST's default, which CubeMX never writes; it is in force."
                )
                self._plan_seen = []
            else:
                self._plan_seen = [*self._plan_seen, *runner.steps]
            if runner.built:
                out["build"] = {k: v for k, v in runner.built.items() if k != "found"} | {"found": runner.built["found"][:12]}
            elif out.get("status") == "applied" and "next" not in out and any(s["kind"] == "save" for s in runner.steps):
                out["next"] = "Not compiled yet, so errors and warnings are unknown. Unless the user does not want code: configure(plan='build') generates and compiles it."
            if runner.learned:
                out["learned"] = runner.learned  # used by itself from the next plan on
            out["project"] = runner.win.title
            out["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0)
            out["revision"] = self._revision
            capture = None
            if observe_after:
                out["observation"], capture = self.observe()
            return out, capture

__all__ = ["CubeMXController"]
