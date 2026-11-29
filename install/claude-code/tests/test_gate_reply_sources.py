"""Tests for gate_reply_sources.py, run as a real Stop hook subprocess."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

GATE = Path(__file__).resolve().parents[1] / "payload" / "hooks" / "gate_reply_sources.py"
FILLER = " ".join(["word"] * 45)


def run_gate(reply: str, stop_hook_active: bool = False) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        transcript = Path(tmp) / "t.jsonl"
        events = [
            {"type": "user", "message": {"role": "user", "content": "status?"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": reply}]}},
        ]
        transcript.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
        payload = {"transcript_path": str(transcript), "stop_hook_active": stop_hook_active}
        done = subprocess.run(
            [sys.executable, str(GATE)], input=json.dumps(payload), text=True,
            capture_output=True, timeout=30,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()


class ReplySourcesGate(unittest.TestCase):
    def test_complete_reply_passes(self):
        reply = FILLER + " Checked 00:56:16Z via https://example.com/health. Next steps: merge it."
        self.assertEqual(run_gate(reply), "")

    def test_reply_with_no_reading_is_held(self):
        out = json.loads(run_gate(FILLER + " It is all fine and merged."))
        self.assertEqual(out["decision"], "block")
        self.assertIn("reading time", out["reason"])
        self.assertIn("source", out["reason"])
        self.assertIn("next steps", out["reason"])

    def test_file_line_counts_as_source_and_terminal_as_next_step(self):
        reply = FILLER + " Read 2026-11-29T00:56 in gateway/app/x.py:35. TERMINAL: BLOCKED (owner HC)."
        self.assertEqual(run_gate(reply), "")

    def test_short_reply_is_not_checked(self):
        self.assertEqual(run_gate("Done."), "")

    def test_loop_guard_lets_the_second_stop_through(self):
        self.assertEqual(run_gate(FILLER, stop_hook_active=True), "")


if __name__ == "__main__":
    unittest.main()
