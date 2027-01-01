from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "bin"))

import claude_sessions as cs  # noqa: E402
import replies  # noqa: E402
import share_replies  # noqa: E402

HOOK = ROOT / "plugins" / "rozi-replies" / "hooks" / "share_reply.py"


class SharingTests(unittest.TestCase):
    """The hook run as Claude runs it, and the service reading what it left."""

    def setUp(self) -> None:
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.directory = self.home / replies.REPLIES_DIR.relative_to(Path.home())
        # Stands in for rozi, and records what the hook tells it.
        self.told = self.home / "told"
        self.rozi = self.home / "rozi"
        self.rozi.write_text(f'#!/bin/sh\necho "$@" >> "{self.told}"\ncat >> "{self.told}"\nexit 1\n')
        self.rozi.chmod(0o755)

    def stop(self, message: object, session: str = "one", **environment: str) -> None:
        payload = {"hook_event_name": "Stop", "session_id": session, "last_assistant_message": message}
        result = subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload).encode(),
            env={"HOME": str(self.home), "PATH": os.environ["PATH"], **environment},
            capture_output=True,
            timeout=10,
        )
        # Anything printed, or another exit code, would speak to Claude.
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))

    def test_a_reply_reaches_the_row_of_its_conversation_once(self) -> None:
        self.stop("Zażółć **done**")
        reader = replies.Replies(self.directory, started_ns=0)
        rows = [
            {"id": "other", "status": "done"},
            {"id": "first", "live_session": "one", "status": "done"},
        ]
        sent: dict[str, int] = {}
        [found] = reader.unsent(rows, sent)
        self.assertEqual((found["id"], found["response"]["text"]), ("first", "Zażółć **done**"))
        self.assertEqual(reader.unsent(rows, sent), [])
        self.stop("Zażółć **done**")
        [again] = reader.unsent(rows, sent)
        self.assertGreater(again["seq"], found["seq"])
        self.assertNotEqual(again["response"]["turn_id"], found["response"]["turn_id"])

    def test_rozi_hears_the_same_turn_from_the_pane(self) -> None:
        self.stop("Hi", ROZI_TERMINAL="1", ROZI_PANE="3", ROZI_BIN=str(self.rozi))
        command, told = self.told.read_text().split("\n", 1)
        self.assertNotIn("--state", command)
        kept = json.loads((self.directory / "one.json").read_text())
        self.assertEqual(json.loads(told), kept["response"])

    def test_only_a_real_reply_is_kept_and_only_for_the_user(self) -> None:
        self.stop("  ")
        self.stop(None)
        self.stop("escape", session="../../escape")
        self.assertFalse(self.directory.exists())
        self.stop("é" * (600 * 1024))
        path = self.directory / "one.json"
        response = json.loads(path.read_text())["response"]
        self.assertEqual(len(response["text"].encode()), 1024 * 1024)
        self.assertEqual((response["complete"], response["truncated"]), (False, True))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)

    def test_a_week_old_reply_is_removed(self) -> None:
        self.stop("old", session="old")
        week = time.time() - 8 * 24 * 60 * 60
        os.utime(self.directory / "old.json", (week, week))
        self.stop("new")
        self.assertEqual([path.name for path in self.directory.iterdir()], ["one.json"])

    def test_an_earlier_reply_does_not_answer_a_turn_already_running(self) -> None:
        self.stop("earlier")
        reader = replies.Replies(self.directory)
        sent: dict[str, int] = {}
        self.assertEqual(reader.unsent([{"id": "one", "status": "working"}], sent), [])
        self.assertEqual(reader.unsent([{"id": "one", "status": "done"}], sent), [])
        self.stop("answer")
        [found] = reader.unsent([{"id": "one", "status": "done"}], sent)
        self.assertEqual(found["response"]["text"], "answer")

    def test_the_end_of_a_turn_is_published_with_its_reply(self) -> None:
        class Publisher:
            token = 1

            class process:
                stdin = io.StringIO()

        service = cs.SessionsService(cs.Settings(), cli=mock.Mock())
        service.replies = replies.Replies(self.directory)
        key = (1, "inst")
        service.publishers[key] = Publisher()
        service.publish(key, [{"id": "one", "status": "working"}])
        self.stop("answer")
        for _ in range(2):
            service.publish(key, [{"id": "one", "status": "done"}])
        working, done = map(json.loads, Publisher.process.stdin.getvalue().splitlines())
        self.assertNotIn("responses", working)
        self.assertEqual(done["rows"][0]["status"], "done")
        self.assertEqual(done["responses"][0]["response"]["text"], "answer")


class InstallTests(unittest.TestCase):
    def run_install(self, listed: str, fail: bool = False) -> list[list[str]]:
        calls: list[list[str]] = []

        def run(args, timeout=0):
            calls.append(list(args[1:]))
            if args[1:3] == ["plugin", "list"]:
                return listed
            if fail and args[1:3] == ["plugin", "install"]:
                raise cs.SessionsError("offline")
            return ""

        cli = cs.Cli(cs.Settings())
        with mock.patch.object(cli, "run", run):
            share_replies.install(cli)
        return calls

    def test_the_command_installs_the_plugin_and_leaves_the_palette(self) -> None:
        calls = self.run_install("[]")
        self.assertIn(["plugin", "install", "rozi-replies@claude-rozi-sessions"], calls)
        self.assertIn(["hide-command", "share-replies"], calls)

    def test_a_failure_is_reported_and_the_command_stays(self) -> None:
        calls = self.run_install("[]", fail=True)
        self.assertNotIn(["hide-command", "share-replies"], calls)
        self.assertIn("offline", calls[-1][-1])

    def test_a_plugin_turned_off_is_left_alone(self) -> None:
        listed = json.dumps([{"id": "rozi-replies@claude-rozi-sessions", "enabled": False}])
        self.assertNotIn("install", [call[1] for call in self.run_install(listed)])

    def test_the_names_match_the_manifests(self) -> None:
        market = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text())
        plugin = ROOT / market["plugins"][0]["source"] / ".claude-plugin/plugin.json"
        self.assertEqual(market["name"], replies.MARKETPLACE)
        self.assertEqual(json.loads(plugin.read_text())["name"], replies.PLUGIN)
        self.assertIn(f'id = "{replies.SHARE_COMMAND}"', (ROOT / "extension.toml").read_text())


if __name__ == "__main__":
    unittest.main()
