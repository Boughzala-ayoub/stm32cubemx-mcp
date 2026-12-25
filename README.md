# stm32cubemx-mcp

Your AI sets up an STM32 project in the real STM32CubeMX window. You watch it set the pins, peripherals, DMA, interrupts and clock tree, and your own mouse and keyboard stay free. Then it saves the `.ioc`, generates the code and compiles it.

https://github.com/user-attachments/assets/dcd88fcf-88d1-4fcf-9d6d-935b1d26808f

One prompt, 4 minutes 35 seconds, compiled with 0 errors and 0 warnings. The PC was locked the whole time. Fast parts of the video have a label. The project from the video is in [`examples/RaceLogger`](examples/RaceLogger/RaceLogger.ioc).

**[Download the video](https://github.com/Boughzala-ayoub/stm32cubemx-mcp/releases/latest/download/stm32cubemx-mcp-demo.mp4)** (MP4, 8 MB)

## Install

It is the same command for every AI app. On Windows, in a terminal:

```powershell
powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/Boughzala-ayoub/stm32cubemx-mcp/main/install.ps1 | iex"
```

On Linux and macOS:

```sh
curl -fsSL https://raw.githubusercontent.com/Boughzala-ayoub/stm32cubemx-mcp/main/install.sh | sh
```

It adds the server to each of these apps it finds on your PC: Claude Code, Claude Desktop, Codex, Cursor, VS Code, OpenCode, Gemini CLI, Antigravity, Copilot CLI, Windsurf, Cline, Roo Code, Kiro and LM Studio. At the end it prints a small JSON block. For any other MCP app, paste that block into its MCP settings.

Restart your AI app and ask for a project. This is the prompt from the video:

> Make a race car data logger on the STM32U575ZIT6Q: CAN bus, GPS, IMU, 4 analog sensors, SD card and USB. Compile it.

### What you need

- Windows 10 or 11. Linux and macOS should work too, but nobody has tried them with a real CubeMX yet
- [STM32CubeMX](https://www.st.com/en/development-tools/stm32cubemx.html) 6
- For the compile step: `cmake`, `ninja` and `arm-none-eabi-gcc` on the PATH, and the CubeMX firmware package for your chip family

You do not need Python. The script installs [uv](https://docs.astral.sh/uv), which brings its own, and it does not need administrator rights.

### What the script changes

The server goes into its own folder. It also downloads one program, [`stm32mx`](https://github.com/Boughzala-ayoub/stm32cubemx-cli), and checks it against a fixed checksum. Each app gets one entry called `stm32cubemx`. Settings files are copied before they change, and an entry that already exists is left alone.

To update, run the same command again. To remove it, run `uv tool uninstall stm32cubemx-mcp`, delete the `stm32cubemx` entry from your app's MCP settings, and delete the folder `%LOCALAPPDATA%\stm32cubemx_mcp` (`~/.local/share/stm32cubemx_mcp` on Linux and macOS).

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

The names are the ones you see in CubeMX, and the lines can be in any order. Then the server does this:

1. It checks every pin against ST's own files. A pin or function that your chip does not have comes back before the first click, with the pins that have it.
2. It sets each line in the CubeMX window and reads it back. What fails is tried again, and what helped is remembered for the next project.
3. It saves, compares every line of the plan with the `.ioc` file and repeats what is missing.
4. It calculates the real SPI, UART, CAN and PWM rates from the saved clock, so a wrong prescaler shows up.
5. `build` compiles the code and lists every error and warning. It also names settings that compile but hardly ever work on a board, such as DMA without the interrupt it needs.

If CubeMX freezes or crashes, the server frees it or starts it again and repeats the work.

You can also ask your AI to check an `.ioc` file you already have. That opens and changes nothing.

## You can keep working

The clicks and keys go to the CubeMX window only. CubeMX can stay behind your other windows, and on Windows the work goes on while the screen is locked. The PC must not go to sleep. A red frame and a small red pointer show where the AI is. If you click or type in CubeMX yourself, the AI waits until you have done nothing there for 2 seconds.

## It asks you first

The server stops and asks before anything that depends on your hardware or your account: the power supply type, overwriting files, firmware downloads, licences, sign-ins. Until you answer, it clicks nothing more. Your answers are saved next to the project. A project that you had before gets a backup copy before the first change.

## Good to know

- It was tested on Windows 11 with CubeMX 6.18.0. Projects for U5 and F4 chips were compiled with 0 errors and 0 warnings. G4 and H7 projects were made but not compiled.
- For a board such as a NUCLEO, the project starts from its chip, not from CubeMX's board list. Tell your AI which board you have, so it uses the right pins.
- Full jobs have been run from Claude Code. OpenCode connects too. The other apps get the entry their documentation describes, but no full job has been run from them yet.
- A clean compile does not prove the project works on your board. Check the pins, the crystal frequency and the power supply yourself.
- If your model cannot read images, add `--text-only` to the server's arguments.

If your AI can run commands in a terminal, you do not need MCP: [stm32cubemx-cli](https://github.com/Boughzala-ayoub/stm32cubemx-cli) is the same program with a skill. If you would rather have no window at all, [cubemx-tools](https://github.com/Boughzala-ayoub/cubemx-tools) does this kind of job headless.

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
