#!/usr/bin/env python3
"""Publish every Claude Code conversation behind one client as a rozi agent row, and switch the
client to a row's conversation when the row is selected.

Claude Code runs background sessions under its own daemon, each often in its own Git worktree,
and one client shows them. rozi sees that client as one pane. This service asks Claude for the
sessions it runs, publishes one row per session into the pane with the directory it works in, and
answers a row activation by switching the client to that conversation through Claude's own
`/resume` command.

Everything goes through public interfaces: `claude agents --json`, `claude stop`,
`git rev-parse`, and rozi's `list-panes`, `capture-pane`, `send-text`, `send-keys`, `notify`, and
`publish`.
"""

from __future__ import annotations

import json
import os
import queue
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable

# rozi runs a read-only copy of the extension and checks it before every launch.
sys.dont_write_bytecode = True

import replies  # noqa: E402


ROZI = os.environ.get("ROZI_BIN", "rozi")
EXTENSION_ID = "claude-rozi-sessions"
COMMAND_TIMEOUT = 5.0
# How often an attached client's screen is read between polls, so that a switch made in Claude
# shows up at once.
LABEL_INTERVAL = 0.5
# How long to wait for Claude to show the selected session after `/resume`: Claude resumes a
# conversation in a second or two, and a stopped one can take longer to load.
CONFIRM_ATTEMPTS = 20
CONFIRM_INTERVAL = 0.5
# How long to wait for the typed command to read back from Claude's prompt before giving up.
VERIFY_ATTEMPTS = 10
VERIFY_INTERVAL = 0.2
# How long after a client's own conversation leaves it to wait for Claude to list that
# conversation again as a background session, under its new id.
MOVE_WINDOW_MS = 30_000
# Foreground programs that are a Claude Code client.
CLIENT_PROGRAMS = {"claude", "claude-code"}
# Anything unrecognized falls back on its coarse busy/idle `status`, never on a custom word, which
# rozi would read as a live run.
FAILED_STATES = {"failed", "error", "errored", "crashed"}
# What a row says for a session Claude has not titled yet.
NEW_SESSION = "New session"
# The terminal title Claude keeps until it titles the conversation.
CLIENT_TITLE = "Claude Code"
# Terminal titles that name no conversation: Claude's own, what it calls a client's untitled
# conversation once that runs in the background, and its session list (`2 awaiting input · claude
# agents`).
UNTITLED_TITLES = {CLIENT_TITLE, "current session"}
AGENT_VIEW_TITLE = "claude agents"
# The placeholder of the prompt under Claude's session list. Claude draws it grey, not dim.
AGENT_VIEW_PLACEHOLDER = "describe a task for a new session"
# Shown by Claude in place of a conversation's prompt: its list of every session, whose prompt
# starts a *new* session. Typing a command there would create one.
AGENT_VIEW_MARKERS = (
    AGENT_VIEW_PLACEHOLDER,
    "Your conversation moved to the background",
    "enter to return",
)
# Shown while Claude holds input sent during a running turn, to act on once the turn ends. A
# switch sent then waits for the turn instead of cutting it short.
QUEUED_MARKERS = ("edit queued messages", "to send now")
# How long a queued switch is followed before the active row is left to Claude alone.
QUEUE_LIMIT_MS = 30 * 60_000
# How long a switch may go unconfirmed once Claude no longer shows it queued.
SETTLE_MS = int(CONFIRM_ATTEMPTS * CONFIRM_INTERVAL * 1000)
# Claude's answers to a `/resume` it did not carry out.
SWITCH_FAILURES = (
    "was not found",
    "is running in the background",
    "No conversation found",
    "isn't available in agent view",
)
# The refusals that mean the conversation cannot be resumed at all.
GONE_FAILURES = ("was not found", "No conversation found")
PROMPT = "❯"
RULE = "─"
# The row Claude animates above its prompt while a turn runs, `✻ Channeling… (3m 6s · …)`, and the
# hint its footer shows meanwhile.
ACTIVITY_ROW = re.compile(r"(?m)^\s*[*·✢✶✻✽]\s+\S.*…(?:\s+\(\d+[smh](?:\s|·)|\s*$)")
INTERRUPT_HINT = "esc to interrupt"


class SessionsError(RuntimeError):
    """A public CLI call failed or answered something unreadable."""


@dataclass(frozen=True)
class Settings:
    claude: str = "claude"
    poll_seconds: float = 2.0
    scope: str = "all"
    switching: bool = True
    # Minutes a quiet row you have seen stays listed off screen; 0 keeps every row.
    forget_minutes: float = 30.0

    @classmethod
    def from_environment(cls, environ: dict[str, str]) -> Settings:
        try:
            values = json.loads(environ.get("ROZI_EXTENSION_CONFIG") or "{}")
        except json.JSONDecodeError:
            values = {}
        if not isinstance(values, dict):
            values = {}
        claude = values.get("claude")
        scope = values.get("scope")
        switching = values.get("switching")
        try:
            poll = float(values.get("poll_seconds", cls.poll_seconds))
        except (TypeError, ValueError):
            poll = cls.poll_seconds
        try:
            forget = float(values.get("forget_minutes", cls.forget_minutes))
        except (TypeError, ValueError):
            forget = cls.forget_minutes
        return cls(
            claude=claude if isinstance(claude, str) and claude.strip() else cls.claude,
            poll_seconds=min(max(poll, 0.5), 60.0),
            scope=scope if scope in {"all", "cwd"} else cls.scope,
            switching=switching if isinstance(switching, bool) else cls.switching,
            forget_minutes=forget if forget >= 0 else cls.forget_minutes,
        )

    @property
    def forget_ms(self) -> int:
        return int(self.forget_minutes * 60_000)


