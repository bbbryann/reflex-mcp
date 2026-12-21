# Reflex MCP — Universal AI Setup

Install once (`pip install git+https://github.com/bbbryann/reflex-mcp.git && reflex-install`), then restart your AI client.

`reflex-install` automatically detects and merges `reflex-mcp` into every installed client (making `.bak` backups first), and never writes broken binary paths — if `reflex-mcp` isn't on `PATH`, it configures `python -m reflex_mcp.mcp_server`.

**Zero daemon required:** `reflex-mcp` runs in-process by default (0 extra processes). If multiple AI clients share one state, optionally run `reflex-daemon` (`kqueue`/`inotify`, 0.00% idle CPU).

## Manual Snippets

### Antigravity / Cursor / Claude Code / Muse / Cline
```json
{
  "mcpServers": {
    "reflex-mcp": {
      "command": "reflex-mcp",
      "args": []
    }
  }
}
```

### VS Code GitHub Copilot (`mcp.json`)
```json
{
  "servers": {
    "reflex-mcp": {
      "type": "stdio",
      "command": "reflex-mcp",
      "args": []
    }
  }
}
```

### OpenAI Codex CLI (`~/.codex/config.toml`)
```toml
[mcp_servers.reflex_mcp]
command = "reflex-mcp"
args = []
```

### OpenAI / DeepSeek Function Calling
```bash
reflex-mcp --openai-tools > reflex_openai_tools.json
```

## Chrome 136/144+ Note

- If you enabled `chrome://inspect/#remote-debugging`, `reflex-mcp` automatically reads Chrome's `DevToolsActivePort` and connects via `Target.getTargets` + flattened `Target.attachToTarget` (click **Allow** in Chrome's prompt on first connect).
- For unattended automation with classic HTTP `/json/list`, launch Chrome with:
  ```bash
  --remote-debugging-port=9222 --user-data-dir=/tmp/chrome-debug
  ```
