#!/bin/sh
# Installs stm32cubemx-mcp on Linux or macOS and adds it to every AI app found. Run it again to update.
#   curl -fsSL https://raw.githubusercontent.com/Boughzala-ayoub/stm32cubemx-mcp/main/install.sh | sh
set -e
source=${STM32MX_SOURCE:-https://github.com/Boughzala-ayoub/stm32cubemx-mcp/archive/refs/heads/main.zip}
uv=$(command -v uv || echo "$HOME/.local/bin/uv")
if [ ! -x "$uv" ]; then
  echo "Installing uv, which brings its own Python (https://docs.astral.sh/uv)"
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
echo "Installing stm32cubemx-mcp, this can take a minute"
"$uv" tool install --quiet --force --refresh --python 3.11 "stm32cubemx-mcp @ $source"
echo "Adding it to your AI apps"
"$("$uv" tool dir)/stm32cubemx-mcp/bin/python" -m stm32cubemx_mcp.cli install
