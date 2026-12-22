"""Opt-in live end-to-end integration test against real STM32CubeMX on Windows (V2 10-tool API).

Skipped by default so normal pytest runs remain fast and non-interactive.
Run explicitly with:
    $env:STM32MX_LIVE_TEST = "1"
    .venv\\Scripts\\pytest.exe -v tests\\test_live_cubemx.py
"""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
from pathlib import Path

import pytest
from mcp.client import Client
from mcp.types import ImageContent, TextContent
from PIL import Image

from stm32cubemx_mcp.config import SessionConfig, discover_cubemx_installation
from stm32cubemx_mcp.controller import CubeMXController
from stm32cubemx_mcp.server import create_server

_LIVE_ENABLED = os.environ.get("STM32MX_LIVE_TEST") == "1"
_REAL_BOARDS_DIR = Path(discover_cubemx_installation()["install_dir"] or "missing") / "db/plugins/boardmanager/boards"


@pytest.mark.skipif(
    not _LIVE_ENABLED,
    reason="Live STM32CubeMX GUI test skipped unless STM32MX_LIVE_TEST=1",
)
async def test_live_cubemx_end_to_end(tmp_path: Path) -> None:
    """Launch real STM32CubeMX with JAB, observe/inspect/navigate/project/decide, test text-only, and close."""
    cfg = SessionConfig.from_env()
    cfg.vision_mode = "on"
    if not cfg.installation.get("exe_path"):
        pytest.skip("STM32CubeMX.exe not discovered on this host")

    # Copy a real board .ioc into tmp_path so we open into Pinout & Configuration safely
    temp_ioc = ""
    if _REAL_BOARDS_DIR.is_dir():
        candidates = sorted(_REAL_BOARDS_DIR.glob("*NUCLEO*.ioc")) or sorted(
            _REAL_BOARDS_DIR.glob("*.ioc")
        )
        if candidates:
            copied = tmp_path / candidates[0].name
            shutil.copy2(candidates[0], copied)
            temp_ioc = str(copied)

    controller = CubeMXController(cfg)
    server = create_server(config=cfg, controller=controller)

    try:
        async with Client(server) as client:
            # 1. Launch STM32CubeMX with Java Access Bridge enabled via V2 session tool
            launch_res = await client.call_tool(
                "session",
                {
                    "action": "launch",
                    "ioc_path": temp_ioc,
                    "timeout_sec": 45.0,
                    "maximize": False,
                    "enable_jab": True,
                },
            )
            assert launch_res.is_error is not True, launch_res.content
            launch_data = json.loads(launch_res.content[0].text)  # type: ignore[union-attr]
            assert launch_data.get("status") in ("applied", "already_set")

            # 2. Wait for UI readiness
            ready_res = await client.call_tool("wait", {"timeout_sec": 25.0})
            assert ready_res.is_error is not True, ready_res.content

            # 3. Vision mode observe -> [TextContent, ImageContent]
            obs_res = await client.call_tool(
                "observe",
                {"scope": "all", "include_image": "true", "overlay": "som", "include_ocr": "auto"},
            )
            assert obs_res.is_error is not True, obs_res.content
            assert len(obs_res.content) == 2
            assert isinstance(obs_res.content[0], TextContent)
            assert isinstance(obs_res.content[1], ImageContent)

            obs_data = json.loads(obs_res.content[0].text)
            assert obs_data["window_count"] >= 1
            assert obs_data["jab_element_count"] + obs_data["ocr_element_count"] > 0
            assert "truncated" in obs_data

            decoded = Image.open(io.BytesIO(base64.b64decode(obs_res.content[1].data)))
            assert decoded.width > 100 and decoded.height > 100

            # 4. Read-only inspect (find + conflicts) and decision gate status
            find_res = await client.call_tool("inspect", {"kind": "find", "query": "File"})
            assert find_res.is_error is not True, find_res.content

            conflicts_res = await client.call_tool("inspect", {"kind": "conflicts"})
            assert conflicts_res.is_error is not True, conflicts_res.content

            decide_res = await client.call_tool("decide", {"action": "status"})
            assert decide_res.is_error is not True, decide_res.content
            decide_data = json.loads(decide_res.content[0].text)  # type: ignore[union-attr]
            assert decide_data["writes_locked"] is False

            # 5. Navigate tabs & inspect .ioc when a project .ioc was loaded into workspace
            if temp_ioc:
                for tab_name in ("clock_config", "project_manager", "pinout_config"):
                    tab_res = await client.call_tool(
                        "navigate",
                        {"destination": tab_name, "scope": "tab", "observe_after": True},
                    )
                    assert tab_res.is_error is not True, f"navigate({tab_name}) failed: {tab_res.content}"

                ioc_res = await client.call_tool(
                    "project",
                    {"action": "read_ioc", "ioc_path": temp_ioc, "section": "summary"},
                )
                assert ioc_res.is_error is not True, ioc_res.content

                audit_res = await client.call_tool(
                    "project",
                    {"action": "audit", "ioc_path": temp_ioc},
                )
                assert audit_res.is_error is not True, audit_res.content

            # 6. Switch to Text-Only mode and confirm ZERO ImageContent blocks
            cfg_res = await client.call_tool(
                "session", {"action": "configure", "vision_mode": "off"}
            )
            assert cfg_res.is_error is not True

            text_obs = await client.call_tool("observe", {"scope": "all", "include_image": "auto"})
            assert text_obs.is_error is not True
            assert len(text_obs.content) == 1
            assert isinstance(text_obs.content[0], TextContent)
            assert not any(isinstance(b, ImageContent) for b in text_obs.content)
            text_obs_data = json.loads(text_obs.content[0].text)
            assert text_obs_data["window_count"] >= 1
    finally:
        # Close STM32CubeMX cleanly so no orphan Java window remains
        try:
            controller.session(action="close_app")
        except Exception:
            pass
        controller.close()
