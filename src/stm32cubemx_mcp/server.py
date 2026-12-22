"""MCP server definition exposing 11 flat-scalar V2 STM32CubeMX computer-use tools."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import inspect
import json
import logging
import re
from typing import Annotated, Any, Literal, TypeVar

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ContentBlock, ImageContent, TextContent, ToolAnnotations
from pydantic import BaseModel, Field

from . import __version__, lessons
from .config import SessionConfig
from .models import (
    CaptureResult,
    DecisionRisk,
    ImageFormat,
    MouseButton,
    OverlayMode,
    ScrollDirection,
)
from .prompts_resources import register_resources_and_prompts
from .schema_compat import patch_mcp_server_schemas

logger = logging.getLogger("stm32cubemx_mcp.server")

_T = TypeVar("_T")

# Flat primitive / Literal aliases kept at module scope so postponed annotations
# resolve cleanly across Pydantic and mcp==2.3.0 with zero anyOf/Optional unions.
TriStateBool = Literal["auto", "true", "false"]
VisionModeOpt = Literal["", "on", "off", "auto"]
CoordSpaceOpt = Literal["", "normalized", "image", "window", "screen"]
OverlayModeOpt = Literal["", "som", "grid", "som+grid", "none"]
ImageDetailOpt = Literal["", "standard", "high"]
ImageFormatOpt = Literal["", "jpeg", "png"]
PanePresetOpt = Literal[
    "",
    "full",
    "top_bar",
    "categories",
    "mode_config",
    "pinout_canvas",
    "clock_canvas",
    "active_dialog",
]
SessionAction = Literal[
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
]
ObserveScope = Literal[
    "all",
    "categories",
    "mode",
    "configuration",
    "pinout",
    "clock",
    "project_manager",
    "dialog",
]
InspectKind = Literal["find", "region", "table", "combo", "conflicts"]
NavigateScope = Literal["auto", "tab", "peripheral", "pin"]
ControlAction = Literal[
    "auto",
    "set_text",
    "select_option",
    "check",
    "uncheck",
    "toggle",
    "set_context",
]
RawInputKind = Literal[
    "click",
    "double_click",
    "right_click",
    "move",
    "drag",
    "scroll",
    "type",
    "keys",
]
ProjectAction = Literal[
    "new_mcu",
    "new_board",
    "load_ioc",
    "save",
    "generate",
    "read_ioc",
    "audit",
]
IocSection = Literal[
    "summary",
    "mcu",
    "pins",
    "peripherals",
    "clocks",
    "nvic",
    "dma",
    "project",
    "all",
]
TrustZoneOpt = Literal["ask", "enabled", "disabled"]
BoardDefaultModes = Literal["ask", "yes", "no"]
DecideAction = Literal["status", "answer", "cancel", "ask_user"]

SERVER_INSTRUCTIONS: str = (
    "You control the STM32CubeMX window on Windows with real clicks. "
    "FASTEST AND SAFEST WAY: write the whole job as text and send it in ONE call, "
    "configure(plan=...): new project, pins, peripherals, DMA, interrupts, clock, save, build. Do not "
    "explore first: names are matched for you, the order that avoids rework is applied for you, every "
    "step is read back, and a wrong name comes back with the names on offer. A failed step is tried "
    "again by itself, and what worked is remembered for the next run (learned). Resend only the "
    "lines still listed under not_done. End the job with a build line: it generates the code, compiles "
    "it and lists every error and warning. Do not call the job finished before build says 0 errors and "
    "0 warnings; if the firmware package or a compiler is missing, tell the user it was not compiled. After the save line, saved_file_says shows what is really in the "
    ".ioc: compare it with the job before you report. If the answer says to continue, call "
    "configure(plan='continue'). known_traps in an answer are tested fixes: follow them. When you beat "
    "a trap that was not listed, add it with a lesson line so the next session knows it. "
    "FOR ANYTHING A PLAN CANNOT DO: observe(scope=...) with a narrow scope (when truncated=true, "
    "narrow it further or use inspect), navigate, set_control (check its status), press, and raw_input "
    "as the last resort. project(...) loads, generates and reads .ioc files. "
    "ASKING THE USER: when any tool returns status='needs_user_decision', all changes are locked. Do "
    "not guess or click around it: show the user the question, evidence and options, wait for the real "
    "reply, then decide(action='answer', decision_id=..., choice=..., user_words=...). If the user "
    "answered in the CubeMX window itself, observe() or decide(action='status') unlocks. Put answers "
    "the user already gave into the plan (trustzone=on, mpu=no) and the dialog is not asked again. "
    "cubemx://guide has the full playbook and every lesson, cubemx://decisions the decision log."
)

_RECOVERABLE_CONTROLLER_ERRORS = (
    ValueError,
    RuntimeError,
    TimeoutError,
    FileNotFoundError,
)

_ELICITATION_TIMEOUT_SEC: float = 45.0


class _DecisionChoiceForm(BaseModel):
    """Flat primitive MCP elicitation schema for resolving a pending HITL decision."""

    choice: str = Field(
        description=(
            "Selected option key (or exact option label) from the choices listed above."
        )
    )
    notes: str = Field(
        default="",
        description="Optional additional instructions or context from the user.",
    )


def _parse_tristate(value: str) -> bool | None:
    """Convert a tri-state string ('auto', 'true', 'false') to ``bool | None``."""
    norm = value.strip().lower()
    if norm == "true":
        return True
    if norm == "false":
        return False
    return None


def _coerce_tristate_for_callable(
    func: Callable[..., Any],
    param_name: str,
    value: str,
) -> bool | str | None:
    """Adapt a tri-state MCP string ('auto'/'true'/'false') to the controller's parameter type.

    Defaults to ``bool | None`` (matching ``SessionConfig.should_include_image``),
    unless the target controller method explicitly defaults that parameter to a ``str``.
    """
    try:
        param = inspect.signature(func).parameters.get(param_name)
        if param is not None and isinstance(param.default, str):
            return value
    except (TypeError, ValueError):
        pass
    return _parse_tristate(value)


def _unpack_controller_result(
    result: Any,
) -> tuple[dict[str, Any], CaptureResult | None]:
    """Normalize controller return values of either ``dict`` or ``(dict, CaptureResult | None)``."""
    if isinstance(result, tuple) and len(result) == 2:
        data, capture = result
        return (
            data if isinstance(data, dict) else {"result": data},
            capture if isinstance(capture, CaptureResult) else None,
        )
    if isinstance(result, dict):
        return result, None
    return {"result": result}, None


_shown_traps: set[str] = set()


def _known_traps(data: dict[str, Any]) -> list[str]:
    """At most three lessons that fit what just went wrong or is on screen, each once per session."""
    parts = [v for k, v in data.items() if isinstance(v, str) and k not in ("next", "note", "project", "saved_file", "ioc_path")]
    parts += [f"{x['step']}: {x['why']}" for x in data.get("not_done") or [] if isinstance(x, dict) and "why" in x]
    chip = re.search(r"STM32[A-Z]+\d\w*", json.dumps([data.get("project"), data.get("observation"), parts], default=str))
    rows = [x for x in lessons.match(" | ".join(parts), chip[0] if chip else "", limit=99) if x["trap"] not in _shown_traps][:3]
    _shown_traps.update(x["trap"] for x in rows)
    return [lessons.brief(x) for x in rows]


def _format_tool_response(
    data: dict[str, Any],
    capture: CaptureResult | None,
) -> list[ContentBlock]:
    """Serialize structured tool data and optional capture into MCP ContentBlocks.

    Always returns a JSON ``TextContent`` block first. Appends an ``ImageContent``
    block only when ``capture`` is not ``None``, ensuring zero images are emitted
    in ``--text-only`` / ``vision_mode="off"`` sessions.
    """
    traps = _known_traps(data)
    if traps:
        data = {**data, "known_traps": traps}
    blocks: list[ContentBlock] = [
        TextContent(
            type="text",
            text=json.dumps(data, ensure_ascii=False, indent=2),
        )
    ]
    if capture is not None:
        blocks.append(
            ImageContent(
                type="image",
                data=base64.b64encode(capture.image_bytes).decode("ascii"),
                mime_type=capture.mime_type,
            )
        )
    return blocks


async def _run_controller_call(
    func: Callable[..., _T],
    *args: Any,
    **kwargs: Any,
) -> _T:
    """Execute a controller method off the asyncio event loop and map errors to ToolError."""
    try:
        if inspect.iscoroutinefunction(func):
            return await func(*args, **kwargs)
        result = await asyncio.to_thread(func, *args, **kwargs)
        if inspect.isawaitable(result):
            return await result
        return result
    except ToolError:
        raise
    except _RECOVERABLE_CONTROLLER_ERRORS as exc:
        raise ToolError(str(exc)) from exc


def _client_supports_form_elicitation(ctx: Context[Any, Any] | None) -> bool:
    """Return True only when the connected MCP client explicitly advertises form elicitation."""
    if ctx is None:
        return False
    try:
        session = getattr(ctx, "session", None)
    except Exception:
        return False
    if session is None:
        return False

    # In mcp==2.3.0, modern 2026-07-28 single-exchange connections cannot send
    # server-initiated requests (can_send_request is False -> NoBackChannelError).
    if getattr(session, "can_send_request", True) is False:
        return False

    caps = None
    try:
        caps = getattr(ctx, "client_capabilities", None)
    except Exception:
        caps = None
    if caps is None:
        client_params = getattr(session, "client_params", None)
        caps = getattr(client_params, "capabilities", None)
    if caps is None:
        return False

    elicit_cap = getattr(caps, "elicitation", None)
    if elicit_cap is None:
        return False

    # If client advertises only URL elicitation (form=None, url!=None), skip form elicitation.
    form_cap = getattr(elicit_cap, "form", None)
    url_cap = getattr(elicit_cap, "url", None)
    if form_cap is None and url_cap is not None:
        return False

    return True


def _format_elicitation_message(data: dict[str, Any]) -> str:
    """Render a ``needs_user_decision`` dict into a concise human prompt for MCP elicitation."""
    lines: list[str] = []
    subject = str(data.get("subject") or "").strip()
    risk = str(data.get("risk") or "").strip()
    header = (
        f"STM32CubeMX Decision Required ({risk})"
        if risk
        else "STM32CubeMX Decision Required"
    )
    if subject:
        header = f"{header}: {subject}"
    lines.append(header)

    question = str(data.get("question") or "").strip()
    if question:
        lines.append("")
        lines.append(question)

    evidence = str(data.get("evidence") or "").strip()
    if evidence:
        lines.append("")
        lines.append(f"Context: {evidence}")

    raw_options = data.get("options")
    if isinstance(raw_options, list) and raw_options:
        lines.append("")
        lines.append("Options (enter the option key in 'choice'):")
        for opt in raw_options:
            if isinstance(opt, dict):
                key = str(opt.get("key") or "").strip()
                label = str(opt.get("label") or "").strip()
                effect = str(opt.get("effect") or "").strip()
                entry = (
                    f"- {key}: {label}"
                    if label and label != key
                    else f"- {key or label}"
                )
                if effect:
                    entry = f"{entry} ({effect})"
                lines.append(entry)
            elif isinstance(opt, str) and opt.strip():
                lines.append(f"- {opt.strip()}")

    return "\n".join(lines)


async def _maybe_elicit_decision(
    ctx: Context[Any, Any] | None,
    ctrl: Any,
    data: dict[str, Any],
    capture: CaptureResult | None = None,
    *,
    timeout_sec: float = _ELICITATION_TIMEOUT_SEC,
) -> tuple[dict[str, Any], CaptureResult | None]:
    """Attempt native MCP form elicitation when a tool returns ``needs_user_decision``.

    Executed strictly OUTSIDE any controller lock. Only calls ``ctx.elicit`` when
    the client advertises form elicitation support and supports back-channel requests.
    Any decline, cancel, timeout, invalid option, or transport failure falls back
    cleanly to returning the exact ``needs_user_decision`` payload untouched so the
    AI model asks the user directly in chat.
    """
    if not isinstance(data, dict) or data.get("status") != "needs_user_decision":
        return data, capture

    decision_id = str(data.get("decision_id") or "").strip()
    if not decision_id:
        return data, capture

    if not _client_supports_form_elicitation(ctx):
        return data, capture

    decide_fn = getattr(ctrl, "decide", None)
    if not callable(decide_fn):
        return data, capture

    assert ctx is not None
    message = _format_elicitation_message(data)
    try:
        elicit_result = await asyncio.wait_for(
            ctx.elicit(message=message, schema=_DecisionChoiceForm),
            timeout=timeout_sec,
        )
    except Exception as exc:
        logger.debug(
            "Native MCP elicitation fell back to chat for decision %s: %s",
            decision_id,
            exc,
        )
        return data, capture

    if getattr(elicit_result, "action", None) != "accept":
        return data, capture

    form_data = getattr(elicit_result, "data", None)
    choice = str(getattr(form_data, "choice", "") or "").strip()
    notes = str(getattr(form_data, "notes", "") or "").strip()
    if not choice:
        return data, capture

    matched_choice = choice
    raw_options = data.get("options")
    if isinstance(raw_options, list) and raw_options:
        low = choice.lower()
        found_key: str | None = None
        for opt in raw_options:
            if isinstance(opt, dict):
                opt_key = str(opt.get("key") or "").strip()
                opt_label = str(opt.get("label") or "").strip()
                if opt_key.lower() == low or (opt_label and opt_label.lower() == low):
                    found_key = opt_key or opt_label
                    break
        if found_key is None and low not in {"cancel", "abort"}:
            logger.debug(
                "Elicited choice %r did not match options for decision %s; falling back to chat",
                choice,
                decision_id,
            )
            return data, capture
        if found_key is not None:
            matched_choice = found_key

    user_words = notes or choice
    call_kwargs: dict[str, Any] = {
        "action": "answer",
        "decision_id": decision_id,
        "choice": matched_choice,
        "user_words": user_words,
    }
    try:
        sig = inspect.signature(decide_fn)
        has_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if "source" in sig.parameters or has_var_kw:
            call_kwargs["source"] = "elicited"
    except (TypeError, ValueError):
        call_kwargs["source"] = "elicited"

    try:
        if inspect.iscoroutinefunction(decide_fn):
            raw_answer = await decide_fn(**call_kwargs)
        else:
            raw_answer = await asyncio.to_thread(decide_fn, **call_kwargs)
            if inspect.isawaitable(raw_answer):
                raw_answer = await raw_answer
    except Exception as exc:
        logger.debug(
            "Applying elicited choice for decision %s failed; falling back to chat: %s",
            decision_id,
            exc,
        )
        return data, capture

    ans_data, ans_capture = _unpack_controller_result(raw_answer)
    return ans_data, (ans_capture if ans_capture is not None else capture)


def create_server(
    config: SessionConfig | None = None,
    controller: Any = None,
) -> MCPServer:
    """Create and configure the STM32CubeMX V2 Computer-Use ``MCPServer``.

    Args:
        config: Optional runtime :class:`SessionConfig`. When omitted, loads defaults
            from environment variables via :meth:`SessionConfig.from_env`.
        controller: Optional controller implementation (useful for dependency injection
            and testing). When omitted, instantiates ``CubeMXController(config)``.

    Returns:
        A fully configured ``MCPServer`` with 11 flat-scalar tools, 5 resources,
        5 prompts, native MCP elicitation bridge, lifespan cleanup, and universally
        compatible sanitized tool schemas.
    """
    session_config = config if config is not None else SessionConfig.from_env()
    if controller is None:
        from .controller import CubeMXController

        ctrl: Any = CubeMXController(session_config)
    else:
        ctrl = controller

    @asynccontextmanager
    async def _lifespan(_srv: MCPServer) -> AsyncIterator[dict[str, Any]]:
        try:
            yield {"controller": ctrl, "config": session_config}
        finally:
            close_fn = getattr(ctrl, "close", None)
            if callable(close_fn):
                try:
                    if inspect.iscoroutinefunction(close_fn):
                        await close_fn()
                    else:
                        res = await asyncio.to_thread(close_fn)
                        if inspect.isawaitable(res):
                            await res
                except Exception:
                    logger.warning("Error while closing CubeMXController", exc_info=True)

    server = MCPServer(
        name="stm32cubemx-mcp",
        title="STM32CubeMX Computer-Use MCP Server",
        description=(
            "Universal Windows on-screen UI computer-use MCP server for STM32CubeMX "
            "(10 flat-scalar tools, vision + text-only JAB/OCR dual mode, verified "
            "receipts, and mandatory Human-in-the-Loop decision checkpoints)."
        ),
        instructions=SERVER_INSTRUCTIONS,
        version=__version__,
        lifespan=_lifespan,
    )

    # ------------------------------------------------------------------
    # 1. session — Process, Window & Session Configuration
    # ------------------------------------------------------------------

    @server.tool(
        name="session",
        description=(
            "Manage STM32CubeMX lifecycle, windows, and runtime session preferences: "
            "query status, launch/attach, focus/maximize/restore/minimize/move_resize, "
            "list windows, close dialogs/app, or update vision/coord/overlay/OCR settings."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
        structured_output=False,
    )
    async def session(
        action: Annotated[
            SessionAction,
            Field(
                description=(
                    "Session operation: 'status', 'launch', 'focus', 'maximize', "
                    "'restore', 'minimize', 'move_resize', 'list_windows', "
                    "'close_dialog', 'close_app', or 'configure'."
                )
            ),
        ],
        target_hwnd: Annotated[
            int,
            Field(
                description=(
                    "Optional Win32 window handle (HWND) for window operations. "
                    "Use 0 to target the active STM32CubeMX window."
                )
            ),
        ] = 0,
        ioc_path: Annotated[
            str,
            Field(
                description=(
                    "Optional path to an existing .ioc file to open when "
                    "action='launch'. Leave empty for the CubeMX Home screen."
                )
            ),
        ] = "",
        maximize: Annotated[
            bool,
            Field(
                description=(
                    "If true during action='launch', maximize the STM32CubeMX "
                    "window once ready (default: false)."
                )
            ),
        ] = False,
        enable_jab: Annotated[
            bool,
            Field(
                description=(
                    "If true during action='launch', enable Java Access Bridge "
                    "for semantic Swing widget inspection (default: true)."
                )
            ),
        ] = True,
        x: Annotated[
            int,
            Field(
                description=(
                    "Target screen X pixel for action='move_resize' "
                    "(ignored for other actions)."
                )
            ),
        ] = 0,
        y: Annotated[
            int,
            Field(
                description=(
                    "Target screen Y pixel for action='move_resize' "
                    "(ignored for other actions)."
                )
            ),
        ] = 0,
        width: Annotated[
            int,
            Field(
                description=(
                    "Target window width in pixels for action='move_resize' "
                    "(0 keeps current width)."
                )
            ),
        ] = 0,
        height: Annotated[
            int,
            Field(
                description=(
                    "Target window height in pixels for action='move_resize' "
                    "(0 keeps current height)."
                )
            ),
        ] = 0,
        vision_mode: Annotated[
            VisionModeOpt,
            Field(
                description=(
                    "For action='configure': 'on' (include screenshots), 'off' "
                    "(text-only, zero images), 'auto', or '' to leave unchanged."
                )
            ),
        ] = "",
        default_coord_space: Annotated[
            CoordSpaceOpt,
            Field(
                description=(
                    "For action='configure': default coordinate space "
                    "('normalized', 'image', 'window', 'screen'), or '' unchanged."
                )
            ),
        ] = "",
        default_overlay: Annotated[
            OverlayModeOpt,
            Field(
                description=(
                    "For action='configure': default screenshot overlay "
                    "('som', 'grid', 'som+grid', 'none'), or '' unchanged."
                )
            ),
        ] = "",
        image_detail: Annotated[
            ImageDetailOpt,
            Field(
                description=(
                    "For action='configure': screenshot resolution tier "
                    "('standard' up to 1280px or 'high' up to 1536px), or '' unchanged."
                )
            ),
        ] = "",
        image_format: Annotated[
            ImageFormatOpt,
            Field(
                description=(
                    "For action='configure': screenshot encoding format "
                    "('jpeg' or 'png'), or '' to leave unchanged."
                )
            ),
        ] = "",
        ocr_enabled: Annotated[
            TriStateBool,
            Field(
                description=(
                    "For action='configure': toggle Windows.Media.Ocr extraction "
                    "('true', 'false', or 'auto' to leave unchanged)."
                )
            ),
        ] = "auto",
        timeout_sec: Annotated[
            float,
            Field(
                description=(
                    "Maximum seconds to wait for STM32CubeMX to launch or "
                    "respond (default: 35.0)."
                )
            ),
        ] = 35.0,
        *,
        ctx: Context,
    ) -> list[ContentBlock]:
        raw = await _run_controller_call(
            ctrl.session,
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
            ocr_enabled=_coerce_tristate_for_callable(
                ctrl.session, "ocr_enabled", ocr_enabled
            ),
            timeout_sec=timeout_sec,
        )
        data, capture = _unpack_controller_result(raw)
        if action not in ("status", "list_windows"):
            data, capture = await _maybe_elicit_decision(ctx, ctrl, data, capture)
        return _format_tool_response(data, capture)

    # ------------------------------------------------------------------
    # 2. observe — Scoped Live UI Snapshot
    # ------------------------------------------------------------------

    @server.tool(
        name="observe",
        description=(
            "Capture a scoped live snapshot of STM32CubeMX returning detected screen "
            "state, open dialogs, semantic JAB ('eN') and OCR ('tN') UI elements with "
            "normalized 0..1000 bboxes, truncation flag, pending decision state, and "
            "(when vision is enabled) an annotated screenshot."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
        structured_output=False,
    )
    async def observe(
        scope: Annotated[
            ObserveScope,
            Field(
                description=(
                    "UI region scope to extract: 'all', 'categories', 'mode', "
                    "'configuration', 'pinout', 'clock', 'project_manager', or "
                    "'dialog' (default: 'all'; prefer narrow scopes to avoid truncation)."
                )
            ),
        ] = "all",
        include_image: Annotated[
            TriStateBool,
            Field(
                description=(
                    "Include screenshot image: 'auto' (follow session vision_mode), "
                    "'true' (include unless vision_mode='off'), or 'false' (JSON only)."
                )
            ),
        ] = "auto",
        overlay: Annotated[
            OverlayModeOpt,
            Field(
                description=(
                    "Visual overlay drawn on screenshot ('som', 'grid', 'som+grid', "
                    "'none'), or '' to use session default."
                )
            ),
        ] = "",
        detail: Annotated[
            ImageDetailOpt,
            Field(
                description=(
                    "Screenshot resolution tier ('standard' or 'high'), or '' "
                    "to use session default."
                )
            ),
        ] = "",
        include_ocr: Annotated[
            TriStateBool,
            Field(
                description=(
                    "Run Windows OCR for canvas text anchors ('tN'): 'auto' "
                    "(follow session config), 'true', or 'false'."
                )
            ),
        ] = "auto",
        include_all_elements: Annotated[
            bool,
            Field(
                description=(
                    "If true, include non-interactive labels/containers in addition "
                    "to interactive controls (default: false)."
                )
            ),
        ] = False,
        target_hwnd: Annotated[
            int,
            Field(
                description=(
                    "Optional Win32 window handle (HWND) to observe. Use 0 for "
                    "the active STM32CubeMX window or frontmost modal dialog."
                )
            ),
        ] = 0,
        save_path: Annotated[
            str,
            Field(
                description=(
                    "Optional local file path to save the captured screenshot. "
                    "Leave empty to skip saving."
                )
            ),
        ] = "",
    ) -> list[ContentBlock]:
        raw = await _run_controller_call(
            ctrl.observe,
            scope=scope,
            include_image=_coerce_tristate_for_callable(
                ctrl.observe, "include_image", include_image
            ),
            overlay=overlay,
            detail=detail,
            include_ocr=_coerce_tristate_for_callable(
                ctrl.observe, "include_ocr", include_ocr
            ),
            include_all_elements=include_all_elements,
            target_hwnd=target_hwnd,
            save_path=save_path,
        )
        data, capture = _unpack_controller_result(raw)
        return _format_tool_response(data, capture)

    # ------------------------------------------------------------------
    # 3. inspect — Deep Read-Only Inspection (Find / Region / Table / Combo / Conflicts)
    # ------------------------------------------------------------------

    @server.tool(
        name="inspect",
        description=(
            "Perform deep read-only inspection of STM32CubeMX: search UI elements "
            "('find'), crop/zoom a named pane or bounding box with OCR ('region'), "
            "read full Swing JTable rows/headers ('table'), list all JComboBox items "
            "including scrolled entries ('combo'), or summarize active pin/clock/UI "
            "conflicts ('conflicts')."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
        structured_output=False,
    )
    async def inspect_ui(
        kind: Annotated[
            InspectKind,
            Field(
                description=(
                    "Inspection mode: 'find' (search elements), 'region' (high-clarity "
                    "crop + OCR), 'table' (full JTable read), 'combo' (all JComboBox "
                    "items), or 'conflicts' (red/orange warnings & pin/clock conflicts)."
                )
            ),
        ],
        query: Annotated[
            str,
            Field(
                description=(
                    "Optional case-insensitive text filter for kind='find', "
                    "'table', 'combo', or 'conflicts'."
                )
            ),
        ] = "",
        role: Annotated[
            str,
            Field(
                description=(
                    "Optional accessibility role filter for kind='find' (e.g. "
                    "'push button', 'text', 'combo box', 'check box', 'table')."
                )
            ),
        ] = "",
        ref: Annotated[
            str,
            Field(
                description=(
                    "Optional target element ref ('eN' or 'tN') for kind='table', "
                    "'combo', or element-centered inspection."
                )
            ),
        ] = "",
        pane: Annotated[
            PanePresetOpt,
            Field(
                description=(
                    "Named CubeMX pane preset for kind='region' ('full', 'top_bar', "
                    "'categories', 'mode_config', 'pinout_canvas', 'clock_canvas', "
                    "'active_dialog'), or '' when passing explicit x1/y1/x2/y2."
                )
            ),
        ] = "",
        x1: Annotated[
            float,
            Field(
                description=(
                    "Left X coordinate of crop box for kind='region' in coord_space "
                    "(-1.0 when using a named pane preset)."
                )
            ),
        ] = -1.0,
        y1: Annotated[
            float,
            Field(
                description=(
                    "Top Y coordinate of crop box for kind='region' in coord_space "
                    "(-1.0 when using a named pane preset)."
                )
            ),
        ] = -1.0,
        x2: Annotated[
            float,
            Field(
                description=(
                    "Right X coordinate of crop box for kind='region' in coord_space "
                    "(-1.0 when using a named pane preset)."
                )
            ),
        ] = -1.0,
        y2: Annotated[
            float,
            Field(
                description=(
                    "Bottom Y coordinate of crop box for kind='region' in coord_space "
                    "(-1.0 when using a named pane preset)."
                )
            ),
        ] = -1.0,
        coord_space: Annotated[
            CoordSpaceOpt,
            Field(
                description=(
                    "Coordinate space for x1/y1/x2/y2 ('normalized', 'image', "
                    "'window', 'screen'), or '' for session default."
                )
            ),
        ] = "",
        run_ocr: Annotated[
            bool,
            Field(
                description=(
                    "If true during kind='region', run Windows OCR on the cropped "
                    "region to extract sharp pin/clock text anchors (default: true)."
                )
            ),
        ] = True,
        overlay: Annotated[
            OverlayMode,
            Field(
                description=(
                    "Visual overlay on cropped image for kind='region' ('none', "
                    "'som', 'grid', or 'som+grid'; default: 'none')."
                )
            ),
        ] = "none",
        image_format: Annotated[
            ImageFormat,
            Field(
                description=(
                    "Image encoding format for kind='region' ('png' for sharp small "
                    "text or 'jpeg'; default: 'png')."
                )
            ),
        ] = "png",
        save_path: Annotated[
            str,
            Field(
                description=(
                    "Optional local file path to save the cropped image for "
                    "kind='region'. Leave empty to skip saving."
                )
            ),
        ] = "",
        include_image: Annotated[
            TriStateBool,
            Field(
                description=(
                    "Include image block for kind='region': 'auto' (follow session "
                    "vision_mode), 'true', or 'false'."
                )
            ),
        ] = "auto",
        max_results: Annotated[
            int,
            Field(
                description=(
                    "Maximum number of matching items/rows to return (default: 30)."
                )
            ),
        ] = 30,
    ) -> list[ContentBlock]:
        raw = await _run_controller_call(
            ctrl.inspect,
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
            include_image=_coerce_tristate_for_callable(
                ctrl.inspect, "include_image", include_image
            ),
            max_results=max_results,
        )
        data, capture = _unpack_controller_result(raw)
        return _format_tool_response(data, capture)

    # ------------------------------------------------------------------
    # 4. navigate — Workspace Tabs, Peripheral Search & Pin Highlight
    # ------------------------------------------------------------------

    @server.tool(
        name="navigate",
        description=(
            "Navigate STM32CubeMX on screen to a workspace tab (e.g. 'pinout_config', "
            "'clock_config', 'project_manager', 'pinout_view', 'system_view', "
            "'code_generator'), search and select a peripheral in Categories (e.g. "
            "'USART2', 'SYS', 'RCC'), or search/highlight a pin on Pinout View (e.g. 'PA5')."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
        structured_output=False,
    )
    async def navigate(
        destination: Annotated[
            str,
            Field(
                description=(
                    "Target tab ('pinout_config', 'clock_config', 'project_manager', "
                    "'tools', 'home', 'pinout_view', 'system_view', 'code_generator', "
                    "'advanced_settings'), peripheral name (e.g. 'USART2', 'TIM2'), "
                    "or MCU pin name (e.g. 'PA5', 'PC13')."
                )
            ),
        ],
        scope: Annotated[
            NavigateScope,
            Field(
                description=(
                    "Navigation target kind: 'auto' (infer tab/peripheral/pin), "
                    "'tab', 'peripheral', or 'pin' (default: 'auto')."
                )
            ),
        ] = "auto",
        select_first: Annotated[
            bool,
            Field(
                description=(
                    "If true when searching peripherals, open/select the first "
                    "matching peripheral entry automatically (default: true)."
                )
            ),
        ] = True,
        observe_after: Annotated[
            bool,
            Field(
                description=(
                    "If true, capture and return updated UI state after navigating "
                    "(default: true)."
                )
            ),
        ] = True,
        *,
        ctx: Context,
    ) -> list[ContentBlock]:
        raw = await _run_controller_call(
            ctrl.navigate,
            destination=destination,
            scope=scope,
            select_first=select_first,
            observe_after=observe_after,
        )
        data, capture = _unpack_controller_result(raw)
        data, capture = await _maybe_elicit_decision(ctx, ctrl, data, capture)
        return _format_tool_response(data, capture)

    # ------------------------------------------------------------------
    # 5. set_control — Semantic Readback-Verified Control Editing
    # ------------------------------------------------------------------

    @server.tool(
        name="set_control",
        description=(
            "Semantically set a Swing control in STM32CubeMX (text field, JComboBox, "
            "checkbox, table parameter cell, or TrustZone/core context toggle) by "
            "label name or ref ('eN') with automatic live readback verification "
            "returning an explicit ActionStatus receipt."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
        structured_output=False,
    )
    async def set_control(
        name: Annotated[
            str,
            Field(
                description=(
                    "Control or table-row parameter label (e.g. 'Baud Rate', "
                    "'Debug', 'HCLK (MHz)', 'Prescaler'). Leave empty when "
                    "targeting solely by ref."
                )
            ),
        ] = "",
        value: Annotated[
            str,
            Field(
                description=(
                    "Desired value to apply (text string, combo-box option, "
                    "numeric parameter, or 'true'/'false' for checkboxes)."
                )
            ),
        ] = "",
        ref: Annotated[
            str,
            Field(
                description=(
                    "Optional exact UI element ref from observe/inspect (e.g. 'e14') "
                    "to disambiguate or target directly."
                )
            ),
        ] = "",
        panel: Annotated[
            str,
            Field(
                description=(
                    "Optional panel or tab hint to narrow lookup (e.g. 'mode', "
                    "'configuration', 'Parameter Settings', 'NVIC Settings', 'clock')."
                )
            ),
        ] = "",
        column: Annotated[
            str,
            Field(
                description=(
                    "Optional table column header when editing a multi-column JTable "
                    "row (e.g. 'Value', 'Enabled', 'Preemption Priority', 'Context')."
                )
            ),
        ] = "",
        action: Annotated[
            ControlAction,
            Field(
                description=(
                    "Edit strategy: 'auto' (infer from widget role), 'set_text', "
                    "'select_option', 'check', 'uncheck', 'toggle', or "
                    "'set_context' (default: 'auto')."
                )
            ),
        ] = "auto",
        clear_first: Annotated[
            bool,
            Field(
                description=(
                    "If true when entering text, select-all and clear existing "
                    "contents before typing (default: true)."
                )
            ),
        ] = True,
        press_enter: Annotated[
            bool,
            Field(
                description=(
                    "If true, commit the edited text/cell with Enter so CubeMX "
                    "validates and persists the value (default: true)."
                )
            ),
        ] = True,
        *,
        ctx: Context,
    ) -> list[ContentBlock]:
        raw = await _run_controller_call(
            ctrl.set_control,
            name=name,
            value=value,
            ref=ref,
            panel=panel,
            column=column,
            action=action,
            clear_first=clear_first,
            press_enter=press_enter,
        )
        data, capture = _unpack_controller_result(raw)
        data, capture = await _maybe_elicit_decision(ctx, ctrl, data, capture)
        return _format_tool_response(data, capture)

    # ------------------------------------------------------------------
    # 6. press — Semantic Button, Menu, Pin & Tree Activation
    # ------------------------------------------------------------------

    @server.tool(
        name="press",
        description=(
            "Activate a button, menu item, pin label, or hierarchical Swing tree/menu "
            "path in STM32CubeMX by semantic ref ('eN'/'tN'), visible text label, or "
            "path (e.g. 'System Core > SYS'), with optional mouse button, click count, "
            "modifier keys, and post-action observation."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
        structured_output=False,
    )
    async def press(
        ref: Annotated[
            str,
            Field(
                description=(
                    "Preferred target element ref from observe/inspect (e.g. 'e12' "
                    "or 't5'). Leave empty when targeting by text or path."
                )
            ),
        ] = "",
        text: Annotated[
            str,
            Field(
                description=(
                    "Visible button, menu, or pin text label to locate and press "
                    "when ref is empty (e.g. 'Resolve Clock Issues', 'Enter User Label')."
                )
            ),
        ] = "",
        path: Annotated[
            str,
            Field(
                description=(
                    "Optional hierarchical menu or tree path separated by '>' or "
                    "'/' (e.g. 'File > Save Project' or 'System Core > SYS')."
                )
            ),
        ] = "",
        button: Annotated[
            MouseButton,
            Field(
                description=(
                    "Mouse button to press ('left', 'right', or 'middle'; "
                    "default: 'left')."
                )
            ),
        ] = "left",
        clicks: Annotated[
            int,
            Field(
                description=(
                    "Click count (1 for single-click, 2 for double-click; default: 1)."
                )
            ),
        ] = 1,
        modifiers: Annotated[
            str,
            Field(
                description=(
                    "Optional modifier keys held during press as a flat string "
                    "(e.g. 'ctrl', 'shift', 'alt', 'ctrl+shift'). Leave empty for none."
                )
            ),
        ] = "",
        observe_after: Annotated[
            bool,
            Field(
                description=(
                    "If true, observe and return updated UI state (and screenshot "
                    "when vision is enabled) after pressing (default: false)."
                )
            ),
        ] = False,
        *,
        ctx: Context,
    ) -> list[ContentBlock]:
        raw = await _run_controller_call(
            ctrl.press,
            ref=ref,
            text=text,
            path=path,
            button=button,
            clicks=clicks,
            modifiers=modifiers,
            observe_after=observe_after,
        )
        data, capture = _unpack_controller_result(raw)
        data, capture = await _maybe_elicit_decision(ctx, ctrl, data, capture)
        return _format_tool_response(data, capture)

    # ------------------------------------------------------------------
    # 7. raw_input — Low-Level Win32 Coordinate / Keyboard Escape Hatch
    # ------------------------------------------------------------------

    @server.tool(
        name="raw_input",
        description=(
            "Low-level Win32 mouse and keyboard escape hatch for custom STM32CubeMX "
            "Java2D canvases (Pinout View Ctrl+Drag pin remapping, Clock Tree canvas, "
            "scrolling, hover tooltips, or raw keyboard shortcuts). Prefer set_control "
            "and press for standard Swing widgets."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
        structured_output=False,
    )
    async def raw_input(
        kind: Annotated[
            RawInputKind,
            Field(
                description=(
                    "Low-level input action: 'click', 'double_click', 'right_click', "
                    "'move', 'drag', 'scroll', 'type', or 'keys'."
                )
            ),
        ],
        x: Annotated[
            float,
            Field(
                description=(
                    "Primary X coordinate in coord_space (drag start X for 'drag', "
                    "-1.0 when unused)."
                )
            ),
        ] = -1.0,
        y: Annotated[
            float,
            Field(
                description=(
                    "Primary Y coordinate in coord_space (drag start Y for 'drag', "
                    "-1.0 when unused)."
                )
            ),
        ] = -1.0,
        x2: Annotated[
            float,
            Field(
                description=(
                    "Drag end X coordinate in coord_space for kind='drag' "
                    "(-1.0 when unused)."
                )
            ),
        ] = -1.0,
        y2: Annotated[
            float,
            Field(
                description=(
                    "Drag end Y coordinate in coord_space for kind='drag' "
                    "(-1.0 when unused)."
                )
            ),
        ] = -1.0,
        coord_space: Annotated[
            CoordSpaceOpt,
            Field(
                description=(
                    "Coordinate space for x/y/x2/y2 ('normalized', 'image', "
                    "'window', 'screen'), or '' for session default."
                )
            ),
        ] = "",
        text: Annotated[
            str,
            Field(
                description="Text string to type into the focused widget for kind='type'."
            ),
        ] = "",
        keys: Annotated[
            str,
            Field(
                description=(
                    "Key or shortcut chord string for kind='keys' (e.g. 'ctrl+s', "
                    "'alt+k', 'enter', 'escape', 'tab', 'ctrl+z')."
                )
            ),
        ] = "",
        modifiers: Annotated[
            str,
            Field(
                description=(
                    "Optional modifier keys held during click/drag/scroll as a flat "
                    "string (e.g. 'ctrl' for Pinout Ctrl+Drag remap, 'shift', 'alt')."
                )
            ),
        ] = "",
        direction: Annotated[
            ScrollDirection,
            Field(
                description=(
                    "Scroll direction for kind='scroll': 'up', 'down', 'left', or "
                    "'right' (default: 'down')."
                )
            ),
        ] = "down",
        amount: Annotated[
            int,
            Field(
                description="Number of scroll wheel notches for kind='scroll' (default: 3)."
            ),
        ] = 3,
        duration_ms: Annotated[
            int,
            Field(
                description=(
                    "Duration in milliseconds for smooth kind='drag' or hover pause "
                    "(default: 250)."
                )
            ),
        ] = 250,
        *,
        ctx: Context,
    ) -> list[ContentBlock]:
        raw = await _run_controller_call(
            ctrl.raw_input,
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
        data, capture = _unpack_controller_result(raw)
        data, capture = await _maybe_elicit_decision(ctx, ctrl, data, capture)
        return _format_tool_response(data, capture)

    # ------------------------------------------------------------------
    # 8. project — Project Creation, Load, Save, Audit, Read .ioc & Generate
    # ------------------------------------------------------------------

    @server.tool(
        name="project",
        description=(
            "Manage STM32CubeMX projects on screen and inspect saved .ioc ground truth: "
            "create from MCU/Board Selector ('new_mcu', 'new_board'), load ('load_ioc'), "
            "save ('save'), run pre-generate hardware audit ('audit'), trigger safe "
            "HITL-gated code generation ('generate'), or parse saved .ioc ('read_ioc')."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
        structured_output=False,
    )
    async def project(
        action: Annotated[
            ProjectAction,
            Field(
                description=(
                    "Project operation: 'new_mcu', 'new_board', 'load_ioc', "
                    "'save', 'generate', 'read_ioc', or 'audit'."
                )
            ),
        ],
        target: Annotated[
            str,
            Field(
                description=(
                    "Exact STM32 MCU commercial part number (e.g. 'STM32F407VGT6') "
                    "or ST board name (e.g. 'NUCLEO-F446RE') for 'new_mcu'/'new_board'."
                )
            ),
        ] = "",
        ioc_path: Annotated[
            str,
            Field(
                description=(
                    "Optional local .ioc file path for 'load_ioc', 'read_ioc', or "
                    "'audit'. Leave empty to use the active CubeMX project's .ioc."
                )
            ),
        ] = "",
        section: Annotated[
            IocSection,
            Field(
                description=(
                    "Section to return for action='read_ioc': 'summary', 'mcu', "
                    "'pins', 'peripherals', 'clocks', 'nvic', 'dma', 'project', or "
                    "'all' (default: 'summary')."
                )
            ),
        ] = "summary",
        trustzone: Annotated[
            TrustZoneOpt,
            Field(
                description=(
                    "How to handle STM32 TrustZone creation dialog for 'new_mcu'/"
                    "'new_board': 'ask' (pause with needs_user_decision), 'enabled', "
                    "or 'disabled' (default: 'ask')."
                )
            ),
        ] = "ask",
        board_default_modes: Annotated[
            BoardDefaultModes,
            Field(
                description=(
                    "How to handle Board Selector 'Initialize all peripherals with "
                    "their default Mode?' prompt: 'ask' (pause with "
                    "needs_user_decision), 'yes', or 'no' (default: 'ask')."
                )
            ),
        ] = "ask",
        timeout_sec: Annotated[
            float,
            Field(
                description=(
                    "Maximum seconds to wait for project creation, loading, or "
                    "code generation (default: 60.0)."
                )
            ),
        ] = 60.0,
        *,
        ctx: Context,
    ) -> list[ContentBlock]:
        raw = await _run_controller_call(
            ctrl.project,
            action=action,
            target=target,
            ioc_path=ioc_path,
            section=section,
            trustzone=trustzone,
            board_default_modes=board_default_modes,
            timeout_sec=timeout_sec,
        )
        data, capture = _unpack_controller_result(raw)
        if action not in ("read_ioc", "audit"):
            data, capture = await _maybe_elicit_decision(ctx, ctrl, data, capture)
        return _format_tool_response(data, capture)

    # ------------------------------------------------------------------
    # 9. wait — Poll for Loading, Expected Text, or Dialog Clear
    # ------------------------------------------------------------------

    @server.tool(
        name="wait",
        description=(
            "Wait until STM32CubeMX finishes loading/rendering, expected UI text "
            "appears in window titles/JAB/OCR, or active modal dialogs close."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
        structured_output=False,
    )
    async def wait(
        timeout_sec: Annotated[
            float,
            Field(
                description="Maximum seconds to wait before timing out (default: 20.0)."
            ),
        ] = 20.0,
        wait_for_text: Annotated[
            str,
            Field(
                description=(
                    "Optional case-insensitive substring to wait for in window "
                    "titles, JAB widgets, or OCR text. Leave empty for general readiness."
                )
            ),
        ] = "",
        wait_for_no_dialog: Annotated[
            bool,
            Field(
                description=(
                    "If true, wait until no modal dialog or popup window remains "
                    "open (default: false)."
                )
            ),
        ] = False,
        poll_interval_sec: Annotated[
            float,
            Field(
                description="Polling interval in seconds between UI checks (default: 0.4)."
            ),
        ] = 0.4,
    ) -> list[ContentBlock]:
        raw = await _run_controller_call(
            ctrl.wait,
            timeout_sec=timeout_sec,
            wait_for_text=wait_for_text,
            wait_for_no_dialog=wait_for_no_dialog,
            poll_interval_sec=poll_interval_sec,
        )
        data, capture = _unpack_controller_result(raw)
        return _format_tool_response(data, capture)

    # ------------------------------------------------------------------
    # 10. decide — Human-in-the-Loop Decision Gate
    # ------------------------------------------------------------------

    @server.tool(
        name="decide",
        description=(
            "Inspect, answer, cancel, or open a Human-in-the-Loop (HITL) user "
            "decision checkpoint. Use action='answer' ONLY after presenting the "
            "question and receiving the user's real reply; use action='ask_user' "
            "to pause and request explicit user guidance on hardware ambiguity."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        ),
        structured_output=False,
    )
    async def decide(
        action: Annotated[
            DecideAction,
            Field(
                description=(
                    "Decision gate operation: 'status' (check pending lock & "
                    "reconcile direct clicks), 'answer' (apply user's real reply), "
                    "'cancel' (cancel pending checkpoint), or 'ask_user' (open a "
                    "new HITL question locking writes until answered)."
                )
            ),
        ],
        decision_id: Annotated[
            str,
            Field(
                description=(
                    "Pending decision identifier (e.g. 'd1') returned by a prior "
                    "needs_user_decision response when action='answer' or 'cancel'."
                )
            ),
        ] = "",
        choice: Annotated[
            str,
            Field(
                description=(
                    "Selected option key or label from the user's reply when "
                    "action='answer'."
                )
            ),
        ] = "",
        user_words: Annotated[
            str,
            Field(
                description=(
                    "Verbatim summary/quote of what the user answered (recorded in "
                    "the decision audit ledger for provenance)."
                )
            ),
        ] = "",
        question: Annotated[
            str,
            Field(
                description=(
                    "Clear question to ask the user when action='ask_user'."
                )
            ),
        ] = "",
        options_csv: Annotated[
            str,
            Field(
                description=(
                    "Comma-separated selectable options for action='ask_user' "
                    "(e.g. 'smps,ldo' or 'remap_pin,disable_old_peripheral,cancel')."
                )
            ),
        ] = "",
        reason: Annotated[
            str,
            Field(
                description=(
                    "Engineering context/evidence explaining why user input is "
                    "needed (for action='ask_user') or why cancelling ('cancel')."
                )
            ),
        ] = "",
        risk: Annotated[
            DecisionRisk,
            Field(
                description=(
                    "Risk category for action='ask_user': 'info', 'hardware', "
                    "'security', 'destructive', or 'modal' (default: 'hardware')."
                )
            ),
        ] = "hardware",
        *,
        ctx: Context,
    ) -> list[ContentBlock]:
        raw = await _run_controller_call(
            ctrl.decide,
            action=action,
            decision_id=decision_id,
            choice=choice,
            user_words=user_words,
            question=question,
            options_csv=options_csv,
            reason=reason,
            risk=risk,
        )
        data, capture = _unpack_controller_result(raw)
        if action == "ask_user" or (
            action == "answer"
            and data.get("status") == "needs_user_decision"
            and str(data.get("decision_id") or "") != decision_id
        ):
            data, capture = await _maybe_elicit_decision(ctx, ctrl, data, capture)
        return _format_tool_response(data, capture)

    # ------------------------------------------------------------------
    # 11. configure — Turbo Batched On-Screen Hardware Configuration
    # ------------------------------------------------------------------

    @server.tool(
        name="configure",
        description=(
            "START HERE for any CubeMX job: do the whole job in one call with plan= (new project, pins, "
            "peripherals, DMA, interrupts, FreeRTOS, clock, save, generate, build). Real clicks on screen, every "
            "step read back and tried again if it failed, values CubeMX marks as wrong named, the saved .ioc "
            "lines and the compiler's errors and warnings returned. Waits while the user moves the mouse. Stops "
            "and asks when CubeMX opens a question. The other inputs set one peripheral, pin or HCLK."
        ),
        structured_output=False,
    )
    async def configure(
        plan: Annotated[
            str,
            Field(
                description=(
                    "The whole job, one line per thing, any order. Names and values as CubeMX shows them; a "
                    "clear part of the text is enough.\n"
                    "new STM32F446RET6; trustzone=on|off; mpu=no\n"
                    "RCC: High Speed Clock (HSE)=Crystal/Ceramic Resonator\n"
                    "SYS: Debug=Serial Wire; Timebase Source=TIM6\n"
                    "USART2: Mode=Asynchronous; Baud Rate=57600; Word Length=9 Bits; Parity=Even\n"
                    "TIM3: Clock Source=Internal Clock; Channel1=PWM Generation CH1; Prescaler=83; Counter Period=999; Pulse=500\n"
                    "ADC1: IN1=IN1 Single-ended; Number Of Conversion=2; Rank 2 > Channel=Channel 2; Rank 2 > Sampling Time=47.5\n"
                    "I2C1: I2C=I2C; I2C Speed Mode=Fast Mode   |   SPI1: Mode=Full-Duplex Master; Clock Phase (CPHA)=2 Edge\n"
                    "CAN1: Activated=on; Prescaler=6; Time Quanta in Bit Segment 1=11 Times   |   USB_OTG_FS: Mode=Device_Only\n"
                    "FREERTOS: Interface=CMSIS_V2; TOTAL_HEAP_SIZE=32768\n"
                    "task commTask; priority=High; stack=512; entry=StartCommTask   |   queue rxQueue; size=32; item=uint16_t\n"
                    "PWR: Power Regulator=SMPS   |   ICACHE: Mode=1-way\n"
                    "pin PA5=GPIO_Output; label=LED; level=High; pull=up; speed=High   |   pin PC13=GPIO_EXTI13; edge=falling; pull=up\n"
                    "pin PB8=I2C1_SCL (give every pin the job names; they are set before the modes)\n"
                    "dma USART2_RX; Mode=Circular; Priority=High\n"
                    "irq USART2 global interrupt; priority=5   |   irq EXTI13\n"
                    "clock hse=8; pll=HSE; source=PLL; sysclk=400; hclk=200; rtc=LSE\n"
                    "save C:/work/demo/demo.ioc (always <Name>/<Name>.ioc)\n"
                    "build (generates the code for CMake, compiles it, lists every error and warning; end each job with it)\n"
                    "generate (code only)   |   toolchain CMake|STM32CubeIDE|EWARM|MDK-ARM\n"
                    "TrustZone: add context=secure or context=non-secure to peripheral, pin and irq lines.\n"
                    "practice on: only for a project saved inside a folder called 'practice'; ordinary dialogs are then "
                    "answered without the user and logged as the AI's own choice.\n"
                    "lesson when=<search pattern for the failure>; trap=<what went wrong>; fix=<what worked>; proof=KEY=VALUE "
                    "(from the saved .ioc; the server checks it before it keeps the lesson).\n"
                    "One line each: '|' above only separates examples. Sending a line again is safe. 'continue' finishes a plan that "
                    "stopped for time or for a question."
                )
            ),
        ] = "",
        peripheral: Annotated[
            str,
            Field(
                description=(
                    "Optional peripheral name to open first (e.g. 'TIM2', 'USART1', "
                    "'SPI1', 'PWR', 'ICACHE', 'DEBUG', 'SAU', 'GTZC_S'). Leave empty "
                    "to operate on the currently open peripheral or pin/clock only."
                )
            ),
        ] = "",
        context: Annotated[
            str,
            Field(
                description=(
                    "Optional TrustZone/core runtime context to assign ('M33S', "
                    "'M33NS', 'secure', 'non_secure', or '' unchanged)."
                )
            ),
        ] = "",
        mode: Annotated[
            str,
            Field(
                description=(
                    "Optional semicolon-separated Mode panel edits (e.g. "
                    "'Clock Source=Internal Clock; Channel1=PWM Generation CH1' "
                    "or 'Enable SAU=true' or 'Power saving mode=true')."
                )
            ),
        ] = "",
        params: Annotated[
            str,
            Field(
                description=(
                    "Optional semicolon-separated Parameter Settings edits with "
                    "auto-scroll (e.g. 'Prescaler=159; Counter Period=999; Pulse=500' "
                    "or 'Power Regulator=SMPS')."
                )
            ),
        ] = "",
        nvic: Annotated[
            str,
            Field(
                description=(
                    "Optional semicolon-separated NVIC Settings interrupt toggles "
                    "(e.g. 'USART1 global interrupt=true')."
                )
            ),
        ] = "",
        pin: Annotated[
            str,
            Field(
                description=(
                    "Optional pin spec(s) separated by ';' in format "
                    "'PIN:Function[:Context[:UserLabel]]' (e.g. "
                    "'PC0:GPIO_Output:M33S:LED_SEC; PC7:GPIO_Output:M33NS:LED_NS')."
                )
            ),
        ] = "",
        hclk_mhz: Annotated[
            str,
            Field(
                description=(
                    "Optional target HCLK frequency in MHz on the Clock Configuration "
                    "tab (e.g. '160'). Leave empty to skip clock changes."
                )
            ),
        ] = "",
        observe_after: Annotated[
            bool,
            Field(
                description=(
                    "If true, return a post-configuration observation (and screenshot "
                    "when vision is enabled; default: false for maximum speed)."
                )
            ),
        ] = False,
        *,
        ctx: Context,
    ) -> list[ContentBlock]:
        raw = await _run_controller_call(
            ctrl.configure,
            plan=plan,
            peripheral=peripheral,
            context=context,
            mode=mode,
            params=params,
            nvic=nvic,
            pin=pin,
            hclk_mhz=hclk_mhz,
            observe_after=observe_after,
        )
        data, capture = _unpack_controller_result(raw)
        data, capture = await _maybe_elicit_decision(ctx, ctrl, data, capture)
        return _format_tool_response(data, capture)

    # Register MCP Resources (5) & Prompts (5) and sanitize all 11 tool schemas.
    register_resources_and_prompts(server, ctrl)
    patched = patch_mcp_server_schemas(server)
    logger.debug("Patched %d MCP tool schemas for universal AI compatibility", patched)

    # Expose controller reference for diagnostics and testing.
    server._cubemx_controller = ctrl  # type: ignore[attr-defined]
    return server


__all__ = [
    "SERVER_INSTRUCTIONS",
    "TriStateBool",
    "create_server",
]
