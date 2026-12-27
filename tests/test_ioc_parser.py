"""Unit tests for the read-only STM32CubeMX .ioc Java-properties parser."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest

from stm32cubemx_mcp import engine
from stm32cubemx_mcp.ioc_parser import (
    VALID_IOC_SECTIONS,
    parse_ioc_file,
    summarize_ioc,
)

_REAL_BOARDS_DIR = Path(anyio.run(engine.call, "doctor")["cubemx"]).parent / "db/plugins/boardmanager/boards"

SYNTHETIC_IOC = r"""#MicroXplorer Configuration settings - do not modify
! Exclamation comment line
   # Indented comment line

File.Version=6
MxCube.Version=6.14.0
MxDb.Version=DB.6.0.140
Mcu.CPN=STM32F407VGT6
Mcu.Family=STM32F4
Mcu.Name=STM32F407V(E-G)Tx
Mcu.UserName=STM32F407VGTx
Mcu.Package=LQFP100
board=NUCLEO-TEST

# Escapes, colons, unicode, and multiline continuations
Custom.ColonKey\:Part=val\:one\=two\ \u00B5s\tline1\nline2
Custom.ColonSep : value after colon
Custom.WhitespaceSep   value_by_space
Custom.Continuation=first_part_\
    second_part_\
    third_part
Custom.EvenBackslashPath=C\:\\Users\\dev\\proj\\
Custom.MalformedUnicode=keep_\uZZZZ_safe
Custom.TrailingEscapedSpace\ =kept

# Enabled peripheral IPs
Mcu.IP0=NVIC
Mcu.IP1=RCC
Mcu.IP2=SYS
Mcu.IP3=USART2
Mcu.IP4=SPI1

# Configured pins (including escaped spaces & virtual pins)
Mcu.Pin0=PA10
Mcu.Pin1=PA2
Mcu.Pin2=PA5
Mcu.Pin3=PC13
Mcu.Pin4=PH0\ -\ OSC_IN
Mcu.Pin5=VP_SYS_VS_Systick

PA2.Mode=Asynchronous
PA2.Signal=USART2_TX
PA2.Locked=true

PA5.GPIO_Label=LD2
PA5.GPIO_Mode=GPIO_MODE_OUTPUT_PP
PA5.GPIO_PuPd=GPIO_NOPULL
PA5.GPIO_Speed=GPIO_SPEED_FREQ_LOW
PA5.PinState=GPIO_PIN_RESET
PA5.Signal=GPIO_Output
PA5.Locked=true

PA10.Signal=USART1_RX

PC13.GPIO_Label=B1 [Blue PushButton]
PC13.GPIO_ModeDefaultEXTI=GPIO_MODE_IT_FALLING
PC13.GPIO_PuPd=GPIO_PULLUP
PC13.Signal=GPXTI13
SH.GPXTI13.0=GPIO_EXTI13
SH.GPXTI13.ConfNb=1

PH0\ -\ OSC_IN.Mode=HSE-External-Oscillator
PH0\ -\ OSC_IN.Signal=RCC_OSC_IN
PH0\ -\ OSC_IN.Locked=true

VP_SYS_VS_Systick.Mode=SysTick
VP_SYS_VS_Systick.Signal=SYS_VS_Systick

# Peripheral parameters (USART2.Mode must NOT be mistaken for a pin!)
USART2.BaudRate=115200
USART2.IPParameters=BaudRate,WordLength
USART2.Mode=Asynchronous
USART2.WordLength=WORDLENGTH_8B
SPI1.BaudRatePrescaler=SPI_BAUDRATEPRESCALER_16
SPI1.IPParameters=BaudRatePrescaler

# Clocks
RCC.HSE_VALUE=8000000
RCC.LSE_VALUE=32768
RCC.LSI_VALUE=32000
RCC.SYSCLKFreq_VALUE=168000000
RCC.HCLKFreq_Value=168000000
RCC.APB1Freq_Value=42000000
RCC.APB2Freq_Value=84000000
RCC.PLLSourceVirtual=RCC_PLLSOURCE_HSE
RCC.CustomLowHz=500

# NVIC (classic + multi-controller)
NVIC.PriorityGroup=NVIC_PRIORITYGROUP_4
NVIC.SysTick_IRQn=true\:15\:0\:false\:false\:true\:false
NVIC.USART2_IRQn=true\:5\:0\:true\:false\:true\:true
NVIC.EXTI15_10_IRQn=false\:6\:1\:false\:false\:false\:false
NVIC.ForceEnableDMAVector=true
NVIC1.TIM2_IRQn=true\:3\:0\:true

