"""Unit tests for data models, Rect geometry, CoordinateMapper, and SessionConfig."""

from __future__ import annotations

import pytest

from stm32cubemx_mcp.capture_vision import PANE_NORMALIZED_RECTS, CoordinateMapper
from stm32cubemx_mcp.config import SessionConfig
from stm32cubemx_mcp.models import (
    CaptureResult,
    Rect,
    UIElement,
    UIObservation,
    WindowInfo,
)


# ---------------------------------------------------------------------------
# Rect geometry & normalization tests
# ---------------------------------------------------------------------------


class TestRect:
    """Comprehensive tests for Rect properties and geometric operations."""

    def test_basic_properties_and_to_dict(self) -> None:
        r = Rect(10, 20, 100, 50)
        assert r.right == 110
        assert r.bottom == 70
        assert r.center_x == 60
        assert r.center_y == 45
        assert r.area == 5000
        assert r.is_valid is True
        assert r.to_dict() == {"x": 10, "y": 20, "width": 100, "height": 50}

    @pytest.mark.parametrize(
        ("width", "height"),
        [
            (0, 10),
            (10, 0),
            (0, 0),
            (-5, 10),
            (10, -5),
            (-4, -8),
        ],
    )
    def test_invalid_and_zero_area_rects(self, width: int, height: int) -> None:
        r = Rect(5, 5, width, height)
        assert r.is_valid is False
        assert r.area == 0

    def test_contains_bounds(self) -> None:
        r = Rect(10, 20, 100, 50)
        # Top-left inclusive
        assert r.contains(10, 20) is True
        # Interior
        assert r.contains(60, 45) is True
        # Right / bottom exclusive
        assert r.contains(109, 69) is True
        assert r.contains(110, 45) is False
        assert r.contains(60, 70) is False
        assert r.contains(9, 20) is False
        assert r.contains(10, 19) is False
        # Zero-sized rect contains nothing
        assert Rect(10, 20, 0, 0).contains(10, 20) is False

    def test_contains_negative_monitor_coords(self) -> None:
        r = Rect(-1920, -100, 800, 600)
        assert r.contains(-1920, -100) is True
        assert r.contains(-1500, 200) is True
        assert r.contains(-1120, 200) is False
        assert r.contains(-1500, 500) is False

    def test_intersect_cases(self) -> None:
        a = Rect(0, 0, 100, 100)
        b = Rect(50, 50, 100, 100)
        inter = a.intersect(b)
        assert inter == Rect(50, 50, 50, 50)
        assert inter.area == 2500

        # Full containment
        inner = Rect(20, 30, 10, 15)
        assert a.intersect(inner) == inner

        # Disjoint
        far = Rect(200, 200, 50, 50)
        disjoint = a.intersect(far)
        assert disjoint.is_valid is False
        assert disjoint.area == 0

        # Touching edge only -> zero-area intersection
        touching = Rect(100, 0, 50, 100)
        edge = a.intersect(touching)
        assert edge.width == 0
        assert edge.area == 0
        assert edge.is_valid is False

    def test_iou_cases(self) -> None:
        a = Rect(0, 0, 100, 100)
        assert a.iou(Rect(0, 0, 100, 100)) == pytest.approx(1.0)
        assert a.iou(Rect(200, 200, 100, 100)) == 0.0
        assert a.iou(Rect(100, 0, 100, 100)) == 0.0

        # Half overlap: inter = 50*100 = 5000, union = 10000 + 10000 - 5000 = 15000
        b = Rect(50, 0, 100, 100)
        assert a.iou(b) == pytest.approx(5000 / 15000)

        # Degenerate zero-area rects
        zero = Rect(0, 0, 0, 0)
        assert zero.iou(a) == 0.0
        assert zero.iou(zero) == 0.0

    def test_relative_to(self) -> None:
        origin = Rect(-1920, 100, 1600, 900)
        child = Rect(-1820, 250, 300, 40)
        assert child.relative_to(origin) == Rect(100, 150, 300, 40)

    def test_to_normalized_normal_clamped_and_invalid(self) -> None:
        ref = Rect(100, 200, 1000, 500)
        # Exact full match
        assert ref.to_normalized(ref) == [0, 0, 1000, 1000]

        # Exact interior box
        box = Rect(350, 325, 500, 250)
        assert box.to_normalized(ref) == [250, 250, 750, 750]

        # Clamped when extending outside reference
        oversized = Rect(-50, 100, 2000, 1000)
        assert oversized.to_normalized(ref) == [0, 0, 1000, 1000]

        # Negative multi-monitor reference
        neg_ref = Rect(-1920, -1080, 1920, 1080)
        mid = Rect(-960, -540, 480, 270)
        assert mid.to_normalized(neg_ref) == [500, 500, 750, 750]

        # Invalid/zero reference -> [0, 0, 0, 0]
        assert box.to_normalized(Rect(0, 0, 0, 500)) == [0, 0, 0, 0]
        assert box.to_normalized(Rect(0, 0, 500, 0)) == [0, 0, 0, 0]
        assert box.to_normalized(Rect(0, 0, -10, 500)) == [0, 0, 0, 0]


