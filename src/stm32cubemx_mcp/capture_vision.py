"""Screen capture, coordinate mapping, Set-of-Marks overlay, and persistent WinRT OCR.

This module provides:
- ``PANE_NORMALIZED_RECTS``: Named STM32CubeMX 6.x pane presets in ``0..1000`` window space.
- ``CoordinateMapper``: Bidirectional mapping between normalized, window, image, and screen
  coordinates.
- ``WinRTOCRWorker``: Persistent, thread-safe Windows PowerShell ``Windows.Media.Ocr`` worker
  for fast (~150 ms warm) OCR without per-call startup overhead, plus smart JAB-deduplicated
  conversion to ``UIElement`` references.
- ``CaptureEngine``: Win32 ``PrintWindow`` + ``GetDIBits`` window capture with automatic
  blank-frame detection and ``mss.MSS()`` desktop fallback, Set-of-Marks + coordinate-grid
  rendering, adaptive byte-budgeted JPEG/PNG encoding, and fast visual-diff scoring.
"""

from __future__ import annotations

import atexit
import base64
import ctypes
from ctypes import wintypes
import difflib
import functools
import io
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import tempfile
import threading
import weakref
from typing import Any

import mss
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat

from .models import CaptureResult, CoordSpace, ImageFormat, OCRItem, OverlayMode, Rect, UIElement

# ---------------------------------------------------------------------------
# 1. Named STM32CubeMX 6.x pane presets in 0..1000 normalized window coords
# ---------------------------------------------------------------------------

PANE_NORMALIZED_RECTS: dict[str, tuple[int, int, int, int]] = {
    "full": (0, 0, 1000, 1000),
    "top_bar": (0, 0, 1000, 165),
    "categories": (0, 140, 220, 980),
    "mode_config": (200, 140, 560, 980),
    "pinout_canvas": (145, 140, 995, 980),
    "clock_canvas": (0, 140, 1000, 980),
}

# ---------------------------------------------------------------------------
# Win32 GDI / User32 bindings (explicit 64-bit safe argtypes/restype)
# ---------------------------------------------------------------------------

_PW_RENDERFULLCONTENT = 2
_DIB_RGB_COLORS = 0
_BI_RGB = 0


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


def _load_win32_libs() -> tuple[Any, Any] | tuple[None, None]:
    """Load private user32/gdi32 WinDLL handles with explicit 64-bit safe signatures."""
    if sys.platform != "win32":
        return None, None

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    user32.GetWindowDC.argtypes = [wintypes.HWND]
    user32.GetWindowDC.restype = wintypes.HDC

    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int

    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL

    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL

    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC

    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP

    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ

    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL

    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL

    gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.UINT,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int

    return user32, gdi32


_USER32, _GDI32 = _load_win32_libs()

# ---------------------------------------------------------------------------
# 2. CoordinateMapper
# ---------------------------------------------------------------------------


class CoordinateMapper:
    """Maps points and rectangles between normalized, window, image, and screen spaces."""

    @staticmethod
    def _map_point_raw(
        x: float,
        y: float,
        coord_space: CoordSpace,
        window_rect: Rect,
        last_capture: CaptureResult | None = None,
        *,
        clamp_point_inside: bool = False,
    ) -> tuple[int, int]:
        if coord_space == "normalized":
            nx = max(0.0, min(1000.0, float(x)))
            ny = max(0.0, min(1000.0, float(y)))
            if not window_rect.is_valid:
                return window_rect.x, window_rect.y
            sx = window_rect.x + round((nx / 1000.0) * window_rect.width)
            sy = window_rect.y + round((ny / 1000.0) * window_rect.height)
            if clamp_point_inside:
                sx = max(window_rect.x, min(window_rect.right - 1, sx))
                sy = max(window_rect.y, min(window_rect.bottom - 1, sy))
            else:
                sx = max(window_rect.x, min(window_rect.right, sx))
                sy = max(window_rect.y, min(window_rect.bottom, sy))
            return sx, sy

        if coord_space == "window":
            return window_rect.x + round(x), window_rect.y + round(y)

        if coord_space == "image":
            if last_capture is not None:
                sx = last_capture.source_rect.x + round(float(x) * last_capture.scale_x)
                sy = last_capture.source_rect.y + round(float(y) * last_capture.scale_y)
                return sx, sy
            return window_rect.x + round(x), window_rect.y + round(y)

        if coord_space == "screen":
            return round(x), round(y)

        raise ValueError(f"Unsupported coord_space: {coord_space!r}")

    @classmethod
    def to_screen_point(
        cls,
        x: float,
        y: float,
        coord_space: CoordSpace,
        window_rect: Rect,
        last_capture: CaptureResult | None = None,
    ) -> tuple[int, int]:
        """Convert a point in ``coord_space`` to absolute desktop screen pixels."""
        return cls._map_point_raw(
            x,
            y,
            coord_space,
            window_rect,
            last_capture,
            clamp_point_inside=True,
        )

    @classmethod
    def to_screen_rect(
        cls,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        coord_space: CoordSpace,
        window_rect: Rect,
        last_capture: CaptureResult | None = None,
    ) -> Rect:
        """Convert two corner points in ``coord_space`` into a screen ``Rect``.

        Handles swapped coordinates (e.g. ``x1 > x2`` or ``y1 > y2``) gracefully.
        """
        sx1, sy1 = cls._map_point_raw(
            x1, y1, coord_space, window_rect, last_capture, clamp_point_inside=False
        )
        sx2, sy2 = cls._map_point_raw(
            x2, y2, coord_space, window_rect, last_capture, clamp_point_inside=False
        )
        left = min(sx1, sx2)
        top = min(sy1, sy2)
        right = max(sx1, sx2)
        bottom = max(sy1, sy2)
        return Rect(left, top, right - left, bottom - top)

    @classmethod
    def pane_to_screen_rect(cls, pane: str, window_rect: Rect) -> Rect:
        """Resolve a named STM32CubeMX pane preset to a screen ``Rect``."""
        key = pane.strip().lower()
        if key not in PANE_NORMALIZED_RECTS:
            valid = ", ".join(sorted(PANE_NORMALIZED_RECTS))
            raise ValueError(f"Unknown pane preset {pane!r}; valid presets: {valid}")
        nx1, ny1, nx2, ny2 = PANE_NORMALIZED_RECTS[key]
        return cls.to_screen_rect(nx1, ny1, nx2, ny2, "normalized", window_rect)


