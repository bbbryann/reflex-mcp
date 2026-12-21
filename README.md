# Reflex MCP (`v1.0.0`)

> **Zero-dependency background desktop automation & universal MCP server (macOS / Windows / Linux).**  
> 10-step local branching reflex engine, zero-LLM skill replay, single-connection Chrome CDP batching, and native OS OCR — built for **Antigravity, VS Code GitHub Copilot / Copilot Premium, OpenAI Codex CLI, Claude Code, Cursor, and DeepSeek API**.

`Python 3.11+` · `0 External Dependencies (stdlib only)` · `macOS / Windows / Linux` · `MIT License`

<!-- Add your 15-20s side-by-side recording here: ![Reflex MCP Demo](assets/demo.gif) -->

## Why Reflex MCP?

Most desktop AI agents steal your mouse, hijack window focus, and burn 15–30 seconds + thousands of vision tokens taking full-screen screenshots after every click.

**Reflex MCP** solves this with a **3-Track Hybrid Architecture** and **zero Python dependencies**:

- **Track 0 — Chrome CDP Batching (`cdp_track0.py`)**: Pure-stdlib RFC6455 WebSocket client executing multi-step DOM batches over one persistent localhost connection (**2–15 ms/step**).
- **Track 1 — Zero-LLM Compiled Skills (`skill_runner.py`)**: Save any validated `bg_plan` into `~/.reflex-mcp/skills/<name>.json` and replay it with `{{var}}` templating at **0 LLM tokens**; automatically returns `fallback_to_llm: true` if screen state drifts.
- **Track 2 — 10-Step Branching Reflex Engine (`reflex_engine.py`)**: Executes up to 10 conditional steps (`on_match` / `on_mismatch`) locally using RAM micro-pixel probes (`CoreGraphics` / `gdi32.BitBlt` with DPI awareness / Linux `grim`/`scrot`), native OS OCR (**Apple Silicon ANE Vision**, **Windows WinRT OCR**, **Linux Tesseract**), and a **Human-Yield Watchdog** that pauses immediately when you touch your mouse or keyboard.
- **Universal MCP Server (`mcp_server.py`)**: 14 JSON-RPC 2.0 stdio tools with standard MCP `annotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`) plus `--openai-tools` schema export for DeepSeek/OpenAI function calling.

## Real-World Benchmarks (M1 Mac mini 8GB)

| Operation | Latency | Focus Stolen? | LLM Calls |
|---|---|---|---|
| `reflex_status` (File-IPC health check) | **0 ms** | No | 0 |
| `reflex_bg_windows` (12 open windows) | **162 ms** | No | 0 |
| `reflex_bg_see` (AX tree + `state_id` preflight) | **270 ms** | No | 0 |
| `reflex_bg_type` (337 chars + Return in background Terminal) | **1,579 ms** | **No (`background`)** | 0 |
| **Full End-to-End Background Flow (Discover → Inspect → Type → Execute)** | **2.01 s** | **No** | **1** |
| Core Test Suite (7 adversarial reflex tests) | **49.5 ms** | N/A | 0 |

## Architecture (MVC + Event-Driven + SOLID)

```text
[ AI Client: Antigravity / VS Code Copilot / Codex / Claude / DeepSeek ]
                         │  MCP JSON-RPC 2.0 (stdio)
                         ▼
      MCPServerView  (View / Protocol Adapter — mcp_server.py)
                         │  IPCTransport Protocol (DIP)
                         ▼
     FileIPCWatcher  (Event-Driven Daemon — ipc_watcher.py + events.py)
                         │  TurboEvent / CommandRequest (Models — models.py)
                         ▼
     TurboController (MVC Controller — controller.py)
        ├── Track 0: Chrome CDP Single-Conn Batch (cdp_track0.py)
        ├── Track 1: Zero-LLM Compiled Skills (skill_runner.py)
        └── Track 2: 10-Step Branching Reflex + OS Probes (reflex_engine.py + cua.py)
```

## Quick Start (30 Seconds)

### 1. Clone & Install (Zero External Dependencies)
```bash
git clone <your-repo-url>
cd reflex-mcp
pip install -e .
```

### 2. Register with Your AI Clients (1 Command)
Automatically merges `freefall` (`reflex-mcp`) into installed clients (Antigravity, VS Code GitHub Copilot, Codex CLI, Cursor, Claude Code) while preserving existing configs and creating `.bak` backups:

```bash
python3 mcp_configs/install_global_mcp.py
```

Or export OpenAI / DeepSeek function-calling schemas directly:
```bash
reflex-mcp --openai-tools
```

### 3. Start the Background Daemon
```bash
reflex-daemon
```
*(Optional on macOS/Windows: install `cua-driver` separately for zero-focus-steal background window control.)*

## Platform Support Matrix

| Platform | Status | Pixel Probe | Native OCR | Human-Yield | CI Target |
|---|---|---|---|---|---|
| **macOS (Apple Silicon / Intel)** | Live-verified (M1 Mac mini) | CoreGraphics RAM / `screencapture` | Apple Silicon ANE (`fast_ocr.swift`) | `CGEventSource` | `macos-latest` |
| **Windows 10/11** | Ready (DPI-aware Win32/WinRT) | `gdi32.BitBlt` (`SetProcessDpiAwareness`) | WinRT `Windows.Media.Ocr` (`fast_ocr_win.ps1`) | `GetLastInputInfo` | `windows-latest` |
| **Linux (Wayland / X11)** | Ready (CDP + Skills + MCP) | `grim` / `import` / `maim` / `scrot` | `tesseract` CLI | `xprintidle` | `ubuntu-latest` |

On Windows, run the built-in smoke test after cloning:
```powershell
powershell -ExecutionPolicy Bypass -File scripts\test_windows_smoke.ps1
```

## Running Tests

```bash
PYTHONPATH=src python3 tests/test_v5_reflex.py
PYTHONPATH=src python3 tests/test_universal_mcp.py
PYTHONPATH=src python3 tests/test_cross_platform.py
```

## Safety & Non-Goals

- **Not for competitive online games**: Kernel-level anti-cheat systems (e.g., EAC, Riot Vanguard) block synthetic input and may ban accounts. Use strictly for desktop productivity, browser automation, and testing your own apps.
- **Reconciliation Guard**: Timed-out mutating actions return `UNCERTAIN` and refuse blind retries until a fresh `reflex_bg_see` observation is taken.

## License & Attribution

Licensed under the **MIT License** — see [`LICENSE`](./LICENSE) and [`NOTICE.md`](./NOTICE.md).  
Designed as a standalone Reflex & Universal MCP layer compatible with Freefall (MIT) and `cua-driver`.
