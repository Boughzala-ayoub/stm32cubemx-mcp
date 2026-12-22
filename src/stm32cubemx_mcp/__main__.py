"""Module entry point for ``python -m stm32cubemx_mcp``."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
