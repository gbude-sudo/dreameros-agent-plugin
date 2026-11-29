# DreamerOS Desktop Agent

The desktop agent is a per-user lifecycle manager and a loopback MCP proxy for
Claude, Codex, and Cursor. Release targets are Windows x86_64, macOS arm64, and
Linux x86_64.

Vendor configuration contains one URL only:

```text
http://127.0.0.1:18765/mcp
```

OAuth access and refresh tokens are stored only in Windows Credential Manager,
macOS Keychain, or Linux Secret Service. The agent fails closed if the platform
vault is unavailable. It never puts a bearer token in a vendor config or local
state file.

## Commands

- `dreameros-agent install` installs per-user autostart, repairs detected clients,
  and starts browser OAuth when no token exists.
- `dreameros-agent connect` performs OAuth discovery, public DCR, S256 PKCE,
  loopback callback validation, token exchange, and installation registration.
- `dreameros-agent run [--once]` runs repair, proxy, refresh, and heartbeat.
- `dreameros-agent status`, `repair`, `update`, `rollback`, and `sign-out` provide
  bounded lifecycle operations.

Desktop updates are disabled by default. The explicit command requires
`DREAMEROS_AGENT_UPDATE_ENABLED=true`. Automatic checks also require
`DREAMEROS_AGENT_AUTO_UPDATE=true`. Do not enable either before signed-release
and clean-machine recovery tests pass.

The Linux package adds `DreamerOS Agent Setup` to the application menu. It does
not start setup for other users. The signed-in user chooses that entry or runs
`dreameros-agent install`.

The proxy binds only `127.0.0.1:18765`, exposes `/health`, forwards `/mcp` to
`https://mcp.dreameros.app/mcp`, and injects the vault bearer plus the
`X-DreamerOS-Installation` UUID. It does not log request bodies or headers.
The relay answers only requests whose `Host` is `127.0.0.1` or `localhost` on
its own port and that carry no `Origin` header, so a web page cannot call it.

Each install makes one relay secret and keeps it in the credential vault. The
agent writes the relay address with that secret (`/mcp/<secret>`) into the
Claude, Codex and Cursor settings it manages, and the relay serves no other
MCP address. The secret is not the member's token. It stays on this machine;
the relay does not send it to the gateway. If the vault cannot be read or
written, the relay keeps the plain `/mcp` address.

What the secret does not stop: a program that runs as the signed-in user can
read those settings files and call the relay. The secret keeps out other
operating-system users and programs that cannot read the user's files. The
vault protects the bearer bytes; it does not isolate same-user callers.

Known gap: if the vault fails on a later start, the agent falls back to the
plain address and rewrites the managed settings to match. An AI tool that is
already open keeps the secret address and gets `404` until it is restarted.

After an update that first adds the secret, an AI tool that is already open
still has the old address and gets `403` until it is restarted.

## Local checks

```text
python -m pip install -e desktop/agent
python -m unittest discover -s desktop/agent/tests -v
```

Stable updates require an Ed25519-signed release manifest and a matching
SHA-256. Windows checks Authenticode. macOS checks package signing and
Gatekeeper. Linux checks the `dpkg-sig` identity named by the signed manifest.
Unsigned or mismatched stable releases are refused.
