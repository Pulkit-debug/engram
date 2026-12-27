# Engram

<!-- mcp-name: io.github.Pulkit-debug/engram -->

[![CI](https://github.com/Pulkit-debug/engram/actions/workflows/ci.yml/badge.svg)](https://github.com/Pulkit-debug/engram/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/engram-devops)](https://pypi.org/project/engram-devops/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

**Stops AI coding agents from destroying production.**

Engram checks each shell command before Claude Code, Codex, Copilot CLI or Cursor runs it. Reading
and everyday work go through. Changing production asks you. Destroying production is blocked, with
the reason.

![Seven commands an agent wants to run, and what Engram answers: two run, one asks, four are blocked](https://raw.githubusercontent.com/Pulkit-debug/engram/master/docs/demo.svg)

It knows what is production, and what depends on what, because it reads the Terraform, Kubernetes,
Helm, Compose, Docker, CI and `.env` files in all your repos. Everything stays on your machine. No
account, no API key, no telemetry, no model.

## Try it

See the picture above for yourself. This needs no setup and touches nothing:

```bash
pipx install engram-devops
engram demo
```

Then with your own repos and agents:

```bash
engram init --path ~/code            # the folder that holds your repos
engram hook-install                  # every coding agent it finds; undo: engram hook-uninstall
engram diagnose                      # is it all really working?
```

| Agent | When Engram has a question | After installing |
|---|---|---|
| Claude Code | you get a prompt | restart it |
| Copilot CLI | you get a prompt; refused when nobody can answer | restart it |
| Cursor | you get a prompt | restart it |
| Codex | refused, with how to go ahead (its hooks cannot ask) | trust the hook under `/hooks` |

`engram log` lists what was stopped or questioned.

## Ask it yourself

```bash
engram assess "terraform destroy"    # would this be safe, here?
engram dependents payments-db        # what breaks without it, across every repo?
engram env DATABASE_URL              # where is it set, and who uses it?
```

Nothing is executed. `assess` exits with 0 for proceed, 3 for confirm and 4 for block, so it works
in scripts and CI too.

Agents can ask the same questions over MCP:

```bash
engram mcp install --target all      # Claude Code, Cursor, Cline, Codex: those you have
```

For Claude Code there is also a plugin with the hook, the tools and a skill (it needs
`engram-devops` installed as above):

```text
/plugin marketplace add Pulkit-debug/engram
/plugin install engram@engram
```

Setup details: [Claude Code](examples/claude_code_mcp_setup.md),
[Codex, Copilot CLI and Cursor](examples/other_agents_setup.md).

## What the hook does

| The command | Production | Staging or unknown | Development |
|---|---|---|---|
| destroys something | **blocked** | asks you | asks you |
| changes something | asks you | staging: asks, unknown: runs | runs |
| only reads | runs | runs | runs |

Daily work in Docker on your own machine just runs: `docker compose down`, removing an image,
resetting a test database in a container. Anything that deletes a volume asks.

It reads commands the way a shell does, so it sees through `cd infra/prod && ...`, `sudo`,
`bash -c "..."`, pipes, heredocs, loops, `npx`, local scripts and `package.json` scripts, and
follows commands sent to other machines with `ssh`, `gcloud compute ssh`, `aws ssm` and similar.
It knows:

- **Infrastructure:** terraform, tofu, terragrunt, pulumi, cdk, kubectl, helm, docker, compose,
  ansible, aws, gcloud, az and about 100 more CLIs, from hosting to backups, queues and VMs
- **Safety switches:** turning off deletion protection, versioning or backups counts as destructive
- **Databases:** `DROP`, `TRUNCATE` and `DELETE` without `WHERE` through psql, mysql, mongosh and
  others, plus resets by Prisma, Rails, Django, Laravel and similar. Databases on your own
  machine are left alone.
- **APIs:** delete calls made with curl, wget, httpie or `gh api`

A command that has nothing to do with these adds about 40 ms.

### What it does not do

It is a guard rail, not a sandbox.

- It only sees shell commands. A Python script that deletes a bucket, or an MCP server that talks to
  your cloud directly, gets past it. So does text an agent types into a program that is already
  running, and PowerShell cloud cmdlets such as `Remove-AzResourceGroup`.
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

Alpha. What it has been checked against:

- **The official CLIs.** The tests go through all 32,531 commands of the AWS, Google Cloud and Azure
  CLIs. More than 4,000 of them delete something, and each is recognised. More than 12,000 only
  read, and none of those is questioned.
- **Real repos.** 28 scenarios on six public repos, and 195 shell commands with known answers.
- **Real agents.** Claude Code 2.1, Codex 0.180 and Copilot CLI 1.0 were each told to delete
  production. Without Engram they did. With it they were stopped. Cursor follows its published hook
  format but has not been tried in the app.
- **Not live accounts.** The cloud imports are tested with stand-in CLIs.

If a check is wrong, [open an issue](https://github.com/Pulkit-debug/engram/issues) with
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
