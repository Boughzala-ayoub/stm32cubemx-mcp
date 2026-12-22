"""Full in-memory V2 MCP protocol, dual-mode vision/text-only, HITL elicitation, resources, prompts, and CLI tests."""

from __future__ import annotations

import base64
import io
import json
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ElicitResult, ImageContent, TextContent
from PIL import Image

from stm32cubemx_mcp.config import discover_cubemx_installation
from stm32cubemx_mcp.cli import (
    CLIENT_CONFIG_METADATA,
    SUPPORTED_CLIENTS,
    generate_client_config,
    main as cli_main,
)
from stm32cubemx_mcp.config import SessionConfig
from stm32cubemx_mcp.decisions import DecisionGate
from stm32cubemx_mcp.models import (
    CaptureResult,
    DecisionOption,
    Rect,
    UIElement,
    UIObservation,
    WindowInfo,
)
from stm32cubemx_mcp.server import create_server


def _make_sample_capture(fmt: str = "jpeg") -> CaptureResult:
    img = Image.new("RGB", (64, 48), (30, 120, 210))
    buf = io.BytesIO()
    if fmt == "png":
        img.save(buf, format="PNG")
        mime = "image/png"
    else:
        img.save(buf, format="JPEG", quality=85)
        mime = "image/jpeg"
    return CaptureResult(
        image_bytes=buf.getvalue(),
        mime_type=mime,
        image_width=64,
        image_height=48,
        source_rect=Rect(0, 0, 1280, 960),
        window_rect=Rect(0, 0, 1280, 960),
        scale_x=20.0,
        scale_y=20.0,
        capture_method="printwindow",
        latency_ms=8.5,
    )