# DMA (classic + GPDMA + MDMA)
Dma.Request0=USART2_TX
Dma.USART2_TX.0.Direction=DMA_MEMORY_TO_PERIPH
Dma.USART2_TX.0.Instance=DMA1_Stream6
Dma.USART2_TX.0.Mode=DMA_NORMAL
Dma.USART2_TX.0.Priority=DMA_PRIORITY_MEDIUM
Dma.USART2_TX.0.RequestParameters=Instance,Direction,Mode,Priority
Dma.SPI1_RX.1.Instance=DMA2_Stream0
Dma.SPI1_RX.1.Direction=DMA_PERIPH_TO_MEMORY
GPDMA1.Request_GPDMA1_CH0=GPDMA1_REQUEST_USART1_TX
GPDMA1.TransferMode_GPDMACH0=DMA_NORMAL
GPDMA1.Priority_GPDMACH0-High=HIGH
GPDMA1.GlobalFlag=1
MDMA.MDMA_Channel0.Request=MDMA_REQUEST_SW

# ProjectManager
ProjectManager.ProjectName=MotorCtrl
ProjectManager.ProjectFileName=MotorCtrl.ioc
ProjectManager.TargetToolchain=CMake
ProjectManager.FirmwarePackage=STM32Cube FW_F4 V1.28.0
ProjectManager.HeapSize=0x400
ProjectManager.StackSize=0x800
ProjectManager.CoupleFile=true
ProjectManager.LibraryCopy=1
ProjectManager.KeepUserCode=true
ProjectManager.FreePinsAsAnalog=false
ProjectManager.UnderRoot=true
ProjectManager.CompilerLinker=GCC
ProjectManager.DeviceId=STM32F407VGTx
"""


class TestJavaPropertiesParser:
    """Tests for low-level Java .properties parsing edge cases."""

    def test_escapes_continuations_delimiters_and_comments(self, tmp_path: Path) -> None:
        ioc = tmp_path / "synthetic.ioc"
        ioc.write_text(SYNTHETIC_IOC, encoding="utf-8")
        props = parse_ioc_file(ioc)

        # Comments ignored
        assert not any(k.startswith("#") or k.startswith("!") for k in props)

        # Escapes: \:, \=, \ , \uXXXX, \t, \n
        assert props["Custom.ColonKey:Part"] == "val:one=two \u00b5s\tline1\nline2"
        assert props["Custom.ColonSep"] == "value after colon"
        assert props["Custom.WhitespaceSep"] == "value_by_space"

        # Multiline continuation strips leading whitespace on continued lines
        assert props["Custom.Continuation"] == "first_part_second_part_third_part"

        # Even trailing backslashes do NOT continue onto next line
        assert props["Custom.EvenBackslashPath"] == "C:\\Users\\dev\\proj\\"
        assert props["Custom.MalformedUnicode"] == "keep_\\uZZZZ_safe"
        assert props["Custom.TrailingEscapedSpace "] == "kept"

        # Escaped spaces in CubeMX pin keys
        assert props["Mcu.Pin4"] == "PH0 - OSC_IN"
        assert props["PH0 - OSC_IN.Signal"] == "RCC_OSC_IN"
        assert props["PH0 - OSC_IN.Locked"] == "true"

    def test_utf8_bom_and_latin1_fallback_and_missing_file(self, tmp_path: Path) -> None:
        bom_file = tmp_path / "bom.ioc"
        bom_file.write_bytes(b"\xef\xbb\xbfMcu.CPN=STM32G474RET6\n")
        assert parse_ioc_file(bom_file)["Mcu.CPN"] == "STM32G474RET6"

        latin_file = tmp_path / "latin1.ioc"
        latin_file.write_bytes(b"ProjectManager.ProjectName=Caf\xe9\n")
        assert parse_ioc_file(latin_file)["ProjectManager.ProjectName"] == "Caf\u00e9"

        with pytest.raises(FileNotFoundError):
            parse_ioc_file(tmp_path / "does_not_exist.ioc")


class TestSummarizeIocSections:
    """Tests for structured summarization across every IOC section."""

    def test_all_sections_on_synthetic_ioc(self, tmp_path: Path) -> None:
        ioc = tmp_path / "motor.ioc"
        ioc.write_text(SYNTHETIC_IOC, encoding="utf-8")

        # Invalid section raises ValueError
        with pytest.raises(ValueError, match="Invalid IOC section"):
            summarize_ioc(ioc, section="unknown_section")

        # 1. mcu
        mcu = summarize_ioc(ioc, section="mcu")["mcu"]
        assert mcu["cpn"] == "STM32F407VGT6"
        assert mcu["family"] == "STM32F4"
        assert mcu["package"] == "LQFP100"
        assert mcu["cube_version"] == "6.14.0"
        assert mcu["board"] == "NUCLEO-TEST"

        # 2. pins: naturally sorted (PA2 before PA5 before PA10 before PC13 before PH0 before VP_*)
        pins_res = summarize_ioc(ioc, section="pins")
        pin_names = [p["pin"] for p in pins_res["pins"]]
        assert pin_names == [
            "PA2",
            "PA5",
            "PA10",
            "PC13",
            "PH0 - OSC_IN",
            "VP_SYS_VS_Systick",
        ]
        # Peripheral IPs like USART2 must NOT leak into pins
        assert "USART2" not in pin_names
        assert "SPI1" not in pin_names

        by_pin = {p["pin"]: p for p in pins_res["pins"]}
        assert by_pin["PA5"]["label"] == "LD2"
        assert by_pin["PA5"]["locked"] is True
        assert by_pin["PA5"]["gpio_mode"] == "GPIO_MODE_OUTPUT_PP"
        assert by_pin["PA5"]["pull"] == "GPIO_NOPULL"
        assert by_pin["PA5"]["speed"] == "GPIO_SPEED_FREQ_LOW"
        assert by_pin["PA5"]["output_level"] == "GPIO_PIN_RESET"
        assert by_pin["PC13"]["gpio_mode"] == "GPIO_MODE_IT_FALLING"
        assert by_pin["PC13"]["extra"]["shared_signal"] == "GPIO_EXTI13"

        # 3. peripherals: sorted, IPParameters omitted
        periphs = summarize_ioc(ioc, section="peripherals")
        assert periphs["peripheral_count"] == 5
        by_ip = {p["name"]: p["params"] for p in periphs["peripherals"]}
        assert by_ip["USART2"] == {
            "BaudRate": "115200",
            "Mode": "Asynchronous",
            "WordLength": "WORDLENGTH_8B",
        }
        assert "IPParameters" not in by_ip["USART2"]

        # 4. clocks: MHz / kHz / raw Hz formatting
        clocks = summarize_ioc(ioc, section="clocks")["clocks"]
        assert clocks["key_frequencies"]["SYSCLKFreq_VALUE"] == "168 MHz (168000000 Hz)"
        assert clocks["key_frequencies"]["HCLKFreq_Value"] == "168 MHz (168000000 Hz)"
        assert clocks["key_frequencies"]["LSE_VALUE"] == "32.768 kHz (32768 Hz)"
        assert clocks["key_frequencies"]["PLLSourceVirtual"] == "RCC_PLLSOURCE_HSE"
        assert clocks["key_frequencies_hz"]["APB1Freq_Value"] == 42_000_000
        assert clocks["raw"]["CustomLowHz"] == "500"

        # 5. nvic
        nvic = summarize_ioc(ioc, section="nvic")["nvic"]
        assert nvic["priority_group"] == "NVIC_PRIORITYGROUP_4"
        assert nvic["total_count"] == 4
        assert nvic["enabled_count"] == 3
        assert nvic["settings"]["ForceEnableDMAVector"] == "true"
        by_irq = {item["irq"]: item for item in nvic["irqs"]}
        assert by_irq["USART2_IRQn"]["enabled"] is True
        assert by_irq["USART2_IRQn"]["preemption_priority"] == 5
        assert by_irq["EXTI15_10_IRQn"]["enabled"] is False
        assert by_irq["TIM2_IRQn"]["controller"] == "NVIC1"

        # 6. dma: classic requests (incl. orphan) + GPDMA + MDMA
        dma = summarize_ioc(ioc, section="dma")["dma"]
        req_names = [r["request"] for r in dma["requests"]]
        assert req_names == ["USART2_TX", "SPI1_RX"]
        assert dma["requests"][0]["instance"] == "DMA1_Stream6"
        assert "GPDMA1" in dma["controllers"]
        assert "GPDMACH0" in dma["controllers"]["GPDMA1"]["channels"]
        assert dma["controllers"]["GPDMA1"]["channels"]["GPDMACH0"]["Priority-High"] == "HIGH"
        assert "MDMA" in dma["controllers"]
        assert "MDMA_Channel0" in dma["controllers"]["MDMA"]["channels"]
        assert dma["request_count"] == 4  # 2 classic + 1 GPDMA ch + 1 MDMA ch

        # 7. project
        proj = summarize_ioc(ioc, section="project")["project"]
        assert proj["project_name"] == "MotorCtrl"
        assert proj["target_toolchain"] == "CMake"
        assert proj["heap_size"] == "0x400"
        assert proj["stack_size"] == "0x800"
        assert proj["couple_file"] is True
        assert proj["keep_user_code"] is True
        assert proj["free_pins_as_analog"] is False
        assert proj["under_root"] is True

        # 8. summary & 9. all
        summary = summarize_ioc(ioc, section="summary")
        assert summary["pin_count"] == 6
        assert summary["physical_pin_count"] == 5
        assert summary["virtual_pin_count"] == 1
        assert summary["configured_pins_truncated"] is False
        assert summary["dma_request_count"] == 4
        assert summary["nvic"]["enabled_count"] == 3

        full = summarize_ioc(ioc, section="all")
        for key in ("mcu", "pins", "peripherals", "clocks", "nvic", "dma", "project"):
            assert key in full
        assert len(VALID_IOC_SECTIONS) == 9

    def test_summary_truncates_over_40_pins(self, tmp_path: Path) -> None:
        lines = ["Mcu.CPN=STM32H743ZIT6"]
        for i in range(45):
            pin = f"PA{i}" if i < 16 else f"PB{i - 16}" if i < 32 else f"PC{i - 32}"
            lines.append(f"Mcu.Pin{i}={pin}")
            lines.append(f"{pin}.Signal=GPIO_Output")
        ioc = tmp_path / "many_pins.ioc"
        ioc.write_text("\n".join(lines), encoding="utf-8")

        summary = summarize_ioc(ioc, section="summary")
        assert summary["physical_pin_count"] == 45
        assert len(summary["configured_pins"]) == 40
        assert summary["configured_pins_truncated"] is True

    def test_hpdma_channels_and_colonless_irqs_are_parsed(self, tmp_path: Path) -> None:
        ioc = tmp_path / "hpdma.ioc"
        ioc.write_text(
            "\n".join(
                [
                    "Mcu.CPN=STM32H7S7L8H6",
                    "Mcu.IP0=HPDMA1",
                    "HPDMA1.REQUEST_HPDMACH0=HPDMA1_REQUEST_USART1_TX",
                    "HPDMA1.DIRECTION_HPDMACH0=DMA_MEMORY_TO_PERIPH",
                    "NVIC.USART1_IRQn=true",
                    "NVIC.TIM2_IRQn=false",
                    "NVIC.TimeBase=TIM6_DAC_IRQn",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        dma = summarize_ioc(ioc, section="dma")["dma"]
        assert "HPDMA1" in dma["controllers"]
        assert "HPDMACH0" in dma["controllers"]["HPDMA1"]["channels"]
        assert dma["controllers"]["HPDMA1"]["channels"]["HPDMACH0"]["REQUEST"] == "HPDMA1_REQUEST_USART1_TX"
        assert dma["request_count"] == 1

        nvic = summarize_ioc(ioc, section="nvic")["nvic"]
        by_irq = {item["irq"]: item for item in nvic["irqs"]}
        assert by_irq["USART1_IRQn"]["enabled"] is True
        assert by_irq["TIM2_IRQn"]["enabled"] is False
        assert nvic["enabled_count"] == 1
        assert nvic["settings"]["TimeBase"] == "TIM6_DAC_IRQn"
        assert "USART1_IRQn" not in nvic["settings"]


@pytest.mark.skipif(
    not _REAL_BOARDS_DIR.is_dir() or not any(_REAL_BOARDS_DIR.glob("*.ioc")),
    reason="Real STM32CubeMX board .ioc files not installed on this host",
)
def test_real_st_board_ioc_parsing() -> None:
    """Parse a real ST Nucleo/Discovery board .ioc file installed with STM32CubeMX."""
    all_cfg = sorted(_REAL_BOARDS_DIR.glob("*_AllConfig.ioc"))
    sample_ioc = all_cfg[0] if all_cfg else sorted(_REAL_BOARDS_DIR.glob("*.ioc"))[0]

    raw_props = parse_ioc_file(sample_ioc)
    assert len(raw_props) > 20

    summary = summarize_ioc(sample_ioc, section="summary")
    assert summary["section"] == "summary"
    assert summary["mcu"]["family"].startswith("STM32")
    assert summary["mcu"]["name"] != ""
    assert summary["pin_count"] > 0
    assert summary["peripheral_count"] > 0

    full = summarize_ioc(sample_ioc, section="all")
    assert len(full["pins"]) == summary["pin_count"]
    assert len(full["peripherals"]) == summary["peripheral_count"]
    assert isinstance(full["clocks"]["raw"], dict)