@dataclass(frozen=True)
class Session:
    session_id: str
    short_id: str
    pid: int | None
    kind: str
    cwd: str | None
    name: str | None
    state: str
    status: str
    waiting_for: str | None
    started_at: int
    # Stopped by this service to make way for another conversation, so Claude no longer lists it.
    stopped: bool = False
    # Claude names a session after its own ID until it titles it, which it does after the first
    # prompt.
    untitled: bool = False
    # A client's own conversation carries a generated name, `<directory>-<two hex digits>`, for as
    # long as it runs. Only its terminal title says what it is about.
    generated_name: bool = False
    # Listed by Claude under its ID, but titled by the terminal title of a client showing it: a
    # client's conversation sent to the background before its first prompt keeps its ID as its name
    # in Claude's list after that prompt.
    screen_titled: bool = False
    # The name of the worker this conversation runs in, which Claude draws above the prompt, when
    # the worker kept it from a conversation it ran before (`/resume` or `/clear` inside it).
    worker_name: str | None = None
    # Stopped, and its worker runs another conversation now: the worker's name and ID above the
    # prompt name that one.
    replaced: bool = False

    @classmethod
    def from_wire(cls, value: object) -> Session | None:
        if not isinstance(value, dict):
            return None
        session_id = text(value.get("sessionId")) or text(value.get("id"))
        if session_id is None:
            return None
        short_id = text(value.get("id")) or session_id[:8]
        name = text(value.get("name"))
        untitled = name in {short_id, session_id}
        kind = (text(value.get("kind")) or "").casefold()
        cwd = text(value.get("cwd"))
        generated_name = kind == "interactive" and is_generated_name(name, cwd)
        return cls(
            session_id=session_id,
            short_id=short_id,
            pid=integer(value.get("pid")),
            kind=kind,
            cwd=cwd,
            name=None if untitled or generated_name else name,
            state=(text(value.get("state")) or "").casefold(),
            status=(text(value.get("status")) or "").casefold(),
            waiting_for=text(value.get("waitingFor")),
            started_at=integer(value.get("startedAt")) or 0,
            untitled=untitled,
            generated_name=generated_name,
        )

    def row_state(self) -> tuple[str, str | None]:
        """The rozi status this session shows, and why when the word alone does not say."""
        if self.stopped:
            # A finished run stays finished, so the row keeps its result and run time.
            status, _ = replace(self, stopped=False).row_state()
            return ("done" if status == "done" else "idle"), "Stopped"
        # Only a live process showing a dialog reports `waiting`. Claude also says `blocked` when a
        # finished turn's reply reads as a question; that turn is over, and nothing is stuck.
        if self.status == "waiting":
            return "blocked", (self.waiting_for or "").capitalize() or None
        # A session Claude has not titled has had no prompt yet, and `blocked` means it waits for one.
        if self.state == "blocked" and self.untitled:
            return "idle", None
        if self.state == "blocked":
            return "done", "Awaiting your reply"
        if self.state in FAILED_STATES:
            return "error", "Session failed"
        if self.state == "stopped":
            return "idle", "Stopped"
        # Claude can still call a session working after its turn ends: a reply without a result,
        # or a wait on its own background task. Nothing runs, and nothing says it finished.
        if self.state == "working" and self.status == "idle":
            return "idle", "Waiting"
        if self.state in {"working", "done", "idle"}:
            return self.state, None
        return ("working" if self.status == "busy" else "idle"), None

    def is_working(self) -> bool:
        return self.row_state()[0] == "working"

    def row(self, active: bool, conversation: str | None = None) -> dict[str, object]:
        """This session's row. A background session continuing a conversation started elsewhere
        is published under that `conversation`, the id Claude resumes it by."""
        status, reason = self.row_state()
        conversation = conversation or self.session_id
        row: dict[str, object] = {
            "id": conversation,
            "title": self.name or (NEW_SESSION if self.untitled or self.generated_name else ""),
            "status": status,
            "active": active,
            # Ties the row to the conversation Claude's own hooks report on, if they run, and is
            # what rozi resumes the pane with.
            "native_session": conversation,
        }
        if conversation != self.session_id:
            # This process runs the conversation now, and its hooks report under its own id. rozi
            # lets only a report naming it speak for the row, not the first process's last one.
            row["live_session"] = self.session_id
        if reason:
            row["reason"] = reason
        if self.cwd:
            row["cwd"] = self.cwd
        return row


# A pane's identity: its session instance and its id, which repeats across sessions.
PaneKey = tuple[str, int]


@dataclass(frozen=True)
class Pane:
    pane_id: int
    cwd: str | None
    program: str | None
    agent: str | None
    foreground_pid: int | None
    session: str | None = None
    title: str | None = None
    # The session the pane belongs to, and whether it is the one on screen. Commands naming a pane
    # reach the session on screen, so `capture-pane`, `send-text`, and `send-keys` are for those
    # panes only.
    instance: str | None = None
    on_screen: bool = True

    @classmethod
    def from_wire(cls, value: object) -> Pane | None:
        if not isinstance(value, dict):
            return None
        pane_id = integer(value.get("id"))
        if pane_id is None:
            return None
        return cls(
            pane_id=pane_id,
            cwd=text(value.get("cwd")),
            program=text(value.get("foreground_program")),
            agent=text(value.get("agent")),
            foreground_pid=integer(value.get("foreground_pid")),
            session=text(value.get("session")),
            # What the client itself titled the pane: `title` is a name the user gave the pane
            # instead, when there is one. A rozi without `program_title` sends only `title`.
            title=text(value.get("program_title")) or text(value.get("title")),
            instance=session_instance(value),
            on_screen=value.get("on_screen") is not False,
        )

    @property
    def key(self) -> PaneKey:
        return self.instance or "", self.pane_id

    def runs_claude(self) -> bool:
        return self.agent == "claude" or (self.program or "").casefold() in CLIENT_PROGRAMS


@dataclass(frozen=True)
class Host:
    """A pane running a Claude client, and what that client is.

    `interactive` is the conversation the client runs itself, when it runs one: `/resume` from
    there moves it to the background and attaches another. Without one the client is attached to
    a background session (or showing Claude's session list), and Claude refuses to `/resume` a
    running session from there.
    """

    pane: Pane
    interactive: Session | None


@dataclass(frozen=True)
class Quiet:
    status: str
    since: int
    seen: bool


@dataclass
class HostMemory:
    """What the service remembers about one host pane between polls."""

    # The session this service last switched the client to, for when the screen does not say.
    last_target: str | None = None
    # Whether the client's screen showed a turn running at the last look, and the session sharing
    # its label with others that this last told apart, for when it no longer does.
    working: bool | None = None
    last_shown: str | None = None
    # Conversations a switch stopped to take their place, kept listed so they can be switched back
    # to. Claude no longer lists a stopped session as running.
    displaced: dict[str, Session] = field(default_factory=dict)
    published: list[dict[str, object]] | None = None
    # The replies the current stream carried; see `Replies.unsent`.
    replied: dict[str, int] = field(default_factory=dict)
    # A switch Claude queued behind a running turn, followed by later polls.
    pending: PendingSwitch | None = None
    # The client's own conversation as last seen, kept after it leaves the client until Claude
    # lists it again in the background, and when it left.
    own: Session | None = None
    own_left_at: int | None = None
    # Every session id the previous poll listed; `None` before the first poll.
    seen: set[str] | None = None
    # Whether the client showed Claude's session list at the last look, and when it last did.
    browsing: bool = False
    browsed_at: int | None = None
    # The untitled conversation the client sent to the background by opening Claude's session list
    # before its first prompt. Claude names no session above the prompt while showing it.
    unnamed: str | None = None
    # What the terminal title called each session Claude lists by its ID, while the client showed
    # it. Claude titles such a conversation only there.
    titles: dict[str, str] = field(default_factory=dict)
    # Background sessions that continue a conversation this pane listed under another id, mapped to
    # that conversation. Claude keeps the transcript under the first id and resumes it only by that
    # id, and the row keeps it too, with its place, so rozi keeps the row's history.
    moved: dict[str, Session] = field(default_factory=dict)
    # Where each published row sorts: when its conversation started, as first seen. A
    # conversation resumed in another worker reports that worker's start, which must not move it.
    places: dict[str, int] = field(default_factory=dict)
    # The client's own conversation, if a turn has run in it since this service first saw it.
    # Claude lists that conversation only as busy, waiting, or idle, never as done.
    turned: str | None = None
    # Each quiet row's state, since when it has been quiet off screen, and whether you have seen
    # it since it went quiet.
    quiet: dict[str, Quiet] = field(default_factory=dict)

    def keeps(
        self, session: Session, row_id: str, on_screen: bool, now_ms: int, forget_ms: int
    ) -> bool:
        """Whether `session`'s row stays listed. A row leaves once it has been quiet and off
        screen for `forget_ms` after you saw it: idle, or done and shown since it finished. A
        finished turn you have not seen stays, as does a conversation waiting on its own task,
        which goes on by itself. A stopped conversation was on screen when it was stopped."""
        status, reason = session.row_state()
        if status not in {"idle", "done"} or reason == "Waiting":
            self.quiet.pop(row_id, None)
            return True
        quiet = self.quiet.get(row_id)
        if on_screen or quiet is None or quiet.status != status:
            seen = on_screen or status == "idle" or session.stopped
            if quiet is not None and quiet.status == status:
                seen = seen or quiet.seen
            quiet = Quiet(status=status, since=now_ms, seen=seen)
            self.quiet[row_id] = quiet
        return not (forget_ms > 0 and quiet.seen and now_ms - quiet.since >= forget_ms)

    def look(self, browsing: bool, now_ms: int) -> None:
        """Note whether the client shows Claude's session list now."""
        self.browsing = browsing
        if browsing:
            self.browsed_at = now_ms

    def origin(self, session: Session) -> Session:
        """The conversation `session`'s row was first published for."""
        return self.moved.get(session.session_id, session)

    def turn_state(self, own: Session) -> Session:
        """The client's own conversation, `done` once a turn has ended in it and until the next
        one starts. Claude says only that it is idle."""
        if own.status in {"busy", "waiting"}:
            self.turned = own.session_id
        elif own.status == "idle" and self.turned == own.session_id:
            return replace(own, state="done")
        return own

    def titled(self, session: Session) -> Session:
        """`session` under the title the client's terminal gave it, if Claude lists it by ID."""
        title = self.titles.get(session.session_id)
        if title is None or session.name is not None:
            return session
        return replace(session, name=title, untitled=False, screen_titled=True)

    def session_for_row(self, row_id: str) -> str:
        """The session a published row stands for now."""
        for session_id, origin in self.moved.items():
            if origin.session_id == row_id:
                return session_id
        return row_id


