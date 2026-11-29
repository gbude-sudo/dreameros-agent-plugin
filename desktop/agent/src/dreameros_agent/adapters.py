"""Vendor-native DreamerOS configuration adapters."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .managed_files import ManagedFileError, atomic_write, render_owned_block, update_json_entry


LOCAL_MCP_URL = "http://127.0.0.1:18765/mcp"
MCP_URL = LOCAL_MCP_URL
CLAUDE_MCP_ENTRY = {"url": LOCAL_MCP_URL}
CURSOR_MCP_ENTRY = {"url": LOCAL_MCP_URL}


def local_mcp_url(relay_secret: str | None = None) -> str:
    """The relay address an AI tool is configured with.

    With a relay secret the address ends in /<secret>. The secret is not the
    member's token: it never leaves this machine, and the relay does not send
    it to the gateway.
    """
    return f"{LOCAL_MCP_URL}/{relay_secret}" if relay_secret else LOCAL_MCP_URL


def _is_own_local_url(url) -> bool:
    """A plain or secret relay address written by this agent."""
    if not isinstance(url, str):
        return False
    if url == LOCAL_MCP_URL:
        return True
    tail = url[len(LOCAL_MCP_URL) + 1:] if url.startswith(LOCAL_MCP_URL + "/") else ""
    return len(tail) == 48 and all(c in "0123456789abcdef" for c in tail)


LEGACY_REMOTE_ENTRIES = (
    {"url": "https://mcp.dreameros.app/mcp"},
    {"url": "https://mcp.dreameros.app/mcp/"},
    {"command": "npx", "args": ["-y", "mcp-remote", "https://mcp.dreameros.app/mcp/"]},
)


@dataclass(frozen=True)
class AdapterResult:
    vendor: str
    detected: bool
    changed: bool
    state: str


class JsonMcpAdapter:
    def __init__(self, vendor: str, path: Path, detect_root: Path, entry: dict):
        self.vendor = vendor
        self.path = path
        self.detect_root = detect_root
        self.entry = entry

    def detect(self) -> bool:
        return self.detect_root.exists() or self.path.exists()

    def repair(self, backup_dir: Path) -> AdapterResult:
        if not self.detect():
            return AdapterResult(self.vendor, False, False, "absent")
        changed = update_json_entry(
            self.path,
            "mcpServers",
            "dreameros",
            self.entry,
            backup_dir,
            replace_values=LEGACY_REMOTE_ENTRIES + self._own_previous_entry(),
        )
        return AdapterResult(self.vendor, True, changed, "configured")


    def _own_previous_entry(self) -> tuple[dict, ...]:
        """The current entry, when it is an older relay address this agent wrote."""
        try:
            current = json.loads(self.path.read_text(encoding="utf-8-sig"))["mcpServers"]["dreameros"]
        except (OSError, ValueError, KeyError, TypeError):
            return ()
        if isinstance(current, dict) and set(current) == {"url"} and _is_own_local_url(current["url"]):
            return (current,)
        return ()


class CodexAdapter:
    MARKER = "DREAMEROS-MCP"
    PAYLOAD = f"""[mcp_servers.dreameros]
enabled = true
url = "{LOCAL_MCP_URL}"
required = false
default_tools_approval_mode = "approve\""""

    def __init__(self, path: Path, detect_root: Path, url: str = LOCAL_MCP_URL):
        self.vendor = "codex"
        self.path = path
        self.detect_root = detect_root
        self.url = url
        self.PAYLOAD = type(self).PAYLOAD.replace(f'url = "{LOCAL_MCP_URL}"', f'url = "{url}"')

    def detect(self) -> bool:
        return self.detect_root.exists() or self.path.exists()

    def repair(self, backup_dir: Path) -> AdapterResult:
        if not self.detect():
            return AdapterResult(self.vendor, False, False, "absent")
        existing = self.path.read_text(encoding="utf-8-sig") if self.path.exists() else ""
        if "[mcp_servers.dreameros]" in existing and f"# BEGIN {self.MARKER}" not in existing:
            import tomllib

            try:
                parsed = tomllib.loads(existing)
            except tomllib.TOMLDecodeError as exc:
                raise ManagedFileError("refusing malformed Codex TOML") from exc
            current = parsed.get("mcp_servers", {}).get("dreameros", {})
            raw_url = current.get("url", "")
            raw_url = raw_url if isinstance(raw_url, str) else ""
            current_url = raw_url.rstrip("/")
            if raw_url == self.url:
                return AdapterResult(self.vendor, True, False, "configured")
            if _is_own_local_url(current_url):
                # An unmarked block that already points at this relay. Change
                # the url line only. Every other key the user put in the
                # block (timeouts, env) stays as it is.
                lines = existing.splitlines(keepends=True)
                output, in_block, replaced = [], False, False
                for line in lines:
                    stripped = line.strip()
                    if stripped == "[mcp_servers.dreameros]":
                        in_block = True
                    elif in_block and stripped.startswith("["):
                        in_block = False
                    if in_block and not replaced and stripped.split("=", 1)[0].strip() == "url" and "=" in stripped:
                        ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
                        indent = line[: len(line) - len(line.lstrip())]
                        output.append(f'{indent}url = "{self.url}"{ending}')
                        replaced = True
                        continue
                    output.append(line)
                if not replaced:
                    raise ManagedFileError("refusing to rewrite a Codex DreamerOS entry with no plain url line")
                atomic_write(self.path, "".join(output).encode("utf-8"), backup_dir)
                return AdapterResult(self.vendor, True, True, "configured")
            if current_url == "https://mcp.dreameros.app/mcp":
                start = existing.index("[mcp_servers.dreameros]")
                # The legacy stanza is owned by DreamerOS but unmarked. Replace only
                # its known keys and preserve all other TOML bytes.
                lines = existing.splitlines(keepends=True)
                output, in_block = [], False
                for line in lines:
                    stripped = line.strip()
                    if stripped == "[mcp_servers.dreameros]":
                        in_block = True
                        output.extend((f"# BEGIN {self.MARKER}\n", self.PAYLOAD.rstrip() + "\n", f"# END {self.MARKER}\n"))
                        continue
                    if in_block and stripped.startswith("["):
                        in_block = False
                    if not in_block:
                        output.append(line)
                rendered = "".join(output)
                atomic_write(self.path, rendered.encode("utf-8"), backup_dir)
                return AdapterResult(self.vendor, True, True, "configured")
            raise ManagedFileError("refusing to replace unmanaged Codex DreamerOS entry")
        rendered = render_owned_block(existing, self.PAYLOAD, self.MARKER)
        changed = rendered != existing
        if changed:
            atomic_write(self.path, rendered.encode("utf-8"), backup_dir)
        return AdapterResult(self.vendor, True, changed, "configured")


def default_adapters(home: Path, appdata: Path | None = None, *, system: str | None = None, relay_secret: str | None = None) -> list:
    import platform

    family = (system or platform.system()).lower()
    if family == "windows":
        claude_path = (appdata or home / "AppData" / "Roaming") / "Claude" / "claude_desktop_config.json"
    elif family == "darwin":
        claude_path = home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    else:
        claude_path = home / ".config" / "Claude" / "claude_desktop_config.json"
    url = local_mcp_url(relay_secret)
    return [
        JsonMcpAdapter(
            "claude",
            claude_path,
            home / ".claude",
            {"url": url},
        ),
        CodexAdapter(home / ".codex" / "config.toml", home / ".codex", url),
        JsonMcpAdapter(
            "cursor",
            home / ".cursor" / "mcp.json",
            home / ".cursor",
            {"url": url},
        ),
    ]
