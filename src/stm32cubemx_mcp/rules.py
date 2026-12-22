"""What the tool learns by itself: rules it applies to the next plan, and a log that shows if it helps.

Two kinds of rule, both only from something that failed and then worked in a project that was saved:
``late``   the setting fails in its normal place, also when tried twice, but works after the rest of the plan;
``write``  the name or choice in the plan was unclear and the next line for the same setting was accepted.
A rule that fails is dropped. The program never changes its own code. Both files stay on this computer.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

UNCLEAR_NAME = re.compile(r"fits several rows|has no setting|not one clear section")
UNCLEAR_VALUE = re.compile(r"not one clear choice")
_SHIPPED = Path(__file__).with_name("rules.json")


def folder() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or str(Path.home())) / "stm32cubemx_mcp"


def _flat(text: str) -> str:
    return re.sub(r"[^a-z0-9>.+/-]+", "", str(text).lower())


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z]+|\d+", str(text).lower()))


def _ip(name: str) -> str:
    return re.sub(r"\d+$", "", name.upper())  # what holds for TIM4 holds for TIM3; if not, the rule is dropped


def _id(rule: dict[str, Any]) -> tuple[str, ...]:
    return (rule["do"], rule["family"], rule["ip"], _flat(rule["key"]), _flat(rule.get("value", "")))


def _read(path: Path) -> list[dict[str, Any]]:
    try:
        return [r for r in json.loads(path.read_text(encoding="utf-8")) if r["do"] in ("late", "write") and isinstance(r["family"], str) and r["ip"] and r["key"]]
    except (OSError, ValueError, TypeError, KeyError):
        return []  # a damaged file must not stop the server


def _write(rows: list[dict[str, Any]]) -> None:
    path = folder() / "rules.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(rows[-300:], ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def load() -> list[dict[str, Any]]:
    """Shipped rules, then the learned ones; a learned entry replaces the shipped one it is about."""
    rows = {_id(r): r for path in (_SHIPPED, folder() / "rules.json") for r in _read(path)}
    return [r for r in rows.values() if not r.get("off")]


def say(rule: dict[str, Any]) -> str:
    where = f"{rule['family'] or 'any chip'} {rule['ip']}: "
    if rule["do"] == "late":
        return f"{where}set {rule['key']!r} after the rest of the plan"
    if "value" in rule:
        return f"{where}for {rule['key']!r} write {rule['as_value']!r} instead of {rule['value']!r}"
    return f"{where}write {rule['as_key']!r} instead of {rule['key']!r}"


def apply(steps: list[dict[str, Any]], chip: str) -> list[dict[str, Any]]:
    """The plan with everything learned so far worked in; ``step['learned']`` keeps what was written."""
    known = {(r["do"], r["ip"], _flat(r["key"]), _flat(r.get("value", ""))): r for r in load() if chip.upper().startswith(r["family"])}
    out: list[dict[str, Any]] = []
    for step in steps:
        if step["kind"] != "set" or not known:
            out.append(step)
            continue
        ip, now, late, learned = _ip(step["target"]), [], [], {}
        for key, val in step["opts"]:
            as_key, as_val, rule = key, val, None
            if r := known.get(("write", ip, _flat(key), "")):
                as_key, rule = r["as_key"], r
            if r := known.get(("write", ip, _flat(key), _flat(val))) if val else None:
                as_val, rule = r["as_value"], r
            last = known.get(("late", ip, _flat(key), "")) or known.get(("late", ip, _flat(as_key), ""))
            if rule or last:
                learned[as_key, as_val] = (rule or last, key, val)
            (late if last else now).append((as_key, as_val))
        if now or not late:
            out.append({**step, "opts": now, "learned": learned})
        if late:
            line = f"{step['target']}: " + "; ".join(f"{k}={v}" for k, v in late)
            out.append({**step, "opts": late, "learned": learned, "line": line, "rank": 6.2})  # after dma and the clock: a high baud rate needs the final clock
    return sorted(out, key=lambda s: s["rank"])


def reworded(failed: dict[str, Any], target: str, key: str, val: str) -> dict[str, Any] | None:
    """The rule in 'this failed, then that worked'; {} when it is the same line again, None when unrelated."""
    redo = failed["redo"]
    if redo["kind"] != "set" or redo["target"].upper() != target.upper() or len(redo["opts"]) != 1:
        return None
    old_key, old_val = redo["opts"][0]
    same_key, same_val = _flat(old_key) == _flat(key), _flat(old_val) == _flat(val)
    if same_key and same_val:
        return {}
    part = lambda a, b: bool(_words(a)) and (_words(a) <= _words(b) or _words(b) <= _words(a))  # noqa: E731
    if same_val and UNCLEAR_NAME.search(failed["why"]) and part(old_key, key):
        return {"do": "write", "ip": _ip(target), "key": old_key, "as_key": key}
    if same_key and UNCLEAR_VALUE.search(failed["why"]) and part(old_val, val):
        return {"do": "write", "ip": _ip(target), "key": old_key, "value": old_val, "as_value": val}
    return None


def late(target: str, key: str) -> dict[str, Any]:
    return {"do": "late", "ip": _ip(target), "key": key}


def keep(new: list[dict[str, Any]], props: dict[str, str]) -> list[str]:
    """Store what the finished project proved; says in words what is new."""
    rows, said = _read(folder() / "rules.json"), []
    have = {_id(r): r for r in load()} | {_id(r): r for r in rows}
    for rule in new:
        rule = {**rule, "family": props.get("Mcu.Family", ""), "cubemx": props.get("MxCube.Version", ""), "confirmed": date.today().isoformat()}
        if not rule["family"] or any(len(str(v)) > 160 or "\n" in str(v) for v in rule.values()):
            continue
        old = have.get(_id(rule))
        if old and (old.get("off") or old.get("as_key") == rule.get("as_key") and old.get("as_value") == rule.get("as_value")):
            continue
        if old:
            rule["off"] = "two different corrections were seen, so the wording stays a question"
        else:
            said.append(say(rule))
        rows = [r for r in rows if _id(r) != _id(rule)] + [rule]
        have[_id(rule)] = rule
    if len(new) and rows != _read(folder() / "rules.json"):
        _write(rows)
    return said


def drop(rule: dict[str, Any]) -> None:
    rows = [r for r in _read(folder() / "rules.json") if _id(r) != _id(rule)]
    _write([*rows, {**rule, "off": "it failed when it was used"}])


def log(run: dict[str, Any]) -> None:
    path = folder() / "runs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(run, ensure_ascii=False) + "\n")


def runs() -> list[dict[str, Any]]:
    try:
        lines = (folder() / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-500:]
        return [r for r in (json.loads(x) for x in lines if x.strip()) if isinstance(r, dict) and "failed" in r]
    except (OSError, ValueError):
        return []


def as_text() -> str:
    """The rules, how the last runs went, and what no rule can solve (work for someone who can edit the code)."""
    rows, past = load(), runs()
    out = ["Rules in use:", *([f"- {say(r)}" for r in rows] or ["- none yet"]), "", "Last saved projects (steps that failed at first / all steps):"]
    out += [f"- {r['date']} {r['chip']}: {len(r['failed'])}/{r['steps']}, {r['seconds']} s, {r['calls']} calls" for r in past[-10:]] or ["- none yet"]
    often = Counter(f["step"] for r in past for f in r["failed"] if not f.get("solved"))
    if often:
        out += ["", "Never solved by the tool itself:", *[f"- {n}x {step}" for step, n in often.most_common(10)]]
    return "\n".join(out)


if __name__ == "__main__":
    print(as_text())
