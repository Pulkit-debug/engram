# Resources that are not in code

A database created in the console appears in no file. Engram can list such resources through
the command-line tools you already use, and link them to the code that uses them.

## Import

```bash
engram import-cloud --provider aws                  # everything it supports
engram import-cloud --provider aws --kinds rds,s3 --region eu-west-1 --profile prod
engram import-cloud --provider gcp --project my-project
engram import-cloud --provider azure --subscription my-subscription
engram import-cluster --context prod --namespace payments
```

Engram runs `aws`, `gcloud`, `az` or `kubectl` and reads the JSON they print. It has no
credentials of its own. Read-only access is enough. One run covers one account and region,
project, subscription or cluster.

| Provider | Kinds |
|---|---|
| AWS (32) | acm, alarms, apigateway, asg, cloudfront, cognito, dynamodb, ebs, ec2, ecs, eks, elasticache, elb, events, iam, kinesis, kms, lambda, logs, opensearch, rds, redshift, route53, s3, secrets, sg, sns, sqs, stepfunctions, subnet, vpc, waf |
| GCP (12) | bigquery, compute, dns, functions, gke, iam, network, pubsub, run, secrets, sql, storage |
| Azure (12) | aks, appservice, cosmosdb, eventhubs, functions, keyvault, network, rg, servicebus, sql, storage, vm |
| Kubernetes (21) | Deployments, StatefulSets, Services, ConfigMaps, Secrets (names only), Ingresses, Jobs and more |

Running it again updates the list and drops what no longer exists. If one kind cannot be
listed, for example because of missing permissions, that is reported, the other kinds
continue, and nothing already known about it is dropped.

These importers are tested against stand-ins built from each CLI's reference, not against live
accounts.

## Say what Engram cannot know

```bash
engram annotate aws:rds:DBInstance:users-db --env production --owner platform \
    --runbook https://example.com/runbook
```

Your annotation beats tags and names. From then on, deleting `users-db` is blocked.

## Link code to resources

If `.env` says `DATABASE_URL=postgres://payments-prod.abc.eu-west-1.rds.amazonaws.com/app` and
an imported RDS instance has exactly that endpoint, the file is recorded as depending on the
database. Hosts, ARNs, ids and bucket names are compared exactly, never by similarity. This
happens after every `index` and `import-cloud`; `engram infer` runs it on its own.

## Find the gap

```bash
engram drift
```

Lists what runs in the cloud without code behind it, production first, and what is declared
in code but not found in the cloud. Only kinds you imported are compared. It exits with 0 for
no drift, 1 for drift and 2 when nothing was imported.
