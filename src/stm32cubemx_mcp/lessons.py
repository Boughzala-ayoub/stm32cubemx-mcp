"""What practice on the real CubeMX taught, shown at the moment it matters.

``lessons.json`` ships with the package. A later session can add its own (plan line ``lesson``); those go
to the user's data folder, and only after the server has checked them itself: the trap must have happened
in this session and the proof must be in the saved ``.ioc``.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

_SHIPPED = Path(__file__).with_name("lessons.json")
_FIELDS = ("when", "trap", "fix")


def learned_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "stm32cubemx_mcp" / "lessons.json"


@lru_cache(maxsize=4)
def _read(path: Path, _stamp: int) -> tuple[dict[str, str], ...]:
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        return tuple(r for r in rows if all(str(r.get(f, "")).strip() for f in _FIELDS) and re.compile(r["when"]))
    except (OSError, ValueError, TypeError, AttributeError, re.error):
        return ()  # a damaged file must not stop the server


def load() -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for path in (_SHIPPED, learned_path()):
        if path.is_file():
            out += _read(path, path.stat().st_mtime_ns)
    return out


def match(text: str, chip: str = "", limit: int = 3) -> list[dict[str, str]]:
    """Lessons whose situation is in ``text``; those of another chip family are left out."""
    hits = [
        r for r in load()
        if re.search(r["when"], text, re.I) and (not chip or not r.get("family") or re.search(r["family"], chip, re.I))
    ]
    return hits[:limit]


def brief(row: dict[str, str]) -> str:
    return f"{row['trap']} -> {row['fix']} (seen on {row.get('family') or 'any chip'}, CubeMX {row.get('cubemx', '?')})"


def as_text() -> str:
    return "\n".join(f"- {brief(r)}" for r in load())


def learn(new: dict[str, str], failures: list[str], props: dict[str, str]) -> dict[str, str]:
    """Save a lesson, or raise ValueError when the server cannot confirm it."""
    row = {f: str(new.get(f, "")).strip() for f in _FIELDS}
    missing = [f for f in (*_FIELDS, "proof") if not str(new.get(f, "")).strip()]
    if missing:
        raise ValueError(f"A lesson needs when, trap, fix and proof; missing: {', '.join(missing)}.")
    if any(len(v) > 400 for v in row.values()):
        raise ValueError("Keep each part of a lesson under 400 characters.")
    try:
        seen = [f for f in failures if re.search(row["when"], f, re.I)]
    except re.error as exc:
        raise ValueError(f"'when' is not a valid search pattern: {exc}") from exc
    if not seen:
        raise ValueError(f"Not saved: nothing that failed in this session matches when={row['when']!r}.")
    key, _, want = new["proof"].partition("=")
    if not want.strip() or props.get(key.strip()) != want.strip():
        raise ValueError(f"Not saved: the saved .ioc has {key.strip()}={props.get(key.strip())!r}, not {want.strip()!r}.")
    if any(r["when"] == row["when"] and r["fix"] == row["fix"] for r in load()):
        raise ValueError("This lesson is already known.")
    row |= {
        "family": props.get("Mcu.Family", ""), "cubemx": props.get("MxCube.Version", ""),
        "evidence": f"{new['proof'].strip()} in a saved project; the server saw: {seen[-1][:160]}",
        "confirmed": date.today().isoformat(),
    }
    path = learned_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps([*rows, row], ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    return row
