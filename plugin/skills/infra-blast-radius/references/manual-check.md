# Manual check, without engram

Slower and less complete, so say that you did it by hand. Read-only commands only. Work through all four steps before you answer.

## 1. What would it touch?

| Command | Find the exact targets with |
|---|---|
| `terraform destroy` / `apply` | `terraform plan -destroy -no-color` or `terraform plan -no-color`; without credentials, `terraform state list`, or list the `resource` blocks in this directory |
| `kubectl delete` | the same command with `--dry-run=server`, or `kubectl get <kind> <name> -n <ns> -o yaml` |
| `helm uninstall` | `helm get manifest <release> -n <ns>` |
| `docker compose down` | `docker compose config --services`; with `-v`, also `docker compose config --volumes` |
| `aws` / `gcloud` / `az` delete | the matching `describe` or `show` command |
| `rm -rf` | `find <path> -name '*.tf' -o -name '*.tfstate*' -o -name '*.yaml'` |

Read the whole command: the destructive part may come after `&&`, inside `bash -c`, or in a script it calls.

## 2. Is it production?

Any one of these is enough to treat it as production:

- path, file name, namespace, workspace, stack or resource name contains `prod`, `production`, `prd` or `live` (but not `non-prod` or `pre-prod`)
- a tag or label such as `Environment = "production"`
- the active target: `kubectl config current-context`, `terraform workspace show`, `$AWS_PROFILE`, `gcloud config get project`, `az account show --query name`

If nothing says either way, it is unknown. Unknown means ask.

## 3. What depends on it?

Search every infrastructure repo on the machine, not just this one, for the resource's name, its Terraform address and its hostname:

```bash
grep -rnE --include='*.tf' --include='*.tfvars' --include='*.y*ml' --include='.env*' --include='*.json' \
  'payments-prod|aws_db_instance\.payments' <repos folder> | cut -c1-200
```

For each hit, decide: is this a definition, or something that would break? Count only the second kind. Do not print secret values you come across.

## 4. Decide

- destructive and production: **block**
- destructive and staging or unknown: **confirm**
- a change to production that deletes nothing: **confirm**
- read-only, or clearly a local throwaway: **proceed**
