#!/usr/bin/env python3
"""Backward-compatible wrapper around `reflex_mcp.install` (`reflex-install`)."""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from reflex_mcp.install import (  # noqa: E402,F401
    detect_mcp_command,
    get_vscode_global_mcp_path,
    install_all,
    main,
    merge_codex_toml,
    merge_json_mcp,
)


def detect_ff_mcp_command(override: str | None = None) -> str:
    cmd, _ = detect_mcp_command(override)
    return cmd


if __name__ == "__main__":
    raise SystemExit(main())