@dataclass(frozen=True)
class Composer:
    text: str
    """What the user has typed, with Claude's dim placeholder left out."""


@dataclass(frozen=True)
class Screen:
    agent_view: bool
    composer: Composer | None
    label: str | None

    @property
    def draft(self) -> bool:
        return self.composer is not None and bool(self.composer.text.strip())


def text(value: object) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def integer(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def is_generated_name(name: str | None, cwd: str | None) -> bool:
    """Whether `name` is the one Claude generates for a client's own conversation in `cwd`."""
    if not name or not cwd:
        return False
    directory = os.path.basename(os.path.normpath(cwd))
    return re.fullmatch(re.escape(directory) + r"-[0-9a-f]{2}", name) is not None


def conversation_title(pane_title: str | None) -> str | None:
    """What a client's terminal title says about its conversation, without the status mark Claude
    puts before it. `None` until Claude has titled the conversation."""
    title = re.sub(r"^\W+", "", pane_title or "").strip()
    if not title or title in UNTITLED_TITLES or title.endswith(AGENT_VIEW_TITLE):
        return None
    return title


def process_group(pid: int | None) -> int | None:
    """The process group `pid` runs in, which is what rozi reports as a pane's `foreground_pid`.

    A launcher such as a version-manager shim or `npx` leads the group while Claude runs inside
    it, so comparing raw process IDs would miss it. Unavailable on Windows.
    """
    if pid is None or not hasattr(os, "getpgid"):
        return None
    try:
        return os.getpgid(pid)
    except OSError:
        return None


def parse_sessions(output: str) -> list[Session]:
    try:
        data = json.loads(output)
    except json.JSONDecodeError as error:
        raise SessionsError("claude agents --json returned invalid JSON") from error
    if not isinstance(data, list):
        raise SessionsError("claude agents --json returned a non-list payload")
    return [session for item in data if (session := Session.from_wire(item)) is not None]


def response_data(output: str, command: str) -> Any:
    try:
        response = json.loads(output)
    except json.JSONDecodeError as error:
        raise SessionsError(f"rozi {command} returned invalid JSON") from error
    if not isinstance(response, dict) or response.get("ok") is not True:
        detail = response.get("error") if isinstance(response, dict) else None
        raise SessionsError(str(detail or f"rozi {command} failed"))
    return response.get("data")


def parse_panes(output: str) -> list[Pane]:
    data = response_data(output, "list-panes")
    if not isinstance(data, list):
        raise SessionsError("rozi list-panes returned a non-list payload")
    return [pane for item in data if (pane := Pane.from_wire(item)) is not None]


def session_instance(pane: dict[str, Any]) -> str | None:
    reference = pane.get("reference")
    return text(reference.get("session_instance")) if isinstance(reference, dict) else None


def classify(
    panes: list[Pane],
    sessions: list[Session],
    group_of: Callable[[int | None], int | None] = process_group,
) -> list[Host]:
    """Panes running a Claude client, each with the conversation it runs itself, if any.

    A pane without a readable foreground process group cannot be matched against Claude's
    sessions and is left to rozi's own detection: every Windows pane, and every remote one.
    """
    hosts = []
    for pane in panes:
        if not pane.runs_claude() or pane.foreground_pid is None:
            continue
        own = next(
            (
                session
                for session in sessions
                if session.kind == "interactive"
                and session.pid is not None
                and pane.foreground_pid in {session.pid, group_of(session.pid)}
            ),
            None,
        )
        if own is not None and own.generated_name:
            own = replace(own, name=conversation_title(pane.title))
        hosts.append(Host(pane=pane, interactive=own))
    return hosts


def is_under(path: str | None, root: str | None) -> bool:
    if not path or not root:
        return False
    path = os.path.normpath(path)
    root = os.path.normpath(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def listed_sessions(host: Host, sessions: list[Session], scope: str) -> list[Session]:
    """The conversations one host pane lists: its own and the background ones.

    Interactive sessions in other terminals are left out; each is listed where it runs.
    """
    background = [
        session
        for session in sessions
        if session.kind == "background"
        and (scope == "all" or is_under(session.cwd, host.pane.cwd))
    ]
    own = [host.interactive] if host.interactive is not None else []
    return own + background


def active_session(
    host: Host, listed: list[Session], label: str | None, memory: HostMemory
) -> str | None:
    """The conversation the client has on screen.

    A client running its own conversation shows it. An attached client names the session it
    shows above its prompt; that name must match exactly one listed session. Failing both, the
    last switch this service made stands, while that session is still listed. Failing that, of
    the sessions sharing the label, the one running exactly while the screen shows a turn running
    is taken, and once told apart it stays taken until something else says otherwise. A client
    showing no name, and not Claude's session list, shows the untitled conversation it sent to the
    background, while that is still listed untitled.
    """
    if host.interactive is not None:
        return host.interactive.session_id
    matches = [session for session in listed if label and label in session_names(session)]
    if len(matches) == 1:
        return matches[0].session_id
    last_target = memory.last_target
    if last_target and any(session.session_id == last_target for session in listed):
        return last_target
    if label is None and not memory.browsing and any(
        session.session_id == memory.unnamed and (session.untitled or session.screen_titled)
        for session in listed
    ):
        return memory.unnamed
    if len(matches) < 2:
        return None
    if memory.working is not None:
        running = [session for session in matches if session.is_working() == memory.working]
        if len(running) == 1:
            memory.last_shown = running[0].session_id
    if any(session.session_id == memory.last_shown for session in matches):
        return memory.last_shown
    return None


def follow_moved(memory: HostMemory, host: Host, sessions: list[Session], now_ms: int) -> None:
    """Notice the client's own conversation reappearing in the background.

    `/resume` from a client's own conversation, or opening Claude's session list with ←, moves it
    to the background, where Claude lists it as a new session. The one new background session in
    the same directory, appearing soon after, is that conversation, and keeps its row. Moved by ←
    while untitled, it is what the client shows when it returns without naming a session. A client
    Claude does not list yet sends its conversation there too: the one new untitled session in the
    pane's directory appearing while, or soon after, the client shows that list.

    A conversation moved before its first prompt, which Claude lists by its new ID, has no
    transcript under its first: the first prompt starts one under the new ID, which Claude resumes
    it by. Its row takes the new ID.
    """
    browsed = memory.browsed_at is not None and now_ms - memory.browsed_at <= MOVE_WINDOW_MS
    if host.interactive is not None:
        memory.own = host.interactive
        memory.own_left_at = None
    elif memory.own is not None:
        if memory.own_left_at is None:
            memory.own_left_at = now_ms
        fresh = [
            session
            for session in sessions
            if session.kind == "background"
            and session.session_id not in (memory.seen or set())
            and session.cwd == memory.own.cwd
            and session.started_at >= memory.own.started_at
        ]
        if len(fresh) == 1:
            # Listed by its own ID, it had no prompt, and keeps no transcript under the first.
            if not fresh[0].untitled:
                memory.moved[fresh[0].session_id] = memory.origin(memory.own)
            memory.own = None
            if browsed and fresh[0].untitled:
                memory.unnamed = fresh[0].session_id
        elif now_ms - memory.own_left_at > MOVE_WINDOW_MS:
            memory.own = None
    elif memory.seen is not None and browsed:
        fresh = [
            session
            for session in sessions
            if session.kind == "background"
            and session.untitled
            and session.session_id not in memory.seen
            and is_under(session.cwd, host.pane.cwd)
        ]
        if len(fresh) == 1:
            memory.unnamed = fresh[0].session_id
    memory.seen = {session.session_id for session in sessions}
    if memory.unnamed not in memory.seen:
        memory.unnamed = None
    for session_id in list(memory.titles):
        if session_id not in memory.seen:
            del memory.titles[session_id]
    for session_id in list(memory.moved):
        if session_id not in memory.seen and session_id not in memory.displaced:
            del memory.moved[session_id]


def resumed_in_place(
    workers: dict[str, Session], sessions: list[Session]
) -> list[tuple[Session, Session]]:
    """Background workers that run another conversation than at the last poll, each as the
    conversation it ran then and the one it runs now.

    `/resume` in a client attached to a background session resumes the other conversation in that
    session's worker. Claude keeps listing the worker under its id, start, and process, and swaps
    only the session id. `workers` is the last poll's background sessions by worker id.
    """
    return [
        (before, session)
        for session in sessions
        if session.kind == "background"
        and (before := workers.get(session.short_id)) is not None
        and before.session_id != session.session_id
    ]


def shown_session(
    host: Host, sessions: list[Session], memory: HostMemory, label: str | None
) -> str | None:
    """The conversation the client has on screen, among every one it could switch to."""
    listed = [memory.titled(session) for session in listed_sessions(host, sessions, "all")]
    return active_session(host, listed + stopped_sessions(memory, listed), label, memory)


def learn_title(
    memory: HostMemory, host: Host, sessions: list[Session], shown: str | None
) -> None:
    """Note what the client's terminal title calls the session it shows, when Claude lists that
    session by its ID. Claude keeps the terminal title to the conversation on screen."""
    if host.interactive is not None or memory.browsing or shown is None:
        return
    title = conversation_title(host.pane.title)
    if title is not None and any(
        session.session_id == shown and session.name is None for session in sessions
    ):
        memory.titles[shown] = title


def assign_owners(
    hosts: list[Host],
    sessions: list[Session],
    shown: dict[PaneKey, str | None],
    memories: dict[PaneKey, HostMemory],
    owners: dict[str, PaneKey],
    scope: str,
) -> dict[str, PaneKey]:
    """The one host pane each background session is listed in.

    Every client could list every background session, so a session listed by each pane it could
    belong to would appear once per pane. A session belongs to the pane attached to it, then to
    the pane whose own conversation moved into it or went to it untitled, then to the pane it
    last belonged to, so it stays put after the client moves on. A session no pane has claimed yet goes to the pane
    working nearest above its directory, the lowest pane on a tie; with `scope = "all"`, to the
    lowest pane when none contains it.
    """
    panes = sorted(host.pane.key for host in hosts)
    by_pane = {host.pane.key: host for host in hosts}
    assigned = {}
    for session in sessions:
        if session.kind != "background":
            continue
        session_id = session.session_id
        owner = next((key for key in panes if shown.get(key) == session_id), None)
        if owner is None:
            owner = next(
                (
                    key
                    for key in panes
                    if session_id in (memory := memories.get(key, HostMemory())).moved
                    or session_id == memory.unnamed
                ),
                None,
            )
        if owner is None and owners.get(session_id) in by_pane:
            owner = owners[session_id]
        if owner is None:
            owner = nearest_pane(session, hosts, scope)
        if owner is not None:
            assigned[session_id] = owner
    return assigned


def nearest_pane(session: Session, hosts: list[Host], scope: str) -> PaneKey | None:
    containing = [host for host in hosts if is_under(session.cwd, host.pane.cwd)]
    if containing:
        nearest = min(
            containing,
            key=lambda host: (-len(os.path.normpath(host.pane.cwd or "")), host.pane.key),
        )
        return nearest.pane.key
    if scope == "all" and hosts:
        return min(host.pane.key for host in hosts)
    return None


def host_rows(
    host: Host,
    sessions: list[Session],
    scope: str,
    memory: HostMemory,
    label: str | None,
    owners: dict[str, PaneKey] | None = None,
    *,
    forget_ms: int = 0,
    now_ms: int | None = None,
) -> list[dict[str, object]]:
    """The rows a host pane publishes: the client's own conversation, when it runs one, and the
    background sessions it lists.

    With `owners`, from `assign_owners`, the pane lists only the background sessions it owns, and
    the owners already say which sessions the scope leaves out.

    Rows are ordered by when each conversation started, wherever it runs now, so switching never
    renumbers them: rozi names a pane's rows by position.

    With `forget_ms`, a quiet row you have seen leaves the list once it has been off screen that
    long, and comes back when its conversation changes state. Claude's own session list still
    has it.
    """
    sessions = [memory.titled(session) for session in sessions]
    if host.interactive is not None:
        host = replace(host, interactive=memory.turn_state(host.interactive))
    if owners is None:
        listed = listed_sessions(host, sessions, scope)
    else:
        listed = [
            session
            for session in listed_sessions(host, sessions, "all")
            if session.kind != "background"
            or owners.get(session.session_id) == host.pane.key
        ]
    running = {session.session_id for session in listed}
    for session_id, session in list(memory.displaced.items()):
        # Running again, under its own id or, once resumed, under the conversation's first one.
        if session_id in running or memory.origin(session).session_id in running:
            del memory.displaced[session_id]
    everything = listed + stopped_sessions(memory, listed)

    def place(session: Session) -> tuple[int, str]:
        origin = memory.origin(session)
        return memory.places.setdefault(origin.session_id, origin.started_at), origin.session_id

    everything.sort(key=place)
    active = active_session(host, everything, label, memory)
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    memory.quiet = {
        row_id: quiet
        for row_id, quiet in memory.quiet.items()
        if any(memory.origin(session).session_id == row_id for session in everything)
    }
    kept = []
    for session in everything:
        if session.untitled and session.kind == "background" and session.session_id not in {
            active,
            memory.unnamed,
        }:
            # Waiting for its first prompt, which no switch can give it: only Claude's own
            # session list opens it. Listed once Claude titles it.
            continue
        row_id = memory.origin(session).session_id
        if memory.keeps(session, row_id, session.session_id == active, now_ms, forget_ms):
            kept.append(session)
        elif session.stopped:
            # Only this service remembers it, and it is done remembering.
            del memory.displaced[session.session_id]
    everything = kept
    memory.places = {
        row_id: started
        for row_id, started in memory.places.items()
        if any(memory.origin(session).session_id == row_id for session in everything)
    }
    return [
        session.row(session.session_id == active, memory.origin(session).session_id)
        for session in everything
    ]


def stopped_sessions(memory: HostMemory, listed: list[Session]) -> list[Session]:
    """The conversations this pane remembers as stopped, each marked when its worker runs another
    listed conversation now."""
    workers = {session.short_id for session in listed if session.kind == "background"}
    return [
        replace(session, stopped=True, kind="background", replaced=session.short_id in workers)
        for session in memory.displaced.values()
    ]


def row_text(row: list[dict[str, Any]]) -> str:
    return "".join(span.get("text", "") for span in row)


def is_rule(line: str) -> bool:
    """A full-width horizontal rule, plain or carrying a session name (`──── name ─`)."""
    line = line.strip()
    return bool(line) and (set(line) == {RULE} or rule_label(line) is not None)


def composer_span(rows: list[list[dict[str, Any]]]) -> tuple[int, int] | None:
    """Where the prompt is: the rows between the last two rules whose first row starts with `❯`,
    as a `[start, end)` range. `None` when there is no prompt, as under a dialog."""
    texts = [row_text(row) for row in rows]
    rules = [index for index, line in enumerate(texts) if is_rule(line)]
    for upper, lower in zip(reversed(rules[:-1]), reversed(rules[1:])):
        if lower > upper + 1 and texts[upper + 1].lstrip().startswith(PROMPT):
            return upper + 1, lower
    return None


def read_composer(body: list[list[dict[str, Any]]]) -> Composer:
    """What the user has typed: every span that is not Claude's dim placeholder, minus the `❯`."""
    typed = []
    for index, row in enumerate(body):
        for span in row:
            content = span.get("text", "")
            if index == 0 and content.lstrip().startswith(PROMPT):
                content = content.lstrip()[len(PROMPT) :]
            if span.get("dim"):
                continue
            typed.append(content)
        typed.append("\n")
    return Composer(text="".join(typed).replace("\xa0", " ").strip())


def rule_label(line: str) -> str | None:
    match = re.match(rf"^{RULE}+ (.+?) {RULE}+$", line.strip())
    return match.group(1).strip() if match else None


def read_screen(frame_rows: list[list[dict[str, Any]]]) -> Screen:
    texts = [row_text(row) for row in frame_rows]
    joined = "\n".join(texts)
    span = composer_span(frame_rows)
    agent_view = text_agent_view(joined)
    composer = read_composer(frame_rows[span[0] : span[1]]) if span else None
    if agent_view and composer is not None and composer.text == AGENT_VIEW_PLACEHOLDER:
        composer = Composer(text="")
    return Screen(
        agent_view=agent_view,
        composer=composer,
        label=rule_label(texts[span[0] - 1]) if span else None,
    )


def text_agent_view(screen_text: str) -> bool:
    """Whether the client's screen shows Claude's session list."""
    return any(marker in screen_text for marker in AGENT_VIEW_MARKERS)


def switch_failure(screen_text: str, command: str) -> str | None:
    """Claude's refusal of `command`, read only below the last place it echoed that command, so an
    older refusal still on screen is not mistaken for this one."""
    lines = screen_text.splitlines()
    echoed = [index for index, line in enumerate(lines) if command in line]
    if not echoed:
        return None
    for line in lines[echoed[-1] + 1 :]:
        if any(failure in line for failure in SWITCH_FAILURES):
            return line.strip(" ⎿\xa0")
    return None


def text_working(screen_text: str) -> bool:
    """Whether the client's screen shows a turn running: Claude's live activity row, a star frame
    and a verb ending in an ellipsis, or its interrupt hint. A finished turn's row ends `done`."""
    return bool(ACTIVITY_ROW.search(screen_text)) or INTERRUPT_HINT in screen_text


def text_label(screen_text: str) -> str | None:
    """The session name an attached client shows above its prompt, from a plain-text capture."""
    rows = [[{"text": line}] for line in screen_text.splitlines()]
    span = composer_span(rows)
    return rule_label(screen_text.splitlines()[span[0] - 1]) if span else None


def resume_command(session_id: str) -> str:
    return f"/resume {session_id}"


@dataclass(frozen=True)
class Refusal:
    message: str


def switch_refusal(screen: Screen) -> Refusal | None:
    """Why typing into the client now could lose or misdirect something, if it could."""
    if screen.agent_view:
        # Claude refuses `/resume` there, and only after a running target was stopped for it.
        return Refusal(
            "Claude cannot resume a session from its session list. Open the session there, or "
            "press Esc to return to a conversation, then select the row again."
        )
    if screen.composer is None:
        return Refusal(
            "Claude is showing a question or a dialog. Answer it, then select the row again."
        )
    if screen.draft:
        return Refusal(
            "Claude's prompt has unsent text. Send or clear it, then select the row again."
        )
    return None


@dataclass(frozen=True)
class SwitchPlan:
    """How to put a host pane's client on one conversation."""

    target: Session
    # A running background session must be stopped before an attached client can resume it.
    stop_first: bool
    # The conversation the switch stops in its place, to keep listing it.
    displaces: Session | None


@dataclass
class PendingSwitch:
    """A switch sent while Claude was responding, which Claude carries out once the turn ends."""

    plan: SwitchPlan
    # The client as it was when the switch was sent.
    host: Host
    command: str
    queued_at: int
    # When Claude stopped showing the command queued without having switched.
    unqueued_at: int | None = None


def same_repository(
    here: str | None, there: str | None, repository: Callable[[str], str | None]
) -> bool:
    """Whether a session working in `there` is one a client started in `here` can resume by ID.

    Claude's `/resume <id>` finds conversations of the client's own repository only: its own
    directory and the repository's other Git worktrees. Anything else is "not found". An unknown
    directory is not held against the switch.
    """
    if not here or not there:
        return True
    if os.path.normpath(here) == os.path.normpath(there):
        return True
    ours = repository(here)
    return ours is not None and ours == repository(there)


def display_path(path: str | None) -> str:
    if not path:
        return "another directory"
    home = os.path.expanduser("~")
    return "~" + path[len(home) :] if is_under(path, home) else path


def plan_switch(
    host: Host,
    target_id: str,
    sessions: list[Session],
    memory: HostMemory,
    active: str | None,
    repository: Callable[[str], str | None] = lambda path: None,
) -> SwitchPlan | Refusal:
    by_id = {session.session_id: session for session in sessions}
    target = by_id.get(target_id) or memory.displaced.get(target_id)
    if target is None:
        return Refusal("That Claude session has ended, so there is nothing to switch to.")
    if target.untitled:
        # Claude finds no conversation to resume before the first prompt, and stopping it first
        # would only end it.
        return Refusal(
            f"“{NEW_SESSION}” has no prompt yet, so Claude cannot resume it. Open it from "
            f"Claude's session list with ←, or run `claude attach {target.short_id}`."
        )
    # Checked before anything is stopped or typed: Claude would answer "not found" only after the
    # target had been stopped for nothing.
    if not same_repository(host.pane.cwd, target.cwd, repository):
        return Refusal(
            f"“{label_of(target)}” works in {display_path(target.cwd)}, outside this Claude's "
            "repository, and Claude resumes only its own repository's sessions. Open it with ← "
            f"in Claude, or run `claude attach {target.short_id}`."
        )
    if host.interactive is not None:
        # `/resume` here moves the client's own conversation to the background, still running.
        return SwitchPlan(target=target, stop_first=False, displaces=None)
    # An attached client can only resume a session that is not running, so a running target is
    # stopped first, and it must be idle so no turn is cut short. The conversation on screen may
    # be working: Claude holds the command until its turn ends, then resumes in its place.
    current = by_id.get(active) if active else None
    if current is None:
        return Refusal(
            "Cannot tell which Claude session is on screen. Switch in Claude with ←, or attach "
            f"with `claude attach {target.short_id}`."
        )
    running = target_id in by_id
    if running and target.is_working():
        return Refusal(
            f"“{target.name or target.short_id}” is still working, and Claude can only bring it "
            "here once it stops. Open it from Claude's session list with ← instead."
        )
    return SwitchPlan(target=target, stop_first=running, displaces=current)


class Cli:
    """The external commands the service runs. Tests substitute their own."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def run(self, args: list[str], timeout: float = COMMAND_TIMEOUT) -> str:
        try:
            result = subprocess.run(
                args,
                text=True,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise SessionsError(f"{args[0]}: {error}") from error
        if result.returncode != 0:
            detail = text(result.stderr) or text(result.stdout) or f"exit {result.returncode}"
            raise SessionsError(f"{' '.join(args[:3])} failed: {detail}")
        return result.stdout

    def sessions(self) -> list[Session]:
        return parse_sessions(self.run([self.settings.claude, "agents", "--json"]))

    def repository(self, path: str) -> str | None:
        """The Git repository `path` belongs to, shared by all of its worktrees, if any."""
        # A worktree that has been cleaned up still names its repository through the nearest
        # directory that remains.
        while not os.path.isdir(path) and os.path.dirname(path) != path:
            path = os.path.dirname(path)
        try:
            output = self.run(
                ["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"]
            )
        except SessionsError:
            return None
        return text(output)

    def stop(self, session: Session) -> None:
        self.run([self.settings.claude, "stop", session.short_id])

    def panes(self) -> list[Pane]:
        # Every attached session's panes, so a session's rows stay current while another is on
        # screen.
        return parse_panes(
            self.run([ROZI, "list-panes", "--scope", "attached", "--format", "json"])
        )

    def shares_replies(self) -> bool:
        """Whether Claude has the plugin that hands its replies to this service."""
        try:
            return replies.plugin_listed(
                self.run([self.settings.claude, "plugin", "list", "--json"], timeout=20.0)
            )
        except ValueError as error:
            raise SessionsError("claude plugin list --json returned invalid JSON") from error

    def offer_command(self, command: str, offered: bool) -> None:
        """List or unlist one of this extension's commands in rozi's command palette."""
        try:
            self.run([ROZI, "show-command" if offered else "hide-command", command])
        except SessionsError:
            pass

    def screen_text(self, pane_id: int) -> str:
        data = response_data(
            self.run([ROZI, "capture-pane", "--target", str(pane_id), "--format", "json"]),
            "capture-pane",
        )
        return str(data.get("text", "")) if isinstance(data, dict) else ""

    def screen(self, pane_id: int) -> Screen:
        data = response_data(
            self.run(
                [
                    ROZI,
                    "capture-pane",
                    "--target",
                    str(pane_id),
                    "--render",
                    "spans",
                    "--format",
                    "json",
                ]
            ),
            "capture-pane",
        )
        rows = data.get("frame", {}).get("rows", []) if isinstance(data, dict) else []
        return read_screen(rows)

    def type_text(self, pane_id: int, value: str) -> None:
        self.run([ROZI, "send-text", "--target", str(pane_id), value])

    def press(self, pane_id: int, key: str) -> None:
        self.run([ROZI, "send-keys", "--target", str(pane_id), key])

    def notify(self, message: str, *, error: bool = False) -> None:
        args = [ROZI, "notify", "--title", "Claude Code"]
        if error:
            args += ["--level", "error"]
        try:
            self.run(args + ["--", message[:240]])
        except SessionsError:
            pass


def switch(
    cli: Cli,
    host: Host,
    row_id: str,
    memory: HostMemory,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Put the host pane's client on the conversation of row `row_id`, or say why not.

    Never types into a prompt that holds anything. Reads the typed command back before anything
    irreversible and again right before Enter, and reports success only once Claude shows the
    target. Returns whether it did."""
    target_id = memory.session_for_row(row_id)
    pane_id = host.pane.pane_id
    if memory.pending is not None:
        cli.notify(
            f"Claude switches to “{label_of(memory.pending.plan.target)}” once it finishes "
            "responding. Select another row after that.",
            error=True,
        )
        return False
    sessions = [memory.titled(session) for session in cli.sessions()]
    screen = cli.screen(pane_id)
    memory.look(screen.agent_view, int(time.time() * 1000))
    active = shown_session(host, sessions, memory, screen.label)
    if target_id == active:
        return True
    refusal = switch_refusal(screen)
    plan = refusal or plan_switch(
        host, target_id, sessions, memory, active, cli.repository
    )
    if isinstance(plan, Refusal):
        cli.notify(plan.message, error=True)
        return False

    command = resume_command(memory.origin(plan.target).session_id)
    cli.type_text(pane_id, command)
    # Claude redraws its prompt, and opens its slash-command hints, a moment after the keys land.
    for attempt in range(VERIFY_ATTEMPTS):
        typed = cli.screen(pane_id)
        if prompt_holds(typed, command):
            break
        if attempt + 1 < VERIFY_ATTEMPTS:
            sleep(VERIFY_INTERVAL)
    if not prompt_holds(typed, command):
        cli.notify(
            "Could not confirm the switch command in Claude's prompt, so it was not sent. "
            "Check the prompt before pressing Enter.",
            error=True,
        )
        return False
    if plan.stop_first:
        cli.stop(plan.target)
        # Listed as stopped until Claude shows it, however long a queued switch waits.
        keep_stopped(memory, plan.target)
        # Stopping takes a moment, and the prompt is the user's the whole time. Read it again
        # right before Enter, so nothing typed meanwhile is submitted with the command.
        if not prompt_holds(cli.screen(pane_id), command):
            cli.notify(
                "Claude's prompt changed while switching, so nothing was sent. "
                f"“{label_of(plan.target)}” was stopped and can be selected again.",
                error=True,
            )
            return False
    cli.press(pane_id, "Enter")
    for attempt in range(CONFIRM_ATTEMPTS):
        sleep(CONFIRM_INTERVAL)
        outcome, queued = settle(cli, memory, plan, host, command)
        if outcome is not None:
            return outcome
        if queued:
            # Claude is responding and holds the command until the turn ends; the polls follow it.
            memory.pending = PendingSwitch(
                plan=plan, host=host, command=command, queued_at=int(time.time() * 1000)
            )
            cli.notify(f"Claude switches to “{label_of(plan.target)}” once it finishes responding.")
            return False
    give_up(cli, memory, plan)
    return False


def settle(
    cli: Cli, memory: HostMemory, plan: SwitchPlan, host: Host, command: str
) -> tuple[bool | None, bool]:
    """One look at a sent switch: whether it happened, `None` while undecided, and whether
    Claude still holds it queued. Records the outcome and reports a refusal."""
    shown = cli.screen_text(host.pane.pane_id)
    failure = switch_failure(shown, command)
    if failure is not None:
        if any(gone in failure for gone in GONE_FAILURES):
            # Nothing to resume, such as a conversation that never got a first prompt.
            memory.displaced.pop(plan.target.session_id, None)
        cli.notify(f"Claude did not switch: {failure}", error=True)
        return False, False
    if switch_confirmed(plan, host, shown, cli.sessions(), memory.origin(plan.target)):
        memory.last_target = plan.target.session_id
        memory.displaced.pop(plan.target.session_id, None)
        if plan.displaces is not None:
            displaced = plan.displaces
            if displaced.is_working():
                # Claude switched only once its turn had ended.
                displaced = replace(displaced, state="done", status="idle")
            memory.displaced[displaced.session_id] = displaced
        return True, False
    return None, any(marker in shown for marker in QUEUED_MARKERS)


def give_up(cli: Cli, memory: HostMemory, plan: SwitchPlan) -> None:
    """No answer either way. Claude may still switch, so nothing is recorded as on screen: the
    active row keeps following what Claude itself shows."""
    cli.notify(
        f"Could not confirm that Claude switched to “{label_of(plan.target)}”. "
        "Check the pane before selecting another row.",
        error=True,
    )


def follow_pending(cli: Cli, memory: HostMemory, now_ms: int) -> None:
    """Settle a switch Claude queued behind a running turn, once the turn has ended."""
    pending = memory.pending
    if pending is None:
        return
    outcome, queued = settle(cli, memory, pending.plan, pending.host, pending.command)
    if outcome is not None:
        memory.pending = None
        return
    if queued:
        pending.unqueued_at = None
        if now_ms - pending.queued_at <= QUEUE_LIMIT_MS:
            return
    elif pending.unqueued_at is None:
        pending.unqueued_at = now_ms
        return
    elif now_ms - pending.unqueued_at <= SETTLE_MS:
        return
    memory.pending = None
    give_up(cli, memory, pending.plan)


def prompt_holds(screen: Screen, command: str) -> bool:
    return screen.composer is not None and screen.composer.text == command


def label_of(session: Session) -> str:
    return session.name or session.short_id


def keep_stopped(memory: HostMemory, session: Session) -> None:
    """Keep listing a session this service stopped, so stopping it never loses its row."""
    memory.displaced[session.session_id] = session


def switch_confirmed(
    plan: SwitchPlan,
    host: Host,
    shown: str,
    sessions: list[Session],
    conversation: Session | None = None,
) -> bool:
    """Whether Claude now shows `plan.target`, from evidence that names the target.

    Claude draws the session it shows above its prompt. That label confirms the switch when it
    names the target and nothing else, and refutes it when it names only another conversation.
    Claude draws no label right after `/resume` from a client's own conversation, so there the
    conversation leaving the client confirms it: the command named the target by its full id,
    and Claude refused nothing. When the label names several, only the process can tell: a
    session resumed in place runs in the worker that showed the conversation it replaced.

    `conversation` is the conversation the target continues when it was first listed under
    another id. Resumed, Claude names and lists it as that conversation again.
    """
    target = plan.target
    conversation = conversation or target
    ids = {target.session_id, conversation.session_id}
    label = text_label(shown)
    names_target = label is not None and label in session_names(target) | session_names(
        conversation
    )
    others = [session for session in sessions if session.session_id not in ids]
    others += [session for session in (host.interactive, plan.displaces) if session is not None]
    names_other = label is not None and any(label in session_names(other) for other in others)
    if names_target and not names_other:
        return True
    if names_other and not names_target:
        return False
    if host.interactive is not None:
        own = host.interactive.session_id
        return label is None and not any(
            session.session_id == own and session.kind == "interactive" for session in sessions
        )
    if plan.displaces is None:
        return False
    running = next((s for s in sessions if s.session_id in ids), None)
    return running is not None and running.pid is not None and running.pid == plan.displaces.pid


def session_names(session: Session) -> set[str]:
    """Every way Claude may name `session` above its prompt."""
    if session.replaced:
        return {session.session_id}
    names = (session.name, session.worker_name, session.short_id, session.session_id)
    return {name for name in names if name}


def write_line(stream: Any, value: object) -> None:
    stream.write(json.dumps(value, separators=(",", ":")) + "\n")
    stream.flush()


@dataclass
class Publisher:
    token: int
    process: subprocess.Popen[str]


class SessionsService:
    def __init__(self, settings: Settings, cli: Cli | None = None) -> None:
        self.settings = settings
        self.cli = cli or Cli(settings)
        self.replies = replies.Replies()
        self.messages: queue.Queue[tuple[object, ...]] = queue.Queue()
        self.publishers: dict[PaneKey, Publisher] = {}
        self.memory: dict[PaneKey, HostMemory] = {}
        # The pane each background session is listed in, kept between polls; see `assign_owners`.
        self.owners: dict[str, PaneKey] = {}
        self.hosts: dict[PaneKey, Host] = {}
        # The conversation each pane showed at the last poll.
        self.shown: dict[PaneKey, str | None] = {}
        # The last poll's background sessions by worker id, as Claude listed them, and the names a
        # worker kept from a conversation it no longer runs; see `follow_resumes`.
        self.workers: dict[str, Session] = {}
        self.stale_names: dict[str, str] = {}
        # The session name each attached client showed when last read, to notice a switch.
        self.labels: dict[PaneKey, str | None] = {}
        self.next_token = 1
        self.reported_error: str | None = None

    def start_publisher(self, key: PaneKey) -> Publisher:
        token = self.next_token
        self.next_token += 1
        environment = os.environ.copy()
        # These name the pane a publish stream belongs to, and it stays with that session's pane
        # whichever session is on screen.
        instance, pane_id = key
        environment["ROZI_PANE"] = str(pane_id)
        if instance:
            environment["ROZI_SESSION_INSTANCE"] = instance
        else:
            environment.pop("ROZI_SESSION_INSTANCE", None)
        # `--kind agent`: each row is a Claude conversation, so rozi's Agents tab and picker list it
        # with the other agents.
        process = subprocess.Popen(
            [ROZI, "publish", "--kind", "agent"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env=environment,
        )
        publisher = Publisher(token=token, process=process)
        self.publishers[key] = publisher

        def read() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                row_id = activation(line)
                if row_id is not None:
                    self.messages.put(("activate", key, token, row_id))
            process.wait()
            self.messages.put(("closed", key, token))

        threading.Thread(target=read, name=f"publish-{pane_id}", daemon=True).start()
        return publisher

    def stop_publisher(self, key: PaneKey) -> None:
        publisher = self.publishers.pop(key, None)
        if publisher is None:
            return
        try:
            if publisher.process.stdin is not None:
                publisher.process.stdin.close()
        except OSError:
            pass
        try:
            publisher.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            publisher.process.kill()

    def publish(self, key: PaneKey, rows: list[dict[str, object]]) -> None:
        memory = self.memory.setdefault(key, HostMemory())
        publisher = self.publishers.get(key)
        if publisher is None:
            if not rows:
                return
            publisher = self.start_publisher(key)
            memory.published = None
            memory.replied = {}
        responses = self.replies.unsent(rows, memory.replied)
        if memory.published == rows and not responses:
            return
        try:
            assert publisher.process.stdin is not None
            # One reply a line keeps an update within rozi's limit. A turn's end and its reply go
            # together. A rozi before 0.0.44 ignores `responses`.
            for response in responses:
                write_line(publisher.process.stdin, {"rows": rows, "responses": [response]})
            if not responses:
                write_line(publisher.process.stdin, {"rows": rows})
            memory.published = rows
        except (BrokenPipeError, OSError):
            # The pane or its session went away. Try again next poll.
            self.stop_publisher(key)

    def follow_resumes(self, sessions: list[Session]) -> list[Session]:
        """Follow conversations resumed inside a background worker, and return `sessions` without
        the names workers kept from the conversations they replaced.

        The resumed conversation stays in the replaced one's pane. Where a pane showed the replaced
        one, the client now shows the resumed one, and the replaced one stays listed as stopped, as
        after a switch made from its row. Claude keeps the worker's name when the resumed
        conversation has none, so that name is not shown for it.
        """

        def named(session: Session) -> Session:
            stale = self.stale_names.get(session.session_id)
            if stale and stale == session.name:
                return replace(session, name=None, worker_name=stale)
            return session

        for before, now in resumed_in_place(self.workers, sessions):
            if before.session_id in self.owners:
                self.owners[now.session_id] = self.owners.pop(before.session_id)
            for key, memory in self.memory.items():
                if memory.seen is not None and before.session_id in memory.seen:
                    # Not a new worker, so never the client's own conversation moving out.
                    memory.seen.add(now.session_id)
                if self.shown.get(key) == before.session_id:
                    memory.last_target = now.session_id
                    memory.displaced.setdefault(before.session_id, named(before))
            if now.name is not None and now.name == before.name:
                self.stale_names[now.session_id] = now.name
        self.workers = {
            session.short_id: session for session in sessions if session.kind == "background"
        }
        names = {session.session_id: session.name for session in sessions}
        self.stale_names = {
            session_id: name
            for session_id, name in self.stale_names.items()
            if names.get(session_id) == name
        }
        return [named(session) for session in sessions]

    def poll(self) -> None:
        sessions = self.follow_resumes(self.cli.sessions())
        hosts = {host.pane.key: host for host in classify(self.cli.panes(), sessions)}
        self.hosts = hosts
        # A pane is gone when no attached session lists it. A session off screen is still listed.
        for key in set(self.publishers) - set(hosts):
            self.stop_publisher(key)
        for key in set(self.memory) - set(hosts):
            del self.memory[key]
        labels: dict[PaneKey, str | None] = {}
        for key, host in hosts.items():
            memory = self.memory.setdefault(key, HostMemory())
            label = None
            now = int(time.time() * 1000)
            if host.interactive is None and not host.pane.on_screen:
                # A screen can be read only while its session is on screen. Until it is back, the
                # client is taken to show what it showed at the last look.
                labels[key] = self.labels.get(key)
                follow_moved(memory, host, sessions, now)
                continue
            memory.working = None
            if host.interactive is None:
                try:
                    shown = self.cli.screen_text(host.pane.pane_id)
                    label = text_label(shown)
                    memory.working = text_working(shown)
                    memory.look(text_agent_view(shown), now)
                except SessionsError:
                    label = None
            labels[key] = label
            if memory.pending is not None and host.pane.on_screen:
                try:
                    follow_pending(self.cli, memory, now)
                except SessionsError:
                    pass
            follow_moved(memory, host, sessions, now)
        shown = {
            key: shown_session(host, sessions, self.memory[key], labels[key])
            for key, host in hosts.items()
        }
        for key, host in hosts.items():
            if host.pane.on_screen:
                learn_title(self.memory[key], host, sessions, shown[key])
        self.shown = shown
        self.owners = assign_owners(
            list(hosts.values()), sessions, shown, self.memory, self.owners, self.settings.scope
        )
        for key, host in hosts.items():
            rows = host_rows(
                host,
                sessions,
                self.settings.scope,
                self.memory[key],
                labels[key],
                self.owners,
                forget_ms=self.settings.forget_ms,
            )
            self.publish(key, rows)

    def activate(self, key: PaneKey, row_id: str) -> None:
        host = self.hosts.get(key)
        # Pane ids repeat across sessions, and switching types into the pane the id names now.
        if host is None or not host.pane.on_screen:
            return
        if not self.settings.switching:
            self.cli.notify("Switch to this session in Claude with ←, or with /resume.")
            return
        memory = self.memory.setdefault(key, HostMemory())
        try:
            switch(self.cli, host, row_id, memory)
        except SessionsError as error:
            self.cli.notify(f"Could not switch Claude's session: {error}", error=True)
        # Show the result at once rather than at the next poll.
        memory.published = None

    def report(self, error: str | None) -> None:
        # One line per distinct failure: a missing `claude` would otherwise log every poll.
        if error is not None and error != self.reported_error:
            print(error, file=sys.stderr, flush=True)
        self.reported_error = error

    def handle(self, message: tuple[object, ...]) -> bool:
        """Act on one queued message; False once the service should stop."""
        kind = message[0]
        if kind == "stop":
            return False
        if kind == "closed":
            key, token = message[1], message[2]
            current = self.publishers.get(key)  # type: ignore[arg-type]
            if current is not None and current.token == token:
                self.publishers.pop(key)  # type: ignore[arg-type]
        elif kind == "activate":
            key, token, row_id = message[1], message[2], message[3]
            current = self.publishers.get(key)  # type: ignore[arg-type]
            if current is not None and current.token == token:
                self.activate(key, str(row_id))  # type: ignore[arg-type]
        return True

    def label_changed(self) -> bool:
        """Whether an attached client now names another session above its prompt than at the last
        look, or opened or left Claude's session list.

        Claude lists a session in `claude agents --json` only moments after the client opens it, but
        the client names it at once. A client running its own conversation shows no label, and is
        left to the poll."""
        labels: dict[PaneKey, str | None] = {}
        browsing_changed = False
        now = int(time.time() * 1000)
        for key, host in self.hosts.items():
            if host.interactive is not None:
                continue
            if not host.pane.on_screen:
                labels[key] = self.labels.get(key)
                continue
            try:
                shown = self.cli.screen_text(host.pane.pane_id)
            except SessionsError:
                labels[key] = self.labels.get(key)
                continue
            labels[key] = text_label(shown)
            memory = self.memory.get(key)
            if memory is not None:
                browsing = text_agent_view(shown)
                browsing_changed |= browsing != memory.browsing
                memory.look(browsing, now)
        changed = any(
            key in self.labels and label != self.labels[key] for key, label in labels.items()
        )
        self.labels = labels
        return changed or browsing_changed

    def run(self) -> int:
        while True:
            try:
                self.poll()
                self.report(None)
            except SessionsError as error:
                self.report(str(error))
            deadline = time.monotonic() + self.settings.poll_seconds
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    message = self.messages.get(timeout=min(remaining, LABEL_INTERVAL))
                except queue.Empty:
                    if self.label_changed():
                        break
                    continue
                if not self.handle(message):
                    return 0
                if message[0] == "client":
                    break

    def close(self) -> None:
        for key in list(self.publishers):
            self.stop_publisher(key)


def activation(line: str) -> str | None:
    """The row id in one line of a publish stream's output, if it is an activation."""
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(value, dict):
        return None
    return text(value.get("activate"))


def client_changed(line: str) -> bool:
    """Whether one rozi event is a Claude client starting or exiting in a pane.

    A pane is a client by its program or by rozi detecting Claude in it (see `Pane.runs_claude`),
    so both count: the program starting or exiting, and a Claude agent appearing or going. A Claude
    agent changing state does not change which panes are clients.
    """
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return False
    if not isinstance(event, dict) or not isinstance(data := event.get("data"), dict):
        return False
    if event.get("event") == "agent-state-changed":
        return text(data.get("agent")) == "claude" and not (
            text(data.get("state")) and text(data.get("previous_state"))
        )
    return any(
        (text(data.get(field)) or "").casefold() in CLIENT_PROGRAMS
        for field in ("program", "previous_program")
    )


def watch_clients(messages: "queue.Queue[tuple[object, ...]]") -> threading.Thread:
    """Queue a poll as soon as a Claude client starts or exits in a pane, so its rows come and go
    at once instead of at the next poll.

    A rozi without these events refuses the stream, and the poll alone remains.
    Claude's own session list changes without any rozi event, so the poll stays either way.
    """

    def read() -> None:
        try:
            with subprocess.Popen(
                [ROZI, "subscribe", "foreground-changed", "agent-state-changed"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            ) as stream:
                assert stream.stdout is not None
                for line in stream.stdout:
                    if client_changed(line):
                        messages.put(("client",))
        except OSError:
            pass

    thread = threading.Thread(target=read, name="clients", daemon=True)
    thread.start()
    return thread


def watch_host(messages: "queue.Queue[tuple[object, ...]]", fd: int = 0) -> bool:
    """Queue a stop once rozi is gone; False when this rozi gives no way to tell.

    rozi holds a service's stdin pipe open for as long as it runs and never writes to it, so end of
    file means rozi exited, even if it was killed before it could stop this service. Older rozi
    releases hand services `/dev/null`, which is at end of file from the start, so only a pipe is
    watched.
    """
    try:
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            return False
    except OSError:
        return False

    def wait() -> None:
        try:
            while os.read(fd, 4096):
                pass
        except OSError:
            pass
        messages.put(("stop",))

    threading.Thread(target=wait, name="host", daemon=True).start()
    return True


def offer_sharing_replies(cli: Cli) -> None:
    """List the command that installs the replies plugin while a host's Claude lacks it. It is
    never unlisted from here, because another host's Claude may still lack it."""
    try:
        if not cli.shares_replies():
            cli.offer_command(replies.SHARE_COMMAND, True)
    except SessionsError:
        pass


def main() -> int:
    if os.environ.get("ROZI_EXTENSION") != EXTENSION_ID:
        print(f"{EXTENSION_ID} must be launched by Rozi", file=sys.stderr)
        return 2
    service = SessionsService(Settings.from_environment(dict(os.environ)))

    def stop(_signum: int, _frame: object) -> None:
        service.messages.put(("stop",))

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    watch_host(service.messages)
    watch_clients(service.messages)
    threading.Thread(target=offer_sharing_replies, args=(service.cli,), daemon=True).start()
    try:
        return service.run()
    finally:
        service.close()


if __name__ == "__main__":
    raise SystemExit(main())
