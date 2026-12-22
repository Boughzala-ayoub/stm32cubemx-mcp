"""Read-only STM32CubeMX .ioc Java-properties parser and structured summarizer."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

VALID_IOC_SECTIONS: frozenset[str] = frozenset(
    {
        "summary",
        "mcu",
        "pins",
        "peripherals",
        "clocks",
        "nvic",
        "dma",
        "project",
        "all",
    }
)

_PIN_KEY_INDEX_RE = re.compile(r"^Mcu\.Pin(\d+)$")
_IP_KEY_INDEX_RE = re.compile(r"^Mcu\.IP(\d+)$")
_GPIO_PIN_SORT_RE = re.compile(r"^P([A-Z])(\d+)")
_LIKELY_PIN_PREFIX_RE = re.compile(
    r"^(?:P[A-Z]\d+|VP_|BOOT\d*|NRST|OSC|VBAT|VREF|VDD|VSS|SWD|JTAG|WKUP|TAMP)"
)
_NON_PIN_PREFIXES: frozenset[str] = frozenset(
    {
        "Mcu",
        "RCC",
        "NVIC",
        "NVIC1",
        "NVIC2",
        "Dma",
        "Mdma",
        "ProjectManager",
        "SH",
        "CAD",
        "PinOutPanel",
        "GPIO",
        "File",
        "MxCube",
        "MxDb",
        "KeepUserPlacement",
        "board",
        "boardIOC",
    }
)

_DMA_REQUEST_INDEX_RE = re.compile(r"^Dma\.Request(\d+)$")
_DMA_REQUEST_PARAM_RE = re.compile(r"^Dma\.([^.]+)\.(\d+)\.(.+)$")
_GPDMA_CHANNEL_RE = re.compile(r"^(.+?)_((?:GP|LP)DMACH\d+)(?:-(.+))?$")
_MDMA_CHANNEL_RE = re.compile(r"^(MDMA_Channel\d+)\.(.+)$")
_DMA_CONTROLLER_PREFIX_RE = re.compile(r"^(?:GPDMA|LPDMA|BDMA|MDMA)\d*$", re.IGNORECASE)

_NVIC_CONTROLLER_RE = re.compile(r"^NVIC\d*$")

_KEY_CLOCK_KEYS: tuple[str, ...] = (
    "HSE_VALUE",
    "HSI_VALUE",
    "HSI48_VALUE",
    "MSI_VALUE",
    "LSE_VALUE",
    "LSI_VALUE",
    "SYSCLKSource",
    "SYSCLKSourceVirtual",
    "PLLSourceVirtual",
    "SYSCLKFreq_VALUE",
    "HCLKFreq_Value",
    "AHBFreq_Value",
    "APB1Freq_Value",
    "APB1TimFreq_Value",
    "APB2Freq_Value",
    "APB2TimFreq_Value",
    "APB3Freq_Value",
    "APB4Freq_Value",
    "FCLKCortexFreq_Value",
    "CortexFreq_Value",
    "CPUFreq_Value",
    "C2Freq_Value",
    "PLLCLKFreq_Value",
    "PLLRCLKFreq_Value",
    "PLLQCLKFreq_Value",
    "48MHZClocksFreq_Value",
    "CK48Freq_Value",
    "USBFreq_Value",
)

_TITLE_DRIVE_IOC_RE = re.compile(r'([A-Za-z]:[\\/][^<>:"|?*\r\n]*?\.ioc)', re.IGNORECASE)
_TITLE_UNC_IOC_RE = re.compile(r'(\\\\[^<>:"|?*\r\n]+?\.ioc)', re.IGNORECASE)


def _has_trailing_continuation(line: str) -> bool:
    """Return True if *line* ends with an odd number of backslashes."""
    count = 0
    idx = len(line) - 1
    while idx >= 0 and line[idx] == "\\":
        count += 1
        idx -= 1
    return (count % 2) == 1


def _unescape_java_properties(raw: str) -> str:
    """Unescape Java `.properties` escape sequences (including \\uXXXX)."""
    out: list[str] = []
    i = 0
    length = len(raw)
    while i < length:
        ch = raw[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= length:
            out.append("\\")
            break
        nxt = raw[i + 1]
        if nxt == "t":
            out.append("\t")
            i += 2
        elif nxt == "n":
            out.append("\n")
            i += 2
        elif nxt == "r":
            out.append("\r")
            i += 2
        elif nxt == "f":
            out.append("\f")
            i += 2
        elif nxt == "u":
            if i + 6 <= length:
                hex_part = raw[i + 2 : i + 6]
                try:
                    out.append(chr(int(hex_part, 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            # Malformed \u escape: preserve literally rather than losing characters.
            out.append("\\u")
            i += 2
        else:
            # Handles \:, \=, \\, \ , \#, \!, etc.
            out.append(nxt)
            i += 2
    return "".join(out)


def _split_property_line(logical_line: str) -> tuple[str, str]:
    """Split a logical Java `.properties` line into raw (key, value) before unescaping.

    Splits on the first unescaped `=` or `:`, trimming unescaped whitespace around
    the separator while preserving escaped spaces inside keys (such as CubeMX pin
    names like `PH0\\ -\\ OSC_IN.Locked=true`). Falls back to first unescaped
    whitespace if no `=` or `:` delimiter is present.
    """
    length = len(logical_line)
    sep_idx = -1
    first_ws_idx = -1
    escaped = False

    for idx, ch in enumerate(logical_line):
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch in ("=", ":"):
            sep_idx = idx
            break
        if ch in (" ", "\t", "\f") and first_ws_idx == -1:
            first_ws_idx = idx

    if sep_idx != -1:
        raw_key = _rstrip_unescaped_ws(logical_line[:sep_idx])
        raw_val = logical_line[sep_idx + 1 :].lstrip(" \t\f")
        return raw_key, raw_val

    if first_ws_idx != -1:
        raw_key = logical_line[:first_ws_idx]
        raw_val = logical_line[first_ws_idx + 1 :].lstrip(" \t\f")
        return raw_key, raw_val

    return logical_line, ""


def _rstrip_unescaped_ws(text: str) -> str:
    """Strip trailing spaces/tabs/formfeeds that are not backslash-escaped."""
    end = len(text)
    while end > 0 and text[end - 1] in (" ", "\t", "\f"):
        # Count preceding backslashes to check if this whitespace is escaped.
        bs = 0
        j = end - 2
        while j >= 0 and text[j] == "\\":
            bs += 1
            j -= 1
        if (bs % 2) == 1:
            break
        end -= 1
    return text[:end]


def parse_ioc_file(ioc_path: str | Path) -> dict[str, str]:
    """Parse an STM32CubeMX `.ioc` file (Java `.properties` format) into key/value strings.

    Handles:
    - `#` and `!` comment lines and blank lines.
    - Backslash line continuations (odd trailing backslashes), stripping leading
      whitespace on continuation lines per Java `Properties.load()`.
    - Unescaping `\\:`, `\\=`, `\\\\`, `\\n`, `\\t`, `\\r`, `\\f`, `\\uXXXX`, and
      escaped spaces in keys/values.
    - Splitting on the first unescaped `=` or `:` (with whitespace fallback).
    """
    path = Path(ioc_path)
    if not path.is_file():
        raise FileNotFoundError(f"IOC file not found: {path}")

    raw_bytes = path.read_bytes()
    try:
        content = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        content = raw_bytes.decode("latin-1")

    props: dict[str, str] = {}
    lines = content.splitlines()
    idx = 0
    total_lines = len(lines)

    while idx < total_lines:
        stripped = lines[idx].lstrip(" \t\f")
        idx += 1
        if not stripped or stripped[0] in ("#", "!"):
            continue

        logical = stripped
        while _has_trailing_continuation(logical) and idx < total_lines:
            logical = logical[:-1] + lines[idx].lstrip(" \t\f")
            idx += 1

        raw_key, raw_val = _split_property_line(logical)
        key = _unescape_java_properties(raw_key)
        val = _unescape_java_properties(raw_val)
        if key:
            props[key] = val

    return props


def _parse_bool(raw: str | None) -> bool | None:
    if raw is None or raw == "":
        return None
    low = raw.strip().lower()
    if low == "true":
        return True
    if low == "false":
        return False
    return None


def _parse_int_or_str(raw: str) -> int | str:
    stripped = raw.strip()
    try:
        return int(stripped)
    except ValueError:
        return stripped


def _format_frequency_hz(raw: str) -> tuple[str, float | int | None]:
    """Format a numeric Hz string cleanly with MHz/kHz helper when numeric."""
    stripped = raw.strip()
    if not stripped:
        return "", None
    try:
        num = float(stripped)
    except ValueError:
        return stripped, None

    hz_num: float | int = int(num) if num.is_integer() else num
    if num >= 1_000_000:
        mhz = num / 1_000_000.0
        mhz_str = f"{mhz:.6f}".rstrip("0").rstrip(".")
        return f"{mhz_str} MHz ({hz_num} Hz)", hz_num
    if num >= 1_000:
        khz = num / 1_000.0
        khz_str = f"{khz:.6f}".rstrip("0").rstrip(".")
        return f"{khz_str} kHz ({hz_num} Hz)", hz_num
    return f"{hz_num} Hz", hz_num


def _pin_sort_key(pin_name: str) -> tuple[int, str, int, str]:
    """Natural hardware sort key: GPIO ports (PA0..PK15), other physical pins, then VP_*."""
    if pin_name.startswith("VP_"):
        return (2, "", 0, pin_name)
    match = _GPIO_PIN_SORT_RE.match(pin_name)
    if match:
        return (0, match.group(1), int(match.group(2)), pin_name)
    return (1, pin_name, 0, pin_name)


def _extract_mcu(props: dict[str, str]) -> dict[str, Any]:
    mcu: dict[str, Any] = {
        "cpn": props.get("Mcu.CPN", ""),
        "name": props.get("Mcu.Name", ""),
        "user_name": props.get("Mcu.UserName", ""),
        "family": props.get("Mcu.Family", ""),
        "package": props.get("Mcu.Package", ""),
        "cube_version": props.get("MxCube.Version", ""),
        "db_version": props.get("MxDb.Version", ""),
        "file_version": props.get("File.Version", ""),
    }
    if props.get("board"):
        mcu["board"] = props["board"]
    if props.get("Mcu.ContextProject"):
        mcu["context_project"] = props["Mcu.ContextProject"]
    return mcu


def _collect_known_ips(props: dict[str, str]) -> list[str]:
    indexed: list[tuple[int, str]] = []
    seen: set[str] = set()
    for key, val in props.items():
        match = _IP_KEY_INDEX_RE.match(key)
        if match and val:
            ip_name = val.strip()
            if ip_name and ip_name not in seen:
                seen.add(ip_name)
                indexed.append((int(match.group(1)), ip_name))
    indexed.sort(key=lambda item: (item[1], item[0]))
    return [ip_name for _, ip_name in indexed]


def _extract_pins(props: dict[str, str], known_ips: set[str]) -> list[dict[str, Any]]:
    pin_names: set[str] = set()

    # 1. Explicit Mcu.Pin0..N declarations
    for key, val in props.items():
        if _PIN_KEY_INDEX_RE.match(key) and val.strip():
            pin_names.add(val.strip())

    # 2. Any <Pin>.Signal / <Pin>.Mode keys not belonging to known peripheral IPs
    for key in props:
        if "." not in key:
            continue
        prefix, attr = key.rsplit(".", 1)
        if not prefix or "." in prefix:
            continue
        if prefix in known_ips or prefix in _NON_PIN_PREFIXES:
            continue
        if attr == "Signal":
            pin_names.add(prefix)
        elif attr == "Mode":
            if f"{prefix}.Signal" in props or _LIKELY_PIN_PREFIX_RE.match(prefix):
                pin_names.add(prefix)

    # Index attributes per pin in a single pass for O(N) performance
    attrs_by_pin: dict[str, dict[str, str]] = {p: {} for p in pin_names}
    for key, val in props.items():
        dot_idx = key.rfind(".")
        if dot_idx <= 0:
            continue
        prefix = key[:dot_idx]
        if prefix in attrs_by_pin:
            attrs_by_pin[prefix][key[dot_idx + 1 :]] = val

    # Shared signal lookup (e.g. SH.GPXTI13.0=GPIO_EXTI13)
    shared_signals: dict[str, list[str]] = {}
    for key, val in props.items():
        if key.startswith("SH.") and not key.endswith(".ConfNb"):
            parts = key.split(".")
            if len(parts) == 3 and parts[2].isdigit() and val:
                shared_signals.setdefault(parts[1], []).append(val)

    records: list[dict[str, Any]] = []
    for pin in sorted(pin_names, key=_pin_sort_key):
        attrs = attrs_by_pin[pin]
        signal = attrs.get("Signal", "")
        mode = attrs.get("Mode", "")
        label = attrs.get("GPIO_Label", "")
        locked = attrs.get("Locked", "").strip().lower() == "true"

        consumed: set[str] = {"Signal", "Mode", "GPIO_Label", "Locked", "GPIOParameters"}

        # GPIO mode (handles GPIO_Mode and GPIO_ModeDefault* variants)
        gpio_mode = ""
        if "GPIO_Mode" in attrs:
            gpio_mode = attrs["GPIO_Mode"]
            consumed.add("GPIO_Mode")
        else:
            for attr_key in sorted(attrs):
                if attr_key.startswith("GPIO_ModeDefault"):
                    gpio_mode = attrs[attr_key]
                    consumed.add(attr_key)
                    break

        # Pull-up / pull-down
        pull = ""
        for pull_key in ("GPIO_PuPd", "GPIO_Pu", "GPIO_PuPdOD"):
            if pull_key in attrs:
                pull = attrs[pull_key]
                consumed.add(pull_key)
                break

        # Speed
        speed = ""
        for speed_key in (
            "GPIO_Speed",
            "GPIO_Speed_High_Default",
            "GPIO_Speed_Medium_Default",
            "GPIO_Speed_High_ByDefault",
        ):
            if speed_key in attrs:
                speed = attrs[speed_key]
                consumed.add(speed_key)
                break

        # Initial output level
        output_level = ""
        for lvl_key in ("PinState", "GPIO_PinState", "PinOutputLevel", "OutputLevel"):
            if lvl_key in attrs:
                output_level = attrs[lvl_key]
                consumed.add(lvl_key)
                break

        extra: dict[str, str] = {
            k: attrs[k] for k in sorted(attrs) if k not in consumed
        }
        if signal and signal in shared_signals:
            extra["shared_signal"] = ",".join(shared_signals[signal])

        records.append(
            {
                "pin": pin,
                "signal": signal,
                "mode": mode,
                "label": label,
                "locked": locked,
                "gpio_mode": gpio_mode,
                "pull": pull,
                "speed": speed,
                "output_level": output_level,
                "extra": extra,
            }
        )

    return records


def _extract_peripherals(props: dict[str, str], ip_names: list[str]) -> list[dict[str, Any]]:
    ip_set = set(ip_names)
    params_by_ip: dict[str, dict[str, str]] = {name: {} for name in ip_names}

    for key, val in props.items():
        dot_idx = key.find(".")
        if dot_idx <= 0:
            continue
        prefix = key[:dot_idx]
        if prefix in ip_set:
            subkey = key[dot_idx + 1 :]
            if subkey == "IPParameters":
                continue
            params_by_ip[prefix][subkey] = val

    result: list[dict[str, Any]] = []
    for name in ip_names:
        params = dict(sorted(params_by_ip[name].items()))
        result.append({"name": name, "params": params})
    return result


def _extract_clocks(props: dict[str, str]) -> dict[str, Any]:
    rcc_raw: dict[str, str] = {}
    for key in sorted(props):
        if key.startswith("RCC."):
            rcc_raw[key[4:]] = props[key]

    key_frequencies: dict[str, str] = {}
    key_frequencies_hz: dict[str, float | int] = {}

    for clk_key in _KEY_CLOCK_KEYS:
        if clk_key in rcc_raw and rcc_raw[clk_key] != "":
            formatted, hz_num = _format_frequency_hz(rcc_raw[clk_key])
            key_frequencies[clk_key] = formatted
            if hz_num is not None:
                key_frequencies_hz[clk_key] = hz_num

    return {
        "key_frequencies": key_frequencies,
        "key_frequencies_hz": key_frequencies_hz,
        "raw": rcc_raw,
    }


def _extract_nvic(props: dict[str, str]) -> dict[str, Any]:
    priority_group = ""
    settings: dict[str, str] = {}
    irqs: list[dict[str, Any]] = []

    for key in sorted(props):
        dot_idx = key.find(".")
        if dot_idx <= 0:
            continue
        controller = key[:dot_idx]
        if not _NVIC_CONTROLLER_RE.match(controller):
            continue
        subkey = key[dot_idx + 1 :]
        val = props[key]

        if subkey == "PriorityGroup":
            if controller == "NVIC" or not priority_group:
                priority_group = val
            else:
                settings[f"{controller}.{subkey}"] = val
            continue

        # IRQ entries are colon-delimited tuples: enabled:preempt:sub:...
        if ":" in val:
            parts = val.split(":")
            enabled = parts[0].strip().lower() == "true"
            preempt = _parse_int_or_str(parts[1]) if len(parts) > 1 else ""
            sub_prio = _parse_int_or_str(parts[2]) if len(parts) > 2 else ""
            entry: dict[str, Any] = {
                "irq": subkey,
                "enabled": enabled,
                "preemption_priority": preempt,
                "sub_priority": sub_prio,
                "raw": val,
            }
            if controller != "NVIC":
                entry["controller"] = controller
            irqs.append(entry)
        else:
            setting_key = subkey if controller == "NVIC" else f"{controller}.{subkey}"
            settings[setting_key] = val

    enabled_count = sum(1 for item in irqs if item["enabled"])
    return {
        "priority_group": priority_group,
        "settings": settings,
        "irqs": irqs,
        "enabled_count": enabled_count,
        "total_count": len(irqs),
    }


def _extract_dma(props: dict[str, str]) -> dict[str, Any]:
    request_names: dict[int, str] = {}
    request_params: dict[tuple[str, int], dict[str, str]] = {}
    controllers: dict[str, dict[str, Any]] = {}
    raw_entries: dict[str, str] = {}

    for key in sorted(props):
        val = props[key]
        if key.startswith("Dma."):
            raw_entries[key] = val
            req_match = _DMA_REQUEST_INDEX_RE.match(key)
            if req_match:
                request_names[int(req_match.group(1))] = val
                continue
            param_match = _DMA_REQUEST_PARAM_RE.match(key)
            if param_match:
                req_name = param_match.group(1)
                req_idx = int(param_match.group(2))
                param_name = param_match.group(3)
                if param_name != "RequestParameters":
                    request_params.setdefault((req_name, req_idx), {})[param_name] = val
                continue
            continue

        dot_idx = key.find(".")
        if dot_idx <= 0:
            continue
        prefix = key[:dot_idx]
        if not _DMA_CONTROLLER_PREFIX_RE.match(prefix):
            continue

        raw_entries[key] = val
        subkey = key[dot_idx + 1 :]
        if subkey == "IPParameters" or subkey.endswith(".RequestParameters"):
            continue

        ctrl_bucket = controllers.setdefault(prefix, {"channels": {}, "settings": {}})
        ch_match = _GPDMA_CHANNEL_RE.match(subkey)
        if ch_match:
            param_name = ch_match.group(1)
            ch_name = ch_match.group(2)
            suffix = ch_match.group(3)
            full_param = f"{param_name}-{suffix}" if suffix else param_name
            ctrl_bucket["channels"].setdefault(ch_name, {})[full_param] = val
        else:
            mdma_match = _MDMA_CHANNEL_RE.match(subkey)
            if mdma_match:
                ch_name = mdma_match.group(1)
                param_name = mdma_match.group(2)
                ctrl_bucket["channels"].setdefault(ch_name, {})[param_name] = val
            else:
                ctrl_bucket["settings"][subkey] = val

    # Build structured classic Dma.* requests list
    requests: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, int]] = set()
    for idx in sorted(request_names):
        req_name = request_names[idx]
        seen_pairs.add((req_name, idx))
        params = dict(sorted(request_params.get((req_name, idx), {}).items()))
        requests.append(
            {
                "index": idx,
                "request": req_name,
                "instance": params.get("Instance", ""),
                "direction": params.get("Direction", ""),
                "mode": params.get("Mode", ""),
                "priority": params.get("Priority", ""),
                "params": params,
            }
        )

    # Include any Dma.<req>.<idx>.* entries whose Request<idx> header was omitted
    for (req_name, idx), params in sorted(request_params.items(), key=lambda item: item[0][1]):
        if (req_name, idx) in seen_pairs:
            continue
        sorted_params = dict(sorted(params.items()))
        requests.append(
            {
                "index": idx,
                "request": req_name,
                "instance": sorted_params.get("Instance", ""),
                "direction": sorted_params.get("Direction", ""),
                "mode": sorted_params.get("Mode", ""),
                "priority": sorted_params.get("Priority", ""),
                "params": sorted_params,
            }
        )

    # Clean empty sub-buckets in controllers
    cleaned_controllers: dict[str, dict[str, Any]] = {}
    for ctrl_name in sorted(controllers):
        bucket = controllers[ctrl_name]
        cleaned: dict[str, Any] = {}
        if bucket["channels"]:
            cleaned["channels"] = {
                ch: dict(sorted(vals.items())) for ch, vals in sorted(bucket["channels"].items())
            }
        if bucket["settings"]:
            cleaned["settings"] = dict(sorted(bucket["settings"].items()))
        cleaned_controllers[ctrl_name] = cleaned

    channel_count = sum(
        len(c.get("channels", {})) for c in cleaned_controllers.values()
    )

    return {
        "requests": requests,
        "controllers": cleaned_controllers,
        "request_count": len(requests) + channel_count,
        "total_entries": len(raw_entries),
        "raw": raw_entries,
    }


def _extract_project(props: dict[str, str]) -> dict[str, Any]:
    pm_settings: dict[str, str] = {}
    for key in sorted(props):
        if key.startswith("ProjectManager."):
            pm_settings[key[len("ProjectManager.") :]] = props[key]

    free_pins_raw = pm_settings.get("FreePinsAsAnalog", pm_settings.get("FreePins", ""))

    return {
        "project_name": pm_settings.get("ProjectName", ""),
        "project_file_name": pm_settings.get("ProjectFileName", ""),
        "target_toolchain": pm_settings.get("TargetToolchain", ""),
        "firmware_package": pm_settings.get("FirmwarePackage", ""),
        "heap_size": pm_settings.get("HeapSize", ""),
        "stack_size": pm_settings.get("StackSize", ""),
        "couple_file": _parse_bool(pm_settings.get("CoupleFile")),
        "library_copy": pm_settings.get("LibraryCopy", ""),
        "keep_user_code": _parse_bool(pm_settings.get("KeepUserCode")),
        "free_pins_as_analog": _parse_bool(free_pins_raw),
        "under_root": _parse_bool(pm_settings.get("UnderRoot")),
        "compiler_linker": pm_settings.get("CompilerLinker", ""),
        "device_id": pm_settings.get("DeviceId", ""),
        "settings": pm_settings,
    }


def _compact_pin_digest(pin: dict[str, Any]) -> dict[str, Any]:
    digest: dict[str, Any] = {"pin": pin["pin"]}
    if pin["signal"]:
        digest["signal"] = pin["signal"]
    if pin["mode"]:
        digest["mode"] = pin["mode"]
    if pin["label"]:
        digest["label"] = pin["label"]
    if pin["gpio_mode"]:
        digest["gpio_mode"] = pin["gpio_mode"]
    return digest


def summarize_ioc(ioc_path: str | Path, section: str = "summary") -> dict[str, Any]:
    """Parse an STM32CubeMX `.ioc` file and return structured hardware/project data.

    Supported sections:
    - `"summary"`: Concise high-signal digest for LLMs (MCU, pin count + up to 40
      configured pins, peripheral names, key clock frequencies, NVIC/DMA counts,
      and key project settings).
    - `"mcu"`: MCU part number, family, package, CubeMX/DB/file versions.
    - `"pins"`: All configured pins sorted naturally with signal/mode/label/GPIO details.
    - `"peripherals"`: All `Mcu.IP0..N` peripherals and their `<IP>.*` parameters.
    - `"clocks"`: All `RCC.*` keys plus formatted `key_frequencies`.
    - `"nvic"`: Interrupt priorities, enable flags, and `PriorityGroup`.
    - `"dma"`: Classic `Dma.*` requests plus `GPDMA*` / `LPDMA*` / `MDMA*` / `BDMA*`.
    - `"project"`: `ProjectManager.*` toolchain, heap/stack, code-gen settings.
    - `"all"`: Full combined dictionary of every section.
    """
    norm_section = (section or "summary").strip().lower()
    if norm_section not in VALID_IOC_SECTIONS:
        valid_list = ", ".join(sorted(VALID_IOC_SECTIONS))
        raise ValueError(f"Invalid IOC section {section!r}; expected one of: {valid_list}")

    path = Path(ioc_path)
    props = parse_ioc_file(path)
    ioc_path_str = str(path)

    if norm_section == "mcu":
        return {"ioc_path": ioc_path_str, "section": "mcu", "mcu": _extract_mcu(props)}

    if norm_section == "clocks":
        return {"ioc_path": ioc_path_str, "section": "clocks", "clocks": _extract_clocks(props)}

    if norm_section == "nvic":
        return {"ioc_path": ioc_path_str, "section": "nvic", "nvic": _extract_nvic(props)}

    if norm_section == "dma":
        return {"ioc_path": ioc_path_str, "section": "dma", "dma": _extract_dma(props)}

    if norm_section == "project":
        return {"ioc_path": ioc_path_str, "section": "project", "project": _extract_project(props)}

    ip_names = _collect_known_ips(props)
    known_ip_set = set(ip_names)

    if norm_section == "pins":
        pins = _extract_pins(props, known_ip_set)
        return {
            "ioc_path": ioc_path_str,
            "section": "pins",
            "pin_count": len(pins),
            "pins": pins,
        }

    if norm_section == "peripherals":
        peripherals = _extract_peripherals(props, ip_names)
        return {
            "ioc_path": ioc_path_str,
            "section": "peripherals",
            "peripheral_count": len(peripherals),
            "peripherals": peripherals,
        }

    mcu = _extract_mcu(props)
    pins = _extract_pins(props, known_ip_set)
    peripherals = _extract_peripherals(props, ip_names)
    clocks = _extract_clocks(props)
    nvic = _extract_nvic(props)
    dma = _extract_dma(props)
    project = _extract_project(props)

    if norm_section == "all":
        return {
            "ioc_path": ioc_path_str,
            "section": "all",
            "mcu": mcu,
            "pins": pins,
            "peripherals": peripherals,
            "clocks": clocks,
            "nvic": nvic,
            "dma": dma,
            "project": project,
        }

    # norm_section == "summary"
    physical_pins = [p for p in pins if not p["pin"].startswith("VP_")]
    virtual_pin_count = len(pins) - len(physical_pins)
    highlight_pins = [
        p for p in physical_pins if p["label"] or p["signal"] or p["mode"]
    ]
    max_summary_pins = 40
    configured_pins = [_compact_pin_digest(p) for p in highlight_pins[:max_summary_pins]]

    project_highlights: dict[str, Any] = {}
    for key in (
        "project_name",
        "target_toolchain",
        "firmware_package",
        "heap_size",
        "stack_size",
        "couple_file",
        "library_copy",
        "keep_user_code",
        "free_pins_as_analog",
    ):
        val = project[key]
        if val is not None and val != "":
            project_highlights[key] = val

    summary: dict[str, Any] = {
        "ioc_path": ioc_path_str,
        "section": "summary",
        "mcu": mcu,
        "pin_count": len(pins),
        "physical_pin_count": len(physical_pins),
        "virtual_pin_count": virtual_pin_count,
        "configured_pins": configured_pins,
        "configured_pins_truncated": len(highlight_pins) > max_summary_pins,
        "peripheral_count": len(peripherals),
        "peripherals": [p["name"] for p in peripherals],
        "key_frequencies": clocks["key_frequencies"],
        "nvic": {
            "priority_group": nvic["priority_group"],
            "enabled_count": nvic["enabled_count"],
            "total_count": nvic["total_count"],
        },
        "dma_request_count": dma["request_count"],
        "project": project_highlights,
    }
    return summary


def extract_ioc_path_from_title(window_title: str) -> str:
    """Extract an existing `.ioc` file path from an STM32CubeMX window title, or `""`."""
    if not window_title or ".ioc" not in window_title.lower():
        return ""

    candidates: list[str] = []

    for match in _TITLE_DRIVE_IOC_RE.finditer(window_title):
        candidates.append(match.group(1).strip())
    for match in _TITLE_UNC_IOC_RE.finditer(window_title):
        candidates.append(match.group(1).strip())

    # Fallback: check segments split by common title separators from right to left.
    for sep in (" - ", " | ", ": "):
        if sep in window_title:
            for part in reversed(window_title.split(sep)):
                cleaned = part.strip().strip("\"'()[]")
                if cleaned.lower().endswith(".ioc"):
                    candidates.append(cleaned)

    seen: set[str] = set()
    for raw_cand in candidates:
        cand = raw_cand.strip().strip("\"'()[]")
        if not cand or cand in seen:
            continue
        seen.add(cand)
        try:
            p = Path(cand)
            if p.is_file():
                return str(p.resolve())
        except OSError:
            continue

    return ""

