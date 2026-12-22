"""64-bit Java Access Bridge (JAB) client with dedicated Win32 STA message pump.

Provides thread-safe, zero-leak inspection and semantic control of Java Swing
windows (such as STM32CubeMX) via ``windowsaccessbridge-64.dll``.

All JAB ctypes structures use natural MSVC x64 alignment (no ``_pack_``) verified
against the bundled JRE ``AccessBridgePackages.h`` and ``AccessBridgeCalls.h``
headers. Every ``AccessibleContext`` handle obtained from the JVM is released
via ``releaseJavaObject`` within ``try...finally`` blocks inside the same
synchronous JAB STA task; callers receive only plain Python dataclasses and
index paths (``jab_path``).
"""

from __future__ import annotations

import ctypes
import logging
import os
import queue
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeVar

from .models import ComboSnapshot, Rect, TableSnapshot, UIElement

logger = logging.getLogger(__name__)

T = TypeVar("T")

# ---------------------------------------------------------------------------
# JAB ABI constants (AccessBridgePackages.h)
# ---------------------------------------------------------------------------

MAX_STRING_SIZE = 1024
SHORT_STRING_SIZE = 256
MAX_ACTION_INFO = 256
MAX_ACTIONS_TO_DO = 32
MAX_VISIBLE_CHILDREN = 256

# Cap extracted text length for UIElement.value so payloads stay compact.
MAX_TEXT_VALUE_CHARS = 256

# Optional AccessibleContext interface bitflags (AccessibleContextInfo.accessibleInterfaces)
C_ACCESSIBLE_VALUE_INTERFACE = 1
C_ACCESSIBLE_ACTION_INTERFACE = 2
C_ACCESSIBLE_COMPONENT_INTERFACE = 4
C_ACCESSIBLE_SELECTION_INTERFACE = 8
C_ACCESSIBLE_TABLE_INTERFACE = 16
C_ACCESSIBLE_TEXT_INTERFACE = 32
C_ACCESSIBLE_HYPERTEXT_INTERFACE = 64

# Fundamental 64-bit JAB primitive aliases (MSVC x64)
JOBJECT64 = ctypes.c_int64
AccessibleContext = JOBJECT64
AccessibleTable = JOBJECT64
VMID = ctypes.c_long  # C `long` is 4 bytes on Windows x64
JBOOLEAN = ctypes.c_ubyte  # JNI `typedef unsigned char jboolean` (jni.h)

# ---------------------------------------------------------------------------
# JAB ctypes structures — NATURAL MSVC x64 alignment (DO NOT set _pack_ = 1)
# ---------------------------------------------------------------------------


class AccessBridgeVersionInfo(ctypes.Structure):
    """Version strings reported by ``getVersionInfo`` (2048 bytes)."""

    _fields_ = [
        ("VMversion", ctypes.c_wchar * SHORT_STRING_SIZE),
        ("bridgeJavaClassVersion", ctypes.c_wchar * SHORT_STRING_SIZE),
        ("bridgeJavaDLLVersion", ctypes.c_wchar * SHORT_STRING_SIZE),
        ("bridgeWinDLLVersion", ctypes.c_wchar * SHORT_STRING_SIZE),
    ]


class AccessibleContextInfo(ctypes.Structure):
    """Metadata for a single Swing ``AccessibleContext`` (6188 bytes)."""

    _fields_ = [
        ("name", ctypes.c_wchar * MAX_STRING_SIZE),
        ("description", ctypes.c_wchar * MAX_STRING_SIZE),
        ("role", ctypes.c_wchar * SHORT_STRING_SIZE),
        ("role_en_US", ctypes.c_wchar * SHORT_STRING_SIZE),
        ("states", ctypes.c_wchar * SHORT_STRING_SIZE),
        ("states_en_US", ctypes.c_wchar * SHORT_STRING_SIZE),
        ("indexInParent", ctypes.c_int32),
        ("childrenCount", ctypes.c_int32),
        ("x", ctypes.c_int32),
        ("y", ctypes.c_int32),
        ("width", ctypes.c_int32),
        ("height", ctypes.c_int32),
        ("accessibleComponent", wintypes.BOOL),
        ("accessibleAction", wintypes.BOOL),
        ("accessibleSelection", wintypes.BOOL),
        ("accessibleText", wintypes.BOOL),
        ("accessibleInterfaces", wintypes.BOOL),
    ]


class AccessibleTextInfo(ctypes.Structure):
    """Summary info from ``getAccessibleTextInfo`` (12 bytes)."""

    _fields_ = [
        ("charCount", ctypes.c_int32),
        ("caretIndex", ctypes.c_int32),
        ("indexAtPoint", ctypes.c_int32),
    ]


class AccessibleActionInfo(ctypes.Structure):
    """Single action descriptor (512 bytes)."""

    _fields_ = [
        ("name", ctypes.c_wchar * SHORT_STRING_SIZE),
    ]


class AccessibleActions(ctypes.Structure):
    """Action list returned by ``getAccessibleActions`` (131076 bytes)."""

    _fields_ = [
        ("actionsCount", ctypes.c_int32),
        ("actionInfo", AccessibleActionInfo * MAX_ACTION_INFO),
    ]


class AccessibleActionsToDo(ctypes.Structure):
    """Action list passed to ``doAccessibleActions`` (16388 bytes)."""

    _fields_ = [
        ("actionsCount", ctypes.c_int32),
        ("actions", AccessibleActionInfo * MAX_ACTIONS_TO_DO),
    ]


class VisibleChildrenInfo(ctypes.Structure):
    """Visible child handles from ``getVisibleChildren`` (2056 bytes with 4B natural pad)."""

    _fields_ = [
        ("returnedChildrenCount", ctypes.c_int32),
        ("children", AccessibleContext * MAX_VISIBLE_CHILDREN),
    ]


class AccessibleTableInfo(ctypes.Structure):
    """Table metadata from ``getAccessibleTableInfo`` and header queries (40 bytes)."""

    _fields_ = [
        ("caption", AccessibleContext),
        ("summary", AccessibleContext),
        ("rowCount", ctypes.c_int32),
        ("columnCount", ctypes.c_int32),
        ("accessibleContext", AccessibleContext),
        ("accessibleTable", AccessibleTable),
    ]


class AccessibleTableCellInfo(ctypes.Structure):
    """Table cell metadata from ``getAccessibleTableCellInfo`` (32 bytes with 3B natural tail pad).

    ``AccessBridgePackages.h`` declares ``jboolean isSelected`` where ``jni.h`` defines
    ``typedef unsigned char jboolean``. Under natural MSVC x64 alignment the field sits at
    offset 28 with 3 bytes of tail padding for 8-byte struct alignment (32 bytes total).
    """

    _fields_ = [
        ("accessibleContext", AccessibleContext),
        ("index", ctypes.c_int32),
        ("row", ctypes.c_int32),
        ("column", ctypes.c_int32),
        ("rowExtent", ctypes.c_int32),
        ("columnExtent", ctypes.c_int32),
        ("isSelected", JBOOLEAN),
    ]


EXPECTED_ABI_STRUCT_SIZES: dict[str, int] = {
    "AccessBridgeVersionInfo": 2048,
    "AccessibleContextInfo": 6188,
    "AccessibleTextInfo": 12,
    "AccessibleActionInfo": 512,
    "AccessibleActions": 131076,
    "AccessibleActionsToDo": 16388,
    "VisibleChildrenInfo": 2056,
    "AccessibleTableInfo": 40,
    "AccessibleTableCellInfo": 32,
}


def verify_abi_struct_sizes() -> dict[str, int]:
    """Return actual ctypes byte sizes and verify exact 64-bit JAB ABI match."""
    actual: dict[str, int] = {
        "AccessBridgeVersionInfo": ctypes.sizeof(AccessBridgeVersionInfo),
        "AccessibleContextInfo": ctypes.sizeof(AccessibleContextInfo),
        "AccessibleTextInfo": ctypes.sizeof(AccessibleTextInfo),
        "AccessibleActionInfo": ctypes.sizeof(AccessibleActionInfo),
        "AccessibleActions": ctypes.sizeof(AccessibleActions),
        "AccessibleActionsToDo": ctypes.sizeof(AccessibleActionsToDo),
        "VisibleChildrenInfo": ctypes.sizeof(VisibleChildrenInfo),
        "AccessibleTableInfo": ctypes.sizeof(AccessibleTableInfo),
        "AccessibleTableCellInfo": ctypes.sizeof(AccessibleTableCellInfo),
    }
    mismatches = [
        f"{name}: got {actual[name]}, expected {expected}"
        for name, expected in EXPECTED_ABI_STRUCT_SIZES.items()
        if actual[name] != expected
    ]
    if mismatches:
        raise RuntimeError(f"JAB ABI struct size mismatch: {', '.join(mismatches)}")
    return actual


# ---------------------------------------------------------------------------
# Win32 message-pump helpers (x64-safe prototypes)
# ---------------------------------------------------------------------------

_PM_REMOVE = 0x0001
_QS_ALLINPUT = 0x04FF
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_WAIT_FAILED = 0xFFFFFFFF

if sys.platform == "win32":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)

    _kernel32.CreateEventW.argtypes = [
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    _kernel32.CreateEventW.restype = wintypes.HANDLE

    _kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    _kernel32.SetEvent.restype = wintypes.BOOL

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _user32.MsgWaitForMultipleObjects.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.BOOL,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    _user32.MsgWaitForMultipleObjects.restype = wintypes.DWORD

    _user32.PeekMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
        wintypes.UINT,
    ]
    _user32.PeekMessageW.restype = wintypes.BOOL

    _user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.TranslateMessage.restype = wintypes.BOOL

    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    _user32.DispatchMessageW.restype = wintypes.LPARAM
else:  # pragma: no cover - non-Windows import guard
    _kernel32 = None  # type: ignore[assignment]
    _user32 = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Role classification constants for tree pruning and extraction
# ---------------------------------------------------------------------------

# Window-level wrappers: always descend, never emit as clickable UI controls.
_TOP_LEVEL_WINDOW_ROLES = frozenset({"frame", "dialog", "window", "glass pane"})

# Boring layout containers: pruned unless they carry a meaningful name, actions, or value.
_BORING_LAYOUT_ROLES = frozenset(
    {
        "panel",
        "root pane",
        "layered pane",
        "viewport",
        "scroll pane",
        "filler",
        "split pane",
        "separator",
        "menu bar",
        "tool bar",
        "page tab list",
    }
)

# Containers we may still descend into even if the container lacks `showing` itself.
_STRUCTURAL_CONTAINER_ROLES = (
    _TOP_LEVEL_WINDOW_ROLES
    | _BORING_LAYOUT_ROLES
    | frozenset({"desktop pane", "internal frame", "option pane", "page tab", "group box"})
)

# Roles whose AccessibleText is valuable to extract into UIElement.value.
_TEXT_VALUE_ROLES = frozenset(
    {
        "text",
        "editbar",
        "combo box",
        "spin box",
        "label",
        "table cell",
        "list item",
        "tree item",
        "paragraph",
    }
)

# Roles whose AccessibleValue numeric/string value is meaningful (skip buttons returning "0"/"1").
_NUMERIC_VALUE_ROLES = frozenset(
    {
        "spin box",
        "slider",
        "progress bar",
        "combo box",
        "text",
        "scroll bar",
        "table cell",
    }
)

# Roles whose unchecked state is semantically meaningful ("false" rather than "unknown").
_CHECKABLE_ROLES = frozenset(
    {
        "check box",
        "radio button",
        "check box menu item",
        "radio button menu item",
    }
)

# Container roles to descend into when reading closed/open combo box popup options.
_COMBO_DESCENT_ROLES = frozenset(
    {
        "combo box",
        "popup menu",
        "scroll pane",
        "viewport",
        "panel",
        "layered pane",
        "root pane",
        "window",
        "dialog",
        "filler",
        "split pane",
    }
)

# Roles for which empty unnamed nodes are still worth emitting if interactive.
_KEEP_WHEN_UNNAMED_ROLES = frozenset(
    {
        "text",
        "password text",
        "combo box",
        "spin box",
        "slider",
        "check box",
        "radio button",
        "toggle button",
        "push button",
        "tree",
        "table",
        "list",
    }
)

# Roles that support fast getVisibleChildren optimization when very large.
_VISIBLE_CHILDREN_ROLES = frozenset({"table", "list", "tree", "tree item"})

# Preferred fallback action names when caller passes default action_name="click".
_DEFAULT_CLICK_FALLBACK_ORDER = (
    "click",
    "press",
    "togglepopup",
    "toggleexpand",
    "activate",
    "select",
)

# Default task timeouts (seconds)
_QUICK_CALL_TIMEOUT_S = 6.0
_WALK_TREE_TIMEOUT_S = 12.0
_WALK_SOFT_BUDGET_S = 3.5
_LARGE_CONTAINER_THRESHOLD = 64
_MAX_CHILDREN_PER_CONTAINER = 96
_MAX_DIRECT_CHILDREN_PER_CONTAINER = 200
_WALK_TABLE_MAX_ROWS = 24
_MAX_TABLE_COLS = 32
_COMBO_SEARCH_MAX_NODES = 64
_COMBO_SEARCH_MAX_DEPTH = 8


# ---------------------------------------------------------------------------
# Internal task & walk queue structures
# ---------------------------------------------------------------------------


@dataclass
class _STTask:
    """Synchronous request dispatched to the dedicated JAB STA thread."""

    fn: Callable[[], Any]
    done: threading.Event
    cancelled: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: BaseException | None = None


@dataclass
class _WalkNode:
    """Pending node inside the BFS tree walk (owns ``ac`` until popped)."""

    ac: int
    depth: int
    path: list[int]
    needs_index_from_info: bool = False
    allow_descend: bool = True


@dataclass
class _RawTableCell:
    """Intermediate JAB table cell record gathered before pure-Python geometry derivation."""

    row: int
    col: int
    index: int
    row_extent: int
    col_extent: int
    name: str
    description: str
    value: str
    role: str
    states: list[str]
    actions: list[str]
    checked_state: Literal["true", "false", "unknown"]
    raw_rect: Rect
    raw_rect_valid: bool


# ---------------------------------------------------------------------------
# JABBridge
# ---------------------------------------------------------------------------


