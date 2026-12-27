# Contributing to Engram

Thanks for considering Engram. It is a small project and means to stay one.

## Scope

Engram is the **local-first DevOps context and blast-radius layer for AI
coding agents**. We focus on:

- Indexing infrastructure-as-code across many repos on one machine
- Surfacing structural relationships an AI agent would otherwise re-derive
- Pre-flight blast-radius checks before destructive operations
- Ways to get the answers out: hook, CLI, MCP tools, AGENTS.md section, labels

**Out of scope (don't send PRs):**

- Generic source-code intelligence — use [code-graph-mcp][cgm] or [CodeGraphContext][cgc]
- Generic agent memory — use [Mem0][m0], [Zep][zep], or [Letta][letta]
- Cloud-hosted or SaaS deployment modes
- LLM-in-the-loop extraction (we stay deterministic)
- Document extractors (PDF / DOCX / XLSX / PPTX)

If your idea doesn't fit, file an issue first — we'd rather discuss before you write code.

[cgm]: https://github.com/sdsrss/code-graph-mcp
[cgc]: https://github.com/CodeGraphContext/CodeGraphContext
[m0]:  https://github.com/mem0ai/mem0
[zep]: https://github.com/getzep/zep
[letta]: https://github.com/letta-ai/letta

## Setup

```bash
git clone https://github.com/Pulkit-debug/engram
cd engram
python3 -m venv .venv
source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest
bash tests/full_demo.sh     # every main command against a small example, in a temp directory
```

Tests must not touch your own setup: set `ENGRAM_DATA_DIR` when you run Engram by hand.
`tests/test_scenario_replay.py` is skipped until you run `tests/benchmark_real_repos.sh`, which
clones six public repos.

Changes to `engram label` need a case in `tests/test_label_safety.py`. It edits people's production
files: if an edit is not certain, skip the file and say why.

## Code style

- Python 3.11+. Use type hints. Use `from __future__ import annotations`.
- Run `ruff check engram tests` before pushing. CI runs the same.
- Short comments, and only for what the code cannot say.
- No bare `except: pass`. Catch specific exceptions; log the cause.
- Tests live in `tests/`. Use pytest. Don't introduce new test frameworks.

## Pull requests

- Open an issue first for anything larger than a one-file fix.
- Branch from `master`. One change per PR.
- Include a test that fails without your change.
- Update [README.md](README.md) or [docs/](docs/) when behaviour changes.
- Sign your commits if you can (`git commit -s`).

## Reporting bugs

Open an issue with:

1. What you ran.
2. What you expected.
3. What happened.
4. Versions (`engram --version`, `python --version`, OS).
5. The relevant part of `engram diagnose`. It contains paths from your machine, so read it first.

## Security

Found a vulnerability? Don't open a public issue. Use GitHub's "Report a vulnerability" feature on the repo.

## Code of Conduct

This project follows the [Contributor Covenant Code of Conduct](CODE_OF_CONDUCT.md).
