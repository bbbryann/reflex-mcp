# Copyright & Attribution Notice

This repository builds upon **Freefall** (`https://github.com/walidboulanouar/freefall`),
licensed under the **MIT License** (`Copyright (c) 2026 Freefall contributors`).
The original MIT License and copyright notice are preserved verbatim in [`LICENSE`](./LICENSE).

## Additions & Modifications (`v5.0-reflex` & Universal MCP)

The following modules and cross-platform additions are also provided under the MIT License:
- `src/freefall/turbo/reflex_engine.py` — Track 2 10-step branching reflex engine, human-yield watchdog, micro-pixel probes, and native OS OCR bridge.
- `src/freefall/turbo/skill_runner.py` — Track 1 zero-LLM compiled skill store and replay engine.
- `src/freefall/turbo/cdp_track0.py` — Track 0 zero-dependency RFC6455 Chrome DevTools Protocol batch client.
- `src/freefall/turbo/mcp_server.py` — Universal zero-dependency MCP JSON-RPC 2.0 server & OpenAI/DeepSeek tool exporter.
- `src/freefall/turbo/fast_ocr.swift` & `src/freefall/turbo/fast_ocr_win.ps1` — Native Apple Silicon ANE Vision & Windows WinRT OCR helpers.
- `src/freefall/turbo/build_mono_cursor.py` — Monochrome `cua.cursor-theme/2` generator with CPU rollback guard.
- `mcp_configs/install_global_mcp.py` — Idempotent cross-platform MCP client installer.

## Third-Party Runtime Dependencies (Not Bundled)
- **Cua Driver** (`cua-driver`) is an optional external runtime installed separately by the user and is not redistributed in this repository.