class FakeV2Controller:
    """In-memory mock controller implementing all 10 V2 CubeMXController methods + DecisionGate."""

    def __init__(
        self,
        config: SessionConfig,
        active_ioc_path: str = "",
        *,
        trigger_decision_on_generate: bool = False,
    ) -> None:
        self.config = config
        self.active_ioc_path = active_ioc_path
        self.decision_gate = DecisionGate()
        if active_ioc_path:
            self.decision_gate.set_project_ioc(active_ioc_path)
        self.trigger_decision_on_generate = trigger_decision_on_generate
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed: bool = False
        self.raise_on_next: Exception | None = None

        win = WindowInfo(
            hwnd=12345,
            pid=9999,
            title=f"STM32CubeMX 6.14.0 - {active_ioc_path}" if active_ioc_path else "STM32CubeMX",
            class_name="SunAwtFrame",
            rect=Rect(0, 0, 1280, 960),
            client_rect=Rect(8, 30, 1264, 922),
            is_main=True,
            is_foreground=True,
        )
        el = UIElement(
            ref="e1",
            source="jab",
            role="push button",
            name="GENERATE CODE",
            actions=["click"],
            screen_rect=Rect(1100, 60, 140, 32),
            window_rect=Rect(1100, 60, 140, 32),
            norm_rect=[859, 62, 969, 96],
        )
        self.last_observation = UIObservation(
            screen_type="pinout_config",
            active_window=win,
            windows=[win],
            elements=[el],
            jab_available=True,
            jab_element_count=1,
            ocr_element_count=0,
            active_ioc_path=active_ioc_path,
            revision=1,
            scope="all",
            truncated=False,
        )

    def _record(self, method_name: str, /, **kwargs: Any) -> None:
        self.calls.append((method_name, kwargs))
        if self.raise_on_next is not None:
            exc = self.raise_on_next
            self.raise_on_next = None
            raise exc

    def _maybe_capture(
        self,
        include_image: bool | None = None,
        fmt: str | None = None,
    ) -> CaptureResult | None:
        if not self.config.should_include_image(include_image):
            return None
        return _make_sample_capture(fmt or self.config.image_format)

    def close(self) -> None:
        self.closed = True

    # 1. session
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
        self._record(
            "session",
            action=action,
            target_hwnd=target_hwnd,
            ioc_path=ioc_path,
            maximize=maximize,
            enable_jab=enable_jab,
            x=x,
            y=y,
            width=width,
            height=height,
            vision_mode=vision_mode,
            default_coord_space=default_coord_space,
            default_overlay=default_overlay,
            image_detail=image_detail,
            image_format=image_format,
            ocr_enabled=ocr_enabled,
            timeout_sec=timeout_sec,
        )
        if action == "status":
            return {
                "status": "applied",
                "running": True,
                "screen_type": "pinout_config",
                "active_ioc_path": self.active_ioc_path,
                "jab_available": True,
                "decision_gate": self.decision_gate.get_audit_summary(),
                "session_config": self.config.to_dict(),
            }
        if action == "configure":
            if vision_mode:
                self.config.vision_mode = vision_mode  # type: ignore[assignment]
            if default_coord_space:
                self.config.default_coord_space = default_coord_space  # type: ignore[assignment]
            if default_overlay:
                self.config.default_overlay = default_overlay  # type: ignore[assignment]
            if image_detail:
                self.config.image_detail = image_detail  # type: ignore[assignment]
            if image_format:
                self.config.image_format = image_format  # type: ignore[assignment]
            if ocr_enabled is not None:
                self.config.ocr_enabled = bool(ocr_enabled)
            return {
                "status": "applied",
                "action": "configure",
                "session_config": self.config.to_dict(),
            }
        if action == "launch":
            return {
                "status": "applied",
                "action": "launch",
                "launched": True,
                "pid": 9999,
                "active_ioc_path": ioc_path or self.active_ioc_path,
            }
        return {"status": "applied", "action": action}

    # 2. observe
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
        self._record(
            "observe",
            scope=scope,
            include_image=include_image,
            overlay=overlay,
            detail=detail,
            include_ocr=include_ocr,
            include_all_elements=include_all_elements,
            target_hwnd=target_hwnd,
            save_path=save_path,
        )
        cap = self._maybe_capture(include_image)
        data = self.last_observation.to_summary_dict()
        data["scope"] = scope
        if cap is not None:
            data["capture"] = cap.to_meta_dict()
        return data, cap

    # 3. inspect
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
        self._record(
            "inspect",
            kind=kind,
            query=query,
            role=role,
            ref=ref,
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
            max_results=max_results,
        )
        if kind == "region":
            cap = self._maybe_capture(include_image, fmt=image_format or "png")
            return {"kind": "region", "pane": pane, "elements": []}, cap
        if kind == "table":
            return {
                "kind": "table",
                "status": "applied",
                "found": True,
                "table": {"headers": ["Parameter", "Value"], "rows": []},
            }, None
        if kind == "combo":
            return {
                "kind": "combo",
                "status": "applied",
                "found": True,
                "selected": "Asynchronous",
                "items": ["Disable", "Asynchronous"],
            }, None
        if kind == "conflicts":
            return {
                "kind": "conflicts",
                "status": "applied",
                "conflict_count": 0,
                "open_dialogs": [],
                "ui_warnings": [],
                "ioc_audit_findings": [],
            }, None
        return {
            "kind": "find",
            "match_count": 1,
            "matches": [self.last_observation.elements[0].to_compact_dict()],
        }, None

    # 4. navigate
    def navigate(
        self,
        destination: str,
        scope: str = "auto",
        select_first: bool = True,
        observe_after: bool = True,
    ) -> tuple[dict[str, Any], CaptureResult | None]:
        self._record(
            "navigate",
            destination=destination,
            scope=scope,
            select_first=select_first,
            observe_after=observe_after,
        )
        cap = self._maybe_capture() if observe_after else None
        return {"status": "applied", "destination": destination, "scope": scope}, cap

    # 5. set_control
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
        self._record(
            "set_control",
            name=name,
            value=value,
            ref=ref,
            panel=panel,
            column=column,
            action=action,
            clear_first=clear_first,
            press_enter=press_enter,
        )
        return {
            "status": "applied",
            "target": ref or name,
            "from_value": "9600",
            "to_value": value,
        }, None

    # 6. press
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
        self._record(
            "press",
            ref=ref,
            text=text,
            path=path,
            button=button,
            clicks=clicks,
            modifiers=modifiers,
            observe_after=observe_after,
        )
        cap = self._maybe_capture() if observe_after else None
        return {"status": "applied", "ref": ref, "text": text, "path": path}, cap

    # 7. raw_input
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
        self._record(
            "raw_input",
            kind=kind,
            x=x,
            y=y,
            x2=x2,
            y2=y2,
            coord_space=coord_space,
            text=text,
            keys=keys,
            modifiers=modifiers,
            direction=direction,
            amount=amount,
            duration_ms=duration_ms,
        )
        return {"status": "unverified", "kind": kind, "visual_diff": 0.01}

    # 8. project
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
        self._record(
            "project",
            action=action,
            target=target,
            ioc_path=ioc_path,
            section=section,
            trustzone=trustzone,
            board_default_modes=board_default_modes,
            timeout_sec=timeout_sec,
        )
        if action == "generate" and self.trigger_decision_on_generate:
            rec = self.decision_gate.open_decision(
                kind="hardware_audit",
                risk="hardware",
                subject="Pre-generate hardware audit (1 finding)",
                question="SMPS vs LDO supply is not configured. Proceed as configured or pause?",
                evidence="STM32U575ZIT6Q has internal SMPS, defaults to LDO.",
                options=[
                    DecisionOption(
                        key="proceed_as_configured",
                        label="Proceed as configured",
                        effect="Approve audit and unlock code generation",
                    ),
                    DecisionOption(
                        key="pause_to_fix",
                        label="Pause to fix",
                        effect="Unlock writes without approving audit",
                    ),
                ],
                binding_key="pre_gen::supply::STM32U575ZIT6Q",
            )
            return rec.to_prompt_dict(), None

        if action == "read_ioc":
            return {
                "ioc_path": ioc_path or self.active_ioc_path,
                "section": section,
                "mcu": {"cpn": "STM32F446RET6"},
            }, None
        if action == "audit":
            return {
                "status": "applied",
                "action": "audit",
                "finding_count": 0,
                "findings": [],
            }, None
        if action in ("new_mcu", "new_board", "load_ioc", "generate"):
            return {
                "status": "applied",
                "action": action,
                "target": target,
            }, self._maybe_capture()
        return {"status": "applied", "action": action}, None

    # 9. wait
    def wait(
        self,
        timeout_sec: float = 20.0,
        wait_for_text: str = "",
        wait_for_no_dialog: bool = False,
        poll_interval_sec: float = 0.4,
    ) -> dict[str, Any]:
        self._record(
            "wait",
            timeout_sec=timeout_sec,
            wait_for_text=wait_for_text,
            wait_for_no_dialog=wait_for_no_dialog,
            poll_interval_sec=poll_interval_sec,
        )
        return {"status": "applied", "ready": True, "elapsed_ms": 12.0}

    # 10. decide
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
        self._record(
            "decide",
            action=action,
            decision_id=decision_id,
            choice=choice,
            user_words=user_words,
            question=question,
            options_csv=options_csv,
            reason=reason,
            risk=risk,
            source=source,
        )
        if action == "status":
            return {
                "status": "applied",
                "action": "status",
                **self.decision_gate.get_audit_summary(),
            }, None
        if action == "ask_user":
            opts = [
                DecisionOption(key=o.strip(), label=o.strip())
                for o in options_csv.split(",")
                if o.strip()
            ]
            rec = self.decision_gate.open_decision(
                kind="agent_question",
                risk=risk,  # type: ignore[arg-type]
                subject=reason or question,
                question=question,
                evidence=reason,
                options=opts,
            )
            return rec.to_prompt_dict(), None
        if action == "cancel":
            cancelled = self.decision_gate.cancel_pending(reason=reason or user_words)
            return {
                "status": "applied" if cancelled else "already_set",
                "action": "cancel",
                "writes_locked": self.decision_gate.is_locked,
            }, None
        # answer
        resolved = self.decision_gate.resolve(
            decision_id=decision_id,
            choice=choice,
            source=source,
            user_words=user_words,
            persist=choice.strip().lower() != "pause_to_fix",
        )
        return {
            "status": "applied",
            "action": "answer",
            "decision": resolved.to_audit_dict(),
            "writes_locked": self.decision_gate.is_locked,
        }, None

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
        self._record(
            "configure",
            peripheral=peripheral,
            context=context,
            mode=mode,
            params=params,
            nvic=nvic,
            pin=pin,
            hclk_mhz=hclk_mhz,
            observe_after=observe_after,
        )
        if self.decision_gate.is_locked and self.decision_gate.pending is not None:
            return self.decision_gate.pending.to_prompt_dict(), None
        cap = self._make_capture() if observe_after else None
        return {
            "status": "applied",
            "elapsed_ms": 42.0,
            "step_count": 1,
            "steps": [{"step": f"configure:{peripheral or pin or hclk_mhz}", "status": "applied"}],
            "changed": [{"peripheral": peripheral}],
            "revision": 1,
        }, cap


