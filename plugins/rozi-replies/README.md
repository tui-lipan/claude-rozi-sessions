# rozi-replies

A Claude Code plugin with one `Stop` hook. It hands the final reply of each turn to
[claude-rozi-sessions](https://github.com/tui-lipan/claude-rozi-sessions) and to the
[rozi](https://github.com/tui-lipan/rozi) pane Claude runs in. It reports no state and never changes
what Claude does.

The latest reply of each conversation is kept in `~/.cache/claude-rozi-sessions/replies`, readable
only by you, and removed after a week.
