# Architecture

Engram reads infrastructure files, stores what it finds in one SQLite file, and answers
questions about it. There is no server, no account and no model involved.

```mermaid
flowchart LR
    FILES[Your repos] --> CRAWLER[crawler + extractors]
    CLI[aws / gcloud / az / kubectl<br/>optional imports] --> DB
    CRAWLER --> LINKER[linker] --> DB[(SQLite)]
    DB --> ASSESS[assess]
    ASSESS --> HOOK[Claude Code hook]
    ASSESS --> MCP[MCP server]
    ASSESS --> SHELL[engram assess]
    DB --> MCP
    DB --> MD[AGENTS.md section]
    DB --> LABELS[labels in source files]
```

## From files to graph

1. **Crawler** (`crawler.py`) walks the directories you name, skips dot-directories,
   `node_modules` and similar, and reads only files whose content changed since last time.
2. **Extractors** (`extractors/`) turn one file into resources (a Deployment, a database),
   entities (an environment variable, a function) and references. They are ordinary parsers.
   [What each format yields](HOW_IT_UNDERSTANDS_TYPES.md).
3. **Linker** (`linker.py`) works out everything that crosses files: which ConfigMap a
   Deployment means, which environment a module ends up in. Names are matched by kind and
   within a scope (one Terraform directory, one chart, one repository and namespace), so two
   repos are not joined because both have a ConfigMap called `config`.

Credentials are redacted before anything is stored (`redact.py`). Hosts and plain settings
are kept, because they show which service talks to which database.

## How a command is assessed

`engram assess`, the `blast_radius` MCP tool and the hook all use
`safety/blast_radius.py`:

1. Take the shell command apart, including `cd x && ...`, `sudo`, `bash -c "..."` and
   heredocs, and find the infrastructure commands in it.
2. Classify each as destructive, mutating or read-only from that tool's own syntax.
3. Find the target in the graph: by name, address, ARN or path. `terraform destroy`
   without a target means the directory it runs in.
4. Determine the environment, from the most to the least specific sign: what you set with
   `engram annotate`, tags, namespace, name, directory.
5. Decide:

| | production | staging or unknown | dev |
|---|---|---|---|
| destructive | **block** | confirm | confirm |
| changing | confirm | staging: confirm, unknown: proceed | proceed |
| read-only | proceed | proceed | proceed |

Only production blocks. The number of dependents is reported and never changes the answer.
Note the "unknown: proceed": if nothing marks a resource as production, `terraform apply` on it
is not stopped. Without an index the answer rests on names and paths, and says so.

`engram assess` exits with 0 for proceed, 3 for confirm and 4 for block.

## Ways out

| | What it does | Needs |
|---|---|---|
| **Hook** | Checks each command Claude Code is about to run in its Bash or PowerShell tool: allows it, asks you, or refuses it | `engram hook-install` |
| **MCP server** | Ten tools an agent can call. The agent decides whether to call them | `engram mcp install` |
| **AGENTS.md section** | A short summary for agents without MCP. Only the text between the two engram markers is written | `engram emit-agents-md` |
| **Labels** | `engram.io/*` labels in Kubernetes manifests and Terraform tags | `engram label --apply` |

The hook is a guard rail, not a sandbox. It sees commands, not effects: a Python script or
another MCP server gets past it. Delete calls made with `curl` always get a question, never a
block, because an id in a URL does not say what it is. Limit credentials and
turn on deletion protection as well.

**AGENTS.md.** Each section's HMAC is kept in the local database, with a random key from
`~/.engram/data/signing.key`. `emit-agents-md` refuses to overwrite a section someone edited,
and the `verify_context` tool reports it. This detects edits; it does not protect against
someone who can read your data directory, and nothing checks the file automatically.

**Labels.** This is the only feature that edits your source files.
[How that is kept safe, and how it was tested](REAL_WORLD_VALIDATION.md).

## Storage

`~/.engram/data/engram.db`, or `$ENGRAM_DATA_DIR/engram.db`. The schema is in
`engram/schema.sql`. The database runs in WAL mode, so the hook can read while an index run
writes. To back it up use `sqlite3 engram.db ".backup copy.db"`; a plain `cp` can miss recent
writes. Everything except your memories and annotations can be rebuilt with `engram index`.

## Network

The package contains no network code. `import-cloud` and `import-cluster` run your own `aws`,
`gcloud`, `az` or `kubectl` with the credentials they already have. What an agent does with
an answer, including sending it to its model provider, is outside Engram's control.