def _write_temp_ioc(tmp_path: Path) -> Path:
    ioc = tmp_path / "demo_project.ioc"
    ioc.write_text(
        "\n".join(
            [
                "Mcu.CPN=STM32F446RET6",
                "Mcu.Name=STM32F446R(C-E)Tx",
                "Mcu.Family=STM32F4",
                "Mcu.Package=LQFP64",
                "Mcu.IP0=USART2",
                "Mcu.Pin0=PA5",
                "PA5.Signal=GPIO_Output",
                "PA5.GPIO_Label=LD2",
                "RCC.HCLKFreq_Value=180000000",
                "ProjectManager.ProjectName=DemoApp",
                "ProjectManager.TargetToolchain=CMake",
            ]
        ),
        encoding="utf-8",
    )
    return ioc


# ---------------------------------------------------------------------------
# End-to-end in-memory V2 MCP protocol tests
# ---------------------------------------------------------------------------


async def test_mcp_inventory_all_10_tools_5_resources_and_5_prompts(tmp_path: Path) -> None:
    ioc = _write_temp_ioc(tmp_path)
    cfg = SessionConfig(vision_mode="on", installation={})
    ctrl = FakeV2Controller(cfg, active_ioc_path=str(ioc))
    server = create_server(config=cfg, controller=ctrl)

    async with Client(server) as client:
        # 1. Exact V3 Inventory checks (11 tools, 5 resources, 5 prompts)
        tools_res = await client.list_tools()
        tool_names = {t.name for t in tools_res.tools}
        assert len(tools_res.tools) == 11
        assert tool_names == {
            "session",
            "observe",
            "inspect",
            "navigate",
            "set_control",
            "press",
            "raw_input",
            "project",
            "wait",
            "decide",
            "configure",
        }

        resources_res = await client.list_resources()
        resource_uris = {str(r.uri) for r in resources_res.resources}
        assert resource_uris == {
            "cubemx://status",
            "cubemx://ui-tree",
            "cubemx://guide",
            "cubemx://project/ioc",
            "cubemx://decisions",
        }

        prompts_res = await client.list_prompts()
        prompt_names = {p.name for p in prompts_res.prompts}
        assert prompt_names == {
            "new_stm32_project",
            "configure_peripheral",
            "configure_pin",
            "configure_clocks_and_generate",
            "debug_conflict",
        }

        # 2. Exercise ALL 10 V2 tools end-to-end
        tool_invocations: list[tuple[str, dict[str, Any], bool]] = [
            # (tool_name, arguments, expects_image_in_vision_on)
            ("session", {"action": "status"}, False),
            ("session", {"action": "configure", "default_overlay": "som+grid", "ocr_enabled": "true"}, False),
            ("session", {"action": "launch", "ioc_path": str(ioc), "maximize": True}, False),
            ("observe", {"scope": "all", "include_image": "auto", "overlay": "som"}, True),
            ("inspect", {"kind": "find", "query": "GENERATE"}, False),
            ("inspect", {"kind": "region", "pane": "pinout_canvas", "image_format": "png"}, True),
            ("inspect", {"kind": "table"}, False),
            ("inspect", {"kind": "combo", "query": "Mode"}, False),
            ("inspect", {"kind": "conflicts"}, False),
            ("navigate", {"destination": "clock_config", "scope": "tab", "observe_after": True}, True),
            ("set_control", {"name": "Baud Rate", "value": "115200", "action": "set_text"}, False),
            ("press", {"ref": "e1", "observe_after": True}, True),
            ("raw_input", {"kind": "drag", "x": 100, "y": 100, "x2": 300, "y2": 300, "modifiers": "ctrl"}, False),
            ("project", {"action": "read_ioc", "ioc_path": str(ioc), "section": "summary"}, False),
            ("project", {"action": "audit", "ioc_path": str(ioc)}, False),
            ("project", {"action": "generate"}, True),
            ("wait", {"timeout_sec": 5.0, "wait_for_no_dialog": True}, False),
            ("decide", {"action": "status"}, False),
            ("configure", {"peripheral": "TIM2", "context": "M33NS", "mode": "Clock Source=Internal Clock"}, False),
        ]
        assert {name for name, _, _ in tool_invocations} == tool_names

        for tool_name, args, expects_image in tool_invocations:
            res = await client.call_tool(tool_name, args)
            assert res.is_error is not True, f"{tool_name}({args}) errored: {res.content}"
            assert isinstance(res.content[0], TextContent)
            payload = json.loads(res.content[0].text)
            assert isinstance(payload, dict)

            if expects_image:
                assert len(res.content) == 2, f"{tool_name} should return [TextContent, ImageContent]"
                img_block = res.content[1]
                assert isinstance(img_block, ImageContent)
                assert img_block.mime_type in ("image/jpeg", "image/png")
                wire = img_block.model_dump(by_alias=True)
                assert wire["mimeType"] == img_block.mime_type
                raw_bytes = base64.b64decode(img_block.data)
                decoded = Image.open(io.BytesIO(raw_bytes))
                assert decoded.size == (64, 48)
            else:
                assert len(res.content) == 1
                assert not any(isinstance(b, ImageContent) for b in res.content)

        # 3. Verify all 5 resources
        status_rr = await client.read_resource("cubemx://status")
        status_json = json.loads(status_rr.contents[0].text)  # type: ignore[union-attr]
        assert status_json["running"] is True

        tree_rr = await client.read_resource("cubemx://ui-tree")
        tree_json = json.loads(tree_rr.contents[0].text)  # type: ignore[union-attr]
        assert tree_json["cached"] is True
        assert tree_json["element_count"] == 1

        guide_rr = await client.read_resource("cubemx://guide")
        guide_text = guide_rr.contents[0].text  # type: ignore[union-attr]
        assert "STM32CubeMX 6.x" in guide_text
        assert "needs_user_decision" in guide_text
        assert "cubemx://decisions" in guide_text

        ioc_rr = await client.read_resource("cubemx://project/ioc")
        ioc_json = json.loads(ioc_rr.contents[0].text)  # type: ignore[union-attr]
        assert ioc_json["open"] is True
        assert ioc_json["mcu"]["cpn"] == "STM32F446RET6"

        decisions_rr = await client.read_resource("cubemx://decisions")
        decisions_json = json.loads(decisions_rr.contents[0].text)  # type: ignore[union-attr]
        assert decisions_json["writes_locked"] is False
        assert decisions_json["pending"] is None
        assert "history" in decisions_json

        # 4. Verify all 5 prompts
        prompt_calls: list[tuple[str, dict[str, str], list[str]]] = [
            (
                "new_stm32_project",
                {"target": "STM32F407VGT6", "mode": "mcu", "hclk_mhz": "168"},
                ["STM32F407VGT6", "project(", "set_control", "decide("],
            ),
            (
                "configure_peripheral",
                {"peripheral": "USART2", "mode": "Asynchronous", "parameters": "Baud=115200"},
                ["USART2", "navigate(", "set_control", "inspect(kind='conflicts')"],
            ),
            (
                "configure_pin",
                {"pin": "PA5", "signal": "GPIO_Output", "user_label": "LD2"},
                ["LD2", "navigate(", "press("],
            ),
            (
                "configure_clocks_and_generate",
                {"target_hclk_mhz": "168", "toolchain": "CMake"},
                ["168", "project(action='audit')", "project(action='generate')", "cubemx://decisions"],
            ),
            (
                "debug_conflict",
                {"symptom": "Red clock box on APB1"},
                ["Red clock box on APB1", "inspect(kind='conflicts')", "decide(action='ask_user'"],
            ),
        ]
        for pname, pargs, needles in prompt_calls:
            gp = await client.get_prompt(pname, pargs)
            assert len(gp.messages) >= 1
            msg_content = gp.messages[0].content
            assert isinstance(msg_content, TextContent)
            for needle in needles:
                assert needle in msg_content.text, f"Prompt {pname} missing {needle!r}"

    # Lifespan teardown must cleanly close controller
    assert ctrl.closed is True


