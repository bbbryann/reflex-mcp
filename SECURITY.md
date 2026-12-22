# Security Policy

## Local-First Architecture

Reflex MCP is built to keep all screen data, credentials, and desktop control strictly on your own machine:

- **Loopback & local disk only**: File-IPC uses `~/.reflex-mcp/inbox` and `outbox`. Chrome CDP (`cdp_track0.py`) connects exclusively to local `ws://` endpoints on `127.0.0.1`.
- **Zero outbound network & zero telemetry**: No analytics, phone-home pings, or cloud relays are built into `reflex-mcp`.
- **No blind retries (`UNCERTAIN` guard)**: Timed-out mutating actions return `UNCERTAIN` and block further mutations on the target window until re-observed with `reflex_bg_see`.
- **Human-Yield Watchdog**: Local branching plans pause immediately when human mouse or keyboard input is detected.
- **Bounded storage & safe skill names**: Compiled skill names are strictly validated (`^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$`) with a hard cap (`MAX_SKILLS=64`) to prevent path traversal and unbounded growth. Event logs auto-rotate at 32 KB.

## Supported Versions

| Version | Supported |
| --- | --- |
| `1.1.x` | Yes |
| `< 1.1.0` | No — please upgrade |

## Reporting a Vulnerability

Please report security issues privately through **GitHub Security Advisories** (`Security` tab -> `Report a vulnerability`) or open a non-sensitive report on [GitHub Issues](https://github.com/bbbryann/reflex-mcp/issues). Do not include secrets, tokens, or personal screenshots in public reports.
