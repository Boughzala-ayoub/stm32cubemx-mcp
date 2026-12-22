"""Unit tests for CaptureEngine overlays, encoding, visual diff, and OCR->UIElement mapping."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageOps

from stm32cubemx_mcp.capture_vision import CaptureEngine, ocr_items_to_ui_elements
from stm32cubemx_mcp.models import OCRItem, Rect, UIElement


def _make_rich_image(width: int, height: int) -> Image.Image:
    """Create a deterministic, textured UI-like RGB image for encoding/overlay tests."""
    img = Image.new("RGB", (width, height), (242, 244, 248))
    draw = ImageDraw.Draw(img)
    # Draw high-frequency grid/stripes and colored panels so JPEG/PNG sizes are substantial
    for y in range(0, height, 6):
        color = ((y * 7) % 220 + 20, (y * 13) % 200 + 30, (y * 19) % 180 + 40)
        draw.line([(0, y), (width - 1, y)], fill=color, width=2)
    for x in range(0, width, 16):
        color = ((x * 11) % 210 + 30, (x * 5) % 190 + 40, (x * 17) % 200 + 25)
        draw.line([(x, 0), (x, height - 1)], fill=color, width=1)
    for idx in range(12):
        x0 = (idx * 127) % max(1, width - 120)
        y0 = (idx * 89) % max(1, height - 80)
        draw.rectangle([x0, y0, x0 + 110, y0 + 70], fill=(40 + idx * 15, 90, 210 - idx * 10), outline=(10, 10, 10))
    return img


# ---------------------------------------------------------------------------
# render_overlay tests
# ---------------------------------------------------------------------------


class TestRenderOverlay:
    """Tests for CaptureEngine.render_overlay modes, crop alignment, and non-mutation."""

    @staticmethod
    def _sample_elements() -> list[UIElement]:
        return [
            UIElement(
                ref="e1",
                source="jab",
                role="push button",
                name="Start Project",
                screen_rect=Rect(140, 140, 120, 36),
                window_rect=Rect(40, 40, 120, 36),
                norm_rect=[50, 80, 200, 152],
            ),
            UIElement(
                ref="e2",
                source="jab",
                role="text",
                name="Part Search",
                screen_rect=Rect(320, 240, 160, 28),
                window_rect=Rect(220, 140, 160, 28),
                norm_rect=[275, 280, 475, 336],
            ),
            UIElement(
                ref="t1",
                source="ocr",
                role="ocr_text",
                name="PA5",
                screen_rect=Rect(620, 340, 44, 18),
                window_rect=Rect(520, 240, 44, 18),
                norm_rect=[650, 480, 705, 516],
            ),
            # Completely outside a right-half crop (and also test an invalid-rect element)
            UIElement(
                ref="e_invalid",
                source="jab",
                role="push button",
                name="Hidden",
                screen_rect=Rect(100, 100, 0, 0),
            ),
        ]

    def test_overlay_modes_and_non_mutation(self) -> None:
        win_rect = Rect(100, 100, 800, 500)
        base = Image.new("RGB", (800, 500), (245, 245, 245))
        orig_bytes = base.tobytes()
        elements = self._sample_elements()

        out_none = CaptureEngine.render_overlay(base, elements, win_rect, win_rect, "none")
        out_som = CaptureEngine.render_overlay(base, elements, win_rect, win_rect, "som")
        out_grid = CaptureEngine.render_overlay(base, elements, win_rect, win_rect, "grid")
        out_both = CaptureEngine.render_overlay(base, elements, win_rect, win_rect, "som+grid")

        # Original image must never be mutated
        assert base.tobytes() == orig_bytes

        # "none" returns an exact copy (distinct object, identical pixels)
        assert out_none is not base
        assert out_none.tobytes() == orig_bytes

        # Each visual overlay modifies pixels in distinct ways
        assert out_som.size == base.size
        assert out_grid.size == base.size
        assert out_both.size == base.size
        assert out_som.tobytes() != orig_bytes
        assert out_grid.tobytes() != orig_bytes
        assert out_both.tobytes() != out_som.tobytes()
        assert out_both.tobytes() != out_grid.tobytes()

        # Verify SoM drew orange/emerald pixels around e1 (x=40..160, y=40..76) and t1 (x=520..564, y=240..258)
        assert out_som.getpixel((40, 40)) != (245, 245, 245)
        assert out_som.getpixel((520, 240)) != (245, 245, 245)

    def test_overlay_cropped_source_rect(self) -> None:
        win_rect = Rect(100, 100, 800, 500)
        # Crop strictly covering the right half where only t1 (620, 340, 44, 18) lives
        crop_rect = Rect(500, 200, 400, 300)
        crop_img = Image.new("RGB", (400, 300), (250, 250, 250))
        orig_bytes = crop_img.tobytes()

        elements = self._sample_elements()
        rendered = CaptureEngine.render_overlay(crop_img, elements, crop_rect, win_rect, "som")

        assert crop_img.tobytes() == orig_bytes
        assert rendered.size == (400, 300)
        assert rendered.tobytes() != orig_bytes

        # t1 sits at (620 - 500, 340 - 200) = (120, 140) inside crop_img
        assert rendered.getpixel((120, 140)) != (250, 250, 250)
        # e1 is outside crop_rect; top-left of crop (40, 40) remains untouched background
        assert rendered.getpixel((40, 40)) == (250, 250, 250)


# ---------------------------------------------------------------------------
# encode_capture tests
# ---------------------------------------------------------------------------


class TestEncodeCapture:
    """Tests for CaptureEngine.encode_capture resizing, scaling, byte budget, and disk save."""

    def test_resize_exact_scale_and_save_path(self, tmp_path: Path) -> None:
        img = _make_rich_image(1600, 1000)
        src_rect = Rect(200, 100, 1600, 1000)
        win_rect = Rect(0, 0, 1920, 1080)
        save_target = tmp_path / "nested" / "shot.jpg"

        res = CaptureEngine.encode_capture(
            img,
            source_rect=src_rect,
            window_rect=win_rect,
            capture_method="printwindow",
            max_dim=800,
            fmt="jpeg",
            quality=82,
            save_path=str(save_target),
            latency_ms=12.34,
            max_bytes=900_000,
        )

        assert res.mime_type == "image/jpeg"
        assert res.image_width == 800
        assert res.image_height == 500
        assert res.scale_x == pytest.approx(1600 / 800)
        assert res.scale_y == pytest.approx(1000 / 500)
        assert res.capture_method == "printwindow"
        assert save_target.is_file()
        assert res.saved_path == str(save_target.resolve())
        assert save_target.read_bytes() == res.image_bytes

        decoded = Image.open(io.BytesIO(res.image_bytes))
        assert decoded.format == "JPEG"
        assert decoded.size == (800, 500)

    def test_max_bytes_hard_ceiling_jpeg_and_png(self) -> None:
        img = _make_rich_image(1400, 900)
        src_rect = Rect(0, 0, 1400, 900)

        # Unconstrained sizes should exceed our tight budgets so adaptive shrinking is exercised
        unconstrained_jpg = CaptureEngine.encode_capture(
            img, src_rect, src_rect, "mss", max_dim=1280, fmt="jpeg", quality=92, max_bytes=0
        )
        jpeg_budget = max(12_000, len(unconstrained_jpg.image_bytes) // 3)
        assert len(unconstrained_jpg.image_bytes) > jpeg_budget
        res_jpg = CaptureEngine.encode_capture(
            img, src_rect, src_rect, "mss", max_dim=1280, fmt="jpeg", quality=92, max_bytes=jpeg_budget
        )
        assert len(res_jpg.image_bytes) <= jpeg_budget
        assert res_jpg.mime_type == "image/jpeg"
        assert res_jpg.scale_x == pytest.approx(src_rect.width / res_jpg.image_width)
        assert res_jpg.scale_y == pytest.approx(src_rect.height / res_jpg.image_height)
        assert Image.open(io.BytesIO(res_jpg.image_bytes)).size == (
            res_jpg.image_width,
            res_jpg.image_height,
        )

        # PNG budget enforcement via compress_level=9 and progressive downscale
        unconstrained_png = CaptureEngine.encode_capture(
            img, src_rect, src_rect, "mss", max_dim=1280, fmt="png", max_bytes=0
        )
        png_budget = max(15_000, len(unconstrained_png.image_bytes) // 2)
        assert len(unconstrained_png.image_bytes) > png_budget
        res_png = CaptureEngine.encode_capture(
            img, src_rect, src_rect, "mss", max_dim=1280, fmt="png", max_bytes=png_budget
        )
        assert len(res_png.image_bytes) <= png_budget
        assert res_png.mime_type == "image/png"
        assert res_png.scale_x == pytest.approx(src_rect.width / res_png.image_width)
        assert res_png.scale_y == pytest.approx(src_rect.height / res_png.image_height)
        decoded_png = Image.open(io.BytesIO(res_png.image_bytes))
        assert decoded_png.format == "PNG"
        assert decoded_png.size == (res_png.image_width, res_png.image_height)

    def test_invalid_format_raises(self) -> None:
        img = Image.new("RGB", (64, 64), (10, 20, 30))
        rect = Rect(0, 0, 64, 64)
        with pytest.raises(ValueError, match="Unsupported image format"):
            CaptureEngine.encode_capture(img, rect, rect, "mss", fmt="webp")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# compute_visual_diff tests
# ---------------------------------------------------------------------------


class TestVisualDiff:
    """Tests for CaptureEngine.compute_visual_diff scoring."""

    def test_identical_inverted_and_partial_diff(self) -> None:
        black = Image.new("RGB", (320, 180), (0, 0, 0))
        white = Image.new("RGB", (320, 180), (255, 255, 255))

        assert CaptureEngine.compute_visual_diff(black, black.copy()) == 0.0
        assert CaptureEngine.compute_visual_diff(black, white) == pytest.approx(1.0)

        # Inverted high-contrast UI frame > 0.5
        ui_frame = Image.new("RGB", (320, 180), (245, 248, 252))
        frame_draw = ImageDraw.Draw(ui_frame)
        frame_draw.rectangle([0, 0, 319, 32], fill=(20, 30, 50))
        frame_draw.rectangle([16, 48, 120, 160], fill=(25, 25, 35))
        inverted = ImageOps.invert(ui_frame)
        assert CaptureEngine.compute_visual_diff(ui_frame, ui_frame.copy()) == 0.0
        assert CaptureEngine.compute_visual_diff(ui_frame, inverted) > 0.5

        # Partial local change gives intermediate symmetric score
        modified = ui_frame.copy()
        draw = ImageDraw.Draw(modified)
        draw.rectangle([160, 60, 290, 150], fill=(10, 10, 10))
        d1 = CaptureEngine.compute_visual_diff(ui_frame, modified)
        d2 = CaptureEngine.compute_visual_diff(modified, ui_frame)
        assert 0.0 < d1 < 0.5
        assert d1 == pytest.approx(d2)


# ---------------------------------------------------------------------------
# ocr_items_to_ui_elements tests
# ---------------------------------------------------------------------------


class TestOCRItemsToUIElements:
    """Tests for JAB deduplication and STM32 pin-row splitting."""

    def test_deduplication_against_jab_widgets_and_container_preservation(self) -> None:
        win_rect = Rect(100, 50, 1000, 600)
        src_rect = win_rect

        existing_jab = [
            # Real button that overlaps OCR "GENERATE CODE" -> MUST suppress OCR duplicate
            UIElement(
                ref="e1",
                source="jab",
                role="push button",
                name="GENERATE CODE",
                screen_rect=Rect(920, 90, 140, 32),
                window_rect=Rect(820, 40, 140, 32),
                norm_rect=[820, 67, 960, 120],
            ),
            # Large container panel (>40% of window area) -> MUST NOT suppress canvas OCR text
            UIElement(
                ref="e2",
                source="jab",
                role="panel",
                name="Pinout Canvas Container",
                screen_rect=Rect(100, 100, 950, 500),
                window_rect=Rect(0, 50, 950, 500),
                norm_rect=[0, 83, 950, 917],
            ),
        ]

        ocr_items = [
            # Duplicate of JAB button e1 -> should be dropped
            OCRItem(text="GENERATE CODE", rect=Rect(826, 44, 128, 22), level="line"),
            # Distinct canvas label inside large panel -> should be kept as t1
            OCRItem(text="HCLK (MHz)", rect=Rect(450, 260, 96, 20), level="line"),
            # Near-identical duplicate OCR line -> should be deduplicated
            OCRItem(text="HCLK (MHz)", rect=Rect(451, 260, 95, 20), level="line"),
        ]

        els = ocr_items_to_ui_elements(
            ocr_items,
            source_rect=src_rect,
            window_rect=win_rect,
            existing_jab_elements=existing_jab,
            start_index=1,
        )

        assert len(els) == 1
        assert els[0].ref == "t1"
        assert els[0].source == "ocr"
        assert els[0].role == "ocr_text"
        assert els[0].name == "HCLK (MHz)"
        assert els[0].screen_rect == Rect(550, 310, 96, 20)
        assert els[0].window_rect == Rect(450, 260, 96, 20)
        assert els[0].norm_rect == els[0].screen_rect.to_normalized(win_rect)

    def test_stm32_pin_row_splitting_and_label_preservation(self) -> None:
        win_rect = Rect(0, 0, 1000, 1000)
        src_rect = Rect(200, 200, 600, 400)

        # Row of 4 STM32 pins: "PA2 PA3 PA4 PA5" -> MUST split into 4 individual refs
        pin_words = [
            OCRItem(text="PA2", rect=Rect(10, 20, 30, 14), level="word"),
            OCRItem(text="PA3", rect=Rect(48, 20, 30, 14), level="word"),
            OCRItem(text="PA4", rect=Rect(86, 20, 30, 14), level="word"),
            OCRItem(text="PA5", rect=Rect(124, 20, 30, 14), level="word"),
        ]
        pin_line = OCRItem(
            text="PA2 PA3 PA4 PA5",
            rect=Rect(10, 20, 144, 14),
            level="line",
            words=pin_words,
        )

        # Natural multi-word tab label with tight word gaps -> MUST remain a single ref
        label_words = [
            OCRItem(text="Pinout", rect=Rect(10, 80, 45, 16), level="word"),
            OCRItem(text="&", rect=Rect(60, 80, 12, 16), level="word"),
            OCRItem(text="Configuration", rect=Rect(78, 80, 90, 16), level="word"),
        ]
        label_line = OCRItem(
            text="Pinout & Configuration",
            rect=Rect(10, 80, 158, 16),
            level="line",
            words=label_words,
        )

        els = ocr_items_to_ui_elements(
            [pin_line, label_line],
            source_rect=src_rect,
            window_rect=win_rect,
            existing_jab_elements=[],
            start_index=5,
            scale_x=2.0,
            scale_y=2.0,
        )

        assert [e.ref for e in els] == ["t5", "t6", "t7", "t8", "t9"]
        assert [e.name for e in els] == [
            "PA2",
            "PA3",
            "PA4",
            "PA5",
            "Pinout & Configuration",
        ]
        # Verify scaled screen coords for PA2: src(200, 200) + rel(10, 20)*2 = (220, 240), size (60, 28)
        assert els[0].screen_rect == Rect(220, 240, 60, 28)
        assert els[0].norm_rect == [220, 240, 280, 268]
        # Verify PA5 is distinct and to the right of PA4
        assert els[3].screen_rect.x > els[2].screen_rect.x