# ---------------------------------------------------------------------------
# CoordinateMapper tests across all 4 spaces & multi-monitor offsets
# ---------------------------------------------------------------------------


class TestCoordinateMapper:
    """Tests for CoordinateMapper point, rect, and pane preset resolution."""

    @staticmethod
    def _make_capture(
        source_rect: Rect,
        window_rect: Rect,
        img_w: int,
        img_h: int,
    ) -> CaptureResult:
        return CaptureResult(
            image_bytes=b"fake",
            mime_type="image/jpeg",
            image_width=img_w,
            image_height=img_h,
            source_rect=source_rect,
            window_rect=window_rect,
            scale_x=source_rect.width / float(img_w),
            scale_y=source_rect.height / float(img_h),
            capture_method="printwindow",
        )

    @pytest.mark.parametrize(
        "win_rect",
        [
            Rect(0, 0, 1600, 900),
            Rect(1920, 120, 1280, 800),
            Rect(-1920, -240, 1600, 900),
        ],
    )
    def test_to_screen_point_all_four_spaces(self, win_rect: Rect) -> None:
        # 1. normalized
        assert CoordinateMapper.to_screen_point(0, 0, "normalized", win_rect) == (
            win_rect.x,
            win_rect.y,
        )
        assert CoordinateMapper.to_screen_point(500, 500, "normalized", win_rect) == (
            win_rect.x + win_rect.width // 2,
            win_rect.y + win_rect.height // 2,
        )
        # 1000 is clamped inside the window to (right - 1, bottom - 1)
        assert CoordinateMapper.to_screen_point(1000, 1000, "normalized", win_rect) == (
            win_rect.right - 1,
            win_rect.bottom - 1,
        )
        # Out-of-range values clamp cleanly
        assert CoordinateMapper.to_screen_point(-50, 2000, "normalized", win_rect) == (
            win_rect.x,
            win_rect.bottom - 1,
        )

        # 2. window
        assert CoordinateMapper.to_screen_point(120, 45, "window", win_rect) == (
            win_rect.x + 120,
            win_rect.y + 45,
        )

        # 3. image (with cropped source_rect and 2x scale factor)
        crop_rect = Rect(win_rect.x + 200, win_rect.y + 100, 800, 400)
        cap = self._make_capture(crop_rect, win_rect, img_w=400, img_h=200)
        assert CoordinateMapper.to_screen_point(50, 25, "image", win_rect, cap) == (
            crop_rect.x + 100,
            crop_rect.y + 50,
        )
        # image fallback when last_capture is None -> behaves like window space
        assert CoordinateMapper.to_screen_point(50, 25, "image", win_rect, None) == (
            win_rect.x + 50,
            win_rect.y + 25,
        )

        # 4. screen
        assert CoordinateMapper.to_screen_point(-500.4, 300.6, "screen", win_rect) == (
            -500,
            301,
        )

    def test_to_screen_point_invalid_window_and_space(self) -> None:
        invalid_win = Rect(100, 200, 0, 0)
        assert CoordinateMapper.to_screen_point(500, 500, "normalized", invalid_win) == (
            100,
            200,
        )
        with pytest.raises(ValueError, match="Unsupported coord_space"):
            CoordinateMapper.to_screen_point(0, 0, "bogus", Rect(0, 0, 100, 100))  # type: ignore[arg-type]

    def test_to_screen_rect_all_spaces_and_swapped_coords(self) -> None:
        win = Rect(-1600, 100, 1000, 500)
        crop = Rect(-1400, 200, 600, 300)
        cap = self._make_capture(crop, win, img_w=300, img_h=150)

        # Normalized: normal and swapped yield identical Rect, and 0..1000 spans full width/height
        full_norm = CoordinateMapper.to_screen_rect(0, 0, 1000, 1000, "normalized", win)
        assert full_norm == win

        r_norm = CoordinateMapper.to_screen_rect(200, 100, 800, 900, "normalized", win)
        r_norm_swapped = CoordinateMapper.to_screen_rect(800, 900, 200, 100, "normalized", win)
        assert r_norm == Rect(-1400, 150, 600, 400)
        assert r_norm_swapped == r_norm

        # Window space (swapped X only)
        r_win = CoordinateMapper.to_screen_rect(400, 50, 100, 250, "window", win)
        assert r_win == Rect(-1500, 150, 300, 200)

        # Image space (swapped Y only)
        r_img = CoordinateMapper.to_screen_rect(10, 100, 110, 20, "image", win, cap)
        assert r_img == Rect(-1400 + 20, 200 + 40, 200, 160)

        # Screen space (both swapped, negative coordinates)
        r_scr = CoordinateMapper.to_screen_rect(-100, 500, -500, 100, "screen", win)
        assert r_scr == Rect(-500, 100, 400, 400)

    def test_pane_to_screen_rect_all_six_panes(self) -> None:
        expected_panes = {
            "full",
            "top_bar",
            "categories",
            "mode_config",
            "pinout_canvas",
            "clock_canvas",
        }
        assert set(PANE_NORMALIZED_RECTS.keys()) == expected_panes

        win = Rect(-1000, 200, 1000, 1000)
        for pane_name, (nx1, ny1, nx2, ny2) in PANE_NORMALIZED_RECTS.items():
            resolved = CoordinateMapper.pane_to_screen_rect(pane_name, win)
            assert resolved == Rect(
                win.x + nx1,
                win.y + ny1,
                nx2 - nx1,
                ny2 - ny1,
            )
            assert resolved.is_valid is True

        # Case/whitespace insensitivity
        assert CoordinateMapper.pane_to_screen_rect("  Pinout_Canvas ", win) == (
            CoordinateMapper.pane_to_screen_rect("pinout_canvas", win)
        )

        # Unknown pane raises ValueError
        with pytest.raises(ValueError, match="Unknown pane preset"):
            CoordinateMapper.pane_to_screen_rect("nonexistent_pane", win)


