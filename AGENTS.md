# claude-rozi-sessions agent guide

## Mission

Show every Claude Code background session as its own rozi agent row, grouped by the worktree it
works in. The repository is a rozi extension: a manifest and one supervised Python service. It is
also a Claude Code marketplace with one plugin, `plugins/rozi-replies`, whose `Stop` hook hands
replies to the service.

## Commands

- Unit tests: `python3 -m unittest discover tests -p 'test_*.py'`
- Manifest validation: `rozi extensions check .`
- Claude plugin validation: `claude plugin validate --strict .` and the same on
  `plugins/rozi-replies`
- Whitespace check: `git diff --check`

## Workflow rules

- Use only public interfaces: `claude agents --json`, `claude stop`, `git rev-parse`, Claude's
  `/resume` command, and rozi's documented CLI (`list-panes`, `capture-pane`, `send-text`,
  `send-keys`, `notify`, `publish`) and extension environment. Never read Claude's or rozi's
  private state files. A reply comes from the hook's `last_assistant_message`, never from a
  transcript.
- The plugin reports replies only, never state: hook-reported state got stuck and was removed. The
  user installs it with a command; the service never changes Claude's settings by itself.
- Bump `version` in `plugins/rozi-replies/.claude-plugin/plugin.json` when the plugin changes.
- Never type into Claude's prompt unless the screen shows an empty prompt, no dialog, no session
  list, and no streaming turn. Read the typed command back before pressing Enter, and do anything
  irreversible (`claude stop`) only after that read-back succeeds.
- Keep the service standard-library Python 3 with no third-party dependencies.
- A published row status must be `working`, `idle`, `blocked`, `done`, or `error`; rozi reads
  any other status word as a live run.
- Keep `README.md` in sync with behavior, settings, and `min_rozi`.
- Bump `version` in `extension.toml` with every change users install: patch for a fix, minor for a
  feature or setting. rozi offers an update whenever the remote moves, and labels one without a new
  version only by its commit hash.
- Update this guide when durable repository conventions change.

## Commits

- Use Conventional Commits and include a DCO `Signed-off-by` trailer.
- Do not commit local configuration, credentials, runtime data, or `__pycache__`.
