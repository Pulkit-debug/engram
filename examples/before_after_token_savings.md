# One question, with and without Engram

The question: *what is the `payments` service made of, and what does it need?*

**Without Engram** an agent searches for the name, opens the files that look right, and joins the
pieces itself: the Dockerfile, the Compose file, the Kubernetes manifest, the Terraform file, the
Jenkinsfile.

**With Engram** it makes one call, `infra_context("payments")`. Shortened answer from the test
fixture:

```json
{
  "target": "payments",
  "found": true,
  "summary": {"resource_count": 5, "file_count": 5, "environments": ["production"],
              "risk_tier": "red", "formats": ["compose", "docker", "jenkins", "k8s", "tf"]},
  "resources": [
    {"kind": "k8s:Deployment", "name": "payments", "namespace": "prod",
     "environment": "production", "file": ".../infra/prod/k8s/payments-deployment.yaml"},
    {"kind": "tf:aws_ecs_service", "name": "payments", "file": ".../infra/prod/main.tf"}
  ],
  "dependencies": [
    {"kind": "tf:aws_db_instance", "name": "datatalks_prod_db", "environment": "production",
     "rel_type": "DEPENDS_ON", "needed_by": "tf:aws_ecs_service payments"}
  ],
  "env_vars": {"defined": [{"name": "DATABASE_URL", "value": "postgres://db:5432/payments"},
                           {"name": "STRIPE_KEY", "value": "<redacted>"}]}
}
```

## Is it smaller?

Not here. The full answer is 5,430 bytes and the five files together are 1,928. In a repo with real
manifests it is: 7,831 bytes instead of 46,934 for `frontend` in Google's microservices-demo.
[More sizes, and how to measure your own](../docs/BENCHMARKS.md#does-it-save-tokens).

The gain in a small repo is a different one: the agent does not have to know which files to open.

## Try it

```bash
bash tests/build_fixture.sh /tmp/engram-example
export ENGRAM_DATA_DIR=/tmp/engram-example-db      # keeps your own index out of it
engram index --path /tmp/engram-example
engram context payments
```
