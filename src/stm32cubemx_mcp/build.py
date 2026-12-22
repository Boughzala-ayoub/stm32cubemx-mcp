"""Compile a generated project and count every error and warning. Nothing is downloaded or installed."""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

_SAID = re.compile(r"(?:^|[:\s])(?:fatal )?(error|warning): (.+)$")
_WHERE = re.compile(r"^((?:[A-Za-z]:)?[^:]+):(\d+):")
_LD = re.compile(r"\bld(?:\.exe)?:\s*(.+[^:\s])$")  # what the linker says itself, without the word "error"
_BARE = re.compile(r"undefined reference to|will not fit in region|region `?\w+'? overflowed|multiple definition of|CMake (?:Error|Warning)")


def findings(output: str, root: str = "") -> list[dict[str, str]]:
    """Every different error and warning in the output of CMake, GCC and the linker."""
    out: dict[tuple[str, str], dict[str, str]] = {}
    linker = ""
    for raw in output.splitlines():
        text = raw.strip()
        if hit := _SAID.search(text):
            kind, what, at = hit[1], hit[2].strip(), _WHERE.match(text)
            file = at[1].replace("\\", "/").removeprefix(root.replace("\\", "/").rstrip("/") + "/") if at else ""
            where = f"{file}:{at[2]}" if at else ""
        elif _BARE.search(text):
            kind, what, where = ("warning" if "CMake Warning" in text else "error"), text[-300:], ""
        else:
            linker = (hit := _LD.search(text)) and hit[1] or linker
            continue
        if linker and re.match(r"ld returned \d+ exit status", what) and not any(kind == "error" for kind, _ in out):
            what = linker  # "ld returned 1" alone does not say what is wrong
        out.setdefault((kind, where + what), {"kind": kind, "where": where, "what": what[:300]})
    return sorted(out.values(), key=lambda f: f["kind"])


def tools() -> dict[str, str]:
    """Where cmake, ninja and the ARM compiler are; '' for one that is not installed."""
    return {name: shutil.which(name) or "" for name in ("cmake", "ninja", "arm-none-eabi-gcc")}


def fit_linker_scripts(folder: Path, version: str) -> list[str]:
    """GCC 10 and older stop at the word READONLY. ST's comment in these files says to remove it there."""
    if not version.split(".")[0].isdigit() or int(version.split(".")[0]) >= 11:
        return []
    changed = []
    for ld in folder.rglob("*.ld"):
        text = ld.read_bytes()
        fixed = re.sub(rb"(?m)^(\s*\.\w[\w.]*\s*)\(READONLY\)(\s*:)", rb"\1\2", text)
        if fixed != text:
            ld.write_bytes(fixed)
            changed.append(f"{ld.relative_to(folder).as_posix()}: (READONLY) removed, because GCC {version} does not know it")
    return changed


def compile_project(folder: Path, seconds: float = 240.0) -> dict[str, Any]:
    """Build everything from zero with the project's own CMake files. ``ok`` only without a single finding."""
    folder = folder.resolve()
    missing = [n for n, path in tools().items() if not path]
    if missing:
        raise ValueError(f"Not compiled: {', '.join(missing)} not found on this computer. Ask the user before installing anything.")
    if not (folder / "CMakeLists.txt").is_file():
        raise ValueError(f"Not compiled: {folder} has no CMakeLists.txt. Generate with the plan line: toolchain CMake.")
    preset = (folder / "CMakePresets.json").is_file()
    where = folder / "build" / "Debug"
    steps = (
        ["cmake", "--preset", "Debug", "--fresh"] if preset else ["cmake", "--fresh", "-S", ".", "-B", str(where), "-G", "Ninja", "-DCMAKE_BUILD_TYPE=Debug"],
        ["cmake", "--build", str(where), "--clean-first"],
    )
    ran = dict(cwd=folder, capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    fixed = fit_linker_scripts(folder, subprocess.run(["arm-none-eabi-gcc", "-dumpfullversion"], timeout=30, **ran).stdout.strip())
    log, started = "", time.time()
    for cmd in steps:
        try:
            run = subprocess.run(cmd, timeout=seconds, **ran)
        except subprocess.TimeoutExpired as exc:
            raise ValueError(f"The compiler did not finish within {seconds:.0f} s.") from exc
        log += run.stdout + run.stderr
        if run.returncode:
            break
    found = findings(log, str(folder))
    if run.returncode and not any(f["kind"] == "error" for f in found):
        found.insert(0, {"kind": "error", "where": "", "what": log.strip()[-300:] or f"{cmd[0]} stopped with code {run.returncode}"})
    elfs = [p.relative_to(folder).as_posix() for p in folder.rglob("*.elf") if p.stat().st_mtime > started - 2]  # TrustZone makes two, in folders of their own
    if not found and not elfs:
        found.append({"kind": "error", "where": "", "what": "The build ended without an .elf file."})
    return {
        "ok": not found, "errors": sum(f["kind"] == "error" for f in found), "warnings": sum(f["kind"] == "warning" for f in found),
        "found": found, "fixed": fixed, "elf": elfs, "memory": [" ".join(m.split()) for m in re.findall(r"^\s*\w+:\s+[1-9]\d* \w+\s+\d+ \w+\s+[\d.]+%$", log, re.M)],
    }
