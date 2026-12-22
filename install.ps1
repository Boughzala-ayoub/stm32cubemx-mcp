# Installs stm32cubemx-mcp and adds it to every AI app found on this PC. Run it again to update.
#   powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/Boughzala-ayoub/stm32cubemx-mcp/main/install.ps1 | iex"
$ErrorActionPreference = "Stop"
$source = if ($env:STM32MX_SOURCE) { $env:STM32MX_SOURCE } else { "https://github.com/Boughzala-ayoub/stm32cubemx-mcp/archive/refs/heads/main.zip" }

function Find-Uv {
    $onPath = Get-Command uv -ErrorAction SilentlyContinue
    if ($onPath) { return $onPath.Source }
    @($env:UV_INSTALL_DIR, "$env:USERPROFILE\.local\bin") | Where-Object { $_ } | ForEach-Object { "$_\uv.exe" } |
        Where-Object { Test-Path $_ } | Select-Object -First 1
}

$uv = Find-Uv
if (-not $uv) {
    Write-Host "Installing uv, which brings its own Python (https://docs.astral.sh/uv)" -ForegroundColor Cyan
    powershell -NoProfile -ExecutionPolicy Bypass -c "irm https://astral.sh/uv/install.ps1 | iex"
    $uv = Find-Uv
    if (-not $uv) { throw "uv was not installed. Install it from https://docs.astral.sh/uv and run this again." }
}

Write-Host "Installing stm32cubemx-mcp, this can take a minute" -ForegroundColor Cyan
& $uv tool install --quiet --force --refresh --python 3.11 "stm32cubemx-mcp @ $source"
if ($LASTEXITCODE -ne 0) { throw "The install failed. If a file is in use, close your AI apps and run this again." }

Write-Host "`nAdding it to your AI apps" -ForegroundColor Cyan
& "$(& $uv tool dir)\stm32cubemx-mcp\Scripts\python.exe" -m stm32cubemx_mcp.cli install
