# claude-rozi-sessions

Claude Code can run many conversations from one client: its own, plus background sessions that
each often work in their own Git worktree. rozi sees that client as a single pane. This extension
lists every conversation as its own row in that pane, so rozi's Agents sidebar tab and Agents view
show each one's state under the repository and branch it works in. Selecting a row switches the
client to that conversation.

![rozi's Agents sidebar tab listing Claude Code conversations by repository and branch](docs/screenshot.webp)

## Requirements

- rozi 0.0.40 or newer, on the client and on every host you attach sessions on
- Claude Code 2.1.285 or newer, for `claude agents --json` and `/resume` of a background session
- Python 3 available as `python3`, and `claude`, on each host that runs Claude Code
- Linux or macOS. See [Limits](#limits).

## Install

From rozi's **Extensions…** palette entry, open the **Discover** tab and install
`claude-rozi-sessions`. Or use the CLI:

```bash
rozi extensions install https://github.com/tui-lipan/claude-rozi-sessions.git
rozi run-action reload-extensions
```

Later releases can be applied with `rozi extensions update claude-rozi-sessions`.

Start `claude` in a rozi pane and send work to the background from it.

## What is listed

The supervised `claude-rozi-sessions.watch` service polls `claude agents --json` and
`rozi list-panes`, and polls again at once when a Claude client starts or exits in a pane, on a
rozi that reports `foreground-changed` and `agent-state-changed`. A pane is a Claude client when Claude Code runs in it and rozi can read its
foreground process group. The client is in one of two modes:

- **Running its own conversation.** Claude lists that conversation as an interactive session whose
  process is in the pane's foreground process group. It is the active row. Claude gives this
  conversation a generated name such as `myproject-c3` for as long as it runs, so the row shows the
  title Claude puts on the terminal instead, or "New session" until Claude has titled it.
- **Attached.** After the client switches to a background session, or opens Claude's session list,
  it runs no conversation of its own. The active row is the session whose name Claude shows above
  its prompt, or the last one this extension switched to. When several sessions share that name,
  it is the one whose turn runs exactly while the client's screen shows a turn running, and it
  stays the active row after its turn ends until something else says otherwise. Claude shows no
  name for a session waiting for its first prompt, so when ← sends such a conversation to the
  background, its "New session" row is the active row whenever the client returns to it. Claude
  keeps listing that conversation by its ID after its first prompt, so its row takes the title
  Claude puts on the terminal while the client shows it. While the client shows Claude's session
  list, no row is active.

Background sessions are listed too, each with the directory it works in, so rozi groups it by
that directory's project and branch. Interactive sessions in other terminals are listed where they
run, not here. A background session waiting for its first prompt is left out until Claude titles
it, unless it is the client's own conversation sent there by ←; open the others from Claude's
session list.

`/resume` or `/clear` typed into a client attached to a background session runs another
conversation in that session's place, and Claude keeps listing and labelling it under the replaced
conversation's name until the new one has its own. The new conversation is then the active row,
titled from the terminal until then, and the replaced one stays listed as stopped, as after a
switch from its row.

With Claude clients in several panes, each background session is listed in one of them only:

1. The pane attached to it.
2. Otherwise the pane whose own conversation went to the background as that session.
3. Otherwise the pane it was last listed in, while that pane still runs Claude.
4. Otherwise the Claude pane working nearest above the session's directory, the lowest pane number
   on a tie. With `scope = "all"`, a session no pane's directory contains goes to the lowest pane.

Rows are ordered by when each conversation started, the client's own included, and a row keeps the
place it was first published in. rozi names a pane's rows by position (`Claude Code #2`), so
switching never renumbers them. A conversation that moves, such as the client's own one going to
the background, keeps its row: its ID, its place, and the run history rozi keeps for it.

A quiet row you have seen leaves the list once it has been off screen for `forget_minutes`: an idle
or stopped conversation, or a finished one shown since its turn ended. A finished turn you have not
looked at stays, as does a conversation waiting on its own task. A row comes back in its place when
its conversation changes state, and Claude's own session list (←) still has it.

| Claude Code reports | Row status |
| --- | --- |
| The client's own conversation: `busy` | `working` |
| The client's own conversation: `idle`, after a turn ran in it | `done` |
| `status` `waiting`: a permission prompt, question, or other dialog is open | `blocked`, with Claude's reason, such as "Permission prompt" |
| `working`, while Claude reports it busy | `working` |
| `working`, while Claude reports it idle: its turn ended but the task is not marked finished | `idle`, reason "Waiting" |
| `blocked` with no dialog open | `done`, reason "Awaiting your reply" |
| `blocked`, for a session waiting for its first prompt | `idle`, titled "New session" |
| `done` | `done` |
| `idle` | `idle` |
| `stopped` | `idle`, reason "Stopped" |
| Stopped by a switch, see [Switch sessions](#switch-sessions) | `done` after a finished turn, otherwise `idle`; reason "Stopped" |
| `failed`, `error`, `errored`, or `crashed` | `error`, reason "Session failed" |
| Anything else | `working` while Claude reports it busy, otherwise `idle` |

Failure reporting requires a Rozi build that supports the `error` agent state.

Claude also reports `blocked` once a turn has finished, when its reply ends with a question or
asks you to choose, and for a session waiting for its first prompt. No dialog is open then, so the
row shows the turn as `done` and keeps `blocked` for a session that cannot continue until you
answer it. A session waiting for its first prompt still carries its ID as its name, since Claude
titles a session after that prompt, so its row is an `idle` "New session" instead.

## Switch sessions

Selecting a row focuses the pane, and then this extension switches the client to that
conversation. It types `/resume <session-id>` into Claude's prompt, reads it back from the screen,
and only then presses Enter.

- **From the client's own conversation**, `/resume` moves that conversation to the background,
  where it keeps running, and attaches the selected one. Claude lists it there under a new session
  ID while keeping its transcript under the first, so the extension keeps its row under the first
  ID, and resumes it by that ID when it is selected again.
- **From an attached client**, Claude refuses to resume a session that is still running. The
  extension follows Claude's own advice and runs `claude stop <id>` on the selected session first,
  then resumes it in place. The conversation that was on screen stops, saved and resumable, and
  stays listed as a stopped row so it can be selected again.

The extension does not switch, and says why in a rozi notification, when:

- Claude's prompt holds unsent text. Claude's placeholder text does not count.
- Claude is showing a question, an approval dialog, or any screen without its prompt.
- Claude is showing its session list, where it does not run `/resume`. Open the session there, or
  press Esc to return to a conversation first.
- From an attached client, the selected session is still working. Stopping it would cut its turn
  short.
- The selected session works in another repository than the Claude client. Claude's `/resume`
  finds only the client's own repository's sessions, in its directory or another Git worktree of
  the same repository, so the extension never stops or types anything for it. Open it with ← in
  Claude, or with `claude attach <id>`.
- It cannot tell which session an attached client shows, because no name matches exactly one row.
- The selected session has ended.
- The selected session is waiting for its first prompt. Claude cannot resume it, and stopping it
  would only end it. Open it with ← in Claude, or with `claude attach <id>`.

While Claude is responding, the switch does not interrupt it. Claude queues the command and runs
it once the turn ends, and the extension says so in a notification and follows the queued switch
until it happens: the conversation on screen finishes its turn first. Selecting another row
meanwhile is refused, so switches do not pile up in Claude's queue. Clearing the queue in Claude
cancels the switch.

If the command does not read back exactly, for example because someone typed at the same moment,
it is left in the prompt unsent. When the selected session has to be stopped first, the prompt is
read again after stopping it, right before Enter; if it changed, nothing is sent and the stopped
session stays listed to be selected again.

A switch counts only once Claude names the selected session above its prompt: its name, or its
short ID when it has none. A label that names another session means the switch did not happen.
Claude draws no name right after a switch from the client's own conversation, so there the switch
counts once that conversation leaves the client and Claude has refused nothing.
When the name is shared, an attached client's switch is confirmed instead by the session now
running in the worker that showed the conversation it replaced. If Claude refuses, the notification
quotes Claude's answer. A conversation Claude cannot find, such as one that never got a first
prompt, is no longer listed. If there is no confirmation within ten seconds of sending the switch,
or of a queued switch's turn ending, or a queued switch waits more than 30 minutes, a notification
says so, and the active row keeps following what Claude itself shows.

To list sessions without ever typing into Claude, set `switching = false`.

## Share replies

The extension can also hand rozi the final reply of each turn, exactly as Claude wrote it.
`rozi agents response`, `rozi agents prompt --result`, and clients that show replies then use it
instead of reading Claude's screen. Background conversations are covered too.

Claude Code gives a reply only to a hook, so this needs a small Claude Code plugin. Run **Share
Claude's replies with rozi** from the command palette, then restart Claude where it already runs.
The command is listed while Claude lacks the plugin, and runs on the host of the session on screen:

```bash
claude plugin marketplace add tui-lipan/claude-rozi-sessions
claude plugin install rozi-replies@claude-rozi-sessions
```

The plugin has one `Stop` hook. It reports no state and changes nothing Claude does. It keeps the
latest reply of each conversation in `~/.cache/claude-rozi-sessions/replies`, readable only by you,
for a week. This includes conversations outside rozi.

Replies need rozi 0.0.44 or newer. While no rozi client is attached, this service does not run; a
rozi with the `agent-replies` capability then takes replies from the hook itself, except those of
background conversations.

To stop, run `claude plugin uninstall rozi-replies@claude-rozi-sessions`.

## Settings

Override the defaults in rozi's `config.toml`:

```toml
[extensions.claude-rozi-sessions]
claude = "claude"   # the Claude Code executable
poll_seconds = 2    # 0.5 to 60
scope = "all"       # or "cwd"
switching = true    # false: never type into Claude
forget_minutes = 30 # 0: keep quiet rows listed
```

With `scope = "all"`, every background session on the machine is listed in some Claude pane, like
Claude's own session list. With `scope = "cwd"`, a session no pane is attached to or has sent to
the background is listed only in a pane whose directory contains it. Use `cwd` when you run Claude
clients in several panes for different projects.

## Limits

- **Windows.** rozi reports no foreground process group there, and Python cannot read one, so no
  pane is recognised as a Claude client. Rows are not published.
- **Remote panes.** The service runs on each host with an attached session and lists that host's
  Claude Code sessions. A rozi client older than 0.0.44 tells it no process of a remote session's
  panes, so on such a client the panes of a remote session are left alone.
- **Sessions of other repositories** are listed with `scope = "all"` but cannot be switched to from
  this pane, because Claude resumes only its own repository's sessions. Use `scope = "cwd"` to
  list only the pane's own.
- **Switching between running sessions from an attached client** stops the selected session first.
  Claude offers no supported way to attach another running session from a client that is already
  attached, other than navigating its session list by hand with ←.
- **The active row of an attached client** comes from the session name Claude draws above its
  prompt, read every half second, so a switch made in Claude shows within about a second. Two
  sessions with the same name make it ambiguous; the last switch made here is used instead, and
  then whichever of them runs a turn while the screen shows one. When nothing decides, no row is
  active, and `rozi agents prompt` and `read` refuse to target any of the pane's sessions.
- Switching reads Claude's screen. A future Claude release that redraws its prompt differently
  makes the extension refuse to switch rather than guess.
- The service runs on a host only while a rozi client with the extension has a session attached
  there. It keeps the rows of every session attached on its host current, on screen or not, but
  types into and reads the screen of a Claude client only while its session is on screen, so the
  active row of a client off screen is the one it showed at the last look. The service exits on
  its own when that client is gone. A missing `claude` shows up as no rows; run
  `rozi extensions logs claude-rozi-sessions` on that host to see why.

## Development

```bash
python3 -m unittest discover tests -p 'test_*.py'
rozi extensions check .
rozi extensions install --link .
```

## License

MPL-2.0. Contributions require a DCO sign-off.
