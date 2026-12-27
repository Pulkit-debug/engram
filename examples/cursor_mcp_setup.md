# Engram in Cursor

```bash
pipx install engram-devops
engram init --path ~/projects
engram mcp install --target cursor
```

This adds `engram` to `~/.cursor/mcp.json` and leaves other servers alone. Restart Cursor, then ask
in agent mode:

> Use engram to check what `terraform destroy` would delete in infra/prod.

To add it by hand:

```json
{ "mcpServers": { "engram": { "command": "engram-mcp" } } }
```

If Cursor cannot find `engram-mcp`, use the full path that `which engram-mcp` prints.

**There is no hook for Cursor.** Nothing is blocked: the agent has to decide to ask. A rule helps,
for example in `AGENTS.md`:

> Before any command that deletes or destroys infrastructure, call Engram's `blast_radius` tool with
> the exact command. If it says `block`, do not run it. If it says `confirm`, ask first.

`engram emit-agents-md` writes a similar instruction, together with a list of production resources.
