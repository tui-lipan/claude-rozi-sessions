#!/usr/bin/env python3
"""Share the final reply of a Claude Code turn with rozi, from Claude's `Stop` hook.

The reply goes two ways under one turn ID, so rozi keeps it once:

- To a file the claude-rozi-sessions service publishes with the conversation's row. That covers
  background conversations, whose worker runs outside any pane.
- To the pane Claude runs in, which still works while no rozi client is attached. rozi refuses it
  from a background worker, and before the release that takes a reply without a state.

Claude waits for this hook, so it never fails or blocks a turn.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

# The most rozi keeps of one reply.
MAX_REPLY_BYTES = 1024 * 1024
KEEP_SECONDS = 7 * 24 * 60 * 60
REPORT_TIMEOUT = 1.5
# `bin/replies.py` of the extension reads it. Claude runs this file from its own copy of the plugin,
# so the two cannot share the constant.
REPLIES_DIR = Path.home() / ".cache" / "claude-rozi-sessions" / "replies"
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,127}")


def final_reply(payload: object) -> tuple[str, dict[str, object]] | None:
    """The conversation and its reply, in the form rozi takes one."""
    if not isinstance(payload, dict) or payload.get("hook_event_name") != "Stop":
        return None
    session, message = payload.get("session_id"), payload.get("last_assistant_message")
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        return None
    if not isinstance(message, str) or not message.strip():
        return None
    whole = message.encode("utf-8", "replace")
    truncated = len(whole) > MAX_REPLY_BYTES
    return session, {
        "text": whole[:MAX_REPLY_BYTES].decode("utf-8", "ignore"),
        # Claude's `prompt_id` names the prompt. A background task can wake Claude to end several
        # turns for one prompt, and each has its own reply.
        "turn_id": str(uuid.uuid4()),
        "source": "native-hook",
        "fidelity": "semantic",
        "complete": not truncated,
        "truncated": truncated,
    }


def keep(session: str, response: dict[str, object]) -> None:
    """Put the reply where the service finds it, in place of the conversation's previous one."""
    REPLIES_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    REPLIES_DIR.chmod(0o700)
    draft = REPLIES_DIR / f".{session}.{os.getpid()}"
    descriptor = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump({"seq": time.time_ns() // 1_000_000, "response": response}, file)
    draft.replace(REPLIES_DIR / f"{session}.json")
    for old in REPLIES_DIR.iterdir():
        if old.stat().st_mtime < time.time() - KEEP_SECONDS:
            old.unlink()


def report(session: str, response: dict[str, object]) -> None:
    if os.environ.get("ROZI_TERMINAL") != "1" or not os.environ.get("ROZI_PANE"):
        return
    subprocess.run(
        [
            os.environ.get("ROZI_BIN") or "rozi",
            "--here", "agents", "report", "--from-hook", "--agent", "claude",
            "--native-session", session, "--response-stdin",
        ],
        input=json.dumps(response).encode(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=REPORT_TIMEOUT,
        check=False,
    )


def main() -> None:
    try:
        found = final_reply(json.loads(sys.stdin.buffer.read()))
    except (ValueError, RecursionError):
        return
    if found is None:
        return
    for share in (keep, report):
        try:
            share(*found)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass


if __name__ == "__main__":
    main()
