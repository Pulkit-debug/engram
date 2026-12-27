# What Engram reads, and what it does not

Engram parses files. It does not run Terraform, Helm or kubectl, and no language model takes
part: the same files always give the same graph.

| Files | What is kept |
|---|---|
| Kubernetes YAML and JSON | Every object by its literal `kind`, with namespace, labels and references to other objects |
| Helm charts | The chart, its values files, and the objects in `templates/` rendered with the chart's **default** values |
| Kustomize | The kustomization and what it includes |
| Terraform, OpenTofu, Terragrunt | Resources, data sources, modules, variables, and every reference between them |
| CloudFormation | Resources, under the matching Terraform type name |
| Compose | Services, volumes, `depends_on`, environment |
| Dockerfile | Images, base images, `ENV` and `ARG` |
| GitHub Actions, GitLab CI, Jenkinsfile, Makefile, shell | Jobs, stages, targets, variables |
| `.env` | Variable names; values with credentials redacted |
| Python, JavaScript, TypeScript | Functions, classes, imports, and the environment variables they read |

Go, Ruby, Java and other languages are not read.

## How "production" is decided

From the strongest sign to the weakest:

1. what you set with `engram annotate --env`
2. an `Environment`-like tag or label
3. the namespace
4. the resource's name (`payments-prod`)
5. the directory, below the one you indexed (`infra/prod/`)

If a name or path suggests several environments, the most dangerous one wins. If there is no
sign at all, the environment is **unknown**, and Engram says so. Check a few resources you
know with `engram context <name>` before you rely on it.

## Limits

- **Names are evidence, not proof.** A production database called `main` in a directory
  called `infra` is unknown until a tag or an annotation says otherwise.
- **Files are not reality.** The graph shows what the files said at the last `engram index`.
  It does not read Terraform state. Import live resources with
  [`import-cloud` or `import-cluster`](CLICK_OPS.md).
- **Helm** is rendered with default values and by a small built-in reader. Unsupported
  template functions leave a value unknown.
- **Pulumi, CDK and Crossplane** programs are not evaluated. Import what they deployed.
- **Custom resources** are stored by kind. Engram does not know what an operator does with
  them.
- **Dependents can be missing.** A host name built at runtime leaves no trace in a file. "No
  dependents found" never means "nothing depends on this".
