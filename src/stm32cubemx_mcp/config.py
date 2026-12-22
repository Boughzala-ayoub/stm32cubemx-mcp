"""Configuration and automatic STM32CubeMX installation discovery."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import CoordSpace, ImageDetail, ImageFormat, OverlayMode, VisionMode


def _read_registry_cubemx_dirs() -> list[Path]:
    """Query Windows Uninstall registry keys to locate STM32CubeMX."""
    if sys.platform != "win32":
        return []
    found: list[Path] = []
    try:
        import winreg
    except ImportError:
        return found

    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, subkey in roots:
        try:
            with winreg.OpenKey(hive, subkey) as root_key:
                idx = 0
                while True:
                    try:
                        name = winreg.EnumKey(root_key, idx)
                        idx += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(root_key, name) as app_key:
                            display_name, _ = winreg.QueryValueEx(app_key, "DisplayName")
                            if "stm32cubemx" not in str(display_name).lower():
                                continue
                            for value_name in ("InstallLocation", "UninstallString"):
                                try:
                                    raw_val, _ = winreg.QueryValueEx(app_key, value_name)
                                    cleaned = str(raw_val).strip().strip('"')
                                    if not cleaned:
                                        continue
                                    p = Path(cleaned)
                                    if value_name == "UninstallString":
                                        # e.g. C:\Users\user\Documents\mx\Uninstaller\uninstall.bat
                                        if p.parent.name.lower() == "uninstaller":
                                            p = p.parent.parent
                                        else:
                                            p = p.parent
                                    if p.is_dir() and p not in found:
                                        found.append(p)
                                except OSError:
                                    continue
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def discover_cubemx_installation(override_dir: str | None = None) -> dict[str, str]:
    """Auto-discover STM32CubeMX install dir, executable, bundled JRE, and JAB DLL."""
    candidates: list[Path] = []
    if override_dir:
        candidates.append(Path(override_dir))

    env_home = os.environ.get("STM32MX_HOME", "").strip()
    if env_home:
        candidates.append(Path(env_home))

    env_exe = os.environ.get("STM32MX_EXE", "").strip()
    if env_exe:
        p = Path(env_exe)
        candidates.append(p.parent if p.is_file() else p)

    candidates.extend(_read_registry_cubemx_dirs())

    user_home = Path.home()
    candidates.extend(
        [
            Path(r"C:\Program Files\STMicroelectronics\STM32Cube\STM32CubeMX"),
            Path(r"C:\Program Files (x86)\STMicroelectronics\STM32Cube\STM32CubeMX"),
            Path(r"C:\ST\STM32CubeMX"),
            user_home / "Documents" / "mx",
            user_home / "STM32CubeMX",
        ]
    )

    install_dir = ""
    exe_path = ""
    jre_dir = ""
    java_exe = ""
    javaw_exe = ""
    l4j_ini = ""

    for cand in candidates:
        exe = cand / "STM32CubeMX.exe"
        if exe.is_file():
            install_dir = str(cand)
            exe_path = str(exe)
            if (cand / "jre").is_dir():
                jre_dir = str(cand / "jre")
                if (cand / "jre" / "bin" / "java.exe").is_file():
                    java_exe = str(cand / "jre" / "bin" / "java.exe")
                if (cand / "jre" / "bin" / "javaw.exe").is_file():
                    javaw_exe = str(cand / "jre" / "bin" / "javaw.exe")
            if (cand / "STM32CubeMX.l4j.ini").is_file():
                l4j_ini = str(cand / "STM32CubeMX.l4j.ini")
            break

    jab_candidates: list[Path] = []
    env_jab = os.environ.get("STM32MX_JAB_DLL", "").strip()
    if env_jab:
        jab_candidates.append(Path(env_jab))
    if jre_dir:
        jab_candidates.append(Path(jre_dir) / "bin" / "windowsaccessbridge-64.dll")
    jab_candidates.append(Path(r"C:\Windows\System32\WindowsAccessBridge-64.dll"))

    jab_dll = ""
    for jc in jab_candidates:
        if jc.is_file():
            jab_dll = str(jc)
            break

    return {
        "install_dir": install_dir,
        "exe_path": exe_path,
        "jre_dir": jre_dir,
        "java_exe": java_exe,
        "javaw_exe": javaw_exe,
        "l4j_ini": l4j_ini,
        "jab_dll": jab_dll,
    }


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class SessionConfig:
    """Mutable runtime session configuration shared across MCP calls."""

    vision_mode: VisionMode = "on"
    default_coord_space: CoordSpace = "normalized"
    default_overlay: OverlayMode = "som"
    image_detail: ImageDetail = "standard"
    image_format: ImageFormat = "jpeg"
    image_quality: int = 82
    ocr_enabled: bool = True
    jab_enabled: bool = True
    screenshot_dir: str = ""
    installation: dict[str, str] = field(default_factory=discover_cubemx_installation)

    @classmethod
    def from_env(cls) -> SessionConfig:
        vm_raw = os.environ.get("STM32MX_VISION_MODE", "on").strip().lower()
        vision_mode: VisionMode = vm_raw if vm_raw in ("on", "off", "auto") else "on"  # type: ignore[assignment]

        cs_raw = os.environ.get("STM32MX_COORD_SPACE", "normalized").strip().lower()
        coord_space: CoordSpace = (
            cs_raw if cs_raw in ("normalized", "image", "window", "screen") else "normalized"  # type: ignore[assignment]
        )

        ov_raw = os.environ.get("STM32MX_OVERLAY", "som").strip().lower()
        overlay: OverlayMode = (
            ov_raw if ov_raw in ("som", "grid", "som+grid", "none") else "som"  # type: ignore[assignment]
        )

        det_raw = os.environ.get("STM32MX_IMAGE_DETAIL", "standard").strip().lower()
        detail: ImageDetail = det_raw if det_raw in ("standard", "high") else "standard"  # type: ignore[assignment]

        fmt_raw = os.environ.get("STM32MX_IMAGE_FORMAT", "jpeg").strip().lower()
        fmt: ImageFormat = fmt_raw if fmt_raw in ("jpeg", "png") else "jpeg"  # type: ignore[assignment]

        return cls(
            vision_mode=vision_mode,
            default_coord_space=coord_space,
            default_overlay=overlay,
            image_detail=detail,
            image_format=fmt,
            ocr_enabled=_env_bool("STM32MX_OCR_ENABLED", True),
            jab_enabled=_env_bool("STM32MX_JAB_ENABLED", True),
            screenshot_dir=os.environ.get("STM32MX_SCREENSHOT_DIR", "").strip(),
            installation=discover_cubemx_installation(),
        )

    @property
    def max_image_dim(self) -> int:
        return 1536 if self.image_detail == "high" else 1280

    def should_include_image(self, explicit_override: bool | None = None) -> bool:
        if self.vision_mode == "off":
            return False
        if explicit_override is not None:
            return explicit_override
        return self.vision_mode in ("on", "auto")

    def to_dict(self) -> dict[str, Any]:
        return {
            "vision_mode": self.vision_mode,
            "default_coord_space": self.default_coord_space,
            "default_overlay": self.default_overlay,
            "image_detail": self.image_detail,
            "max_image_dim": self.max_image_dim,
            "image_format": self.image_format,
            "image_quality": self.image_quality,
            "ocr_enabled": self.ocr_enabled,
            "jab_enabled": self.jab_enabled,
            "screenshot_dir": self.screenshot_dir,
            "installation": dict(self.installation),
        }
