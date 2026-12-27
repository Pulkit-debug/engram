# Engram in two minutes

**The problem.** AI coding agents run infrastructure commands. They see the files they opened,
not which database is production or what relies on it. In February 2026 an agent working with
Terraform [destroyed the production setup of DataTalks.Club][dtc]: network, database, cluster
and automatic snapshots. Recovery took about 24 hours. The owner wrote that the agent was not to
blame, and added safeguards.

**What Engram does.** It reads the infrastructure files on a developer's machine, works out what
exists, what is production and what depends on what, and answers one question before a command
runs: *what would this destroy?*

```text
$ engram assess "terraform destroy" datatalks_prod_db
BLOCK  (red)  terraform destroy  datatalks_prod_db

  - Operation 'terraform destroy' is destructive (deletes/destroys state).
  - Target is in PRODUCTION (tf:aws_db_instance datatalks_prod_db in infra/prod/main.tf).
  - 2 dependent resource(s) found: tf:aws_ecs_service payments, tf:aws_ecs_service orders.
```

In Claude Code, Codex, Copilot CLI and Cursor a hook does this for every shell command: destroying
something in production is refused, destroying anything else needs a yes from the user. Other agents
can ask through MCP.

**What it does not do.**

- It is a guard rail, not a sandbox. It recognises infrastructure commands, database clients and
  delete calls made with `curl`; it does not see what a Python script or another MCP server does.
  The [PocketOS deletion][pocketos] in April 2026 was a `curl` call. Engram asks about such a call
  when Claude Code runs it, but it can't tell from an id in a URL that the target is production.
- It knows what files, tags and names say. A production system that nothing marks as production
  is treated as unknown: deleting it needs a confirmation but is not blocked.
- It replaces none of the basics: separate accounts, least-privilege credentials, deletion
  protection, tested backups. Do those first.

**Questions you will be asked**

| | |
|---|---|
| Where does our data go? | Into one SQLite file on the developer's machine. Engram has no network code and no telemetry. The agent that asks it a question passes the answer to its own model provider, as with any file it reads. |
| Secrets? | Credentials are redacted before storage. Host and variable names are kept. |
| Cloud access? | None of its own. Optional imports run your existing `aws`, `gcloud`, `az` or `kubectl`. |
| Can the agent get around it? | Yes, if it tries. It cannot set the override from inside a command, but it can use a tool Engram does not check, or remove the hook if it may edit Claude Code's settings. It stops mistakes, not intent. |
| Cost? | MIT licence. About 30 ms per shell command, up to a second or so to index a repo. |
| Maturity? | Alpha, one maintainer. Try it on one team first. |

**Try it.** `bash tests/full_demo.sh` in a clone of the repo runs everything against a small example in
a temporary directory. Then index one real repo and ask about a command you know the answer to.

[dtc]: https://aishippingblog.com/p/how-i-dropped-our-production-database
[pocketos]: https://abc7.com/post/rogue-ai-agent-cursor-goes-haywire-deletes-tech-companys-database/19008099/
