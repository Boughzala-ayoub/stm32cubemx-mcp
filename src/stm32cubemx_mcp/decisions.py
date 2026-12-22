"""Human-in-the-Loop Decision Gate, persistent approval ledger, and pre-generate hardware audit."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import DecisionOption, DecisionRecord, DecisionRisk, WindowInfo

logger = logging.getLogger("stm32cubemx_mcp.decisions")

_LEDGER_FILENAME = ".stm32cubemx_decisions.json"

_PROGRESS_DIALOG_MARKERS = (
    "please wait",
    "searching solution",
    "generating",
    "loading",
    "load project",
    "opening",
    "progress",
    "initializing",
    "copying",
    "migrating",
    "new project",
)

_COMPLETION_DIALOG_MARKERS = (
    "code generation",
    "successfully generated",
    "the code is successfully generated",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_numeric_value(raw: str) -> str:
    """Normalize display numbers (e.g. '4,294,967,295' or '160.0 MHz') for equality readback."""
    s = (raw or "").strip()
    if not s:
        return ""
    compact = re.sub(r"\s+", " ", s)
    # Strip thousands separators in pure/unit-suffixed numeric values
    num_match = re.match(r"^([+-]?\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?:\s*(MHz|kHz|Hz|Bits/s))?$", compact, re.I)
    if num_match:
        num_part = num_match.group(1).replace(",", "")
        unit_part = (num_match.group(2) or "").lower()
        try:
            fval = float(num_part)
            fmt = f"{fval:.6f}".rstrip("0").rstrip(".")
            return f"{fmt}{(' ' + unit_part) if unit_part else ''}"
        except ValueError:
            pass
    return compact.lower()


def classify_dialog(title: str, texts: list[str], buttons: list[str]) -> str:
    """Classify an open STM32CubeMX modal dialog.

    Returns one of:
    - ``"progress"``: Safe non-interactive progress bar (never requires user decision).
    - ``"completion"``: Safe code-generation completion popup (Open Folder / Open Project / Close).
    - ``"selector"``: Interactive MCU/Board/Example selector window (normal workspace).
    - ``"decision_required"``: Any warning, error, confirmation, download, overwrite,
      TrustZone prompt, Clock Wizard prompt, or unrecognized modal dialog.
    """
    title_low = (title or "").strip().lower()
    joined = " | ".join([title_low, *(t.strip().lower() for t in texts if t.strip())])
    btn_set = {b.strip().lower() for b in buttons if b.strip()}

    if "new project from" in title_low or "mcu/mpu selector" in joined or "board selector" in joined:
        return "selector"

    # Completion dialog has "Open Folder" / "Open Project" / "Close"
    if any(m in joined for m in _COMPLETION_DIALOG_MARKERS) and (
        "open folder" in btn_set or "open project" in btn_set or ("close" in btn_set and "yes" not in btn_set)
    ):
        return "completion"

    # Pure progress bar dialog (only Cancel or no interactive buttons)
    non_cancel_btns = btn_set - {"cancel", ""}
    if not non_cancel_btns and any(m in joined for m in _PROGRESS_DIALOG_MARKERS):
        return "progress"
    # Transient untitled splash/loading dialogs with zero text and zero buttons
    if not title_low and not texts and not btn_set:
        return "progress"

    return "decision_required"


#: Practice mode never answers these: they touch the PC, the ST account or other files, not the
#: throwaway project.
_ALWAYS_ASK = re.compile(
    r"firmware|package|download|install|licen[cs]e|sign.?in|log.?in|password|account|update|upgrade|migrat|overwrite|delete|replace",
    re.I,
)
#: Ordinary dialogs of a throwaway project: pattern in "title | text" -> button
_PRACTICE_ANSWERS = (
    (r"has been modified would you like to save", "Yes"),
    (r"memory protection unit", "No"),  # nothing the job did not ask for
    (r"automatic clock issues solver", "No"),  # it silently moves dividers and sources
    (r"clock wizard|no solution found", "Cancel"),
    (r"preemption priorities have been set to 5 according to freertos", "OK"),  # only tells; OK is its one button
)
AI_PRACTICE = "ai_practice"


def must_ask_user(text: str) -> bool:
    return bool(_ALWAYS_ASK.search(text))


def in_practice_folder(ioc_path: str) -> bool:
    """True only for ``.../practice/.../x.ioc``."""
    return bool(ioc_path) and "practice" in [p.lower() for p in Path(ioc_path).resolve().parts[:-1]]


class DecisionGate:
    """Mandatory write-locking Human-in-the-Loop gate shared across every input path.

    Rules:
    - While a decision is pending, EVERY mutating action is blocked and returns the
      exact pending decision payload. Read-only observations remain available.
    - Decisions are bound to semantic keys (subject + transition), NOT volatile UI
      revision numbers, so benign repaints never invalidate a real user answer.
    - Approved decisions persist in ``.stm32cubemx_decisions.json`` beside the active
      ``.ioc`` file so the user is never asked the same hardware question twice.
    - Every decision records its provenance (``direct_click``, ``elicited``,
      ``relayed``, ``pre_stated``, or ``cancelled``).
    """

    def __init__(self) -> None:
        self._counter: int = 0
        self._pending: DecisionRecord | None = None
        self._history: list[DecisionRecord] = []
        self._approved_bindings: dict[str, DecisionRecord] = {}
        self._ledger_path: Path | None = None
        #: Off by default. When on, ordinary dialogs of a project inside a ``practice`` folder may
        #: be answered by the AI; those records say ``ai_practice``, never the user.
        self.practice: bool = False

    def practice_answer(self, title: str, text: str, buttons: list[str], ioc_path: str) -> str:
        """Button the AI may press by itself, or '' when the user has to be asked."""
        whole = f"{title} | {text}"
        if not (self.practice and in_practice_folder(ioc_path)) or must_ask_user(whole):
            return ""
        for pattern, answer in _PRACTICE_ANSWERS:
            if re.search(pattern, whole, re.I):
                return next((b for a in answer.split("|") for b in buttons if b.strip().lower() == a.lower()), "")
        return ""

    def record_practice(self, subject: str, chosen: str) -> DecisionRecord:
        """Note a choice the AI made alone, in the ledger beside the practice project."""
        self._counter += 1
        now = _utc_now()
        rec = DecisionRecord(
            decision_id=f"d{self._counter}", kind="practice_choice", risk="modal", subject=subject, question="",
            evidence="", binding_key=f"practice::{subject}", status="resolved", chosen=chosen, source=AI_PRACTICE,
            user_words="", created_at=now, resolved_at=now,
        )
        self._history.append(rec)
        self._approved_bindings[rec.binding_key] = rec
        if self._ledger_path is not None and in_practice_folder(str(self._ledger_path)):
            self._save_ledger()
        return rec

    @property
    def pending(self) -> DecisionRecord | None:
        return self._pending

    @property
    def is_locked(self) -> bool:
        return self._pending is not None and self._pending.status == "pending"

    def set_project_ioc(self, ioc_path: str) -> None:
        """Bind persistent decision ledger beside ``ioc_path`` and load prior decisions."""
        cleaned = (ioc_path or "").strip()
        if not cleaned:
            return
        try:
            target = Path(cleaned).resolve().parent / _LEDGER_FILENAME
        except OSError:
            return
        if self._ledger_path == target:
            return
        self._ledger_path = target
        self._load_ledger()

    def _load_ledger(self) -> None:
        if self._ledger_path is None or not self._ledger_path.is_file():
            return
        try:
            raw = json.loads(self._ledger_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        entries = raw.get("decisions", []) if isinstance(raw, dict) else []
        for item in entries:
            if not isinstance(item, dict):
                continue
            bkey = str(item.get("binding_key", "")).strip()
            if not bkey or item.get("status") != "resolved":
                continue
            rec = DecisionRecord(
                decision_id=str(item.get("decision_id", "")),
                kind=str(item.get("kind", "hardware_audit")),
                risk=item.get("risk", "hardware"),  # type: ignore[arg-type]
                subject=str(item.get("subject", "")),
                question="",
                evidence="",
                binding_key=bkey,
                status="resolved",
                chosen=str(item.get("chosen", "")),
                source=str(item.get("source", "pre_stated")),
                user_words=str(item.get("user_words", "")),
                created_at=str(item.get("created_at", "")),
                resolved_at=str(item.get("resolved_at", "")),
            )
            self._approved_bindings[bkey] = rec

    def _save_ledger(self) -> None:
        if self._ledger_path is None:
            return
        try:
            self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "updated_at": _utc_now(),
                "decisions": [rec.to_audit_dict() for rec in self._approved_bindings.values()],
            }
            self._ledger_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError as exc:
            logger.debug("Could not persist decision ledger %s: %s", self._ledger_path, exc)

    def has_approved(self, binding_key: str) -> DecisionRecord | None:
        if not binding_key:
            return None
        return self._approved_bindings.get(binding_key)

    def open_decision(
        self,
        *,
        kind: str,
        risk: DecisionRisk,
        subject: str,
        question: str,
        evidence: str,
        options: list[DecisionOption],
        binding_key: str = "",
        dialog_hwnd: int = 0,
        dialog_title: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> DecisionRecord:
        """Create (or reuse identical) pending decision and lock all mutating tools."""
        if self._pending is not None and self._pending.status == "pending":
            if (
                (binding_key and self._pending.binding_key == binding_key)
                or (dialog_hwnd and self._pending.dialog_hwnd == dialog_hwnd)
            ):
                return self._pending

        self._counter += 1
        rec = DecisionRecord(
            decision_id=f"d{self._counter}",
            kind=kind,
            risk=risk,
            subject=subject,
            question=question,
            evidence=evidence,
            options=list(options),
            binding_key=binding_key,
            dialog_hwnd=dialog_hwnd,
            dialog_title=dialog_title,
            status="pending",
            created_at=_utc_now(),
            metadata=dict(metadata or {}),
        )
        self._pending = rec
        self._history.append(rec)
        return rec

    def resolve(
        self,
        decision_id: str,
        choice: str,
        *,
        source: str = "relayed",
        user_words: str = "",
        persist: bool = True,
    ) -> DecisionRecord:
        """Resolve the open pending decision, unlock writes, and optionally persist."""
        if self._pending is None or self._pending.status != "pending":
            raise ValueError("There is no pending user decision to answer.")
        if decision_id and decision_id.strip() != self._pending.decision_id:
            raise ValueError(
                f"Decision ID mismatch: pending decision is {self._pending.decision_id!r}, "
                f"got {decision_id!r}."
            )

        cleaned_choice = (choice or "").strip()
        if not cleaned_choice:
            raise ValueError("choice must be non-empty.")

        # Validate choice against declared option keys/labels if options were provided
        matched_key = cleaned_choice
        if self._pending.options:
            low = cleaned_choice.lower()
            found: DecisionOption | None = None
            for opt in self._pending.options:
                if opt.key.lower() == low or opt.label.lower() == low:
                    found = opt
                    break
            if found is None and low not in {"cancel", "abort"}:
                valid = ", ".join(f"{o.key} ({o.label})" for o in self._pending.options)
                raise ValueError(f"Invalid choice {choice!r}; valid options: {valid}")
            if found is not None:
                matched_key = found.key

        rec = self._pending
        rec.status = "cancelled" if matched_key.lower() in {"cancel", "abort"} else "resolved"
        rec.chosen = matched_key
        rec.source = source
        rec.user_words = (user_words or "").strip()
        rec.resolved_at = _utc_now()
        self._pending = None

        if persist and rec.status == "resolved":
            bkeys: list[str] = []
            if rec.binding_key:
                bkeys.append(rec.binding_key)
            extra_keys = rec.metadata.get("batch_binding_keys", [])
            if isinstance(extra_keys, list):
                bkeys.extend(str(k) for k in extra_keys if str(k).strip())
            for bk in bkeys:
                copied = DecisionRecord(
                    decision_id=rec.decision_id,
                    kind=rec.kind,
                    risk=rec.risk,
                    subject=rec.subject,
                    question=rec.question,
                    evidence=rec.evidence,
                    binding_key=bk,
                    status="resolved",
                    chosen=rec.chosen,
                    source=rec.source,
                    user_words=rec.user_words,
                    created_at=rec.created_at,
                    resolved_at=rec.resolved_at,
                )
                self._approved_bindings[bk] = copied
            if bkeys:
                self._save_ledger()

        return rec

    def cancel_pending(self, reason: str = "") -> DecisionRecord | None:
        if self._pending is None or self._pending.status != "pending":
            return None
        rec = self._pending
        rec.status = "cancelled"
        rec.chosen = "cancel"
        rec.source = "cancelled"
        rec.user_words = (reason or "").strip()
        rec.resolved_at = _utc_now()
        self._pending = None
        return rec

    def reconcile_direct_dialog_close(self, open_dialogs: list[WindowInfo]) -> DecisionRecord | None:
        """If the user directly clicked a CubeMX modal on screen, unlock automatically."""
        rec = self._pending
        if rec is None or rec.status != "pending" or rec.dialog_hwnd <= 0:
            return None
        still_open = any(d.hwnd == rec.dialog_hwnd and d.is_visible for d in open_dialogs)
        if still_open:
            return None
        rec.status = "resolved"
        rec.chosen = "direct_click_in_cubemx"
        rec.source = "direct_click"
        rec.user_words = "User interacted with STM32CubeMX dialog directly on screen."
        rec.resolved_at = _utc_now()
        self._pending = None
        return rec

    def get_audit_summary(self) -> dict[str, Any]:
        return {
            "writes_locked": self.is_locked,
            "pending": self._pending.to_prompt_dict() if self._pending is not None else None,
            "history_count": len(self._history),
            "history": [r.to_audit_dict() for r in self._history[-30:]],
            "persisted_approvals": len(self._approved_bindings),
            "ledger_path": str(self._ledger_path) if self._ledger_path else "",
        }

    def audit_project_for_generate(
        self,
        ioc_summary: dict[str, Any],
        raw_props: dict[str, str],
    ) -> list[dict[str, str]]:
        """Run engineering audit before GENERATE CODE to surface silent critical defaults.

        Returns only unconfirmed findings (skips anything already approved in the ledger).
        """
        findings: list[dict[str, str]] = []
        mcu = ioc_summary.get("mcu", {}) if isinstance(ioc_summary, dict) else {}
        cpn = str(mcu.get("cpn") or mcu.get("name") or "").upper()
        family = str(mcu.get("family") or "").upper()
        context_proj = str(mcu.get("context_project") or "")
        peripherals = {str(p).upper() for p in (ioc_summary.get("peripherals") or [])}
        pins = ioc_summary.get("configured_pins") or []

        def _add_if_unapproved(binding_key: str, item_id: str, title: str, detail: str) -> None:
            if self.has_approved(binding_key) is not None:
                return
            findings.append(
                {
                    "id": item_id,
                    "binding_key": binding_key,
                    "title": title,
                    "detail": detail,
                }
            )

        # 1. SMPS vs LDO supply on Q-suffix STM32U5 / H5 / H7 parts
        is_smps_part = cpn.endswith("Q") and any(f in family for f in ("U5", "H5", "H7", "L5"))
        if is_smps_part:
            supply_val = ""
            for k, v in raw_props.items():
                kl = k.lower()
                if (
                    "supply" in kl
                    or "smps" in kl
                    or "regulator" in kl
                    or "powermode" in kl
                    or kl.startswith("pwr.")
                ):
                    if "smps" in v.lower() or "ldo" in v.lower():
                        supply_val = f"{k}={v}"
                        break
            if not supply_val:
                _add_if_unapproved(
                    f"pre_gen::supply::{cpn}",
                    "power_supply",
                    "SMPS vs LDO power supply not explicitly configured",
                    f"{cpn} has an internal SMPS ('Q' suffix), but no PWR supply regulator "
                    "setting was configured (defaults to LDO).",
                )

        # 2. TrustZone SAU disabled / ALLNS=1
        if "trustzone" in context_proj.lower() and "disabled" not in context_proj.lower():
            sau_enabled = any(
                k.upper().startswith("SAU.") and v.strip().lower() not in {"", "0", "false", "disable"}
                for k, v in raw_props.items()
            )
            if not sau_enabled:
                _add_if_unapproved(
                    f"pre_gen::sau::{cpn}",
                    "trustzone_sau",
                    "TrustZone SAU regions not configured",
                    "Project has TrustZone enabled, but no custom SAU regions are configured "
                    "in CubeMX (defaults to partition_stm32*.h / IDAU defaults).",
                )

        # 3. Missing SWD / JTAG debug pins
        has_debug = any(
            "swdio" in str(p.get("signal", "")).lower()
            or "jtag" in str(p.get("signal", "")).lower()
            or "swclk" in str(p.get("signal", "")).lower()
            for p in pins
            if isinstance(p, dict)
        )
        if not has_debug:
            _add_if_unapproved(
                f"pre_gen::debug::{cpn}",
                "debug_interface",
                "SWD/JTAG debug interface not enabled",
                "No SWDIO/SWCLK or JTAG debug pins are assigned; flashing without SWD enabled "
                "can lock out the debugger.",
            )

        # 4. RTOS + SysTick timebase conflict
        has_rtos = any(
            any(rt in p for rt in ("FREERTOS", "THREADX", "AZURE"))
            for p in peripherals
        )
        if has_rtos:
            systick_tb = any(
                "timebase" in k.lower() and "systick" in v.lower()
                for k, v in raw_props.items()
            ) or not any("timebase" in k.lower() for k in raw_props)
            if systick_tb:
                _add_if_unapproved(
                    f"pre_gen::rtos_timebase::{cpn}",
                    "rtos_timebase",
                    "RTOS enabled with SysTick as HAL timebase",
                    "ST recommends assigning a hardware timer (e.g. TIM6/TIM7) as SYS Timebase "
                    "Source when using FreeRTOS or ThreadX.",
                )

        # 5. PWM channels with default 0 pulse (0% duty)
        zero_pwm_ips: list[str] = []
        for k, v in raw_props.items():
            if ".Pulse" in k and v.strip() in {"0", "0x0"}:
                ip_name = k.split(".", 1)[0]
                if ip_name not in zero_pwm_ips:
                    zero_pwm_ips.append(ip_name)
        if zero_pwm_ips:
            joined_ips = ",".join(sorted(zero_pwm_ips))
            _add_if_unapproved(
                f"pre_gen::pwm_zero::{joined_ips}",
                "pwm_zero_duty",
                f"PWM pulse is 0 (0% initial duty) on {joined_ips}",
                f"Timer(s) {joined_ips} have Pulse=0 configured. Confirm whether 0% initial "
                "duty is intentional safe startup state.",
            )

        return findings
