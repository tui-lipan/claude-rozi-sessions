"""The final replies Claude Code's `Stop` hook left for the service, from the `rozi-replies` plugin
in this repository, and what installs that plugin."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

PLUGIN = "rozi-replies"
MARKETPLACE = "claude-rozi-sessions"
MARKETPLACE_SOURCE = "tui-lipan/claude-rozi-sessions"
# The palette command that installs it. Hidden by the manifest, and listed only while the plugin is
# missing.
SHARE_COMMAND = "share-replies"
# `plugins/rozi-replies/hooks/share_reply.py` writes it.
REPLIES_DIR = Path.home() / ".cache" / "claude-rozi-sessions" / "replies"


def plugin_listed(output: str) -> bool:
    """Whether `claude plugin list --json` lists the plugin, enabled or not: a disabled one was
    turned off on purpose."""
    data = json.loads(output)
    return isinstance(data, list) and any(
        isinstance(item, dict) and str(item.get("id")).split("@")[0] == PLUGIN for item in data
    )


class Replies:
    """The latest reply of each conversation."""

    def __init__(self, directory: Path = REPLIES_DIR, started_ns: int | None = None) -> None:
        self.directory = directory
        self.started_ns = time.time_ns() if started_ns is None else started_ns

    def unsent(
        self, rows: list[dict[str, object]], sent: dict[str, int]
    ) -> list[dict[str, object]]:
        """The replies `rows` got since `sent`, which maps a row to the file time of its last one
        and is brought up to date."""
        found: list[dict[str, object]] = []
        for row in rows:
            row_id = str(row["id"])
            # Claude's hooks name the process's own session, which a row that moved keeps apart.
            path = self.directory / f"{row.get('live_session') or row_id}.json"
            try:
                written = path.stat().st_mtime_ns
                if sent.get(row_id) == written:
                    continue
                reply = json.loads(path.read_text(encoding="utf-8"))
                item = {"id": row_id, "seq": reply["seq"], "response": reply["response"]}
            except (OSError, ValueError, KeyError, TypeError):
                continue
            sent[row_id] = written
            # One from before a turn that already ran when the service started does not answer it.
            if written >= self.started_ns or row["status"] != "working":
                found.append(item)
        return found
