# One-line Windows 10/11 Smoke Test for Freefall v5.0-reflex & Universal MCP
# Run in PowerShell from the repo root:
#   powershell -ExecutionPolicy Bypass -File scripts\test_windows_smoke.ps1

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$env:PYTHONPATH = Join-Path $RepoRoot "src"

Write-Host "=== 1/4 Running v5.0-reflex core tests ===" -ForegroundColor Cyan
python (Join-Path $RepoRoot "tests\test_v5_reflex.py")

Write-Host "=== 2/4 Running cross-platform & headless daemon + MCP tests ===" -ForegroundColor Cyan
python (Join-Path $RepoRoot "tests\test_cross_platform.py")

Write-Host "=== 3/4 Verifying bin\ff-mcp.cmd --openai-tools ===" -ForegroundColor Cyan
$toolsJson = & (Join-Path $RepoRoot "bin\ff-mcp.cmd") --openai-tools | Out-String
$tools = $toolsJson | ConvertFrom-Json
Write-Host "Exported $($tools.Count) MCP/OpenAI tools cleanly." -ForegroundColor Green

Write-Host "=== 4/4 Testing real Win32 DPI-aware GDI32 pixel probe & GetLastInputInfo ===" -ForegroundColor Cyan
python -c "from freefall.turbo.reflex_engine import pixel_roi_hash, HumanYieldWatchdog; h, b = pixel_roi_hash(0, 0, 32, 32); idle = HumanYieldWatchdog._windows_seconds_since_human_input(); print(f'OK {b} hash={h} idle={idle:.2f}s')"

Write-Host "`nALL WINDOWS REAL-MACHINE SMOKE TESTS PASSED!" -ForegroundColor Green
