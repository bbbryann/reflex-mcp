#!/usr/bin/env python3
"""
Idempotent universal MCP installer for Reflex MCP (reflex-mcp).
Safely merges the 'reflex-mcp' MCP server entry into installed AI clients
without overwriting existing MCP servers or settings.

Supports:
  - Google Antigravity (~/.gemini/config/mcp_config.json & ~/.gemini/antigravity/mcp_config.json)
  - VS Code GitHub Copilot / Copilot Premium (macOS/Linux/Windows global mcp.json)
  - OpenAI Codex CLI (~/.codex/config.toml)
  - Cursor (~/.cursor/mcp.json)
  - Claude Code (~/.claude.json)
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sys
from pathlib import Path
from typing import Any


def detect_ff_mcp_command(override: str | None = None) -> str:
    if override:
        return override
    system = platform.system()
    if system == "Windows":
        repo_cmd = Path(__file__).resolve().parent.parent / "bin" / "reflex-mcp.cmd"
        if repo_cmd.exists():
            return str(repo_cmd)
        found = shutil.which("reflex-mcp.cmd") or shutil.which("reflex-mcp")
        return found or str(repo_cmd)
    # macOS / Linux: prefer absolute path so GUI apps (e.g. Antigravity from Dock) never hit PATH bugs
    candidates = [
        Path.home() / ".local" / "bin" / "reflex-mcp",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    found = shutil.which("reflex-mcp")
    return found or str(candidates[0])


def merge_json_mcp(
    path: Path,
    root_key: str,
    entry: dict[str, Any],
    dry_run: bool = False,
) -> str:
    existed = path.exists()
    data: dict[str, Any] = {}
    if existed:
        raw = path.read_text(encoding="utf-8").strip()
        if raw:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError(f"{path} root is not a JSON object")

    section = data.get(root_key)
    if section is None:
        section = {}
        data[root_key] = section
    elif not isinstance(section, dict):
        raise ValueError(f"{path}['{root_key}'] is not a JSON object")

    already_same = section.get("reflex-mcp") == entry
    if already_same:
        return "unchanged"

    section["reflex-mcp"] = entry
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        if existed:
            backup = path.with_suffix(path.suffix + ".bak")
            if not backup.exists():
                shutil.copy2(path, backup)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return "updated" if existed else "created"


def merge_codex_toml(path: Path, command: str, dry_run: bool = False) -> str:
    header = "[mcp_servers.reflex_mcp]"
    escaped_cmd = command.replace("\\", "\\\\").replace('"', '\\"')
    block = f'{header}\ncommand = "{escaped_cmd}"\nargs = []\n'

    existed = path.exists()
    text = path.read_text(encoding="utf-8") if existed else ""

    if header in text:
        lines = text.splitlines()
        out: list[str] = []
        i = 0
        changed = False
        while i < len(lines):
            if lines[i].strip() == header:
                new_section = [header, f'command = "{escaped_cmd}"', "args = []"]
                j = i + 1
                while j < len(lines) and not lines[j].strip().startswith("["):
                    j += 1
                old_section = [ln for ln in lines[i:j] if ln.strip()]
                if old_section != new_section:
                    changed = True
                out.extend(new_section)
                out.append("")
                i = j
            else:
                out.append(lines[i])
                i += 1
        if not changed:
            return "unchanged"
        new_text = "\n".join(out).rstrip() + "\n"
    else:
        sep = "\n\n" if text.strip() else ""
        new_text = (text.rstrip() + sep + block) if text.strip() else block

    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        if existed:
            backup = path.with_suffix(path.suffix + ".bak")
            if not backup.exists():
                shutil.copy2(path, backup)
        path.write_text(new_text, encoding="utf-8")
    return "updated" if existed else "created"


def get_vscode_global_mcp_path(home: Path) -> Path:
    system = platform.system()
    if system == "Darwin":
        return home / "Library" / "Application Support" / "Code" / "User" / "mcp.json"
    if system == "Windows":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else home / "AppData" / "Roaming"
        return base / "Code" / "User" / "mcp.json"
    return home / ".config" / "Code" / "User" / "mcp.json"


def install_all(home: Path, command: str, dry_run: bool = False, only_existing_apps: bool = False) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    std_entry = {"command": command, "args": []}
    vscode_entry = {"type": "stdio", "command": command, "args": []}

    # 1. Antigravity (both current ~/.gemini/config and legacy ~/.gemini/antigravity)
    ag_targets = [
        ("Antigravity (global)", home / ".gemini" / "config" / "mcp_config.json", True),
        ("Antigravity (legacy)", home / ".gemini" / "antigravity" / "mcp_config.json", (home / ".gemini" / "antigravity").exists()),
    ]
    for label, path, should_run in ag_targets:
        if not should_run:
            continue
        status = merge_json_mcp(path, "mcpServers", std_entry, dry_run=dry_run)
        results.append({"target": label, "path": str(path), "status": status})

    # 2. VS Code GitHub Copilot / Copilot Premium
    vscode_path = get_vscode_global_mcp_path(home)
    if not only_existing_apps or vscode_path.parent.exists():
        status = merge_json_mcp(vscode_path, "servers", vscode_entry, dry_run=dry_run)
        results.append({"target": "VS Code Copilot", "path": str(vscode_path), "status": status})

    # 3. OpenAI Codex CLI
    codex_path = home / ".codex" / "config.toml"
    if not only_existing_apps or codex_path.parent.exists():
        status = merge_codex_toml(codex_path, command, dry_run=dry_run)
        results.append({"target": "Codex CLI", "path": str(codex_path), "status": status})

    # 4. Cursor
    cursor_path = home / ".cursor" / "mcp.json"
    if not only_existing_apps or cursor_path.parent.exists():
        status = merge_json_mcp(cursor_path, "mcpServers", std_entry, dry_run=dry_run)
        results.append({"target": "Cursor", "path": str(cursor_path), "status": status})

    # 5. Claude Code
    claude_path = home / ".claude.json"
    if not only_existing_apps or claude_path.exists():
        status = merge_json_mcp(claude_path, "mcpServers", std_entry, dry_run=dry_run)
        results.append({"target": "Claude Code", "path": str(claude_path), "status": status})

    # 6. Meta Muse Code CLI (~/.config/muse/settings.json)
    muse_path = home / ".config" / "muse" / "settings.json"
    if not only_existing_apps or muse_path.parent.exists():
        status = merge_json_mcp(muse_path, "mcpServers", std_entry, dry_run=dry_run)
        results.append({"target": "Muse Code CLI", "path": str(muse_path), "status": status})

    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Register Reflex MCP (reflex-mcp) in local AI MCP configs.")
    parser.add_argument("--home", type=Path, default=Path.home(), help="Target user home directory")
    parser.add_argument("--command", type=str, default=None, help="Override path to reflex-mcp executable")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without writing files")
    parser.add_argument("--all", action="store_true", help="Create configs even for apps not currently installed")
    args = parser.parse_args()

    cmd = detect_ff_mcp_command(args.command)
    results = install_all(args.home, cmd, dry_run=args.dry_run, only_existing_apps=not args.all)
    print(json.dumps({"command": cmd, "dry_run": args.dry_run, "results": results}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
