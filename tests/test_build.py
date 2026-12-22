"""The compiler's answer is read completely: nothing it complains about may be missed."""

from __future__ import annotations

import os
import shutil

import pytest

from stm32cubemx_mcp.build import compile_project, findings, fit_linker_scripts

OUTPUT = """[3/40] Building C object CMakeFiles/x.dir/Core/Src/main.c.obj
C:/p/x/Core/Src/main.c: In function 'main':
C:/p/x/Core/Src/main.c:91:7: warning: unused variable 'a' [-Wunused-variable]
C:/p/x/Core/Src/main.c:91:7: warning: unused variable 'a' [-Wunused-variable]
C:/p/x/Core/Src/main.c:12:10: fatal error: nope.h: No such file or directory
c:/gcc/bin/ld.exe: warning: x.elf has a LOAD segment with RWX permissions
c:/gcc/bin/ld.exe: x.elf section `.text' will not fit in region `FLASH'
main.c:(.text+0x4): undefined reference to `foo'
/tmp/closer.c:(.text+0xc): warning: _close is not implemented and will always fail
CMake Warning at CMakeLists.txt:3 (message):
   text  data -Wall -Werror=return-type
[40/40] Linking C executable x.elf
"""


def test_every_kind_of_complaint_is_found_once() -> None:
    got = findings(OUTPUT, "C:/p/x")
    assert [(f["kind"], f["where"]) for f in got if f["where"]] == [("error", "Core/Src/main.c:12"), ("warning", "Core/Src/main.c:91")]
    said = " | ".join(f"{f['kind']} {f['what']}" for f in got)
    for part in ("error nope.h", "will not fit", "undefined reference", "RWX", "warning _close is not implemented", "CMake Warning"):
        assert part in said, part
    assert len(got) == 7 and findings("[1/2] Building C object a.c.obj\n[2/2] Linking C executable a.elf\n") == []


def test_no_result_is_never_a_good_result(tmp_path) -> None:
    if not all(shutil.which(t) for t in ("cmake", "ninja", "arm-none-eabi-gcc")):
        with pytest.raises(ValueError, match="not found on this computer"):
            compile_project(tmp_path)
        return
    with pytest.raises(ValueError, match="no CMakeLists.txt"):
        compile_project(tmp_path)
    (tmp_path / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.20)\nproject(x NONE)\nmessage(FATAL_ERROR \"stop\")\n", encoding="utf-8")
    got = compile_project(tmp_path)
    assert not got["ok"] and got["errors"] >= 1 and got["elf"] == []


def test_the_linker_says_what_is_wrong() -> None:
    got = findings("c:/gcc/bin/ld.exe:C:/p/x/F.ld:91: non constant or forward reference address expression for section .ARM.extab\ncollect2.exe: error: ld returned 1 exit status\n")
    assert len(got) == 1 and "F.ld:91: non constant" in got[0]["what"]


def test_linker_script_is_made_to_fit_an_old_gcc_only(tmp_path) -> None:
    """CubeMX 6.18 writes READONLY, which GCC 10 does not know; ST's comment on the line says to remove it."""
    ld = tmp_path / "Secure" / "F.ld"
    ld.parent.mkdir()
    text = b"  .ARM.extab (READONLY) : /* The READONLY keyword is only supported in GCC11 and later */\r\n  .bss (NOLOAD) :\r\n"
    ld.write_bytes(text)
    assert fit_linker_scripts(tmp_path, "13.3.1") == [] and ld.read_bytes() == text
    assert len(fit_linker_scripts(tmp_path, "10.3.1")) == 1
    assert ld.read_bytes() == text.replace(b" (READONLY)", b" ", 1)
    assert fit_linker_scripts(tmp_path, "10.3.1") == []


def test_a_build_that_makes_nothing_is_an_error(tmp_path) -> None:
    if not all(shutil.which(t) for t in ("cmake", "ninja", "arm-none-eabi-gcc")):
        pytest.skip("no compiler on this computer")
    (tmp_path / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.20)\nproject(x NONE)\n", encoding="utf-8")
    (tmp_path / "old.elf").write_bytes(b"")
    os.utime(tmp_path / "old.elf", (1, 1))  # from an earlier build
    got = compile_project(tmp_path)
    assert not got["ok"] and got["elf"] == [] and "without an .elf" in got["found"][0]["what"]