class JABBridge:
    """Thread-safe 64-bit Java Access Bridge client backed by a Win32 STA thread."""

    def __init__(self) -> None:
        self._lifecycle_lock = threading.Lock()
        self._dll: ctypes.CDLL | None = None
        self._dll_path: str = ""
        self._last_error: str = ""
        self._ready: bool = False
        self._stop_requested: bool = False
        self._thread: threading.Thread | None = None
        self._thread_ident: int | None = None
        self._wake_event: int | None = None
        self._task_queue: queue.SimpleQueue[_STTask] = queue.SimpleQueue()
        self._bound_dll_id: int = 0
        self._has_is_same_object: bool = False
        self._has_selection_api: bool = False
        self._has_table_api: bool = False
        self._has_table_col_header: bool = False
        self._has_table_row_header: bool = False
        self._has_table_row_desc: bool = False
        self._has_table_col_desc: bool = False
        self._has_table_row_col_api: bool = False
        self._has_table_index_api: bool = False

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def is_ready(self) -> bool:
        """Whether the JAB DLL is loaded and the STA message-pump thread is alive."""
        thread = self._thread
        return bool(self._ready and thread is not None and thread.is_alive())

    @property
    def dll_path(self) -> str:
        """Filesystem path of the loaded ``windowsaccessbridge-64.dll``."""
        return self._dll_path

    @property
    def last_error(self) -> str:
        """Most recent initialization or runtime error message, if any."""
        return self._last_error

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self, dll_path: str) -> bool:
        """Load ``windowsaccessbridge-64.dll`` and start the STA message-pump thread."""
        with self._lifecycle_lock:
            if sys.platform != "win32":
                self._last_error = "Java Access Bridge is only supported on Windows."
                return False

            try:
                verify_abi_struct_sizes()
            except RuntimeError as exc:
                self._last_error = str(exc)
                return False

            cleaned_path = (dll_path or "").strip()
            if not cleaned_path:
                self._last_error = "JAB DLL path is empty."
                return False

            dll_file = Path(cleaned_path)
            if not dll_file.is_file():
                self._last_error = f"JAB DLL not found: {cleaned_path}"
                return False

            resolved_path = str(dll_file.resolve())
            if self.is_ready and self._dll_path == resolved_path:
                return True
            if self._thread is not None and self._thread.is_alive():
                self._stop_locked()

            self._last_error = ""
            self._ready = False
            self._stop_requested = False
            self._task_queue = queue.SimpleQueue()

            wake_event = _kernel32.CreateEventW(None, False, False, None)
            if not wake_event:
                err = ctypes.get_last_error()
                self._last_error = f"CreateEventW failed (WinError {err})."
                return False
            self._wake_event = int(wake_event)

            started_event = threading.Event()
            startup_error: list[str] = []

            thread = threading.Thread(
                target=self._sta_loop,
                args=(resolved_path, started_event, startup_error),
                name="JABBridge-STA",
                daemon=True,
            )
            self._thread = thread
            thread.start()

            if not started_event.wait(timeout=10.0):
                self._last_error = "Timed out waiting for JAB STA thread initialization."
                self._stop_locked()
                return False

            if startup_error or not self._ready:
                self._last_error = startup_error[0] if startup_error else "JAB STA initialization failed."
                self._stop_locked()
                return False

            self._dll_path = resolved_path
            return True

    def stop(self) -> None:
        """Stop the STA message-pump thread cleanly and release Win32 resources."""
        with self._lifecycle_lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        """Internal stop implementation (caller holds ``_lifecycle_lock``)."""
        self._ready = False
        self._stop_requested = True

        wake_event = self._wake_event
        if wake_event and sys.platform == "win32":
            _kernel32.SetEvent(wintypes.HANDLE(wake_event))

        thread = self._thread
        if thread is not None and thread.is_alive():
            if threading.get_ident() != thread.ident:
                thread.join(timeout=5.0)
                if thread.is_alive():
                    logger.warning("JABBridge STA thread did not exit within 5s timeout.")

        self._drain_pending_tasks_with_error(RuntimeError("JABBridge stopped."))

        if wake_event and sys.platform == "win32":
            _kernel32.CloseHandle(wintypes.HANDLE(wake_event))
        self._wake_event = None
        self._thread = None
        self._thread_ident = None
        self._dll = None
        self._bound_dll_id = 0

    def _drain_pending_tasks_with_error(self, exc: BaseException) -> None:
        while True:
            try:
                task = self._task_queue.get_nowait()
            except queue.Empty:
                break
            task.cancelled.set()
            task.error = exc
            task.done.set()

    # ------------------------------------------------------------------
    # STA Thread & Message Pump
    # ------------------------------------------------------------------

    def _sta_loop(
        self,
        dll_path: str,
        started_event: threading.Event,
        startup_error: list[str],
    ) -> None:
        self._thread_ident = threading.get_ident()
        try:
            dll = self._load_and_bind_dll(dll_path)
            self._dll = dll
            dll.Windows_run()

            # Pump initial Win32 messages so running JVMs complete handshake
            # (WindowsATCreated -> JavaVMPresentNotification / MemoryMappedFileCreated).
            self._pump_for_duration(0.12)

            self._ready = True
            started_event.set()
        except Exception as exc:
            startup_error.append(f"Failed to initialize JAB DLL '{dll_path}': {exc}")
            self._ready = False
            started_event.set()
            return

        wake_event = self._wake_event
        if not wake_event:
            self._ready = False
            return

        handles = (wintypes.HANDLE * 1)(wintypes.HANDLE(wake_event))

        try:
            while not self._stop_requested:
                self._pump_messages()
                self._process_queued_tasks()
                self._pump_messages()

                if self._stop_requested:
                    break

                wait_res = _user32.MsgWaitForMultipleObjects(
                    1,
                    handles,
                    False,
                    50,
                    _QS_ALLINPUT,
                )
                if wait_res == _WAIT_FAILED:
                    err = ctypes.get_last_error()
                    logger.debug("MsgWaitForMultipleObjects failed (WinError %d)", err)
                    time.sleep(0.01)
                elif wait_res in (_WAIT_OBJECT_0, _WAIT_OBJECT_0 + 1, _WAIT_TIMEOUT):
                    continue
        finally:
            self._pump_messages()
            self._ready = False
            self._drain_pending_tasks_with_error(RuntimeError("JABBridge STA thread exited."))

    def _load_and_bind_dll(self, dll_path: str) -> ctypes.CDLL:
        """Load ``windowsaccessbridge-64.dll`` and bind all x64 prototypes."""
        dll_dir = str(Path(dll_path).parent)
        dir_cookie = None
        if hasattr(os, "add_dll_directory") and Path(dll_dir).is_dir():
            try:
                dir_cookie = os.add_dll_directory(dll_dir)
            except OSError:
                dir_cookie = None
        try:
            dll = ctypes.CDLL(dll_path)
        finally:
            if dir_cookie is not None:
                dir_cookie.close()

        self._bind_dll_exports(dll)
        return dll

    def _bind_dll_exports(self, dll: Any) -> None:
        """Bind x64 ctypes prototypes on ``dll`` and cache optional export availability."""
        # Core required exports (lowerCamelCase except Windows_run)
        dll.Windows_run.argtypes = []
        dll.Windows_run.restype = None

        dll.isJavaWindow.argtypes = [wintypes.HWND]
        dll.isJavaWindow.restype = wintypes.BOOL

        dll.getAccessibleContextFromHWND.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(VMID),
            ctypes.POINTER(AccessibleContext),
        ]
        dll.getAccessibleContextFromHWND.restype = wintypes.BOOL

        dll.getAccessibleContextInfo.argtypes = [
            VMID,
            AccessibleContext,
            ctypes.POINTER(AccessibleContextInfo),
        ]
        dll.getAccessibleContextInfo.restype = wintypes.BOOL

        dll.getAccessibleChildFromContext.argtypes = [
            VMID,
            AccessibleContext,
            ctypes.c_int32,
        ]
        dll.getAccessibleChildFromContext.restype = AccessibleContext

        dll.getAccessibleParentFromContext.argtypes = [
            VMID,
            AccessibleContext,
        ]
        dll.getAccessibleParentFromContext.restype = AccessibleContext

        dll.getAccessibleContextAt.argtypes = [
            VMID,
            AccessibleContext,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(AccessibleContext),
        ]
        dll.getAccessibleContextAt.restype = wintypes.BOOL

        dll.getAccessibleContextWithFocus.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(VMID),
            ctypes.POINTER(AccessibleContext),
        ]
        dll.getAccessibleContextWithFocus.restype = wintypes.BOOL

        dll.getAccessibleActions.argtypes = [
            VMID,
            AccessibleContext,
            ctypes.POINTER(AccessibleActions),
        ]
        dll.getAccessibleActions.restype = wintypes.BOOL

        dll.doAccessibleActions.argtypes = [
            VMID,
            AccessibleContext,
            ctypes.POINTER(AccessibleActionsToDo),
            ctypes.POINTER(ctypes.c_int32),
        ]
        dll.doAccessibleActions.restype = wintypes.BOOL

        dll.getVisibleChildrenCount.argtypes = [VMID, AccessibleContext]
        dll.getVisibleChildrenCount.restype = ctypes.c_int32

        dll.getVisibleChildren.argtypes = [
            VMID,
            AccessibleContext,
            ctypes.c_int32,
            ctypes.POINTER(VisibleChildrenInfo),
        ]
        dll.getVisibleChildren.restype = wintypes.BOOL

        dll.getVersionInfo.argtypes = [
            VMID,
            ctypes.POINTER(AccessBridgeVersionInfo),
        ]
        dll.getVersionInfo.restype = wintypes.BOOL

        dll.setTextContents.argtypes = [
            VMID,
            AccessibleContext,
            ctypes.c_wchar_p,
        ]
        dll.setTextContents.restype = wintypes.BOOL

        dll.requestFocus.argtypes = [VMID, AccessibleContext]
        dll.requestFocus.restype = wintypes.BOOL

        dll.releaseJavaObject.argtypes = [VMID, JOBJECT64]
        dll.releaseJavaObject.restype = None

        dll.getAccessibleTextInfo.argtypes = [
            VMID,
            AccessibleContext,
            ctypes.POINTER(AccessibleTextInfo),
            ctypes.c_int32,
            ctypes.c_int32,
        ]
        dll.getAccessibleTextInfo.restype = wintypes.BOOL

        dll.getAccessibleTextRange.argtypes = [
            VMID,
            AccessibleContext,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_wchar),
            ctypes.c_short,
        ]
        dll.getAccessibleTextRange.restype = wintypes.BOOL

        dll.getCurrentAccessibleValueFromContext.argtypes = [
            VMID,
            AccessibleContext,
            ctypes.POINTER(ctypes.c_wchar),
            ctypes.c_short,
        ]
        dll.getCurrentAccessibleValueFromContext.restype = wintypes.BOOL

        # Optional helpers
        self._has_is_same_object = hasattr(dll, "isSameObject")
        if self._has_is_same_object:
            dll.isSameObject.argtypes = [VMID, JOBJECT64, JOBJECT64]
            dll.isSameObject.restype = wintypes.BOOL

        self._has_selection_api = hasattr(
            dll, "getAccessibleSelectionCountFromContext"
        ) and hasattr(dll, "getAccessibleSelectionFromContext")
        if self._has_selection_api:
            dll.getAccessibleSelectionCountFromContext.argtypes = [
                VMID,
                AccessibleContext,
            ]
            dll.getAccessibleSelectionCountFromContext.restype = ctypes.c_int32
            dll.getAccessibleSelectionFromContext.argtypes = [
                VMID,
                AccessibleContext,
                ctypes.c_int32,
            ]
            dll.getAccessibleSelectionFromContext.restype = JOBJECT64

        # Optional AccessibleTable API exports (lowerCamelCase on windowsaccessbridge-64.dll)
        self._has_table_api = hasattr(dll, "getAccessibleTableInfo") and hasattr(
            dll, "getAccessibleTableCellInfo"
        )
        if self._has_table_api:
            dll.getAccessibleTableInfo.argtypes = [
                VMID,
                AccessibleContext,
                ctypes.POINTER(AccessibleTableInfo),
            ]
            dll.getAccessibleTableInfo.restype = wintypes.BOOL
            dll.getAccessibleTableCellInfo.argtypes = [
                VMID,
                AccessibleTable,
                ctypes.c_int32,
                ctypes.c_int32,
                ctypes.POINTER(AccessibleTableCellInfo),
            ]
            dll.getAccessibleTableCellInfo.restype = wintypes.BOOL

        self._has_table_col_header = hasattr(dll, "getAccessibleTableColumnHeader")
        if self._has_table_col_header:
            dll.getAccessibleTableColumnHeader.argtypes = [
                VMID,
                AccessibleContext,
                ctypes.POINTER(AccessibleTableInfo),
            ]
            dll.getAccessibleTableColumnHeader.restype = wintypes.BOOL

        self._has_table_row_header = hasattr(dll, "getAccessibleTableRowHeader")
        if self._has_table_row_header:
            dll.getAccessibleTableRowHeader.argtypes = [
                VMID,
                AccessibleContext,
                ctypes.POINTER(AccessibleTableInfo),
            ]
            dll.getAccessibleTableRowHeader.restype = wintypes.BOOL

        self._has_table_row_desc = hasattr(dll, "getAccessibleTableRowDescription")
        if self._has_table_row_desc:
            dll.getAccessibleTableRowDescription.argtypes = [
                VMID,
                AccessibleContext,
                ctypes.c_int32,
            ]
            dll.getAccessibleTableRowDescription.restype = AccessibleContext

        self._has_table_col_desc = hasattr(dll, "getAccessibleTableColumnDescription")
        if self._has_table_col_desc:
            dll.getAccessibleTableColumnDescription.argtypes = [
                VMID,
                AccessibleContext,
                ctypes.c_int32,
            ]
            dll.getAccessibleTableColumnDescription.restype = AccessibleContext

        self._has_table_row_col_api = hasattr(dll, "getAccessibleTableRow") and hasattr(
            dll, "getAccessibleTableColumn"
        )
        if self._has_table_row_col_api:
            dll.getAccessibleTableRow.argtypes = [VMID, AccessibleTable, ctypes.c_int32]
            dll.getAccessibleTableRow.restype = ctypes.c_int32
            dll.getAccessibleTableColumn.argtypes = [VMID, AccessibleTable, ctypes.c_int32]
            dll.getAccessibleTableColumn.restype = ctypes.c_int32

        self._has_table_index_api = hasattr(dll, "getAccessibleTableIndex")
        if self._has_table_index_api:
            dll.getAccessibleTableIndex.argtypes = [
                VMID,
                AccessibleTable,
                ctypes.c_int32,
                ctypes.c_int32,
            ]
            dll.getAccessibleTableIndex.restype = ctypes.c_int32

        self._bound_dll_id = id(dll)

    def _refresh_optional_caps(self, dll: Any) -> None:
        """Ensure optional DLL export flags stay in sync if a test swaps ``_dll`` directly."""
        if id(dll) == self._bound_dll_id:
            return
        self._has_is_same_object = hasattr(dll, "isSameObject")
        self._has_selection_api = hasattr(
            dll, "getAccessibleSelectionCountFromContext"
        ) and hasattr(dll, "getAccessibleSelectionFromContext")
        self._has_table_api = hasattr(dll, "getAccessibleTableInfo") and hasattr(
            dll, "getAccessibleTableCellInfo"
        )
        self._has_table_col_header = hasattr(dll, "getAccessibleTableColumnHeader")
        self._has_table_row_header = hasattr(dll, "getAccessibleTableRowHeader")
        self._has_table_row_desc = hasattr(dll, "getAccessibleTableRowDescription")
        self._has_table_col_desc = hasattr(dll, "getAccessibleTableColumnDescription")
        self._has_table_row_col_api = hasattr(dll, "getAccessibleTableRow") and hasattr(
            dll, "getAccessibleTableColumn"
        )
        self._has_table_index_api = hasattr(dll, "getAccessibleTableIndex")
        self._bound_dll_id = id(dll)

    def _pump_messages(self, max_messages: int = 256) -> int:
        """Drain pending Win32 messages on the STA thread without blocking."""
        if sys.platform != "win32":
            return 0
        msg = wintypes.MSG()
        count = 0
        while count < max_messages and _user32.PeekMessageW(
            ctypes.byref(msg), None, 0, 0, _PM_REMOVE
        ):
            _user32.TranslateMessage(ctypes.byref(msg))
            _user32.DispatchMessageW(ctypes.byref(msg))
            count += 1
        return count

    def _pump_for_duration(self, duration_s: float) -> None:
        """Pump Win32 messages during startup handshake."""
        deadline = time.monotonic() + duration_s
        handles = (
            (wintypes.HANDLE * 1)(wintypes.HANDLE(self._wake_event))
            if self._wake_event
            else None
        )
        while True:
            self._pump_messages()
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                break
            slice_ms = min(remaining_ms, 15)
            if handles is not None:
                _user32.MsgWaitForMultipleObjects(1, handles, False, slice_ms, _QS_ALLINPUT)
            else:
                time.sleep(slice_ms / 1000.0)
        self._pump_messages()

    def _process_queued_tasks(self) -> None:
        while not self._stop_requested:
            try:
                task = self._task_queue.get_nowait()
            except queue.Empty:
                break
            if task.cancelled.is_set():
                task.error = TimeoutError("JAB STA task cancelled before execution.")
                task.done.set()
                continue
            try:
                task.result = task.fn()
            except BaseException as exc:  # noqa: BLE001
                task.error = exc
            finally:
                task.done.set()
            self._pump_messages()

    def _submit(
        self,
        fn: Callable[[], T],
        timeout: float = _QUICK_CALL_TIMEOUT_S,
        cancel_event: threading.Event | None = None,
    ) -> T:
        """Execute ``fn`` synchronously on the dedicated JAB STA thread."""
        if not self.is_ready or self._dll is None:
            raise RuntimeError("JABBridge is not ready.")
        if threading.get_ident() == self._thread_ident:
            return fn()

        cancelled = cancel_event if cancel_event is not None else threading.Event()
        task = _STTask(fn=fn, done=threading.Event(), cancelled=cancelled)
        self._task_queue.put(task)

        wake_event = self._wake_event
        if wake_event and sys.platform == "win32":
            _kernel32.SetEvent(wintypes.HANDLE(wake_event))

        if not task.done.wait(timeout=timeout):
            task.cancelled.set()
            raise TimeoutError(f"JAB STA call timed out after {timeout:.1f}s.")
        if task.error is not None:
            raise task.error
        return task.result  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def is_java_window(self, hwnd: int) -> bool:
        """Return True if ``hwnd`` is a Java/Swing window recognized by JAB."""
        if not self.is_ready or hwnd <= 0:
            return False
        try:
            return self._submit(lambda: self._is_java_window_sta(hwnd))
        except Exception as exc:
            self._last_error = str(exc)
            return False

    def get_version_info(self, hwnd: int) -> dict[str, str] | None:
        """Query JVM and JAB version strings for ``hwnd``."""
        if not self.is_ready or hwnd <= 0:
            return None
        try:
            return self._submit(lambda: self._get_version_info_sta(hwnd))
        except Exception as exc:
            self._last_error = str(exc)
            return None

    def walk_tree_detailed(
        self,
        hwnd: int,
        ref_window_rect: Rect,
        *,
        max_depth: int = 28,
        max_nodes: int = 1200,
        max_elements: int = 220,
        interactive_only: bool = False,
        scope_rect: Rect | None = None,
        include_table_cells: bool = True,
    ) -> tuple[list[UIElement], bool, str]:
        """Walk the Swing accessibility tree for ``hwnd`` with honest truncation reporting.

        Returns ``(elements, truncated, truncation_reason)``.
        """
        if not self.is_ready or hwnd <= 0:
            return [], False, ""
        cancel_event = threading.Event()
        try:
            return self._submit(
                lambda: self._walk_tree_sta(
                    hwnd=hwnd,
                    ref_window_rect=ref_window_rect,
                    max_depth=max(0, max_depth),
                    max_nodes=max(1, max_nodes),
                    max_elements=max(1, max_elements),
                    interactive_only=interactive_only,
                    scope_rect=scope_rect,
                    include_table_cells=include_table_cells,
                    cancel_event=cancel_event,
                ),
                timeout=_WALK_TREE_TIMEOUT_S,
                cancel_event=cancel_event,
            )
        except TimeoutError as exc:
            self._last_error = str(exc)
            logger.debug("JAB walk_tree_detailed timed out for HWND %s: %s", hwnd, exc)
            return [], True, "timeout"
        except Exception as exc:
            self._last_error = str(exc)
            logger.debug("JAB walk_tree_detailed failed for HWND %s: %s", hwnd, exc)
            return [], False, ""

    def walk_tree(
        self,
        hwnd: int,
        ref_window_rect: Rect,
        max_depth: int = 28,
        max_nodes: int = 1200,
        max_elements: int = 220,
        interactive_only: bool = False,
    ) -> list[UIElement]:
        """Walk the Swing accessibility tree for ``hwnd`` and return visible ``UIElement``s."""
        elements, _truncated, _reason = self.walk_tree_detailed(
            hwnd=hwnd,
            ref_window_rect=ref_window_rect,
            max_depth=max_depth,
            max_nodes=max_nodes,
            max_elements=max_elements,
            interactive_only=interactive_only,
        )
        return elements

    def read_table(
        self,
        hwnd: int,
        table_path: list[int],
        ref_window_rect: Rect,
        max_rows: int = 80,
    ) -> TableSnapshot | None:
        """Read a Swing ``JTable`` at ``table_path`` using JAB table APIs with derived geometry."""
        if not self.is_ready or hwnd <= 0:
            return None
        cancel_event = threading.Event()
        try:
            return self._submit(
                lambda: self._read_table_sta(
                    hwnd=hwnd,
                    table_path=list(table_path),
                    ref_window_rect=ref_window_rect,
                    max_rows=max(0, max_rows),
                    cancel_event=cancel_event,
                ),
                timeout=_WALK_TREE_TIMEOUT_S,
                cancel_event=cancel_event,
            )
        except Exception as exc:
            self._last_error = str(exc)
            logger.debug("JAB read_table failed for HWND %s path %s: %s", hwnd, table_path, exc)
            return None

    def read_table_at(
        self,
        hwnd: int,
        screen_x: int,
        screen_y: int,
        ref_window_rect: Rect,
        max_rows: int = 80,
    ) -> TableSnapshot | None:
        """Directly locate the enclosing Swing ``JTable`` at ``(screen_x, screen_y)`` and read it.

        Uses ``getAccessibleContextAt`` + short ancestor walk (<= 8 hops), bypassing full-window
        BFS so tables remain readable even when CubeMX's EDT slows down after peripheral selection.
        """
        if not self.is_ready or hwnd <= 0:
            return None
        cancel_event = threading.Event()
        try:
            return self._submit(
                lambda: self._read_table_at_sta(
                    hwnd=hwnd,
                    screen_x=int(screen_x),
                    screen_y=int(screen_y),
                    ref_window_rect=ref_window_rect,
                    max_rows=max(0, max_rows),
                    cancel_event=cancel_event,
                ),
                timeout=_WALK_TREE_TIMEOUT_S,
                cancel_event=cancel_event,
            )
        except Exception as exc:
            self._last_error = str(exc)
            logger.debug("JAB read_table_at(%s,%s) failed: %s", screen_x, screen_y, exc)
            return None

    def read_combo_items(
        self,
        hwnd: int,
        combo_path: list[int],
        max_items: int = 120,
    ) -> ComboSnapshot | None:
        """Read all options from a closed or open Swing ``JComboBox`` at ``combo_path``."""
        if not self.is_ready or hwnd <= 0:
            return None
        cancel_event = threading.Event()
        try:
            return self._submit(
                lambda: self._read_combo_items_sta(
                    hwnd=hwnd,
                    combo_path=list(combo_path),
                    max_items=max(1, max_items),
                    cancel_event=cancel_event,
                ),
                timeout=_WALK_TREE_TIMEOUT_S,
                cancel_event=cancel_event,
            )
        except Exception as exc:
            self._last_error = str(exc)
            logger.debug(
                "JAB read_combo_items failed for HWND %s path %s: %s", hwnd, combo_path, exc
            )
            return None

    def get_focused_element(
        self,
        hwnd: int,
        ref_window_rect: Rect,
    ) -> UIElement | None:
        """Return the currently focused Swing ``UIElement`` inside ``hwnd``, if any."""
        if not self.is_ready or hwnd <= 0:
            return None
        try:
            return self._submit(lambda: self._get_focused_element_sta(hwnd, ref_window_rect))
        except Exception as exc:
            self._last_error = str(exc)
            logger.debug("JAB get_focused_element failed for HWND %s: %s", hwnd, exc)
            return None

    def get_element_at(
        self,
        hwnd: int,
        screen_x: int,
        screen_y: int,
        ref_window_rect: Rect,
    ) -> UIElement | None:
        """Return the deepest visible Swing ``UIElement`` at physical screen ``(screen_x, screen_y)``."""
        if not self.is_ready or hwnd <= 0:
            return None
        try:
            return self._submit(
                lambda: self._get_element_at_sta(hwnd, screen_x, screen_y, ref_window_rect)
            )
        except Exception as exc:
            self._last_error = str(exc)
            logger.debug("JAB get_element_at failed for HWND %s: %s", hwnd, exc)
            return None

    def do_action(
        self,
        hwnd: int,
        jab_path: list[int],
        action_name: str = "click",
        expected_name: str = "",
    ) -> tuple[bool, str]:
        """Re-resolve ``jab_path`` in ``hwnd``, verify identity, and invoke an accessible action."""
        if not self.is_ready:
            return False, "JAB bridge is not ready."
        if hwnd <= 0:
            return False, f"Invalid window handle: {hwnd}"
        cancel_event = threading.Event()
        try:
            return self._submit(
                lambda: self._do_action_sta(
                    hwnd, list(jab_path), action_name, expected_name, cancel_event
                ),
                cancel_event=cancel_event,
            )
        except Exception as exc:
            self._last_error = str(exc)
            return False, f"JAB do_action error: {exc}"

    def set_text(
        self,
        hwnd: int,
        jab_path: list[int],
        text: str,
        expected_name: str = "",
    ) -> tuple[bool, str]:
        """Re-resolve ``jab_path`` in ``hwnd``, verify identity, and call ``setTextContents``."""
        if not self.is_ready:
            return False, "JAB bridge is not ready."
        if hwnd <= 0:
            return False, f"Invalid window handle: {hwnd}"
        if len(text) >= MAX_STRING_SIZE:
            return (
                False,
                f"Text length {len(text)} exceeds JAB maximum ({MAX_STRING_SIZE - 1} chars).",
            )
        cancel_event = threading.Event()
        try:
            return self._submit(
                lambda: self._set_text_sta(
                    hwnd, list(jab_path), text, expected_name, cancel_event
                ),
                cancel_event=cancel_event,
            )
        except Exception as exc:
            self._last_error = str(exc)
            return False, f"JAB set_text error: {exc}"

    def request_focus(
        self,
        hwnd: int,
        jab_path: list[int],
    ) -> tuple[bool, str]:
        """Re-resolve ``jab_path`` in ``hwnd`` and call ``requestFocus``."""
        if not self.is_ready:
            return False, "JAB bridge is not ready."
        if hwnd <= 0:
            return False, f"Invalid window handle: {hwnd}"
        cancel_event = threading.Event()
        try:
            return self._submit(
                lambda: self._request_focus_sta(hwnd, list(jab_path), cancel_event),
                cancel_event=cancel_event,
            )
        except Exception as exc:
            self._last_error = str(exc)
            return False, f"JAB request_focus error: {exc}"

    # ------------------------------------------------------------------
    # Low-level STA helpers (called ONLY on STA thread)
    # ------------------------------------------------------------------

    def _require_dll(self) -> ctypes.CDLL:
        dll = self._dll
        if dll is None:
            raise RuntimeError("JAB DLL is not loaded.")
        self._refresh_optional_caps(dll)
        return dll

    def _release_object(self, vm_id: int, obj: int) -> None:
        if obj and self._dll is not None:
            try:
                self._dll.releaseJavaObject(VMID(vm_id), JOBJECT64(obj))
            except Exception:
                logger.debug("releaseJavaObject failed for obj=%s", obj, exc_info=True)

    def _release_table_info(
        self,
        vm_id: int,
        table_info: AccessibleTableInfo,
        *,
        exclude: set[int] | None = None,
    ) -> None:
        """Release all non-zero Java handles stored in an ``AccessibleTableInfo`` safely."""
        seen: set[int] = set(exclude) if exclude else set()
        for handle in (
            int(table_info.caption),
            int(table_info.summary),
            int(table_info.accessibleContext),
            int(table_info.accessibleTable),
        ):
            if handle and handle not in seen:
                seen.add(handle)
                self._release_object(vm_id, handle)

    @staticmethod
    def _determine_checked_state(
        role: str,
        states_set: set[str],
        value: str,
    ) -> Literal["true", "false", "unknown"]:
        """Derive tri-state checked status from JAB states, role, and extracted value."""
        val_low = value.strip().lower()
        if "checked" in states_set or val_low in {"true", "selected"}:
            return "true"
        if role in _CHECKABLE_ROLES:
            return "false"
        return "unknown"

    def _get_root_context(self, hwnd: int) -> tuple[int, int] | None:
        """Obtain ``(vm_id, root_ac)`` for ``hwnd``. Caller MUST release ``root_ac``."""
        dll = self._require_dll()
        vm_id = VMID(0)
        root_ac = AccessibleContext(0)
        ok = bool(
            dll.getAccessibleContextFromHWND(
                wintypes.HWND(hwnd),
                ctypes.byref(vm_id),
                ctypes.byref(root_ac),
            )
        )
        if not ok or not root_ac.value:
            if root_ac.value:
                self._release_object(vm_id.value, int(root_ac.value))
            return None
        return int(vm_id.value), int(root_ac.value)

    def _get_context_info(
        self,
        vm_id: int,
        ac: int,
        info_buf: AccessibleContextInfo | None = None,
    ) -> AccessibleContextInfo | None:
        dll = self._require_dll()
        info = info_buf if info_buf is not None else AccessibleContextInfo()
        ctypes.memset(ctypes.byref(info), 0, ctypes.sizeof(info))
        ok = bool(dll.getAccessibleContextInfo(VMID(vm_id), AccessibleContext(ac), ctypes.byref(info)))
        return info if ok else None

    @staticmethod
    def _parse_role(info: AccessibleContextInfo) -> str:
        raw = (info.role_en_US or info.role or "unknown").strip()
        return raw.lower() if raw else "unknown"

    @staticmethod
    def _parse_states(info: AccessibleContextInfo) -> list[str]:
        raw = (info.states_en_US or info.states or "").strip()
        if not raw:
            return []
        return [part.strip().lower() for part in raw.split(",") if part.strip()]

    def _get_actions(
        self,
        vm_id: int,
        ac: int,
        actions_buf: AccessibleActions | None = None,
    ) -> list[str]:
        dll = self._require_dll()
        buf = actions_buf if actions_buf is not None else AccessibleActions()
        buf.actionsCount = 0
        ok = bool(dll.getAccessibleActions(VMID(vm_id), AccessibleContext(ac), ctypes.byref(buf)))
        if not ok:
            return []
        count = max(0, min(int(buf.actionsCount), MAX_ACTION_INFO))
        result: list[str] = []
        for i in range(count):
            action_name = buf.actionInfo[i].name.strip()
            if action_name:
                result.append(action_name)
        return result

    def _extract_value(
        self,
        vm_id: int,
        ac: int,
        info: AccessibleContextInfo,
        role: str,
        name: str,
        text_info_buf: AccessibleTextInfo,
        text_buf: ctypes.Array[ctypes.c_wchar],
        val_buf: ctypes.Array[ctypes.c_wchar],
    ) -> str:
        """Extract current text or value for text inputs, combo boxes, spinners, labels, etc."""
        dll = self._require_dll()
        value = ""

        # 1. AccessibleText extraction (capped at MAX_TEXT_VALUE_CHARS)
        has_text = bool(info.accessibleText) or bool(
            info.accessibleInterfaces & C_ACCESSIBLE_TEXT_INTERFACE
        )
        if has_text and role != "password text" and (role in _TEXT_VALUE_ROLES or not name):
            ctypes.memset(ctypes.byref(text_info_buf), 0, ctypes.sizeof(text_info_buf))
            if dll.getAccessibleTextInfo(
                VMID(vm_id),
                AccessibleContext(ac),
                ctypes.byref(text_info_buf),
                0,
                0,
            ):
                char_count = int(text_info_buf.charCount)
                if char_count > 0:
                    # JAB getAccessibleTextRange endIndex is strictly INCLUSIVE (0 <= start <= end < charCount).
                    end_idx = min(char_count - 1, MAX_TEXT_VALUE_CHARS - 1)
                    text_buf[0] = "\x00"
                    ok = bool(
                        dll.getAccessibleTextRange(
                            VMID(vm_id),
                            AccessibleContext(ac),
                            0,
                            end_idx,
                            text_buf,
                            len(text_buf) - 1,
                        )
                    )
                    if ok:
                        value = text_buf.value.strip()[:MAX_TEXT_VALUE_CHARS]

        # 2. Combo box / list / table-cell selected item fallback via AccessibleSelection
        if (
            not value
            and role in {"combo box", "list", "table cell"}
            and (
                info.accessibleSelection
                or bool(info.accessibleInterfaces & C_ACCESSIBLE_SELECTION_INTERFACE)
            )
            and self._has_selection_api
        ):
            sel_count = int(
                dll.getAccessibleSelectionCountFromContext(VMID(vm_id), AccessibleContext(ac))
            )
            if sel_count > 0:
                sel_ac = int(
                    dll.getAccessibleSelectionFromContext(VMID(vm_id), AccessibleContext(ac), 0)
                )
                if sel_ac:
                    try:
                        sel_info = self._get_context_info(vm_id, sel_ac)
                        if sel_info is not None:
                            value = sel_info.name.strip()[:MAX_TEXT_VALUE_CHARS]
                    finally:
                        if sel_ac != ac:
                            self._release_object(vm_id, sel_ac)

        # 3. AccessibleValue fallback for numeric/value-bearing controls
        if (
            not value
            and bool(info.accessibleInterfaces & C_ACCESSIBLE_VALUE_INTERFACE)
            and role in _NUMERIC_VALUE_ROLES
        ):
            val_buf[0] = "\x00"
            ok = bool(
                dll.getCurrentAccessibleValueFromContext(
                    VMID(vm_id),
                    AccessibleContext(ac),
                    val_buf,
                    SHORT_STRING_SIZE,
                )
            )
            if ok:
                value = val_buf.value.strip()[:MAX_TEXT_VALUE_CHARS]

        # Avoid duplicating identical label text in both name and value.
        if role == "label" and value and value == name:
            return ""
        return value

    def _build_element(
        self,
        vm_id: int,
        ac: int,
        info: AccessibleContextInfo,
        hwnd: int,
        ref_window_rect: Rect,
        depth: int,
        jab_path: list[int],
        actions_buf: AccessibleActions,
        text_info_buf: AccessibleTextInfo,
        text_buf: ctypes.Array[ctypes.c_wchar],
        val_buf: ctypes.Array[ctypes.c_wchar],
    ) -> UIElement:
        role = self._parse_role(info)
        states = self._parse_states(info)
        name = info.name.strip()
        description = info.description.strip()

        actions: list[str] = []
        if info.accessibleAction or (info.accessibleInterfaces & C_ACCESSIBLE_ACTION_INTERFACE):
            raw_actions = self._get_actions(vm_id, ac, actions_buf)
            if role in ("text", "password text"):
                # Swing JTextComponent exposes ~57 EditorKit caret/selection boilerplate
                # actions that bloat tool responses without aiding automation.
                actions = [
                    a
                    for a in raw_actions
                    if a.lower() in {"click", "activate", "notify-field-accept"}
                ]
            else:
                actions = raw_actions

        value = self._extract_value(
            vm_id=vm_id,
            ac=ac,
            info=info,
            role=role,
            name=name,
            text_info_buf=text_info_buf,
            text_buf=text_buf,
            val_buf=val_buf,
        )

        screen_rect = Rect(int(info.x), int(info.y), int(info.width), int(info.height))
        window_rect = screen_rect.relative_to(ref_window_rect)
        norm_rect = screen_rect.to_normalized(ref_window_rect)
        checked_state = self._determine_checked_state(role, set(states), value)

        return UIElement(
            ref="",
            source="jab",
            role=role,
            name=name,
            description=description,
            value=value,
            states=states,
            actions=actions,
            screen_rect=screen_rect,
            window_rect=window_rect,
            norm_rect=norm_rect,
            depth=depth,
            hwnd=hwnd,
            jab_path=list(jab_path),
            checked_state=checked_state,
        )

    def _is_same_object(self, vm_id: int, a: int, b: int) -> bool:
        if a == b:
            return True
        if not a or not b or not self._has_is_same_object or self._dll is None:
            return False
        return bool(self._dll.isSameObject(VMID(vm_id), JOBJECT64(a), JOBJECT64(b)))

    def _resolve_path(
        self,
        vm_id: int,
        root_ac: int,
        jab_path: list[int],
    ) -> tuple[int, bool]:
        """Traverse ``jab_path`` from ``root_ac``.

        Returns ``(target_ac, owns_target)``. If ``owns_target`` is True, the
        caller MUST release ``target_ac`` via ``_release_object``. If ``jab_path``
        is empty, returns ``(root_ac, False)`` so ``root_ac`` is never double-released.
        """
        if not jab_path:
            return root_ac, False

        dll = self._require_dll()
        current = root_ac
        owns_current = False
        try:
            for child_idx in jab_path:
                if child_idx < 0:
                    return 0, False
                nxt = int(
                    dll.getAccessibleChildFromContext(
                        VMID(vm_id),
                        AccessibleContext(current),
                        ctypes.c_int32(child_idx),
                    )
                )
                if owns_current and current:
                    self._release_object(vm_id, current)
                    owns_current = False
                if not nxt:
                    return 0, False
                current = nxt
                owns_current = True
            target = current
            owns_current = False  # transfer ownership to caller
            return target, True
        finally:
            if owns_current and current:
                self._release_object(vm_id, current)

    def _build_path_to_ancestor(
        self,
        vm_id: int,
        ancestor_ac: int,
        target_ac: int,
        max_hops: int = 40,
    ) -> list[int] | None:
        """Climb ``getAccessibleParentFromContext`` from ``target_ac`` to ``ancestor_ac``.

        Never releases ``ancestor_ac`` or ``target_ac`` (owned by caller); releases
        every intermediate parent handle in ``finally``.
        """
        if self._is_same_object(vm_id, target_ac, ancestor_ac):
            return []

        dll = self._require_dll()
        info_buf = AccessibleContextInfo()
        reversed_indices: list[int] = []
        current = target_ac
        owns_current = False
        try:
            for _ in range(max_hops):
                if self._is_same_object(vm_id, current, ancestor_ac):
                    reversed_indices.reverse()
                    return reversed_indices

                info = self._get_context_info(vm_id, current, info_buf)
                idx = int(info.indexInParent) if info is not None else -1

                parent = int(
                    dll.getAccessibleParentFromContext(VMID(vm_id), AccessibleContext(current))
                )
                if not parent:
                    return None

                if idx < 0:
                    idx = self._find_child_index(vm_id, parent, current, max_scan=64)

                if owns_current and current:
                    self._release_object(vm_id, current)
                    owns_current = False

                if idx < 0:
                    self._release_object(vm_id, parent)
                    return None

                reversed_indices.append(idx)
                current = parent
                owns_current = True

                if self._is_same_object(vm_id, current, ancestor_ac):
                    reversed_indices.reverse()
                    return reversed_indices
            return None
        finally:
            if owns_current and current:
                self._release_object(vm_id, current)

    def _find_child_index(
        self,
        vm_id: int,
        parent_ac: int,
        target_ac: int,
        max_scan: int = 64,
    ) -> int:
        """Fallback scan when a Swing component reports ``indexInParent == -1``."""
        dll = self._require_dll()
        parent_info = self._get_context_info(vm_id, parent_ac)
        if parent_info is None:
            return -1
        limit = min(max(0, int(parent_info.childrenCount)), max_scan)
        for i in range(limit):
            child = int(
                dll.getAccessibleChildFromContext(
                    VMID(vm_id), AccessibleContext(parent_ac), ctypes.c_int32(i)
                )
            )
            if not child:
                continue
            try:
                if self._is_same_object(vm_id, child, target_ac):
                    return i
            finally:
                self._release_object(vm_id, child)
        return -1

    @staticmethod
    def _verify_expected_name(
        info: AccessibleContextInfo,
        expected_name: str,
    ) -> tuple[bool, str]:
        if not expected_name:
            return True, ""
        expected_norm = expected_name.strip().lower()
        actual_name = info.name.strip()
        actual_desc = info.description.strip()
        if actual_name.lower() == expected_norm:
            return True, ""
        if not actual_name and actual_desc.lower() == expected_norm:
            return True, ""
        role = JABBridge._parse_role(info)
        return (
            False,
            f"Target element changed: expected name {expected_name!r}, "
            f"found {actual_name!r} (role={role!r}).",
        )

    # ------------------------------------------------------------------
    # STA implementations of public methods
    # ------------------------------------------------------------------

    def _is_java_window_sta(self, hwnd: int) -> bool:
        dll = self._require_dll()
        return bool(dll.isJavaWindow(wintypes.HWND(hwnd)))

    def _get_version_info_sta(self, hwnd: int) -> dict[str, str] | None:
        root = self._get_root_context(hwnd)
        if root is None:
            return None
        vm_id, root_ac = root
        try:
            dll = self._require_dll()
            ver = AccessBridgeVersionInfo()
            ok = bool(dll.getVersionInfo(VMID(vm_id), ctypes.byref(ver)))
            if not ok:
                return None
            return {
                "vm_version": ver.VMversion.strip(),
                "bridge_java_class_version": ver.bridgeJavaClassVersion.strip(),
                "bridge_java_dll_version": ver.bridgeJavaDLLVersion.strip(),
                "bridge_win_dll_version": ver.bridgeWinDLLVersion.strip(),
            }
        finally:
            self._release_object(vm_id, root_ac)

    def _walk_tree_sta(
        self,
        hwnd: int,
        ref_window_rect: Rect,
        max_depth: int,
        max_nodes: int,
        max_elements: int,
        interactive_only: bool,
        scope_rect: Rect | None = None,
        include_table_cells: bool = True,
        cancel_event: threading.Event | None = None,
    ) -> tuple[list[UIElement], bool, str]:
        root = self._get_root_context(hwnd)
        if root is None:
            return [], False, ""

        vm_id, root_ac = root
        self._require_dll()

        # Reusable C buffers for the whole walk (avoids allocating 131 KB per node).
        info_buf = AccessibleContextInfo()
        actions_buf = AccessibleActions()
        text_info_buf = AccessibleTextInfo()
        text_buf = ctypes.create_unicode_buffer(MAX_TEXT_VALUE_CHARS + 2)
        val_buf = ctypes.create_unicode_buffer(SHORT_STRING_SIZE + 1)
        vci_buf = VisibleChildrenInfo()

        elements: list[UIElement] = []
        truncation_reasons: list[str] = []

        def _add_reason(reason: str) -> None:
            if reason and reason not in truncation_reasons:
                truncation_reasons.append(reason)

        has_scope = scope_rect is not None and scope_rect.is_valid
        bfs_queue: deque[_WalkNode] = deque()
        current_ac = 0
        visited = 0
        enqueued_total = 0
        walk_deadline = time.monotonic() + _WALK_SOFT_BUDGET_S

        try:
            seeded = False
            if (
                has_scope
                and scope_rect is not None
                and ref_window_rect.is_valid
                and scope_rect.area < int(ref_window_rect.area * 0.78)
            ):
                seeds = self._resolve_scope_seeds_sta(
                    vm_id=vm_id,
                    root_ac=root_ac,
                    scope_rect=scope_rect,
                    ref_window_rect=ref_window_rect,
                    info_buf=info_buf,
                    cancel_event=cancel_event,
                    deadline=walk_deadline,
                )
                if seeds:
                    for seed_ac, seed_path in seeds:
                        bfs_queue.append(_WalkNode(ac=seed_ac, depth=0, path=seed_path))
                        enqueued_total += 1
                    seeded = True
                    # root_ac was not enqueued into bfs_queue; release it now.
                    self._release_object(vm_id, root_ac)

            if not seeded:
                bfs_queue.append(_WalkNode(ac=root_ac, depth=0, path=[]))
                enqueued_total = 1

            while bfs_queue:
                if self._stop_requested:
                    _add_reason("stopped")
                    break
                if cancel_event is not None and cancel_event.is_set():
                    _add_reason("cancelled")
                    break
                if time.monotonic() >= walk_deadline:
                    _add_reason("time_budget")
                    break
                if visited >= max_nodes:
                    _add_reason("max_nodes")
                    break
                if len(elements) >= max_elements:
                    _add_reason("max_elements")
                    break

                node = bfs_queue.popleft()
                current_ac = node.ac
                visited += 1
                if visited % 32 == 0:
                    self._pump_messages()

                try:
                    info = self._get_context_info(vm_id, current_ac, info_buf)
                    if info is None:
                        continue

                    role = self._parse_role(info)
                    states = self._parse_states(info)
                    states_set = set(states)
                    name = info.name.strip()
                    children_count = max(0, int(info.childrenCount))

                    if node.needs_index_from_info:
                        idx_in_parent = int(info.indexInParent)
                        node_path = (
                            [*node.path, idx_in_parent] if idx_in_parent >= 0 else []
                        )
                    else:
                        node_path = node.path

                    is_showing = ("showing" in states_set) if states_set else True
                    is_visible = ("visible" in states_set) if states_set else True

                    screen_rect = Rect(
                        int(info.x), int(info.y), int(info.width), int(info.height)
                    )
                    has_area = screen_rect.is_valid
                    on_window = (
                        screen_rect.intersect(ref_window_rect).area > 0
                        if ref_window_rect.is_valid
                        else has_area
                    )
                    in_scope = (
                        screen_rect.intersect(scope_rect).area > 0
                        if (has_scope and scope_rect is not None and has_area)
                        else True
                    )

                    # Decide whether to emit this node as a UIElement
                    if (
                        is_showing
                        and has_area
                        and on_window
                        and in_scope
                        and role not in _TOP_LEVEL_WINDOW_ROLES
                    ):
                        is_boring = role in _BORING_LAYOUT_ROLES
                        might_have_signal = (
                            (not is_boring)
                            or bool(name)
                            or bool(info.accessibleAction)
                            or bool(info.accessibleText)
                            or bool(info.accessibleInterfaces & C_ACCESSIBLE_ACTION_INTERFACE)
                            or bool(info.accessibleInterfaces & C_ACCESSIBLE_VALUE_INTERFACE)
                        )
                        if might_have_signal:
                            elem = self._build_element(
                                vm_id=vm_id,
                                ac=current_ac,
                                info=info,
                                hwnd=hwnd,
                                ref_window_rect=ref_window_rect,
                                depth=node.depth,
                                jab_path=node_path,
                                actions_buf=actions_buf,
                                text_info_buf=text_info_buf,
                                text_buf=text_buf,
                                val_buf=val_buf,
                            )

                            keep = True
                            if is_boring and not (elem.name or elem.actions or elem.value):
                                keep = False
                            elif (
                                not elem.name
                                and not elem.description
                                and not elem.value
                                and not elem.actions
                                and role not in _KEEP_WHEN_UNNAMED_ROLES
                            ):
                                keep = False

                            if keep and interactive_only and not elem.is_interactive:
                                keep = False

                            if keep:
                                elements.append(elem)
                                if len(elements) >= max_elements:
                                    if bfs_queue or (node.allow_descend and children_count > 0):
                                        _add_reason("max_elements")
                                    break

                    # For visible Swing JTables, extract cells directly via JAB AccessibleTable
                    # APIs so cells lacking `showing` or reporting `(-1,-1,-1,-1)` rects are
                    # still captured with accurate derived screen geometry and checked states.
                    table_handled = False
                    if (
                        include_table_cells
                        and role == "table"
                        and is_showing
                        and has_area
                        and on_window
                        and in_scope
                        and self._has_table_api
                    ):
                        extracted = self._extract_table_sta(
                            vm_id=vm_id,
                            table_ac=current_ac,
                            table_rect=screen_rect,
                            hwnd=hwnd,
                            table_path=node_path,
                            table_depth=node.depth,
                            ref_window_rect=ref_window_rect,
                            max_rows=_WALK_TABLE_MAX_ROWS,
                            collect_elements=True,
                            interactive_only=interactive_only,
                            scope_rect=scope_rect if has_scope else None,
                            cancel_event=cancel_event,
                            deadline=walk_deadline,
                            info_buf=info_buf,
                            actions_buf=actions_buf,
                            text_info_buf=text_info_buf,
                            text_buf=text_buf,
                            val_buf=val_buf,
                        )
                        if extracted is not None:
                            table_snap, cell_elements = extracted
                            if table_snap.truncated:
                                if "cancelled" in table_snap.truncation_reason:
                                    _add_reason("cancelled")
                                if "time_budget" in table_snap.truncation_reason:
                                    _add_reason("time_budget")
                                if (
                                    "max_rows" in table_snap.truncation_reason
                                    or "max_cols" in table_snap.truncation_reason
                                ):
                                    _add_reason("container_child_cap")

                            for cell_el in cell_elements:
                                if len(elements) >= max_elements:
                                    _add_reason("max_elements")
                                    break
                                elements.append(cell_el)

                            if len(table_snap.rows) > 0 or table_snap.row_count == 0:
                                table_handled = True

                            if len(elements) >= max_elements:
                                break

                    if table_handled:
                        continue

                    # Decide whether to descend into children
                    if not node.allow_descend or children_count <= 0:
                        continue

                    # Prune hidden branches (e.g. inactive JTabbedPane cards, closed JMenus/popups)
                    if node.depth > 0 and states_set:
                        if role == "page tab" and "selected" not in states_set:
                            continue
                        if not is_showing and not is_visible and role not in _TOP_LEVEL_WINDOW_ROLES:
                            continue
                        if not is_showing and role in {"popup menu", "tool tip"}:
                            continue
                        if (
                            not is_showing
                            and role == "menu"
                            and "selected" not in states_set
                            and "armed" not in states_set
                        ):
                            continue
                        if not is_showing and role not in _STRUCTURAL_CONTAINER_ROLES:
                            continue

                    # Prune out-of-scope containers only when they have valid bounds outside scope_rect.
                    # Exempt Swing JTabbedPane wrappers ('page tab' / 'page tab list') whose reported
                    # bbox covers only the 30px tab header bar above the tab content pane.
                    if (
                        has_scope
                        and scope_rect is not None
                        and has_area
                        and role not in _TOP_LEVEL_WINDOW_ROLES
                        and role not in {"root pane", "layered pane", "page tab", "page tab list"}
                        and screen_rect.intersect(scope_rect).area <= 0
                    ):
                        continue

                    if node.depth >= max_depth:
                        _add_reason("max_depth")
                        continue

                    node_budget = max_nodes - enqueued_total
                    if node_budget <= 0:
                        _add_reason("max_nodes")
                        continue

                    if cancel_event is not None and cancel_event.is_set():
                        _add_reason("cancelled")
                        break
                    if time.monotonic() >= walk_deadline:
                        _add_reason("time_budget")
                        break

                    enqueued_now, hit_container_cap, hit_node_cap = self._enqueue_children(
                        vm_id=vm_id,
                        parent_ac=current_ac,
                        parent_role=role,
                        parent_depth=node.depth,
                        parent_path=node_path,
                        children_count=children_count,
                        node_budget=node_budget,
                        bfs_queue=bfs_queue,
                        vci_buf=vci_buf,
                        info_buf=info_buf,
                        cancel_event=cancel_event,
                    )
                    enqueued_total += enqueued_now
                    if hit_container_cap:
                        _add_reason("container_child_cap")
                    if hit_node_cap:
                        _add_reason("max_nodes")
                finally:
                    if current_ac:
                        self._release_object(vm_id, current_ac)
                        current_ac = 0
        finally:
            if current_ac:
                self._release_object(vm_id, current_ac)
            while bfs_queue:
                leftover = bfs_queue.popleft()
                if leftover.ac:
                    self._release_object(vm_id, leftover.ac)

        # Sort in clean visual reading order (banded top-to-bottom, then left-to-right)
        # and assign sequential refs e1..eN.
        elements.sort(key=lambda e: (e.window_rect.y // 12, e.window_rect.x, e.depth))
        for idx, elem in enumerate(elements, start=1):
            elem.ref = f"e{idx}"
        truncated = bool(truncation_reasons)
        truncation_reason = ", ".join(truncation_reasons)
        return elements, truncated, truncation_reason

    def _enqueue_children(
        self,
        vm_id: int,
        parent_ac: int,
        parent_role: str,
        parent_depth: int,
        parent_path: list[int],
        children_count: int,
        node_budget: int,
        bfs_queue: deque[_WalkNode],
        vci_buf: VisibleChildrenInfo,
        info_buf: AccessibleContextInfo,
        cancel_event: threading.Event | None = None,
    ) -> tuple[int, bool, bool]:
        """Fetch and enqueue child ``AccessibleContext`` handles without leaking any.

        Returns ``(added_count, hit_container_cap, hit_node_cap)``.
        """
        dll = self._require_dll()
        remaining_budget = min(node_budget, _MAX_CHILDREN_PER_CONTAINER)
        if remaining_budget <= 0:
            return 0, False, node_budget <= 0

        # Fast path for huge tables, lists, and trees: query only visible children.
        if children_count > _LARGE_CONTAINER_THRESHOLD and parent_role in _VISIBLE_CHILDREN_ROLES:
            vis_count = int(dll.getVisibleChildrenCount(VMID(vm_id), AccessibleContext(parent_ac)))
            if vis_count > 0:
                added = self._enqueue_visible_children(
                    vm_id=vm_id,
                    parent_ac=parent_ac,
                    parent_role=parent_role,
                    parent_depth=parent_depth,
                    parent_path=parent_path,
                    vis_count=vis_count,
                    remaining_budget=remaining_budget,
                    bfs_queue=bfs_queue,
                    vci_buf=vci_buf,
                    cancel_event=cancel_event,
                )
                container_cap = min(_MAX_CHILDREN_PER_CONTAINER, MAX_VISIBLE_CHILDREN)
                hit_container_cap = vis_count > container_cap and added < vis_count
                hit_node_cap = node_budget < vis_count and node_budget <= container_cap
                return added, hit_container_cap, hit_node_cap
            if vis_count == 0:
                # Probe child 0 to guard against custom Swing components whose
                # getVisibleChildrenCount returns 0 despite showing children.
                probe_ac = int(
                    dll.getAccessibleChildFromContext(
                        VMID(vm_id), AccessibleContext(parent_ac), ctypes.c_int32(0)
                    )
                )
                if not probe_ac:
                    return 0, False, False
                try:
                    probe_info = self._get_context_info(vm_id, probe_ac, info_buf)
                    if probe_info is None:
                        return 0, False, False
                    if "showing" not in set(self._parse_states(probe_info)):
                        return 0, False, False
                finally:
                    self._release_object(vm_id, probe_ac)

        container_cap = min(_MAX_CHILDREN_PER_CONTAINER, _MAX_DIRECT_CHILDREN_PER_CONTAINER)
        limit = min(children_count, container_cap, node_budget)
        added = 0
        for child_idx in range(limit):
            if cancel_event is not None and cancel_event.is_set():
                break
            child_ac = int(
                dll.getAccessibleChildFromContext(
                    VMID(vm_id),
                    AccessibleContext(parent_ac),
                    ctypes.c_int32(child_idx),
                )
            )
            if not child_ac:
                continue
            bfs_queue.append(
                _WalkNode(
                    ac=child_ac,
                    depth=parent_depth + 1,
                    path=[*parent_path, child_idx],
                )
            )
            added += 1

        hit_container_cap = children_count > container_cap and limit == container_cap
        hit_node_cap = children_count > node_budget and node_budget <= container_cap
        return added, hit_container_cap, hit_node_cap

    def _enqueue_visible_children(
        self,
        vm_id: int,
        parent_ac: int,
        parent_role: str,
        parent_depth: int,
        parent_path: list[int],
        vis_count: int,
        remaining_budget: int,
        bfs_queue: deque[_WalkNode],
        vci_buf: VisibleChildrenInfo,
        cancel_event: threading.Event | None = None,
    ) -> int:
        dll = self._require_dll()
        target_cap = min(vis_count, remaining_budget, MAX_VISIBLE_CHILDREN)
        start_index = 0
        added = 0
        is_flat_container = parent_role in {"table", "list"}

        while start_index < target_cap and added < remaining_budget:
            if cancel_event is not None and cancel_event.is_set():
                break
            ctypes.memset(ctypes.byref(vci_buf), 0, ctypes.sizeof(vci_buf))
            ok = bool(
                dll.getVisibleChildren(
                    VMID(vm_id),
                    AccessibleContext(parent_ac),
                    ctypes.c_int32(start_index),
                    ctypes.byref(vci_buf),
                )
            )
            if not ok:
                break
            returned = max(0, min(int(vci_buf.returnedChildrenCount), MAX_VISIBLE_CHILDREN))
            if returned <= 0:
                break

            batch = [int(vci_buf.children[i]) for i in range(returned) if vci_buf.children[i]]
            try:
                for i, child_ac in enumerate(batch):
                    if added >= remaining_budget or (
                        cancel_event is not None and cancel_event.is_set()
                    ):
                        break
                    if is_flat_container:
                        bfs_queue.append(
                            _WalkNode(
                                ac=child_ac,
                                depth=parent_depth + 1,
                                path=list(parent_path),
                                needs_index_from_info=True,
                                allow_descend=True,
                            )
                        )
                    else:
                        # For JTree, getVisibleChildren returns flattened visible descendants;
                        # reconstruct exact path from parent_ac and skip re-descending.
                        rel_path = self._build_path_to_ancestor(
                            vm_id, parent_ac, child_ac, max_hops=16
                        )
                        if rel_path is not None:
                            full_path = [*parent_path, *rel_path]
                            child_depth = parent_depth + len(rel_path)
                        else:
                            full_path = []
                            child_depth = parent_depth + 1
                        bfs_queue.append(
                            _WalkNode(
                                ac=child_ac,
                                depth=child_depth,
                                path=full_path,
                                needs_index_from_info=False,
                                allow_descend=False,
                            )
                        )
                    batch[i] = 0  # ownership transferred to bfs_queue
                    added += 1
            finally:
                for leftover_ac in batch:
                    if leftover_ac:
                        self._release_object(vm_id, leftover_ac)

            start_index += returned
        return added

    def _resolve_scope_seeds_sta(
        self,
        *,
        vm_id: int,
        root_ac: int,
        scope_rect: Rect,
        ref_window_rect: Rect,
        info_buf: AccessibleContextInfo,
        cancel_event: threading.Event | None,
        deadline: float,
    ) -> list[tuple[int, list[int]]]:
        """Locate 1-3 enclosing Swing pane containers inside ``scope_rect`` via point hit-tests.

        Avoids slow top-down BFS through menus, toolbars, and sibling panes when walking a
        specific panel scope (e.g. ``categories`` or ``mode``). Returns owned ``(ac, jab_path)``
        tuples; caller takes ownership of every returned ``ac``.
        """
        dll = self._require_dll()
        probe_points = [
            (
                scope_rect.x + int(scope_rect.width * 0.50),
                scope_rect.y + int(scope_rect.height * 0.35),
            ),
            (
                scope_rect.x + int(scope_rect.width * 0.50),
                scope_rect.y + int(scope_rect.height * 0.72),
            ),
            (
                scope_rect.x + int(scope_rect.width * 0.72),
                scope_rect.y + int(scope_rect.height * 0.40),
            ),
        ]
        stop_roles = _TOP_LEVEL_WINDOW_ROLES | {"root pane", "layered pane", "page tab list"}
        max_seed_w = max(scope_rect.width + 90, int(ref_window_rect.width * 0.65))
        max_seed_h = scope_rect.height + 90

        seeds: list[tuple[int, list[int]]] = []
        hit_ac = AccessibleContext(0)
        for px, py in probe_points:
            if self._stop_requested or (cancel_event is not None and cancel_event.is_set()):
                break
            if time.monotonic() >= deadline - 0.5:
                break

            hit_ac.value = 0
            ok = bool(
                dll.getAccessibleContextAt(
                    VMID(vm_id),
                    AccessibleContext(root_ac),
                    ctypes.c_int32(px),
                    ctypes.c_int32(py),
                    ctypes.byref(hit_ac),
                )
            )
            if not ok or not hit_ac.value or int(hit_ac.value) == root_ac:
                continue

            current = int(hit_ac.value)
            # Ascend to the highest pane container that stays scoped to scope_rect.
            for _ in range(8):
                if cancel_event is not None and cancel_event.is_set():
                    break
                if time.monotonic() >= deadline - 0.5:
                    break
                parent = int(
                    dll.getAccessibleParentFromContext(VMID(vm_id), AccessibleContext(current))
                )
                if not parent or parent == root_ac or self._is_same_object(vm_id, parent, root_ac):
                    if parent and parent != root_ac:
                        self._release_object(vm_id, parent)
                    break
                p_info = self._get_context_info(vm_id, parent, info_buf)
                if p_info is None:
                    self._release_object(vm_id, parent)
                    break
                p_role = self._parse_role(p_info)
                p_rect = Rect(int(p_info.x), int(p_info.y), int(p_info.width), int(p_info.height))
                fits_scope = (
                    p_role not in stop_roles
                    and p_rect.is_valid
                    and p_rect.width <= max_seed_w
                    and p_rect.height <= max_seed_h
                    and p_rect.intersect(scope_rect).area > 0
                )
                if not fits_scope:
                    self._release_object(vm_id, parent)
                    break
                self._release_object(vm_id, current)
                current = parent

            # Deduplicate against already-found seeds
            duplicate = False
            for existing_ac, _ in seeds:
                if self._is_same_object(vm_id, current, existing_ac):
                    duplicate = True
                    break
            if duplicate:
                self._release_object(vm_id, current)
                continue

            seed_path = self._build_path_to_ancestor(vm_id, root_ac, current, max_hops=24) or []
            seeds.append((current, seed_path))

        return seeds

    def _read_table_at_sta(
        self,
        *,
        hwnd: int,
        screen_x: int,
        screen_y: int,
        ref_window_rect: Rect,
        max_rows: int,
        cancel_event: threading.Event | None = None,
    ) -> TableSnapshot | None:
        if not self._has_table_api:
            return None
        # Compute internal soft deadline BEFORE any JAB IPC calls so slow EDT
        # hit-tests/parent hops cannot push extraction past _WALK_TREE_TIMEOUT_S.
        soft_deadline = time.monotonic() + max(4.0, _WALK_TREE_TIMEOUT_S - 3.0)
        root = self._get_root_context(hwnd)
        if root is None:
            return None
        vm_id, root_ac = root
        dll = self._require_dll()
        hit_ac = AccessibleContext(0)
        table_ac = 0
        owns_table_ac = False
        info_buf = AccessibleContextInfo()
        try:
            ok = bool(
                dll.getAccessibleContextAt(
                    VMID(vm_id),
                    AccessibleContext(root_ac),
                    ctypes.c_int32(screen_x),
                    ctypes.c_int32(screen_y),
                    ctypes.byref(hit_ac),
                )
            )
            if not ok or not hit_ac.value:
                return None

            current = int(hit_ac.value)
            owns_current = current != root_ac
            for _ in range(10):
                if cancel_event is not None and cancel_event.is_set():
                    if owns_current and current:
                        self._release_object(vm_id, current)
                    return None
                info = self._get_context_info(vm_id, current, info_buf)
                if info is None:
                    if owns_current and current:
                        self._release_object(vm_id, current)
                    return None
                if self._parse_role(info) == "table":
                    table_ac = current
                    owns_table_ac = owns_current
                    break
                parent = int(
                    dll.getAccessibleParentFromContext(VMID(vm_id), AccessibleContext(current))
                )
                if owns_current and current:
                    self._release_object(vm_id, current)
                if not parent or parent == root_ac:
                    if parent and parent != root_ac:
                        self._release_object(vm_id, parent)
                    return None
                current = parent
                owns_current = True
            else:
                if owns_current and current:
                    self._release_object(vm_id, current)
                return None

            table_info = self._get_context_info(vm_id, table_ac, info_buf)
            if table_info is None:
                return None
            table_rect = Rect(
                int(table_info.x),
                int(table_info.y),
                int(table_info.width),
                int(table_info.height),
            )
            extracted = self._extract_table_sta(
                vm_id=vm_id,
                table_ac=table_ac,
                table_rect=table_rect,
                hwnd=hwnd,
                table_path=[],
                table_depth=0,
                ref_window_rect=ref_window_rect,
                max_rows=max_rows,
                collect_elements=False,
                interactive_only=False,
                scope_rect=None,
                cancel_event=cancel_event,
                deadline=soft_deadline,
                info_buf=info_buf,
                actions_buf=AccessibleActions(),
                text_info_buf=AccessibleTextInfo(),
                text_buf=ctypes.create_unicode_buffer(MAX_TEXT_VALUE_CHARS + 2),
                val_buf=ctypes.create_unicode_buffer(SHORT_STRING_SIZE + 1),
            )
            return extracted[0] if extracted is not None else None
        finally:
            if owns_table_ac and table_ac:
                self._release_object(vm_id, table_ac)
            self._release_object(vm_id, root_ac)

    def _read_table_sta(
        self,
        hwnd: int,
        table_path: list[int],
        ref_window_rect: Rect,
        max_rows: int,
        cancel_event: threading.Event | None = None,
    ) -> TableSnapshot | None:
        root = self._get_root_context(hwnd)
        if root is None:
            return None
        vm_id, root_ac = root
        try:
            self._require_dll()
            if not self._has_table_api:
                return None

            target_ac, owns_target = self._resolve_path(vm_id, root_ac, table_path)
            if not target_ac:
                return None
            try:
                info_buf = AccessibleContextInfo()
                table_ctx = self._get_context_info(vm_id, target_ac, info_buf)
                if table_ctx is None:
                    return None
                table_rect = Rect(
                    int(table_ctx.x),
                    int(table_ctx.y),
                    int(table_ctx.width),
                    int(table_ctx.height),
                )
                extracted = self._extract_table_sta(
                    vm_id=vm_id,
                    table_ac=target_ac,
                    table_rect=table_rect,
                    hwnd=hwnd,
                    table_path=table_path,
                    table_depth=len(table_path),
                    ref_window_rect=ref_window_rect,
                    max_rows=max_rows,
                    collect_elements=False,
                    interactive_only=False,
                    scope_rect=None,
                    cancel_event=cancel_event,
                    deadline=time.monotonic() + (_WALK_TREE_TIMEOUT_S - 1.0),
                    info_buf=info_buf,
                    actions_buf=AccessibleActions(),
                    text_info_buf=AccessibleTextInfo(),
                    text_buf=ctypes.create_unicode_buffer(MAX_TEXT_VALUE_CHARS + 2),
                    val_buf=ctypes.create_unicode_buffer(SHORT_STRING_SIZE + 1),
                )
                return extracted[0] if extracted is not None else None
            finally:
                if owns_target:
                    self._release_object(vm_id, target_ac)
        finally:
            self._release_object(vm_id, root_ac)

    def _extract_table_sta(
        self,
        *,
        vm_id: int,
        table_ac: int,
        table_rect: Rect,
        hwnd: int,
        table_path: list[int],
        table_depth: int,
        ref_window_rect: Rect,
        max_rows: int,
        collect_elements: bool,
        interactive_only: bool,
        scope_rect: Rect | None,
        cancel_event: threading.Event | None,
        deadline: float | None,
        info_buf: AccessibleContextInfo,
        actions_buf: AccessibleActions,
        text_info_buf: AccessibleTextInfo,
        text_buf: ctypes.Array[ctypes.c_wchar],
        val_buf: ctypes.Array[ctypes.c_wchar],
    ) -> tuple[TableSnapshot, list[UIElement]] | None:
        """Read a Swing JTable via JAB AccessibleTable APIs with zero handle leaks."""
        dll = self._require_dll()
        if not self._has_table_api:
            return None

        tinfo = AccessibleTableInfo()
        ctypes.memset(ctypes.byref(tinfo), 0, ctypes.sizeof(tinfo))
        ok = bool(
            dll.getAccessibleTableInfo(
                VMID(vm_id),
                AccessibleContext(table_ac),
                ctypes.byref(tinfo),
            )
        )
        try:
            if not ok:
                return None

            row_count = max(0, int(tinfo.rowCount))
            col_count = max(0, int(tinfo.columnCount))
            table_handle = int(tinfo.accessibleTable)

            if row_count > 0 and (col_count <= 0 or not table_handle):
                return None

            cols_to_read = min(col_count, _MAX_TABLE_COLS)
            rows_to_read = min(row_count, max(0, max_rows))
            truncation_reasons: list[str] = []

            def _add_t_reason(reason: str) -> None:
                if reason and reason not in truncation_reasons:
                    truncation_reasons.append(reason)

            if row_count > rows_to_read:
                _add_t_reason(f"max_rows ({rows_to_read}/{row_count})")
            if col_count > cols_to_read:
                _add_t_reason(f"max_cols ({cols_to_read}/{col_count})")

            cell_info_buf = AccessibleTableCellInfo()
            headers: list[str] = [""] * cols_to_read
            col_header_spans: list[tuple[int, int] | None] = [None] * cols_to_read
            header_rects: list[Rect] = []
            row_headers: list[str] = [""] * rows_to_read

            def _inspect_header_context(hdr_ctx_ac: int, col_idx: int) -> None:
                hdr_ctx = self._get_context_info(vm_id, hdr_ctx_ac, info_buf)
                if hdr_ctx is None:
                    return
                hdr_role = self._parse_role(hdr_ctx)
                hdr_name = hdr_ctx.name.strip() or hdr_ctx.description.strip()
                if not hdr_name:
                    hdr_name = self._extract_value(
                        vm_id=vm_id,
                        ac=hdr_ctx_ac,
                        info=hdr_ctx,
                        role=hdr_role,
                        name=hdr_name,
                        text_info_buf=text_info_buf,
                        text_buf=text_buf,
                        val_buf=val_buf,
                    )
                if hdr_name and not headers[col_idx]:
                    headers[col_idx] = hdr_name
                if int(hdr_ctx.width) > 0 and int(hdr_ctx.x) != -1:
                    if col_header_spans[col_idx] is None:
                        col_header_spans[col_idx] = (int(hdr_ctx.x), int(hdr_ctx.width))
                    if int(hdr_ctx.height) > 0 and int(hdr_ctx.y) != -1:
                        header_rects.append(
                            Rect(
                                int(hdr_ctx.x),
                                int(hdr_ctx.y),
                                int(hdr_ctx.width),
                                int(hdr_ctx.height),
                            )
                        )

            # 1. Read column headers (names + horizontal column spans + header Y bounds)
            if cols_to_read > 0 and self._has_table_col_header:
                col_hdr_info = AccessibleTableInfo()
                ctypes.memset(ctypes.byref(col_hdr_info), 0, ctypes.sizeof(col_hdr_info))
                hdr_ok = bool(
                    dll.getAccessibleTableColumnHeader(
                        VMID(vm_id),
                        AccessibleContext(table_ac),
                        ctypes.byref(col_hdr_info),
                    )
                )
                try:
                    if hdr_ok:
                        hdr_table = int(col_hdr_info.accessibleTable)
                        hdr_ac = int(col_hdr_info.accessibleContext)
                        hdr_cols = max(0, int(col_hdr_info.columnCount))
                        hdr_rows = max(0, int(col_hdr_info.rowCount))
                        hdr_exclude = {table_ac, table_handle, hdr_table, hdr_ac}

                        for c in range(cols_to_read):
                            if cancel_event is not None and cancel_event.is_set():
                                _add_t_reason("cancelled")
                                break
                            if deadline is not None and time.monotonic() >= deadline:
                                _add_t_reason("time_budget")
                                break

                            if hdr_table and (hdr_cols == 0 or c < hdr_cols) and (
                                hdr_rows == 0 or hdr_rows >= 1
                            ):
                                ctypes.memset(
                                    ctypes.byref(cell_info_buf), 0, ctypes.sizeof(cell_info_buf)
                                )
                                c_ok = bool(
                                    dll.getAccessibleTableCellInfo(
                                        VMID(vm_id),
                                        AccessibleTable(hdr_table),
                                        ctypes.c_int32(0),
                                        ctypes.c_int32(c),
                                        ctypes.byref(cell_info_buf),
                                    )
                                )
                                hdr_cell_ac = int(cell_info_buf.accessibleContext)
                                try:
                                    if c_ok and hdr_cell_ac:
                                        _inspect_header_context(hdr_cell_ac, c)
                                finally:
                                    if hdr_cell_ac and hdr_cell_ac not in hdr_exclude:
                                        self._release_object(vm_id, hdr_cell_ac)

                            if not headers[c] and hdr_ac:
                                hdr_child_ac = int(
                                    dll.getAccessibleChildFromContext(
                                        VMID(vm_id),
                                        AccessibleContext(hdr_ac),
                                        ctypes.c_int32(c),
                                    )
                                )
                                if hdr_child_ac:
                                    try:
                                        _inspect_header_context(hdr_child_ac, c)
                                    finally:
                                        if hdr_child_ac not in hdr_exclude:
                                            self._release_object(vm_id, hdr_child_ac)
                finally:
                    self._release_table_info(
                        vm_id, col_hdr_info, exclude={table_ac, table_handle}
                    )

            # Fallback per-column description query when column header table lacked a name
            if cols_to_read > 0 and self._has_table_col_desc:
                for c in range(cols_to_read):
                    if headers[c]:
                        continue
                    if cancel_event is not None and cancel_event.is_set():
                        _add_t_reason("cancelled")
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        _add_t_reason("time_budget")
                        break
                    desc_ac = int(
                        dll.getAccessibleTableColumnDescription(
                            VMID(vm_id),
                            AccessibleContext(table_ac),
                            ctypes.c_int32(c),
                        )
                    )
                    if desc_ac:
                        try:
                            _inspect_header_context(desc_ac, c)
                        finally:
                            if desc_ac not in {table_ac, table_handle}:
                                self._release_object(vm_id, desc_ac)

            # 2. Optional row headers (for row_label enrichment when present)
            if rows_to_read > 0 and self._has_table_row_header:
                row_hdr_info = AccessibleTableInfo()
                ctypes.memset(ctypes.byref(row_hdr_info), 0, ctypes.sizeof(row_hdr_info))
                rh_ok = bool(
                    dll.getAccessibleTableRowHeader(
                        VMID(vm_id),
                        AccessibleContext(table_ac),
                        ctypes.byref(row_hdr_info),
                    )
                )
                try:
                    rh_table = int(row_hdr_info.accessibleTable)
                    rh_rows = max(0, int(row_hdr_info.rowCount))
                    rh_ac = int(row_hdr_info.accessibleContext)
                    rh_exclude = {table_ac, table_handle, rh_table, rh_ac}
                    if rh_ok and rh_table and rh_rows > 0:
                        for r in range(min(rows_to_read, rh_rows)):
                            if cancel_event is not None and cancel_event.is_set():
                                _add_t_reason("cancelled")
                                break
                            if deadline is not None and time.monotonic() >= deadline:
                                _add_t_reason("time_budget")
                                break
                            ctypes.memset(
                                ctypes.byref(cell_info_buf), 0, ctypes.sizeof(cell_info_buf)
                            )
                            rc_ok = bool(
                                dll.getAccessibleTableCellInfo(
                                    VMID(vm_id),
                                    AccessibleTable(rh_table),
                                    ctypes.c_int32(r),
                                    ctypes.c_int32(0),
                                    ctypes.byref(cell_info_buf),
                                )
                            )
                            rh_cell_ac = int(cell_info_buf.accessibleContext)
                            try:
                                if rc_ok and rh_cell_ac:
                                    rh_ctx = self._get_context_info(vm_id, rh_cell_ac, info_buf)
                                    if rh_ctx is not None:
                                        row_headers[r] = (
                                            rh_ctx.name.strip() or rh_ctx.description.strip()
                                        )
                            finally:
                                if rh_cell_ac and rh_cell_ac not in rh_exclude:
                                    self._release_object(vm_id, rh_cell_ac)
                finally:
                    self._release_table_info(
                        vm_id, row_hdr_info, exclude={table_ac, table_handle}
                    )

            # 3. Read table body cells (defensive against SwingX JXTreeTable cell failures)
            raw_rows: list[list[_RawTableCell]] = []
            total_cells_read = 0
            consecutive_empty_rows = 0
            cell_exclude = {table_ac, table_handle}

            if table_handle and rows_to_read > 0 and cols_to_read > 0:
                for r in range(rows_to_read):
                    if cancel_event is not None and cancel_event.is_set():
                        _add_t_reason("cancelled")
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        _add_t_reason("time_budget")
                        break
                    if r > 0 and r % 8 == 0:
                        self._pump_messages()

                    row_cells: list[_RawTableCell] = []
                    hit_budget = False
                    for c in range(cols_to_read):
                        if cancel_event is not None and cancel_event.is_set():
                            _add_t_reason("cancelled")
                            hit_budget = True
                            break
                        if deadline is not None and time.monotonic() >= deadline:
                            _add_t_reason("time_budget")
                            hit_budget = True
                            break
                        ctypes.memset(
                            ctypes.byref(cell_info_buf), 0, ctypes.sizeof(cell_info_buf)
                        )
                        cell_ok = bool(
                            dll.getAccessibleTableCellInfo(
                                VMID(vm_id),
                                AccessibleTable(table_handle),
                                ctypes.c_int32(r),
                                ctypes.c_int32(c),
                                ctypes.byref(cell_info_buf),
                            )
                        )
                        cell_ac = int(cell_info_buf.accessibleContext)
                        try:
                            if not cell_ok or not cell_ac:
                                continue

                            cell_ctx = self._get_context_info(vm_id, cell_ac, info_buf)
                            if cell_ctx is None:
                                continue

                            cell_role = self._parse_role(cell_ctx)
                            cell_states = self._parse_states(cell_ctx)
                            cell_states_set = set(cell_states)
                            cell_name = cell_ctx.name.strip()
                            cell_desc = cell_ctx.description.strip()

                            cell_value = self._extract_value(
                                vm_id=vm_id,
                                ac=cell_ac,
                                info=cell_ctx,
                                role=cell_role,
                                name=cell_name,
                                text_info_buf=text_info_buf,
                                text_buf=text_buf,
                                val_buf=val_buf,
                            )

                            checked_state = self._determine_checked_state(
                                cell_role, cell_states_set, cell_value
                            )

                            # Composite JPanel cells (e.g. STM32CubeMX TrustZone IPContextTable
                            # wrapping [icon, label] or [radio button] inside a JPanel cell):
                            # inspect 1 level of direct children without leaking handles.
                            if (
                                cell_role == "panel"
                                and not cell_name
                                and not cell_value
                                and int(cell_ctx.childrenCount) > 0
                            ):
                                child_limit = min(int(cell_ctx.childrenCount), 4)
                                child_info_buf = AccessibleContextInfo()
                                for ci in range(child_limit):
                                    sub_ac = int(
                                        dll.getAccessibleChildFromContext(
                                            VMID(vm_id),
                                            AccessibleContext(cell_ac),
                                            ctypes.c_int32(ci),
                                        )
                                    )
                                    if not sub_ac:
                                        continue
                                    try:
                                        sub_ctx = self._get_context_info(
                                            vm_id, sub_ac, child_info_buf
                                        )
                                        if sub_ctx is None:
                                            continue
                                        sub_role = self._parse_role(sub_ctx)
                                        sub_states = set(self._parse_states(sub_ctx))
                                        sub_name = sub_ctx.name.strip() or sub_ctx.description.strip()
                                        if sub_role in {"radio button", "check box", "toggle button"}:
                                            cell_role = sub_role
                                            checked_state = (
                                                "true"
                                                if ("checked" in sub_states or "selected" in sub_states)
                                                else "false"
                                            )
                                            if sub_name and not cell_name:
                                                cell_name = sub_name
                                            for st in ("checked", "selected", "enabled"):
                                                if st in sub_states and st not in cell_states_set:
                                                    cell_states.append(st)
                                                    cell_states_set.add(st)
                                        elif sub_name and not cell_name:
                                            cell_name = sub_name
                                            if sub_role == "label":
                                                cell_role = "label"
                                    finally:
                                        if sub_ac not in cell_exclude and sub_ac != cell_ac:
                                            self._release_object(vm_id, sub_ac)

                            # Table row/cell selection (distinct from checkbox checked state)
                            if bool(cell_info_buf.isSelected) and "selected" not in cell_states_set:
                                cell_states.append("selected")

                            cell_actions: list[str] = []
                            if collect_elements and (
                                cell_ctx.accessibleAction
                                or (cell_ctx.accessibleInterfaces & C_ACCESSIBLE_ACTION_INTERFACE)
                            ):
                                raw_actions = self._get_actions(vm_id, cell_ac, actions_buf)
                                if cell_role in ("text", "password text"):
                                    cell_actions = [
                                        a
                                        for a in raw_actions
                                        if a.lower() in {"click", "activate", "notify-field-accept"}
                                    ]
                                else:
                                    cell_actions = raw_actions

                            raw_rect = Rect(
                                int(cell_ctx.x),
                                int(cell_ctx.y),
                                int(cell_ctx.width),
                                int(cell_ctx.height),
                            )
                            raw_rect_valid = (
                                raw_rect.is_valid and raw_rect.x != -1 and raw_rect.y != -1
                            )

                            row_cells.append(
                                _RawTableCell(
                                    row=r,
                                    col=c,
                                    index=int(cell_info_buf.index),
                                    row_extent=max(1, int(cell_info_buf.rowExtent)),
                                    col_extent=max(1, int(cell_info_buf.columnExtent)),
                                    name=cell_name,
                                    description=cell_desc,
                                    value=cell_value,
                                    role=cell_role,
                                    states=cell_states,
                                    actions=cell_actions,
                                    checked_state=checked_state,
                                    raw_rect=raw_rect,
                                    raw_rect_valid=raw_rect_valid,
                                )
                            )
                            total_cells_read += 1
                        finally:
                            if cell_ac and cell_ac not in cell_exclude:
                                self._release_object(vm_id, cell_ac)

                    if row_cells:
                        raw_rows.append(row_cells)
                        consecutive_empty_rows = 0
                    elif not hit_budget:
                        consecutive_empty_rows += 1
                        if total_cells_read == 0 and consecutive_empty_rows >= 3 and rows_to_read > 3:
                            _add_t_reason("table_cell_api_unavailable")
                            break
                    if hit_budget:
                        break
        finally:
            self._release_table_info(vm_id, tinfo, exclude={table_ac})

        # 4. Pure-Python geometry derivation and snapshot / UIElement construction
        body_top = table_rect.y
        body_height = table_rect.height
        if table_rect.is_valid and header_rects:
            hdr_min_y = min(hr.y for hr in header_rects)
            hdr_max_bottom = max(hr.bottom for hr in header_rects)
            hdr_max_h = max(hr.height for hr in header_rects)
            # If header sits inside table_rect (top strip), start body below header.
            if (
                hdr_min_y >= table_rect.y - 2
                and hdr_max_bottom < table_rect.bottom
                and hdr_min_y < table_rect.y + hdr_max_h
            ):
                body_top = max(table_rect.y, hdr_max_bottom)
                body_height = max(1, table_rect.bottom - body_top)

        observed_col_spans: dict[int, tuple[int, int]] = {}
        observed_row_spans: dict[int, tuple[int, int]] = {}
        for row_cells in raw_rows:
            for cell in row_cells:
                if cell.raw_rect_valid:
                    if cell.col not in observed_col_spans and cell.col_extent <= 1:
                        observed_col_spans[cell.col] = (cell.raw_rect.x, cell.raw_rect.width)
                    if cell.row not in observed_row_spans and cell.row_extent <= 1:
                        observed_row_spans[cell.row] = (cell.raw_rect.y, cell.raw_rect.height)

        if 0 in observed_row_spans:
            first_y, first_h = observed_row_spans[0]
            default_row_h = max(16, first_h)
            row_base_y = first_y
            if 1 in observed_row_spans and observed_row_spans[1][0] > first_y:
                row_stride = observed_row_spans[1][0] - first_y
            else:
                row_stride = default_row_h
        else:
            visible_rows = max(1, row_count)
            if table_rect.is_valid and body_height > 0:
                raw_h = body_height // visible_rows
                # Guard against JTable.setFillsViewportHeight(true) sparse tables.
                default_row_h = 24 if raw_h > 64 else max(16, raw_h)
            else:
                default_row_h = 20
            row_base_y = body_top
            row_stride = default_row_h

        def _col_span(col_idx: int) -> tuple[int, int]:
            if col_idx < len(col_header_spans):
                span = col_header_spans[col_idx]
                if span is not None:
                    return span
            if col_idx in observed_col_spans:
                return observed_col_spans[col_idx]
            if table_rect.is_valid and col_count > 0:
                x1 = table_rect.x + round(col_idx * table_rect.width / col_count)
                x2 = table_rect.x + round((col_idx + 1) * table_rect.width / col_count)
                return x1, max(1, x2 - x1)
            return 0, 0

        snapshot_rows: list[list[dict[str, Any]]] = []
        cell_elements: list[UIElement] = []
        has_scope = scope_rect is not None and scope_rect.is_valid

        for row_cells in raw_rows:
            r_idx = row_cells[0].row
            row_label = row_headers[r_idx] if r_idx < len(row_headers) else ""
            if not row_label:
                for c_item in row_cells:
                    if c_item.col == 0:
                        candidate = c_item.name or c_item.value or c_item.description
                        if candidate and candidate.lower() not in {"true", "false"}:
                            row_label = candidate
                        break
            if not row_label:
                for c_item in row_cells:
                    candidate = c_item.name or c_item.value
                    if candidate and candidate.lower() not in {"true", "false"}:
                        row_label = candidate
                        break
            if not row_label:
                for c_item in row_cells:
                    candidate = c_item.name or c_item.value or c_item.description
                    if candidate:
                        row_label = candidate
                        break

            row_dicts: list[dict[str, Any]] = []
            for cell in row_cells:
                if cell.raw_rect_valid:
                    cell_rect = cell.raw_rect
                    rect_derived = False
                else:
                    cx, cw = _col_span(cell.col)
                    if cell.col_extent > 1 and col_count > 0:
                        end_col = min(col_count - 1, cell.col + cell.col_extent - 1)
                        ex, ew = _col_span(end_col)
                        if ew > 0:
                            cw = max(cw, (ex + ew) - cx)
                    if cell.row in observed_row_spans:
                        cy, ch = observed_row_spans[cell.row]
                    else:
                        cy = row_base_y + cell.row * row_stride
                        ch = default_row_h
                    if cell.row_extent > 1:
                        ch = ch * cell.row_extent
                    cell_rect = Rect(cx, cy, cw, ch) if (cw > 0 and ch > 0) else Rect(0, 0, 0, 0)
                    rect_derived = True

                col_header = headers[cell.col] if cell.col < len(headers) else ""
                checked_val: bool | None = (
                    True
                    if cell.checked_state == "true"
                    else (False if cell.checked_state == "false" else None)
                )
                norm_bbox = cell_rect.to_normalized(ref_window_rect)

                row_dicts.append(
                    {
                        "row": cell.row,
                        "col": cell.col,
                        "col_header": col_header,
                        "row_label": row_label,
                        "name": cell.name,
                        "value": cell.value,
                        "role": cell.role,
                        "checked": checked_val,
                        "checked_state": cell.checked_state,
                        "states": list(cell.states),
                        "screen_rect": cell_rect.to_dict(),
                        "norm_bbox": norm_bbox,
                        "rect_derived": rect_derived,
                    }
                )

                if collect_elements and cell_rect.is_valid:
                    has_signal = bool(
                        cell.name
                        or cell.value
                        or cell.actions
                        or cell.checked_state != "unknown"
                        or cell.role in _KEEP_WHEN_UNNAMED_ROLES
                    )
                    if not has_signal:
                        continue
                    if ref_window_rect.is_valid and cell_rect.intersect(ref_window_rect).area <= 0:
                        continue
                    if (
                        rect_derived
                        and table_rect.is_valid
                        and cell_rect.intersect(table_rect).area <= 0
                    ):
                        continue
                    if (
                        has_scope
                        and scope_rect is not None
                        and cell_rect.intersect(scope_rect).area <= 0
                    ):
                        continue

                    if cell.name:
                        elem_name = cell.name
                    elif row_label and col_header:
                        elem_name = f"{row_label} [{col_header}]"
                    else:
                        elem_name = row_label or col_header

                    cell_idx = cell.index if cell.index >= 0 else (cell.row * col_count + cell.col)
                    cell_jab_path = (
                        [*table_path, cell_idx] if (table_path or table_depth == 0) else []
                    )

                    elem = UIElement(
                        ref="",
                        source="jab",
                        role=cell.role,
                        name=elem_name,
                        description=cell.description,
                        value=cell.value,
                        states=list(cell.states),
                        actions=list(cell.actions),
                        screen_rect=cell_rect,
                        window_rect=cell_rect.relative_to(ref_window_rect),
                        norm_rect=norm_bbox,
                        depth=table_depth + 1,
                        hwnd=hwnd,
                        jab_path=cell_jab_path,
                        row_index=cell.row,
                        col_index=cell.col,
                        col_header=col_header,
                        row_label=row_label,
                        rect_derived=rect_derived,
                        checked_state=cell.checked_state,
                    )
                    if interactive_only and not elem.is_interactive:
                        continue
                    cell_elements.append(elem)

            snapshot_rows.append(row_dicts)

        snapshot = TableSnapshot(
            hwnd=hwnd,
            jab_path=list(table_path),
            table_rect=table_rect,
            row_count=row_count,
            col_count=col_count,
            headers=headers,
            rows=snapshot_rows,
            truncated=bool(truncation_reasons),
            truncation_reason=", ".join(truncation_reasons),
        )
        return snapshot, cell_elements

    def _read_combo_items_sta(
        self,
        hwnd: int,
        combo_path: list[int],
        max_items: int,
        cancel_event: threading.Event | None = None,
    ) -> ComboSnapshot | None:
        root = self._get_root_context(hwnd)
        if root is None:
            return None
        vm_id, root_ac = root
        try:
            dll = self._require_dll()
            combo_ac, owns_combo = self._resolve_path(vm_id, root_ac, combo_path)
            if not combo_ac:
                return None

            try:
                info_buf = AccessibleContextInfo()
                text_info_buf = AccessibleTextInfo()
                text_buf = ctypes.create_unicode_buffer(MAX_TEXT_VALUE_CHARS + 2)
                val_buf = ctypes.create_unicode_buffer(SHORT_STRING_SIZE + 1)

                combo_info = self._get_context_info(vm_id, combo_ac, info_buf)
                if combo_info is None:
                    return None

                combo_role = self._parse_role(combo_info)
                combo_name = combo_info.name.strip()
                combo_children_count = max(0, int(combo_info.childrenCount))
                selected = self._extract_value(
                    vm_id=vm_id,
                    ac=combo_ac,
                    info=combo_info,
                    role=combo_role,
                    name=combo_name,
                    text_info_buf=text_info_buf,
                    text_buf=text_buf,
                    val_buf=val_buf,
                )

                items: list[str] = []
                truncated = False
                found_list = False
                direct_items: list[str] = []
                direct_truncated = False

                combo_queue: deque[tuple[int, int]] = deque()
                current_ac = 0
                enqueued_containers = 0
                deadline = time.monotonic() + (_WALK_TREE_TIMEOUT_S - 1.0)

                def _read_item_label(item_ac: int, item_info: AccessibleContextInfo) -> str:
                    label = item_info.name.strip()
                    if label:
                        return label
                    item_role = self._parse_role(item_info)
                    val = self._extract_value(
                        vm_id=vm_id,
                        ac=item_ac,
                        info=item_info,
                        role=item_role,
                        name=label,
                        text_info_buf=text_info_buf,
                        text_buf=text_buf,
                        val_buf=val_buf,
                    )
                    if val:
                        return val
                    return item_info.description.strip()

                try:
                    # Seed with direct children of combo_ac (do NOT push combo_ac itself)
                    direct_cap = min(combo_children_count, max_items + 8)
                    if combo_children_count > direct_cap:
                        direct_truncated = True
                    for idx in range(direct_cap):
                        if cancel_event is not None and cancel_event.is_set():
                            break
                        child_ac = int(
                            dll.getAccessibleChildFromContext(
                                VMID(vm_id),
                                AccessibleContext(combo_ac),
                                ctypes.c_int32(idx),
                            )
                        )
                        if child_ac:
                            combo_queue.append((child_ac, 1))
                            enqueued_containers += 1

                    while combo_queue and not found_list:
                        if cancel_event is not None and cancel_event.is_set():
                            break
                        if time.monotonic() >= deadline:
                            truncated = True
                            break

                        current_ac, depth = combo_queue.popleft()
                        try:
                            c_info = self._get_context_info(vm_id, current_ac, info_buf)
                            if c_info is None:
                                continue

                            c_role = self._parse_role(c_info)
                            c_states_set = set(self._parse_states(c_info))
                            c_count = max(0, int(c_info.childrenCount))

                            # Editable JComboBox text editor child can supply current selected value
                            if c_role in {"text", "editbar"} and not selected:
                                editor_val = self._extract_value(
                                    vm_id=vm_id,
                                    ac=current_ac,
                                    info=c_info,
                                    role=c_role,
                                    name=c_info.name.strip(),
                                    text_info_buf=text_info_buf,
                                    text_buf=text_buf,
                                    val_buf=val_buf,
                                )
                                if editor_val:
                                    selected = editor_val
                                continue

                            if c_role in {"push button", "scroll bar"}:
                                continue

                            # Canonical JComboBox popup JList (even when closed / not showing)
                            if c_role == "list":
                                found_list = True
                                if (
                                    not selected
                                    and (
                                        c_info.accessibleSelection
                                        or bool(
                                            c_info.accessibleInterfaces
                                            & C_ACCESSIBLE_SELECTION_INTERFACE
                                        )
                                    )
                                    and self._has_selection_api
                                ):
                                    sel_count = int(
                                        dll.getAccessibleSelectionCountFromContext(
                                            VMID(vm_id), AccessibleContext(current_ac)
                                        )
                                    )
                                    if sel_count > 0:
                                        sel_ac = int(
                                            dll.getAccessibleSelectionFromContext(
                                                VMID(vm_id), AccessibleContext(current_ac), 0
                                            )
                                        )
                                        if sel_ac:
                                            try:
                                                sel_info = self._get_context_info(
                                                    vm_id, sel_ac, info_buf
                                                )
                                                if sel_info is not None:
                                                    selected = _read_item_label(sel_ac, sel_info)
                                            finally:
                                                if sel_ac not in {combo_ac, current_ac}:
                                                    self._release_object(vm_id, sel_ac)

                                list_limit = min(c_count, max_items)
                                if c_count > list_limit:
                                    truncated = True

                                for i in range(list_limit):
                                    if cancel_event is not None and cancel_event.is_set():
                                        truncated = True
                                        break
                                    if time.monotonic() >= deadline:
                                        truncated = True
                                        break
                                    if i > 0 and i % 32 == 0:
                                        self._pump_messages()

                                    item_ac = int(
                                        dll.getAccessibleChildFromContext(
                                            VMID(vm_id),
                                            AccessibleContext(current_ac),
                                            ctypes.c_int32(i),
                                        )
                                    )
                                    if not item_ac:
                                        continue
                                    try:
                                        item_info = self._get_context_info(vm_id, item_ac, info_buf)
                                        if item_info is None:
                                            continue
                                        label = _read_item_label(item_ac, item_info)
                                        if label:
                                            items.append(label)
                                            if (
                                                not selected
                                                and "selected" in set(self._parse_states(item_info))
                                            ):
                                                selected = label
                                    finally:
                                        if item_ac not in {combo_ac, current_ac}:
                                            self._release_object(vm_id, item_ac)
                                break

                            # Fallback for combo popups exposing menu/list items directly
                            if c_role in {"list item", "menu item"}:
                                label = _read_item_label(current_ac, c_info)
                                if label:
                                    if len(direct_items) < max_items:
                                        direct_items.append(label)
                                    else:
                                        direct_truncated = True
                                    if not selected and "selected" in c_states_set:
                                        selected = label
                                continue

                            # Descend into popup/scrollpane/viewport/panel even when NOT showing
                            if (
                                c_role in _COMBO_DESCENT_ROLES
                                and depth < _COMBO_SEARCH_MAX_DEPTH
                                and c_count > 0
                                and enqueued_containers < _COMBO_SEARCH_MAX_NODES
                            ):
                                budget = min(
                                    c_count,
                                    _COMBO_SEARCH_MAX_NODES - enqueued_containers,
                                )
                                for idx in range(budget):
                                    if cancel_event is not None and cancel_event.is_set():
                                        break
                                    sub_ac = int(
                                        dll.getAccessibleChildFromContext(
                                            VMID(vm_id),
                                            AccessibleContext(current_ac),
                                            ctypes.c_int32(idx),
                                        )
                                    )
                                    if sub_ac:
                                        combo_queue.append((sub_ac, depth + 1))
                                        enqueued_containers += 1
                        finally:
                            if current_ac and current_ac != combo_ac:
                                self._release_object(vm_id, current_ac)
                            current_ac = 0
                finally:
                    if current_ac and current_ac != combo_ac:
                        self._release_object(vm_id, current_ac)
                    while combo_queue:
                        leftover_ac, _ = combo_queue.popleft()
                        if leftover_ac and leftover_ac != combo_ac:
                            self._release_object(vm_id, leftover_ac)

                if not found_list and direct_items:
                    items = direct_items
                    truncated = truncated or direct_truncated

                return ComboSnapshot(
                    hwnd=hwnd,
                    jab_path=list(combo_path),
                    name=combo_name,
                    selected=selected,
                    items=items,
                    truncated=truncated,
                )
            finally:
                if owns_combo:
                    self._release_object(vm_id, combo_ac)
        finally:
            self._release_object(vm_id, root_ac)

    def _get_focused_element_sta(
        self,
        hwnd: int,
        ref_window_rect: Rect,
    ) -> UIElement | None:
        dll = self._require_dll()
        vm_id = VMID(0)
        focus_ac = AccessibleContext(0)
        ok = bool(
            dll.getAccessibleContextWithFocus(
                wintypes.HWND(hwnd),
                ctypes.byref(vm_id),
                ctypes.byref(focus_ac),
            )
        )
        if not ok or not focus_ac.value:
            if focus_ac.value:
                self._release_object(int(vm_id.value), int(focus_ac.value))
            return None

        focus_vm_id = int(vm_id.value)
        focus_handle = int(focus_ac.value)
        try:
            info = self._get_context_info(focus_vm_id, focus_handle)
            if info is None:
                return None

            resolved_path: list[int] = []
            root = self._get_root_context(hwnd)
            if root is not None:
                root_vm_id, root_ac = root
                try:
                    if root_vm_id == focus_vm_id:
                        jab_path = self._build_path_to_ancestor(
                            focus_vm_id, root_ac, focus_handle, max_hops=40
                        )
                        if jab_path is not None:
                            resolved_path = jab_path
                finally:
                    if root_ac and (root_ac != focus_handle or root_vm_id != focus_vm_id):
                        self._release_object(root_vm_id, root_ac)

            return self._build_element(
                vm_id=focus_vm_id,
                ac=focus_handle,
                info=info,
                hwnd=hwnd,
                ref_window_rect=ref_window_rect,
                depth=len(resolved_path),
                jab_path=resolved_path,
                actions_buf=AccessibleActions(),
                text_info_buf=AccessibleTextInfo(),
                text_buf=ctypes.create_unicode_buffer(MAX_TEXT_VALUE_CHARS + 2),
                val_buf=ctypes.create_unicode_buffer(SHORT_STRING_SIZE + 1),
            )
        finally:
            self._release_object(focus_vm_id, focus_handle)

    def _get_element_at_sta(
        self,
        hwnd: int,
        screen_x: int,
        screen_y: int,
        ref_window_rect: Rect,
    ) -> UIElement | None:
        root = self._get_root_context(hwnd)
        if root is None:
            return None
        vm_id, root_ac = root
        try:
            dll = self._require_dll()
            hit_ac = AccessibleContext(0)
            ok = bool(
                dll.getAccessibleContextAt(
                    VMID(vm_id),
                    AccessibleContext(root_ac),
                    ctypes.c_int32(screen_x),
                    ctypes.c_int32(screen_y),
                    ctypes.byref(hit_ac),
                )
            )
            if not ok or not hit_ac.value:
                if hit_ac.value:
                    self._release_object(vm_id, int(hit_ac.value))
                return None

            hit_handle = int(hit_ac.value)
            try:
                info = self._get_context_info(vm_id, hit_handle)
                if info is None:
                    return None
                jab_path = self._build_path_to_ancestor(vm_id, root_ac, hit_handle, max_hops=40)
                resolved_path = jab_path if jab_path is not None else []
                return self._build_element(
                    vm_id=vm_id,
                    ac=hit_handle,
                    info=info,
                    hwnd=hwnd,
                    ref_window_rect=ref_window_rect,
                    depth=len(resolved_path),
                    jab_path=resolved_path,
                    actions_buf=AccessibleActions(),
                    text_info_buf=AccessibleTextInfo(),
                    text_buf=ctypes.create_unicode_buffer(MAX_TEXT_VALUE_CHARS + 2),
                    val_buf=ctypes.create_unicode_buffer(SHORT_STRING_SIZE + 1),
                )
            finally:
                self._release_object(vm_id, hit_handle)
        finally:
            self._release_object(vm_id, root_ac)

    def _do_action_sta(
        self,
        hwnd: int,
        jab_path: list[int],
        action_name: str,
        expected_name: str,
        cancel_event: threading.Event | None = None,
    ) -> tuple[bool, str]:
        if cancel_event is not None and cancel_event.is_set():
            return False, "JAB do_action cancelled before execution."
        root = self._get_root_context(hwnd)
        if root is None:
            return False, f"Could not obtain AccessibleContext for HWND {hwnd}."
        vm_id, root_ac = root
        try:
            target_ac, owns_target = self._resolve_path(vm_id, root_ac, jab_path)
            if not target_ac:
                return False, f"Could not resolve JAB path {jab_path} in HWND {hwnd}."
            try:
                info = self._get_context_info(vm_id, target_ac)
                if info is None:
                    return False, f"Failed to query AccessibleContextInfo at path {jab_path}."

                ok_name, name_err = self._verify_expected_name(info, expected_name)
                if not ok_name:
                    return False, name_err

                role = self._parse_role(info)
                name = info.name.strip()
                available = self._get_actions(vm_id, target_ac)

                requested = (action_name or "click").strip()
                chosen = ""
                if available:
                    by_lower = {a.lower(): a for a in available}
                    if requested.lower() in by_lower:
                        chosen = by_lower[requested.lower()]
                    elif requested.lower() == "click":
                        if len(available) == 1:
                            chosen = available[0]
                        else:
                            for candidate in _DEFAULT_CLICK_FALLBACK_ORDER:
                                if candidate in by_lower:
                                    chosen = by_lower[candidate]
                                    break
                    if not chosen:
                        return (
                            False,
                            f"Action {requested!r} is not supported on {role!r} {name!r}; "
                            f"available actions: {available}",
                        )
                else:
                    if not info.accessibleAction and not (
                        info.accessibleInterfaces & C_ACCESSIBLE_ACTION_INTERFACE
                    ):
                        return (
                            False,
                            f"Element {role!r} {name!r} does not support AccessibleAction.",
                        )
                    chosen = requested

                if cancel_event is not None and cancel_event.is_set():
                    return False, "JAB do_action cancelled before invoking action."

                dll = self._require_dll()
                todo = AccessibleActionsToDo()
                todo.actionsCount = 1
                todo.actions[0].name = chosen[: SHORT_STRING_SIZE - 1]
                failure_idx = ctypes.c_int32(-1)
                ok = bool(
                    dll.doAccessibleActions(
                        VMID(vm_id),
                        AccessibleContext(target_ac),
                        ctypes.byref(todo),
                        ctypes.byref(failure_idx),
                    )
                )
                if ok:
                    return True, f"Performed JAB action {chosen!r} on {role} {name!r}."
                return (
                    False,
                    f"JAB doAccessibleActions({chosen!r}) failed "
                    f"(failure_index={failure_idx.value}) on {role} {name!r}.",
                )
            finally:
                if owns_target:
                    self._release_object(vm_id, target_ac)
        finally:
            self._release_object(vm_id, root_ac)

    def _set_text_sta(
        self,
        hwnd: int,
        jab_path: list[int],
        text: str,
        expected_name: str,
        cancel_event: threading.Event | None = None,
    ) -> tuple[bool, str]:
        if cancel_event is not None and cancel_event.is_set():
            return False, "JAB set_text cancelled before execution."
        root = self._get_root_context(hwnd)
        if root is None:
            return False, f"Could not obtain AccessibleContext for HWND {hwnd}."
        vm_id, root_ac = root
        try:
            target_ac, owns_target = self._resolve_path(vm_id, root_ac, jab_path)
            if not target_ac:
                return False, f"Could not resolve JAB path {jab_path} in HWND {hwnd}."
            try:
                info = self._get_context_info(vm_id, target_ac)
                if info is None:
                    return False, f"Failed to query AccessibleContextInfo at path {jab_path}."

                ok_name, name_err = self._verify_expected_name(info, expected_name)
                if not ok_name:
                    return False, name_err

                role = self._parse_role(info)
                name = info.name.strip()
                states = set(self._parse_states(info))

                if cancel_event is not None and cancel_event.is_set():
                    return False, "JAB set_text cancelled before setting text."

                dll = self._require_dll()
                ok = bool(
                    dll.setTextContents(
                        VMID(vm_id),
                        AccessibleContext(target_ac),
                        text,
                    )
                )
                if ok:
                    return True, f"Set text on {role} {name!r} ({len(text)} chars)."
                editable_hint = "" if "editable" in states else " (element is not editable)"
                return False, f"JAB setTextContents failed on {role} {name!r}{editable_hint}."
            finally:
                if owns_target:
                    self._release_object(vm_id, target_ac)
        finally:
            self._release_object(vm_id, root_ac)

    def _request_focus_sta(
        self,
        hwnd: int,
        jab_path: list[int],
        cancel_event: threading.Event | None = None,
    ) -> tuple[bool, str]:
        if cancel_event is not None and cancel_event.is_set():
            return False, "JAB request_focus cancelled before execution."
        root = self._get_root_context(hwnd)
        if root is None:
            return False, f"Could not obtain AccessibleContext for HWND {hwnd}."
        vm_id, root_ac = root
        try:
            target_ac, owns_target = self._resolve_path(vm_id, root_ac, jab_path)
            if not target_ac:
                return False, f"Could not resolve JAB path {jab_path} in HWND {hwnd}."
            try:
                info = self._get_context_info(vm_id, target_ac)
                role = self._parse_role(info) if info is not None else "unknown"
                name = info.name.strip() if info is not None else ""

                if cancel_event is not None and cancel_event.is_set():
                    return False, "JAB request_focus cancelled before requesting focus."

                dll = self._require_dll()
                ok = bool(dll.requestFocus(VMID(vm_id), AccessibleContext(target_ac)))
                if ok:
                    return True, f"Requested focus on {role} {name!r}."
                return False, f"JAB requestFocus failed on {role} {name!r}."
            finally:
                if owns_target:
                    self._release_object(vm_id, target_ac)
        finally:
            self._release_object(vm_id, root_ac)