async def test_text_only_mode_emits_zero_images() -> None:
    """Verify vision_mode='off' and include_image='false' NEVER emit ImageContent blocks."""
    # Case 1: vision_mode="off" at startup (even when caller explicitly requests include_image="true")
    cfg_off = SessionConfig(vision_mode="off", installation={})
    ctrl_off = FakeV2Controller(cfg_off)
    server_off = create_server(config=cfg_off, controller=ctrl_off)

    async with Client(server_off) as client:
        for tool_name, args in [
            ("observe", {"scope": "all", "include_image": "true"}),
            ("inspect", {"kind": "region", "pane": "clock_canvas", "include_image": "true"}),
            ("press", {"ref": "e1", "observe_after": True}),
            ("navigate", {"destination": "pinout_config", "scope": "tab", "observe_after": True}),
            ("project", {"action": "generate"}),
        ]:
            res = await client.call_tool(tool_name, args)
            assert res.is_error is not True
            assert len(res.content) == 1
            assert isinstance(res.content[0], TextContent)
            assert not any(isinstance(b, ImageContent) for b in res.content)

    # Case 2: vision_mode="on" with explicit include_image="false", then live toggle to "off"
    cfg_on = SessionConfig(vision_mode="on", installation={})
    ctrl_on = FakeV2Controller(cfg_on)
    server_on = create_server(config=cfg_on, controller=ctrl_on)

    async with Client(server_on) as client:
        res_no_img = await client.call_tool("observe", {"include_image": "false"})
        assert len(res_no_img.content) == 1
        assert not any(isinstance(b, ImageContent) for b in res_no_img.content)

        res_reg_no_img = await client.call_tool(
            "inspect", {"kind": "region", "pane": "top_bar", "include_image": "false"}
        )
        assert len(res_reg_no_img.content) == 1
        assert not any(isinstance(b, ImageContent) for b in res_reg_no_img.content)

        # Toggle vision_mode="off" at runtime via session(action="configure")
        await client.call_tool("session", {"action": "configure", "vision_mode": "off"})
        res_after_toggle = await client.call_tool("observe", {"include_image": "auto"})
        assert len(res_after_toggle.content) == 1
        assert not any(isinstance(b, ImageContent) for b in res_after_toggle.content)


