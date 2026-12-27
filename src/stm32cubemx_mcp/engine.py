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

VERSION = "0.2.3"
# a new version goes in here together with its checksums, never "the latest"
FILES = {
    "win32": ("stm32mx-windows-x64.exe", "5e10e3e0549992b75691327de5110576aff6f9270f3f12793cb8de66f5371d41"),
    "linux x86_64": ("stm32mx-linux-x64", "85402ab91048c9c66a40cd04bd1742bd61664ea555d69b5e7c974d5e97bbdf1c"),
    "darwin arm64": ("stm32mx-macos-arm64", "b9d16a7142d8d71a5f7a853430eb192baac81a7e20c7e1ed05308b02326404ec"),
    "darwin x86_64": ("stm32mx-macos-x64", "b6fa88dbd369c445b9badfa77383dbcdfb7fc04633f8f92786b52fa490f0d6b6"),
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

_VERIFIED: tuple[str, int, int, str] | None = None


def program() -> str:
    """The path of stm32mx. The first call downloads it."""
    global _VERIFIED
    if own := os.environ.get("STM32MX_ENGINE"):
        return own
    here = sys.platform if sys.platform == "win32" else f"{sys.platform} {platform.machine()}"
    if here not in FILES:
        raise RuntimeError(f"There is no stm32mx for {here}. Build it from github.com/Boughzala-ayoub/stm32cubemx-cli and set STM32MX_ENGINE to its path.")
    name, want = FILES[here]
    folder = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share") / "stm32cubemx_mcp" / "bin"
    path = folder / f"{VERSION}-{name}"
    if path.is_file():
        st = path.stat()
        sig = (str(path), st.st_mtime_ns, st.st_size, want)
        if _VERIFIED == sig:
            return str(path)
        if hashlib.sha256(path.read_bytes()).hexdigest() == want:
            _VERIFIED = sig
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
    st = path.stat()
    _VERIFIED = (str(path), st.st_mtime_ns, st.st_size, want)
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
