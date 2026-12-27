# Roadmap

Engram is alpha software. This lists what is known to be missing, not promises or dates.

**Known gaps**

- The hook exists for Claude Code, Codex, Copilot CLI and Cursor. It has not been tried in the Cursor
  app, and Codex has no way to ask, so there a question becomes a refusal.
- Text typed into a program that is already running is not seen.
- PowerShell cloud cmdlets are not recognised.
- Programs that delete things themselves, such as a Python script using boto3, are not assessed.
- Terraform state is not read.
- Pulumi, CDK and Crossplane programs are not evaluated, only what they deployed.
- Application code is read for Python, JavaScript and TypeScript only.
- `aws_autoscaling_group` tags and `tags = merge(...)` are skipped by `engram label`.
- Cloud imports have not been tested against live accounts.
- Whether Engram improves an agent's results has not been measured.

**Ideas**

- Read cloud inventories from a JSON file, for machines without cloud access.
- A Go extractor.
- A comparison of the same agent tasks with and without Engram.

Missing something? [Open an issue](https://github.com/Pulkit-debug/engram/issues). Changes per version are
in the [commit history](https://github.com/Pulkit-debug/engram/commits/master).