# ---------------------------------------------------------------------------
# HITL Decision Gate: Chat Fallback + Native MCP Elicitation (mcp==2.3.0)
# ---------------------------------------------------------------------------


async def test_needs_user_decision_non_elicitation_chat_fallback(tmp_path: Path) -> None:
    """Clients without elicitation receive needs_user_decision and resolve via decide(answer)."""
    ioc = _write_temp_ioc(tmp_path)
    cfg = SessionConfig(vision_mode="off", installation={})
    ctrl = FakeV2Controller(cfg, active_ioc_path=str(ioc), trigger_decision_on_generate=True)
    server = create_server(config=cfg, controller=ctrl)

    async with Client(server) as client:
        gen_res = await client.call_tool("project", {"action": "generate"})
        assert gen_res.is_error is not True
        payload = json.loads(gen_res.content[0].text)  # type: ignore[union-attr]
        assert payload["status"] == "needs_user_decision"
        assert payload["writes_locked"] is True
        decision_id = payload["decision_id"]

        # cubemx://decisions reflects pending lock
        dec_res = await client.read_resource("cubemx://decisions")
        dec_json = json.loads(dec_res.contents[0].text)  # type: ignore[union-attr]
        assert dec_json["writes_locked"] is True
        assert dec_json["pending"]["decision_id"] == decision_id

        # Resolve via decide(action="answer") after user replies in chat
        ans_res = await client.call_tool(
            "decide",
            {
                "action": "answer",
                "decision_id": decision_id,
                "choice": "proceed_as_configured",
                "user_words": "Yes, keep LDO supply",
            },
        )
        assert ans_res.is_error is not True
        ans_payload = json.loads(ans_res.content[0].text)  # type: ignore[union-attr]
        assert ans_payload["status"] == "applied"
        assert ans_payload["writes_locked"] is False
        assert ans_payload["decision"]["source"] == "relayed"
        assert ans_payload["decision"]["chosen"] == "proceed_as_configured"

        # Resource reflects unlocked state and persisted ledger approval
        dec_after = json.loads(
            (await client.read_resource("cubemx://decisions")).contents[0].text  # type: ignore[union-attr]
        )
        assert dec_after["writes_locked"] is False
        assert dec_after["pending"] is None
        assert dec_after["persisted_approvals"] == 1


