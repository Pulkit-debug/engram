# Engram in Codex, Copilot CLI and Cursor

```bash
pipx install engram-devops
engram init --path ~/code
engram hook-install                      # check commands before they run
engram mcp install --target all          # let the agent ask questions
```

Both installs find the agents you have. To pick one, add `--target codex`, `copilot` or `cursor`.
`engram diagnose` starts each hook once and says whether it works.

## Checking commands

| | Codex | Copilot CLI | Cursor |
|---|---|---|---|
| File | `~/.codex/hooks.json` | `~/.copilot/hooks/engram.json` | `~/.cursor/hooks.json` |
| Destroys production | refused | refused | refused |
| Engram has a question | refused, with how to go ahead | you are asked; refused if nobody can answer | you are asked |
| Afterwards | trust the hook under `/hooks` | restart it | restart it |

Your other hooks in these files stay as they are. `engram hook-uninstall` removes only Engram's.

**Codex runs a hook only after you have trusted it.** Until you do that under `/hooks`, Codex skips
it without a word, and nothing is checked. The same goes after an Engram update that moves the
program.

To let one session through, start the agent with `ENGRAM_HOOK_ALLOW=red`, or `orange` for questions
outside production. Each use is recorded, and `engram log` shows it.

## Asking questions

`mcp install` covers Codex (`~/.codex/config.toml`) and Cursor (`~/.cursor/mcp.json`). Then ask, for
example:

> Use engram to check what `terraform destroy` would delete in infra/prod.

To add it by hand to any MCP client:

```json
{ "mcpServers": { "engram": { "command": "engram-mcp" } } }
```

If the client cannot find `engram-mcp`, use the full path that `which engram-mcp` prints.

## An agent without hooks

It has to decide to ask. `engram emit-agents-md` writes that instruction into `AGENTS.md`, together
with a list of your production resources.
