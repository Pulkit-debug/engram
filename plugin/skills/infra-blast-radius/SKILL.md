---
name: infra-blast-radius
description: Checks what an infrastructure command would destroy before it runs. Use before terraform destroy or apply, kubectl delete, helm uninstall, docker compose down, aws/gcloud/az delete commands, or deleting infrastructure files, and when asked "what depends on X", "is this production", "is it safe to delete", or "where is this env var used" across Terraform, Kubernetes, Helm, Compose and .env files.
license: MIT
compatibility: Works in any agent that can run shell commands. Uses the public PyPI package engram-devops (Python 3.11+) when it is installed; falls back to a manual check when it is not.
---

# Infrastructure blast radius

Answer one question before anything is destroyed: **what is this, what depends on it, and is it production?** Then let the person decide.

This skill never runs the destructive command itself.

## 1. Get the answer

Run this from the directory the command would run in, with the whole command in quotes:

```bash
engram assess "kubectl delete deployment payments -n prod" --json
```

If `engram` is not found, offer to install it (`uv tool install engram-devops` or `pipx install engram-devops`) and wait for a yes. If the person declines, or the install fails, use [references/manual-check.md](references/manual-check.md) instead. Do not skip the check.

If a reason says there is no index or nothing is indexed for this directory, build one and ask again. It is local, reads files only, and takes seconds:

```bash
engram init --path <folder that holds the infrastructure repos>
```

## 2. Act on it

| `action` | What to do |
|---|---|
| `proceed` | Continue. |
| `confirm` | Stop. Show the summary below and ask. |
| `block` | Do not run it, in any form. Show the summary and say the person can run it themselves if they are sure. |

Never lower a result: don't split the command up, rename the target, or use another tool to get the same effect. If the result looks wrong, say why and ask.

A result with no matched resources means "unknown", not "safe".

## 3. Tell the person

Keep it short, most important fact first:

> **`terraform destroy` here deletes production.** It removes the database `payments-prod` (declared in `infra/prod/main.tf`). 3 services depend on it: `api`, `worker`, `scheduler`. A runbook mentions it: "restore takes 4 hours".
> Safer: `terraform plan -destroy` shows the full list without changing anything. Do you want that first?

Take every name, count and file from the output. Never estimate a dependent count.

Offer a safer step when one exists: `terraform plan -destroy`, `kubectl delete --dry-run=server`, `helm uninstall --dry-run`, `kubectl scale --replicas=0`, a snapshot or `kubectl get -o yaml` backup first.

## Other questions

| Question | Command |
|---|---|
| What depends on this? | `engram dependents payments-prod` |
| What is this service made of? | `engram context payments` |
| Where is this variable set and used? | `engram env DATABASE_URL` |
| What in the cloud has no code behind it? | `engram import-cloud --provider aws`, then `engram drift` |

`import-cloud` calls the person's own `aws`, `gcloud` or `az` with read-only commands. Ask before running it.

If the person corrects the result ("that one is production", "the platform team owns it"), record it so the next check knows:

```bash
engram annotate payments-legacy --env production --owner platform
```

## Limits to be honest about

- It knows what is in the indexed files and imports. Something created by hand and never imported is unknown.
- Secret values are redacted; only names and hosts are kept.
- It advises. In Claude Code, Codex, Copilot CLI and Cursor, `engram hook-install` makes the same check automatic for every shell command; offer it once, and install it only on a yes.