# ---------------------------------------------------------------------------
# 3. Persistent WinRT OCR Worker & OCR -> UIElement deduplication
# ---------------------------------------------------------------------------

_WINRT_OCR_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
    [Windows.Storage.FileAccessMode, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
    [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null
    [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
    [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
    [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
    [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
    [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime] | Out-Null

    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and
        $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]

    function Await-WinRT {
        param($WinRtTask, $ResultType)
        $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
        $netTask.Wait(-1) | Out-Null
        return $netTask.Result
    }

    $availList = New-Object 'System.Collections.Generic.List[string]'
    foreach ($lang in [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages) {
        $availList.Add($lang.LanguageTag)
    }

    $ocrEngine = $null
    $selectedLang = ''
    foreach ($tag in $availList) {
        if ($tag -ieq 'en-US') {
            $enLang = [Windows.Globalization.Language]::new($tag)
            if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($enLang)) {
                $ocrEngine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($enLang)
                if ($null -ne $ocrEngine) {
                    $selectedLang = $tag
                    break
                }
            }
        }
    }
    if ($null -eq $ocrEngine) {
        $ocrEngine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
        if ($null -ne $ocrEngine) {
            $selectedLang = $ocrEngine.RecognizerLanguage.LanguageTag
        }
    }
    if ($null -eq $ocrEngine -and $availList.Count -gt 0) {
        $firstLang = [Windows.Globalization.Language]::new($availList[0])
        $ocrEngine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($firstLang)
        if ($null -ne $ocrEngine) {
            $selectedLang = $availList[0]
        }
    }

    if ($null -eq $ocrEngine) {
        $readyObj = [ordered]@{
            ready = $false
            error = 'No WinRT OCR recognizer language is installed on this Windows host.'
            available_languages = $availList
        }
        [Console]::Out.WriteLine(($readyObj | ConvertTo-Json -Compress -Depth 4))
        [Console]::Out.Flush()
        exit 0
    }

    $readyObj = [ordered]@{
        ready = $true
        language = $selectedLang
        available_languages = $availList
        max_dimension = [int][Windows.Media.Ocr.OcrEngine]::MaxImageDimension
    }
    [Console]::Out.WriteLine(($readyObj | ConvertTo-Json -Compress -Depth 4))
    [Console]::Out.Flush()
}
catch {
    $errObj = [ordered]@{
        ready = $false
        error = $_.Exception.Message
    }
    [Console]::Out.WriteLine(($errObj | ConvertTo-Json -Compress -Depth 4))
    [Console]::Out.Flush()
    exit 0
}

while ($null -ne ($imgPath = [Console]::In.ReadLine())) {
    $imgPath = $imgPath.Trim()
    if ($imgPath -eq '__EXIT__') {
        exit 0
    }
    if ($imgPath -eq '') {
        continue
    }
    if ($imgPath -eq '__PING__') {
        [Console]::Out.WriteLine('{"ok":true,"pong":true}')
        [Console]::Out.Flush()
        continue
    }

    $stream = $null
    $bitmap = $null
    try {
        $file = Await-WinRT ([Windows.Storage.StorageFile]::GetFileFromPathAsync($imgPath)) ([Windows.Storage.StorageFile])
        $stream = Await-WinRT ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $decoder = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bitmap = Await-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $ocrResult = Await-WinRT ($ocrEngine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])

        $linesOut = New-Object 'System.Collections.Generic.List[object]'
        foreach ($line in $ocrResult.Lines) {
            $wordsOut = New-Object 'System.Collections.Generic.List[object]'
            $minX = [double]::PositiveInfinity
            $minY = [double]::PositiveInfinity
            $maxX = [double]::NegativeInfinity
            $maxY = [double]::NegativeInfinity

            foreach ($word in $line.Words) {
                $r = $word.BoundingRect
                $wx = [int][Math]::Round($r.X)
                $wy = [int][Math]::Round($r.Y)
                $ww = [int][Math]::Round($r.Width)
                $wh = [int][Math]::Round($r.Height)
                if ($r.X -lt $minX) { $minX = $r.X }
                if ($r.Y -lt $minY) { $minY = $r.Y }
                if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
                if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
                $wordsOut.Add([ordered]@{
                    text = $word.Text
                    rect = @($wx, $wy, $ww, $wh)
                })
            }

            if ($wordsOut.Count -gt 0) {
                $lx = [int][Math]::Round($minX)
                $ly = [int][Math]::Round($minY)
                $lw = [int][Math]::Round($maxX - $minX)
                $lh = [int][Math]::Round($maxY - $minY)
            } else {
                $lx = 0; $ly = 0; $lw = 0; $lh = 0
            }

            $linesOut.Add([ordered]@{
                text = $line.Text
                rect = @($lx, $ly, $lw, $lh)
                words = $wordsOut
            })
        }

        $resp = [ordered]@{
            ok = $true
            lines = $linesOut
        }
        [Console]::Out.WriteLine(($resp | ConvertTo-Json -Compress -Depth 6))
        [Console]::Out.Flush()
    }
    catch {
        $errResp = [ordered]@{
            ok = $false
            error = $_.Exception.Message
            lines = @()
        }
        [Console]::Out.WriteLine(($errResp | ConvertTo-Json -Compress -Depth 4))
        [Console]::Out.Flush()
    }
    finally {
        if ($null -ne $bitmap) {
            try { $bitmap.Dispose() } catch {}
        }
        if ($null -ne $stream) {
            try { $stream.Dispose() } catch {}
        }
    }
}
exit 0
""".strip()

_STM32_PIN_RE = re.compile(
    r"^(?:P[A-K]\d{1,2}(?:_[A-Z0-9]+)?|VDD[A-Z0-9_]*|VSS[A-Z0-9_]*|VBAT|NRST|BOOT\d|OSC\d*_(?:IN|OUT)|PH\d|PC1[345]|SWDIO|SWCLK|VREF[+-]?)$",
    re.IGNORECASE,
)

_WHITESPACE_RE = re.compile(r"\s+")
_EDGE_PUNCT_RE = re.compile(r"^[\s:;.,!?()\[\]{}'\"`~<>|/_-]+|[\s:;.,!?()\[\]{}'\"`~<>|/_-]+$")

_CONTAINER_ROLES = frozenset(
    {
        "panel",
        "frame",
        "root pane",
        "layered pane",
        "glass pane",
        "scroll pane",
        "viewport",
        "split pane",
        "filler",
        "separator",
        "tool bar",
        "desktop pane",
        "internal frame",
        "dialog",
        "window",
    }
)


def _normalize_text(text: str) -> str:
    """Normalize text for fuzzy OCR/JAB deduplication comparisons."""
    collapsed = _WHITESPACE_RE.sub(" ", text.strip().lower())
    stripped = _EDGE_PUNCT_RE.sub("", collapsed)
    return stripped or collapsed


def _texts_similar(ocr_norm: str, jab_norm: str) -> bool:
    """Return True if normalized OCR and JAB text strongly match."""
    if not ocr_norm or not jab_norm:
        return False
    if ocr_norm == jab_norm:
        return True
    if len(ocr_norm) >= 2 and ocr_norm in jab_norm:
        return True
    if len(jab_norm) >= 2 and jab_norm in ocr_norm:
        return True
    ratio = difflib.SequenceMatcher(None, ocr_norm, jab_norm).ratio()
    return ratio >= 0.72


def _split_ocr_line(item: OCRItem) -> list[tuple[str, Rect]]:
    """Split an OCR line into clickable text chunks when words span wide gaps or pins.

    Preserves natural multi-word labels (e.g. ``Pinout & Configuration``) while splitting
    distant columns or rows of STM32 pin labels (e.g. ``PA0  PA1  PA2`` or ``PC13 ... PB12``)
    so each pin gets its own accurate bounding box.
    """
    text = item.text.strip()
    if not text or not item.rect.is_valid:
        return []

    valid_words = [w for w in item.words if w.text.strip() and w.rect.is_valid]
    if len(valid_words) <= 1:
        return [(text, item.rect)]

    # Sort left-to-right for gap analysis.
    ordered = sorted(valid_words, key=lambda w: (w.rect.x, w.rect.y))

    # If the line contains multiple distinct STM32 pin tokens, expose each word separately
    # so individual chip pins (PA5, PC13, NRST, ...) can be clicked reliably.
    pin_count = sum(1 for w in ordered if _STM32_PIN_RE.match(w.text.strip()))
    if pin_count >= 2:
        return [(w.text.strip(), w.rect) for w in ordered]

    # Otherwise group contiguous words separated by modest horizontal gaps.
    gap_threshold = max(24, int(item.rect.height * 1.8))
    clusters: list[list[OCRItem]] = [[ordered[0]]]
    for word in ordered[1:]:
        prev = clusters[-1][-1]
        horiz_gap = word.rect.x - prev.rect.right
        vert_delta = abs(word.rect.center_y - prev.rect.center_y)
        if horiz_gap > gap_threshold or vert_delta > max(14, int(item.rect.height * 0.8)):
            clusters.append([word])
        else:
            clusters[-1].append(word)

    if len(clusters) == 1:
        return [(text, item.rect)]

    chunks: list[tuple[str, Rect]] = []
    for cluster in clusters:
        c_text = " ".join(w.text.strip() for w in cluster).strip()
        if not c_text:
            continue
        x1 = min(w.rect.x for w in cluster)
        y1 = min(w.rect.y for w in cluster)
        x2 = max(w.rect.right for w in cluster)
        y2 = max(w.rect.bottom for w in cluster)
        rect = Rect(x1, y1, max(1, x2 - x1), max(1, y2 - y1))
        chunks.append((c_text, rect))
    return chunks


def ocr_items_to_ui_elements(
    ocr_items: list[OCRItem],
    source_rect: Rect,
    window_rect: Rect,
    existing_jab_elements: list[UIElement],
    start_index: int = 1,
    *,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
) -> list[UIElement]:
    """Convert ``OCRItem`` results into ``UIElement`` refs deduplicated against JAB.

    Each retained OCR region becomes ``UIElement(ref="t<N>", source="ocr", role="ocr_text", ...)``
    with screen, window-relative, and ``0..1000`` normalized coordinates.

    Deduplication skips OCR items whose center or bounding box strongly overlaps an already
    discovered JAB widget with matching or similar text, while preserving custom-painted
    STM32CubeMX canvas labels (chip pins like ``PA5``/``PC13``, clock MHz fields, etc.).
    """
    # Pre-index informative JAB widgets once for fast overlap checks.
    jab_index: list[tuple[UIElement, list[str]]] = []
    for jab in existing_jab_elements:
        if not jab.screen_rect.is_valid:
            continue
        role_lower = jab.role.strip().lower()
        labels = [
            _normalize_text(raw)
            for raw in (jab.name, jab.value, jab.description)
            if raw and raw.strip()
        ]
        # Skip empty container panels so they never suppress canvas OCR labels.
        if not labels:
            continue
        if role_lower in _CONTAINER_ROLES and jab.screen_rect.area > max(1, window_rect.area) * 0.4:
            continue
        jab_index.append((jab, labels))

    results: list[UIElement] = []
    seen_ocr: list[tuple[str, Rect]] = []
    next_idx = start_index

    for item in ocr_items:
        for chunk_text, rel_rect in _split_ocr_line(item):
            norm_ocr = _normalize_text(chunk_text)
            if not norm_ocr:
                continue

            screen_rect = Rect(
                x=source_rect.x + round(rel_rect.x * scale_x),
                y=source_rect.y + round(rel_rect.y * scale_y),
                width=max(1, round(rel_rect.width * scale_x)),
                height=max(1, round(rel_rect.height * scale_y)),
            )

            # Deduplicate against already-captured JAB elements.
            duplicate = False
            for jab, jab_labels in jab_index:
                inter = screen_rect.intersect(jab.screen_rect)
                if not inter.is_valid:
                    continue

                ocr_coverage = inter.area / max(1, screen_rect.area)
                iou = screen_rect.iou(jab.screen_rect)
                center_in = jab.screen_rect.contains(screen_rect.center_x, screen_rect.center_y)

                if center_in or ocr_coverage >= 0.50 or iou >= 0.35:
                    if any(_texts_similar(norm_ocr, jl) for jl in jab_labels):
                        duplicate = True
                        break

                if iou >= 0.70:
                    best_ratio = max(
                        difflib.SequenceMatcher(None, norm_ocr, jl).ratio()
                        for jl in jab_labels
                    )
                    if best_ratio >= 0.45:
                        duplicate = True
                        break

            if duplicate:
                continue

            # Deduplicate near-identical OCR chunks against each other.
            if any(
                prev_text == norm_ocr and screen_rect.iou(prev_rect) >= 0.5
                for prev_text, prev_rect in seen_ocr
            ):
                continue

            seen_ocr.append((norm_ocr, screen_rect))
            results.append(
                UIElement(
                    ref=f"t{next_idx}",
                    source="ocr",
                    role="ocr_text",
                    name=chunk_text,
                    states=["visible"],
                    screen_rect=screen_rect,
                    window_rect=screen_rect.relative_to(window_rect),
                    norm_rect=screen_rect.to_normalized(window_rect),
                )
            )
            next_idx += 1

    return results


class WinRTOCRWorker:
    """Persistent, thread-safe Windows ``Windows.Media.Ocr`` PowerShell worker.

    Loads ``Windows.Media.Ocr.OcrEngine`` once on first use (preferring ``en-US`` when
    installed, falling back to user-profile languages) and streams image file paths over
    stdin/stdout for low-latency repeated OCR calls.
    """

    ocr_items_to_ui_elements = staticmethod(ocr_items_to_ui_elements)

    def __init__(
        self,
        startup_timeout_s: float = 15.0,
        call_timeout_s: float = 12.0,
    ) -> None:
        self._startup_timeout_s = startup_timeout_s
        self._call_timeout_s = call_timeout_s
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_queue: queue.Queue[str | None] | None = None
        self._stderr_lines: list[str] = []
        self._ready_info: dict[str, Any] = {}
        self._last_error: str = ""
        self._closed: bool = False

        # Ensure orphaned PowerShell workers are terminated when Python exits.
        weak_self = weakref.ref(self)

        def _atexit_cleanup() -> None:
            inst = weak_self()
            if inst is not None:
                inst.close()

        atexit.register(_atexit_cleanup)

    def __enter__(self) -> WinRTOCRWorker:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _is_alive_locked(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _stop_process_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._stdout_queue = None
        if proc is None:
            return

        try:
            if proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write("__EXIT__\n")
                    proc.stdin.flush()
                except OSError:
                    pass
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
        except OSError:
            pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

    def _read_json_line_locked(self, timeout_s: float) -> dict[str, Any] | None:
        """Read the next JSON object line from the worker stdout queue."""
        q = self._stdout_queue
        if q is None:
            return None

        # Skip stray blank or non-JSON lines if any occur before our JSON response.
        for _ in range(16):
            try:
                line = q.get(timeout=timeout_s)
            except queue.Empty:
                self._last_error = f"WinRT OCR worker timed out after {timeout_s:.1f}s."
                return None

            if line is None:
                err_tail = " ".join(self._stderr_lines[-3:]).strip()
                self._last_error = err_tail or "WinRT OCR worker terminated unexpectedly."
                return None

            stripped = line.strip()
            if not stripped:
                continue
            if not stripped.startswith("{"):
                continue
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
        return None

    def _start_locked(self) -> bool:
        """Spawn the persistent PowerShell WinRT OCR worker and await readiness."""
        if sys.platform != "win32":
            self._last_error = "WinRT OCR is only supported on Windows."
            self._ready_info = {
                "available": False,
                "language": "",
                "available_languages": [],
                "max_dimension": 0,
                "error": self._last_error,
            }
            return False

        self._stop_process_locked()
        self._stderr_lines.clear()
        self._last_error = ""

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "-"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creation_flags,
            )
        except OSError as exc:
            self._last_error = f"Failed to launch powershell.exe: {exc}"
            self._ready_info = {
                "available": False,
                "language": "",
                "available_languages": [],
                "max_dimension": 0,
                "error": self._last_error,
            }
            return False

        stdout_q: queue.Queue[str | None] = queue.Queue()
        stderr_buf = self._stderr_lines

        def _pump_stdout() -> None:
            assert proc.stdout is not None
            try:
                for raw_line in proc.stdout:
                    stdout_q.put(raw_line)
            except OSError:
                pass
            finally:
                stdout_q.put(None)

        def _pump_stderr() -> None:
            assert proc.stderr is not None
            try:
                for raw_line in proc.stderr:
                    text = raw_line.strip()
                    if text:
                        if len(stderr_buf) >= 20:
                            del stderr_buf[0]
                        stderr_buf.append(text)
            except OSError:
                pass

        threading.Thread(target=_pump_stdout, name="winrt-ocr-stdout", daemon=True).start()
        threading.Thread(target=_pump_stderr, name="winrt-ocr-stderr", daemon=True).start()

        self._proc = proc
        self._stdout_queue = stdout_q
        self._closed = False

        # Send the full script as a single line to `-Command -` so PowerShell begins
        # executing immediately and hands stdin cleanly over to `[Console]::In.ReadLine()`.
        encoded = base64.b64encode(_WINRT_OCR_PS_SCRIPT.encode("utf-8")).decode("ascii")
        bootstrap = (
            f"Invoke-Expression ([System.Text.Encoding]::UTF8.GetString("
            f"[Convert]::FromBase64String('{encoded}')))\n"
        )
        try:
            assert proc.stdin is not None
            proc.stdin.write(bootstrap)
            proc.stdin.flush()
        except OSError as exc:
            self._last_error = f"Failed writing bootstrap to PowerShell stdin: {exc}"
            self._stop_process_locked()
            self._ready_info = {
                "available": False,
                "language": "",
                "available_languages": [],
                "max_dimension": 0,
                "error": self._last_error,
            }
            return False

        ready = self._read_json_line_locked(self._startup_timeout_s)
        if not ready or not ready.get("ready"):
            err = (
                str(ready.get("error", ""))
                if isinstance(ready, dict) and ready.get("error")
                else self._last_error or "WinRT OCR worker failed to initialize."
            )
            avail_raw = ready.get("available_languages", []) if isinstance(ready, dict) else []
            avail_langs = (
                [str(avail_raw)]
                if isinstance(avail_raw, str)
                else [str(x) for x in avail_raw]
                if isinstance(avail_raw, list)
                else []
            )
            self._last_error = err
            self._ready_info = {
                "available": False,
                "language": "",
                "available_languages": avail_langs,
                "max_dimension": 0,
                "error": err,
            }
            self._stop_process_locked()
            return False

        avail_raw = ready.get("available_languages", [])
        avail_langs = (
            [str(avail_raw)]
            if isinstance(avail_raw, str)
            else [str(x) for x in avail_raw]
            if isinstance(avail_raw, list)
            else []
        )
        self._ready_info = {
            "available": True,
            "language": str(ready.get("language", "")),
            "available_languages": avail_langs,
            "max_dimension": int(ready.get("max_dimension", 2600) or 2600),
            "error": "",
        }
        return True

    def _ensure_started_locked(self) -> bool:
        if self._is_alive_locked() and self._ready_info.get("available"):
            return True
        return self._start_locked()

    def check_available(self) -> dict[str, Any]:
        """Verify WinRT OCR availability, lazily starting the worker if needed."""
        with self._lock:
            self._ensure_started_locked()
            return dict(self._ready_info)

    def _parse_ocr_payload(
        self,
        payload: dict[str, Any],
        inv_scale_x: float,
        inv_scale_y: float,
    ) -> list[OCRItem]:
        """Parse compact JSON returned by the PowerShell OCR worker into ``OCRItem`` list."""
        raw_lines = payload.get("lines", [])
        if isinstance(raw_lines, dict):
            raw_lines = [raw_lines]
        if not isinstance(raw_lines, list):
            return []

        items: list[OCRItem] = []
        for raw_line in raw_lines:
            if not isinstance(raw_line, dict):
                continue
            text = str(raw_line.get("text", "")).strip()
            rect_arr = raw_line.get("rect", [0, 0, 0, 0])
            if not text or not isinstance(rect_arr, list) or len(rect_arr) != 4:
                continue

            lx, ly, lw, lh = (
                round(float(rect_arr[0]) * inv_scale_x),
                round(float(rect_arr[1]) * inv_scale_y),
                max(1, round(float(rect_arr[2]) * inv_scale_x)),
                max(1, round(float(rect_arr[3]) * inv_scale_y)),
            )

            raw_words = raw_line.get("words", [])
            if isinstance(raw_words, dict):
                raw_words = [raw_words]
            words: list[OCRItem] = []
            if isinstance(raw_words, list):
                for raw_word in raw_words:
                    if not isinstance(raw_word, dict):
                        continue
                    w_text = str(raw_word.get("text", "")).strip()
                    w_arr = raw_word.get("rect", [0, 0, 0, 0])
                    if not w_text or not isinstance(w_arr, list) or len(w_arr) != 4:
                        continue
                    wx = round(float(w_arr[0]) * inv_scale_x)
                    wy = round(float(w_arr[1]) * inv_scale_y)
                    ww = max(1, round(float(w_arr[2]) * inv_scale_x))
                    wh = max(1, round(float(w_arr[3]) * inv_scale_y))
                    words.append(OCRItem(text=w_text, rect=Rect(wx, wy, ww, wh), level="word"))

            items.append(
                OCRItem(
                    text=text,
                    rect=Rect(lx, ly, lw, lh),
                    level="line",
                    words=words,
                )
            )
        return items

    def recognize_image(self, pil_image: Image.Image, upscale: float = 1.0) -> list[OCRItem]:
        """Run Windows OCR on ``pil_image`` and return bounding-boxed ``OCRItem`` lines.

        Thread-safe, lazily starts the persistent PowerShell worker, and performs one
        automatic restart if the worker died unexpectedly. Set ``upscale > 1.0`` (e.g.
        ``2.0``) on zoomed crops to improve recognition of tiny 7pt pin labels.
        """
        orig_w, orig_h = pil_image.size
        if orig_w < 2 or orig_h < 2:
            return []

        with self._lock:
            if not self._ensure_started_locked():
                return []

            max_dim = int(self._ready_info.get("max_dimension") or 2600)
            ocr_img = pil_image if pil_image.mode in ("RGB", "RGBA") else pil_image.convert("RGB")
            inv_scale_x = 1.0
            inv_scale_y = 1.0

            eff_scale = max(1.0, float(upscale))
            target_w = round(orig_w * eff_scale)
            target_h = round(orig_h * eff_scale)
            if max_dim > 0 and max(target_w, target_h) > max_dim:
                ratio = max_dim / float(max(orig_w, orig_h))
                target_w = max(2, round(orig_w * ratio))
                target_h = max(2, round(orig_h * ratio))

            if target_w != orig_w or target_h != orig_h:
                ocr_img = ocr_img.resize((target_w, target_h), Image.Resampling.LANCZOS)
                inv_scale_x = orig_w / float(target_w)
                inv_scale_y = orig_h / float(target_h)

            tmp_path = ""
            try:
                with tempfile.NamedTemporaryFile(
                    prefix="stm32mx_ocr_",
                    suffix=".png",
                    delete=False,
                ) as tmp_file:
                    tmp_path = tmp_file.name
                ocr_img.save(tmp_path, format="PNG")

                # Allow up to 1 automatic restart if the persistent worker died.
                for attempt in range(2):
                    if attempt == 1:
                        if not self._start_locked():
                            return []

                    if not self._is_alive_locked() or self._proc is None or self._proc.stdin is None:
                        if attempt == 0:
                            continue
                        return []

                    try:
                        self._proc.stdin.write(tmp_path + "\n")
                        self._proc.stdin.flush()
                    except OSError as exc:
                        self._last_error = f"Failed writing to WinRT OCR worker: {exc}"
                        self._stop_process_locked()
                        continue

                    resp = self._read_json_line_locked(self._call_timeout_s)
                    if resp is None:
                        self._stop_process_locked()
                        continue

                    if not resp.get("ok"):
                        self._last_error = str(resp.get("error", "WinRT OCR recognition failed."))
                        return []

                    return self._parse_ocr_payload(resp, inv_scale_x, inv_scale_y)

                return []
            finally:
                if tmp_path:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

    def close(self) -> None:
        """Cleanly terminate the background PowerShell OCR process."""
        with self._lock:
            self._closed = True
            self._stop_process_locked()


# ---------------------------------------------------------------------------
# 4. CaptureEngine (Win32 PrintWindow, MSS fallback, Overlay, Encoding, Diff)
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=8)
def _load_overlay_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a crisp TrueType font on Windows with graceful Pillow fallback."""
    font_candidates = (
        Path(r"C:\Windows\Fonts\segoeuib.ttf"),
        Path(r"C:\Windows\Fonts\segoeui.ttf"),
        Path(r"C:\Windows\Fonts\arialbd.ttf"),
        Path(r"C:\Windows\Fonts\arial.ttf"),
        Path(r"C:\Windows\Fonts\consolab.ttf"),
    )
    for path in font_candidates:
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _is_image_blank(image: Image.Image) -> bool:
    """Return True if an RGB image is completely black / unrendered."""
    extrema = image.getextrema()
    if isinstance(extrema, tuple) and len(extrema) >= 3 and isinstance(extrema[0], tuple):
        if all(int(hi) <= 2 for _, hi in extrema[:3]):
            return True
    elif isinstance(extrema, tuple) and len(extrema) == 2 and isinstance(extrema[1], int):
        if extrema[1] <= 2:
            return True

    # Also catch hardware-accelerated windows where only the title bar painted and the
    # interior client canvas is solid zero black.
    w, h = image.size
    if w >= 60 and h >= 60:
        margin_x = max(8, w // 10)
        margin_y = max(36, h // 8)
        if margin_x * 2 < w and margin_y < h - 8:
            interior = image.crop((margin_x, margin_y, w - margin_x, h - 8))
            i_extrema = interior.getextrema()
            if (
                isinstance(i_extrema, tuple)
                and len(i_extrema) >= 3
                and isinstance(i_extrema[0], tuple)
                and all(int(hi) == 0 for _, hi in i_extrema[:3])
            ):
                return True
    return False


def _rect_overlap_area(
    a: tuple[int, int, int, int],
    b: tuple[int, int, int, int],
) -> int:
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    if ix2 <= ix1 or iy2 <= iy1:
        return 0
    return (ix2 - ix1) * (iy2 - iy1)


def _choose_element_color(element: UIElement) -> tuple[int, int, int]:
    """Choose a high-contrast color for Set-of-Marks boxes and pill tags."""
    if element.source == "ocr" or element.ref.startswith("t"):
        return (5, 150, 105)  # Emerald / teal for OCR elements

    role = element.role.strip().lower()
    if role in {
        "push button",
        "toggle button",
        "page tab",
        "menu",
        "menu item",
        "check box menu item",
        "radio button menu item",
        "hyperlink",
        "icon",
    }:
        return (234, 88, 12)  # Vibrant orange for primary click actions
    return (37, 99, 235)  # High-contrast royal blue for trees/tables/inputs/other JAB


class CaptureEngine:
    """Window/desktop screen capture, Set-of-Marks overlay, adaptive encoder, and visual diff."""

    @staticmethod
    def capture_screen_rect(rect: Rect) -> tuple[Image.Image, str]:
        """Capture any desktop rectangle via ``mss.MSS()``."""
        if not rect.is_valid:
            raise ValueError(f"Cannot capture invalid rectangle: {rect}")

        monitor = {
            "left": int(rect.x),
            "top": int(rect.y),
            "width": int(rect.width),
            "height": int(rect.height),
        }
        with mss.MSS() as sct:
            sct_img = sct.grab(monitor)
            image = Image.frombytes("RGB", sct_img.size, sct_img.bgra, "raw", "BGRX")
        return image, "mss"

    @classmethod
    def _capture_printwindow(cls, hwnd: int, window_rect: Rect) -> Image.Image | None:
        """Capture a Win32 window via ``PrintWindow(PW_RENDERFULLCONTENT)`` + ``GetDIBits``."""
        if _USER32 is None or _GDI32 is None or hwnd <= 0:
            return None

        if _USER32.IsIconic(wintypes.HWND(hwnd)):
            return None

        # Query the window's true Win32 rect so PrintWindow captures cleanly even when
        # ``window_rect`` comes from DwmGetWindowAttribute (without invisible 7px shadow).
        raw_rect_struct = wintypes.RECT()
        if _USER32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(raw_rect_struct)):
            raw_rect = Rect(
                int(raw_rect_struct.left),
                int(raw_rect_struct.top),
                int(raw_rect_struct.right - raw_rect_struct.left),
                int(raw_rect_struct.bottom - raw_rect_struct.top),
            )
        else:
            raw_rect = window_rect

        cap_w = raw_rect.width if raw_rect.is_valid else window_rect.width
        cap_h = raw_rect.height if raw_rect.is_valid else window_rect.height
        if cap_w <= 0 or cap_h <= 0:
            return None

        wnd_dc = None
        mem_dc = None
        hbitmap = None
        old_obj = None
        try:
            wnd_dc = _USER32.GetWindowDC(wintypes.HWND(hwnd))
            if not wnd_dc:
                return None

            mem_dc = _GDI32.CreateCompatibleDC(wnd_dc)
            if not mem_dc:
                return None

            hbitmap = _GDI32.CreateCompatibleBitmap(wnd_dc, cap_w, cap_h)
            if not hbitmap:
                return None

            old_obj = _GDI32.SelectObject(mem_dc, hbitmap)
            if not old_obj:
                return None

            ok = _USER32.PrintWindow(wintypes.HWND(hwnd), mem_dc, _PW_RENDERFULLCONTENT)
            if not ok:
                return None

            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = cap_w
            bmi.bmiHeader.biHeight = -cap_h  # Top-down DIB
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = _BI_RGB

            buf = ctypes.create_string_buffer(cap_w * cap_h * 4)
            scanlines = _GDI32.GetDIBits(
                mem_dc,
                hbitmap,
                0,
                cap_h,
                buf,
                ctypes.byref(bmi),
                _DIB_RGB_COLORS,
            )
            if scanlines <= 0:
                return None

            img = Image.frombuffer("RGB", (cap_w, cap_h), buf, "raw", "BGRX", 0, 1).copy()
        finally:
            if mem_dc and old_obj:
                _GDI32.SelectObject(mem_dc, old_obj)
            if hbitmap:
                _GDI32.DeleteObject(hbitmap)
            if mem_dc:
                _GDI32.DeleteDC(mem_dc)
            if wnd_dc:
                _USER32.ReleaseDC(wintypes.HWND(hwnd), wnd_dc)

        # Align captured bitmap to requested ``window_rect`` if DWM bounds were inset.
        if raw_rect.is_valid and window_rect.is_valid and (
            raw_rect.x != window_rect.x
            or raw_rect.y != window_rect.y
            or raw_rect.width != window_rect.width
            or raw_rect.height != window_rect.height
        ):
            dx = window_rect.x - raw_rect.x
            dy = window_rect.y - raw_rect.y
            if (
                dx >= 0
                and dy >= 0
                and dx + window_rect.width <= cap_w
                and dy + window_rect.height <= cap_h
            ):
                img = img.crop((dx, dy, dx + window_rect.width, dy + window_rect.height))

        return img

    @classmethod
    def capture_window(
        cls,
        hwnd: int,
        window_rect: Rect,
        prefer_desktop: bool = False,
    ) -> tuple[Image.Image, str]:
        """Capture an application window, falling back to desktop ``mss.MSS()`` if needed.

        When ``prefer_desktop=False`` (default), attempts Win32 ``PrintWindow`` with
        ``PW_RENDERFULLCONTENT`` first so occluded windows can still be captured cleanly.
        If ``PrintWindow`` fails or returns a blank/black frame—or when ``prefer_desktop=True``
        (e.g. to include floating Swing popups/menus)—falls back to ``mss.MSS()``.
        """
        if not window_rect.is_valid:
            if _USER32 is not None and hwnd > 0:
                rect_s = wintypes.RECT()
                if _USER32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect_s)):
                    window_rect = Rect(
                        int(rect_s.left),
                        int(rect_s.top),
                        int(rect_s.right - rect_s.left),
                        int(rect_s.bottom - rect_s.top),
                    )
            if not window_rect.is_valid:
                raise ValueError(f"Invalid window_rect for hwnd={hwnd}: {window_rect}")

        if prefer_desktop:
            return cls.capture_screen_rect(window_rect)

        captured = cls._capture_printwindow(hwnd, window_rect)
        if captured is not None and not _is_image_blank(captured):
            return captured, "printwindow"

        img, _ = cls.capture_screen_rect(window_rect)
        return img, "mss_fallback"

    @staticmethod
    def render_overlay(
        image: Image.Image,
        elements: list[UIElement],
        source_rect: Rect,
        window_rect: Rect,
        overlay: OverlayMode,
    ) -> Image.Image:
        """Render Set-of-Marks (``som``) and/or ``0..1000`` coordinate grid onto a copy."""
        if overlay == "none":
            return image.copy()

        base = image.convert("RGBA")
        w, h = base.size
        if w <= 0 or h <= 0 or not source_rect.is_valid:
            return base.convert("RGB")

        scale_x = w / float(source_rect.width)
        scale_y = h / float(source_rect.height)

        alpha_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        alpha_draw = ImageDraw.Draw(alpha_layer)

        font_size = 11 if min(w, h) < 700 else 12
        font = _load_overlay_font(font_size)
        grid_font = _load_overlay_font(max(10, font_size - 1))

        placed_pills: list[tuple[int, int, int, int]] = []

        # 1. Optional 0..1000 normalized coordinate grid.
        if overlay in ("grid", "som+grid") and window_rect.is_valid:
            grid_line_rgba = (20, 20, 20, 82)
            grid_highlight_rgba = (255, 255, 255, 58)
            pill_bg = (15, 23, 42, 215)
            pill_fg = (248, 250, 252, 255)

            for step in range(100, 1000, 100):
                # Vertical grid line at normalized X = step.
                sx = window_rect.x + (step / 1000.0) * window_rect.width
                ix = round((sx - source_rect.x) * scale_x)
                if 0 <= ix < w:
                    alpha_draw.line([(ix, 0), (ix, h - 1)], fill=grid_line_rgba, width=1)
                    if ix + 1 < w:
                        alpha_draw.line([(ix + 1, 0), (ix + 1, h - 1)], fill=grid_highlight_rgba, width=1)
                    label = str(step)
                    tb = alpha_draw.textbbox((0, 0), label, font=grid_font)
                    tw = tb[2] - tb[0]
                    th = tb[3] - tb[1]
                    pw = tw + 6
                    ph = th + 4
                    px1 = max(2, min(w - pw - 2, ix - pw // 2))
                    py1 = 3
                    px2 = px1 + pw
                    py2 = py1 + ph
                    alpha_draw.rounded_rectangle([px1, py1, px2, py2], radius=3, fill=pill_bg)
                    alpha_draw.text((px1 + 3 - tb[0], py1 + 2 - tb[1]), label, font=grid_font, fill=pill_fg)
                    placed_pills.append((px1, py1, px2, py2))

                # Horizontal grid line at normalized Y = step.
                sy = window_rect.y + (step / 1000.0) * window_rect.height
                iy = round((sy - source_rect.y) * scale_y)
                if 0 <= iy < h:
                    alpha_draw.line([(0, iy), (w - 1, iy)], fill=grid_line_rgba, width=1)
                    if iy + 1 < h:
                        alpha_draw.line([(0, iy + 1), (w - 1, iy + 1)], fill=grid_highlight_rgba, width=1)
                    label = str(step)
                    tb = alpha_draw.textbbox((0, 0), label, font=grid_font)
                    tw = tb[2] - tb[0]
                    th = tb[3] - tb[1]
                    pw = tw + 6
                    ph = th + 4
                    px1 = 3
                    py1 = max(2, min(h - ph - 2, iy - ph // 2))
                    px2 = px1 + pw
                    py2 = py1 + ph
                    alpha_draw.rounded_rectangle([px1, py1, px2, py2], radius=3, fill=pill_bg)
                    alpha_draw.text((px1 + 3 - tb[0], py1 + 2 - tb[1]), label, font=grid_font, fill=pill_fg)
                    placed_pills.append((px1, py1, px2, py2))

        # 2. Optional Set-of-Marks boxes & collision-avoiding ref pills.
        visible_boxes: list[tuple[UIElement, tuple[int, int, int, int], tuple[int, int, int]]] = []
        if overlay in ("som", "som+grid"):
            for el in elements:
                if not el.screen_rect.is_valid:
                    continue
                inter = el.screen_rect.intersect(source_rect)
                if not inter.is_valid:
                    continue

                bx1 = max(0, min(w - 1, round((el.screen_rect.x - source_rect.x) * scale_x)))
                by1 = max(0, min(h - 1, round((el.screen_rect.y - source_rect.y) * scale_y)))
                bx2 = max(bx1 + 1, min(w - 1, round((el.screen_rect.right - source_rect.x) * scale_x)))
                by2 = max(by1 + 1, min(h - 1, round((el.screen_rect.bottom - source_rect.y) * scale_y)))
                color = _choose_element_color(el)
                visible_boxes.append((el, (bx1, by1, bx2, by2), color))

            # Pass 1: subtle fills + crisp borders on alpha layer.
            for _, (bx1, by1, bx2, by2), (r, g, b) in visible_boxes:
                alpha_draw.rectangle([bx1, by1, bx2, by2], fill=(r, g, b, 24))
                line_w = 1 if min(bx2 - bx1, by2 - by1) < 18 else 2
                alpha_draw.rectangle([bx1, by1, bx2, by2], outline=(r, g, b, 235), width=line_w)

        composited = Image.alpha_composite(base, alpha_layer).convert("RGB")
        if not visible_boxes:
            return composited

        # Pass 2: draw high-contrast ref pills on top with collision avoidance.
        draw = ImageDraw.Draw(composited)
        for el, (bx1, by1, bx2, by2), color in visible_boxes:
            tag = el.ref or "?"
            tb = draw.textbbox((0, 0), tag, font=font)
            tw = tb[2] - tb[0]
            th = tb[3] - tb[1]
            pw = tw + 8
            ph = th + 4

            candidates = [
                (bx1, by1 - ph - 1),
                (bx1 + 1, by1 + 1),
                (bx2 - pw, by1 - ph - 1),
                (bx1, by2 + 1),
                (bx1 - pw - 2, by1),
                (bx2 + 2, by1),
                (bx2 - pw, by2 + 1),
                (bx1 + pw + 2, by1 - ph - 1),
                (bx1, by1 - 2 * ph - 3),
                (bx1, by2 + ph + 3),
            ]

            best_rect: tuple[int, int, int, int] | None = None
            best_overlap = 10**12
            for cx, cy in candidates:
                px1 = max(1, min(w - pw - 1, cx))
                py1 = max(1, min(h - ph - 1, cy))
                cand = (px1, py1, px1 + pw, py1 + ph)
                overlap = sum(_rect_overlap_area(cand, prev) for prev in placed_pills)
                if overlap == 0:
                    best_rect = cand
                    best_overlap = 0
                    break
                if overlap < best_overlap:
                    best_overlap = overlap
                    best_rect = cand

            assert best_rect is not None
            px1, py1, px2, py2 = best_rect
            placed_pills.append(best_rect)

            # Draw pill with crisp white halo border so it stands out on light or dark themes.
            draw.rounded_rectangle(
                [px1 - 1, py1 - 1, px2 + 1, py2 + 1],
                radius=4,
                fill=(255, 255, 255),
            )
            draw.rounded_rectangle(
                [px1, py1, px2, py2],
                radius=3,
                fill=color,
            )
            draw.text((px1 + 4 - tb[0], py1 + 2 - tb[1]), tag, font=font, fill=(255, 255, 255))

        return composited

    @staticmethod
    def encode_capture(
        image: Image.Image,
        source_rect: Rect,
        window_rect: Rect,
        capture_method: str,
        max_dim: int = 1280,
        fmt: ImageFormat = "jpeg",
        quality: int = 82,
        save_path: str = "",
        latency_ms: float = 0.0,
        max_bytes: int = 900_000,
    ) -> CaptureResult:
        """Resize if needed and encode to JPEG/PNG while honoring ``max_bytes``."""
        img = image if image.mode == "RGB" else image.convert("RGB")
        w, h = img.size
        if max_dim > 0 and max(w, h) > max_dim:
            ratio = max_dim / float(max(w, h))
            new_w = max(1, round(w * ratio))
            new_h = max(1, round(h * ratio))
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

        fmt_lower = fmt.lower()
        if fmt_lower not in ("jpeg", "png"):
            raise ValueError(f"Unsupported image format: {fmt!r}")

        def _encode(target: Image.Image, q: int, png_level: int = 6) -> bytes:
            buf = io.BytesIO()
            if fmt_lower == "jpeg":
                target.save(buf, format="JPEG", quality=q, optimize=True)
            else:
                target.save(buf, format="PNG", optimize=True, compress_level=png_level)
            return buf.getvalue()

        mime_type = "image/jpeg" if fmt_lower == "jpeg" else "image/png"
        data = b""

        if fmt_lower == "jpeg":
            q_start = max(10, min(95, int(quality)))
            quality_steps = [q_start]
            for step in (70, 55, 42):
                if step < quality_steps[-1]:
                    quality_steps.append(step)

            for q_try in quality_steps:
                data = _encode(img, q_try)
                if max_bytes <= 0 or len(data) <= max_bytes:
                    break

            # If still above max_bytes, progressively downscale.
            min_q = quality_steps[-1]
            while max_bytes > 0 and len(data) > max_bytes and max(img.size) > 320:
                cw, ch = img.size
                img = img.resize(
                    (max(1, round(cw * 0.85)), max(1, round(ch * 0.85))),
                    Image.Resampling.LANCZOS,
                )
                data = _encode(img, min_q)
        else:
            data = _encode(img, quality, png_level=6)
            if max_bytes > 0 and len(data) > max_bytes:
                data = _encode(img, quality, png_level=9)
            while max_bytes > 0 and len(data) > max_bytes and max(img.size) > 320:
                cw, ch = img.size
                img = img.resize(
                    (max(1, round(cw * 0.85)), max(1, round(ch * 0.85))),
                    Image.Resampling.LANCZOS,
                )
                data = _encode(img, quality, png_level=9)

        saved_path = ""
        if save_path:
            out_path = Path(save_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            ext = out_path.suffix.lower()
            if ext == ".png" and fmt_lower != "png":
                img.save(out_path, format="PNG", optimize=True)
            elif ext in (".jpg", ".jpeg") and fmt_lower != "jpeg":
                img.save(out_path, format="JPEG", quality=max(10, min(95, int(quality))), optimize=True)
            else:
                out_path.write_bytes(data)
            saved_path = str(out_path.resolve())

        out_w, out_h = img.size
        scale_x = source_rect.width / float(out_w) if out_w > 0 else 1.0
        scale_y = source_rect.height / float(out_h) if out_h > 0 else 1.0

        return CaptureResult(
            image_bytes=data,
            mime_type=mime_type,
            image_width=out_w,
            image_height=out_h,
            source_rect=source_rect,
            window_rect=window_rect,
            scale_x=scale_x,
            scale_y=scale_y,
            capture_method=capture_method,
            saved_path=saved_path,
            latency_ms=latency_ms,
        )

    @staticmethod
    def compute_visual_diff(img_a: Image.Image, img_b: Image.Image) -> float:
        """Compute normalized mean pixel delta (``0.0..1.0``) on 160x90 grayscale thumbnails."""
        thumb_a = img_a.convert("L").resize((160, 90), Image.Resampling.BILINEAR)
        thumb_b = img_b.convert("L").resize((160, 90), Image.Resampling.BILINEAR)
        diff = ImageChops.difference(thumb_a, thumb_b)
        mean_delta = ImageStat.Stat(diff).mean[0] / 255.0
        return max(0.0, min(1.0, float(mean_delta)))


__all__ = [
    "PANE_NORMALIZED_RECTS",
    "CoordinateMapper",
    "WinRTOCRWorker",
    "ocr_items_to_ui_elements",
    "CaptureEngine",
]
