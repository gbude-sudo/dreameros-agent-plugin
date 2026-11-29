from __future__ import annotations

import base64
import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from dreameros_agent.adapters import (
    CLAUDE_MCP_ENTRY,
    CodexAdapter,
    CURSOR_MCP_ENTRY,
    JsonMcpAdapter,
    LOCAL_MCP_URL,
)
from dreameros_agent.heartbeat import ClientHeartbeat, build_heartbeat
from dreameros_agent.autostart import render_autostart
from dreameros_agent.bootpack import install_bootpack
from dreameros_agent.cli import _gateway_connected, _needs_connect, _restore_vault, command_connect
from dreameros_agent.gateway import GatewayClient, GatewayError
from dreameros_agent.managed_files import ManagedFileError, render_owned_block
from dreameros_agent.oauth_client import OAuthDiscovery, authorization_url, registration_payload
from dreameros_agent.pkce import challenge_s256, new_state, new_verifier, state_matches
from dreameros_agent.release_manifest import ManifestVerificationError, verify_manifest
from dreameros_agent.platform_paths import paths_for
from dreameros_agent.proxy import ProxyServer
from dreameros_agent.runtime import AgentService, _newer_version
from dreameros_agent.state import LocalState
from dreameros_agent.updater import UpdateManager, artifact_key, select_artifact, verify_platform_signature
from dreameros_agent.vault import MacOSKeychainVault, default_vault


