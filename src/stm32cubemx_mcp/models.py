"""Shared data models, receipts, decisions, and coordinate types for stm32cubemx-mcp."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

CoordSpace = Literal["normalized", "image", "window", "screen"]
OverlayMode = Literal["som", "grid", "som+grid", "none"]
ImageDetail = Literal["standard", "high"]
ImageFormat = Literal["jpeg", "png"]
VisionMode = Literal["on", "off", "auto"]
MouseButton = Literal["left", "right", "middle"]
ScrollDirection = Literal["up", "down", "left", "right"]

ActionStatus = Literal[
    "applied",
    "already_set",
    "not_applied",
    "ambiguous",
    "needs_user_decision",
    "blocked",
    "unverified",
    "outcome_unknown",
]

DecisionSource = Literal["direct_click", "elicited", "relayed", "pre_stated", "cancelled", "ai_practice"]
DecisionRisk = Literal["info", "hardware", "security", "destructive", "modal"]


@dataclass
class Rect:
    """Axis-aligned pixel rectangle."""

    x: int
    y: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    @property
    def center_x(self) -> int:
        return self.x + self.width // 2

    @property
    def center_y(self) -> int:
        return self.y + self.height // 2

    @property
    def area(self) -> int:
        return max(0, self.width) * max(0, self.height)

    @property
    def is_valid(self) -> bool:
        return self.width > 0 and self.height > 0

    def contains(self, px: int, py: int) -> bool:
        return self.x <= px < self.right and self.y <= py < self.bottom

    def intersect(self, other: Rect) -> Rect:
        x1 = max(self.x, other.x)
        y1 = max(self.y, other.y)
        x2 = min(self.right, other.right)
        y2 = min(self.bottom, other.bottom)
        return Rect(x1, y1, max(0, x2 - x1), max(0, y2 - y1))

    def iou(self, other: Rect) -> float:
        inter = self.intersect(other).area
        if inter <= 0:
            return 0.0
        union = self.area + other.area - inter
        return inter / union if union > 0 else 0.0

    def relative_to(self, origin: Rect) -> Rect:
        return Rect(self.x - origin.x, self.y - origin.y, self.width, self.height)

    def to_normalized(self, reference: Rect) -> list[int]:
        """Convert this screen rectangle to [x1, y1, x2, y2] in 0..1000 space."""
        if not reference.is_valid:
            return [0, 0, 0, 0]
        rel_x1 = self.x - reference.x
        rel_y1 = self.y - reference.y
        rel_x2 = self.right - reference.x
        rel_y2 = self.bottom - reference.y
        nx1 = max(0, min(1000, round(rel_x1 * 1000 / reference.width)))
        ny1 = max(0, min(1000, round(rel_y1 * 1000 / reference.height)))
        nx2 = max(0, min(1000, round(rel_x2 * 1000 / reference.width)))
        ny2 = max(0, min(1000, round(rel_y2 * 1000 / reference.height)))
        return [nx1, ny1, nx2, ny2]

    def to_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}


@dataclass
class WindowInfo:
    """Metadata for a Win32 window belonging to STM32CubeMX."""

    hwnd: int
    pid: int
    title: str
    class_name: str
    rect: Rect
    client_rect: Rect
    is_visible: bool = True
    is_minimized: bool = False
    is_maximized: bool = False
    is_foreground: bool = False
    is_main: bool = False
    is_dialog: bool = False
    is_popup: bool = False
    dpi: int = 96

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "pid": self.pid,
            "title": self.title,
            "class_name": self.class_name,
            "rect": self.rect.to_dict(),
            "client_rect": self.client_rect.to_dict(),
            "is_visible": self.is_visible,
            "is_minimized": self.is_minimized,
            "is_maximized": self.is_maximized,
            "is_foreground": self.is_foreground,
            "is_main": self.is_main,
            "is_dialog": self.is_dialog,
            "is_popup": self.is_popup,
            "dpi": self.dpi,
        }


@dataclass
class UIElement:
    """A single UI element discovered via Swing Observer, Java Access Bridge (JAB), or Windows OCR."""

    ref: str
    source: Literal["swing", "jab", "ocr"]
    role: str
    name: str
    description: str = ""
    value: str = ""
    states: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    screen_rect: Rect = field(default_factory=lambda: Rect(0, 0, 0, 0))
    window_rect: Rect = field(default_factory=lambda: Rect(0, 0, 0, 0))
    norm_rect: list[int] = field(default_factory=lambda: [0, 0, 0, 0])
    depth: int = 0
    hwnd: int = 0
    jab_path: list[int] = field(default_factory=list)
    row_index: int = -1
    col_index: int = -1
    col_header: str = ""
    row_label: str = ""
    rect_derived: bool = False
    checked_state: Literal["true", "false", "unknown"] = "unknown"
    combo_items: list[str] = field(default_factory=list)
    selected_index: int = -1

    @property
    def display_label(self) -> str:
        return self.name or self.value or self.description or self.role

    @property
    def is_interactive(self) -> bool:
        if self.source == "ocr":
            return True
        if self.actions:
            return True
        interactive_roles = {
            "push button",
            "toggle button",
            "radio button",
            "check box",
            "combo box",
            "menu",
            "menu item",
            "check box menu item",
            "radio button menu item",
            "text",
            "password text",
            "page tab",
            "tree",
            "tree item",
            "table",
            "table cell",
            "list",
            "list item",
            "slider",
            "spin box",
            "hyperlink",
            "icon",
        }
        return self.role.lower() in interactive_roles or "focusable" in self.states

    def to_compact_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ref": self.ref,
            "src": self.source,
            "role": self.role,
            "name": self.name,
            "norm_bbox": self.norm_rect,
        }
        if self.value:
            out["value"] = self.value
        if self.description and self.description != self.name:
            out["desc"] = self.description
        if self.actions:
            out["actions"] = self.actions
        if self.row_index >= 0:
            out["row"] = self.row_index
        if self.col_index >= 0:
            out["col"] = self.col_index
        if self.col_header:
            out["col_header"] = self.col_header
        if self.row_label:
            out["row_label"] = self.row_label
        if self.checked_state != "unknown":
            out["checked"] = self.checked_state == "true"
        if self.rect_derived:
            out["rect_derived"] = True
        if self.combo_items:
            out["items"] = self.combo_items[:40]
            if self.selected_index >= 0:
                out["selected_index"] = self.selected_index
        key_states = [
            s
            for s in self.states
            if s
            in {
                "selected",
                "checked",
                "focused",
                "pressed",
                "expanded",
                "collapsed",
                "editable",
                "armed",
                "enabled",
            }
        ]
        if key_states:
            out["states"] = key_states
        return out


@dataclass
class TableSnapshot:
    """Structured snapshot of a Swing JTable extracted via JAB table APIs."""

    hwnd: int
    jab_path: list[int]
    table_rect: Rect
    row_count: int
    col_count: int
    headers: list[str] = field(default_factory=list)
    rows: list[list[dict[str, Any]]] = field(default_factory=list)
    truncated: bool = False
    truncation_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "table_rect": self.table_rect.to_dict(),
            "row_count": self.row_count,
            "col_count": self.col_count,
            "headers": list(self.headers),
            "rows": self.rows,
            "truncated": self.truncated,
            "truncation_reason": self.truncation_reason,
        }


@dataclass
class ComboSnapshot:
    """Structured snapshot of a Swing JComboBox including items hidden below scroll."""

    hwnd: int
    jab_path: list[int]
    name: str
    selected: str
    items: list[str] = field(default_factory=list)
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "name": self.name,
            "selected": self.selected,
            "item_count": len(self.items),
            "items": list(self.items),
            "truncated": self.truncated,
        }


@dataclass
class OCRItem:
    """A text line or word extracted by Windows.Media.Ocr."""

    text: str
    rect: Rect  # relative to captured image pixels
    level: Literal["line", "word"] = "line"
    words: list[OCRItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "rect": self.rect.to_dict(),
            "level": self.level,
        }


@dataclass
class CaptureResult:
    """Result of capturing a window or sub-region."""

    image_bytes: bytes
    mime_type: str
    image_width: int
    image_height: int
    source_rect: Rect
    window_rect: Rect
    scale_x: float
    scale_y: float
    capture_method: str
    saved_path: str = ""
    latency_ms: float = 0.0

    def to_meta_dict(self) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "mime_type": self.mime_type,
            "image_width": self.image_width,
            "image_height": self.image_height,
            "source_rect": self.source_rect.to_dict(),
            "window_rect": self.window_rect.to_dict(),
            "scale_x": round(self.scale_x, 4),
            "scale_y": round(self.scale_y, 4),
            "capture_method": self.capture_method,
            "bytes": len(self.image_bytes),
            "latency_ms": round(self.latency_ms, 1),
        }
        if self.saved_path:
            meta["saved_path"] = self.saved_path
        return meta


@dataclass
class DecisionOption:
    """Single user-selectable choice inside a pending HITL decision."""

    key: str
    label: str
    effect: str = ""

    def to_dict(self) -> dict[str, str]:
        out = {"key": self.key, "label": self.label}
        if self.effect:
            out["effect"] = self.effect
        return out


@dataclass
class DecisionRecord:
    """Durable Human-in-the-Loop decision checkpoint bound to setting/dialog identity."""

    decision_id: str
    kind: str  # "modal_dialog" | "hardware_audit" | "unrequested_loss" | "agent_question"
    risk: DecisionRisk
    subject: str
    question: str
    evidence: str
    options: list[DecisionOption] = field(default_factory=list)
    binding_key: str = ""  # stable key e.g. "supply_mode::unset->smps" (NOT volatile revision)
    dialog_hwnd: int = 0
    dialog_title: str = ""
    status: Literal["pending", "resolved", "cancelled"] = "pending"
    chosen: str = ""
    source: str = ""
    user_words: str = ""
    created_at: str = ""
    resolved_at: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_prompt_dict(self) -> dict[str, Any]:
        return {
            "status": "needs_user_decision",
            "decision_id": self.decision_id,
            "kind": self.kind,
            "risk": self.risk,
            "subject": self.subject,
            "question": self.question,
            "evidence": self.evidence,
            "options": [o.to_dict() for o in self.options],
            "writes_locked": self.status == "pending",
            "dialog_title": self.dialog_title,
            "next": (
                "Pause and ask the user clearly using the options above (do NOT guess or "
                "invent an answer). Once the user replies, call decide(action='answer', "
                f"decision_id='{self.decision_id}', choice='<key>', user_words='<user reply>'). "
                "If a CubeMX dialog is open, the user may also click it directly on screen."
            ),
        }

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "kind": self.kind,
            "risk": self.risk,
            "subject": self.subject,
            "binding_key": self.binding_key,
            "status": self.status,
            "chosen": self.chosen,
            "source": self.source,
            "user_words": self.user_words,
            "created_at": self.created_at,
            "resolved_at": self.resolved_at,
        }


@dataclass
class UIObservation:
    """Complete snapshot of STM32CubeMX on-screen state."""

    screen_type: str
    active_window: WindowInfo
    windows: list[WindowInfo]
    elements: list[UIElement]
    jab_available: bool
    jab_element_count: int
    ocr_element_count: int
    active_ioc_path: str = ""
    capture: CaptureResult | None = None
    notes: list[str] = field(default_factory=list)
    revision: int = 0
    scope: str = "all"
    truncated: bool = False
    truncation_reason: str = ""
    pending_decision: dict[str, Any] | None = None

    def to_summary_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "revision": self.revision,
            "scope": self.scope,
            "screen_type": self.screen_type,
            "active_window": self.active_window.to_dict(),
            "window_count": len(self.windows),
            "dialogs_and_popups": [
                w.to_dict() for w in self.windows if w.is_dialog or w.is_popup
            ],
            "jab_available": self.jab_available,
            "jab_element_count": self.jab_element_count,
            "ocr_element_count": self.ocr_element_count,
            "truncated": self.truncated,
            "elements": [e.to_compact_dict() for e in self.elements],
        }
        if self.truncation_reason:
            data["truncation_reason"] = self.truncation_reason
        if self.active_ioc_path:
            data["active_ioc_path"] = self.active_ioc_path
        if self.pending_decision is not None:
            data["pending_decision"] = self.pending_decision
        if self.capture is not None:
            data["capture"] = self.capture.to_meta_dict()
        if self.notes:
            data["notes"] = self.notes
        return data
