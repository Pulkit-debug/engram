# Benchmarks

Measured on 26 December 2026 on an Apple M1 with 8 GB memory, macOS 14, Python 3.12, with
version 0.5.0. The repos are public and are used as they are.

| Repo | Commit | Files | Resources | Edges | Index time |
|---|---|---:|---:|---:|---:|
| [hashicorp/vault-helm](https://github.com/hashicorp/vault-helm) | `8b0e2d1` | 80 | 83 | 251 | 0.2 s |
| [cert-manager/cert-manager](https://github.com/cert-manager/cert-manager) | `e65520e` | 176 | 354 | 860 | 0.5 s |
| [terraform-aws-modules/terraform-aws-eks](https://github.com/terraform-aws-modules/terraform-aws-eks) | `f057d60` | 93 | 314 | 1,351 | 0.4 s |
| [GoogleCloudPlatform/microservices-demo](https://github.com/GoogleCloudPlatform/microservices-demo) | `097f332` | 163 | 322 | 2,001 | 0.3 s |
| [docker/awesome-compose](https://github.com/docker/awesome-compose) | `2fee7d3` | 193 | 157 | 888 | 0.3 s |
| [prometheus-community/helm-charts](https://github.com/prometheus-community/helm-charts) | `b003603` | 1,073 | 928 | 1,983 | 1.2 s |

"Files" are the ones Engram reads; cert-manager, for one, is mostly Go, which it skips. Time
is one run of `engram index` into an empty database.

**The hook** adds about 30 ms to a command that is not about infrastructure and about 50 ms to
one it has to look up (median of 10 runs, helm-charts graph).

## Does it give the right answer?

`tests/scenarios/` holds 28 commands with the expected answer, four to six per repo, such as
`helm uninstall vault` or `terraform destroy` on something with `prod` in its name. All 28
pass.

They were written by the project to catch regressions. They are not an independent measure of
accuracy, and none of these repos marks a resource as production, so blocking is exercised
only through names here.

## Does it save tokens?

It depends on the size of the files. One `infra_context` answer against the files that define
the same name:

| Name | Repo | Files | Their size | Answer |
|---|---|---:|---:|---:|
| `frontend` | microservices-demo | 10 | 46,934 B | 7,831 B |
| `redis-cart` | microservices-demo | 6 | 43,791 B | 7,743 B |
| `alertmanager` | helm-charts | 9 | 21,030 B | 6,695 B |
| `cert-manager` | cert-manager | 8 | 9,618 B | 4,998 B |
| `payments` | the small test fixture | 5 | 1,928 B | **5,430 B** |

In a repo with long manifests the answer is a sixth of the size. In a small one it is larger
than the files. What it always saves is finding them. The effect on an agent's results has
not been measured.

## Run it yourself

```bash
git clone https://github.com/Pulkit-debug/engram && cd engram
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
bash tests/benchmark_real_repos.sh ~/engram-bench/repos ~/engram-bench/out    # clones on first use
.venv/bin/python tests/_bench_summary.py ~/engram-bench/out
.venv/bin/python tests/_bench_context_size.py \
    ~/engram-bench/out/microservices-demo/engram.db frontend redis-cart
```

The repos keep changing, so counts will differ from the table.
