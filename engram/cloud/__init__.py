"""Cloud-discovery importers.

The "click-ops gap": most teams have production resources that exist only
in the cloud console, not in any source file. Engram indexes files, so it
would normally be blind to these. This module fills that gap WITHOUT
breaking the local-first promise:

  * Engram does NOT call cloud APIs. The user's `aws` / `gcloud` / `bq` / `az` /
    `kubectl` CLI does that, using the user's existing credentials.
  * Engram parses the CLI's JSON output and inserts Resources into the
    graph with `discovered_from = '<provider>-cli'` for traceability.
  * Re-running removes what no longer exists in the same account, region,
    project, subscription or cluster. `engram drift` compares the result with
    the source files.

Subcommands:
  engram import-cloud  --provider aws|gcp|azure  --kinds rds,ec2,s3,...
  engram import-cluster  --context prod  --namespace default
"""
