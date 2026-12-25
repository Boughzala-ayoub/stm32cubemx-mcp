"""The MCP server: eight tools, four resources and five prompts in front of stm32mx."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import tempfile
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ContentBlock, ImageContent, TextContent, ToolAnnotations
from pydantic import Field, create_model

from . import __version__, engine
from .ioc_parser import summarize_ioc
from .schema_compat import patch_mcp_server_schemas

logger = logging.getLogger("stm32cubemx_mcp.server")

GUIDE = (Path(__file__).parent / "guide.md").read_text(encoding="utf-8")
SERVER_INSTRUCTIONS, _rest = GUIDE.split("\n## Plan\n")
PLAN = _rest.split("\n## ")[0].strip()
FORM_SECONDS = 45.0
# many apps end a tool call after 60 seconds, and stm32mx finishes a step it has begun, which can take 15
SHORT = 35

Seconds = Annotated[int, Field(description="How long to work before handing back; 'continue' then goes on. Use 110 in Claude Code, which moves a call of more than 120 seconds to the background. Keep 35 if your app ends a tool call after 60 seconds.", ge=10, le=3000)]
READS = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
CHANGES = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)


async def _engine(*args: str, **kwargs: Any) -> dict[str, Any]:
    try:
        data = await engine.call(*args, **kwargs)
    except RuntimeError as exc:
        raise ToolError(str(exc)) from exc
    if data.get("status") == "error":
        raise ToolError(str(data.get("error")))
    return data


def _text(data: dict[str, Any]) -> list[ContentBlock]:
    return [TextContent(type="text", text=json.dumps(data, ensure_ascii=False, indent=2))]


def _shows_forms(ctx: Context[Any, Any]) -> bool:
    """Whether the app can show the user a form while a tool runs."""
    if getattr(ctx.session, "can_send_request", True) is False:
        return False  # the 2026 protocol has no way back to the app
    caps = getattr(ctx, "client_capabilities", None) or getattr(getattr(ctx.session, "client_params", None), "capabilities", None)
    can = getattr(caps, "elicitation", None)
    return can is not None and (getattr(can, "form", None) is not None or getattr(can, "url", None) is None)


async def _work(ctx: Context[Any, Any], *args: str, seconds: int = SHORT, stdin: str = "") -> list[ContentBlock]:
    """Run a command that clicks. A question goes to the user as a form. Without a clear answer the AI gets the question
    and asks in the chat."""
    end = time.monotonic() + seconds
    data = await _engine(*args, "--seconds", str(seconds), stdin=stdin, seconds=seconds)
    choices = data.get("choices")
    if data.get("status") != "needs_user_decision" or not choices or not _shows_forms(ctx):
        return _text(data)
    form = create_model(
        "Answer",
        choice=(Literal[tuple(choices)], Field(description="Your choice")),
        notes=(str, Field(default="", description="Anything to add")),
    )
    message = "\n\n".join(str(data[k]) for k in ("question", "evidence") if data.get(k))
    try:
        reply = await asyncio.wait_for(ctx.elicit(message=f"STM32CubeMX asks: {message}", schema=form), FORM_SECONDS)
    except Exception as exc:  # whatever the app does wrong, the question still reaches the user
        logger.info("No answer from the form, so the AI asks: %s", exc)
        return _text(data)
    if reply.action != "accept":
        return _text(data)
    left = max(10, round(end - time.monotonic()))  # the user's time counts too
    return _text(await _engine("answer", reply.data.choice, "--question", str(data.get("question_id", "")), "--words", reply.data.notes.strip() or reply.data.choice, "--seconds", str(left), seconds=left))


async def _open_file() -> str:
    """The .ioc file that is open in CubeMX, or an empty text."""
    return str((await _engine("status")).get("file") or "")


def create_server(images: bool = True) -> MCPServer:
    server = MCPServer(
        name="stm32cubemx-mcp",
        title="STM32CubeMX",
        description="Sets up STM32 projects in the real STM32CubeMX window, generates the code and compiles it.",
        instructions=SERVER_INSTRUCTIONS,
        version=__version__,
    )

    @server.tool(
        name="configure",
        description=(
            "START HERE for any CubeMX job: the whole job in one plan (new project, pins, peripherals, DMA, interrupts, "
            "FreeRTOS, clock, save, build). Checks every pin against ST's files before the first click, reads every step "
            "back, repeats what failed, compares the saved .ioc with the plan, and returns the real rates and the "
            "compiler's errors and warnings. Starts CubeMX if needed. Does not take the user's mouse."
        ),
        annotations=CHANGES,
        structured_output=False,
    )
    async def configure(
        plan: Annotated[str, Field(description=f"The plan, or 'continue' to go on with one that is not finished. {PLAN}")],
        seconds: Seconds = SHORT,
        *,
        ctx: Context,
    ) -> list[ContentBlock]:
        return await _work(ctx, "run", "-", stdin=plan, seconds=seconds)

    @server.tool(
        name="decide",
        description=(
            "Pass on the user's answer to an open question (status 'needs_user_decision'), then go on with the plan. "
            "Only after the user has replied. Nothing else is clicked until then."
        ),
        annotations=CHANGES,
        structured_output=False,
    )
    async def decide(
        choice: Annotated[str, Field(description="One of the choices, word for word.")],
        question_id: Annotated[str, Field(description="The question_id that came with the question, so that the answer cannot reach another one.")],
        user_words: Annotated[str, Field(description="What the user wrote. It goes into the project's decision log. Leave it empty only for an ordinary dialog in a practice project.")] = "",
        seconds: Seconds = SHORT,
        *,
        ctx: Context,
    ) -> list[ContentBlock]:
        words = ["--words", user_words] if user_words.strip() else []
        return await _work(ctx, "answer", choice, "--question", question_id, *words, seconds=seconds)

    @server.tool(
        name="check",
        description=(
            "Look into a saved .ioc without opening or changing anything: its real clock, SPI, UART, CAN and PWM rates, settings "
            "that compile but hardly ever work ('doubts'), and with a plan every line that differs. Needs no CubeMX window."
        ),
        annotations=READS,
        structured_output=False,
    )
    async def check(
        ioc_path: Annotated[str, Field(description="Full path of the .ioc file.")],
        plan: Annotated[str, Field(description="Optional plan to compare with, in the syntax of configure.")] = "",
    ) -> list[ContentBlock]:
        return _text(await _engine("check", ioc_path, *(["-"] if plan.strip() else []), stdin=plan))

    @server.tool(
        name="project",
        description="Open an existing .ioc project in CubeMX, or read what a saved .ioc file holds. New projects, saving and code go through configure.",
        annotations=CHANGES,
        structured_output=False,
    )
    async def project(
        action: Annotated[Literal["open", "read_ioc"], Field(description="'open' shows the project in CubeMX. 'read_ioc' reads the file and needs no window.")],
        ioc_path: Annotated[str, Field(description="Full path of the .ioc file. Leave it empty to read the open project.")] = "",
        section: Annotated[
            Literal["summary", "mcu", "pins", "peripherals", "clocks", "nvic", "dma", "project", "all"],
            Field(description="Which part to read."),
        ] = "summary",
        *,
        ctx: Context,
    ) -> list[ContentBlock]:
        if action == "open":
            if not ioc_path:
                raise ToolError("Which file? Give its full path as ioc_path.")
            return await _work(ctx, "open", ioc_path)
        path = ioc_path or await _open_file()
        if not path:
            raise ToolError("No saved project is open. Give the full path as ioc_path.")
        try:
            return _text(await asyncio.to_thread(summarize_ioc, path, section))
        except (OSError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(
        name="session",
        description="What is open in CubeMX, what is left of the plan and any open question; or what is installed and what was learned.",
        annotations=READS,
        structured_output=False,
    )
    async def session(
        action: Annotated[Literal["status", "doctor"], Field(description="'status' for the open project, 'doctor' for CubeMX, compiler, firmware packages and learned rules.")] = "status",
    ) -> list[ContentBlock]:
        return _text(await _engine(action))

    @server.tool(
        name="observe",
        description="List what is on screen in CubeMX, each with a number for press. Only for what a plan cannot do.",
        annotations=READS,
        structured_output=False,
    )
    async def observe(
        words: Annotated[str, Field(description="Only elements with these words, for example 'baud'. Empty lists the first 150.")] = "",
        tables: Annotated[bool, Field(description="Also read the tables, row by row.")] = False,
        image: Annotated[bool, Field(description="Add a picture of the CubeMX window. It works when other windows cover it.")] = False,
    ) -> list[ContentBlock]:
        blocks = _text(await _engine("look", *([words] if words.strip() else []), *(["--tables"] if tables else [])))
        if image and images:
            with tempfile.TemporaryDirectory() as folder:
                at = Path(folder) / "window.png"
                await _engine("shot", str(at))
                blocks.append(ImageContent(type="image", data=base64.b64encode(at.read_bytes()).decode("ascii"), mime_type="image/png"))
        return blocks

    @server.tool(
        name="press",
        description="Click one thing in CubeMX. Then observe again. Only for what a plan cannot do.",
        annotations=CHANGES,
        structured_output=False,
    )
    async def press(
        target: Annotated[str, Field(description="The number from the last observe, or the exact text, for example 'GENERATE CODE'.")],
        how: Annotated[Literal["left", "double", "right"], Field(description="Kind of click.")] = "left",
        *,
        ctx: Context,
    ) -> list[ContentBlock]:
        return await _work(ctx, "click", target, *([] if how == "left" else [f"--{how}"]))

    @server.tool(
        name="raw_input",
        description="Type, send keys, scroll or drag in the CubeMX window. Only for what a plan cannot do.",
        annotations=CHANGES,
        structured_output=False,
    )
    async def raw_input(
        kind: Annotated[Literal["type", "keys", "scroll", "drag"], Field(description="What to send.")],
        text: Annotated[str, Field(description="For 'type' the text. For 'keys' a key such as 'ctrl+s' or 'enter'. For 'scroll' the number from the last observe.")] = "",
        ticks: Annotated[int, Field(description="For 'scroll': steps of the wheel, down is positive.")] = 3,
        x: Annotated[int, Field(description="For 'drag': start, as given behind the @ by observe.")] = 0,
        y: Annotated[int, Field(description="For 'drag': start.")] = 0,
        x2: Annotated[int, Field(description="For 'drag': end.")] = 0,
        y2: Annotated[int, Field(description="For 'drag': end.")] = 0,
        *,
        ctx: Context,
    ) -> list[ContentBlock]:
        if kind != "drag" and not text:
            raise ToolError(f"'{kind}' needs text.")
        args = {"scroll": [text, str(ticks)], "drag": [str(n) for n in (x, y, x2, y2)]}.get(kind, [text])
        return await _work(ctx, kind, *args)

    # ---- resources ----

    def resource(uri: str, title: str, mime: str = "application/json") -> Any:
        return server.resource(uri, name=uri.split("://")[1].replace("/", "_"), title=title, description=title, mime_type=mime)

    @resource("cubemx://guide", "How to work with STM32CubeMX, with every kind of plan line", "text/markdown")
    def guide() -> str:
        return GUIDE

    @resource("cubemx://status", "Open project, dialogs, open question, what is left of the plan")
    async def status() -> str:
        return json.dumps(await _engine("status"), indent=2, ensure_ascii=False)

    @resource("cubemx://project/ioc", "Summary of the open .ioc file")
    async def project_ioc() -> str:
        path = await _open_file()
        return json.dumps(await asyncio.to_thread(summarize_ioc, path, "summary") if path else {"open": False}, indent=2, ensure_ascii=False)

    @resource("cubemx://decisions", "The answers saved beside the open project")
    async def decisions() -> str:
        path = await _open_file()
        log = Path(path).parent / ".stm32cubemx_decisions.json"
        return log.read_text(encoding="utf-8") if path and log.is_file() else json.dumps({"decisions": []})

    # ---- prompts ----

    end = " Follow cubemx://guide. End the plan with save and build, and finish with 0 errors and 0 warnings."

    @server.prompt(name="new_stm32_project", title="New STM32 project", description="Create a project for a chip or a board and compile it.")
    def new_stm32_project(
        target: Annotated[str, Field(description="Chip or board, for example STM32F407VGT6 or NUCLEO-H743ZI2.")],
        job: Annotated[str, Field(description="What it has to do, for example 'UART console, 2 PWM outputs'.")] = "",
        hclk_mhz: Annotated[str, Field(description="Optional clock in MHz.")] = "",
    ) -> str:
        return (
            f"Make a new STM32CubeMX project for {target}{': ' + job if job else ''}."
            + (f" Run it at {hclk_mhz} MHz." if hclk_mhz else "")
            + " For a board, use the full part number of its chip and the pins that the board really connects. Keep the debug pins on. Send it with configure(plan=...)."
            + end
        )

    @server.prompt(name="configure_peripheral", title="Set up a peripheral", description="Set the mode and settings of one peripheral in the open project.")
    def configure_peripheral(
        peripheral: Annotated[str, Field(description="For example USART2 or SPI1.")],
        mode: Annotated[str, Field(description="For example 'Asynchronous'.")],
        parameters: Annotated[str, Field(description="Optional settings, for example 'Baud Rate=115200; DMA for receive'.")] = "",
    ) -> str:
        return f"In the open STM32CubeMX project, set {peripheral} to {mode}{' with ' + parameters if parameters else ''}. Send the lines with configure(plan=...), then compare the rates in the answer with the request.{end}"

    @server.prompt(name="configure_pin", title="Set up a pin", description="Give one pin a function and a label in the open project.")
    def configure_pin(
        pin: Annotated[str, Field(description="For example PA5.")],
        signal: Annotated[str, Field(description="For example GPIO_Output or USART2_TX.")],
        user_label: Annotated[str, Field(description="Optional name in the code, for example LED.")] = "",
    ) -> str:
        return f"In the open STM32CubeMX project, send this line with configure(plan=...): pin {pin}={signal}{'; label=' + user_label if user_label else ''}. If the pin is in use, ask me before you take it away.{end}"

    @server.prompt(name="configure_clocks_and_generate", title="Set the clock and compile", description="Set the clock of the open project, generate the code and compile it.")
    def configure_clocks_and_generate(
        target_hclk_mhz: Annotated[str, Field(description="Clock in MHz, for example 168.")],
        toolchain: Annotated[str, Field(description="CMake, STM32CubeIDE, EWARM or MDK-ARM. Only CMake projects are compiled.")] = "CMake",
    ) -> str:
        last = "build" if toolchain.lower() == "cmake" else f"toolchain {toolchain}, then generate"
        return f"Set the open STM32CubeMX project to {target_hclk_mhz} MHz with a clock line in configure(plan=...). Ask me for the crystal frequency if the project does not show it. Then save and {last}. Compare the rates in the answer with what the peripherals need. Follow cubemx://guide."

    @server.prompt(name="debug_conflict", title="Find a problem", description="Find out why something in the open project does not work, and correct it.")
    def debug_conflict(symptom: Annotated[str, Field(description="The error, warning or red mark that you see.")]) -> str:
        return f"Something is wrong in the open STM32CubeMX project: {symptom}. Call session() for the file, then check(ioc_path=...) for its real rates and doubts, and observe() for what is on screen. Ask me before you take away a pin or a peripheral. Correct it with configure(plan=...).{end}"

    patch_mcp_server_schemas(server)
    return server
