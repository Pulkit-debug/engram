# How `engram label` is kept safe

`engram label --apply` writes into Kubernetes and Terraform source files. That makes it the one
Engram feature that could damage something, so this page says exactly what it does and how it
was tested.

## What it writes

```yaml
metadata:
  name: payments
  labels:
    engram.io/blast-radius: "critical"
    engram.io/environment: "production"
    engram.io/managed-by: "engram"
    engram.io/risk-tier: "red"
    app: payments
```

AWS resources get the same keys in `tags`. Google Cloud and Azure do not allow `/` in keys, so
theirs are `engram-risk-tier` and so on.

Only your files change. A running cluster or cloud account sees the labels after you apply the
files yourself, and until then so does any agent that only looks there. Expect a one-time diff in
`terraform plan` and `kubectl diff`.

## Rules

- Nothing is written without `--apply`. `--diff` shows the exact change first.
- Text is only inserted. Existing lines, comments and line endings are never rewritten.
- Before a file is written, the result has to parse to the same data plus the labels, and
  removing the labels again has to give back the original byte for byte. Otherwise the file is
  skipped.
- The file is replaced atomically, and only if it has not changed since `engram index`.
- Labels go into an object's own `metadata.labels`, never into selectors or pod templates.
- Resources with an unknown environment get no label.

Skipped, always with a reason: Helm templates, generated files, vendored code, git submodules,
SOPS files, YAML anchors shared with other fields, `tags = merge(...)` and other expressions,
Terraform types not known to accept tags, symlinks and read-only files.

`engram unlabel --apply` removes only Engram's keys. It finds them in the files, so it also works
after you edited them or on another machine. The resources have to be in indexed files.

## Test results

Six public repos at the commits listed in [BENCHMARKS.md](BENCHMARKS.md), 26 December 2026. Each
was copied, labelled, checked with independent parsers (ruamel.yaml, python-hcl2), unlabelled,
and compared with `git diff`. The second run pretended everything was production, to edit as
much as possible.

| Repo | Labelled as is | Labelled as if all were production | `git diff` after unlabel |
|---|---:|---:|---|
| vault-helm | 4 files | 4 files | empty |
| cert-manager | 2 files | 9 files | empty |
| terraform-aws-eks | 0 | 5 files | empty |
| microservices-demo | 0 | 50 files | empty |
| awesome-compose | 0 | 0 | empty |
| helm-charts | 0 | 0 | empty |

"0" means nothing qualified: Compose files are not labelled, helm-charts is all templates, and the
others name no environment.

The editor was also run on 840 Terraform examples from the provider documentation, and on about
135,000 randomly damaged files. Each one was either labelled and restored exactly, or refused.

`tests/test_label_safety.py` keeps the difficult cases.

**Not tested:** `terraform plan` and `kubectl apply` on labelled files. The list of taggable
types was checked against the provider documentation, not against a cloud. Extended file attributes
and ACLs may not survive the rewrite. Review the diff before you commit it.
