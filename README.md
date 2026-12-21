# Reflex MCP

**Stop letting AI agents steal your mouse — or burn millions of tokens repeating clicks you already taught them.**

`Python 3.11+` · `0 External Dependencies` · `Optional Rust cua-driver` · `macOS / Windows / Linux` · `MIT`

![Reflex MCP — Background Desktop & Browser Automation Without Stealing Focus](assets/banner.jpg)

A **local-first, zero-dependency desktop & browser MCP server** for **Claude Code, VS Code Copilot, Cursor, Codex CLI, Antigravity, Muse, and DeepSeek / OpenAI APIs**.

## The Problem (and the Fix)

Browser MCP servers return full page trees to your LLM on every step. Desktop vision agents seize your cursor and interrupt your work. **Reflex MCP** splits execution across 3 local tracks so your mouse stays yours and repeat workflows cost **0 LLM tokens**:

| | **Reflex MCP** | Screenshot / Vision Agents | Browser-Only MCP |
|---|---|---|---|
| **Steals mouse or focus?** | **No** (background) | Usually yes | Browser tab only |
| **Repeat workflow cost** | **0 LLM tokens** (`skill_runner`) | Vision tokens every run | Re-plans every step |
| **Local conditional branching** | **10 steps** (`on_match` / `on_mismatch`) | 1 LLM round-trip / step | Manual |
| **External Python dependencies** | **0** (stdlib only) | Heavy (Playwright, Pillow) | Node / browser stack |
| **Desktop apps + Chrome CDP** | **Both** | Desktop (slow) | Browser only |
| **Human-Yield & stale-click guard** | **Yes** (`UNCERTAIN` + auto-pause) | Rare | Varies |

## 30-Second Quick Start

```bash
git clone https://github.com/bbbryann/reflex-mcp.git && cd reflex-mcp
pip install -e .
python3 mcp_configs/install_global_mcp.py   # auto-merges into all installed AI clients (.bak backups)
reflex-daemon
```

Need OpenAI / DeepSeek function-calling schemas instead of MCP?
```bash
reflex-mcp --openai-tools
```

*(Optional on macOS/Windows: install the Rust **`cua-driver`** binary separately for zero-focus-steal background window control. Per-client snippets: [`mcp_configs/README_UNIVERSAL_AI.md`](./mcp_configs/README_UNIVERSAL_AI.md).)*

## How It Works (3-Track Local Engine)

- **Track 0 — Chrome CDP Batching (`cdp_track0.py`)**: Pure-stdlib RFC6455 WebSocket client running multi-step DOM batches over one localhost connection (**2–15 ms/step**).
- **Track 1 — Zero-LLM Compiled Skills (`skill_runner.py`)**: Save any validated flow to `~/.reflex-mcp/skills/<name>.json` with `{{var}}` templates. Replay at **0 LLM tokens**; returns `fallback_to_llm: true` automatically if the screen drifts.
- **Track 2 — 10-Step Branching Reflex (`reflex_engine.py`)**: Conditional local execution using RAM micro-pixel probes (`CoreGraphics` / DPI-aware `gdi32.BitBlt` / Linux `grim`·`import`·`maim`·`scrot`), native OS OCR (**Apple Silicon ANE** `fast_ocr.swift` / **Windows WinRT** `fast_ocr_win.ps1` / **Linux Tesseract**), and a **Human-Yield Watchdog** that pauses immediately when you move your mouse or type.
- **Universal MCP Server (`mcp_server.py`)**: 14 JSON-RPC 2.0 stdio tools with standard MCP `annotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`).

## Why Python stdlib + Optional Rust?

`reflex-mcp` keeps its orchestration layer in **pure Python stdlib** so anyone installs it in 2 seconds with zero compilation or dependency conflicts. Low-level window driving delegates to the optional **Rust `cua-driver`**, and OCR runs directly on native OS accelerators (**Apple Silicon ANE** / **WinRT**).

## Benchmarks (M1 Mac mini 8GB)

| Operation | Latency | Focus Stolen? | LLM Calls |
|---|---|---|---|
| `reflex_status` (File-IPC health check) | **0 ms** | No | 0 |
| `reflex_bg_windows` (12 open windows) | **162 ms** | No | 0 |
| `reflex_bg_see` (AX tree + `state_id` preflight) | **270 ms** | No | 0 |
| `reflex_bg_type` (337 chars + Return in background Terminal) | **1,579 ms** | **No** | 0 |
| **End-to-End Background Flow** | **2.01 s** | **No** | **1** |

## Platform Matrix

| OS | Pixel Probe | Native OCR | Human-Yield | Status |
|---|---|---|---|---|
| **macOS** (Apple Silicon / Intel) | CoreGraphics RAM / `screencapture` | Apple Silicon ANE (`fast_ocr.swift`) | `CGEventSource` | Live-verified |
| **Windows 10/11** | `gdi32.BitBlt` (DPI-aware) | WinRT `Windows.Media.Ocr` | `GetLastInputInfo` | CI-verified |
| **Linux** (Wayland / X11) | `grim` / `import` / `maim` / `scrot` | `tesseract` | `xprintidle` | CI-verified |

## Tests & Safety

```bash
PYTHONPATH=src python3 tests/test_v5_reflex.py
PYTHONPATH=src python3 tests/test_universal_mcp.py
PYTHONPATH=src python3 tests/test_cross_platform.py
```

- **Not for competitive online games** (anti-cheat systems block synthetic input).
- **No blind retries**: Timed-out mutating actions return `UNCERTAIN` until re-observed via `reflex_bg_see`.

## Acknowledgments

Thanks to the open-source communities behind **`cua-driver`** (optional background window driver), **Tesseract OCR**, the **Model Context Protocol (MCP)**, and **Freefall (MIT)**.

## License

**MIT License** — see [`LICENSE`](./LICENSE) and [`NOTICE.md`](./NOTICE.md).
