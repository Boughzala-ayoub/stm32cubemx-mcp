"""Win32 window management, process launch, DPI awareness, and SendInput backend."""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

from .config import discover_cubemx_installation
from .models import MouseButton, Rect, ScrollDirection, WindowInfo

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Win32 constants
# ---------------------------------------------------------------------------

# DPI awareness
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
PROCESS_PER_MONITOR_DPI_AWARE = 2
MDT_EFFECTIVE_DPI = 0
ERROR_ACCESS_DENIED = 5

# System metrics (virtual screen)
SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# ShowWindow commands
SW_SHOW = 5
SW_MINIMIZE = 6
SW_MAXIMIZE = 3
SW_RESTORE = 9

# SetWindowPos flags & special HWNDs
HWND_TOPMOST = ctypes.c_void_p(-1)
HWND_NOTOPMOST = ctypes.c_void_p(-2)
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

# Window messages & foreground helpers
WM_CLOSE = 0x0010
ASFW_ANY = 0xFFFFFFFF

# Monitor flags
MONITORINFOF_PRIMARY = 0x00000001

# Process access / NtQueryInformationProcess
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_COMMAND_LINE_INFORMATION = 60
STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
STATUS_BUFFER_TOO_SMALL = 0xC0000023
STATUS_BUFFER_OVERFLOW = 0x80000005

# SendInput types
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

# Mouse input flags
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
WHEEL_DELTA = 120

# Keyboard input flags
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008
MAPVK_VK_TO_VSC = 0

# Java AWT / Swing window classes & process names
_AWT_CLASSES = frozenset({"SunAwtFrame", "SunAwtDialog", "SunAwtWindow"})
_CUBEMX_PROCESS_NAMES = frozenset({"javaw.exe", "java.exe", "stm32cubemx.exe"})
_JAB_JVM_FLAG = "-Djavax.accessibility.assistive_technologies=com.sun.java.accessibility.AccessBridge"

# ---------------------------------------------------------------------------
# 64-bit safe ctypes structures for Win32 SendInput & system queries
# ---------------------------------------------------------------------------

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    """Win32 MOUSEINPUT structure (32 bytes on x64)."""

    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    """Win32 KEYBDINPUT structure (24 bytes on x64)."""

    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    """Win32 HARDWAREINPUT structure (8 bytes)."""

    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    """Win32 INPUT structure (exact sizeof == 40 on 64-bit Windows, 28 on 32-bit)."""

    _anonymous_ = ("u",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", _INPUT_UNION),
    ]


class MONITORINFOEXW(ctypes.Structure):
    """Win32 MONITORINFOEXW structure for EnumDisplayMonitors."""

    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


class UNICODE_STRING(ctypes.Structure):
    """Native NT UNICODE_STRING structure for ProcessCommandLineInformation."""

    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", ctypes.c_void_p),
    ]


# ---------------------------------------------------------------------------
# Private Win32 DLL bindings (isolated from global ctypes.windll prototypes)
# ---------------------------------------------------------------------------

_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL,
    wintypes.HMONITOR,
    wintypes.HDC,
    ctypes.POINTER(wintypes.RECT),
    wintypes.LPARAM,
)

_user32: ctypes.WinDLL | None = None
_kernel32: ctypes.WinDLL | None = None
_shcore: ctypes.WinDLL | None = None
_ntdll: ctypes.WinDLL | None = None

if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        _shcore = ctypes.WinDLL("shcore", use_last_error=True)
    except OSError:
        _shcore = None
    try:
        _ntdll = ctypes.WinDLL("ntdll")
    except OSError:
        _ntdll = None

    # Configure exact prototypes to keep 64-bit handle & pointer handling safe
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int

    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL

    _user32.EnumDisplayMonitors.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        _MONITORENUMPROC,
        wintypes.LPARAM,
    ]
    _user32.EnumDisplayMonitors.restype = wintypes.BOOL

    _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL

    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsWindow.restype = wintypes.BOOL

    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL

    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL

    _user32.IsZoomed.argtypes = [wintypes.HWND]
    _user32.IsZoomed.restype = wintypes.BOOL

    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND

    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int

    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int

    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int

    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL

    _user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetClientRect.restype = wintypes.BOOL

    _user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    _user32.ClientToScreen.restype = wintypes.BOOL

    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL

    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.BringWindowToTop.restype = wintypes.BOOL

    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL

    _user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
    _user32.AllowSetForegroundWindow.restype = wintypes.BOOL

    _user32.SetFocus.argtypes = [wintypes.HWND]
    _user32.SetFocus.restype = wintypes.HWND

    _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    _user32.AttachThreadInput.restype = wintypes.BOOL

    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL

    _user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    _user32.PostMessageW.restype = wintypes.BOOL

    _user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    _user32.SendInput.restype = wintypes.UINT

    _user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
    _user32.MapVirtualKeyW.restype = wintypes.UINT

    _user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
    _user32.VkKeyScanW.restype = ctypes.c_short

    _user32.SetProcessDPIAware.argtypes = []
    _user32.SetProcessDPIAware.restype = wintypes.BOOL

    if hasattr(_user32, "SetProcessDpiAwarenessContext"):
        _user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        _user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL

    if hasattr(_user32, "GetDpiForWindow"):
        _user32.GetDpiForWindow.argtypes = [wintypes.HWND]
        _user32.GetDpiForWindow.restype = wintypes.UINT

    _kernel32.GetCurrentThreadId.argtypes = []
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    if _shcore is not None:
        if hasattr(_shcore, "SetProcessDpiAwareness"):
            _shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
            _shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        if hasattr(_shcore, "GetDpiForMonitor"):
            _shcore.GetDpiForMonitor.argtypes = [
                wintypes.HMONITOR,
                ctypes.c_int,
                ctypes.POINTER(wintypes.UINT),
                ctypes.POINTER(wintypes.UINT),
            ]
            _shcore.GetDpiForMonitor.restype = ctypes.c_long

    if _ntdll is not None and hasattr(_ntdll, "NtQueryInformationProcess"):
        _ntdll.NtQueryInformationProcess.argtypes = [
            wintypes.HANDLE,
            wintypes.ULONG,
            ctypes.c_void_p,
            wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG),
        ]
        _ntdll.NtQueryInformationProcess.restype = ctypes.c_long


# ---------------------------------------------------------------------------
# Virtual Key mapping (key name -> (vk_code, is_extended))
# ---------------------------------------------------------------------------

