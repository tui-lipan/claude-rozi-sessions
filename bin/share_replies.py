#!/usr/bin/env python3
"""Install the `rozi-replies` Claude Code plugin, when the user asks for it from the command palette.

Everything goes through Claude Code's public `claude plugin` commands, and running it again is
harmless.
"""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True

import claude_sessions as cs  # noqa: E402
import replies  # noqa: E402

# Cloning the marketplace repository can take a while on a slow connection.
INSTALL_TIMEOUT = 180.0


def install(cli: cs.Cli) -> None:
    claude = cli.settings.claude
    try:
        if cli.shares_replies():
            cli.offer_command(replies.SHARE_COMMAND, False)
            cli.notify("Claude already has the rozi-replies plugin.")
            return
        cli.run(
            [claude, "plugin", "marketplace", "add", replies.MARKETPLACE_SOURCE],
            timeout=INSTALL_TIMEOUT,
        )
        cli.run(
            [claude, "plugin", "install", f"{replies.PLUGIN}@{replies.MARKETPLACE}"],
            timeout=INSTALL_TIMEOUT,
        )
    except cs.SessionsError as error:
        cli.notify(f"Could not install Claude's rozi-replies plugin: {error}", error=True)
        return
    cli.offer_command(replies.SHARE_COMMAND, False)
    cli.notify("Claude now shares its replies with rozi. Restart Claude where it already runs.")


def main() -> int:
    if os.environ.get("ROZI_EXTENSION") != cs.EXTENSION_ID:
        print(f"{cs.EXTENSION_ID} must be launched by Rozi", file=sys.stderr)
        return 2
    install(cs.Cli(cs.Settings.from_environment(dict(os.environ))))
    # Every outcome was reported with `rozi notify`; a failing exit would add a vaguer second one.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