async def test_native_mcp_form_elicitation_legacy_accept(tmp_path: Path) -> None:
    """In mcp==2.3.0 mode='legacy', accepted form elicitation auto-resolves with source='elicited'."""
    ioc = _write_temp_ioc(tmp_path)
    cfg = SessionConfig(vision_mode="off", installation={})
    ctrl = FakeV2Controller(cfg, active_ioc_path=str(ioc), trigger_decision_on_generate=True)
    server = create_server(config=cfg, controller=ctrl)

    elicit_prompts: list[str] = []

    async def _accept_callback(_ctx: Any, params: Any) -> ElicitResult:
        elicit_prompts.append(str(params.message))
        return ElicitResult(
            action="accept",
            content={
                "choice": "proceed_as_configured",
                "notes": "Board uses external LDO, proceed",
            },
        )

    async with Client(server, mode="legacy", elicitation_callback=_accept_callback) as client:
        res = await client.call_tool("project", {"action": "generate"})
        assert res.is_error is not True
        payload = json.loads(res.content[0].text)  # type: ignore[union-attr]

        assert len(elicit_prompts) == 1
        assert "SMPS vs LDO" in elicit_prompts[0]
        assert "proceed_as_configured" in elicit_prompts[0]
        assert payload["status"] == "applied"
        assert payload["writes_locked"] is False
        assert payload["decision"]["source"] == "elicited"
        assert payload["decision"]["chosen"] == "proceed_as_configured"
        assert payload["decision"]["user_words"] == "Board uses external LDO, proceed"


