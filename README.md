# stm32cubemx-mcp

Your AI sets up an STM32 project in the real STM32CubeMX window. You watch it click the pins, peripherals, DMA, interrupts and clock tree. Then it saves the `.ioc`, generates the code and compiles it.

https://github.com/user-attachments/assets/bf13effe-c231-4a0a-a3c0-0187eb068e31

One prompt, 4 minutes 58 seconds, compiled with 0 errors and 0 warnings. The project from the video is in [`examples/RaceLogger`](examples/RaceLogger/RaceLogger.ioc).

**[Download the video](https://github.com/Boughzala-ayoub/stm32cubemx-mcp/releases/latest/download/stm32cubemx-mcp-demo.mp4)** (MP4, 7 MB)

## Install

Open a terminal on Windows and run this. It is the same command for every AI app.

```powershell
powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/Boughzala-ayoub/stm32cubemx-mcp/main/install.ps1 | iex"
```

It adds the server to each of these apps it finds on your PC: Claude Code, Claude Desktop, Codex, Cursor, VS Code, OpenCode, Gemini CLI, Antigravity, Copilot CLI, Windsurf, Cline, Roo Code, Kiro and LM Studio. At the end it prints a small JSON block. For any other MCP app, paste that block into its MCP settings.

Restart your AI app and ask for a project. This is the prompt from the video:

> Make a race car data logger on the STM32U575ZIT6Q: CAN bus, GPS, IMU, 4 analog sensors, SD card and USB. Compile it.

### What you need

- Windows 10 or 11
- [STM32CubeMX](https://www.st.com/en/development-tools/stm32cubemx.html) 6
- For the compile step: `cmake`, `ninja` and `arm-none-eabi-gcc` on the PATH, and the CubeMX firmware package for your chip family

You do not need Python. The script installs [uv](https://docs.astral.sh/uv), which brings its own, and it does not need administrator rights.

### What the script changes

The server goes into its own folder. Each app gets one entry called `stm32cubemx`. Settings files are copied before they change, and an entry that already exists is left alone.

To update, run the same command again. To remove it, run `uv tool uninstall stm32cubemx-mcp` and delete the `stm32cubemx` entry from your app's MCP settings.

## How it works

The AI writes the whole job as a short text and sends it in one call:

```text
new STM32F446RET6
RCC: High Speed Clock (HSE)=Crystal/Ceramic Resonator
SYS: Debug=Serial Wire
pin PA5=GPIO_Output; label=LED_STATUS
USART2: Mode=Asynchronous; Baud Rate=57600; Parity=Even
dma USART2_RX; Mode=Circular; Priority=High
irq USART2 global interrupt; priority=5
clock hse=8; pll=HSE; source=PLL; hclk=180
save C:/work/demo/demo.ioc
build
```

The server puts the lines in a good order, clicks each setting and reads it back from the screen. If a name is wrong, the AI gets the names CubeMX offers. If a step fails, the server tries it again, and it remembers what worked for the next project.

After the save, the AI gets the real lines from the `.ioc` file to compare with the job. The `build` line compiles the code and lists every error and warning.

## It asks you first

The server stops and asks before anything that depends on your hardware or your account: TrustZone, the power supply type, overwriting files, firmware downloads, licences. Until you answer, it blocks every click. Your answers are saved next to the project, so you are asked once.

It uses your real mouse. If you move the mouse, it waits until you are done and then carries on.

## Good to know

- It was tested with CubeMX 6.18.0 on F4, G4, H7 and U5 chips. The compile step has only run on U5 so far.
- Full jobs have been run from Claude Code. OpenCode connects too. The other apps get the entry their documentation describes, but no full job has been run from them yet.
- A clean compile does not prove the project works on your board. Check the pins, the crystal frequency and the power supply yourself.
- On chips with GPDMA, such as U5, the AI sets each DMA channel by hand, which takes longer.
- If your model cannot read images, add `--text-only` to the server's arguments.

If you would rather have no window at all, [cubemx-tools](https://github.com/Boughzala-ayoub/cubemx-tools) does this kind of job headless.

## More

- [Reference](docs/reference.md): all plan lines, tools, settings and troubleshooting
- [Config templates](configs) for each app, if you want to add the server by hand

To work on the code:

```powershell
git clone https://github.com/Boughzala-ayoub/stm32cubemx-mcp; cd stm32cubemx-mcp
uv run --extra dev pytest
```

## License

[MIT](LICENSE). This is an independent project. It is not made or endorsed by STMicroelectronics.
