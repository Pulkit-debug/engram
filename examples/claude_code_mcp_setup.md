# Engram in Claude Code

```bash
pipx install engram-devops
engram init --path ~/code                # index your repos
engram hook-install --target claude-code # check commands before they run
engram mcp install --target claude-code  # let Claude ask questions
```

Restart Claude Code. The two installs are independent; use either or both.

## The hook

`hook-install` adds a `PreToolUse` entry to `~/.claude/settings.json` and leaves your other hooks
alone. From then on, for every command in Claude Code's Bash tool, or its PowerShell
tool on Windows:

| Engram says | Claude Code |
|---|---|
| proceed | carries on with its normal permission rules |
| confirm | asks you, with the reasons |
| block | refuses, and Claude sees why |

Only destroying something in production is blocked. If you do want to run it, run it yourself in a
terminal, or restart Claude Code with `ENGRAM_HOOK_ALLOW=red`; each use of that is recorded.
`engram log` lists what was stopped, asked or let through, and `engram diagnose` checks that the
hook really works.

If Engram itself fails, destructive commands become a question and everything else runs. Start
Claude Code with `ENGRAM_HOOK_STRICT=1` to refuse instead.

This is a guard rail for commands Engram recognises. A Python script
or another MCP server gets past it.

Remove it with `engram hook-uninstall`.

## The MCP server

Ask something like *"What depends on the payments database?"* or *"Where is DATABASE_URL set?"*
Claude picks the tool.

To register it by hand:

```bash
claude mcp add engram -- engram-mcp
```

## If something is wrong

| | |
|---|---|
| The tools do not show up | `engram mcp install --target claude-code --dry-run` prints the file and entry. Then run `/mcp` in Claude Code. |
| `command not found: engram` | Run `pipx ensurepath` and open a new terminal. |
| Answers are out of date | Run `engram index` again. It reads only files that changed. |
| Nothing is found | `engram status` shows what is indexed, `engram diagnose` where. |
