#!/usr/bin/env python3
"""Hold a substantive reply that has no reading time, no source, or no next step.

HC rule 2026-11-29 (DreamerOS memory ab2ffe07): every reply is checked up to
the minute, cites its sources, and ends with actionable next steps. Boot canon
R1m and R29 rule 7 already say this. Prose alone did not make it fire, so this
Stop hook checks the reply before it reaches HC.

A substantive reply (40 words or more) must carry all three:
  1. a reading time: a UTC clock time such as 00:56:16Z or an ISO timestamp;
  2. a source: an https link or a file:line pointer;
  3. a next step: the words "next step", a TERMINAL: line, or an HC-ONLY: line.

When one is missing, the hook returns decision "block" with the missing items.
Claude Code then continues the turn so the reply can be fixed. LOOP GUARD:
when stop_hook_active is true the hook already held this turn once, so it lets
the turn end. A hold must never trap a session.

The check is a format check. It cannot tell whether a time is fresh or a link
supports the claim beside it. It only refuses a reply that shows no reading
at all. ASCII only.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

MIN_WORDS = 40
TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\s?Z\b|\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
SOURCE_RE = re.compile(r"https?://\S+|[\w./-]+\.\w{1,6}:\d+")
NEXT_RE = re.compile(r"next steps?|\bTERMINAL:|\bHC-ONLY:", re.I)


def last_assistant_text(path_value: str | None) -> str:
    """Text of the newest assistant turn. Tool replays do not end a turn."""
    if not path_value:
        return ""
    try:
        lines = Path(path_value).read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return ""
    run: list[str] = []
    for line in lines:
        try:
            event = json.loads(line)
        except Exception:
            continue
        kind = event.get("type")
        if kind == "assistant":
            content = (event.get("message") or {}).get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        run.append(str(block.get("text") or ""))
            elif isinstance(content, str):
                run.append(content)
        elif kind == "user" and event.get("toolUseResult") is not None:
            continue
        elif kind == "user":
            run = []
    return "\n".join(run)


def missing_items(text: str) -> list[str]:
    if len(re.findall(r"\S+", text)) < MIN_WORDS:
        return []
    missing = []
    if not TIME_RE.search(text):
        missing.append("a reading time (UTC, for example 00:56:16Z)")
    if not SOURCE_RE.search(text):
        missing.append("a source (an https link or a file:line)")
    if not NEXT_RE.search(text):
        missing.append("next steps (or a TERMINAL: or HC-ONLY: line)")
    return missing


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    if payload.get("stop_hook_active"):
        return 0
    missing = missing_items(last_assistant_text(payload.get("transcript_path")))
    if not missing:
        return 0
    reason = (
        "REPLY-SOURCES GATE (HC rule, memory ab2ffe07): this reply is missing "
        + "; ".join(missing)
        + ". Take the reading now, cite where it came from, and end with the exact next step."
    )
    print(json.dumps({"decision": "block", "reason": reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
