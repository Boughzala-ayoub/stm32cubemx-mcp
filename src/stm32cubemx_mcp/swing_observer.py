"""Ultra-fast, strictly read-only Swing Observer builder and localhost HTTP client.

Builds ``cubemx-swing-observer.jar`` on demand using STM32CubeMX's own bundled OpenJDK 21
``javac.exe`` (zero external dependencies, cached by source SHA-256), loads it via
``-javaagent`` on launch (or live via ``jdk.attach`` for already-running instances), and
reads full Swing UI snapshots, JTable cell geometry, JComboBox items, and EDT-idle barriers
over persistent localhost HTTP/1.1 keep-alive in ~5-25 ms.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import secrets
import socket
import subprocess
import threading
import time
import urllib.parse
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from .models import ComboSnapshot, Rect, TableSnapshot, UIElement

logger = logging.getLogger("stm32cubemx_mcp.swing_observer")

_JAVA_DIR = Path(__file__).resolve().parent / "java"
_OBSERVER_JAVA = _JAVA_DIR / "CubeMXSwingObserver.java"
_ATTACH_JAVA = _JAVA_DIR / "AttachHelper.java"


def _observer_cache_root() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or str(Path.home())
    root = Path(base) / "stm32cubemx_mcp" / "swing_observer"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _source_digest() -> str:
    h = hashlib.sha256()
    for path in (_OBSERVER_JAVA, _ATTACH_JAVA):
        if path.is_file():
            h.update(path.name.encode("utf-8"))
            h.update(path.read_bytes())
    return h.hexdigest()[:16]


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def ensure_observer_artifacts(jre_dir: str) -> tuple[Path, Path] | None:
    """Compile and cache ``cubemx-swing-observer.jar`` + ``AttachHelper.class`` using bundled JDK 21.

    Returns ``(jar_path, classes_dir)`` or ``None`` if ``javac.exe`` or source files are missing.
    """
    if not jre_dir or not _OBSERVER_JAVA.is_file():
        return None
    jre_path = Path(jre_dir)
    javac = jre_path / "bin" / "javac.exe"
    if not javac.is_file():
        javac = jre_path / "bin" / "javac"
    if not javac.is_file():
        logger.debug("Bundled javac not found in %s; Swing observer disabled.", jre_dir)
        return None

    digest = _source_digest()
    build_dir = _observer_cache_root() / f"build_{digest}"
    classes_dir = build_dir / "classes"
    jar_path = build_dir / "cubemx-swing-observer.jar"

    if jar_path.is_file() and (classes_dir / "AttachHelper.class").is_file():
        return jar_path, classes_dir

    classes_dir.mkdir(parents=True, exist_ok=True)
    sources = [str(_OBSERVER_JAVA)]
    if _ATTACH_JAVA.is_file():
        sources.append(str(_ATTACH_JAVA))

    cmd = [
        str(javac),
        "--release",
        "21",
        "-encoding",
        "UTF-8",
        "-d",
        str(classes_dir),
        *sources,
    ]
    t0 = time.perf_counter()
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=25.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Failed to invoke javac for Swing observer: %s", exc)
        return None

    if res.returncode != 0:
        logger.warning(
            "javac failed building Swing observer (rc=%d): %s",
            res.returncode,
            (res.stderr or res.stdout)[:800],
        )
        return None

    # Package cubemx-swing-observer.jar with Premain-Class and Agent-Class manifest entries.
    manifest = (
        "Manifest-Version: 1.0\r\n"
        "Premain-Class: CubeMXSwingObserver\r\n"
        "Agent-Class: CubeMXSwingObserver\r\n"
        "Can-Redefine-Classes: false\r\n"
        "Can-Retransform-Classes: false\r\n"
        "\r\n"
    )
    tmp_jar = build_dir / f"cubemx-swing-observer.{os.getpid()}.tmp.jar"
    try:
        with zipfile.ZipFile(tmp_jar, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("META-INF/MANIFEST.MF", manifest.encode("utf-8"))
            for cls_file in classes_dir.rglob("*.class"):
                rel = cls_file.relative_to(classes_dir).as_posix()
                if rel.startswith("CubeMXSwingObserver"):
                    zf.write(cls_file, arcname=rel)
        tmp_jar.replace(jar_path)
    except OSError as exc:
        logger.warning("Failed packaging Swing observer jar: %s", exc)
        try:
            tmp_jar.unlink(missing_ok=True)
        except OSError:
            pass
        return None

    logger.info(
        "Built cached Swing observer jar %s in %.0f ms",
        jar_path,
        (time.perf_counter() - t0) * 1000.0,
    )
    return jar_path, classes_dir


@dataclass
class SwingSnapshotResult:
    """Structured result returned by ``SwingObserverClient.snapshot()``."""

    elements: list[UIElement] = field(default_factory=list)
    tables: list[TableSnapshot] = field(default_factory=list)
    windows: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False
    truncation_reason: str = ""
    edt_ms: float = 0.0
    total_ms: float = 0.0


class SwingObserverClient:
    """Thread-safe persistent localhost HTTP/1.1 client for ``CubeMXSwingObserver``."""

    def __init__(self, jre_dir: str = "") -> None:
        self._jre_dir: str = jre_dir
        self._lock = threading.RLock()
        self._port: int = 0
        self._token: str = ""
        self._pid: int = 0
        self._conn: http.client.HTTPConnection | None = None
        self._last_error: str = ""
        self._jar_path: Path | None = None
        self._classes_dir: Path | None = None

    def set_jre_dir(self, jre_dir: str) -> None:
        if jre_dir:
            self._jre_dir = jre_dir

    @property
    def is_connected(self) -> bool:
        return self._port > 0 and self._pid > 0

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def port(self) -> int:
        return self._port

    @property
    def last_error(self) -> str:
        return self._last_error

    def _info_file_for_pid(self, pid: int) -> Path:
        return _observer_cache_root() / f"observer_pid_{pid}.json"

    def prepare_launch_agent(self) -> tuple[str, int, str, Path] | None:
        """Build/locate observer jar and return ``(javaagent_flag, port, token, info_file)``."""
        with self._lock:
            built = ensure_observer_artifacts(self._jre_dir)
            if built is None:
                return None
            self._jar_path, self._classes_dir = built
            port = _pick_free_loopback_port()
            token = secrets.token_hex(16)
            info_file = _observer_cache_root() / f"observer_launch_{port}.json"
            try:
                info_file.unlink(missing_ok=True)
            except OSError:
                pass
            enc_info = urllib.parse.quote(str(info_file), safe="")
            flag = f"-javaagent:{self._jar_path}=port={port},token={token},info={enc_info}"
            return flag, port, token, info_file

    def register_launched(self, pid: int, port: int, token: str, info_file: Path | None = None) -> bool:
        """Bind client to a freshly launched CubeMX JVM and persist PID discovery file."""
        with self._lock:
            self._close_conn_locked()
            self._pid = pid
            self._port = port
            self._token = token
            # Poll briefly for observer HTTP server thread to bind inside JVM
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if self.ping():
                    self._persist_pid_info(pid, port, token)
                    if info_file is not None:
                        try:
                            info_file.unlink(missing_ok=True)
                        except OSError:
                            pass
                    return True
                time.sleep(0.08)
            return False

    def _persist_pid_info(self, pid: int, port: int, token: str) -> None:
        if pid <= 0 or port <= 0:
            return
        try:
            self._info_file_for_pid(pid).write_text(
                json.dumps({"pid": pid, "port": port, "token": token}),
                encoding="utf-8",
            )
        except OSError:
            pass

    def ensure_connected(self, pid: int, *, allow_dynamic_attach: bool = True) -> bool:
        """Ensure observer connection to ``pid`` (reuses persisted info or dynamically attaches)."""
        if pid <= 0:
            return False
        with self._lock:
            if self._pid == pid and self._port > 0 and self.ping():
                return True

            # 1. Try persisted per-PID observer info file (instant reconnect across server restarts!)
            pid_file = self._info_file_for_pid(pid)
            if pid_file.is_file():
                try:
                    raw = json.loads(pid_file.read_text(encoding="utf-8"))
                    p = int(raw.get("port", 0))
                    t = str(raw.get("token", ""))
                    if p > 0:
                        self._close_conn_locked()
                        self._pid = pid
                        self._port = p
                        self._token = t
                        if self.ping():
                            return True
                except Exception:
                    pass

            # 2. Try any launch info file matching this PID
            for cand in _observer_cache_root().glob("observer_launch_*.json"):
                try:
                    raw = json.loads(cand.read_text(encoding="utf-8"))
                    if int(raw.get("pid", 0)) == pid:
                        p = int(raw.get("port", 0))
                        t = str(raw.get("token", ""))
                        if p > 0:
                            self._close_conn_locked()
                            self._pid = pid
                            self._port = p
                            self._token = t
                            if self.ping():
                                self._persist_pid_info(pid, p, t)
                                cand.unlink(missing_ok=True)
                                return True
                except Exception:
                    continue

            if not allow_dynamic_attach:
                self._reset_locked()
                return False

            # 3. Dynamic attach into an already-running STM32CubeMX JVM using bundled jdk.attach!
            return self._dynamic_attach_locked(pid)

    def _dynamic_attach_locked(self, pid: int) -> bool:
        built = ensure_observer_artifacts(self._jre_dir)
        if built is None:
            self._reset_locked()
            return False
        jar_path, classes_dir = built
        java_exe = Path(self._jre_dir) / "bin" / "java.exe"
        if not java_exe.is_file():
            java_exe = Path(self._jre_dir) / "bin" / "java"
        if not java_exe.is_file():
            self._reset_locked()
            return False

        port = _pick_free_loopback_port()
        token = secrets.token_hex(16)
        info_file = self._info_file_for_pid(pid)
        try:
            info_file.unlink(missing_ok=True)
        except OSError:
            pass
        enc_info = urllib.parse.quote(str(info_file), safe="")
        agent_args = f"port={port},token={token},info={enc_info}"
        cmd = [
            str(java_exe),
            "--add-modules",
            "jdk.attach",
            "-cp",
            str(classes_dir),
            "AttachHelper",
            str(pid),
            str(jar_path),
            agent_args,
        ]
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=8.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode != 0:
                self._last_error = (res.stderr or res.stdout).strip()[:300]
                logger.debug("Dynamic Swing observer attach failed for PID %s: %s", pid, self._last_error)
                self._reset_locked()
                return False
        except (OSError, subprocess.SubprocessError) as exc:
            self._last_error = str(exc)
            self._reset_locked()
            return False

        # Wait briefly for agentmain HTTP server to bind & write info_file
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if info_file.is_file():
                try:
                    raw = json.loads(info_file.read_text(encoding="utf-8"))
                    p = int(raw.get("port", port))
                    t = str(raw.get("token", token))
                    self._close_conn_locked()
                    self._pid = pid
                    self._port = p
                    self._token = t
                    if self.ping():
                        return True
                except Exception:
                    pass
            time.sleep(0.05)

        self._reset_locked()
        return False

    def _close_conn_locked(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _reset_locked(self) -> None:
        self._close_conn_locked()
        self._port = 0
        self._token = ""
        self._pid = 0

    def close(self) -> None:
        with self._lock:
            self._close_conn_locked()

    def _get_json(self, path: str, *, timeout: float = 3.5) -> dict[str, Any] | None:
        with self._lock:
            if self._port <= 0:
                return None
            headers = {"Connection": "keep-alive"}
            if self._token:
                headers["X-Observer-Token"] = self._token

            for attempt in range(2):
                try:
                    if self._conn is None:
                        self._conn = http.client.HTTPConnection("127.0.0.1", self._port, timeout=timeout)
                    else:
                        self._conn.timeout = timeout
                    self._conn.request("GET", path, headers=headers)
                    resp = self._conn.getresponse()
                    raw_body = resp.read()
                    if resp.status != 200:
                        self._last_error = f"HTTP {resp.status}: {raw_body[:200]!r}"
                        return None
                    return cast(dict[str, Any], json.loads(raw_body.decode("utf-8")))
                except Exception as exc:
                    self._last_error = str(exc)
                    self._close_conn_locked()
                    if attempt == 0:
                        continue
                    return None
        return None

    def ping(self) -> bool:
        data = self._get_json("/ping", timeout=0.6)
        return bool(data and data.get("ok"))

    def wait_edt_idle(self, *, timeout: float = 2.0) -> float:
        """Wait until Swing's EDT finishes pending events; returns wait time in ms (or -1)."""
        data = self._get_json("/edt-idle", timeout=timeout)
        if not data or not data.get("ok"):
            return -1.0
        try:
            return float(data.get("edt_wait_ms", 0.0))
        except (TypeError, ValueError):
            return 0.0

    def snapshot(
        self,
        *,
        hwnd: int,
        ref_window_rect: Rect,
        window_title: str = "",
        scope_rect: Rect | None = None,
        include_tables: bool = True,
        interactive_only: bool = False,
        max_elements: int = 800,
        max_table_rows: int = 80,
    ) -> SwingSnapshotResult | None:
        """Capture a full or scoped Swing snapshot in ~5-25 ms."""
        params: dict[str, str] = {
            "include_tables": "1" if include_tables else "0",
            "interactive_only": "1" if interactive_only else "0",
            "max_elements": str(max(50, max_elements)),
            "max_table_rows": str(max(10, max_table_rows)),
        }
        if window_title:
            params["window_title"] = window_title
        if scope_rect is not None and scope_rect.is_valid:
            params["scope_x"] = str(scope_rect.x)
            params["scope_y"] = str(scope_rect.y)
            params["scope_w"] = str(scope_rect.width)
            params["scope_h"] = str(scope_rect.height)

        qs = urllib.parse.urlencode(params)
        data = self._get_json(f"/snapshot?{qs}", timeout=4.0)
        if not data or not data.get("ok"):
            return None

        elements: list[UIElement] = []
        raw_elements = data.get("elements") or []
        for idx, item in enumerate(raw_elements, start=1):
            r_obj = item.get("rect") or {}
            s_rect = Rect(
                int(r_obj.get("x", 0)),
                int(r_obj.get("y", 0)),
                int(r_obj.get("width", 0)),
                int(r_obj.get("height", 0)),
            )
            if not s_rect.is_valid:
                continue
            w_rect = s_rect.relative_to(ref_window_rect) if ref_window_rect.is_valid else s_rect
            norm = s_rect.to_normalized(ref_window_rect) if ref_window_rect.is_valid else [0, 0, 0, 0]
            checked_raw = str(item.get("checked_state", "unknown"))
            checked: Literal["true", "false", "unknown"] = (
                checked_raw if checked_raw in ("true", "false", "unknown") else "unknown"  # type: ignore[assignment]
            )
            elements.append(
                UIElement(
                    ref=f"e{idx}",
                    source="swing",
                    role=str(item.get("role", "")),
                    name=str(item.get("name", "")),
                    description=str(item.get("desc", "")),
                    value=str(item.get("value", "")),
                    states=[str(s) for s in (item.get("states") or [])],
                    actions=["click"],
                    screen_rect=s_rect,
                    window_rect=w_rect,
                    norm_rect=norm,
                    depth=0,
                    hwnd=hwnd,
                    jab_path=[],
                    row_index=int(item.get("row", -1)),
                    col_index=int(item.get("col", -1)),
                    col_header=str(item.get("col_header", "")),
                    row_label=str(item.get("row_label", "")),
                    rect_derived=bool(item.get("rect_derived", False)),
                    checked_state=checked,
                    combo_items=[str(x) for x in (item.get("items") or [])],
                    selected_index=int(item.get("selected_index", -1)),
                )
            )

        elements.sort(key=lambda e: (e.window_rect.y // 10, e.window_rect.x))
        for idx, el in enumerate(elements, start=1):
            el.ref = f"e{idx}"

        tables: list[TableSnapshot] = []
        for t_raw in data.get("tables") or []:
            tables.append(self._parse_table_json(t_raw, hwnd, ref_window_rect))

        return SwingSnapshotResult(
            elements=elements,
            tables=tables,
            windows=list(data.get("windows") or []),
            truncated=bool(data.get("truncated", False)),
            truncation_reason=str(data.get("truncation_reason", "")),
            edt_ms=float(data.get("edt_ms", 0.0)),
            total_ms=float(data.get("total_ms", 0.0)),
        )

    def read_table_at(
        self,
        *,
        hwnd: int,
        screen_x: int,
        screen_y: int,
        ref_window_rect: Rect,
        max_rows: int = 80,
    ) -> TableSnapshot | None:
        qs = urllib.parse.urlencode(
            {"x": str(int(screen_x)), "y": str(int(screen_y)), "max_rows": str(max(1, max_rows))}
        )
        data = self._get_json(f"/table-at?{qs}", timeout=3.0)
        if not data or not data.get("ok") or not data.get("found") or not data.get("table"):
            return None
        return self._parse_table_json(data["table"], hwnd, ref_window_rect)

    def get_focused(self) -> dict[str, Any] | None:
        data = self._get_json("/focused", timeout=1.0)
        if not data or not data.get("ok"):
            return None
        return cast(dict[str, Any] | None, data.get("focused"))

    @staticmethod
    def _parse_table_json(t_raw: dict[str, Any], hwnd: int, ref_window_rect: Rect) -> TableSnapshot:
        tr = t_raw.get("table_rect") or {}
        table_rect = Rect(
            int(tr.get("x", 0)),
            int(tr.get("y", 0)),
            int(tr.get("width", 0)),
            int(tr.get("height", 0)),
        )
        rows: list[list[dict[str, Any]]] = []
        for raw_row in t_raw.get("rows") or []:
            out_row: list[dict[str, Any]] = []
            for cell in raw_row:
                sr = cell.get("screen_rect") or {}
                c_rect = Rect(
                    int(sr.get("x", 0)),
                    int(sr.get("y", 0)),
                    int(sr.get("width", 0)),
                    int(sr.get("height", 0)),
                )
                norm = c_rect.to_normalized(ref_window_rect) if (ref_window_rect.is_valid and c_rect.is_valid) else [0, 0, 0, 0]
                out_row.append(
                    {
                        "row": int(cell.get("row", -1)),
                        "col": int(cell.get("col", -1)),
                        "col_header": str(cell.get("col_header", "")),
                        "row_label": str(cell.get("row_label", "")),
                        "role": str(cell.get("role", "table cell")),
                        "name": str(cell.get("name", "")),
                        "value": str(cell.get("value", "")),
                        "text": str(cell.get("text", "")),
                        "checked_state": str(cell.get("checked_state", "unknown")),
                        "enabled": bool(cell.get("enabled", True)),
                        "selected": bool(cell.get("selected", False)),
                        "editable": bool(cell.get("editable", False)),
                        "screen_rect": c_rect.to_dict(),
                        "screen_x": int(cell.get("screen_x", c_rect.center_x)),
                        "screen_y": int(cell.get("screen_y", c_rect.center_y)),
                        "norm_bbox": norm,
                    }
                )
            rows.append(out_row)

        return TableSnapshot(
            hwnd=hwnd,
            jab_path=[],
            table_rect=table_rect,
            row_count=int(t_raw.get("row_count", len(rows))),
            col_count=int(t_raw.get("col_count", 0)),
            headers=[str(h) for h in (t_raw.get("headers") or [])],
            rows=rows,
            truncated=bool(t_raw.get("truncated", False)),
            truncation_reason=str(t_raw.get("truncation_reason", "")),
        )
