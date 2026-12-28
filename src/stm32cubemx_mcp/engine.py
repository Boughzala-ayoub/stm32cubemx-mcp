"""stm32mx, the program that works in the CubeMX window: https://github.com/Boughzala-ayoub/stm32cubemx-cli"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

import anyio

VERSION = "0.2.4"
# a new version goes in here together with its checksums, never "the latest"
FILES = {
    "win32": ("stm32mx-windows-x64.exe", "cabd3a07bde46647f854005494839e8e78900ac442d9c395a1a4db5a13d28568"),
    "linux x86_64": ("stm32mx-linux-x64", "732c1d0b8c5e6e0da86880004816feae048edf8e6f1d2a9bb558fa237a55e89a"),
    "darwin arm64": ("stm32mx-macos-arm64", "ccdda5703ca8131c93203d5d0cf8e4fcaf8000d90afa349a2da5571a6356b971"),
    "darwin x86_64": ("stm32mx-macos-x64", "20c5bd7bf261e061c4545e03f35cf23a659fb2e5f43d3b37ee459e44bb7c209a"),
}
# stm32mx speaks to an AI with a shell; ours has tools
WORDS = [
    (r'stm32mx answer "<choice>" --question (\w+) --words "<what the user wrote>"', r'decide(choice=..., question_id="\1", user_words=<what the user wrote>)'),
    (r'add --words "<what they wrote>"', "give what they wrote as user_words"),
    (r"(?:Run )?stm32mx look \"(.*?)\" and click its number", r'observe(words="\1"), then press its number'),
    (r"stm32mx run (continue|build)", r'configure(plan="\1")'),
    (r"stm32mx run", "configure(plan=...)"),
    (r"stm32mx open", 'project(action="open")'),
    (r"stm32mx check", "check(ioc_path=...)"),
    (r"stm32mx status", 'session(action="status")'),
    (r"stm32mx look", "observe()"),
]

def program() -> str:
    """The path of stm32mx. The first call downloads it."""
    if own := os.environ.get("STM32MX_ENGINE"):
        return own
    here = sys.platform if sys.platform == "win32" else f"{sys.platform} {platform.machine()}"
    if here not in FILES:
        raise RuntimeError(f"There is no stm32mx for {here}. Build it from github.com/Boughzala-ayoub/stm32cubemx-cli and set STM32MX_ENGINE to its path.")
    name, want = FILES[here]
    folder = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share") / "stm32cubemx_mcp" / "bin"
    path = folder / f"{VERSION}-{name}"
    if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == want:
        return str(path)
    url = f"https://github.com/Boughzala-ayoub/stm32cubemx-cli/releases/download/v{VERSION}/{name}"
    try:
        with urllib.request.urlopen(url, timeout=60) as answer:
            data = answer.read()
    except OSError as exc:
        raise RuntimeError(f"stm32mx could not be downloaded from {url}: {exc}") from exc
    if hashlib.sha256(data).hexdigest() != want:
        raise RuntimeError(f"The download of {url} is damaged, so it was thrown away. Try again.")
    folder.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    tmp.chmod(0o755)
    os.replace(tmp, path)
    return str(path)


def in_our_words(x: Any) -> Any:
    if isinstance(x, dict):
        return {k: in_our_words(v) for k, v in x.items()}
    if isinstance(x, list):
        return [in_our_words(v) for v in x]
    if isinstance(x, str) and "stm32mx" in x or isinstance(x, str) and "--words" in x:
        for theirs, ours in WORDS:
            x = re.sub(theirs, ours, x)
    return x


async def call(*args: str, stdin: str = "", seconds: float = 0) -> dict[str, Any]:
    """Run one command of stm32mx and return its answer. `seconds` is the time the command gives itself."""
    exe = await anyio.to_thread.run_sync(program)
    try:
        # it may have to start CubeMX (90 s), and it waits 3 minutes for a CubeMX that hangs
        with anyio.fail_after(seconds + 300):
            done = await anyio.run_process([exe, *args], input=stdin.encode(), check=False, creationflags=0x08000000 if sys.platform == "win32" else 0)
    except TimeoutError as exc:
        raise RuntimeError("stm32mx did not come to an end and was stopped. See session(action=\"status\").") from exc
    except OSError as exc:
        raise RuntimeError(f"{exe} could not be started: {exc}") from exc
    try:
        return in_our_words(json.loads(done.stdout))
    except ValueError:
        raise RuntimeError(f"stm32mx gave no answer: {(done.stderr or done.stdout).decode(errors='replace').strip()[-500:]}") from None
