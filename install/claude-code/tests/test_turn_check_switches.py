"""The per-message check can be switched off, and can keep message text local."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "payload" / "hooks" / "dreameros_turn_check.py"
SECRET_TEXT = "my private launch plan for tuesday"


class Recorder(BaseHTTPRequestHandler):
    seen: list = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        Recorder.seen.append((self.path, self.rfile.read(length).decode("utf-8", "replace")))
        body = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        return


def run_hook(extra_env: dict) -> tuple[str, list]:
    Recorder.seen = []
    server = HTTPServer(("127.0.0.1", 0), Recorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, DREAMEROS_MCP_TOKEN="test-key-not-real", DREAMEROS_GATEWAY_URL=f"http://127.0.0.1:{server.server_port}", DREAMEROS_TURN_CHECK_LOG=str(Path(tmp) / "log"), DREAMEROS_TURN_CHECK_TIMEOUT="3")
            env.pop("DREAMEROS_TURN_CHECK", None)
            env.pop("DREAMEROS_TURN_CHECK_SEND_PROMPT", None)
            env.update(extra_env)
            done = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"prompt": SECRET_TEXT, "session_id": "s1"}), text=True, capture_output=True, timeout=30, env=env)
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=2)
    return done.stdout, list(Recorder.seen)


class TurnCheckSwitches(unittest.TestCase):
    def test_default_sends_the_message_text_for_the_memory_search(self):
        out, seen = run_hook({})
        self.assertTrue(any(SECRET_TEXT in body for _, body in seen))
        self.assertIn("additionalContext", out)

    def test_off_sends_nothing_and_says_so(self):
        out, seen = run_hook({"DREAMEROS_TURN_CHECK": "off"})
        self.assertEqual(seen, [])
        self.assertIn("SWITCHED OFF", out)
        self.assertIn("NOT checked", out)

    def test_send_prompt_off_keeps_the_text_local_but_still_reads_continuity(self):
        out, seen = run_hook({"DREAMEROS_TURN_CHECK_SEND_PROMPT": "off"})
        self.assertFalse(any(SECRET_TEXT in body for _, body in seen))
        self.assertTrue(any(path.endswith("/continuity") for path, _ in seen))
        self.assertIn("additionalContext", out)


if __name__ == "__main__":
    unittest.main()
