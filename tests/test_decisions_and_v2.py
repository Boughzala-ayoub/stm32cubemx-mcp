"""Unit & mocked integration tests for V2 DecisionGate, JABBridge, and CubeMXController."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

import stm32cubemx_mcp.controller as controller_mod
import stm32cubemx_mcp.jab_bridge as jab_mod
from stm32cubemx_mcp.config import SessionConfig
from stm32cubemx_mcp.controller import CubeMXController
from stm32cubemx_mcp.decisions import (
    DecisionGate,
    classify_dialog,
    normalize_numeric_value,
)
from stm32cubemx_mcp.ioc_parser import parse_ioc_file, summarize_ioc
from stm32cubemx_mcp.jab_bridge import (
    C_ACCESSIBLE_ACTION_INTERFACE,
    C_ACCESSIBLE_SELECTION_INTERFACE,
    C_ACCESSIBLE_TABLE_INTERFACE,
    C_ACCESSIBLE_TEXT_INTERFACE,
    EXPECTED_ABI_STRUCT_SIZES,
    JABBridge,
    verify_abi_struct_sizes,
)
from stm32cubemx_mcp.models import (
    ComboSnapshot,
    DecisionOption,
    Rect,
    UIElement,
    WindowInfo,
)

# ---------------------------------------------------------------------------
# 1. DecisionGate, dialog classification, numeric normalization & hardware audit
# ---------------------------------------------------------------------------


class TestDecisionGateAndHelpers:
    """Tests for DecisionGate locking, ledger persistence, classify_dialog, and audit."""

    def test_write_lock_open_resolve_and_cancel_pending(self) -> None:
        gate = DecisionGate()
        assert gate.is_locked is False
        assert gate.pending is None
        assert gate.cancel_pending() is None

        rec = gate.open_decision(
            kind="hardware_audit",
            risk="hardware",
            subject="SMPS supply",
            question="Use SMPS or LDO?",
            evidence="STM32U575ZIT6Q supports SMPS.",
            options=[
                DecisionOption(key="smps", label="Use SMPS"),
                DecisionOption(key="ldo", label="Keep LDO"),
            ],
            binding_key="pre_gen::supply::STM32U575ZIT6Q",
        )
        assert rec.decision_id == "d1"
        assert gate.is_locked is True
        assert gate.pending is rec

        # Re-opening with identical binding_key returns same pending record (no duplicate)
        same = gate.open_decision(
            kind="hardware_audit",
            risk="hardware",
            subject="SMPS supply",
            question="Use SMPS or LDO?",
            evidence="dup",
            options=[DecisionOption(key="smps", label="Use SMPS")],
            binding_key="pre_gen::supply::STM32U575ZIT6Q",
        )
        assert same is rec
        assert same.decision_id == "d1"

        # Validation errors while resolving
        with pytest.raises(ValueError, match="Decision ID mismatch"):
            gate.resolve("d99", "smps")
        with pytest.raises(ValueError, match="choice must be non-empty"):
            gate.resolve("d1", "   ")
        with pytest.raises(ValueError, match="Invalid choice"):
            gate.resolve("d1", "invalid_option")
        assert gate.is_locked is True

        # Resolve by option label (case-insensitive) unlocks writes and records provenance
        resolved = gate.resolve(
            "d1",
            "use smps",
            source="relayed",
            user_words="Please enable SMPS",
            persist=True,
        )
        assert resolved.status == "resolved"
        assert resolved.chosen == "smps"
        assert resolved.source == "relayed"
        assert resolved.user_words == "Please enable SMPS"
        assert resolved.resolved_at != ""
        assert gate.is_locked is False
        assert gate.pending is None
        assert gate.has_approved("pre_gen::supply::STM32U575ZIT6Q") is not None

        # Resolving when nothing is pending raises ValueError
        with pytest.raises(ValueError, match="no pending user decision"):
            gate.resolve("d1", "smps")

        # Open another decision and cancel_pending()
        rec2 = gate.open_decision(
            kind="agent_question",
            risk="info",
            subject="Remap pin",
            question="Remap PA9?",
            evidence="Conflict",
            options=[DecisionOption(key="yes", label="Yes"), DecisionOption(key="no", label="No")],
            binding_key="pin::pa9",
        )
        assert rec2.decision_id == "d2"
        assert gate.is_locked is True
        cancelled = gate.cancel_pending(reason="User changed mind")
        assert cancelled is rec2
        assert cancelled.status == "cancelled"
        assert cancelled.source == "cancelled"
        assert cancelled.user_words == "User changed mind"
        assert gate.is_locked is False
        assert gate.has_approved("pin::pa9") is None

    def test_reconcile_direct_dialog_close(self) -> None:
        gate = DecisionGate()
        dlg = WindowInfo(
            hwnd=5001,
            pid=999,
            title="Warning",
            class_name="SunAwtDialog",
            rect=Rect(200, 200, 360, 180),
            client_rect=Rect(200, 200, 360, 180),
            is_visible=True,
            is_dialog=True,
        )
        rec = gate.open_decision(
            kind="modal_dialog",
            risk="modal",
            subject="Warning",
            question="Confirm modal?",
            evidence="Dialog text",
            options=[DecisionOption(key="Yes", label="Yes"), DecisionOption(key="No", label="No")],
            dialog_hwnd=5001,
            dialog_title="Warning",
        )
        assert gate.is_locked is True

        # Still visible -> remains locked
        assert gate.reconcile_direct_dialog_close([dlg]) is None
        assert gate.is_locked is True

        # User clicks directly in STM32CubeMX -> dialog disappears -> auto-reconciled!
        reconciled = gate.reconcile_direct_dialog_close([])
        assert reconciled is rec
        assert reconciled.status == "resolved"
        assert reconciled.chosen == "direct_click_in_cubemx"
        assert reconciled.source == "direct_click"
        assert gate.is_locked is False
        assert gate.pending is None

        # Non-dialog pending decision (dialog_hwnd=0) is NOT auto-reconciled
        gate.open_decision(
            kind="agent_question",
            risk="hardware",
            subject="Choice",
            question="Pick one",
            evidence="Context",
            options=[DecisionOption(key="a", label="A")],
        )
        assert gate.reconcile_direct_dialog_close([]) is None
        assert gate.is_locked is True

    def test_persistent_ledger_never_asks_twice(self, tmp_path: Path) -> None:
        ioc = tmp_path / "board_app.ioc"
        ioc.write_text("Mcu.CPN=STM32U575ZIT6Q\nMcu.Family=STM32U5\n", encoding="utf-8")

        gate1 = DecisionGate()
        gate1.set_project_ioc(str(ioc))
        rec = gate1.open_decision(
            kind="hardware_audit",
            risk="hardware",
            subject="Audit",
            question="Proceed?",
            evidence="SMPS + Debug",
            options=[
                DecisionOption(key="proceed_as_configured", label="Proceed"),
                DecisionOption(key="pause_to_fix", label="Pause"),
            ],
            metadata={
                "batch_binding_keys": [
                    "pre_gen::supply::STM32U575ZIT6Q",
                    "pre_gen::debug::STM32U575ZIT6Q",
                ]
            },
        )
        gate1.resolve(rec.decision_id, "proceed_as_configured", source="elicited", user_words="OK", persist=True)

        ledger_file = tmp_path / ".stm32cubemx_decisions.json"
        assert ledger_file.is_file()
        ledger_json = json.loads(ledger_file.read_text(encoding="utf-8"))
        assert ledger_json["version"] == 1
        assert len(ledger_json["decisions"]) == 2

        # Fresh DecisionGate instance reloads ledger and skips already-approved findings
        gate2 = DecisionGate()
        gate2.set_project_ioc(str(ioc))
        assert gate2.has_approved("pre_gen::supply::STM32U575ZIT6Q") is not None
        assert gate2.has_approved("pre_gen::debug::STM32U575ZIT6Q") is not None

        summary = {"mcu": {"cpn": "STM32U575ZIT6Q", "family": "STM32U5"}, "peripherals": [], "configured_pins": []}
        assert gate2.audit_project_for_generate(summary, {}) == []

    @pytest.mark.parametrize(
        ("title", "texts", "buttons", "expected"),
        [
            ("Code Generation", ["Generating code, please wait..."], ["Cancel"], "progress"),
            ("Loading", ["Please wait while loading project"], [], "progress"),
            (
                "Code Generation",
                ["The code is successfully generated under C:\\proj"],
                ["Open Folder", "Open Project", "Close"],
                "completion",
            ),
            (
                "Code Generation",
                ["Successfully generated"],
                ["Close"],
                "completion",
            ),
            ("New Project from MCU", ["MCU/MPU Selector"], ["Start Project"], "selector"),
            ("Board Selector", ["Select ST board"], ["Start Project"], "selector"),
            (
                "STM32CubeMX",
                ["Do you want to create project with TrustZone activated?"],
                ["Without TrustZone", "With TrustZone"],
                "decision_required",
            ),
            (
                "Warning",
                ["HAL Timebase Source is SysTick while FreeRTOS is enabled. Continue?"],
                ["Yes", "No"],
                "decision_required",
            ),
            (
                "Clock Configuration",
                ["Do you want to run automatic clock issues solver?"],
                ["Yes", "No"],
                "decision_required",
            ),
            ("Unrecognized Modal", ["Something happened"], ["OK", "Cancel"], "decision_required"),
        ],
    )
    def test_classify_dialog(
        self, title: str, texts: list[str], buttons: list[str], expected: str
    ) -> None:
        assert classify_dialog(title, texts, buttons) == expected

    def test_normalize_numeric_value(self) -> None:
        assert normalize_numeric_value("4,294,967,295") == "4294967295"
        assert normalize_numeric_value("4294967295") == "4294967295"
        assert normalize_numeric_value("4,294,967,295") == normalize_numeric_value("4294967295")
        assert normalize_numeric_value("160.0 MHz") == "160 mhz"
        assert normalize_numeric_value("115,200 Bits/s") == "115200 bits/s"
        assert normalize_numeric_value(" 3.300 ") == "3.3"
        assert normalize_numeric_value("  Asynchronous  ") == "asynchronous"
        assert normalize_numeric_value("") == ""

    def test_audit_project_for_generate_synthetic_all_5_rules(self) -> None:
        gate = DecisionGate()
        risky_summary = {
            "mcu": {
                "cpn": "STM32U575ZIT6Q",
                "family": "STM32U5",
                "context_project": "TrustZoneEnabled",
            },
            "peripherals": ["FREERTOS", "TIM2", "SYS"],
            "configured_pins": [{"pin": "PA5", "signal": "GPIO_Output"}],
        }
        risky_props = {
            "TIM2.Pulse": "0",
        }
        findings = gate.audit_project_for_generate(risky_summary, risky_props)
        finding_ids = {f["id"] for f in findings}
        assert finding_ids == {
            "power_supply",
            "trustzone_sau",
            "debug_interface",
            "rtos_timebase",
            "pwm_zero_duty",
        }

        # When every critical setting is explicitly configured, 0 findings remain
        clean_summary = {
            "mcu": {
                "cpn": "STM32U575ZIT6Q",
                "family": "STM32U5",
                "context_project": "TrustZoneEnabled",
            },
            "peripherals": ["FREERTOS", "TIM2", "SYS"],
            "configured_pins": [
                {"pin": "PA13", "signal": "DEBUG_JTMS-SWDIO"},
                {"pin": "PA14", "signal": "DEBUG_JTCK-SWCLK"},
            ],
        }
        clean_props = {
            "PWR.Supply": "PWR_SMPS_SUPPLY",
            "SAU.Region0": "1",
            "SYS.TimebaseSource": "TIM6",
            "TIM2.Pulse": "500",
        }
        assert gate.audit_project_for_generate(clean_summary, clean_props) == []

    def test_audit_project_for_generate_real_u5_trustzone_demo_ioc(self, tmp_path: Path) -> None:
        real_ioc = (
            Path(__file__).resolve().parents[1]
            / "examples"
            / "U5_TrustZone_Demo"
            / "U5_TrustZone_Demo.ioc"
        )
        if not real_ioc.is_file():
            pytest.skip("examples/U5_TrustZone_Demo/U5_TrustZone_Demo.ioc not present")

        raw_props = parse_ioc_file(real_ioc)
        summary = summarize_ioc(real_ioc, section="summary")

        # Audit on a copy in tmp_path so we never write a ledger beside the repo example
        copied_ioc = tmp_path / real_ioc.name
        copied_ioc.write_bytes(real_ioc.read_bytes())

        gate = DecisionGate()
        gate.set_project_ioc(str(copied_ioc))
        findings = gate.audit_project_for_generate(summary, raw_props)
        ids = {f["id"] for f in findings}

        # STM32U575ZIT6Q with TrustZoneEnabled + SWD enabled on PA13/PA14:
        # flags SMPS/LDO supply & TrustZone SAU, does NOT flag missing debug pins!
        assert "power_supply" in ids
        assert "trustzone_sau" in ids
        assert "debug_interface" not in ids

        # 'TrustZoneDisabled' has the word TrustZone in it too, but there is nothing to ask
        off = {**summary, "mcu": {**summary["mcu"], "context_project": "TrustZoneDisabled"}}
        assert "trustzone_sau" not in {f["id"] for f in DecisionGate().audit_project_for_generate(off, raw_props)}

        # Approve all findings and confirm a reloaded gate reports 0 remaining findings
        rec = gate.open_decision(
            kind="hardware_audit",
            risk="hardware",
            subject="Real U5 Audit",
            question="Proceed?",
            evidence="U5 demo",
            options=[DecisionOption(key="proceed_as_configured", label="Proceed")],
            metadata={"batch_binding_keys": [f["binding_key"] for f in findings]},
        )
        gate.resolve(rec.decision_id, "proceed_as_configured", persist=True)

        reloaded = DecisionGate()
        reloaded.set_project_ioc(str(copied_ioc))
        assert reloaded.audit_project_for_generate(summary, raw_props) == []


# ---------------------------------------------------------------------------
# 2. JABBridge V2: ABI sizes, fake table/combo/walk, cooperative timeout, 0 leaks
# ---------------------------------------------------------------------------


@dataclass
class _FakeJABNode:
    node_id: int
    role: str
    name: str = ""
    description: str = ""
    states: str = "enabled,visible,showing"
    x: int = 0
    y: int = 0
    width: int = 100
    height: int = 24
    children: list[int] = field(default_factory=list)
    text_value: str = ""
    actions: list[str] = field(default_factory=list)
    selected_child_idx: int | None = None
    # Table specification: list of header node_ids & 2D matrix of cell node_ids
    table_col_headers: list[int] = field(default_factory=list)
    table_cells: list[list[int]] = field(default_factory=list)


class FakeJABDll:
    """In-memory fake windowsaccessbridge-64.dll with strict JVM handle-leak accounting."""

    def __init__(self, nodes: dict[int, _FakeJABNode], root_id: int, *, info_delay_s: float = 0.0) -> None:
        self.nodes = nodes
        self.root_id = root_id
        self.info_delay_s = info_delay_s
        self._lock = threading.Lock()
        self._next_handle = 10_000
        self.handle_to_node: dict[int, int] = {}
        self.table_handle_to_node: dict[int, int] = {}
        self.live_handles: set[int] = set()
        self.total_allocated: int = 0
        self.total_released: int = 0
        self.double_or_unknown_releases: list[int] = []
        self.info_call_count: int = 0

    def _alloc(self, node_id: int, *, is_table: bool = False) -> int:
        with self._lock:
            self._next_handle += 1
            h = self._next_handle
            self.live_handles.add(h)
            self.total_allocated += 1
            if is_table:
                self.table_handle_to_node[h] = node_id
            else:
                self.handle_to_node[h] = node_id
            return h

    def _deref_node(self, ac_arg: Any) -> _FakeJABNode | None:
        h = int(getattr(ac_arg, "value", ac_arg))
        with self._lock:
            nid = self.handle_to_node.get(h)
        return self.nodes.get(nid) if nid is not None else None

    def _deref_table_node(self, tbl_arg: Any) -> _FakeJABNode | None:
        h = int(getattr(tbl_arg, "value", tbl_arg))
        with self._lock:
            nid = self.table_handle_to_node.get(h)
        return self.nodes.get(nid) if nid is not None else None

    def Windows_run(self) -> None:
        return None

    def isJavaWindow(self, hwnd: Any) -> int:
        return 1 if int(getattr(hwnd, "value", hwnd)) > 0 else 0

    def getAccessibleContextFromHWND(self, hwnd: Any, vm_ref: Any, ac_ref: Any) -> int:
        if int(getattr(hwnd, "value", hwnd)) <= 0:
            return 0
        vm_ref._obj.value = 1
        ac_ref._obj.value = self._alloc(self.root_id)
        return 1

    def getAccessibleContextInfo(self, _vm: Any, ac: Any, info_ref: Any) -> int:
        if self.info_delay_s > 0:
            time.sleep(self.info_delay_s)
        with self._lock:
            self.info_call_count += 1
        node = self._deref_node(ac)
        if node is None:
            return 0
        info = info_ref._obj
        info.name = node.name
        info.description = node.description
        info.role = node.role
        info.role_en_US = node.role
        info.states = node.states
        info.states_en_US = node.states
        info.indexInParent = 0
        info.childrenCount = len(node.children)
        info.x = node.x
        info.y = node.y
        info.width = node.width
        info.height = node.height
        info.accessibleComponent = 1
        info.accessibleAction = 1 if node.actions else 0
        info.accessibleSelection = 1 if node.selected_child_idx is not None else 0
        info.accessibleText = 1 if node.text_value else 0
        ifaces = 0
        if node.actions:
            ifaces |= C_ACCESSIBLE_ACTION_INTERFACE
        if node.selected_child_idx is not None:
            ifaces |= C_ACCESSIBLE_SELECTION_INTERFACE
        if node.table_cells:
            ifaces |= C_ACCESSIBLE_TABLE_INTERFACE
        if node.text_value:
            ifaces |= C_ACCESSIBLE_TEXT_INTERFACE
        info.accessibleInterfaces = ifaces
        return 1

    def getAccessibleChildFromContext(self, _vm: Any, ac: Any, idx: Any) -> int:
        node = self._deref_node(ac)
        i = int(getattr(idx, "value", idx))
        if node is None or i < 0 or i >= len(node.children):
            return 0
        return self._alloc(node.children[i])

    def getAccessibleParentFromContext(self, _vm: Any, _ac: Any) -> int:
        return 0

    def getAccessibleActions(self, _vm: Any, ac: Any, acts_ref: Any) -> int:
        node = self._deref_node(ac)
        if node is None:
            return 0
        buf = acts_ref._obj
        buf.actionsCount = len(node.actions)
        for i, act in enumerate(node.actions):
            buf.actionInfo[i].name = act
        return 1

    def getAccessibleTextInfo(self, _vm: Any, ac: Any, tinfo_ref: Any, _x: Any, _y: Any) -> int:
        node = self._deref_node(ac)
        if node is None or not node.text_value:
            return 0
        tinfo_ref._obj.charCount = len(node.text_value)
        return 1

    def getAccessibleTextRange(
        self, _vm: Any, ac: Any, start: Any, end: Any, buf: Any, _buf_len: Any
    ) -> int:
        node = self._deref_node(ac)
        if node is None:
            return 0
        s = int(getattr(start, "value", start))
        e = int(getattr(end, "value", end))
        snippet = node.text_value[s : e + 1]
        buf.value = snippet
        return 1

    def getCurrentAccessibleValueFromContext(self, _vm: Any, _ac: Any, _buf: Any, _len: Any) -> int:
        return 0

    def getAccessibleSelectionCountFromContext(self, _vm: Any, ac: Any) -> int:
        node = self._deref_node(ac)
        return 1 if (node is not None and node.selected_child_idx is not None) else 0

    def getAccessibleSelectionFromContext(self, _vm: Any, ac: Any, idx: Any) -> int:
        node = self._deref_node(ac)
        i = int(getattr(idx, "value", idx))
        if node is None or node.selected_child_idx is None or i != 0:
            return 0
        if 0 <= node.selected_child_idx < len(node.children):
            return self._alloc(node.children[node.selected_child_idx])
        return 0

    def getVisibleChildrenCount(self, _vm: Any, ac: Any) -> int:
        node = self._deref_node(ac)
        return len(node.children) if node is not None else 0

    def getVisibleChildren(self, _vm: Any, _ac: Any, _start: Any, _vci: Any) -> int:
        return 0

    def getAccessibleTableInfo(self, _vm: Any, ac: Any, tinfo_ref: Any) -> int:
        node = self._deref_node(ac)
        if node is None or not node.table_cells:
            return 0
        tinfo = tinfo_ref._obj
        tinfo.caption = 0
        tinfo.summary = 0
        tinfo.rowCount = len(node.table_cells)
        tinfo.columnCount = len(node.table_cells[0]) if node.table_cells else 0
        tinfo.accessibleContext = self._alloc(node.node_id)
        tinfo.accessibleTable = self._alloc(node.node_id, is_table=True)
        return 1

    def getAccessibleTableColumnHeader(self, _vm: Any, ac: Any, hdr_ref: Any) -> int:
        node = self._deref_node(ac)
        if node is None or not node.table_col_headers:
            return 0
        # Synthetic header table node with 1 row of header cells
        hdr_node_id = -abs(node.node_id) - 500
        self.nodes[hdr_node_id] = _FakeJABNode(
            node_id=hdr_node_id,
            role="table",
            table_cells=[list(node.table_col_headers)],
        )
        hdr = hdr_ref._obj
        hdr.rowCount = 1
        hdr.columnCount = len(node.table_col_headers)
        hdr.accessibleContext = self._alloc(hdr_node_id)
        hdr.accessibleTable = self._alloc(hdr_node_id, is_table=True)
        return 1

    def getAccessibleTableCellInfo(
        self, _vm: Any, tbl_handle: Any, row: Any, col: Any, cell_ref: Any
    ) -> int:
        tbl_node = self._deref_table_node(tbl_handle)
        r = int(getattr(row, "value", row))
        c = int(getattr(col, "value", col))
        if tbl_node is None or r < 0 or r >= len(tbl_node.table_cells):
            return 0
        row_ids = tbl_node.table_cells[r]
        if c < 0 or c >= len(row_ids):
            return 0
        cell_nid = row_ids[c]
        cell = cell_ref._obj
        cell.accessibleContext = self._alloc(cell_nid)
        cell.index = r * len(row_ids) + c
        cell.row = r
        cell.column = c
        cell.rowExtent = 1
        cell.columnExtent = 1
        cell.isSelected = 0
        return 1

    def isSameObject(self, _vm: Any, a: Any, b: Any) -> int:
        ha = int(getattr(a, "value", a))
        hb = int(getattr(b, "value", b))
        return 1 if ha == hb else 0

    def releaseJavaObject(self, _vm: Any, obj: Any) -> None:
        h = int(getattr(obj, "value", obj))
        if h == 0:
            return
        with self._lock:
            if h not in self.live_handles:
                self.double_or_unknown_releases.append(h)
                return
            self.live_handles.remove(h)
            self.total_released += 1


def _attach_direct_fake_jab(fake_dll: FakeJABDll) -> JABBridge:
    """Attach a FakeJABDll to JABBridge executing synchronously on the current thread."""
    bridge = JABBridge()
    bridge._dll = fake_dll  # type: ignore[assignment]
    bridge._ready = True
    bridge._thread = threading.current_thread()
    bridge._thread_ident = threading.get_ident()
    return bridge


class TestJABBridgeV2:
    """Tests for JAB V2 ABI struct sizes, table/combo extraction, truncation, timeout & handle safety."""

    def test_verify_abi_struct_sizes_all_9_structs(self) -> None:
        sizes = verify_abi_struct_sizes()
        assert len(sizes) == 9
        assert sizes == EXPECTED_ABI_STRUCT_SIZES
        assert sizes["AccessibleTableInfo"] == 40
        assert sizes["AccessibleTableCellInfo"] == 32
        assert sizes["AccessibleContextInfo"] == 6188
        assert sizes["VisibleChildrenInfo"] == 2056

    def test_read_table_derives_geometry_for_negative_one_cell_rects_and_tristate(self) -> None:
        nodes: dict[int, _FakeJABNode] = {
            1: _FakeJABNode(1, role="frame", name="STM32CubeMX", x=0, y=0, width=1000, height=700, children=[2]),
            2: _FakeJABNode(
                2,
                role="table",
                name="NVIC Table",
                x=100,
                y=100,
                width=320,
                height=120,
                table_col_headers=[10, 11],
                table_cells=[
                    [20, 21],
                    [22, 23],
                    [24, 25],
                ],
            ),
            # Column header cells inside top strip of table_rect (y=100, h=24 -> body starts at y=124)
            10: _FakeJABNode(10, role="label", name="Parameter", x=100, y=100, width=200, height=24),
            11: _FakeJABNode(11, role="label", name="Enabled", x=300, y=100, width=120, height=24),
            # Body cells with classic Swing JAB (-1, -1, -1, -1) bounding boxes!
            20: _FakeJABNode(20, role="table cell", name="USART1 IRQ", states="enabled,visible", x=-1, y=-1, width=-1, height=-1),
            21: _FakeJABNode(21, role="check box", name="", states="enabled,showing,checked", x=-1, y=-1, width=-1, height=-1),
            22: _FakeJABNode(22, role="table cell", name="TIM2 IRQ", states="enabled,visible", x=-1, y=-1, width=-1, height=-1),
            23: _FakeJABNode(23, role="check box", name="", states="enabled,showing", x=-1, y=-1, width=-1, height=-1),
            24: _FakeJABNode(24, role="table cell", name="Baud Rate", states="enabled,visible", x=-1, y=-1, width=-1, height=-1),
            25: _FakeJABNode(25, role="table cell", name="", states="enabled,showing", text_value="115200", x=-1, y=-1, width=-1, height=-1),
        }
        fake_dll = FakeJABDll(nodes, root_id=1)
        bridge = _attach_direct_fake_jab(fake_dll)

        win_rect = Rect(0, 0, 1000, 700)
        snap = bridge.read_table(hwnd=100, table_path=[0], ref_window_rect=win_rect)
        assert snap is not None
        assert snap.headers == ["Parameter", "Enabled"]
        assert snap.row_count == 3
        assert snap.col_count == 2
        assert snap.truncated is False
        assert len(snap.rows) == 3

        # Verify derived click geometry and tri-state checked_state
        r0_c0, r0_c1 = snap.rows[0]
        r1_c0, r1_c1 = snap.rows[1]
        r2_c0, r2_c1 = snap.rows[2]

        assert r0_c0["rect_derived"] is True
        assert r0_c0["screen_rect"]["x"] == 100
        assert r0_c0["screen_rect"]["width"] == 200
        assert r0_c0["screen_rect"]["y"] == 124
        assert r0_c0["screen_rect"]["height"] >= 16

        assert r0_c1["rect_derived"] is True
        assert r0_c1["screen_rect"]["x"] == 300
        assert r0_c1["screen_rect"]["width"] == 120
        assert r1_c1["screen_rect"]["y"] > r0_c1["screen_rect"]["y"]
        assert r2_c1["screen_rect"]["y"] > r1_c1["screen_rect"]["y"]

        # Tri-state checked status: true / false / unknown
        assert r0_c1["checked_state"] == "true"
        assert r0_c1["checked"] is True
        assert r1_c1["checked_state"] == "false"
        assert r1_c1["checked"] is False
        assert r2_c1["checked_state"] == "unknown"
        assert r2_c1["checked"] is None
        assert r2_c1["value"] == "115200"

        # Zero handle leaks and zero double-releases
        assert fake_dll.double_or_unknown_releases == []
        assert fake_dll.live_handles == set()
        assert fake_dll.total_allocated > 0

    def test_read_combo_items_on_closed_combo_box_with_zero_leaks(self) -> None:
        # Closed JComboBox -> non-showing popup menu -> scroll pane -> viewport -> list -> 5 items
        nodes: dict[int, _FakeJABNode] = {
            1: _FakeJABNode(1, role="frame", name="STM32CubeMX", x=0, y=0, width=1000, height=700, children=[2]),
            2: _FakeJABNode(2, role="combo box", name="Mode", states="enabled,visible,showing", children=[3, 4]),
            3: _FakeJABNode(3, role="push button", name="Arrow", states="enabled,visible,showing"),
            # Notice: popup menu & list are NOT showing (closed combo!)
            4: _FakeJABNode(4, role="popup menu", name="ComboPopup", states="enabled", children=[5]),
            5: _FakeJABNode(5, role="scroll pane", states="enabled", children=[6]),
            6: _FakeJABNode(6, role="viewport", states="enabled", children=[7]),
            7: _FakeJABNode(
                7,
                role="list",
                states="enabled",
                children=[10, 11, 12, 13, 14],
                selected_child_idx=1,
            ),
            10: _FakeJABNode(10, role="list item", name="Disable", states="enabled"),
            11: _FakeJABNode(11, role="list item", name="Asynchronous", states="enabled,selected"),
            12: _FakeJABNode(12, role="list item", name="Synchronous", states="enabled"),
            13: _FakeJABNode(13, role="list item", name="Single Wire", states="enabled"),
            14: _FakeJABNode(14, role="list item", name="SmartCard", states="enabled"),
        }
        fake_dll = FakeJABDll(nodes, root_id=1)
        bridge = _attach_direct_fake_jab(fake_dll)

        snap = bridge.read_combo_items(hwnd=100, combo_path=[0], max_items=20)
        assert snap is not None
        assert snap.name == "Mode"
        assert snap.selected == "Asynchronous"
        assert snap.items == ["Disable", "Asynchronous", "Synchronous", "Single Wire", "SmartCard"]
        assert snap.truncated is False

        # Truncation when max_items < item count
        snap_trunc = bridge.read_combo_items(hwnd=100, combo_path=[0], max_items=3)
        assert snap_trunc is not None
        assert snap_trunc.items == ["Disable", "Asynchronous", "Synchronous"]
        assert snap_trunc.truncated is True

        assert fake_dll.double_or_unknown_releases == []
        assert fake_dll.live_handles == set()
        assert fake_dll.total_allocated > 0

    def test_walk_tree_detailed_truncation_flag_and_zero_leaks(self) -> None:
        nodes: dict[int, _FakeJABNode] = {
            1: _FakeJABNode(
                1,
                role="frame",
                name="STM32CubeMX",
                x=0,
                y=0,
                width=1000,
                height=700,
                children=list(range(10, 22)),
            ),
        }
        for i, nid in enumerate(range(10, 22)):
            nodes[nid] = _FakeJABNode(
                nid,
                role="push button",
                name=f"Btn {i}",
                actions=["click"],
                x=20,
                y=40 + i * 30,
                width=120,
                height=24,
            )

        fake_dll = FakeJABDll(nodes, root_id=1)
        bridge = _attach_direct_fake_jab(fake_dll)
        win_rect = Rect(0, 0, 1000, 700)

        elems_cap, trunc_cap, reason_cap = bridge.walk_tree_detailed(
            hwnd=100, ref_window_rect=win_rect, max_elements=5
        )
        assert len(elems_cap) == 5
        assert trunc_cap is True
        assert "max_elements" in reason_cap

        elems_full, trunc_full, reason_full = bridge.walk_tree_detailed(
            hwnd=100, ref_window_rect=win_rect, max_elements=50
        )
        assert len(elems_full) == 12
        assert trunc_full is False
        assert reason_full == ""

        assert fake_dll.double_or_unknown_releases == []
        assert fake_dll.live_handles == set()

    def test_cooperative_sta_cancellation_on_timeout_with_zero_leaks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 80 slow nodes (~15ms each = ~1.2s full walk), cancelled at 0.08s timeout
        child_ids = list(range(100, 180))
        nodes: dict[int, _FakeJABNode] = {
            1: _FakeJABNode(
                1,
                role="frame",
                name="SlowFrame",
                x=0,
                y=0,
                width=1000,
                height=700,
                children=child_ids,
            )
        }
        for i, nid in enumerate(child_ids):
            nodes[nid] = _FakeJABNode(
                nid,
                role="push button",
                name=f"SlowBtn {i}",
                actions=["click"],
                x=20,
                y=20 + (i % 20) * 25,
                width=100,
                height=20,
            )

        fake_dll = FakeJABDll(nodes, root_id=1, info_delay_s=0.015)
        dummy_dll = tmp_path / "windowsaccessbridge-64.dll"
        dummy_dll.write_bytes(b"fake")

        bridge = JABBridge()
        monkeypatch.setattr(bridge, "_load_and_bind_dll", lambda _path: fake_dll)
        monkeypatch.setattr(jab_mod, "_WALK_TREE_TIMEOUT_S", 0.08)

        assert bridge.start(str(dummy_dll)) is True
        try:
            t0 = time.monotonic()
            elems, truncated, reason = bridge.walk_tree_detailed(
                hwnd=100, ref_window_rect=Rect(0, 0, 1000, 700)
            )
            elapsed = time.monotonic() - t0

            assert elems == []
            assert truncated is True
            assert reason == "timeout"
            assert elapsed < 0.6

            # Next STA call completes cleanly once cancelled task cooperatively aborts
            assert bridge.is_java_window(100) is True
            assert fake_dll.info_call_count < len(child_ids)
        finally:
            bridge.stop()

        assert fake_dll.double_or_unknown_releases == []
        assert fake_dll.live_handles == set()
        assert fake_dll.total_allocated > 0

    def test_walk_tree_detailed_extracts_table_cells_with_derived_rects_and_zero_leaks(self) -> None:
        nodes: dict[int, _FakeJABNode] = {
            1: _FakeJABNode(1, role="frame", name="STM32CubeMX", x=0, y=0, width=1000, height=700, children=[2]),
            2: _FakeJABNode(
                2,
                role="table",
                name="Mode Table",
                x=120,
                y=180,
                width=300,
                height=80,
                table_col_headers=[10, 11],
                table_cells=[[20, 21]],
            ),
            10: _FakeJABNode(10, role="label", name="Signal", x=120, y=180, width=180, height=22),
            11: _FakeJABNode(11, role="label", name="Active", x=300, y=180, width=120, height=22),
            20: _FakeJABNode(20, role="table cell", name="PWM CH1", states="enabled,visible", x=-1, y=-1, width=-1, height=-1),
            21: _FakeJABNode(21, role="check box", name="", states="enabled,showing,checked", x=-1, y=-1, width=-1, height=-1),
        }
        fake_dll = FakeJABDll(nodes, root_id=1)
        bridge = _attach_direct_fake_jab(fake_dll)

        elems, truncated, reason = bridge.walk_tree_detailed(
            hwnd=100, ref_window_rect=Rect(0, 0, 1000, 700), include_table_cells=True
        )
        assert truncated is False
        assert reason == ""
        cell_chk = next((e for e in elems if e.role == "check box" and e.row_index == 0), None)
        assert cell_chk is not None
        assert cell_chk.rect_derived is True
        assert cell_chk.checked_state == "true"
        assert cell_chk.col_header == "Active"
        assert cell_chk.row_label == "PWM CH1"
        assert cell_chk.screen_rect.is_valid is True

        assert fake_dll.double_or_unknown_releases == []
        assert fake_dll.live_handles == set()
        assert fake_dll.total_allocated > 0


# ---------------------------------------------------------------------------
# 3. CubeMXController V2 (mocked Win32/JAB/Capture/OCR)
# ---------------------------------------------------------------------------


class _MockWin32:
    """In-memory mock Win32Backend recording every physical input."""

    def __init__(self, windows: list[WindowInfo]) -> None:
        self.windows: list[WindowInfo] = list(windows)
        self.clicks: list[tuple[int, int, str, int]] = []
        self.keys: list[list[str]] = []
        self.typed: list[str] = []
        self.scrolls: list[tuple[int, int, str, int]] = []
        self.closed_hwnds: list[int] = []
        self.on_click: Any = None
        self.on_scroll: Any = None

    def find_cubemx_windows(self) -> list[WindowInfo]:
        return list(self.windows)

    def get_main_window(self, windows: list[WindowInfo]) -> WindowInfo | None:
        return next((w for w in windows if w.is_main), windows[0] if windows else None)

    def get_active_window(self, windows: list[WindowInfo]) -> WindowInfo | None:
        return next(
            (w for w in windows if w.is_dialog and w.is_visible),
            self.get_main_window(windows),
        )

    def get_window_info(self, hwnd: int) -> WindowInfo | None:
        return next((w for w in self.windows if w.hwnd == hwnd), None)

    def focus_window(self, _hwnd: int) -> bool:
        return True

    def click(
        self,
        x: int,
        y: int,
        *,
        button: str = "left",
        clicks: int = 1,
        modifiers: list[str] | None = None,
    ) -> None:
        self.clicks.append((x, y, button, clicks))
        if callable(self.on_click):
            self.on_click(x, y, button, clicks)

    def move_mouse(self, _x: int, _y: int) -> None:
        return None

    def drag(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def scroll(self, x: int, y: int, *, direction: str = "down", amount: int = 3) -> None:
        self.scrolls.append((x, y, direction, amount))
        if callable(self.on_scroll):
            self.on_scroll(x, y, direction, amount)

    def type_text(self, text: str, *, use_clipboard: bool = False) -> None:
        self.typed.append(text)

    def press_keys(self, keys: list[str], *, repeat: int = 1, hold_ms: int = 40) -> None:
        self.keys.append(list(keys))

    def close_window(self, hwnd: int) -> bool:
        self.closed_hwnds.append(hwnd)
        self.windows = [w for w in self.windows if w.hwnd != hwnd]
        return True


class _MockJAB:
    """Strictly read-only mock JABBridge (asserts ZERO JAB mutating calls are invoked)."""

    def __init__(self, elements_by_hwnd: dict[int, list[UIElement]]) -> None:
        self.is_ready = True
        self.dll_path = "mock-jab.dll"
        self.last_error = ""
        self.elements_by_hwnd = elements_by_hwnd
        self.combo_snapshots: dict[tuple[int, tuple[int, ...]], ComboSnapshot] = {}
        self.table_snapshots: dict[tuple[int, tuple[int, ...]], Any] = {}
        self.mutating_calls: list[str] = []

    def start(self, _dll: str) -> bool:
        self.is_ready = True
        return True

    def stop(self) -> None:
        self.is_ready = False

    def is_java_window(self, hwnd: int) -> bool:
        return hwnd in self.elements_by_hwnd

    def get_version_info(self, _hwnd: int) -> dict[str, str]:
        return {"vm_version": "21"}

    def walk_tree_detailed(
        self,
        hwnd: int,
        ref_window_rect: Rect,
        **_kwargs: Any,
    ) -> tuple[list[UIElement], bool, str]:
        # Return fresh shallow copies so controller mutations to .ref do not cross-contaminate
        out = [
            UIElement(
                ref=el.ref,
                source=el.source,
                role=el.role,
                name=el.name,
                description=el.description,
                value=el.value,
                states=list(el.states),
                actions=list(el.actions),
                screen_rect=el.screen_rect,
                window_rect=el.window_rect,
                norm_rect=list(el.norm_rect),
                depth=el.depth,
                hwnd=el.hwnd or hwnd,
                jab_path=list(el.jab_path),
                row_index=el.row_index,
                col_index=el.col_index,
                col_header=el.col_header,
                row_label=el.row_label,
                rect_derived=el.rect_derived,
                checked_state=el.checked_state,
            )
            for el in self.elements_by_hwnd.get(hwnd, [])
        ]
        return out, False, ""

    def read_combo_items(self, hwnd: int, combo_path: list[int], max_items: int = 120) -> ComboSnapshot | None:
        return self.combo_snapshots.get((hwnd, tuple(combo_path)))

    def read_table(self, hwnd: int, table_path: list[int], ref_window_rect: Rect, max_rows: int = 80) -> Any:
        return self.table_snapshots.get((hwnd, tuple(table_path)))

    # Guardrail: controller must NEVER invoke JAB mutating methods!
    def do_action(self, *_args: Any, **_kwargs: Any) -> tuple[bool, str]:
        self.mutating_calls.append("do_action")
        raise AssertionError("CubeMXController must never invoke JAB do_action!")

    def set_text(self, *_args: Any, **_kwargs: Any) -> tuple[bool, str]:
        self.mutating_calls.append("set_text")
        raise AssertionError("CubeMXController must never invoke JAB set_text!")

    def request_focus(self, *_args: Any, **_kwargs: Any) -> tuple[bool, str]:
        self.mutating_calls.append("request_focus")
        raise AssertionError("CubeMXController must never invoke JAB request_focus!")


class _MockCapture:
    def __init__(self, diff_value: float = 0.0) -> None:
        self.diff_value = diff_value

    def capture_window(self, _hwnd: int, rect: Rect, prefer_desktop: bool = False) -> tuple[Image.Image, str]:
        return Image.new("RGB", (max(8, rect.width // 10), max(8, rect.height // 10)), (240, 240, 240)), "mock"

    def capture_screen_rect(self, rect: Rect) -> tuple[Image.Image, str]:
        return Image.new("RGB", (max(8, rect.width), max(8, rect.height)), (240, 240, 240)), "mock"

    def compute_visual_diff(self, _a: Image.Image, _b: Image.Image) -> float:
        return self.diff_value


class _MockOCR:
    def check_available(self) -> dict[str, Any]:
        return {"available": False, "languages": []}

    def recognize_image(self, _img: Image.Image, **_kwargs: Any) -> list[Any]:
        return []

    def close(self) -> None:
        return None


def _make_main_window(title: str = "STM32CubeMX 6.14.0") -> WindowInfo:
    return WindowInfo(
        hwnd=1000,
        pid=4242,
        title=title,
        class_name="SunAwtFrame",
        rect=Rect(0, 0, 1280, 800),
        client_rect=Rect(0, 0, 1280, 800),
        is_visible=True,
        is_main=True,
        is_foreground=True,
    )


def _write_clean_ioc(path: Path) -> Path:
    path.write_text(
        "\n".join(
            [
                "Mcu.CPN=STM32F407VGT6",
                "Mcu.Family=STM32F4",
                "Mcu.Name=STM32F407VGTx",
                "Mcu.IP0=SYS",
                "Mcu.Pin0=PA13",
                "Mcu.Pin1=PA14",
                "PA13.Signal=SYS_JTMS-SWDIO",
                "PA14.Signal=SYS_JTCK-SWCLK",
                "ProjectManager.ProjectName=CleanDemo",
            ]
        ),
        encoding="utf-8",
    )
    return path


class TestCubeMXControllerV2:
    """Mocked controller tests verifying V2 safety, receipts, combo scroll, ambiguity & backup."""

    def test_decision_gate_blocks_all_mutating_tools_while_allowing_readonly(
        self, tmp_path: Path
    ) -> None:
        ioc = _write_clean_ioc(tmp_path / "locked_demo.ioc")
        main_win = _make_main_window(f"STM32CubeMX 6.14.0 - {ioc}")
        gen_btn = UIElement(
            ref="e1",
            source="jab",
            role="push button",
            name="GENERATE CODE",
            actions=["click"],
            screen_rect=Rect(1100, 40, 140, 30),
            window_rect=Rect(1100, 40, 140, 30),
            norm_rect=[859, 50, 969, 88],
            hwnd=main_win.hwnd,
            jab_path=[0],
        )
        win32 = _MockWin32([main_win])
        jab = _MockJAB({main_win.hwnd: [gen_btn]})
        ctrl = CubeMXController(
            config=SessionConfig(vision_mode="off", ocr_enabled=False, installation={}),
            win32=win32,  # type: ignore[arg-type]
            jab=jab,  # type: ignore[arg-type]
            capture=_MockCapture(),  # type: ignore[arg-type]
            ocr=_MockOCR(),  # type: ignore[arg-type]
        )

        # Lock DecisionGate
        pending_payload, _ = ctrl.decide(
            action="ask_user",
            question="Approve hardware trade-off?",
            options_csv="approve,cancel",
            reason="Pin conflict",
        )
        assert pending_payload["status"] == "needs_user_decision"
        assert ctrl.decision_gate.is_locked is True

        # Every mutating tool MUST be blocked with zero Win32 input
        r_raw = ctrl.raw_input(kind="click", x=500, y=500)
        assert r_raw["status"] == "needs_user_decision"
        assert r_raw["writes_locked"] is True

        r_set, _ = ctrl.set_control(name="Baud Rate", value="115200")
        assert r_set["status"] == "needs_user_decision"

        r_press, _ = ctrl.press(ref="e1")
        assert r_press["status"] == "needs_user_decision"

        r_nav, _ = ctrl.navigate(destination="clock_config", scope="tab")
        assert r_nav["status"] == "needs_user_decision"

        r_gen, _ = ctrl.project(action="generate")
        assert r_gen["status"] == "needs_user_decision"

        assert win32.clicks == []
        assert win32.keys == []
        assert win32.typed == []

        # Read-only tools MUST still succeed while locked
        obs_data, obs_cap = ctrl.observe(include_image=False)
        assert obs_cap is None
        assert obs_data["pending_decision"]["decision_id"] == pending_payload["decision_id"]

        find_data, _ = ctrl.inspect(kind="find", query="GENERATE")
        assert find_data["match_count"] == 1

        ioc_data, _ = ctrl.project(action="read_ioc", ioc_path=str(ioc))
        assert ioc_data["mcu"]["cpn"] == "STM32F407VGT6"

        audit_data, _ = ctrl.project(action="audit", ioc_path=str(ioc))
        assert audit_data["status"] == "applied"
        assert audit_data["finding_count"] == 0

    def test_project_generate_returns_not_applied_on_silent_no_op_and_applied_on_disk_or_completion(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(controller_mod.time, "sleep", lambda _s: None)

        ioc = _write_clean_ioc(tmp_path / "gen_test.ioc")
        main_win = _make_main_window(f"STM32CubeMX 6.14.0 - {ioc}")
        gen_btn = UIElement(
            ref="e1",
            source="jab",
            role="push button",
            name="GENERATE CODE",
            actions=["click"],
            screen_rect=Rect(1100, 40, 140, 30),
            window_rect=Rect(1100, 40, 140, 30),
            norm_rect=[859, 50, 969, 88],
            hwnd=main_win.hwnd,
            jab_path=[0],
        )

        # Case 1: No completion dialog AND no files changed on disk -> MUST return not_applied!
        win32_noop = _MockWin32([main_win])
        jab_noop = _MockJAB({main_win.hwnd: [gen_btn]})
        ctrl_noop = CubeMXController(
            config=SessionConfig(vision_mode="off", ocr_enabled=False, installation={}),
            win32=win32_noop,  # type: ignore[arg-type]
            jab=jab_noop,  # type: ignore[arg-type]
            capture=_MockCapture(),  # type: ignore[arg-type]
            ocr=_MockOCR(),  # type: ignore[arg-type]
        )
        res_noop, _ = ctrl_noop.project(action="generate", timeout_sec=0.05)
        assert res_noop["status"] == "not_applied"
        assert res_noop["completion_dialog_seen"] is False
        assert res_noop["files_changed_count"] == 0
        assert "could not be verified" in res_noop["message"].lower()

        # Case 2: Disk file written during generate -> returns applied with changed file list!
        win32_disk = _MockWin32([main_win])
        jab_disk = _MockJAB({main_win.hwnd: [gen_btn]})

        def _simulate_file_write(_x: int, _y: int, _b: str, _c: int) -> None:
            out_dir = tmp_path / "Core" / "Src"
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")

        win32_disk.on_click = _simulate_file_write
        ctrl_disk = CubeMXController(
            config=SessionConfig(vision_mode="off", ocr_enabled=False, installation={}),
            win32=win32_disk,  # type: ignore[arg-type]
            jab=jab_disk,  # type: ignore[arg-type]
            capture=_MockCapture(),  # type: ignore[arg-type]
            ocr=_MockOCR(),  # type: ignore[arg-type]
        )
        res_disk, _ = ctrl_disk.project(action="generate", timeout_sec=0.05)
        assert res_disk["status"] == "applied"
        assert res_disk["files_changed_count"] == 1
        assert any("main.c" in p for p in res_disk["added_files"])

        # Case 3: Completion dialog appears -> clicks Close and returns applied!
        comp_dlg = WindowInfo(
            hwnd=2000,
            pid=4242,
            title="Code Generation",
            class_name="SunAwtDialog",
            rect=Rect(300, 250, 420, 180),
            client_rect=Rect(300, 250, 420, 180),
            is_visible=True,
            is_dialog=True,
        )
        comp_msg = UIElement(
            ref="d1",
            source="jab",
            role="label",
            name="The code is successfully generated",
            screen_rect=Rect(320, 280, 360, 24),
            window_rect=Rect(20, 30, 360, 24),
            hwnd=comp_dlg.hwnd,
        )
        close_btn = UIElement(
            ref="d2",
            source="jab",
            role="push button",
            name="Close",
            screen_rect=Rect(600, 380, 80, 28),
            window_rect=Rect(300, 130, 80, 28),
            hwnd=comp_dlg.hwnd,
        )
        win32_comp = _MockWin32([main_win])
        jab_comp = _MockJAB({main_win.hwnd: [gen_btn], comp_dlg.hwnd: [comp_msg, close_btn]})

        def _on_click_comp(x: int, y: int, _b: str, _c: int) -> None:
            if gen_btn.screen_rect.contains(x, y):
                win32_comp.windows.append(comp_dlg)
            elif close_btn.screen_rect.contains(x, y):
                win32_comp.windows = [w for w in win32_comp.windows if w.hwnd != comp_dlg.hwnd]

        win32_comp.on_click = _on_click_comp
        ctrl_comp = CubeMXController(
            config=SessionConfig(vision_mode="off", ocr_enabled=False, installation={}),
            win32=win32_comp,  # type: ignore[arg-type]
            jab=jab_comp,  # type: ignore[arg-type]
            capture=_MockCapture(),  # type: ignore[arg-type]
            ocr=_MockOCR(),  # type: ignore[arg-type]
        )
        res_comp, _ = ctrl_comp.project(action="generate", timeout_sec=1.0)
        assert res_comp["status"] == "applied"
        assert res_comp["completion_dialog_seen"] is True
        assert res_comp["completion_dialog_closed"] is True

    def test_combo_scroll_reaches_option_and_early_stops_at_scroll_end(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(controller_mod.time, "sleep", lambda _s: None)

        main_win = _make_main_window()
        popup_win = WindowInfo(
            hwnd=3000,
            pid=4242,
            title="",
            class_name="SunAwtWindow",
            rect=Rect(200, 230, 180, 90),
            client_rect=Rect(200, 230, 180, 90),
            is_visible=True,
            is_popup=True,
        )
        combo_el = UIElement(
            ref="e1",
            source="jab",
            role="combo box",
            name="Mode",
            value="Option 1",
            states=["enabled", "showing"],
            screen_rect=Rect(200, 200, 180, 26),
            window_rect=Rect(200, 200, 180, 26),
            norm_rect=[156, 250, 297, 282],
            hwnd=main_win.hwnd,
            jab_path=[1, 0],
        )

        all_opts = [f"Option {i}" for i in range(1, 11)]
        state = {"scroll_page": 0, "selected": "Option 1", "frozen_scroll": False}

        def _popup_items() -> list[UIElement]:
            start = 0 if state["frozen_scroll"] else min(state["scroll_page"] * 3, 7)
            visible = all_opts[start : start + 3]
            return [
                UIElement(
                    ref=f"p{idx}",
                    source="jab",
                    role="list item",
                    name=lbl,
                    screen_rect=Rect(200, 232 + idx * 24, 180, 22),
                    window_rect=Rect(0, 2 + idx * 24, 180, 22),
                    hwnd=popup_win.hwnd,
                )
                for idx, lbl in enumerate(visible)
            ]

        win32 = _MockWin32([main_win])
        jab = _MockJAB({main_win.hwnd: [combo_el], popup_win.hwnd: _popup_items()})
        snap = ComboSnapshot(
            hwnd=main_win.hwnd,
            jab_path=[1, 0],
            name="Mode",
            selected="Option 1",
            items=list(all_opts),
        )
        jab.combo_snapshots[(main_win.hwnd, (1, 0))] = snap

        def _on_click(x: int, y: int, _b: str, _c: int) -> None:
            if combo_el.screen_rect.contains(x, y):
                if popup_win not in win32.windows:
                    win32.windows.append(popup_win)
                jab.elements_by_hwnd[popup_win.hwnd] = _popup_items()
                return
            for item in jab.elements_by_hwnd.get(popup_win.hwnd, []):
                if item.screen_rect.contains(x, y):
                    state["selected"] = item.name
                    snap.selected = item.name
                    combo_el.value = item.name
                    win32.windows = [w for w in win32.windows if w.hwnd != popup_win.hwnd]
                    return

        def _on_scroll(_x: int, _y: int, _dir: str, _amt: int) -> None:
            if not state["frozen_scroll"]:
                state["scroll_page"] += 1
            jab.elements_by_hwnd[popup_win.hwnd] = _popup_items()

        win32.on_click = _on_click
        win32.on_scroll = _on_scroll

        ctrl = CubeMXController(
            config=SessionConfig(vision_mode="off", ocr_enabled=False, installation={}),
            win32=win32,  # type: ignore[arg-type]
            jab=jab,  # type: ignore[arg-type]
            capture=_MockCapture(),  # type: ignore[arg-type]
            ocr=_MockOCR(),  # type: ignore[arg-type]
        )
        ctrl.observe(include_image=False)

        # 1. Scroll finds Option 9 on step 2 (pages: [1..3] -> scroll -> [4..6] -> scroll -> [7..9])
        res, _ = ctrl.set_control(ref="e1", value="Option 9", action="select_option")
        assert res["status"] == "applied"
        assert res["to_value"] == "Option 9"
        assert res["scroll_steps"] == 2
        assert jab.mutating_calls == []

        # 2. Early stop: visible list stops changing -> exits after 1 scroll (not 6!) and presses Escape
        state["frozen_scroll"] = True
        state["scroll_page"] = 0
        win32.keys.clear()
        res_early, _ = ctrl.set_control(ref="e1", value="Option 10", action="select_option")
        assert res_early["status"] == "not_applied"
        assert res_early["scroll_steps"] == 1
        assert ["escape"] in win32.keys
        assert res_early["seen_options"] == ["Option 1", "Option 2", "Option 3"]

    def test_ambiguity_tie_protection_and_ref_disambiguation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(controller_mod.time, "sleep", lambda _s: None)

        main_win = _make_main_window()
        chk1 = UIElement(
            ref="e1",
            source="jab",
            role="check box",
            name="Enable",
            states=["enabled", "showing"],
            checked_state="false",
            screen_rect=Rect(200, 200, 90, 22),
            window_rect=Rect(200, 200, 90, 22),
            norm_rect=[156, 250, 227, 278],
            hwnd=main_win.hwnd,
            jab_path=[0],
        )
        chk2 = UIElement(
            ref="e2",
            source="jab",
            role="check box",
            name="Enable",
            states=["enabled", "showing"],
            checked_state="false",
            screen_rect=Rect(200, 340, 90, 22),
            window_rect=Rect(200, 340, 90, 22),
            norm_rect=[156, 425, 227, 452],
            hwnd=main_win.hwnd,
            jab_path=[1],
        )
        win32 = _MockWin32([main_win])
        jab = _MockJAB({main_win.hwnd: [chk1, chk2]})

        def _on_click(x: int, y: int, _b: str, _c: int) -> None:
            if chk2.screen_rect.contains(x, y):
                chk2.checked_state = "true"
                chk2.states.append("checked")

        win32.on_click = _on_click

        ctrl = CubeMXController(
            config=SessionConfig(vision_mode="off", ocr_enabled=False, installation={}),
            win32=win32,  # type: ignore[arg-type]
            jab=jab,  # type: ignore[arg-type]
            capture=_MockCapture(),  # type: ignore[arg-type]
            ocr=_MockOCR(),  # type: ignore[arg-type]
        )

        # Calling by ambiguous name MUST return status='ambiguous' and send ZERO clicks
        res_amb, _ = ctrl.set_control(name="Enable", value="true")
        assert res_amb["status"] == "ambiguous"
        assert len(res_amb["candidates"]) == 2
        assert win32.clicks == []

        # Disambiguating by explicit ref clicks only chk2 and succeeds
        res_ok, _ = ctrl.set_control(ref="e2", value="true", action="check")
        assert res_ok["status"] == "applied"
        assert len(win32.clicks) == 1
        assert chk2.screen_rect.contains(win32.clicks[0][0], win32.clicks[0][1])

    def test_unknown_checkbox_never_treated_as_already_unchecked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(controller_mod.time, "sleep", lambda _s: None)

        main_win = _make_main_window()
        chk_unknown = UIElement(
            ref="e1",
            source="jab",
            role="check box",
            name="MysteriousFlag",
            states=["enabled", "showing"],
            checked_state="unknown",
            screen_rect=Rect(200, 200, 100, 22),
            window_rect=Rect(200, 200, 100, 22),
            norm_rect=[156, 250, 234, 278],
            hwnd=main_win.hwnd,
            jab_path=[0],
        )
        chk_false = UIElement(
            ref="e2",
            source="jab",
            role="check box",
            name="KnownUncheckedFlag",
            states=["enabled", "showing"],
            checked_state="false",
            screen_rect=Rect(200, 260, 100, 22),
            window_rect=Rect(200, 260, 100, 22),
            norm_rect=[156, 325, 234, 352],
            hwnd=main_win.hwnd,
            jab_path=[1],
        )
        win32 = _MockWin32([main_win])
        jab = _MockJAB({main_win.hwnd: [chk_unknown, chk_false]})

        def _on_click(x: int, y: int, _b: str, _c: int) -> None:
            if chk_unknown.screen_rect.contains(x, y):
                chk_unknown.checked_state = "false"

        win32.on_click = _on_click

        ctrl = CubeMXController(
            config=SessionConfig(vision_mode="off", ocr_enabled=False, installation={}),
            win32=win32,  # type: ignore[arg-type]
            jab=jab,  # type: ignore[arg-type]
            capture=_MockCapture(diff_value=0.01),  # type: ignore[arg-type]
            ocr=_MockOCR(),  # type: ignore[arg-type]
        )
        ctrl.observe(include_image=False)

        # Unknown checkbox MUST be clicked (NOT skipped as already_set)
        res_unk, _ = ctrl.set_control(ref="e1", action="uncheck")
        assert res_unk["status"] == "applied"
        assert res_unk["from_value"] == "unknown"
        assert res_unk["to_value"] == "false"
        assert len(win32.clicks) == 1

        # Explicitly false checkbox IS already_set with zero additional clicks
        res_false, _ = ctrl.set_control(ref="e2", action="uncheck")
        assert res_false["status"] == "already_set"
        assert len(win32.clicks) == 1

    def test_pre_write_ioc_backup_and_numeric_readback_normalization(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(controller_mod.time, "sleep", lambda _s: None)

        ioc = _write_clean_ioc(tmp_path / "backup_demo.ioc")
        orig_bytes = ioc.read_bytes()

        main_win = _make_main_window(f"STM32CubeMX 6.14.0 - {ioc}")
        period_field = UIElement(
            ref="e1",
            source="jab",
            role="text",
            name="Counter Period",
            value="1000",
            states=["enabled", "showing", "editable"],
            screen_rect=Rect(300, 300, 140, 24),
            window_rect=Rect(300, 300, 140, 24),
            norm_rect=[234, 375, 344, 405],
            hwnd=main_win.hwnd,
            jab_path=[0],
        )
        win32 = _MockWin32([main_win])
        jab = _MockJAB({main_win.hwnd: [period_field]})

        orig_type = win32.type_text

        def _type_and_format(text: str, *, use_clipboard: bool = False) -> None:
            orig_type(text, use_clipboard=use_clipboard)
            # CubeMX formats 4294967295 with commas in the UI!
            if text == "4294967295":
                period_field.value = "4,294,967,295"

        win32.type_text = _type_and_format  # type: ignore[method-assign]

        ctrl = CubeMXController(
            config=SessionConfig(vision_mode="off", ocr_enabled=False, installation={}),
            win32=win32,  # type: ignore[arg-type]
            jab=jab,  # type: ignore[arg-type]
            capture=_MockCapture(),  # type: ignore[arg-type]
            ocr=_MockOCR(),  # type: ignore[arg-type]
        )
        ctrl.observe(include_image=False)

        assert list(tmp_path.glob("*.mcp_backup_*")) == []

        # First mutation creates exactly 1 backup and verifies comma-formatted readback
        res1, _ = ctrl.set_control(ref="e1", value="4294967295", action="set_text")
        assert res1["status"] == "applied"
        assert res1["to_value"] == "4,294,967,295"

        backups_after_first = list(tmp_path.glob("backup_demo.ioc.mcp_backup_*"))
        assert len(backups_after_first) == 1
        assert backups_after_first[0].read_bytes() == orig_bytes

        # Second mutation reuses the existing backup (does NOT create duplicates)
        res2, _ = ctrl.press(ref="e1")
        assert res2["status"] in ("applied", "unverified")
        backups_after_second = list(tmp_path.glob("backup_demo.ioc.mcp_backup_*"))
        assert backups_after_second == backups_after_first
        assert jab.mutating_calls == []

    def test_raw_input_modal_commit_guard_and_decide_answer_clicks_approved_button(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(controller_mod.time, "sleep", lambda _s: None)

        main_win = _make_main_window()
        warn_dlg = WindowInfo(
            hwnd=4000,
            pid=4242,
            title="Warning",
            class_name="SunAwtDialog",
            rect=Rect(300, 250, 420, 180),
            client_rect=Rect(300, 250, 420, 180),
            is_visible=True,
            is_dialog=True,
        )
        msg_el = UIElement(
            ref="m1",
            source="jab",
            role="label",
            name="HAL Timebase is SysTick with FreeRTOS. Continue?",
            screen_rect=Rect(320, 280, 360, 24),
            window_rect=Rect(20, 30, 360, 24),
            hwnd=warn_dlg.hwnd,
        )
        yes_btn = UIElement(
            ref="m2",
            source="jab",
            role="push button",
            name="Yes",
            screen_rect=Rect(460, 380, 80, 28),
            window_rect=Rect(160, 130, 80, 28),
            hwnd=warn_dlg.hwnd,
        )
        no_btn = UIElement(
            ref="m3",
            source="jab",
            role="push button",
            name="No",
            screen_rect=Rect(560, 380, 80, 28),
            window_rect=Rect(260, 130, 80, 28),
            hwnd=warn_dlg.hwnd,
        )
        win32 = _MockWin32([main_win, warn_dlg])
        jab = _MockJAB({main_win.hwnd: [], warn_dlg.hwnd: [msg_el, yes_btn, no_btn]})

        def _on_click(x: int, y: int, _b: str, _c: int) -> None:
            if no_btn.screen_rect.contains(x, y):
                win32.windows = [w for w in win32.windows if w.hwnd != warn_dlg.hwnd]

        win32.on_click = _on_click

        ctrl = CubeMXController(
            config=SessionConfig(vision_mode="off", ocr_enabled=False, installation={}),
            win32=win32,  # type: ignore[arg-type]
            jab=jab,  # type: ignore[arg-type]
            capture=_MockCapture(),  # type: ignore[arg-type]
            ocr=_MockOCR(),  # type: ignore[arg-type]
        )

        # Attempting raw_input Enter while warning dialog is open MUST be gated!
        blocked = ctrl.raw_input(kind="keys", keys="enter")
        assert blocked["status"] == "needs_user_decision"
        assert blocked["writes_locked"] is True
        assert win32.keys == []
        assert win32.clicks == []

        # Answering via decide(action='answer', choice='No') clicks ONLY the approved 'No' button
        ans, _ = ctrl.decide(
            action="answer",
            decision_id=blocked["decision_id"],
            choice="No",
            user_words="No, let's switch Timebase Source to TIM6 first",
        )
        assert ans["status"] == "applied"
        assert ans["writes_locked"] is False
        assert ans["modal_button_clicked"]["name"] == "No"
        assert len(win32.clicks) == 1
        assert no_btn.screen_rect.contains(win32.clicks[0][0], win32.clicks[0][1])
        assert jab.mutating_calls == []
