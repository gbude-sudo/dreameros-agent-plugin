"""Loopback-only streaming MCP proxy. Secrets stay in the platform vault."""
from __future__ import annotations

import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

import httpx

REMOTE_MCP_URL = "https://mcp.dreameros.app/mcp"
MAX_REQUEST_BYTES = 16 * 1024 * 1024
_HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length"}


class ProxyServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, *, token_provider: Callable[[], str | None], installation_id: str, agent_version: str, on_mcp_success: Callable[[], None] | None = None, attestation_lock=None, client=None, remote_url: str = REMOTE_MCP_URL, rules_version: str = "unknown", rules_sha256: str = "", path_secret: str | None = None):
        super().__init__(address, ProxyHandler)
        # The boot rules installed on this machine. Sent on every request so
        # the gateway can see an out-of-date machine, and named in the reply
        # when the gateway cannot be reached, so the app knows which rules
        # still apply. Version and hash only: never a secret.
        self.rules_version = rules_version or "unknown"
        self.rules_sha256 = rules_sha256 or ""
        self.token_provider = token_provider
        self.installation_id = installation_id
        self.agent_version = agent_version
        self.on_mcp_success = on_mcp_success
        self.attestation_lock = attestation_lock or threading.Lock()
        self.remote_url = remote_url
        self.path_secret = path_secret or None
        self.http = client or httpx.Client(timeout=httpx.Timeout(300.0, connect=10.0))


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802
        if self.path == "/health":
            if not self._is_local_caller():
                self.send_error(403, "DreamerOS relay accepts local MCP clients only")
                return
            body = json.dumps({
                "status": "ok",
                "agent_version": self.server.agent_version,  # type: ignore[attr-defined]
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self._route_mcp():
            self._proxy("GET")

    def do_POST(self):  # noqa: N802
        if self._route_mcp():
            self._proxy("POST")

    def do_DELETE(self):  # noqa: N802
        if self._route_mcp():
            self._proxy("DELETE")

    def _route_mcp(self) -> bool:
        """True when this request is for the relay's MCP address.

        With a path secret, the only MCP address is /mcp/<secret>. This agent
        writes the secret into each AI tool's settings, so a program that
        cannot read the signed-in user's settings files cannot call the relay.
        A program that runs as the same user can read those files; the secret
        does not stop it. Sends 403 or 404 itself and returns False.
        """
        path = self.path.split("?", 1)[0]
        secret = self.server.path_secret  # type: ignore[attr-defined]
        if not secret:
            if path == "/mcp":
                return True
            self.send_error(404)
            return False
        if path == "/mcp" or path.startswith("/mcp/"):
            if secrets.compare_digest(path.encode("utf-8"), f"/mcp/{secret}".encode("utf-8")):
                return True
            self.send_error(403, "DreamerOS relay address changed. Restart your AI tool so it reads its new settings")
            return False
        self.send_error(404)
        return False

    def _is_local_caller(self) -> bool:
        """True only for a local MCP client.

        The relay adds the member's token to what it forwards, so it must not
        serve a web page. A browser sends Origin on a cross-site request, and
        a DNS-rebinding page arrives with its own host name. MCP clients send
        neither.
        """
        if self.headers.get("Origin") is not None:
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        port = self.server.server_address[1]
        return host in {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _proxy(self, method: str) -> None:
        if not self._is_local_caller():
            self.send_error(403, "DreamerOS relay accepts local MCP clients only")
            return
        token = self.server.token_provider()  # type: ignore[attr-defined]
        if not token:
            self.send_error(401, "DreamerOS sign-in required")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400)
            return
        if length > MAX_REQUEST_BYTES:
            self.send_error(413)
            return
        body = self.rfile.read(length) if length else None
        headers = {key: value for key, value in self.headers.items() if key.lower() not in _HOP_HEADERS and key.lower() not in {"authorization", "x-dreameros-installation"}}
        headers["Authorization"] = f"Bearer {token}"
        headers["X-DreamerOS-Installation"] = self.server.installation_id  # type: ignore[attr-defined]
        headers["X-DreamerOS-Rules-Version"] = self.server.rules_version  # type: ignore[attr-defined]
        request = self.server.http.build_request(method, self.server.remote_url, headers=headers, content=body)  # type: ignore[attr-defined]
        try:
            with self.server.attestation_lock:  # type: ignore[attr-defined]
                try:
                    response = self.server.http.send(request, stream=True)  # type: ignore[attr-defined]
                except (httpx.HTTPError, OSError):
                    response = None
                callback = self.server.on_mcp_success  # type: ignore[attr-defined]
                if response is not None and callback is not None and 200 <= response.status_code < 300:
                    try:
                        callback()
                    except (httpx.HTTPError, OSError, RuntimeError):
                        pass
            if response is None:
                self._gateway_unreachable(body)
                return
            self.send_response(response.status_code)
            for key, value in response.headers.items():
                if key.lower() not in _HOP_HEADERS:
                    self.send_header(key, value)
            self.send_header("Connection", "close")
            self.end_headers()
            for chunk in response.iter_bytes(65536):
                self.wfile.write(chunk)
                self.wfile.flush()
            response.close()
        except (httpx.HTTPError, OSError):
            if not self.wfile.closed:
                self.close_connection = True

    def _gateway_unreachable(self, body: bytes | None) -> None:
        """Answer locally when the gateway cannot be reached.

        Before this, the relay closed the connection with no reply, so the
        app saw a bare network error and could not tell its user what
        happened. Now the app gets a JSON-RPC error naming the rules that
        stay in force on this machine, and a plain note that answers are
        not checked by DreamerOS until the gateway is back.
        """
        request_id = None
        if body:
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    request_id = parsed.get("id")
            except ValueError:
                request_id = None
        version = self.server.rules_version  # type: ignore[attr-defined]
        sha = (self.server.rules_sha256 or "")[:8]  # type: ignore[attr-defined]
        rules = f"DreamerOS boot canon {version}" + (f" ({sha})" if sha else "")
        payload = json.dumps({
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {
                "code": -32003,
                "message": (
                    "DreamerOS gateway cannot be reached right now. The rules installed on "
                    f"this machine stay in force: {rules}. Answers are not checked by "
                    "DreamerOS until the gateway is back; say so to the user."
                ),
                "data": {"reason": "gateway_unreachable", "rules_version": version},
            },
        }).encode()
        if self.wfile.closed:
            return
        self.send_response(503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.wfile.flush()

    def log_message(self, *_args):
        return


def serve_proxy(token_provider: Callable[[], str | None], installation_id: str, *, agent_version: str, on_mcp_success: Callable[[], None] | None = None, attestation_lock=None, port: int = 18765, rules_version: str = "unknown", rules_sha256: str = "", path_secret: str | None = None) -> ProxyServer:
    server = ProxyServer(("127.0.0.1", port), token_provider=token_provider, installation_id=installation_id, agent_version=agent_version, on_mcp_success=on_mcp_success, attestation_lock=attestation_lock, rules_version=rules_version, rules_sha256=rules_sha256, path_secret=path_secret)
    threading.Thread(target=server.serve_forever, name="dreameros-mcp-proxy", daemon=True).start()
    return server