class DesktopAgentTests(unittest.TestCase):
    def test_connected_status_requires_a_gateway_connected_state(self):
        self.assertFalse(_gateway_connected(None))
        self.assertFalse(_gateway_connected("REGISTERED"))
        self.assertFalse(_gateway_connected("REVOKED"))
        self.assertTrue(_gateway_connected("CONNECTED"))
        self.assertTrue(_gateway_connected("HYDRATED"))
        self.assertTrue(_gateway_connected("RECEIPTED"))

    def test_install_reconnects_when_a_token_exists_without_registration(self):
        class Vault:
            def __init__(self, token): self.token = token
            def read(self, _name): return self.token

        with tempfile.TemporaryDirectory() as tmp:
            state = LocalState(Path(tmp) / "state.json")
            state.save({})
            self.assertTrue(_needs_connect(Vault("orphaned-token"), state))
            state.save({"installation_id": "registered"})
            self.assertFalse(_needs_connect(Vault("working-token"), state))

    def test_failed_reconnect_restores_every_prior_vault_value(self):
        class Vault:
            def __init__(self): self.values = {"access_token": "new"}
            def store(self, name, value): self.values[name] = value
            def delete(self, name): self.values.pop(name, None)

        vault = Vault()
        _restore_vault(vault, {
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "expires_at": "123",
        })
        self.assertEqual(vault.values, {
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "expires_at": "123",
        })

    def test_connect_restores_prior_credentials_after_http_failure(self):
        class Vault:
            def __init__(self):
                self.values = {
                    "access_token": "old-access",
                    "refresh_token": "old-refresh",
                    "expires_at": "123",
                }
            def read(self, name): return self.values.get(name)
            def store(self, name, value): self.values[name] = value
            def delete(self, name): self.values.pop(name, None)

        class OAuth:
            def __init__(self, _issuer, vault): self.vault = vault
            def connect(self, timeout):
                self.vault.store("access_token", "new-access")
                self.vault.store("refresh_token", "new-refresh")
                return "dros_client", object()
            def discover(self):
                return SimpleNamespace(issuer="https://mcp.dreameros.app", token_endpoint="https://mcp.dreameros.app/token")

        class Service:
            def __init__(self, *_args, **_kwargs): pass
            def repair(self): return False

        class Gateway:
            def __init__(self, _token): pass
            def register_installation(self, **_kwargs):
                raise httpx.ConnectError("offline")

        with tempfile.TemporaryDirectory() as tmp:
            vault = Vault()
            args = SimpleNamespace(
                home=tmp,
                appdata=None,
                backup_dir=None,
                system="Linux",
                timeout=1,
            )
            with patch("dreameros_agent.cli.default_vault", return_value=vault), \
                 patch("dreameros_agent.cli.OAuthClient", OAuth), \
                 patch("dreameros_agent.cli.AgentService", Service), \
                 patch("dreameros_agent.cli.GatewayClient", Gateway):
                self.assertEqual(command_connect(args), 2)
            self.assertEqual(vault.values, {
                "access_token": "old-access",
                "refresh_token": "old-refresh",
                "expires_at": "123",
            })

    def test_vendor_configs_use_local_proxy_and_never_embed_tokens(self):
        self.assertEqual(LOCAL_MCP_URL, "http://127.0.0.1:18765/mcp")
        rendered = json.dumps(
            {"claude": CLAUDE_MCP_ENTRY, "cursor": CURSOR_MCP_ENTRY},
            sort_keys=True,
        ).lower()
        self.assertIn(LOCAL_MCP_URL, rendered)
        self.assertNotIn("bearer", rendered)
        self.assertNotIn("token", rendered)

    def test_pkce_and_state(self):
        verifier = new_verifier()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertEqual(len(challenge_s256(verifier)), 43)
        state = new_state()
        self.assertTrue(state_matches(state, state))
        self.assertFalse(state_matches(state, state + "x"))
        with self.assertRaises(ValueError):
            challenge_s256("invalid")

    def test_version_floor_refuses_an_older_signed_release(self):
        from dreameros_agent.release_manifest import check_version_floor

        def manifest(version, minimum="0.1.0"):
            return {"agent": {"version": version}, "minimum_agent_version": minimum}

        check_version_floor(manifest("0.3.0"), "0.2.0")
        check_version_floor(manifest("0.2.0"), "0.2.0")
        check_version_floor(manifest("0.10.0"), "0.9.0")
        with self.assertRaises(ManifestVerificationError):
            check_version_floor(manifest("0.1.9"), "0.2.0")
        with self.assertRaises(ManifestVerificationError):
            check_version_floor(manifest("0.9.0"), "0.10.0")
        with self.assertRaises(ManifestVerificationError):
            check_version_floor(manifest("0.5.0", minimum="0.4.0"), "0.2.0")
        with self.assertRaises(ManifestVerificationError):
            check_version_floor(manifest("latest"), "0.2.0")

    def test_signed_manifest_rejects_tamper(self):
        private = Ed25519PrivateKey.generate()
        public = private.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        now = datetime.now(timezone.utc)
        payload = {
            "schema_version": "1.0",
            "release_id": "desktop-agent-0.1.0",
            "channel": "stable",
            "published_at": (now - timedelta(minutes=1)).isoformat(),
            "expires_at": (now + timedelta(days=1)).isoformat(),
            "signing_key_id": "test-key",
            "minimum_agent_version": "0.1.0",
            "agent": {},
            "bootpack": {},
        }
        raw = json.dumps(payload, separators=(",", ":")).encode()
        signature = base64.b64encode(private.sign(raw)).decode()
        keys = {"test-key": base64.b64encode(public).decode()}
        self.assertEqual(
            verify_manifest(raw, signature, keys, now=now)["release_id"],
            payload["release_id"],
        )
        with self.assertRaises(ManifestVerificationError):
            verify_manifest(raw + b" ", signature, keys, now=now)

    def test_owned_block_preserves_unrelated_text_and_is_idempotent(self):
        original = "user_setting = true\n"
        first = render_owned_block(original, "managed = true", "DREAMEROS")
        second = render_owned_block(first, "managed = true", "DREAMEROS")
        self.assertEqual(first, second)
        self.assertIn(original.strip(), first)
        with self.assertRaises(ManagedFileError):
            render_owned_block(first + "# BEGIN DREAMEROS\n", "x", "DREAMEROS")

    def test_json_adapter_refuses_malformed_and_preserves_unrelated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "mcp.json"
            config.write_text('{"theme":"dark"}', encoding="utf-8")
            adapter = JsonMcpAdapter("cursor", config, root, CURSOR_MCP_ENTRY)
            result = adapter.repair(root / "backups")
            self.assertTrue(result.changed)
            data = json.loads(config.read_text())
            self.assertEqual(data["theme"], "dark")
            self.assertEqual(data["mcpServers"]["dreameros"], CURSOR_MCP_ENTRY)
            self.assertFalse(adapter.repair(root / "backups").changed)
            config.write_text("{broken", encoding="utf-8")
            with self.assertRaises(ManagedFileError):
                adapter.repair(root / "backups")

    def test_json_adapter_refuses_unmanaged_dreameros_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "mcp.json"
            config.write_text(
                '{"mcpServers":{"dreameros":{"url":"https://other.invalid"}}}',
                encoding="utf-8",
            )
            adapter = JsonMcpAdapter("cursor", config, root, CURSOR_MCP_ENTRY)
            with self.assertRaises(ManagedFileError):
                adapter.repair(root / "backups")

    def test_codex_adapter_repairs_owned_block_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.toml"
            config.write_text('model = "local"\n', encoding="utf-8")
            adapter = CodexAdapter(config, root)
            self.assertTrue(adapter.repair(root / "backups").changed)
            text = config.read_text()
            self.assertIn('model = "local"', text)
            self.assertIn("[mcp_servers.dreameros]", text)
            self.assertFalse(adapter.repair(root / "backups").changed)

    def test_codex_adapter_migrates_known_remote_entry_without_duplication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.toml"
            config.write_text(
                '[mcp_servers.dreameros]\nurl = "https://mcp.dreameros.app/mcp"\n',
                encoding="utf-8",
            )
            adapter = CodexAdapter(config, root)
            self.assertTrue(adapter.repair(root / "backups").changed)
            self.assertEqual(config.read_text().count("[mcp_servers.dreameros]"), 1)
            self.assertIn(LOCAL_MCP_URL, config.read_text())

    def test_heartbeat_contains_no_local_identity_fields(self):
        payload = build_heartbeat(
            installation_id="test-installation",
            agent_version="0.1.0",
            architecture="x64",
            os_family="windows",
            boot_contract_version="1.0.0",
            manifest_schema_version="1.0.0",
            boot_pack_version="1.0.0",
            bootpack_sha256="b" * 64,
            adapters=[
                ClientHeartbeat(
                    vendor=vendor,
                    detected=vendor == "codex",
                    config_state="aligned" if vendor == "codex" else "missing",
                    mcp_state="connected" if vendor == "codex" else "disconnected",
                    managed_artifact_sha256="c" * 64 if vendor == "codex" else None,
                )
                for vendor in ("claude", "codex", "cursor")
            ],
            event="repair",
            repair_result="repaired",
        )
        flat = json.dumps(payload).lower()
        for forbidden in ("username", "hostname", "absolute_path", "token", "secret"):
            self.assertNotIn(forbidden, flat)
        self.assertEqual(
            {item["vendor"] for item in payload["adapters"]},
            {"claude", "codex", "cursor"},
        )

    def test_oauth_contract_uses_pkce_and_exact_loopback(self):
        discovery = OAuthDiscovery(
            "issuer",
            "https://example/auth",
            "https://example/token",
            "https://example/register",
        )
        verifier = new_verifier()
        url = authorization_url(
            discovery,
            client_id="desktop-client",
            redirect_uri="http://127.0.0.1:49152/callback",
            state="state-value",
            verifier=verifier,
        )
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn("127.0.0.1%3A49152", url)
        self.assertEqual(
            registration_payload("http://127.0.0.1:49152/callback")[
                "token_endpoint_auth_method"
            ],
            "none",
        )

    def test_vault_selection_fails_closed_without_platform_backend(self):
        with patch("dreameros_agent.vault.shutil.which", return_value=None):
            with self.assertRaises(RuntimeError):
                default_vault("linux")
        with self.assertRaises(RuntimeError):
            default_vault("plan9")

    def test_macos_vault_does_not_put_secret_in_process_arguments(self):
        seen = {}

        def runner(args, **kwargs):
            seen["args"] = args
            seen["input"] = kwargs.get("input")
            return type("Result", (), {"returncode": 0, "stdout": ""})()

        with patch("dreameros_agent.vault.shutil.which", return_value="/usr/bin/security"):
            vault = MacOSKeychainVault(runner=runner)
            vault.store("access_token", "secret-value")
        self.assertNotIn("secret-value", seen["args"])
        self.assertEqual(seen["input"], "secret-value\n")

    def test_all_platform_path_mappings_and_autostart_renderers(self):
        home = Path("/home/tester")
        windows = paths_for("windows", home=home, env={"APPDATA": "C:/Roaming", "LOCALAPPDATA": "C:/Local"})
        macos = paths_for("darwin", home=home, env={})
        linux = paths_for("linux", home=home, env={})
        self.assertIn("Startup", str(windows.autostart_file))
        self.assertIn("LaunchAgents", str(macos.autostart_file))
        self.assertIn("systemd", str(linux.autostart_file))
        executable = Path("/opt/dreameros/dreameros-agent")
        self.assertIn("start \"\"", render_autostart("windows", executable))
        self.assertIn("RunAtLoad", render_autostart("darwin", executable))
        self.assertIn("WantedBy=default.target", render_autostart("linux", executable))
        self.assertIn("Restart=always", render_autostart("linux", executable))

    def test_gateway_heartbeat_uses_bearer_and_exact_route(self):
        seen = {}

        class FakeClient:
            def request(self, method, url, **kwargs):
                seen.update(method=method, url=url, headers=kwargs["headers"], json=kwargs["json"])
                return httpx.Response(200, json={"state": "CONNECTED"}, request=httpx.Request(method, url))

        payload = {"agent_version": "0.2.0", "adapters": [], "boot_contract_version": "1.0.0", "manifest_schema_version": "1.0.0", "boot_pack_version": "x", "boot_pack_sha256": "0" * 64, "ignored": "x"}
        GatewayClient("secret-value", client=FakeClient()).heartbeat("00000000-0000-0000-0000-000000000000", payload)
        self.assertTrue(seen["url"].endswith("/heartbeat"))
        self.assertEqual(seen["headers"]["Authorization"], "Bearer secret-value")
        self.assertNotIn("ignored", seen["json"])

    def test_proxy_injects_headers_and_does_not_log_secrets(self):
        seen = {}
        verified = []

        class FakeRemote:
            def build_request(self, method, url, headers, content):
                seen.update(method=method, url=url, headers=headers, content=content)
                return httpx.Request(method, url, headers=headers, content=content)

            def send(self, request, stream=False):
                return httpx.Response(200, content=b'{"ok":true}', request=request)

        server = ProxyServer(("127.0.0.1", 0), token_provider=lambda: "vault-token", installation_id="123e4567-e89b-12d3-a456-426614174000", agent_version="0.2.0", on_mcp_success=lambda: verified.append(True), client=FakeRemote())
        import threading
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            health = httpx.get(f"http://127.0.0.1:{server.server_port}/health", timeout=2)
            self.assertEqual(health.json()["agent_version"], "0.2.0")
            self.assertNotIn("installation", health.json())
            response = httpx.post(f"http://127.0.0.1:{server.server_port}/mcp", content=b"{}", headers={"Authorization": "Bearer caller-token"}, timeout=2)
            self.assertEqual(response.status_code, 200)
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)
        self.assertEqual(seen["headers"]["Authorization"], "Bearer vault-token")
        self.assertEqual(seen["headers"]["X-DreamerOS-Installation"], "123e4567-e89b-12d3-a456-426614174000")
        self.assertNotIn("caller-token", str(seen))
        self.assertEqual(verified, [True])

    def test_proxy_does_not_verify_after_a_failed_mcp_response(self):
        verified = []

        class FakeRemote:
            def build_request(self, method, url, headers, content):
                return httpx.Request(method, url, headers=headers, content=content)

            def send(self, request, stream=False):
                return httpx.Response(400, content=b'{"error":"bad request"}', request=request)

        server = ProxyServer(
            ("127.0.0.1", 0),
            token_provider=lambda: "vault-token",
            installation_id="123e4567-e89b-12d3-a456-426614174000",
            agent_version="0.2.0",
            on_mcp_success=lambda: verified.append(True),
            client=FakeRemote(),
        )
        import threading
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            response = httpx.post(f"http://127.0.0.1:{server.server_port}/mcp", content=b"{}", timeout=2)
            self.assertEqual(response.status_code, 400)
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)
        self.assertEqual(verified, [])

    def test_proxy_sends_the_local_rules_version(self):
        seen = {}

        class FakeRemote:
            def build_request(self, method, url, headers, content):
                seen.update(headers=headers)
                return httpx.Request(method, url, headers=headers, content=content)

            def send(self, request, stream=False):
                return httpx.Response(200, content=b'{"ok":true}', request=request)

        server = ProxyServer(("127.0.0.1", 0), token_provider=lambda: "vault-token", installation_id="123e4567-e89b-12d3-a456-426614174000", agent_version="0.2.0", client=FakeRemote(), rules_version="v2.7.0", rules_sha256="2b7ca60c" + "0" * 56)
        import threading
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            response = httpx.post(f"http://127.0.0.1:{server.server_port}/mcp", content=b"{}", timeout=2)
            self.assertEqual(response.status_code, 200)
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)
        self.assertEqual(seen["headers"]["X-DreamerOS-Rules-Version"], "v2.7.0")

    def _relay_status(self, headers):
        calls = []

        class FakeRemote:
            def build_request(self, method, url, headers, content):
                calls.append(url)
                return httpx.Request(method, url, headers=headers, content=content)

            def send(self, request, stream=False):
                return httpx.Response(200, content=b'{"ok":true}', request=request)

        server = ProxyServer(("127.0.0.1", 0), token_provider=lambda: "vault-token", installation_id="123e4567-e89b-12d3-a456-426614174000", agent_version="0.2.0", client=FakeRemote())
        import threading
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            sent = {key: value.replace("PORT", str(server.server_port)) for key, value in headers.items()}
            response = httpx.post(f"http://127.0.0.1:{server.server_port}/mcp", content=b"{}", headers=sent, timeout=2)
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)
        return response.status_code, len(calls)

    def test_proxy_refuses_a_request_from_a_web_page(self):
        # A browser sends Origin on a cross-site POST. No MCP client does.
        self.assertEqual(self._relay_status({"Origin": "https://evil.example"}), (403, 0))

    def test_proxy_refuses_a_rebound_host_name(self):
        # DNS rebinding: the page's own name resolves to 127.0.0.1.
        self.assertEqual(self._relay_status({"Host": "evil.example:PORT"}), (403, 0))

    def _secret_relay_status(self, path, secret="a1b2c3d4" * 6):
        calls = []

        class FakeRemote:
            def build_request(self, method, url, headers, content):
                calls.append(url)
                return httpx.Request(method, url, headers=headers, content=content)

            def send(self, request, stream=False):
                return httpx.Response(200, content=b'{"ok":true}', request=request)

        server = ProxyServer(("127.0.0.1", 0), token_provider=lambda: "vault-token", installation_id="123e4567-e89b-12d3-a456-426614174000", agent_version="0.2.0", client=FakeRemote(), path_secret=secret)
        import threading
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            response = httpx.post(f"http://127.0.0.1:{server.server_port}{path}", content=b"{}", timeout=2)
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)
        return response.status_code, calls

    def test_relay_with_a_path_secret_serves_only_the_secret_path(self):
        secret = "a1b2c3d4" * 6
        status, calls = self._secret_relay_status(f"/mcp/{secret}")
        self.assertEqual(status, 200)
        # The secret is local. It must not travel to the gateway.
        self.assertEqual(calls, ["https://mcp.dreameros.app/mcp"])
        self.assertEqual(self._secret_relay_status("/mcp")[0], 403)
        self.assertEqual(self._secret_relay_status("/mcp/" + "0" * 48)[0], 403)
        self.assertEqual(self._secret_relay_status(f"/mcp/{secret}/extra")[0], 403)
        self.assertEqual(self._secret_relay_status(f"/mcp/{secret}?x=1")[0], 200)
        self.assertEqual(self._secret_relay_status("/other")[0], 404)

    def test_relay_without_a_path_secret_keeps_the_plain_path(self):
        self.assertEqual(self._secret_relay_status("/mcp", secret=None)[0], 200)
        self.assertEqual(self._secret_relay_status("/mcp/anything", secret=None)[0], 404)

    def test_adapters_write_the_secret_address_and_migrate_the_plain_one(self):
        from dreameros_agent.adapters import default_adapters, local_mcp_url
        secret = "a1b2c3d4" * 6
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".cursor").mkdir(); (home / ".codex").mkdir()
            cursor = home / ".cursor" / "mcp.json"
            codex = home / ".codex" / "config.toml"
            cursor.write_text(json.dumps({"theme": "dark", "mcpServers": {"dreameros": {"url": LOCAL_MCP_URL}}}), encoding="utf-8")
            codex.write_text('model = "local"\n[mcp_servers.dreameros]\nurl = "http://127.0.0.1:18765/mcp"\n', encoding="utf-8")
            adapters = {a.vendor: a for a in default_adapters(home, home / "appdata", system="linux", relay_secret=secret)}
            self.assertTrue(adapters["cursor"].repair(home / "backups").changed)
            self.assertTrue(adapters["codex"].repair(home / "backups").changed)
            data = json.loads(cursor.read_text())
            self.assertEqual(data["theme"], "dark")
            self.assertEqual(data["mcpServers"]["dreameros"], {"url": local_mcp_url(secret)})
            text = codex.read_text()
            self.assertIn('model = "local"', text)
            self.assertEqual(text.count("[mcp_servers.dreameros]"), 1)
            self.assertIn(f'url = "{local_mcp_url(secret)}"', text)
            self.assertFalse(adapters["cursor"].repair(home / "backups").changed)
            self.assertFalse(adapters["codex"].repair(home / "backups").changed)
            # A new secret replaces the old secret address, and nothing else.
            rotated = {a.vendor: a for a in default_adapters(home, home / "appdata", system="linux", relay_secret="f" * 48)}
            self.assertTrue(rotated["cursor"].repair(home / "backups").changed)
            self.assertTrue(rotated["codex"].repair(home / "backups").changed)
            self.assertNotIn(secret, cursor.read_text() + codex.read_text())
            # An entry that is not ours is still refused.
            cursor.write_text('{"mcpServers":{"dreameros":{"url":"https://other.invalid"}}}', encoding="utf-8")
            with self.assertRaises(ManagedFileError):
                rotated["cursor"].repair(home / "backups")

    def test_codex_migration_keeps_user_keys_in_an_unmarked_block(self):
        from dreameros_agent.adapters import default_adapters, local_mcp_url
        secret = "a1b2c3d4" * 6
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".codex").mkdir()
            codex = home / ".codex" / "config.toml"
            codex.write_text('model = "local"\n[mcp_servers.dreameros]\nurl = "http://127.0.0.1:18765/mcp"\nstartup_timeout_sec = 30\nenv = {A="1"}\n[other]\nkeep = true\n', encoding="utf-8")
            adapter = {a.vendor: a for a in default_adapters(home, home / "appdata", system="linux", relay_secret=secret)}["codex"]
            self.assertTrue(adapter.repair(home / "backups").changed)
            text = codex.read_text()
            self.assertIn(f'url = "{local_mcp_url(secret)}"', text)
            for kept in ('model = "local"', "startup_timeout_sec = 30", 'env = {A="1"}', "[other]", "keep = true"):
                self.assertIn(kept, text)
            self.assertNotIn("# BEGIN", text)
            self.assertFalse(adapter.repair(home / "backups").changed)
            # A trailing slash is not the relay's address. It is rewritten, not reported as fine.
            codex.write_text(f'[mcp_servers.dreameros]\nurl = "{local_mcp_url(secret)}/"\n', encoding="utf-8")
            self.assertTrue(adapter.repair(home / "backups").changed)
            self.assertIn(f'url = "{local_mcp_url(secret)}"\n', codex.read_text())

    def test_only_this_agents_own_addresses_are_replaced(self):
        from dreameros_agent.adapters import _is_own_local_url
        self.assertTrue(_is_own_local_url(LOCAL_MCP_URL))
        self.assertTrue(_is_own_local_url(LOCAL_MCP_URL + "/" + "a1b2c3d4" * 6))
        for other in (LOCAL_MCP_URL + "/userthing", LOCAL_MCP_URL + "/a/b", LOCAL_MCP_URL + "evil", LOCAL_MCP_URL + "/" + "A1B2C3D4" * 6, LOCAL_MCP_URL + "?x=1", "http://127.0.0.1:9999/mcp", None, 5):
            self.assertFalse(_is_own_local_url(other), other)

    def test_relay_secret_is_made_once_and_kept_in_the_vault(self):
        from dreameros_agent.runtime import relay_path_secret

        class MemoryVault:
            def __init__(self): self.values = {}
            def read(self, name): return self.values.get(name)
            def store(self, name, secret): self.values[name] = secret

        class BrokenVault:
            def read(self, name): raise RuntimeError("vault locked")

        vault = MemoryVault()
        first = relay_path_secret(vault)
        self.assertRegex(first, r"^[0-9a-f]{48}$")
        self.assertEqual(relay_path_secret(vault), first)
        self.assertIsNone(relay_path_secret(BrokenVault()))

    def test_proxy_health_refuses_a_web_page(self):
        server = ProxyServer(("127.0.0.1", 0), token_provider=lambda: "vault-token", installation_id="123e4567-e89b-12d3-a456-426614174000", agent_version="0.2.0")
        import threading
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}/health"
            local = httpx.get(base, timeout=2)
            page = httpx.get(base, headers={"Origin": "https://evil.example"}, timeout=2)
            rebound = httpx.get(base, headers={"Host": f"evil.example:{server.server_port}"}, timeout=2)
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)
        self.assertEqual((local.status_code, page.status_code, rebound.status_code), (200, 403, 403))
        self.assertEqual(local.json()["agent_version"], "0.2.0")

    def test_proxy_accepts_loopback_host_names(self):
        self.assertEqual(self._relay_status({"Host": "localhost:PORT"}), (200, 1))
        self.assertEqual(self._relay_status({}), (200, 1))

    def test_proxy_names_local_rules_when_the_gateway_is_unreachable(self):
        verified = []

        class DownRemote:
            def build_request(self, method, url, headers, content):
                return httpx.Request(method, url, headers=headers, content=content)

            def send(self, request, stream=False):
                raise httpx.ConnectError("gateway down", request=request)

        server = ProxyServer(("127.0.0.1", 0), token_provider=lambda: "vault-token", installation_id="123e4567-e89b-12d3-a456-426614174000", agent_version="0.2.0", on_mcp_success=lambda: verified.append(True), client=DownRemote(), rules_version="v2.7.0", rules_sha256="2b7ca60c" + "0" * 56)
        import threading
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            response = httpx.post(f"http://127.0.0.1:{server.server_port}/mcp", content=b'{"jsonrpc":"2.0","id":7,"method":"tools/list"}', timeout=2)
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=2)
        self.assertEqual(response.status_code, 503)
        reply = response.json()
        self.assertEqual(reply["id"], 7)
        self.assertEqual(reply["error"]["code"], -32003)
        self.assertIn("boot canon v2.7.0 (2b7ca60c)", reply["error"]["message"])
        self.assertIn("not checked by DreamerOS", reply["error"]["message"])
        self.assertNotIn("vault-token", response.text)
        self.assertEqual(verified, [])

    def test_receipt_verification_retries_after_an_intervening_heartbeat(self):
        calls = []

        class Vault:
            def read(self, _name): return "access-token"

        class RetryingGateway:
            def __init__(self, _token): pass
            def verify(self, installation):
                calls.append(installation)
                if len(calls) < 3:
                    return {
                        "state": "HYDRATED",
                        "receipt_held_back_reason": "mcp_execution_not_newer_than_heartbeat",
                    }
                return {"state": "RECEIPTED"}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = AgentService(
                LocalState(root / "state.json"),
                Vault(),
                home=root,
                appdata=None,
                backup_dir=root / "backups",
            )
            with patch("dreameros_agent.runtime.GatewayClient", RetryingGateway):
                service._verify_after_mcp("installation-id")
        self.assertEqual(calls, ["installation-id"] * 3)

    def test_update_selection_tamper_and_rollback_metadata(self):
        manifest = {"agent": {"artifacts": {"windows-x86_64": {"url": "https://example/agent.exe", "sha256": "a" * 64}}}}
        self.assertEqual(artifact_key("Windows", "AMD64"), "windows-x86_64")
        self.assertEqual(select_artifact(manifest, system="Windows", machine="AMD64")["sha256"], "a" * 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = LocalState(root / "state.json")
            state.save({"version": "0.1.0", "pending_update": {"release_id": "bad"}, "rollback": {"backup": None}})
            manager = UpdateManager(state, {}, root / "updates")
            self.assertFalse(manager.finish_or_rollback(False))
            result = state.load()
            self.assertEqual(result["update_status"], "recovery_required")
            self.assertNotIn("pending_update", result)

    def test_rollback_reports_success_only_after_restoring_a_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = root / "agent.exe"
            backup = root / "rollback-agent.exe"
            current.write_bytes(b"new")
            backup.write_bytes(b"old")
            state = LocalState(root / "state.json")
            state.save({"pending_update": {"release_id": "desktop-v0.2.0"}, "rollback": {"backup": str(backup)}})
            self.assertTrue(UpdateManager(state, {}, root / "updates").finish_or_rollback(False, current))
            self.assertEqual(current.read_bytes(), b"old")
            self.assertEqual(state.load()["update_status"], "rolled_back")

    def test_linux_update_requires_the_expected_dpkg_signature_identity(self):
        calls = []

        def good_runner(command, **_kwargs):
            calls.append(command)
            return SimpleNamespace(returncode=0, stdout="GOODSIG _gpgorigin ABC123", stderr="")

        verify_platform_signature(
            Path("agent.deb"),
            {"package_signing_key_id": "ABC123"},
            system="Linux",
            linux_public_key_b64=base64.b64encode(b"public-key").decode(),
            runner=good_runner,
        )
        self.assertEqual(calls[0][:3], ["gpg", "--batch", "--import"])
        self.assertEqual(calls[1][:2], ["dpkg-sig", "--verify"])
        with self.assertRaises(ManifestVerificationError):
            verify_platform_signature(
                Path("agent.deb"),
                {"package_signing_key_id": "OTHER"},
                system="Linux",
                linux_public_key_b64=base64.b64encode(b"public-key").decode(),
                runner=good_runner,
            )
        with self.assertRaises(ManifestVerificationError):
            verify_platform_signature(
                Path("agent.deb"),
                {"package_signing_key_id": "ABC123"},
                system="Linux",
                linux_public_key_b64="",
                runner=good_runner,
            )

    def test_startup_waits_for_heartbeat_before_finishing_a_pending_update(self):
        class EmptyVault:
            def read(self, _name): return None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = LocalState(root / "state.json")
            state.save({
                "pending_update": {"release_id": "desktop-v0.2.0", "expected_version": "0.2.0"},
                "rollback": {"backup": None},
            })
            service = AgentService(state, EmptyVault(), home=root, appdata=None, backup_dir=root / "backups")
            self.assertTrue(service._prepare_pending_update(state.load()))
            self.assertIn("pending_update", state.load())
            UpdateManager(state, {}, root / "updates").finish_or_rollback(True)
            self.assertNotIn("pending_update", state.load())
            self.assertEqual(state.load()["last_release_id"], "desktop-v0.2.0")

    def test_update_version_comparison_fails_closed(self):
        self.assertTrue(_newer_version("0.3.0", "0.2.0"))
        self.assertFalse(_newer_version("0.2.0", "0.2.0"))
        self.assertFalse(_newer_version("latest", "0.2.0"))

    def test_local_state_refuses_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = LocalState(Path(tmp) / "state.json")
            with self.assertRaises(ValueError):
                state.save({"access_token": "never"})

    def test_signed_bootpack_installs_every_vendor_surface(self):
        private = Ed25519PrivateKey.generate()
        public = private.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        )
        buffer = io.BytesIO()
        block = "<!-- BEGIN DREAMEROS-BOOT-CANON v1 -->\nRULE\n<!-- END DREAMEROS-BOOT-CANON v1 -->\n"
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("claude/CLAUDE.md.block", block)
            archive.writestr("codex/AGENTS.md.block", block)
            archive.writestr("cursor/dreameros-boot-canon.mdc", "alwaysApply: true\n")
            archive.writestr("skill/dreameros-boot/SKILL.md", "# Boot skill\n")
        archive_bytes = buffer.getvalue()
        now = datetime.now(timezone.utc)
        manifest = {
            "schema_version": "1.0",
            "release_id": "desktop-v0.2.0",
            "channel": "stable",
            "published_at": (now - timedelta(minutes=1)).isoformat(),
            "expires_at": (now + timedelta(days=1)).isoformat(),
            "signing_key_id": "test-key",
            "minimum_agent_version": "0.2.0",
            "agent": {"version": "0.2.0", "artifacts": {}},
            "bootpack": {
                "version": "1.0.0",
                "source_sha256": "a" * 64,
                "archive_url": "https://example/bootpack.zip",
                "archive_sha256": hashlib.sha256(archive_bytes).hexdigest(),
            },
        }
        raw = json.dumps(manifest, separators=(",", ":"), sort_keys=True).encode()
        signature = base64.b64encode(private.sign(raw)).decode()

        class FakeClient:
            def get(self, url):
                if url.endswith("manifest.json"):
                    return httpx.Response(200, content=raw, request=httpx.Request("GET", url))
                if url.endswith("manifest.sig"):
                    return httpx.Response(200, text=signature, request=httpx.Request("GET", url))
                return httpx.Response(200, content=archive_bytes, request=httpx.Request("GET", url))

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            result = install_bootpack(
                {
                    "manifest_url": "https://example/manifest.json",
                    "signature_url": "https://example/manifest.sig",
                },
                {"test-key": base64.b64encode(public).decode()},
                home=home,
                staging_dir=Path(tmp) / "stage",
                client=FakeClient(),
            )
            self.assertEqual(result["boot_pack_sha256"], "a" * 64)
            self.assertIn("RULE", (home / ".claude" / "CLAUDE.md").read_text())
            self.assertIn("RULE", (home / ".codex" / "AGENTS.md").read_text())
            self.assertTrue((home / ".cursor" / "rules" / "dreameros-boot-canon.mdc").exists())
            self.assertTrue((home / ".agents" / "skills" / "dreameros-boot" / "SKILL.md").exists())


if __name__ == "__main__":
    unittest.main()
