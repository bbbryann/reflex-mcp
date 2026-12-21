# Freefall v5.0-reflex — Universal AI & Cross-Platform (macOS / Windows / Linux) Setup

One local `ff v5.0-reflex` daemon + one shared `~/.freefall/skills/` library, usable by **every AI**: Antigravity, VS Code GitHub Copilot (including Copilot Premium), OpenAI Codex, Claude Code, Cursor, Cline / Roo Code (DeepSeek / OpenRouter / Ollama), Gemini App, and custom Python API scripts.

## 1. Antigravity / Cursor / Claude Code / Cline (DeepSeek) — `mcp.json`
```json
{
  "mcpServers": {
    "freefall": {
      "command": "<YOUR_HOME>/.local/bin/ff-mcp",
      "args": []
    }
  }
}
```
*(Windows: set `"command": "C:\\path\\to\\freefall\\bin\\ff-mcp.cmd"`)*

## 2. VS Code — GitHub Copilot / Copilot Premium (`.vscode/mcp.json`)
```json
{
  "servers": {
    "freefall": {
      "type": "stdio",
      "command": "<YOUR_HOME>/.local/bin/ff-mcp",
      "args": []
    }
  }
}
```

## 3. OpenAI Codex CLI (`~/.codex/config.toml`)
```toml
[mcp_servers.freefall]
command = "<YOUR_HOME>/.local/bin/ff-mcp"
args = []
```

## 4. DeepSeek / OpenAI-Compatible Python API Scripts
Export the exact OpenAI `tools` JSON array directly:
```bash
ff-mcp --openai-tools > ff_openai_tools.json
```
Pass those `tools` into DeepSeek / OpenRouter / OpenAI / Gemini SDK, and route tool calls to `freefall.turbo.mcp_server.send_ipc(action, args)`.

## 5. Windows Quickstart
1. Install Cua Driver for Windows (`cua-driver.exe` on `PATH` or `%USERPROFILE%\.local\bin\cua-driver.exe`).
2. Start daemon: `set PYTHONPATH=src && python -m freefall.turbo`
3. Use `bin\ff.cmd status` or point any MCP client to `bin\ff-mcp.cmd`.
   - `HumanYieldWatchdog` uses native `user32.GetLastInputInfo` (zero dependencies).
   - `MicroPixelProbe` uses native `gdi32.BitBlt` 32x32 RAM hash (zero dependencies).
   - `bg_ocr` uses Windows 10/11 built-in `Windows.Media.Ocr` (`fast_ocr_win.ps1`).
