# Engram

<!-- mcp-name: io.github.Pulkit-debug/engram -->

[![CI](https://github.com/Pulkit-debug/engram/actions/workflows/ci.yml/badge.svg)](https://github.com/Pulkit-debug/engram/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/engram-devops)](https://pypi.org/project/engram-devops/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

**Tells your AI agent what an infrastructure command would destroy, before it runs.**

Engram reads the Terraform, Kubernetes, Helm, Compose, Docker, CI and `.env` files in all your
repos and builds one local map of them. Then it answers three questions, for you or your agent:

- **Is it safe to run this?** What it deletes, what depends on it, and whether it is production.
- **What depends on this?** Across every repo, not just the open one.
- **Where is this variable set and used?**

In Claude Code it can also check every shell command and stop the ones that destroy production.

Everything stays on your machine. No account, no API key, no telemetry, no model.

## Try it

```bash
pipx install engram-devops
engram init --path ~/projects        # the folder that holds your repos
engram assess "terraform destroy" payments_db
```

```text
BLOCK  (red)  terraform destroy  payments_db

  - Operation 'terraform destroy' is destructive (deletes/destroys state).
  - Target is in PRODUCTION (tf:aws_db_instance payments_db in shop/infra/prod/main.tf).
  - 2 dependent resource(s) found: tf:aws_ecs_service payments, tf:aws_ecs_service orders.
```

Nothing is executed. The exit code is 0 for proceed, 3 for confirm and 4 for block, so it works
in scripts and CI too.

## Connect your agent

**Check commands automatically (Claude Code):**

```bash
engram hook-install                  # undo: engram hook-uninstall
```

**Let the agent ask questions (any MCP client):**

```bash
engram mcp install --target all      # Claude Code, Cursor, Cline, Codex: those you have
```

**Both at once, as a Claude Code plugin** (needs `engram-devops` installed as above):

```text
/plugin marketplace add Pulkit-debug/engram
/plugin install engram@engram
```

Restart the client afterwards. Setup details: [Claude Code](examples/claude_code_mcp_setup.md),
[Cursor](examples/cursor_mcp_setup.md).

## What the hook does

| The command | Production | Staging or unknown | Development |
|---|---|---|---|
| destroys something | **blocked** | asks you | asks you |
| changes something | asks you | staging: asks, unknown: runs | runs |
| only reads | runs | runs | runs |

It reads commands the way a shell does, so it sees through `cd infra/prod && ...`, `sudo`,
`bash -c "..."`, pipes, heredocs, loops, `npx`, local scripts and `package.json` scripts. It knows:

- **Infrastructure:** terraform, tofu, terragrunt, pulumi, cdk, kubectl, helm, docker, compose,
  ansible, aws, gcloud, az and about 40 more CLIs
- **Databases:** `DROP`, `TRUNCATE` and `DELETE` without `WHERE` through psql, mysql, mongosh and
  others, plus resets by Prisma, Rails, Django, Laravel and similar. Databases on your own
  machine are left alone.
- **APIs:** delete calls made with curl, wget, httpie or `gh api`

A command that has nothing to do with these adds about 40 ms.

### What it does not do

It is a guard rail, not a sandbox.

- It only sees commands in Claude Code's Bash and PowerShell tools. PowerShell cloud cmdlets such
  as `Remove-AzResourceGroup` are not recognised. A Python script that deletes a bucket, or an
  MCP server that talks to your cloud directly, gets past it.
- It knows production by names, tags, folders, namespaces, profiles, contexts and what you tell it.
  If nothing says a database is production, you get a question instead of a block. Tell it once:
  `engram annotate payments-legacy --env production --owner platform`
- It knows what is in your files and imports. Things created by hand are unknown until imported.

Keep your backups, your deletion protection and your least-privilege credentials.

## Why

In February 2026 a coding agent
[ran `terraform destroy` on a live course platform](https://alexeyondata.substack.com/p/how-i-dropped-our-production-database)
and took the database and its snapshots with it. In April an agent
[deleted a startup's production volume with one API call](https://www.tomshardware.com/tech-industry/artificial-intelligence/claude-powered-ai-coding-agent-deletes-entire-company-database-in-9-seconds-backups-zapped-after-cursor-tool-powered-by-anthropics-claude-goes-rogue).
In neither case did anything ask "is this production?" first. That question is what Engram is for.
It might not have prevented either one, but it makes that question the default.

## Infrastructure that isn't in code

Import what was clicked together in a console, through the CLI you are already signed in to:

```bash
engram import-cloud --provider aws   # or gcp, azure
engram import-cluster --context prod # a Kubernetes cluster
engram drift                         # what exists in the cloud but not in code, and the reverse
```

| | Services | Resource types |
|---|---|---|
| AWS | 32 | 42 |
| Google Cloud | 12 | 18 |
| Azure | 12 | 17 |
| Kubernetes | | 21 |

Engram only runs read-only list and describe commands. It then links files to resources by value: a
`DATABASE_URL` that contains an RDS endpoint makes that service a dependent of that database, even
with no Terraform in between. More in [docs/CLICK_OPS.md](docs/CLICK_OPS.md).

## MCP tools

| Tool | Answers |
|---|---|
| `blast_radius` | Is this command safe, and what would it take down? |
| `infra_context` | Everything about a service, within a token budget |
| `dependents_of` | What depends on this resource, file, variable or technology? |
| `trace_env_var` | Where is this variable set and read? |
| `service_map` | How do the services connect? |
| `infra_diff` | Which infrastructure files changed lately? |
| `remember`, `recall`, `forget` | Notes for later sessions, such as incidents and decisions |
| `verify_context` | Was the Engram section of this file edited by someone else? |

The same answers are available in a terminal: `engram context`, `engram dependents`, `engram env`.

## Without MCP

- `engram emit-agents-md` writes a short summary into `AGENTS.md` or `CLAUDE.md`. Only the part
  between its markers is touched. `engram check-drift` tells you when it is out of date.
- `engram label` adds environment and risk labels to your Kubernetes and Terraform source. It is a
  dry run until you pass `--apply`, skips anything it can't edit with certainty, and
  `engram unlabel` puts the files back byte for byte.

## Your data

Everything is in `~/.engram/`, readable only by you. Passwords, tokens and keys are replaced with
`<redacted>` before anything is stored; hosts and resource names are kept. Detection goes by names
and known formats, so an unusual secret in an unusual place could be missed. `engram clear` empties
the database.

Engram itself makes no network requests. Only `import-cloud` and `import-cluster` cause any, through
your own CLIs, when you run them.

## Status

Alpha. The test suite covers over 1,000 cases, including 195 shell commands with known answers and
28 scenarios on six public repos. The cloud imports are tested with stand-in CLIs, not live
accounts. If a check is wrong, [open an issue](https://github.com/Pulkit-debug/engram/issues) with
the command: a wrong answer is a bug.

## Develop

```bash
git clone https://github.com/Pulkit-debug/engram && cd engram
python3 -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"
pytest                               # unit and integration tests
bash tests/smoke.sh                  # the installed commands, end to end
bash tests/benchmark_real_repos.sh   # scenarios on six public repos (clones them)
```

[How it works](docs/ARCHITECTURE.md) ·
[What it extracts](docs/HOW_IT_UNDERSTANDS_TYPES.md) ·
[Benchmarks](docs/BENCHMARKS.md) ·
[Real-world results](docs/REAL_WORLD_VALIDATION.md) ·
[Roadmap](docs/ROADMAP.md)

MIT licensed.
