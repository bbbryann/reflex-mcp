# Reflex MCP

**Let AI control your browser and desktop in the background — without stealing your mouse, burning vision tokens, or wasting idle CPU.**

[![CI](https://github.com/bbbryann/reflex-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/bbbryann/reflex-mcp/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![Dependencies: 0](https://img.shields.io/badge/deps-0%20stdlib%20only-brightgreen)
![License: MIT](https://img.shields.io/badge/license-MIT-black)

![Reflex MCP — Background Desktop & Browser Automation Without Stealing Focus](assets/banner.jpg)

## Install in 10 Seconds — Just Tell Your AI

Paste this single sentence into **Claude Code, Cursor, Codex CLI, VS Code Copilot, Antigravity, or Muse**:

> Install `reflex-mcp` from `https://github.com/bbbryann/reflex-mcp` (`pip install git+https://github.com/bbbryann/reflex-mcp.git && reflex-install`), then run `reflex doctor` and report what's ready.

Prefer doing it yourself?

```bash
pip install git+https://github.com/bbbryann/reflex-mcp.git && reflex-install
reflex doctor
```

**No background daemon needed.** Every MCP client runs `reflex-mcp` directly in-process with **0 extra processes**. If you share one state across multiple AI clients, run `reflex-daemon` — it uses kernel wakeup (`kqueue` on macOS, `inotify` on Linux) for **0.00% idle CPU**.

## Why Reflex MCP?

Most AI automation tools either **hijack your cursor** or **send a full screenshot to the LLM on every click**. Reflex MCP runs locally in 3 fast tracks:

| | Reflex MCP | Vision Agents | Browser-Only MCP |
|---|---|---|---|
| **Steals mouse / focus?** | No (background) | Usually yes | Browser only |
| **Repeat workflow cost** | **0 LLM tokens** | Vision tokens every run | Re-plans every step |
| **Python dependencies** | **0 (stdlib only)** | Heavy (Playwright, Pillow) | Node stack |
| **Idle CPU** | **0.00%** (`kqueue` / `inotify` / in-process) | Polling / browser RAM | Browser RAM |
| **Apps + Chrome CDP** | **Both** | Desktop only (slow) | Browser only |
| **Human-Yield & drift guard** | **Yes** (auto-pause + `UNCERTAIN`) | Rare | Varies |

## 3 Local Tracks

1. **Track 0 — Chrome CDP Batch (`cdp_track0.py`)**: Pure-stdlib RFC6455 WebSocket batching over one connection (`click`, `type` for React/`contenteditable`, `press_key`, `eval`, `navigate`, `wait_selector`). Supports both classic `/json/list` and **Chrome 136/144+ `DevToolsActivePort`**.
2. **Track 1 — Zero-LLM Skills (`skill_runner.py`)**: Save any verified flow to `~/.reflex-mcp/skills/<name>.json` with `{{var}}` templates. Replay at **0 tokens**; missing vars or screen drift return `fallback_to_llm: true`.
3. **Track 2 — Branching Reflex (`reflex_engine.py`)**: Up to 10-step local branching (`on_match` / `on_mismatch`) with RAM pixel probes, native OS OCR (defaults to accurate mode), and a **Human-Yield Watchdog** that pauses the instant you move your mouse or type.

## Built-in vs Optional `cua-driver`

We keep expectations honest:

| Feature | Works immediately (`pip install`) | Needs optional Rust `cua-driver` |
|---|---|---|
| Track 0 Chrome CDP (`reflex_cdp_tabs`, `reflex_cdp_batch`) | ✅ Yes | — |
| Track 1 Compiled Skills (`reflex_skill_*`) | ✅ Yes | — |
| RAM Pixel Probes & Human-Yield Watchdog | ✅ Yes | — |
| Native OCR (`reflex_bg_ocr` on image / `screen_rect`) | ✅ Yes *(auto-compiles `fast_ocr.swift` on macOS)* | — |
| Background desktop windows / AX tree / clicks / typing | — | ✅ Yes (`cua-driver`) |

OpenAI / DeepSeek function-calling schemas: `reflex-mcp --openai-tools`.  
Per-client manual configs: [`mcp_configs/README_UNIVERSAL_AI.md`](./mcp_configs/README_UNIVERSAL_AI.md).

## Example

> *"Check my open Chrome tabs, fill the search box on GitHub with `reflex-mcp`, and save the flow as a reusable skill."*

- Your AI calls `reflex_cdp_tabs` → `reflex_cdp_batch` (one WebSocket, a few ms/step).
- Next time you just say *"run skill `github_search` with `query=mcp`"*, and it replays locally at **0 LLM tokens**.

## Platform Support

| OS | Pixel Probe | Native OCR | Idle Watch | Human-Yield |
|---|---|---|---|---|
| **macOS** | CoreGraphics RAM | Apple Silicon ANE (`fast_ocr.swift`) | `kqueue` (0% CPU) | `CGEventSource` |
| **Windows 10/11** | `gdi32.BitBlt` (DPI-aware) | WinRT `Windows.Media.Ocr` | Adaptive poll | `GetLastInputInfo` |
| **Linux** | `grim` / `import` / `maim` / `scrot` | `tesseract` | `inotify` (0% CPU) | `xprintidle` |

## Safety & Tests

- **No blind retries**: Timed-out mutating actions return `UNCERTAIN` until re-observed with `reflex_bg_see`.
- **Not for competitive online games** (anti-cheat blocks synthetic input).

```bash
PYTHONPATH=src python3 tests/test_v5_reflex.py
PYTHONPATH=src python3 tests/test_universal_mcp.py
PYTHONPATH=src python3 tests/test_cross_platform.py
```

## License

**MIT** — see [`LICENSE`](./LICENSE) and [`NOTICE.md`](./NOTICE.md). Optional background window driving uses the open-source **`cua-driver`**.
