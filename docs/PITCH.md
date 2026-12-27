# Describing Engram

Short texts for posts and listings, and the limits of what can be claimed.

**One line**

> Engram stops AI coding agents from destroying production.

**One paragraph**

> Engram indexes the Terraform, Kubernetes, Helm, Compose and CI files on your machine and works
> out what is production and what depends on what. A hook in Claude Code, Codex, Copilot CLI and
> Cursor refuses commands that would destroy something in production and asks before other
> destructive ones. Other agents can ask through MCP. It runs locally, stores everything in one SQLite file, and is MIT licensed.
> It is a guard rail for recognised commands, not a sandbox.

**Say**

- "refuses destructive commands against resources it knows are production"
- "runs locally; no account, no telemetry"
- "try it in ten seconds: `engram demo`"
- "alpha"

**Don't say**

| | Because |
|---|---|
| "would have prevented" a named incident | Nobody can show that. The PocketOS one it would have missed. |
| "the agent cannot proceed" | Scripts, API calls and other tools are not checked. |
| "saves N% of tokens" | It depends on the repo, and for small ones it costs more. [Sizes](BENCHMARKS.md) |
| "works with any agent" | The hook is for Claude Code, Codex, Copilot CLI and Cursor. Elsewhere the agent has to choose to ask. |
| "tested in Cursor" | It follows Cursor's published hook format, but nobody has tried it in the app yet. |
| "SOC 2, FedRAMP or ITAR compatible" | Never assessed. |
