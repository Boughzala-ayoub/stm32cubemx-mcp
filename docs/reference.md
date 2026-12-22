# Reference

- [Plan lines](#plan-lines)
- [What happens when a step fails](#what-happens-when-a-step-fails)
- [Compile step](#compile-step)
- [Questions to the user](#questions-to-the-user)
- [Tools](#tools), [resources](#resources) and [prompts](#prompts)
- [Commands](#commands)
- [Environment variables](#environment-variables)
- [Adding the server by hand](#adding-the-server-by-hand)
- [How it sees and clicks](#how-it-sees-and-clicks)
- [Troubleshooting](#troubleshooting)

## Plan lines

`configure(plan=...)` takes one line per thing. The order does not matter, the server sorts them. Lines that start with `#` are ignored.

| Line | Example |
| --- | --- |
| New project | `new STM32H743ZIT6; mpu=no` or `new STM32U575ZIT6Q; trustzone=off` |
| Peripheral | `USART2: Mode=Asynchronous; Baud Rate=57600; Parity=Even` |
| Pin | `pin PB7=GPIO_Output; label=SENSOR_EN; pull=up; speed=high` |
| DMA | `dma USART2_RX; Mode=Circular; Priority=High` |
| Interrupt | `irq USART2 global interrupt; priority=5` |
| Clock | `clock hse=25; pll=HSE; sysclk=400; hclk=200; rtc=LSE` |
| FreeRTOS task | `task Sensors; priority=High; stack=512; entry=StartSensors` |
| FreeRTOS queue | `queue Samples; size=16; type=uint32_t` |
| Save | `save C:/work/demo/demo.ioc` |
| Toolchain | `toolchain CMake` |
| Generate code | `generate` |
| Compile | `build` (it also sets CMake and generates) |
| Practice mode | `practice on` |
| New lesson | `lesson when=...; trap=...; fix=...; proof=...` |

In a TrustZone project, add `context=secure` or `context=non-secure` to the peripheral, pin and interrupt lines.

The `dma` line does not work on chips with GPDMA, such as U5. There the AI sets each channel on the GPDMA page.

A call stops after about 45 seconds, because some apps give up after 60. `configure(plan="continue")` does the rest. It also carries on after a question to the user.

Before each save the server looks for values that CubeMX paints pink, because CubeMX saves those without a warning. After the save it returns the matching lines of the `.ioc` file.

## What happens when a step fails

The server tries a failed step again at once. If it still fails, it gets another try after the rest of the plan, because some CubeMX fields only open up once a DMA channel or another mode exists.

When the later try works, the server writes a rule, such as "STM32F4 ADC: set DMA Continuous Requests after the rest of the plan". The next run follows it from the start. A rule that causes a failure is switched off for good. Rules are in `%LOCALAPPDATA%\stm32cubemx_mcp\rules.json`. This lists the rules, the last runs and the failures that were never solved:

```powershell
& "$(uv tool dir)\stm32cubemx-mcp\Scripts\python.exe" -m stm32cubemx_mcp.rules
```

[`lessons.json`](../src/stm32cubemx_mcp/lessons.json) holds traps met on CubeMX 6.18.0, each with a fix that was checked in a saved project. The AI sees a lesson when its trap occurs. An AI can add one with a `lesson` line. The server keeps it only if a matching step failed in this session and the `proof` text is in the saved `.ioc`.

CubeMX gets slower and makes more mistakes after many projects in one session. It used 2.8 GB after about 80 projects in testing. Close and reopen it from time to time.

## Compile step

`build` sets the toolchain to CMake, generates the code, compiles it with `arm-none-eabi-gcc` and lists every error and warning with file and line. The step fails unless there are none.

CubeMX 6.18 writes `(READONLY)` in its linker scripts, which GCC 10 and older do not accept. ST's comment in the file says to remove it for those versions. The build step does that and lists it under `fixed`.

## Questions to the user

A tool can answer `needs_user_decision`. Every tool that changes something is then blocked until the user has answered. The AI shows the question and passes the answer on with `decide(action="answer", ...)`. The user can also click the button in CubeMX. Apps that support MCP forms show the question as a form.

This happens for:

- warnings, overwrite questions, downloads, licences and any dialog the server does not know
- TrustZone and the default settings of a board, unless the plan already says what to choose
- problems found in the check before code generation: SMPS or LDO not chosen, TrustZone memory regions not set, no debug pins, an RTOS that shares SysTick with the HAL, PWM channels with a duty of 0

Answers are saved in `.stm32cubemx_decisions.json` next to the `.ioc` file, so the same question does not come up again for that project.

With `practice on`, the AI may answer ordinary dialogs itself. It is off by default and works only for projects inside a folder called `practice`. The log marks those answers as `ai_practice`. Downloads, licences, sign-in and updates still go to the user.

## Tools

| Tool | What it does |
| --- | --- |
| `configure` | A whole job in one call, see [plan lines](#plan-lines) |
| `session` | Start, focus, move or close CubeMX, change settings such as `vision_mode` |
| `observe` | Read the screen or one part of it, with a screenshot if wanted |
| `inspect` | Search for an element, zoom into an area, read a whole table or list, list conflicts |
| `navigate` | Open a tab, a peripheral or a pin |
| `set_control` | Set one field, list, checkbox or table cell and read it back |
| `press` | Click a button, menu entry or pin |
| `raw_input` | Mouse and keyboard for anything else, such as dragging a signal to another pin |
| `project` | New project, load, save, generate, read the `.ioc`, check before generating |
| `wait` | Wait for a text, a dialog to close or CubeMX to finish |
| `decide` | Show, answer or cancel a question to the user |

Every parameter is a plain text, number or yes/no value. No lists or nested objects, because some models and apps cannot handle those.

Tools that change something say what happened:

| Status | Meaning |
| --- | --- |
| `applied` | Done, and the new value was read back |
| `already_set` | It was already like this |
| `not_applied` | It did not work |
| `ambiguous` | Several controls match, nothing was clicked |
| `needs_user_decision` | Waiting for the user |
| `blocked` | Not possible in this state |
| `unverified` | The click was sent, but there is nothing to read back |
| `outcome_unknown` | The result could not be read |

## Resources

| Address | Content |
| --- | --- |
| `cubemx://guide` | Instructions for the AI, with every lesson |
| `cubemx://status` | Window, open dialogs, current project, settings |
| `cubemx://ui-tree` | The last elements read from the screen |
| `cubemx://project/ioc` | Summary of the open `.ioc` file |
| `cubemx://decisions` | Open question, history and saved answers |

## Prompts

`new_stm32_project`, `configure_peripheral`, `configure_pin`, `configure_clocks_and_generate` and `debug_conflict`.

## Commands

If the terminal does not know `stm32cubemx-mcp`, run `uv tool update-shell` and open a new one.

| Command | What it does |
| --- | --- |
| `stm32cubemx-mcp` | Runs the server over stdio. AI apps start it this way |
| `stm32cubemx-mcp install` | Adds the server to every AI app found on this PC |
| `stm32cubemx-mcp doctor` | Checks CubeMX, Java, text recognition and monitors |
| `stm32cubemx-mcp config --client cursor` | Prints the entry for one app. `--client all` prints all of them |

Options for the server:

| Option | Values |
| --- | --- |
| `--text-only` | Never send images |
| `--transport` | `stdio` (default), `streamable-http`, `sse` |
| `--host`, `--port`, `--path` | `127.0.0.1`, `8765`, `/mcp` for HTTP |
| `--cubemx-dir` | Folder of STM32CubeMX |
| `--overlay` | `som` (numbered marks, default), `grid`, `som+grid`, `none` |
| `--coord-space` | `normalized` (0 to 1000, default), `image`, `window`, `screen` |
| `--log-level` | `DEBUG`, `INFO` (default), `WARNING`, `ERROR`. Logs go to stderr |

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `STM32MX_HOME` | found by itself | Folder with `STM32CubeMX.exe` |
| `STM32MX_EXE` | found by itself | Path of `STM32CubeMX.exe` |
| `STM32MX_JAB_DLL` | found by itself | Path of `windowsaccessbridge-64.dll` |
| `STM32MX_VISION_MODE` | `on` | `off` never sends images |
| `STM32MX_OVERLAY` | `som` | Marks drawn on screenshots |
| `STM32MX_COORD_SPACE` | `normalized` | Coordinates for `raw_input` and `inspect` |
| `STM32MX_IMAGE_DETAIL` | `standard` | `high` sends larger screenshots |
| `STM32MX_IMAGE_FORMAT` | `jpeg` | or `png` |
| `STM32MX_OCR_ENABLED` | `true` | Windows text recognition |
| `STM32MX_JAB_ENABLED` | `true` | Java Access Bridge |
| `STM32MX_SCREENSHOT_DIR` | off | Also save screenshots in this folder |

## Adding the server by hand

`stm32cubemx-mcp config --client <name>` prints the entry with the right path. The names are `claude-desktop`, `claude-code`, `cursor`, `vscode`, `codex`, `gemini`, `opencode`, `t3code`, `windsurf` and `cline`. The [`configs`](../configs) folder has the same entries as templates.

One server for several apps over HTTP:

```powershell
stm32cubemx-mcp --transport streamable-http
stm32cubemx-mcp config --client all --transport http
```

## How it sees and clicks

CubeMX is a Java program, and Windows cannot look inside its window. The server loads a small helper into CubeMX that reports what is on screen: fields, lists, tables and their positions. The helper only reads. It is compiled on first use with the Java that comes with CubeMX. If it does not load, the server falls back to the Java Access Bridge and to Windows text recognition, which also reads the pin names on the chip picture.

Every change is a real mouse click or key press. Before the first change to a saved project, the server copies the `.ioc` file next to the original.

## Troubleshooting

**The AI sees few or no elements.** Close CubeMX and let the AI start it with `session(action="launch")`. The helper then loads with it.

**CubeMX is not found.** Run `stm32cubemx-mcp doctor`. If CubeMX is in an unusual folder, set `STM32MX_HOME` in the `env` block of the entry in your app.

**Clicks do nothing.** CubeMX probably runs as administrator and your AI app does not. Windows then drops the clicks. Start both as a normal user.

**Everything is blocked.** There is an open question. Ask the AI for `decide(action="status")`, or answer the dialog in CubeMX.

**Text recognition is not available.** Add a language with text recognition in Windows Settings, under Time & language.

**Two monitors with different scaling.** Keep the CubeMX window on one of them.