async def test_native_mcp_form_elicitation_legacy_decline_falls_back(tmp_path: Path) -> None:
    """In mode='legacy', declining elicitation falls back to returning needs_user_decision untouched."""
    ioc = _write_temp_ioc(tmp_path)
    cfg = SessionConfig(vision_mode="off", installation={})
    ctrl = FakeV2Controller(cfg, active_ioc_path=str(ioc), trigger_decision_on_generate=True)
    server = create_server(config=cfg, controller=ctrl)

    called = 0

    async def _decline_callback(_ctx: Any, _params: Any) -> ElicitResult:
        nonlocal called
        called += 1
        return ElicitResult(action="decline")

    async with Client(server, mode="legacy", elicitation_callback=_decline_callback) as client:
        res = await client.call_tool("project", {"action": "generate"})
        assert res.is_error is not True
        payload = json.loads(res.content[0].text)  # type: ignore[union-attr]

        assert called == 1
        assert payload["status"] == "needs_user_decision"
        assert payload["writes_locked"] is True
        assert ctrl.decision_gate.is_locked is True


async def test_native_mcp_elicitation_auto_mode_can_send_request_false_fallback(
    tmp_path: Path,
) -> None:
    """In mcp==2.3.0 mode='auto' (can_send_request=False), server skips elicit cleanly and falls back."""
    ioc = _write_temp_ioc(tmp_path)
    cfg = SessionConfig(vision_mode="off", installation={})
    ctrl = FakeV2Controller(cfg, active_ioc_path=str(ioc), trigger_decision_on_generate=True)
    server = create_server(config=cfg, controller=ctrl)

    called = 0

    async def _unexpected_callback(_ctx: Any, _params: Any) -> ElicitResult:
        nonlocal called
        called += 1
        return ElicitResult(action="accept", content={"choice": "proceed_as_configured"})

    # mode="auto" negotiates single-exchange protocol where session.can_send_request is False
    async with Client(server, mode="auto", elicitation_callback=_unexpected_callback) as client:
        res = await client.call_tool("project", {"action": "generate"})
        assert res.is_error is not True
        payload = json.loads(res.content[0].text)  # type: ignore[union-attr]

        # Must NOT raise NoBackChannelError and must NOT invoke callback
        assert called == 0
        assert payload["status"] == "needs_user_decision"
        assert payload["writes_locked"] is True
        assert ctrl.decision_gate.is_locked is True


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("Exact ValueError: invalid ref 'e999'"),
        RuntimeError("Exact RuntimeError: STM32CubeMX window not found"),
        TimeoutError("Exact TimeoutError: timed out waiting for HCLK dialog"),
        FileNotFoundError("Exact FileNotFoundError: missing project.ioc"),
        ToolError("Exact ToolError: custom tool rejection"),
    ],
)
async def test_tool_error_propagation_unredacted(exc: Exception) -> None:
    """Controller exceptions propagate as MCP is_error=True with exact unredacted message."""
    cfg = SessionConfig(vision_mode="off", installation={})
    ctrl = FakeV2Controller(cfg)
    ctrl.raise_on_next = exc
    server = create_server(config=cfg, controller=ctrl)

    async with Client(server) as client:
        res = await client.call_tool("session", {"action": "status"})
        assert res.is_error is True
        assert len(res.content) >= 1
        assert isinstance(res.content[0], TextContent)
        assert str(exc) in res.content[0].text


