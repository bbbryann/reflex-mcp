"""Idempotent universal MCP installer for Reflex MCP (`reflex-install`).

Safely merges the `reflex-mcp` MCP server entry into installed AI clients
without overwriting existing MCP servers or settings (creates `.bak` backups).

Supports:
  - Google Antigravity (~/.gemini/config/mcp_config.json & ~/.gemini/antigravity/mcp_config.json)
  - VS Code GitHub Copilot (macOS/Linux/Windows global mcp.json)
  - OpenAI Codex CLI (~/.codex/config.toml)
  - Cursor (~/.cursor/mcp.json)
  - Claude Code (~/.claude.json)
  - Meta Muse Code CLI (~/.config/muse/settings.json)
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


def detect_mcp_command(override: str | None = None) -> tuple[str, list[str]]:
    """Return (command, args) guaranteed to point to a real executable.

    Never writes a nonexistent binary path into client configs: falls back to
    `(sys.executable, ['-m', 'reflex_mcp.mcp_server'])` when no wrapper is found.
    """
    if override:
        return override, []
    system = platform.system()
    if system == "Windows":
        found_exe = shutil.which("reflex-mcp.exe") or shutil.which("reflex-mcp.cmd") or shutil.which("reflex-mcp")
        if found_exe and Path(found_exe).is_file():
            return found_exe, []
        repo_cmd = Path(__file__).resolve().parents[2] / "bin" / "reflex-mcp.cmd"
        if repo_cmd.is_file():
            return str(repo_cmd), []
        return sys.executable, ["-m", "reflex_mcp.mcp_server"]

    # macOS / Linux: prefer absolute path so GUI apps (e.g. Antigravity from Dock) never hit PATH bugs
    found = shutil.which("reflex-mcp")
    if found and Path(found).is_file():
        return str(Path(found).resolve()), []
    local_bin = Path.home() / ".local" / "bin" / "reflex-mcp"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin), []
    return sys.executable, ["-m", "reflex_mcp.mcp_server"]


def _format_toml_array(items: list[str]) -> str:
    escaped = [s.replace("\\", "\\\\").replace('"', '\\"') for s in items]
    return "[" + ", ".join(f'"{s}"' for s in escaped) + "]"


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

    if section.get("reflex-mcp") == entry:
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


def merge_codex_toml(
    path: Path,
    command: str,
    args: list[str] | None = None,
    dry_run: bool = False,
) -> str:
    header = "[mcp_servers.reflex_mcp]"
    escaped_cmd = command.replace("\\", "\\\\").replace('"', '\\"')
    args_str = _format_toml_array(list(args or []))
    block = f'{header}\ncommand = "{escaped_cmd}"\nargs = {args_str}\n'

    existed = path.exists()
    text = path.read_text(encoding="utf-8") if existed else ""

    if header in text:
        lines = text.splitlines()
        out: list[str] = []
        i = 0
        changed = False
        while i < len(lines):
            if lines[i].strip() == header:
                new_section = [header, f'command = "{escaped_cmd}"', f"args = {args_str}"]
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


def install_all(
    home: Path,
    command: str,
    args: list[str] | None = None,
    dry_run: bool = False,
    only_existing_apps: bool = False,
) -> list[dict[str, str]]:
    cmd_args = list(args or [])
    results: list[dict[str, str]] = []
    std_entry: dict[str, Any] = {"command": command, "args": cmd_args}
    vscode_entry: dict[str, Any] = {"type": "stdio", "command": command, "args": cmd_args}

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

    # 2. VS Code GitHub Copilot
    vscode_path = get_vscode_global_mcp_path(home)
    if not only_existing_apps or vscode_path.parent.exists():
        status = merge_json_mcp(vscode_path, "servers", vscode_entry, dry_run=dry_run)
        results.append({"target": "VS Code Copilot", "path": str(vscode_path), "status": status})

    # 3. OpenAI Codex CLI
    codex_path = home / ".codex" / "config.toml"
    if not only_existing_apps or codex_path.parent.exists():
        status = merge_codex_toml(codex_path, command, args=cmd_args, dry_run=dry_run)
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Register Reflex MCP (reflex-mcp) in local AI MCP configs.")
    parser.add_argument("--home", type=Path, default=Path.home(), help="Target user home directory")
    parser.add_argument("--command", type=str, default=None, help="Override path to reflex-mcp executable")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without writing files")
    parser.add_argument("--all", action="store_true", help="Create configs even for apps not currently installed")
    args = parser.parse_args(argv)

    cmd, cmd_args = detect_mcp_command(args.command)
    results = install_all(args.home, cmd, args=cmd_args, dry_run=args.dry_run, only_existing_apps=not args.all)
    print(json.dumps({
        "command": cmd,
        "args": cmd_args,
        "dry_run": args.dry_run,
        "results": results,
        "next_step": "Restart your AI client and run `reflex doctor` to verify.",
    }, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