def _build_vk_map() -> dict[str, tuple[int, bool]]:
    vk_map: dict[str, tuple[int, bool]] = {
        # Modifiers
        "ctrl": (0x11, False),
        "control": (0x11, False),
        "lctrl": (0xA2, False),
        "left_ctrl": (0xA2, False),
        "rctrl": (0xA3, True),
        "right_ctrl": (0xA3, True),
        "alt": (0x12, False),
        "menu": (0x12, False),
        "lalt": (0xA4, False),
        "left_alt": (0xA4, False),
        "ralt": (0xA5, True),
        "right_alt": (0xA5, True),
        "shift": (0x10, False),
        "lshift": (0xA0, False),
        "left_shift": (0xA0, False),
        "rshift": (0xA1, False),
        "right_shift": (0xA1, False),
        "win": (0x5B, True),
        "windows": (0x5B, True),
        "meta": (0x5B, True),
        "super": (0x5B, True),
        "cmd": (0x5B, True),
        "lwin": (0x5B, True),
        "rwin": (0x5C, True),
        # Editing / Control
        "enter": (0x0D, False),
        "return": (0x0D, False),
        "esc": (0x1B, False),
        "escape": (0x1B, False),
        "tab": (0x09, False),
        "backspace": (0x08, False),
        "bksp": (0x08, False),
        "bs": (0x08, False),
        "delete": (0x2E, True),
        "del": (0x2E, True),
        "insert": (0x2D, True),
        "ins": (0x2D, True),
        "space": (0x20, False),
        "spacebar": (0x20, False),
        " ": (0x20, False),
        # Navigation (extended keys on Windows)
        "up": (0x26, True),
        "arrowup": (0x26, True),
        "down": (0x28, True),
        "arrowdown": (0x28, True),
        "left": (0x25, True),
        "arrowleft": (0x25, True),
        "right": (0x27, True),
        "arrowright": (0x27, True),
        "home": (0x24, True),
        "end": (0x23, True),
        "pageup": (0x21, True),
        "pgup": (0x21, True),
        "page_up": (0x21, True),
        "prior": (0x21, True),
        "pagedown": (0x22, True),
        "pgdn": (0x22, True),
        "page_down": (0x22, True),
        "next": (0x22, True),
        # System / Lock keys
        "capslock": (0x14, False),
        "caps_lock": (0x14, False),
        "numlock": (0x90, True),
        "num_lock": (0x90, True),
        "scrolllock": (0x91, False),
        "scroll_lock": (0x91, False),
        "printscreen": (0x2C, True),
        "prtsc": (0x2C, True),
        "snapshot": (0x2C, True),
        "pause": (0x13, False),
        "break": (0x13, False),
        "apps": (0x5D, True),
        "contextmenu": (0x5D, True),
        "context_menu": (0x5D, True),
        # Punctuation (US OEM VK codes)
        "-": (0xBD, False),
        "minus": (0xBD, False),
        "hyphen": (0xBD, False),
        "=": (0xBB, False),
        "equals": (0xBB, False),
        "equal": (0xBB, False),
        "+": (0xBB, False),
        "plus": (0xBB, False),
        "[": (0xDB, False),
        "lbracket": (0xDB, False),
        "]": (0xDD, False),
        "rbracket": (0xDD, False),
        "\\": (0xDC, False),
        "backslash": (0xDC, False),
        ";": (0xBA, False),
        "semicolon": (0xBA, False),
        "'": (0xDE, False),
        "quote": (0xDE, False),
        "apostrophe": (0xDE, False),
        ",": (0xBC, False),
        "comma": (0xBC, False),
        ".": (0xBE, False),
        "period": (0xBE, False),
        "dot": (0xBE, False),
        "/": (0xBF, False),
        "slash": (0xBF, False),
        "`": (0xC0, False),
        "grave": (0xC0, False),
        "backtick": (0xC0, False),
        "tilde": (0xC0, False),
        # Numpad operators
        "add": (0x6B, False),
        "numpad+": (0x6B, False),
        "numpad_add": (0x6B, False),
        "subtract": (0x6D, False),
        "numpad-": (0x6D, False),
        "numpad_subtract": (0x6D, False),
        "multiply": (0x6A, False),
        "numpad*": (0x6A, False),
        "numpad_multiply": (0x6A, False),
        "divide": (0x6F, True),
        "numpad/": (0x6F, True),
        "numpad_divide": (0x6F, True),
        "decimal": (0x6E, False),
        "numpad_decimal": (0x6E, False),
    }

    # Function keys f1..f24
    for idx in range(1, 25):
        vk_map[f"f{idx}"] = (0x6F + idx, False)

    # Digits 0..9 and numpad 0..9
    for idx in range(10):
        vk_map[str(idx)] = (0x30 + idx, False)
        vk_map[f"num{idx}"] = (0x60 + idx, False)
        vk_map[f"numpad{idx}"] = (0x60 + idx, False)

    # Letters a..z
    for code in range(ord("a"), ord("z") + 1):
        vk_map[chr(code)] = (code - 32, False)

    return vk_map


VK_MAP: dict[str, tuple[int, bool]] = _build_vk_map()

_BUTTON_FLAGS: dict[MouseButton, tuple[int, int]] = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}

# ---------------------------------------------------------------------------
# DPI Awareness
# ---------------------------------------------------------------------------

_dpi_awareness_initialized = False


def enable_dpi_awareness() -> None:
    """Idempotently enable Per-Monitor DPI Awareness v2 on Windows.

    Falls back gracefully to ``shcore.SetProcessDpiAwareness(2)`` and then
    ``user32.SetProcessDPIAware()`` on older Windows versions.
    """
    global _dpi_awareness_initialized
    if _dpi_awareness_initialized or sys.platform != "win32" or _user32 is None:
        _dpi_awareness_initialized = True
        return

    # 1. Preferred: Per-Monitor DPI Aware v2 (Windows 10 1703+)
    if hasattr(_user32, "SetProcessDpiAwarenessContext"):
        try:
            ctypes.set_last_error(0)
            ok = _user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
            if ok:
                _dpi_awareness_initialized = True
                return
            err = ctypes.get_last_error()
            if err == ERROR_ACCESS_DENIED:
                # Process DPI awareness was already locked (e.g. manifest or earlier call)
                _dpi_awareness_initialized = True
                return
        except OSError:
            pass

    # 2. Fallback: Per-Monitor DPI Aware v1 (Windows 8.1+)
    if _shcore is not None and hasattr(_shcore, "SetProcessDpiAwareness"):
        try:
            hr = _shcore.SetProcessDpiAwareness(PROCESS_PER_MONITOR_DPI_AWARE)
            # S_OK (0) or E_ACCESSDENIED (0x80070005, signed -2147024891)
            if hr == 0 or (hr & 0xFFFFFFFF) == 0x80070005:
                _dpi_awareness_initialized = True
                return
        except OSError:
            pass

    # 3. Last resort: System DPI Aware (Windows Vista+)
    try:
        _user32.SetProcessDPIAware()
    except OSError:
        pass
    _dpi_awareness_initialized = True


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _require_win32() -> tuple[ctypes.WinDLL, ctypes.WinDLL]:
    if sys.platform != "win32" or _user32 is None or _kernel32 is None:
        raise RuntimeError("Win32Backend requires Windows (win32).")
    return _user32, _kernel32


def _normalize_path_lower(path: str) -> str:
    if not path:
        return ""
    try:
        return os.path.normcase(os.path.normpath(path))
    except OSError:
        return path.lower()