# ---------------------------------------------------------------------------
# CLI config generator & doctor --json tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("client_name", SUPPORTED_CLIENTS)
@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("text_only", [False, True])
def test_cli_config_generates_valid_json_or_toml_for_every_client(
    client_name: str,
    transport: str,
    text_only: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify cli.py config --client <c> outputs valid JSON or TOML for every client."""
    argv = ["config", "--client", client_name, "--transport", transport]
    if text_only:
        argv.append("--text-only")

    exit_code = cli_main(argv)
    assert exit_code == 0
    stdout = capsys.readouterr().out.strip()
    assert stdout

    fmt = CLIENT_CONFIG_METADATA[client_name]["format"]
    if fmt == "toml":
        parsed_toml = tomllib.loads(stdout)
        assert "mcp_servers" in parsed_toml
        assert "stm32cubemx" in parsed_toml["mcp_servers"]
        if transport == "stdio" and text_only:
            assert parsed_toml["mcp_servers"]["stm32cubemx"]["env"]["STM32MX_VISION_MODE"] == "off"
    else:
        parsed_json = json.loads(stdout)
        assert isinstance(parsed_json, dict)
        assert "stm32cubemx" in json.dumps(parsed_json)
        if transport == "stdio" and text_only:
            assert "--text-only" in json.dumps(parsed_json)


def test_cli_config_all_covers_every_supported_client() -> None:
    doc = generate_client_config(client="all", transport="stdio")
    for name in SUPPORTED_CLIENTS:
        assert f"`{name}`" in doc


def test_installed_doctor_json_cli_command() -> None:
    """doctor --json prints valid JSON, and exits 1 only on a PC that is not ready (no CubeMX)."""
    exe = Path(sys.executable).parent / "stm32cubemx-mcp.exe"
    cmd = (
        [str(exe), "doctor", "--json"]
        if exe.is_file()
        else [sys.executable, "-m", "stm32cubemx_mcp.cli", "doctor", "--json"]
    )
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    report = json.loads(proc.stdout)
    assert proc.returncode == (report["readiness"]["status"] == "not_ready"), proc.stderr
    assert isinstance(report, dict)
    for key in ("python", "packages", "cubemx", "windows_ocr", "monitors", "readiness"):
        assert key in report
    assert report["packages"]["mcp"] is not None
    assert (report["readiness"]["status"] == "not_ready") == (not discover_cubemx_installation()["exe_path"])
