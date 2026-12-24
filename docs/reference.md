# Reference

- [Plan lines](#plan-lines)
- [What happens when a step fails](#what-happens-when-a-step-fails)
- [Compile step](#compile-step)
- [Questions to the user](#questions-to-the-user)
- [Tools](#tools), [resources](#resources) and [prompts](#prompts)
- [Commands](#commands)
- [Environment variables](#environment-variables)
- [Coming from version 0.1](#coming-from-version-01)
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

On chips with GPDMA, such as U5, a `dma` line takes the lowest free channel of GPDMA1. [`guide.md`](../src/stm32cubemx_mcp/guide.md) is the text the AI gets, with more examples.

A call works for 35 seconds and then finishes the step it is in, because some apps end a tool call after 60. `configure(plan="continue")` does the rest. With `seconds=110` a job needs fewer calls. More is not better in Claude Code, which moves a call to the background after 120 seconds.

## What happens when a step fails

A setting that did not arrive is tried up to three times, the last time after leaving and opening the page again. If it still fails, it gets another try after the rest of the plan, because some CubeMX fields only open up once a DMA channel or another mode exists.

When the later try works, that becomes a rule, such as "STM32F4 ADC: set DMA Continuous Requests after the rest of the plan". The next run follows it from the start. `session(action="doctor")` lists the rules, the last projects and the failures that were never solved.

After the save, every line of the plan is compared with the `.ioc` file, and what is missing is set and saved again. A few settings leave no clear trace in the file. The answer lists those under `not_verified`.

If CubeMX crashes, it is started again and the work is repeated. If it hangs for 3 minutes, the same happens, but you are asked first when the project is yours. CubeMX 6.18 can also freeze after you type a clock frequency. The helper frees it, and unsaved work stays.

## Compile step

`build` sets the toolchain to CMake, generates the code, compiles it with `arm-none-eabi-gcc` and lists every error and warning with file and line. The step fails unless there are none.

CubeMX 6.18 writes `(READONLY)` in its linker scripts, which GCC 10 and older do not accept. ST's comment in the file says to remove it for those versions. The build step does that and lists it under `fixed`.

## Questions to the user

A tool can answer `needs_user_decision`. Nothing more is clicked until the user has answered. The AI shows the question and passes the answer on with `decide`. The user can also click the button in CubeMX. Apps that support MCP forms show the question as a form.

This happens for:

- warnings, overwrite questions, downloads, licences and any dialog that the plan does not answer
- doubtful defaults found before the code is generated, such as the power supply type or missing debug pins

Answers are saved in `.stm32cubemx_decisions.json` next to the `.ioc` file.

With `practice on`, the AI may answer ordinary dialogs itself. It is off by default, works only for projects inside a folder called `practice`, and cannot be switched on while a question is open. The log marks those answers as `ai_practice`. Downloads, licences, sign-in and updates still go to the user.

## Tools

| Tool | What it does |
| --- | --- |
| `configure` | A whole job in one call, see [plan lines](#plan-lines) |
| `decide` | Passes on the user's answer to a question, then goes on with the plan |
| `check` | Reads a saved `.ioc`: real rates, doubtful settings, and what differs from a plan. Opens nothing |
| `project` | Opens a project, or reads the pins, clocks, interrupts and so on of an `.ioc` file |
| `session` | `status`: open project, open question, what is left. `doctor`: what is installed and learned |
| `observe` | Lists what is on screen, with a picture of the window if wanted |
| `press` | Clicks a number from `observe`, or a text |
| `raw_input` | Types, sends keys, scrolls and drags |

Every parameter is a plain text, number or yes/no value. No lists or nested objects, because some models and apps cannot handle those.

`status` in an answer of `configure`:

| Status | Meaning |
| --- | --- |
| `applied`, `already_set` | Done and compared with the saved file |
| `not_applied` | Something did not work. `not_done` has the lines and the reasons |
| `not_finished` | Out of time, call `configure(plan="continue")` |
| `needs_user_decision` | Waiting for the user |

## Resources

| Address | Content |
| --- | --- |
| `cubemx://guide` | Instructions for the AI |
| `cubemx://status` | Open project, dialogs, what is left of the plan |
| `cubemx://project/ioc` | Summary of the open `.ioc` file |
| `cubemx://decisions` | Saved answers of the open project |

## Prompts

`new_stm32_project`, `configure_peripheral`, `configure_pin`, `configure_clocks_and_generate` and `debug_conflict`.

## Commands

If the terminal does not know `stm32cubemx-mcp`, run `uv tool update-shell` and open a new one.

| Command | What it does |
| --- | --- |
| `stm32cubemx-mcp` | Runs the server over stdio. AI apps start it this way |
| `stm32cubemx-mcp install` | Adds the server to every AI app found on this computer |
| `stm32cubemx-mcp doctor` | Shows CubeMX, the compiler, the firmware packages and the learned rules |
| `stm32cubemx-mcp config --client cursor` | Prints the entry for one app. `--client all` prints all of them |

Options for the server:

| Option | Values |
| --- | --- |
| `--text-only` | Never send images |
| `--transport` | `stdio` (default), `streamable-http`, `sse` |
| `--host`, `--port`, `--path` | `127.0.0.1`, `8765`, `/mcp` for HTTP |
| `--cubemx-dir` | Folder of STM32CubeMX |
| `--log-level` | `DEBUG`, `INFO` (default), `WARNING`, `ERROR`. Logs go to stderr |

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `STM32MX_HOME` | found by itself | Folder of STM32CubeMX |
| `STM32MX_VISION_MODE` | `on` | `off` never sends images |
| `STM32MX_ENGINE` | downloaded | Path of your own `stm32mx` program |

## Coming from version 0.1

Run the install command again. The entries in your AI apps still work, and old options such as `--overlay` are ignored.

- `inspect` is now `observe`, `navigate` and `set_control` are plan lines, and `wait` is no longer needed.
- `session` no longer starts, moves or closes CubeMX. `configure` starts it, and the window can stay where it is.
- New projects from CubeMX's board list, marks on screenshots and Windows text recognition are gone.
- Rules that version 0.1 learned on your computer are not taken over.

## Adding the server by hand

`stm32cubemx-mcp config --client <name>` prints the entry with the right path. The names are `claude-desktop`, `claude-code`, `cursor`, `vscode`, `codex`, `gemini`, `opencode`, `t3code`, `windsurf` and `cline`. The [`configs`](../configs) folder has the same entries as templates.

One server for several apps over HTTP:

```powershell
stm32cubemx-mcp --transport streamable-http
stm32cubemx-mcp config --client all --transport http
```

## How it sees and clicks

The server passes each job to [`stm32mx`](https://github.com/Boughzala-ayoub/stm32cubemx-cli), a program without other parts. The installer downloads the version this server was tested with and checks it against a fixed checksum. `stm32mx` starts CubeMX with a small Java helper inside, or adds the helper to a CubeMX that is already open. The helper reads the window and gives it mouse and key events directly, so nothing goes through your real mouse. It listens only on your own computer, on 127.0.0.1, and only to commands with a random key. ST's files are not changed.

## Troubleshooting

**CubeMX is not found.** Run `stm32cubemx-mcp doctor`. If CubeMX is in an unusual folder, set `STM32MX_HOME` in the `env` block of the entry in your app.

**CubeMX does not let the helper in.** Save your work, close CubeMX and let the AI start it.

**Nothing is clicked.** There may be an open question. Ask the AI for `session(action="status")`, or answer the dialog in CubeMX.

**`stm32mx` could not be downloaded.** Get it from its [releases](https://github.com/Boughzala-ayoub/stm32cubemx-cli/releases) and set `STM32MX_ENGINE` to its path.