def _parse_l4j_ini_line(line: str) -> list[str]:
    """Tokenize a single Launch4j .l4j.ini line while preserving Windows backslashes.

    Handles space-separated module flags such as
    ``--add-exports java.desktop/sun.awt=ALL-UNNAMED`` as well as quoted values.
    """
    tokens: list[str] = []
    current: list[str] = []
    in_quotes = False
    for ch in line:
        if ch == '"':
            in_quotes = not in_quotes
        elif ch.isspace() and not in_quotes:
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(ch)
    if current:
        tokens.append("".join(current))
    return tokens


def _parse_l4j_ini(l4j_ini_path: str) -> list[str]:
    """Read JVM flags from STM32CubeMX.l4j.ini (ignoring blank and # comment lines)."""
    if not l4j_ini_path:
        return []
    path = Path(l4j_ini_path)
    if not path.is_file():
        return []

    flags: list[str] = []
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        logger.warning("Failed to read l4j ini %s: %s", l4j_ini_path, exc)
        return []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        flags.extend(_parse_l4j_ini_line(line))
    return flags


def _query_process_image_and_cmdline(pid: int) -> tuple[str, str]:
    """Return ``(exe_path, cmdline)`` for *pid* using fast Win32/NT calls (no WMI)."""
    if pid <= 0 or _kernel32 is None:
        return "", ""

    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return "", ""

    exe_path = ""
    cmdline = ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            exe_path = buf.value

        if _ntdll is not None and hasattr(_ntdll, "NtQueryInformationProcess"):
            buf_size = 4096
            for _ in range(2):
                raw_buf = ctypes.create_string_buffer(buf_size)
                ret_len = wintypes.ULONG(0)
                status = _ntdll.NtQueryInformationProcess(
                    handle,
                    PROCESS_COMMAND_LINE_INFORMATION,
                    raw_buf,
                    buf_size,
                    ctypes.byref(ret_len),
                )
                ustatus = status & 0xFFFFFFFF
                if ustatus == 0:
                    us = UNICODE_STRING.from_buffer(raw_buf)
                    if us.Buffer and us.Length > 0:
                        cmdline = ctypes.wstring_at(us.Buffer, us.Length // 2)
                    break
                if ustatus in (
                    STATUS_INFO_LENGTH_MISMATCH,
                    STATUS_BUFFER_TOO_SMALL,
                    STATUS_BUFFER_OVERFLOW,
                ) and ret_len.value > buf_size:
                    buf_size = min(ret_len.value + 64, 65536)
                    continue
                break
    except Exception:
        pass
    finally:
        _kernel32.CloseHandle(handle)

    return exe_path, cmdline


def _get_window_class_name(hwnd: int) -> str:
    if _user32 is None:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    length = _user32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value[:length] if length > 0 else ""


def _get_window_title(hwnd: int) -> str:
    if _user32 is None:
        return ""
    length = _user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    cap = min(length + 1, 4096)
    buf = ctypes.create_unicode_buffer(cap)
    copied = _user32.GetWindowTextW(hwnd, buf, cap)
    return buf.value[:copied] if copied > 0 else ""


def _get_window_rects(hwnd: int) -> tuple[Rect, Rect]:
    if _user32 is None:
        empty = Rect(0, 0, 0, 0)
        return empty, empty

    wr = wintypes.RECT()
    if _user32.GetWindowRect(hwnd, ctypes.byref(wr)):
        win_rect = Rect(wr.left, wr.top, wr.right - wr.left, wr.bottom - wr.top)
    else:
        win_rect = Rect(0, 0, 0, 0)

    cr = wintypes.RECT()
    pt = wintypes.POINT(0, 0)
    if _user32.GetClientRect(hwnd, ctypes.byref(cr)) and _user32.ClientToScreen(
        hwnd, ctypes.byref(pt)
    ):
        client_rect = Rect(pt.x, pt.y, cr.right - cr.left, cr.bottom - cr.top)
    else:
        client_rect = Rect(win_rect.x, win_rect.y, win_rect.width, win_rect.height)

    return win_rect, client_rect


def _get_window_dpi(hwnd: int) -> int:
    if _user32 is not None and hasattr(_user32, "GetDpiForWindow"):
        try:
            dpi = int(_user32.GetDpiForWindow(hwnd))
            if dpi > 0:
                return dpi
        except OSError:
            pass
    return 96


def _expand_key_tokens(keys: list[str]) -> list[str]:
    """Expand combo strings like ``['ctrl+s']`` while preserving literal ``'+'``."""
    expanded: list[str] = []
    for raw in keys:
        if not isinstance(raw, str):
            raise ValueError(f"Key name must be str, got {type(raw).__name__}")
        token = raw if raw == " " else raw.strip()
        if not token:
            continue
        low = token.lower()
        if low in VK_MAP:
            expanded.append(low)
            continue
        if "+" in low and len(low) > 1:
            # Handle trailing literal '+' like "ctrl++" -> ["ctrl", "+"]
            trailing_plus = low.endswith("++")
            core = low[:-2] if trailing_plus else low
            parts = [p.strip() for p in core.split("+") if p.strip()]
            if trailing_plus:
                parts.append("+")
            expanded.extend(parts)
        else:
            expanded.append(low)
    return expanded


def resolve_key(key: str) -> tuple[int, bool]:
    """Resolve a human-readable key name to ``(vk_code, is_extended)``."""
    normalized = key if key == " " else key.strip().lower()
    if normalized in VK_MAP:
        return VK_MAP[normalized]

    # Fallback for single ASCII/printable characters using current keyboard layout
    if len(normalized) == 1 and _user32 is not None:
        vk_scan = int(_user32.VkKeyScanW(normalized))
        if vk_scan != -1:
            vk = vk_scan & 0xFF
            if vk != 0:
                return (vk, False)

    raise ValueError(f"Unknown key name: {key!r}")


# ---------------------------------------------------------------------------
# Win32Backend
# ---------------------------------------------------------------------------

class Win32Backend:
    """Windows desktop automation backend tailored for STM32CubeMX (Java Swing/AWT)."""

    def __init__(self, install_dir: str | None = None) -> None:
        enable_dpi_awareness()
        if install_dir is None:
            discovered = discover_cubemx_installation()
            install_dir = discovered.get("install_dir", "")
        self._install_dir: str = install_dir
        self._known_pids: set[int] = set()

    @property
    def install_dir(self) -> str:
        return self._install_dir

    def set_install_dir(self, install_dir: str) -> None:
        if install_dir:
            self._install_dir = install_dir

    def get_process_cmdline(self, pid: int) -> str:
        """Return the command line of process *pid*, or ``""`` if unavailable."""
        _, cmdline = _query_process_image_and_cmdline(pid)
        return cmdline

    # ------------------------------------------------------------------
    # Display / Monitor geometry
    # ------------------------------------------------------------------

    def get_virtual_screen_rect(self) -> Rect:
        """Return the bounding rectangle of the entire Windows virtual desktop."""
        user32, _ = _require_win32()
        vx = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
        vy = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
        vw = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        vh = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
        if vw <= 0 or vh <= 0:
            vx = 0
            vy = 0
            vw = int(user32.GetSystemMetrics(SM_CXSCREEN))
            vh = int(user32.GetSystemMetrics(SM_CYSCREEN))
        return Rect(x=vx, y=vy, width=vw, height=vh)

    def get_monitors(self) -> list[dict[str, Any]]:
        """Enumerate all physical monitors with bounds, work area, primary flag, and DPI."""
        user32, _ = _require_win32()
        monitors: list[dict[str, Any]] = []

        def _cb(
            hmonitor: int,
            _hdc: int,
            _lprect: Any,
            _lparam: int,
        ) -> bool:
            info = MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(MONITORINFOEXW)
            if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                return True

            rm = info.rcMonitor
            rw = info.rcWork
            dpi_x = wintypes.UINT(96)
            dpi_y = wintypes.UINT(96)
            if _shcore is not None and hasattr(_shcore, "GetDpiForMonitor"):
                try:
                    hr = _shcore.GetDpiForMonitor(
                        hmonitor,
                        MDT_EFFECTIVE_DPI,
                        ctypes.byref(dpi_x),
                        ctypes.byref(dpi_y),
                    )
                    if hr != 0 or dpi_x.value == 0:
                        dpi_x.value = 96
                        dpi_y.value = 96
                except OSError:
                    dpi_x.value = 96
                    dpi_y.value = 96

            left = int(rm.left)
            top = int(rm.top)
            width = int(rm.right - rm.left)
            height = int(rm.bottom - rm.top)
            work_rect = {
                "x": int(rw.left),
                "y": int(rw.top),
                "width": int(rw.right - rw.left),
                "height": int(rw.bottom - rw.top),
            }
            monitors.append(
                {
                    "index": len(monitors),
                    "hmonitor": int(hmonitor),
                    "device": info.szDevice,
                    "is_primary": bool(info.dwFlags & MONITORINFOF_PRIMARY),
                    "left": left,
                    "top": top,
                    "width": width,
                    "height": height,
                    "rect": {"x": left, "y": top, "width": width, "height": height},
                    "work_area": work_rect,
                    "dpi": int(dpi_x.value),
                    "scale": round(int(dpi_x.value) / 96.0, 4),
                }
            )
            return True

        callback = _MONITORENUMPROC(_cb)
        ok = user32.EnumDisplayMonitors(None, None, callback, 0)
        if ok and monitors:
            monitors.sort(key=lambda m: (not m["is_primary"], m["left"], m["top"]))
            for idx, mon in enumerate(monitors):
                mon["index"] = idx
            return monitors

        # Fallback to mss if EnumDisplayMonitors yields nothing
        try:
            import mss

            with mss.mss() as sct:
                for idx, mon in enumerate(sct.monitors[1:]):
                    left = int(mon["left"])
                    top = int(mon["top"])
                    width = int(mon["width"])
                    height = int(mon["height"])
                    monitors.append(
                        {
                            "index": idx,
                            "hmonitor": 0,
                            "device": f"DISPLAY{idx + 1}",
                            "is_primary": left == 0 and top == 0,
                            "left": left,
                            "top": top,
                            "width": width,
                            "height": height,
                            "rect": {"x": left, "y": top, "width": width, "height": height},
                            "work_area": {"x": left, "y": top, "width": width, "height": height},
                            "dpi": 96,
                            "scale": 1.0,
                        }
                    )
        except Exception:
            pass
        return monitors

    # ------------------------------------------------------------------
    # Window discovery & classification
    # ------------------------------------------------------------------

    def get_window_info(self, hwnd: int) -> WindowInfo | None:
        """Build a fresh :class:`WindowInfo` snapshot for a specific Win32 handle."""
        user32, _ = _require_win32()
        if not hwnd or not user32.IsWindow(hwnd):
            return None

        pid_val = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        pid = int(pid_val.value)
        class_name = _get_window_class_name(hwnd)
        title = _get_window_title(hwnd)
        rect, client_rect = _get_window_rects(hwnd)
        fg_hwnd = int(user32.GetForegroundWindow() or 0)

        is_visible = bool(user32.IsWindowVisible(hwnd))
        is_minimized = bool(user32.IsIconic(hwnd))
        is_maximized = bool(user32.IsZoomed(hwnd))
        is_foreground = int(hwnd) == fg_hwnd
        is_dialog = class_name == "SunAwtDialog"
        is_popup = class_name == "SunAwtWindow"
        is_main = class_name == "SunAwtFrame" and (
            "stm32cubemx" in title.lower() or (rect.width >= 400 and rect.height >= 300)
        )
        dpi = _get_window_dpi(hwnd)

        return WindowInfo(
            hwnd=int(hwnd),
            pid=pid,
            title=title,
            class_name=class_name,
            rect=rect,
            client_rect=client_rect,
            is_visible=is_visible,
            is_minimized=is_minimized,
            is_maximized=is_maximized,
            is_foreground=is_foreground,
            is_main=is_main,
            is_dialog=is_dialog,
            is_popup=is_popup,
            dpi=dpi,
        )

    def find_cubemx_windows(self, include_hidden: bool = False) -> list[WindowInfo]:
        """Enumerate and classify all top-level windows belonging to STM32CubeMX."""
        user32, _ = _require_win32()
        fg_hwnd = int(user32.GetForegroundWindow() or 0)
        install_norm = _normalize_path_lower(self._install_dir)

        # Raw tuple: (z_order, hwnd, pid, class_name, title, is_visible)
        raw_candidates: list[tuple[int, int, int, str, str, bool]] = []
        z_counter = 0

        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            nonlocal z_counter
            z_idx = z_counter
            z_counter += 1

            class_name = _get_window_class_name(hwnd)
            title = _get_window_title(hwnd)
            is_awt = class_name in _AWT_CLASSES
            has_title_hint = "stm32cubemx" in title.lower()
            if not is_awt and not has_title_hint:
                return True

            pid_val = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
            pid = int(pid_val.value)
            is_visible = bool(user32.IsWindowVisible(hwnd))
            raw_candidates.append((z_idx, int(hwnd), pid, class_name, title, is_visible))
            return True

        callback = _WNDENUMPROC(_enum_cb)
        user32.EnumWindows(callback, 0)

        if not raw_candidates:
            return []

        # Cache process metadata per PID (fast Win32/NT calls, zero WMI)
        proc_cache: dict[int, tuple[str, str, str]] = {}
        for _, _, pid, _, _, _ in raw_candidates:
            if pid not in proc_cache:
                exe_path, cmdline = _query_process_image_and_cmdline(pid)
                exe_name = os.path.basename(exe_path).lower() if exe_path else ""
                proc_cache[pid] = (exe_path, exe_name, cmdline)

        # Pass 1: Identify all PIDs belonging to STM32CubeMX
        cubemx_pids: set[int] = set()
        for _, _, pid, class_name, title, _ in raw_candidates:
            exe_path, exe_name, cmdline = proc_cache.get(pid, ("", "", ""))
            is_known_proc = (not exe_name) or (exe_name in _CUBEMX_PROCESS_NAMES)
            if not is_known_proc:
                continue

            if exe_name == "stm32cubemx.exe":
                cubemx_pids.add(pid)
                continue

            if pid in self._known_pids and class_name in _AWT_CLASSES:
                cubemx_pids.add(pid)
                continue

            if class_name in _AWT_CLASSES and "stm32cubemx" in title.lower():
                cubemx_pids.add(pid)
                continue

            exe_norm = _normalize_path_lower(exe_path)
            if install_norm and exe_norm and (
                exe_norm == install_norm
                or exe_norm.startswith(install_norm + os.sep)
                or install_norm in exe_norm
            ):
                cubemx_pids.add(pid)
                continue

            if cmdline:
                cmd_low = cmdline.lower()
                if (
                    "stm32cubemx" in cmd_low
                    or "com.st.microxplorer" in cmd_low
                    or (install_norm and install_norm in _normalize_path_lower(cmdline))
                ):
                    cubemx_pids.add(pid)

        if not cubemx_pids:
            return []

        # Pass 2: Build WindowInfo entries for matching windows
        built: list[tuple[int, WindowInfo]] = []
        for z_idx, hwnd, pid, class_name, title, is_visible in raw_candidates:
            if pid not in cubemx_pids:
                continue
            _, exe_name, _ = proc_cache.get(pid, ("", "", ""))
            if class_name not in _AWT_CLASSES and exe_name != "stm32cubemx.exe":
                continue

            is_minimized = bool(user32.IsIconic(hwnd))
            if not include_hidden and not is_visible:
                continue

            rect, client_rect = _get_window_rects(hwnd)
            if not include_hidden and not is_minimized and (rect.width <= 1 or rect.height <= 1):
                continue

            info = WindowInfo(
                hwnd=hwnd,
                pid=pid,
                title=title,
                class_name=class_name,
                rect=rect,
                client_rect=client_rect,
                is_visible=is_visible,
                is_minimized=is_minimized,
                is_maximized=bool(user32.IsZoomed(hwnd)),
                is_foreground=(hwnd == fg_hwnd),
                is_main=False,
                is_dialog=(class_name == "SunAwtDialog"),
                is_popup=(class_name == "SunAwtWindow"),
                dpi=_get_window_dpi(hwnd),
            )
            built.append((z_idx, info))

        if not built:
            return []

        # Pass 3: Classify is_main per PID (prefer SunAwtFrame with "STM32CubeMX" in title,
        # otherwise largest SunAwtFrame for that PID)
        frames_by_pid: dict[int, list[tuple[int, WindowInfo]]] = {}
        for z_idx, info in built:
            if info.class_name == "SunAwtFrame":
                frames_by_pid.setdefault(info.pid, []).append((z_idx, info))

        for pid_frames in frames_by_pid.values():
            titled = [item for item in pid_frames if "stm32cubemx" in item[1].title.lower()]
            candidates_for_main = titled if titled else pid_frames
            best_z, best_frame = max(
                candidates_for_main,
                key=lambda item: (
                    not item[1].is_minimized,
                    item[1].rect.area,
                    -item[0],
                ),
            )
            _ = best_z
            best_frame.is_main = True

        # Pass 4: Sort so foreground / topmost active dialog or popup / main window are ordered
        main_z_values = [z for z, w in built if w.is_main and not w.is_minimized]
        main_z = min(main_z_values) if main_z_values else 10**9
        any_main_fg = any(w.is_main and w.is_foreground for _, w in built)

        def _sort_key(item: tuple[int, WindowInfo]) -> tuple[int, int, int]:
            z_idx, w = item
            is_overlay = (
                (w.is_dialog or (w.is_popup and w.rect.width >= 30 and w.rect.height >= 20))
                and not w.is_minimized
            )
            if w.is_minimized:
                tier = 7 if w.is_main else 8
            elif w.is_foreground and (w.is_dialog or w.is_popup):
                tier = 0
            elif is_overlay and (z_idx < main_z or not any_main_fg):
                tier = 1
            elif w.is_foreground and w.is_main:
                tier = 2
            elif w.is_foreground:
                tier = 3
            elif w.is_main:
                tier = 4
            elif is_overlay:
                tier = 5
            else:
                tier = 6
            return (tier, z_idx, -w.rect.area)

        built.sort(key=_sort_key)
        return [w for _, w in built]

    def get_main_window(self, windows: list[WindowInfo] | None = None) -> WindowInfo | None:
        """Return the primary STM32CubeMX ``SunAwtFrame`` window, if present."""
        wins = self.find_cubemx_windows() if windows is None else windows
        if not wins:
            return None

        mains = [w for w in wins if w.is_main]
        if mains:
            mains.sort(key=lambda w: (w.is_minimized, not w.is_foreground, -w.rect.area))
            return mains[0]

        frames = [w for w in wins if w.class_name == "SunAwtFrame"]
        if frames:
            frames.sort(
                key=lambda w: (
                    w.is_minimized,
                    "stm32cubemx" not in w.title.lower(),
                    not w.is_foreground,
                    -w.rect.area,
                )
            )
            return frames[0]

        return None

    def get_active_window(self, windows: list[WindowInfo] | None = None) -> WindowInfo | None:
        """Return the active STM32CubeMX window.

        Prefers a visible foreground or topmost dialog/popup when open,
        falling back to the main window.
        """
        wins = self.find_cubemx_windows() if windows is None else windows
        if not wins:
            return None

        visible = [w for w in wins if w.is_visible and not w.is_minimized]
        if not visible:
            return self.get_main_window(wins) or wins[0]

        # 1. Foreground dialog or popup wins immediately
        for w in visible:
            if w.is_foreground and (w.is_dialog or w.is_popup):
                return w

        # 2. Visible topmost dialog or meaningful popup
        fg_main_idx = next(
            (i for i, w in enumerate(visible) if w.is_main and w.is_foreground),
            None,
        )
        for idx, w in enumerate(visible):
            is_meaningful_overlay = w.is_dialog or (
                w.is_popup and w.rect.width >= 30 and w.rect.height >= 20
            )
            if not is_meaningful_overlay:
                continue
            # If the main window is foreground, only prefer overlays ordered above it
            if fg_main_idx is None or idx < fg_main_idx:
                return w

        # 3. Any foreground CubeMX window (typically main window)
        for w in visible:
            if w.is_foreground:
                return w

        # 4. Main window, or first visible window
        main_win = self.get_main_window(visible)
        return main_win if main_win is not None else visible[0]

    # ------------------------------------------------------------------
    # Process launching
    # ------------------------------------------------------------------

    def launch_cubemx(
        self,
        installation: dict[str, str],
        ioc_path: str = "",
        enable_jab: bool = True,
        timeout_sec: float = 35.0,
        maximize: bool = False,
        extra_jvm_flags: list[str] | None = None,
    ) -> tuple[int, WindowInfo]:
        """Launch STM32CubeMX cleanly with optional Java Access Bridge enabled.

        Uses the bundled ``javaw.exe`` + parsed ``STM32CubeMX.l4j.ini`` flags as
        the primary launch path (avoiding Launch4j stripping ``JAVA_TOOL_OPTIONS``
        and providing deterministic PID tracking), with fallback to
        ``STM32CubeMX.exe`` + ``JDK_JAVA_OPTIONS``.
        """
        _require_win32()

        install_dir = installation.get("install_dir", "").strip()
        exe_path = installation.get("exe_path", "").strip()
        javaw_exe = installation.get("javaw_exe", "").strip()
        l4j_ini = installation.get("l4j_ini", "").strip()

        if not exe_path or not Path(exe_path).is_file():
            raise FileNotFoundError(
                f"STM32CubeMX.exe not found (exe_path={exe_path!r}, install_dir={install_dir!r}). "
                "Set STM32MX_HOME or STM32MX_EXE environment variable."
            )

        abs_ioc = ""
        if ioc_path and ioc_path.strip():
            abs_ioc = os.path.abspath(ioc_path.strip())
            if not Path(abs_ioc).is_file():
                raise FileNotFoundError(f"Requested .ioc file does not exist: {abs_ioc}")

        if install_dir:
            self._install_dir = install_dir
        cwd = install_dir if install_dir and Path(install_dir).is_dir() else str(Path(exe_path).parent)

        existing_hwnds = {w.hwnd for w in self.find_cubemx_windows(include_hidden=True)}

        base_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        breakaway_flag = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)

        def _spawn_detached(
            spawn_cmd: list[str], spawn_env: dict[str, str] | None = None
        ) -> subprocess.Popen[bytes]:
            for flags in (base_flags | breakaway_flag, base_flags):
                try:
                    return subprocess.Popen(
                        spawn_cmd,
                        cwd=cwd,
                        env=spawn_env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        close_fds=True,
                        creationflags=flags,
                    )
                except OSError as exc:
                    if flags != base_flags:
                        logger.debug("Breakaway spawn unavailable (%s); retrying without breakaway.", exc)
                        continue
                    raise
            raise RuntimeError("Failed to spawn STM32CubeMX.")

        proc: subprocess.Popen[bytes] | None = None
        launch_mode = "fallback_exe"

        # Primary launch path: bundled javaw.exe directly with l4j.ini flags + JAB flag
        if javaw_exe and Path(javaw_exe).is_file():
            jvm_flags = _parse_l4j_ini(l4j_ini)
            if enable_jab:
                jvm_flags = [
                    f
                    for f in jvm_flags
                    if not f.startswith("-Djavax.accessibility.assistive_technologies=")
                ]
                jvm_flags.append(_JAB_JVM_FLAG)
            if extra_jvm_flags:
                jvm_flags.extend(f for f in extra_jvm_flags if f)

            cmd = [
                javaw_exe,
                *jvm_flags,
                "-cp",
                f"{exe_path};",
                "com.st.microxplorer.maingui.STM32CubeMX",
            ]
            if abs_ioc:
                cmd.append(abs_ioc)

            try:
                proc = _spawn_detached(cmd)
                launch_mode = "primary_javaw"
                self._known_pids.add(proc.pid)
            except OSError as exc:
                logger.warning("Primary javaw launch failed (%s); falling back to STM32CubeMX.exe", exc)
                proc = None

        # Fallback launch path: Launch4j STM32CubeMX.exe with JDK_JAVA_OPTIONS
        if proc is None:
            env = os.environ.copy()
            if enable_jab:
                existing_opts = env.get("JDK_JAVA_OPTIONS", "").strip()
                if _JAB_JVM_FLAG not in existing_opts:
                    env["JDK_JAVA_OPTIONS"] = (
                        f"{existing_opts} {_JAB_JVM_FLAG}".strip() if existing_opts else _JAB_JVM_FLAG
                    )

            fallback_cmd = [exe_path]
            if abs_ioc:
                fallback_cmd.append(abs_ioc)

            proc = _spawn_detached(fallback_cmd, spawn_env=env)
            launch_mode = "fallback_exe"
            self._known_pids.add(proc.pid)

        # Poll until main SunAwtFrame (width >= 400, height >= 300) appears
        deadline = time.monotonic() + max(1.0, float(timeout_sec))
        last_windows: list[WindowInfo] = []

        while time.monotonic() < deadline:
            if launch_mode == "primary_javaw":
                rc = proc.poll()
                if rc is not None:
                    raise RuntimeError(
                        f"STM32CubeMX javaw process (PID {proc.pid}) exited prematurely "
                        f"with return code {rc}."
                    )

            last_windows = self.find_cubemx_windows()
            matched_main: WindowInfo | None = None

            for w in last_windows:
                if w.class_name != "SunAwtFrame":
                    continue
                if not w.is_visible or w.is_minimized:
                    continue
                if w.rect.width < 400 or w.rect.height < 300:
                    continue

                if w.pid == proc.pid:
                    matched_main = w
                    break
                if w.hwnd not in existing_hwnds:
                    matched_main = w
                    break

            if matched_main is not None:
                self._known_pids.add(matched_main.pid)
                if maximize:
                    self.maximize_window(matched_main.hwnd)
                    time.sleep(0.15)
                    refreshed = self.get_window_info(matched_main.hwnd)
                    if refreshed is not None:
                        refreshed.is_main = True
                        matched_main = refreshed
                return matched_main.pid, matched_main

            time.sleep(0.25)

        seen_summary = [
            f"hwnd={w.hwnd} pid={w.pid} cls={w.class_name} title={w.title!r} "
            f"size={w.rect.width}x{w.rect.height}"
            for w in last_windows
        ]
        raise TimeoutError(
            f"STM32CubeMX main window did not appear within {timeout_sec:.1f}s "
            f"(mode={launch_mode}, spawned_pid={proc.pid}, exit_code={proc.poll()}, "
            f"seen_windows={seen_summary})."
        )

    # ------------------------------------------------------------------
    # Window control
    # ------------------------------------------------------------------

    def focus_window(self, hwnd: int) -> bool:
        """Restore (if minimized), raise, and focus *hwnd*, bypassing foreground lock."""
        user32, kernel32 = _require_win32()
        if not hwnd or not user32.IsWindow(hwnd):
            return False

        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
            time.sleep(0.05)

        user32.AllowSetForegroundWindow(ASFW_ANY)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        if int(user32.GetForegroundWindow() or 0) == int(hwnd):
            return True

        # Strategy A: AttachThreadInput between current, foreground, and target threads
        fg_hwnd = int(user32.GetForegroundWindow() or 0)
        fg_tid = int(user32.GetWindowThreadProcessId(fg_hwnd, None)) if fg_hwnd else 0
        target_tid = int(user32.GetWindowThreadProcessId(hwnd, None))
        cur_tid = int(kernel32.GetCurrentThreadId())

        attached_fg = False
        attached_target = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            if target_tid and target_tid != cur_tid and target_tid != fg_tid:
                attached_target = bool(user32.AttachThreadInput(cur_tid, target_tid, True))

            user32.BringWindowToTop(hwnd)
            if not user32.IsZoomed(hwnd) and not user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_SHOW)
            user32.SetForegroundWindow(hwnd)
            user32.SetFocus(hwnd)
        finally:
            if attached_target:
                user32.AttachThreadInput(cur_tid, target_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)

        # Strategy B: Non-intrusive TOPMOST -> NOTOPMOST Z-order nudge if still blocked
        if int(user32.GetForegroundWindow() or 0) != int(hwnd):
            user32.SetWindowPos(
                hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
            )
            user32.SetWindowPos(
                hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
            )
            user32.SetForegroundWindow(hwnd)

        for _ in range(3):
            if int(user32.GetForegroundWindow() or 0) == int(hwnd):
                return True
            time.sleep(0.04)

        return int(user32.GetForegroundWindow() or 0) == int(hwnd)

    def maximize_window(self, hwnd: int) -> bool:
        """Maximize *hwnd*."""
        user32, _ = _require_win32()
        if not hwnd or not user32.IsWindow(hwnd):
            return False
        user32.ShowWindow(hwnd, SW_MAXIMIZE)
        return True

    def restore_window(self, hwnd: int) -> bool:
        """Restore *hwnd* from minimized or maximized state."""
        user32, _ = _require_win32()
        if not hwnd or not user32.IsWindow(hwnd):
            return False
        user32.ShowWindow(hwnd, SW_RESTORE)
        return True

    def minimize_window(self, hwnd: int) -> bool:
        """Minimize *hwnd*."""
        user32, _ = _require_win32()
        if not hwnd or not user32.IsWindow(hwnd):
            return False
        user32.ShowWindow(hwnd, SW_MINIMIZE)
        return True

    def move_resize_window(self, hwnd: int, x: int, y: int, width: int, height: int) -> bool:
        """Move and resize *hwnd* to ``(x, y, width, height)`` in screen pixels."""
        user32, _ = _require_win32()
        if not hwnd or not user32.IsWindow(hwnd) or width <= 0 or height <= 0:
            return False
        if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
            time.sleep(0.04)
        return bool(
            user32.SetWindowPos(
                hwnd,
                None,
                int(x),
                int(y),
                int(width),
                int(height),
                SWP_NOZORDER | SWP_NOACTIVATE,
            )
        )

    def close_window(self, hwnd: int) -> bool:
        """Request graceful close of *hwnd* via asynchronous ``PostMessageW(WM_CLOSE)``."""
        user32, _ = _require_win32()
        if not hwnd or not user32.IsWindow(hwnd):
            return False
        return bool(user32.PostMessageW(hwnd, WM_CLOSE, 0, 0))

    # ------------------------------------------------------------------
    # Hardware-level SendInput helpers
    # ------------------------------------------------------------------

    def _send_inputs(self, events: list[INPUT]) -> int:
        if not events:
            return 0
        user32, _ = _require_win32()
        arr = (INPUT * len(events))(*events)
        ctypes.set_last_error(0)
        sent = int(user32.SendInput(len(events), arr, ctypes.sizeof(INPUT)))
        if sent == 0:
            err = ctypes.get_last_error()
            raise OSError(
                err,
                f"Win32 SendInput failed (sent 0/{len(events)}, last_error={err}). "
                "The target window may be running elevated (UIPI blocked).",
            )
        return sent

    def _screen_to_virtual_abs(self, x: int, y: int) -> tuple[int, int]:
        """Map physical screen pixel ``(x, y)`` to ``[0..65535]`` virtual desktop coords."""
        vrect = self.get_virtual_screen_rect()
        vw = max(1, vrect.width)
        vh = max(1, vrect.height)
        dx = max(0, min(65535, int(((x - vrect.x) + 0.5) * 65536 / vw)))
        dy = max(0, min(65535, int(((y - vrect.y) + 0.5) * 65536 / vh)))
        return dx, dy

    def _make_mouse_input(
        self,
        flags: int,
        dx: int = 0,
        dy: int = 0,
        mouse_data: int = 0,
    ) -> INPUT:
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.mi.dx = int(dx)
        inp.mi.dy = int(dy)
        inp.mi.mouseData = int(mouse_data) & 0xFFFFFFFF
        inp.mi.dwFlags = int(flags)
        inp.mi.time = 0
        inp.mi.dwExtraInfo = 0
        return inp

    def _make_vk_input(self, vk: int, is_extended: bool = False, key_up: bool = False) -> INPUT:
        user32, _ = _require_win32()
        scan = int(user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)) & 0xFFFF
        flags = 0
        if is_extended:
            flags |= KEYEVENTF_EXTENDEDKEY
        if key_up:
            flags |= KEYEVENTF_KEYUP

        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki.wVk = int(vk) & 0xFFFF
        inp.ki.wScan = scan
        inp.ki.dwFlags = flags
        inp.ki.time = 0
        inp.ki.dwExtraInfo = 0
        return inp

    def _make_unicode_input(self, code_unit: int, key_up: bool = False) -> INPUT:
        flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if key_up else 0)
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki.wVk = 0
        inp.ki.wScan = int(code_unit) & 0xFFFF
        inp.ki.dwFlags = flags
        inp.ki.time = 0
        inp.ki.dwExtraInfo = 0
        return inp

    def _press_modifiers(self, modifiers: list[str] | None) -> list[tuple[int, bool]]:
        if not modifiers:
            return []
        expanded = _expand_key_tokens(modifiers)
        pressed: list[tuple[int, bool]] = []
        try:
            for key_name in expanded:
                vk, is_ext = resolve_key(key_name)
                self._send_inputs([self._make_vk_input(vk, is_extended=is_ext, key_up=False)])
                pressed.append((vk, is_ext))
            if pressed:
                time.sleep(0.015)
        except Exception:
            self._release_modifiers(pressed)
            raise
        return pressed

    def _release_modifiers(self, pressed: list[tuple[int, bool]]) -> None:
        if not pressed:
            return
        events = [
            self._make_vk_input(vk, is_extended=is_ext, key_up=True)
            for vk, is_ext in reversed(pressed)
        ]
        try:
            self._send_inputs(events)
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Mouse & keyboard actions
    # ------------------------------------------------------------------

    def move_mouse(self, x: int, y: int) -> None:
        """Move the mouse cursor to absolute physical screen pixel ``(x, y)``."""
        dx, dy = self._screen_to_virtual_abs(int(x), int(y))
        flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
        self._send_inputs([self._make_mouse_input(flags=flags, dx=dx, dy=dy)])

    def click(
        self,
        x: int,
        y: int,
        button: MouseButton = "left",
        clicks: int = 1,
        modifiers: list[str] | None = None,
    ) -> None:
        """Click at physical screen coordinates ``(x, y)`` with optional modifiers."""
        if button not in _BUTTON_FLAGS:
            raise ValueError(f"Unsupported mouse button: {button!r}")
        count = max(1, int(clicks))
        down_flag, up_flag = _BUTTON_FLAGS[button]

        pressed_mods = self._press_modifiers(modifiers)
        try:
            self.move_mouse(x, y)
            time.sleep(0.015)
            dx, dy = self._screen_to_virtual_abs(int(x), int(y))
            abs_flags = MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
            for idx in range(count):
                self._send_inputs([self._make_mouse_input(down_flag | abs_flags, dx=dx, dy=dy)])
                time.sleep(0.02)
                self._send_inputs([self._make_mouse_input(up_flag | abs_flags, dx=dx, dy=dy)])
                if idx < count - 1:
                    time.sleep(0.04)
        finally:
            self._release_modifiers(pressed_mods)

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        button: MouseButton = "left",
        modifiers: list[str] | None = None,
        duration_ms: int = 250,
        steps: int = 16,
    ) -> None:
        """Press *button* at ``(x1, y1)``, smoothly drag to ``(x2, y2)``, and release."""
        if button not in _BUTTON_FLAGS:
            raise ValueError(f"Unsupported mouse button: {button!r}")
        down_flag, up_flag = _BUTTON_FLAGS[button]
        num_steps = max(1, int(steps))
        step_delay = max(0.0, float(duration_ms) / 1000.0) / num_steps

        pressed_mods = self._press_modifiers(modifiers)
        button_down = False
        try:
            self.move_mouse(x1, y1)
            time.sleep(0.015)
            dx1, dy1 = self._screen_to_virtual_abs(int(x1), int(y1))
            abs_flags = MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
            self._send_inputs([self._make_mouse_input(down_flag | abs_flags, dx=dx1, dy=dy1)])
            button_down = True
            time.sleep(0.02)

            for step in range(1, num_steps + 1):
                t = step / num_steps
                cx = round(x1 + (x2 - x1) * t)
                cy = round(y1 + (y2 - y1) * t)
                self.move_mouse(cx, cy)
                if step_delay > 0:
                    time.sleep(step_delay)

            time.sleep(0.02)
            dx2, dy2 = self._screen_to_virtual_abs(int(x2), int(y2))
            self._send_inputs([self._make_mouse_input(up_flag | abs_flags, dx=dx2, dy=dy2)])
            button_down = False
        finally:
            if button_down:
                try:
                    self._send_inputs([self._make_mouse_input(up_flag)])
                except OSError:
                    pass
            self._release_modifiers(pressed_mods)

    def scroll(
        self,
        x: int,
        y: int,
        direction: ScrollDirection = "down",
        amount: int = 3,
    ) -> None:
        """Scroll mouse wheel at physical screen coordinates ``(x, y)``."""
        if direction not in ("up", "down", "left", "right"):
            raise ValueError(f"Unsupported scroll direction: {direction!r}")
        ticks = max(1, int(amount))

        if direction == "up":
            wheel_flag = MOUSEEVENTF_WHEEL
            delta = WHEEL_DELTA
        elif direction == "down":
            wheel_flag = MOUSEEVENTF_WHEEL
            delta = -WHEEL_DELTA
        elif direction == "right":
            wheel_flag = MOUSEEVENTF_HWHEEL
            delta = WHEEL_DELTA
        else:
            wheel_flag = MOUSEEVENTF_HWHEEL
            delta = -WHEEL_DELTA

        self.move_mouse(x, y)
        time.sleep(0.015)

        if ticks <= 40:
            for idx in range(ticks):
                self._send_inputs([self._make_mouse_input(wheel_flag, mouse_data=delta)])
                if idx < ticks - 1:
                    time.sleep(0.008)
        else:
            self._send_inputs([self._make_mouse_input(wheel_flag, mouse_data=delta * ticks)])

    def type_text(self, text: str, use_clipboard: bool = False) -> None:
        """Type arbitrary Unicode text via ``KEYEVENTF_UNICODE`` or clipboard paste."""
        if not text:
            return

        if use_clipboard:
            import pyperclip

            old_clipboard = ""
            had_clipboard = False
            try:
                old_clipboard = pyperclip.paste()
                had_clipboard = True
            except Exception:
                had_clipboard = False

            try:
                pyperclip.copy(text)
                time.sleep(0.03)
                self.press_keys(["ctrl", "v"], repeat=1, hold_ms=35)
                time.sleep(0.06)
            finally:
                if had_clipboard:
                    try:
                        pyperclip.copy(old_clipboard)
                    except Exception:
                        pass
            return

        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        batch: list[INPUT] = []

        def _flush() -> None:
            if batch:
                self._send_inputs(batch)
                batch.clear()

        for ch in normalized:
            if ch == "\n":
                _flush()
                self._send_inputs(
                    [
                        self._make_vk_input(0x0D, key_up=False),
                        self._make_vk_input(0x0D, key_up=True),
                    ]
                )
                time.sleep(0.01)
                continue

            if ch == "\t":
                _flush()
                self._send_inputs(
                    [
                        self._make_vk_input(0x09, key_up=False),
                        self._make_vk_input(0x09, key_up=True),
                    ]
                )
                time.sleep(0.01)
                continue

            utf16 = ch.encode("utf-16-le")
            code_units = [
                int.from_bytes(utf16[i : i + 2], "little")
                for i in range(0, len(utf16), 2)
            ]
            if len(code_units) == 1:
                cu = code_units[0]
                batch.append(self._make_unicode_input(cu, key_up=False))
                batch.append(self._make_unicode_input(cu, key_up=True))
            else:
                # Surrogate pair: send both keydowns followed by both keyups
                for cu in code_units:
                    batch.append(self._make_unicode_input(cu, key_up=False))
                for cu in code_units:
                    batch.append(self._make_unicode_input(cu, key_up=True))

            if len(batch) >= 32:
                _flush()
                time.sleep(0.005)

        _flush()

    def press_keys(self, keys: list[str], repeat: int = 1, hold_ms: int = 40) -> None:
        """Press all *keys* in order, hold for *hold_ms*, and release in reverse order."""
        tokens = _expand_key_tokens(keys)
        if not tokens:
            raise ValueError("keys must contain at least one key name.")

        resolved = [resolve_key(tok) for tok in tokens]
        count = max(1, int(repeat))
        hold_sec = max(0.0, float(hold_ms) / 1000.0)

        for idx in range(count):
            pressed: list[tuple[int, bool]] = []
            try:
                for vk, is_ext in resolved:
                    self._send_inputs([self._make_vk_input(vk, is_extended=is_ext, key_up=False)])
                    pressed.append((vk, is_ext))
                if hold_sec > 0:
                    time.sleep(hold_sec)
            finally:
                if pressed:
                    release_events = [
                        self._make_vk_input(vk, is_extended=is_ext, key_up=True)
                        for vk, is_ext in reversed(pressed)
                    ]
                    self._send_inputs(release_events)

            if idx < count - 1:
                time.sleep(0.03)
