# Reflex MCP — Universal AI & Cross-Platform Setup

One local `reflex-daemon` + one shared `~/.reflex-mcp/skills/` library, usable by **every AI**: Antigravity, VS Code GitHub Copilot (including Copilot Premium), OpenAI Codex CLI, Claude Code, Cursor, Meta Muse Code CLI, Cline / Roo Code (DeepSeek / OpenRouter / Ollama), and custom Python API scripts.

## 1. Antigravity / Cursor / Claude Code / Muse Code CLI / Cline — `mcp.json`
```json
{
  "mcpServers": {
    "reflex-mcp": {
      "command": "<YOUR_HOME>/.local/bin/reflex-mcp",
      "args": []
    }
  }
}
```
*(Windows: set `"command": "C:\\path\\to\\reflex-mcp\\bin\\reflex-mcp.cmd"`)*

## 2. VS Code — GitHub Copilot / Copilot Premium (`.vscode/mcp.json`)
```json
{
  "servers": {
    "reflex-mcp": {
      "type": "stdio",
      "command": "<YOUR_HOME>/.local/bin/reflex-mcp",
      "args": []
    }
  }
}
```

## 3. OpenAI Codex CLI (`~/.codex/config.toml`)
```toml
[mcp_servers.reflex_mcp]
command = "<YOUR_HOME>/.local/bin/reflex-mcp"
args = []
```

## 4. DeepSeek / OpenAI-Compatible Python API Scripts
Export the exact OpenAI `tools` JSON array directly:
```bash
reflex-mcp --openai-tools > reflex_openai_tools.json
```
Pass those `tools` into DeepSeek / OpenRouter / OpenAI / Gemini SDK, and route tool calls to `reflex_mcp.mcp_server.send_ipc(action, args)`.

## 5. Windows Quickstart
1. Install optional Cua Driver for Windows (`cua-driver.exe` on `PATH` or `%USERPROFILE%\.local\bin\cua-driver.exe`).
2. Start daemon: `set PYTHONPATH=src && python -m reflex_mcp`
3. Run `bin\reflex.cmd status` or point any MCP client to `bin\reflex-mcp.cmd`.
   - `HumanYieldWatchdog` uses native `user32.GetLastInputInfo` (zero dependencies).
   - `MicroPixelProbe` uses native `gdi32.BitBlt` 32x32 RAM hash (zero dependencies).
   - `bg_ocr` uses Windows 10/11 built-in `Windows.Media.Ocr` (`fast_ocr_win.ps1`).
