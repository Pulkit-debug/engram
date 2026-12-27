"""Where would this command land? Read the CLI's own idea of "current".

`kubectl delete deployment api` says nothing about the cluster. The kubeconfig
does: its current-context may be "minikube" or "prod-eu". The same goes for the
AWS profile, the gcloud project, the docker context and the terraform workspace.
Only names are read, never credentials, and any problem means "unknown".
"""

from __future__ import annotations

import json
import os
import re
from typing import Mapping

from engram.hook.intent import CommandIntent


def _read(path: str, limit: int = 256 * 1024) -> str:
    try:
        if os.path.getsize(path) > limit:
            return ""
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _kube_context(kubeconfig: str) -> str:
    for path in (kubeconfig or "~/.kube/config").split(os.pathsep):
        m = re.search(r"^current-context:\s*['\"]?([^'\"\s#]+)", _read(os.path.expanduser(path)),
                      re.M)
        if m:
            return m[1]
    return ""


def _gcloud_project() -> str:
    base = os.path.expanduser("~/.config/gcloud")
    active = _read(os.path.join(base, "active_config")).strip() or "default"
    m = re.search(r"^project\s*=\s*(\S+)",
                  _read(os.path.join(base, "configurations", f"config_{active}")), re.M)
    return m[1] if m else ""


def _docker_context() -> str:
    try:
        return str(json.loads(_read(os.path.expanduser("~/.docker/config.json")) or "{}")
                   .get("currentContext", ""))
    except (ValueError, AttributeError):
        return ""


_LOCAL_DOCKER = re.compile(r"default$|desktop-|colima|orbstack|rancher-desktop|lima|rootless", re.I)


def docker_is_local(host: str, context: str, env: Mapping[str, str] | None = None) -> bool:
    """Does Docker act on this machine? The command line wins over the environment."""
    env = os.environ if env is None else env
    if not host and not context:
        host, context = env.get("DOCKER_HOST", ""), env.get("DOCKER_CONTEXT", "") or _docker_context()
    if host:
        return bool(re.match(r"unix:|npipe:|fd:|/|(tcp|http)s?://(localhost|127\.0\.0\.1|\[::1\])\b", host))
    return not context or bool(_LOCAL_DOCKER.match(context))


def add_ambient_hints(intent: CommandIntent, env: Mapping[str, str] | None = None) -> None:
    """Fill in what the command left unsaid, from the environment and CLI config files."""
    env = os.environ if env is None else env
    tool = intent.operation.split(" ", 1)[0]

    if intent.uses_kube and not intent.kube_context:
        named = next((h for h in intent.hints if os.path.isfile(os.path.expanduser(h))), "")
        intent.kube_context = _kube_context(named or env.get("KUBECONFIG", ""))

    names: list[str] = []
    if tool in ("aws", "terraform", "tofu", "terragrunt", "pulumi", "cdk", "cdktf", "eksctl"):
        names += [env.get("AWS_PROFILE", ""), env.get("AWS_VAULT", "")]
    if tool in ("terraform", "tofu", "terragrunt"):
        names.append(env.get("TF_WORKSPACE", ""))
        if intent.cwd:
            names.append(_read(os.path.join(intent.cwd, ".terraform", "environment"), 4096).strip())
    if tool in ("gcloud", "gsutil", "bq") and not any("--project" in h for h in intent.hints):
        names.append(env.get("CLOUDSDK_CORE_PROJECT", "") or _gcloud_project())
    if tool in ("docker", "podman", "docker-compose"):
        names += [env.get("DOCKER_HOST", ""), env.get("DOCKER_CONTEXT", "") or _docker_context()]
    # An explicit --profile or --context on the command line wins over the ambient one.
    if not intent.hints or tool in ("terraform", "tofu", "terragrunt"):
        intent.hints += [n for n in names if n and n not in ("default", "desktop-linux")]