# ---------------------------------------------------------------------------
# SessionConfig tests
# ---------------------------------------------------------------------------


class TestSessionConfig:
    """Tests for SessionConfig.from_env() and vision-mode gating."""

    _ENV_KEYS = (
        "STM32MX_VISION_MODE",
        "STM32MX_COORD_SPACE",
        "STM32MX_OVERLAY",
        "STM32MX_IMAGE_DETAIL",
        "STM32MX_IMAGE_FORMAT",
        "STM32MX_OCR_ENABLED",
        "STM32MX_JAB_ENABLED",
        "STM32MX_SCREENSHOT_DIR",
    )

    def _clear_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for key in self._ENV_KEYS:
            monkeypatch.delenv(key, raising=False)

    def test_from_env_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._clear_env(monkeypatch)
        monkeypatch.setattr(
            "stm32cubemx_mcp.config.discover_cubemx_installation",
            lambda override_dir=None: {"install_dir": "", "exe_path": ""},
        )
        cfg = SessionConfig.from_env()
        assert cfg.vision_mode == "on"
        assert cfg.default_coord_space == "normalized"
        assert cfg.default_overlay == "som"
        assert cfg.image_detail == "standard"
        assert cfg.max_image_dim == 1280
        assert cfg.image_format == "jpeg"
        assert cfg.ocr_enabled is True
        assert cfg.jab_enabled is True
        assert cfg.screenshot_dir == ""

    def test_from_env_overrides(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._clear_env(monkeypatch)
        monkeypatch.setattr(
            "stm32cubemx_mcp.config.discover_cubemx_installation",
            lambda override_dir=None: {"install_dir": "C:/ST", "exe_path": "C:/ST/STM32CubeMX.exe"},
        )
        monkeypatch.setenv("STM32MX_VISION_MODE", "OFF")
        monkeypatch.setenv("STM32MX_COORD_SPACE", "window")
        monkeypatch.setenv("STM32MX_OVERLAY", "som+grid")
        monkeypatch.setenv("STM32MX_IMAGE_DETAIL", "high")
        monkeypatch.setenv("STM32MX_IMAGE_FORMAT", "png")
        monkeypatch.setenv("STM32MX_OCR_ENABLED", "false")
        monkeypatch.setenv("STM32MX_JAB_ENABLED", "0")
        monkeypatch.setenv("STM32MX_SCREENSHOT_DIR", "C:/temp/shots")

        cfg = SessionConfig.from_env()
        assert cfg.vision_mode == "off"
        assert cfg.default_coord_space == "window"
        assert cfg.default_overlay == "som+grid"
        assert cfg.image_detail == "high"
        assert cfg.max_image_dim == 1536
        assert cfg.image_format == "png"
        assert cfg.ocr_enabled is False
        assert cfg.jab_enabled is False
        assert cfg.screenshot_dir == "C:/temp/shots"

        as_dict = cfg.to_dict()
        assert as_dict["vision_mode"] == "off"
        assert as_dict["max_image_dim"] == 1536
        assert as_dict["installation"]["install_dir"] == "C:/ST"

    def test_from_env_invalid_values_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._clear_env(monkeypatch)
        monkeypatch.setattr(
            "stm32cubemx_mcp.config.discover_cubemx_installation",
            lambda override_dir=None: {},
        )
        monkeypatch.setenv("STM32MX_VISION_MODE", "invalid")
        monkeypatch.setenv("STM32MX_COORD_SPACE", "mars")
        monkeypatch.setenv("STM32MX_OVERLAY", "rainbow")
        monkeypatch.setenv("STM32MX_IMAGE_DETAIL", "ultra")
        monkeypatch.setenv("STM32MX_IMAGE_FORMAT", "bmp")

        cfg = SessionConfig.from_env()
        assert cfg.vision_mode == "on"
        assert cfg.default_coord_space == "normalized"
        assert cfg.default_overlay == "som"
        assert cfg.image_detail == "standard"
        assert cfg.image_format == "jpeg"

    @pytest.mark.parametrize(
        ("vision_mode", "override", "expected"),
        [
            ("on", None, True),
            ("on", True, True),
            ("on", False, False),
            ("auto", None, True),
            ("auto", True, True),
            ("auto", False, False),
            # Hard invariant: vision_mode="off" NEVER emits images even if caller passes True
            ("off", None, False),
            ("off", True, False),
            ("off", False, False),
        ],
    )
    def test_should_include_image(
        self,
        vision_mode: str,
        override: bool | None,
        expected: bool,
    ) -> None:
        cfg = SessionConfig(vision_mode=vision_mode, installation={})  # type: ignore[arg-type]
        assert cfg.should_include_image(override) is expected


# ---------------------------------------------------------------------------
# Model serialization helpers
# ---------------------------------------------------------------------------


def test_ui_element_and_observation_serialization() -> None:
    btn = UIElement(
        ref="e1",
        source="jab",
        role="push button",
        name="Start Project",
        description="Start Project",
        value="",
        states=["visible", "focused", "enabled"],
        actions=["click"],
        screen_rect=Rect(100, 100, 120, 30),
        window_rect=Rect(100, 100, 120, 30),
        norm_rect=[100, 100, 220, 130],
    )
    assert btn.is_interactive is True
    assert btn.display_label == "Start Project"
    compact = btn.to_compact_dict()
    assert compact == {
        "ref": "e1",
        "src": "jab",
        "role": "push button",
        "name": "Start Project",
        "norm_bbox": [100, 100, 220, 130],
        "actions": ["click"],
        "states": ["focused", "enabled"],
    }

    cell = UIElement(
        ref="e3",
        source="jab",
        role="table cell",
        name="TIM2",
        value="true",
        states=["showing", "checked"],
        screen_rect=Rect(200, 200, 80, 20),
        window_rect=Rect(200, 200, 80, 20),
        norm_rect=[200, 200, 280, 220],
        row_index=1,
        col_index=2,
        col_header="Enabled",
        row_label="TIM2 global interrupt",
        rect_derived=True,
        checked_state="true",
    )
    cell_compact = cell.to_compact_dict()
    assert cell_compact["row"] == 1
    assert cell_compact["col"] == 2
    assert cell_compact["col_header"] == "Enabled"
    assert cell_compact["row_label"] == "TIM2 global interrupt"
    assert cell_compact["checked"] is True
    assert cell_compact["rect_derived"] is True

    lbl = UIElement(ref="e2", source="jab", role="label", name="Status")
    assert lbl.is_interactive is False

    ocr_el = UIElement(ref="t1", source="ocr", role="ocr_text", name="PA5")
    assert ocr_el.is_interactive is True

    win = WindowInfo(
        hwnd=1001,
        pid=2002,
        title="STM32CubeMX",
        class_name="SunAwtFrame",
        rect=Rect(0, 0, 1280, 720),
        client_rect=Rect(8, 30, 1264, 682),
        is_main=True,
        is_foreground=True,
    )
    dlg = WindowInfo(
        hwnd=1002,
        pid=2002,
        title="Warning",
        class_name="SunAwtDialog",
        rect=Rect(200, 200, 400, 200),
        client_rect=Rect(200, 200, 400, 200),
        is_dialog=True,
    )
    obs = UIObservation(
        screen_type="pinout_config",
        active_window=win,
        windows=[win, dlg],
        elements=[btn, ocr_el],
        jab_available=True,
        jab_element_count=1,
        ocr_element_count=1,
        active_ioc_path="C:/proj/demo.ioc",
        notes=["dialog open"],
    )
    summary = obs.to_summary_dict()
    assert summary["screen_type"] == "pinout_config"
    assert summary["window_count"] == 2
    assert len(summary["dialogs_and_popups"]) == 1
    assert summary["active_ioc_path"] == "C:/proj/demo.ioc"
    assert summary["notes"] == ["dialog open"]
    assert len(summary["elements"]) == 2
