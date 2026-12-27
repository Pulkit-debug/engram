"""Turn a Bash command string into infrastructure intents for blast_radius.

`classify_all` returns one CommandIntent per infrastructure command found
anywhere in the string (see shell.py for how it is taken apart). Each intent says
what kind of operation it is, what it targets, and any hint about where it would
land: namespace, cloud profile, kube context, var file, working directory.

The operation class (destructive / mutating / read) is decided here, from each
tool's own command grammar. blast_radius.assess() turns that plus the graph into
a risk tier.
"""

from __future__ import annotations

import os
import re
from typing import Callable

from engram.hook import datastores
from engram.hook.intent import (
    DESTRUCTIVE, MUTATING, READ, CommandIntent, _is_dry_run, _none, _parse_args, _paths,
)
from engram.hook.shell import ShellParseError, SimpleCommand, basename, parse
from engram.host import local_path

__all__ = ["DESTRUCTIVE", "MUTATING", "READ", "CommandIntent", "classify", "classify_all"]

_RANK = {READ: 0, "": 1, MUTATING: 1, DESTRUCTIVE: 2}


# ---------------------------------------------------------------------------
# Terraform family
# ---------------------------------------------------------------------------

_TF_VALUED = frozenset({
    "-target", "--target", "-var", "--var", "-var-file", "--var-file", "-chdir", "-state",
    "-state-out", "-backup", "-replace", "-parallelism", "-lock-timeout", "-out",
    "--terragrunt-working-dir", "--working-dir", "--terragrunt-config", "--queue-include-dir",
})
_TF_READ = frozenset({
    "plan", "init", "validate", "fmt", "show", "output", "graph", "providers", "version", "get",
    "console", "test", "login", "logout", "metadata", "help", "hclfmt", "hcl", "render-json",
    "list", "find", "dag", "info", "",
})
_TF_STATE_READ = frozenset({"list", "show", "pull"})


def _terraform(cmd: SimpleCommand) -> CommandIntent:
    tool = cmd.argv[0]
    a = _parse_args(cmd.argv[1:], _TF_VALUED)
    if not a.positional:
        return _none(f"bare {tool}")
    pos = a.positional
    chdir = a.first("-chdir", "--terragrunt-working-dir", "--working-dir")
    where = _paths(cmd, [chdir])[0] if chdir and _paths(cmd, [chdir]) else cmd.cwd
    if tool == "terragrunt" and pos[0] in ("run-all", "run", "plan-all", "destroy-all", "apply-all"):
        pos = pos[1:] if pos[0] in ("run-all", "run") else [pos[0].removesuffix("-all")]
        if not pos:
            return _none("bare terragrunt run")
    sub = pos[0].lower()
    op = f"{tool} {sub}"
    targets = a.get("-target", "--target", "-replace")
    directory = True

    if sub == "destroy" or (sub == "apply" and a.has("-destroy", "--destroy")):
        cls = DESTRUCTIVE
        if sub == "apply":
            op = f"{tool} apply -destroy"
    elif sub == "state":
        action = pos[1].lower() if len(pos) > 1 else "list"
        op = f"{tool} state {action}"
        targets = pos[2:]
        cls = READ if action in _TF_STATE_READ else \
            DESTRUCTIVE if action in ("rm", "push") else MUTATING
    elif sub == "workspace":
        action = pos[1].lower() if len(pos) > 1 else "list"
        op = f"{tool} workspace {action}"
        cls = DESTRUCTIVE if action == "delete" else READ
        targets = pos[2:3]
        directory = False
    elif sub in _TF_READ:
        cls = READ
    else:
        cls = MUTATING                      # apply, import, taint, untaint, refresh, ...
        if sub in ("taint", "untaint", "import"):
            targets = pos[1:2]

    hints = a.get("-var-file", "--var-file", "-var", "--var", "-state")
    hints += [cmd.env[k] for k in ("TF_WORKSPACE", "AWS_PROFILE", "TF_VAR_env",
                                   "TF_VAR_environment") if k in cmd.env]
    return CommandIntent(op, targets[0] if targets else "", True, f"{tool} subcommand '{sub}'",
                         op_class=cls, targets=targets, cwd=where,
                         directory_scoped=directory and not targets, hints=hints)


_PULUMI_VALUED = frozenset({"-s", "--stack", "-C", "--cwd", "-t", "--target", "-c", "--config",
                            "-m", "--message", "-p", "--parallel", "-a", "--app", "--profile",
                            "--context", "-o", "--output", "--config-file", "--replace"})


def _pulumi_cdk(cmd: SimpleCommand) -> CommandIntent:
    tool = cmd.argv[0]
    a = _parse_args(cmd.argv[1:], _PULUMI_VALUED)
    if not a.positional:
        return _none(f"bare {tool}")
    pos = a.positional
    sub = pos[0].lower()
    op = f"{tool} {sub}"
    targets = a.get("-t", "--target") if tool == "pulumi" else pos[1:]
    stack = a.first("-s", "--stack")
    if tool == "pulumi" and sub in ("stack", "state") and len(pos) > 1:
        op = f"{tool} {sub} {pos[1]}"
        cls = DESTRUCTIVE if pos[1] in ("rm", "delete") else READ
        targets = pos[2:3]
    elif sub == "destroy":
        cls = DESTRUCTIVE
    elif sub in ("up", "update", "deploy", "refresh", "import", "cancel", "rollback", "bootstrap"):
        cls = MUTATING
    else:
        cls = READ
    where = (_paths(cmd, [a.first("-C", "--cwd")]) or [cmd.cwd])[0]
    hints = [stack, a.first("--profile"), *a.get("-c", "--context"), *targets]
    return CommandIntent(op, targets[0] if targets else stack, True, f"{tool} subcommand '{sub}'",
                         op_class=cls, targets=targets or ([stack] if stack else []), cwd=where,
                         directory_scoped=not targets, hints=[h for h in hints if h])


# ---------------------------------------------------------------------------
# Kubernetes
# ---------------------------------------------------------------------------

_KUBE_VALUED = frozenset({
    "-n", "--namespace", "-f", "--filename", "-k", "--kustomize", "-l", "--selector", "-c",
    "--container", "--context", "--cluster", "--user", "--kubeconfig", "-s", "--server", "-o",
    "--output", "--as", "--as-group", "--token", "--grace-period", "--timeout", "--replicas",
    "--field-selector", "-p", "--patch", "--type", "--image", "--sort-by", "--tail", "--since",
    "--request-timeout", "--cascade", "--field-manager", "--patch-file", "--current-replicas",
})
_KUBE_READ = frozenset({
    "get", "describe", "logs", "top", "explain", "version", "api-resources", "api-versions",
    "cluster-info", "config", "auth", "diff", "wait", "events", "port-forward", "proxy",
    "completion", "kustomize", "plugin", "attach", "options", "help", "whoami", "status", "build",
    "project", "projects", "login", "logout",
})
_KUBE_KINDS = {
    "deploy": "deployment", "deployments": "deployment", "svc": "service", "services": "service",
    "cm": "configmap", "configmaps": "configmap", "ns": "namespace", "namespaces": "namespace",
    "po": "pod", "pods": "pod", "sts": "statefulset", "statefulsets": "statefulset",
    "ds": "daemonset", "daemonsets": "daemonset", "ing": "ingress", "ingresses": "ingress",
    "pvc": "persistentvolumeclaim", "persistentvolumeclaims": "persistentvolumeclaim",
    "pv": "persistentvolume", "persistentvolumes": "persistentvolume", "sa": "serviceaccount",
    "serviceaccounts": "serviceaccount", "hpa": "horizontalpodautoscaler", "cj": "cronjob",
    "cronjobs": "cronjob", "jobs": "job", "secrets": "secret", "no": "node", "nodes": "node",
    "rs": "replicaset", "replicasets": "replicaset", "project": "namespace",
    "crd": "customresourcedefinition", "crds": "customresourcedefinition",
    "netpol": "networkpolicy", "pdb": "poddisruptionbudget",
}


def _kube_kind(kind: str) -> str:
    base = kind.lower().split(".", 1)[0]
    return _KUBE_KINDS.get(base, base)


def _kubectl(cmd: SimpleCommand) -> CommandIntent:
    args = cmd.argv[1:]
    inner: list[str] = []
    if "--" in args:
        at = args.index("--")
        args, inner = args[:at], args[at + 1:]
    a = _parse_args(args, _KUBE_VALUED)
    if not a.positional:
        return _none("bare kubectl")
    verb, rest = a.positional[0].lower(), a.positional[1:]
    op = f"kubectl {verb}"
    namespace = a.first("-n", "--namespace")
    files = a.get("-f", "--filename", "-k", "--kustomize")
    kinds: list[str] = []
    names: list[str] = []

    if verb == "rollout" and rest:
        op = f"kubectl rollout {rest[0]}"
        cls = READ if rest[0] in ("status", "history") else MUTATING
        rest = rest[1:]
    elif verb in ("exec", "debug", "cp"):
        cls = MUTATING if verb == "debug" else READ
        hit = _inner_destructive(inner)
        if hit:
            op, cls = f"kubectl exec {hit}", DESTRUCTIVE
        return CommandIntent(op, rest[0] if rest else "", True, "command inside a pod",
                             op_class=cls, targets=rest[:1], namespace=namespace, cwd=cmd.cwd,
                             kube_context=a.first("--context", "--cluster"), uses_kube=True)
    elif verb in _KUBE_READ:
        cls = READ
    elif verb in ("delete", "drain") or a.has("--prune") or \
            (verb == "replace" and a.has("--force")):
        cls = DESTRUCTIVE
    elif verb in ("set", "adm", "certificate") and rest:
        op = f"kubectl {verb} {rest[0]}"
        cls = READ if verb == "adm" and rest[0] == "top" else MUTATING
        rest = rest[1:]
    else:
        cls = MUTATING
    if verb in ("drain", "cordon", "uncordon"):
        kinds, names, rest = ["node"], rest, []

    # `kubectl delete deploy/a svc/b`  or  `kubectl delete deploy,svc a b`
    if rest and all("/" in r for r in rest):
        for r in rest:
            kind, _, name = r.partition("/")
            kinds.append(_kube_kind(kind))
            names.append(name)
    elif rest:
        kinds = [k for k in rest[0].split(",") if k]
        names = rest[1:]
        if verb not in ("run", "expose", "label", "annotate", "scale"):
            op = f"{op} {rest[0]}"
    if verb in ("label", "annotate", "set", "taint"):
        names = [n for n in names if "=" not in n and not n.endswith("-")]

    is_namespace = any(_kube_kind(k) == "namespace" for k in kinds)
    if is_namespace and names:
        namespace = names[0]
    selector = a.first("-l", "--selector")
    if selector and not names:
        names = [part.split("=", 1)[1].strip("=") for part in selector.split(",") if "=" in part]
    # --all, a bare kind or names arriving from xargs: the whole namespace is in play.
    if cls == DESTRUCTIVE and not names and not files and namespace:
        names = [namespace]
    if _is_dry_run(a):
        cls = READ

    context = a.first("--context", "--cluster")
    hints = [h for h in (context, a.first("--kubeconfig"), a.first("-s", "--server"),
                         cmd.env.get("KUBECONFIG", "")) if h]
    return CommandIntent(op, names[0] if names else "", True,
                         f"kubectl {verb} {','.join(kinds) or '?'} {' '.join(names) or '?'}",
                         op_class=cls, targets=names, namespace=namespace, cwd=cmd.cwd,
                         paths=_paths(cmd, files), hints=hints, kube_context=context,
                         uses_kube=verb not in ("kustomize", "build"))


def _inner_destructive(argv: list[str]) -> str:
    """The destructive command run inside a container, if there is one."""
    if not argv:
        return ""
    if basename(argv[0]) in ("sh", "bash", "ash") and len(argv) > 2:
        text = argv[-1]
    else:
        text = " ".join(argv)
    m = re.search(r"\brm\s+-\w*[rRf]\w*|\bdrop\s+(?:database|table|schema)\b|\btruncate\s+table\b"
                  r"|\bflushall\b|\bflushdb\b|\bdropDatabase\b|\bdropdb\b|\bmkfs\b", text, re.I)
    return m[0] if m else ""


_HELM_VALUED = frozenset({
    "-n", "--namespace", "--kube-context", "--kubeconfig", "-f", "--values", "--set",
    "--set-string", "--set-file", "--set-json", "--version", "--timeout", "--repo", "--username",
    "--password", "-o", "--output", "--history-max", "--description", "--registry-config",
    "--repository-config", "--post-renderer", "-e", "--environment", "--kube-apiserver", "--kube-token", "--revision",
})
_HELM_MUTATING = frozenset({"install", "upgrade", "rollback", "apply", "sync", "push"})


def _helm(cmd: SimpleCommand) -> CommandIntent:
    a = _parse_args(cmd.argv[1:], _HELM_VALUED)
    if a.positional[:1] == ["secrets"]:            # the helm-secrets plugin wraps helm
        a.positional.pop(0)
    if not a.positional:
        return _none("bare helm")
    tool = cmd.argv[0]
    sub = a.positional[0].lower()
    targets = a.positional[1:]
    values = a.get("-f", "--values", "--file")
    charts: list[str] = []
    if sub in ("uninstall", "delete", "del", "un", "destroy"):
        cls = DESTRUCTIVE
    elif sub in _HELM_MUTATING:
        cls = MUTATING
        charts, targets = targets[1:2], targets[:1]
    else:
        cls = READ
    if _is_dry_run(a):
        cls = READ
    context = a.first("--kube-context")
    env_flag = a.first("-e", "--environment")     # helmfile
    return CommandIntent(f"{tool} {sub}", targets[0] if targets else "", True, f"{tool} {sub}",
                         op_class=cls, targets=targets, namespace=a.first("-n", "--namespace"),
                         cwd=cmd.cwd, directory_scoped=tool == "helmfile" and not targets,
                         paths=_paths(cmd, [c for c in charts if c.startswith((".", "/", "~"))]),
                         hints=[h for h in (context, env_flag, *values) if h],
                         kube_context=context, uses_kube=cls != READ)


# ---------------------------------------------------------------------------
# Containers
# ---------------------------------------------------------------------------

_DOCKER_VALUED = frozenset({
    "-H", "--host", "-c", "--context", "--config", "-l", "--log-level", "-f", "--filter", "-t",
    "--tag", "--name", "-v", "--volume", "-p", "--publish", "-e", "--env", "--env-file", "-w",
    "--workdir", "-u", "--user", "--network", "--platform", "--build-arg", "--target", "--time",
    "-s", "--signal", "-n", "--tail", "--since", "--format", "--mount", "--entrypoint", "--label",
})
_DOCKER_GROUPS = frozenset({
    "volume", "container", "image", "network", "system", "builder", "buildx", "context", "stack",
    "service", "swarm", "node", "secret", "config", "manifest", "plugin", "scout", "trust", "pod",
})
_DOCKER_MUTATING = frozenset({
    "run", "start", "stop", "restart", "kill", "create", "update", "deploy", "scale", "rename",
    "pause", "unpause", "push", "leave", "init", "join", "rollback", "connect", "disconnect",
})
_DOCKER_BOOL_F = frozenset({"rm", "rmi", "prune"})   # here -f means --force and -v --volumes


def _docker(cmd: SimpleCommand) -> CommandIntent:
    tool, args = cmd.argv[0], cmd.argv[1:]
    # Global options come before the subcommand and must not eat it.
    pre = 0
    while pre < len(args) and args[pre].startswith("-"):
        pre += 2 if args[pre] in ("-H", "--host", "-c", "--context", "--config", "-l",
                                  "--log-level") else 1
    top = _parse_args(args[:pre], _DOCKER_VALUED)
    rest = args[pre:]
    if not rest:
        return _none(f"bare {tool}")
    hints = [h for h in (top.first("-H", "--host"), top.first("-c", "--context"),
                         cmd.env.get("DOCKER_HOST", ""), cmd.env.get("DOCKER_CONTEXT", "")) if h]
    if rest[0] == "compose":
        intent = _docker_compose(SimpleCommand(["docker-compose", *rest[1:]], cmd.env, cmd.cwd))
        intent.hints += hints
        return intent

    group = ""
    sub = rest[0].lower()
    tail = rest[1:]
    if sub in _DOCKER_GROUPS:
        if not tail:
            return _none(f"bare {tool} {sub}")
        group, sub, tail = sub, tail[0].lower(), tail[1:]
    if sub in _DOCKER_BOOL_F:
        a = _parse_args(tail, frozenset({"--filter"}))
    else:
        a = _parse_args(tail, _DOCKER_VALUED)
    op = " ".join(x for x in (tool, group, sub) if x)
    targets = a.positional

    if group == "context" or group == "buildx" or (group == "builder" and sub == "prune"):
        cls = READ                         # local client settings and build cache
    elif sub in ("rm", "rmi", "prune", "remove") or (group == "stack" and sub == "down"):
        cls = DESTRUCTIVE
    elif sub in _DOCKER_MUTATING:
        cls = MUTATING
        targets = targets[:1] if sub == "run" else targets
    elif sub == "exec":
        hit = _inner_destructive(targets[1:])
        op, cls = (f"{tool} exec {hit}", DESTRUCTIVE) if hit else (op, READ)
        targets = targets[:1]
    else:
        cls = READ
    return CommandIntent(op, targets[0] if targets else "", True, op, op_class=cls,
                         targets=targets, cwd=cmd.cwd, hints=hints)


_COMPOSE_VALUED = frozenset({
    "-f", "--file", "-p", "--project-name", "--profile", "--env-file", "--project-directory",
    "--context", "-t", "--timeout", "--rmi", "--scale", "-H", "--host", "-e", "--env", "-u",
    "--user", "-w", "--workdir", "--tail", "-n", "--name", "--ansi", "--progress",
})
_COMPOSE_MUTATING = frozenset({"up", "start", "stop", "restart", "kill", "create", "scale",
                               "pause", "unpause", "run", "push", "watch"})


def _docker_compose(cmd: SimpleCommand) -> CommandIntent:
    a = _parse_args(cmd.argv[1:], _COMPOSE_VALUED)
    if not a.positional:
        return _none("bare docker-compose")
    sub = a.positional[0].lower()
    targets = a.positional[1:]
    cls = DESTRUCTIVE if sub in ("down", "rm") else MUTATING if sub in _COMPOSE_MUTATING else READ
    op = f"docker compose {sub}"
    if sub == "down" and a.has("-v", "--volumes"):
        op += " --volumes"
    if sub in ("exec", "run"):
        hit = _inner_destructive(targets[1:])
        if hit:
            op, cls = f"docker compose {sub} {hit}", DESTRUCTIVE
        elif sub == "exec":
            cls = READ
        targets = targets[:1]
    if _is_dry_run(a):
        cls = READ
    files = a.get("-f", "--file")
    where = (_paths(cmd, [a.first("--project-directory")]) or [cmd.cwd])[0]
    hints = [*files, a.first("-p", "--project-name"), a.first("--env-file"),
             a.first("--context"), a.first("-H", "--host"), a.first("--profile")]
    return CommandIntent(op, targets[0] if targets else "", True, op, op_class=cls,
                         targets=targets, cwd=where, directory_scoped=not targets and not files,
                         paths=[] if targets else _paths(cmd, files), hints=[h for h in hints if h])


# ---------------------------------------------------------------------------
# Cloud CLIs
# ---------------------------------------------------------------------------

_AWS_GLOBAL_VALUED = frozenset({
    "--profile", "--region", "--endpoint-url", "--output", "--query", "--color", "--ca-bundle",
    "--cli-read-timeout", "--cli-connect-timeout", "--cli-binary-format",
})
_AWS_IDENTIFIER_FLAGS = (
    "--db-instance-identifier", "--db-cluster-identifier", "--global-cluster-identifier",
    "--db-snapshot-identifier", "--bucket", "--bucket-name", "--cluster-name", "--cluster",
    "--clusters", "--cluster-identifier", "--cluster-id", "--cache-cluster-id",
    "--replication-group-id", "--serverless-cache-name", "--nodegroup-name", "--service",
    "--services", "--instance-id", "--instance-ids", "--function-name", "--stack-name",
    "--role-name", "--policy-name", "--policy-arn", "--user-name", "--group-name",
    "--load-balancer-arn", "--load-balancer-name", "--target-group-arn", "--volume-id",
    "--volume-ids", "--snapshot-id", "--queue-url", "--topic-arn", "--table-name", "--secret-id",
    "--repository-name", "--key-id", "--alias-name", "--certificate-arn", "--user-pool-id",
    "--stream-name", "--domain-name", "--distribution-id", "--rest-api-id", "--api-id",
    "--state-machine-arn", "--rule-name", "--auto-scaling-group-name", "--launch-template-id",
    "--launch-template-name", "--vpc-id", "--subnet-id", "--group-id", "--route-table-id",
    "--nat-gateway-id", "--hosted-zone-id", "--log-group-name", "--file-system-id",
    "--backup-vault-name", "--delivery-stream-name", "--resource-arn", "--arn", "--name", "--names",
    "--id", "--key",
)
_AWS_READ = ("describe", "get", "list", "ls", "head", "wait", "lookup", "search", "estimate",
             "preview", "scan", "query", "filter", "batch-get", "select", "tail", "presign",
             "validate", "simulate", "help", "decode", "verify", "download", "start-query",
             "test", "check", "detect", "view", "login", "logout", "assume-role", "configure")
_AWS_DESTRUCTIVE = ("delete", "terminate", "remove", "destroy", "purge", "deregister", "revoke",
                    "schedule-key-deletion", "release", "batch-delete", "disable-key", "rb", "rm",
                    "cancel-key", "reset", "abort", "force-delete", "drop", "disassociate",
                    "detach")


def _verb_match(action: str, verbs: tuple[str, ...]) -> bool:
    return any(action == v or action.startswith(v + "-") for v in verbs)


def _aws(cmd: SimpleCommand) -> CommandIntent:
    a = _parse_args(cmd.argv[1:], _AWS_GLOBAL_VALUED, greedy=frozenset(_AWS_IDENTIFIER_FLAGS),
                    all_valued=True)
    if len(a.positional) < 2:
        return _none("incomplete aws command")
    service, action = a.positional[0].lower(), a.positional[1].lower()
    op = f"aws {service} {action}"
    targets = a.get(*_AWS_IDENTIFIER_FLAGS)

    if service in ("configure", "sso", "help") or \
            (service, action) in (("eks", "update-kubeconfig"), ("sts", "assume-role")):
        cls = READ                         # changes local files or issues a login only
    elif _verb_match(action, _AWS_DESTRUCTIVE):
        cls = DESTRUCTIVE
    elif _verb_match(action, _AWS_READ):
        cls = READ
    else:
        cls = MUTATING

    if service in ("s3", "s3api"):
        uris = [p for p in a.positional[2:] if p.startswith("s3://")]
        targets = [u[5:].split("/", 1)[0] for u in uris] or targets
        if action == "sync" and a.has("--delete"):
            op, cls = "aws s3 sync --delete", DESTRUCTIVE
            targets = targets[-1:]         # only the destination loses objects
        elif action in ("cp", "sync") and not a.positional[-1].startswith("s3://"):
            cls = READ                     # downloading
        elif action == "mv":
            cls = DESTRUCTIVE
    elif action == "update-service" and a.first("--desired-count") == "0":
        cls = DESTRUCTIVE
    if _is_dry_run(a) or a.has("--generate-cli-skeleton"):
        cls = READ

    hints = [h for h in (a.first("--profile"), cmd.env.get("AWS_PROFILE", "")) if h]
    return CommandIntent(op, targets[0] if targets else "", True,
                         f"aws {service} {action} on {targets[0] if targets else '?'}",
                         op_class=cls, targets=targets, cwd=cmd.cwd, hints=hints)


_DESTRUCTIVE_VERBS = frozenset({
    "delete", "destroy", "remove", "rm", "terminate", "drop", "uninstall", "purge", "wipe",
    "erase", "teardown", "undeploy", "down", "nuke", "rb",
})
_READ_VERBS = frozenset({
    "get", "list", "ls", "describe", "show", "view", "status", "info", "version", "help", "logs",
    "log", "read", "tail", "diff", "history", "config", "auth", "login", "logout", "print",
    "validate", "lint", "whoami", "ps", "top", "explain", "search", "cat", "stat", "du", "query",
    "wait", "browse", "ssh", "doctor", "docs", "open", "export", "find", "interactive", "account",
})
_MUTATING_VERBS = frozenset({
    "create", "update", "apply", "deploy", "modify", "set", "patch", "start", "stop", "restart",
    "scale", "add", "resize", "rollback", "sync", "upgrade", "promote", "import", "reset",
    "deallocate", "failover", "restore", "suspend", "resume", "run", "cp", "mv", "mb", "up",
    "enable", "disable", "replace", "rolling-update", "submit", "launch", "put", "edit",
})
_CLOUD_VALUED = frozenset({
    "-g", "--resource-group", "-n", "--name", "-p", "-r", "-l", "--id", "--ids", "-s", "-a", "-c",
    "--cluster", "--app", "--subscription", "--project", "--zone", "--region", "--location",
    "--instance", "--account-name", "--vault-name", "--server", "--format", "--filter", "--query",
    "-o", "--output", "--context", "--configuration", "--account", "-f", "--config-file",
    "--namespace", "--namespace-name", "--state", "--limit", "--sort-by",
})
_CLOUD_TARGET_FLAGS = ("--name", "-n", "--id", "--ids", "--cluster", "--app", "-a",
                       "--vault-name", "--account-name", "--resource-group", "-g")


def _generic(cmd: SimpleCommand) -> CommandIntent:
    """gcloud / az / doctl / eksctl / ...: <cli> <group...> <verb> [target] [flags]."""
    tool = cmd.argv[0]
    # For the storage tools -r means "recursive"; elsewhere it takes a value.
    storage = tool in ("gsutil", "bq") or "storage" in cmd.argv[1:3]
    a = _parse_args(cmd.argv[1:], _CLOUD_VALUED - {"-r", "-a", "-f", "-n"} if storage
                    else _CLOUD_VALUED)
    words = a.positional
    if not words:
        return _none(f"bare {tool}")
    at, cls = -1, ""
    for i, word in enumerate(words):
        w = word.lower()
        head = w.split("-", 1)[0]
        # `remove-iam-policy-binding` and `get-credentials` carry their verb in front.
        for verbs, name in ((_DESTRUCTIVE_VERBS, DESTRUCTIVE), (_READ_VERBS, READ),
                            (_MUTATING_VERBS, MUTATING)):
            if w in verbs or (head != w and head in verbs):
                at, cls = i, name
                break
        # `config`, `account`, `logs` are also group names: keep looking for a verb.
        if at >= 0 and not (cls == READ and i == 0 and len(words) > 1):
            break
    if at < 0:
        return _none(f"no known verb in {tool} command")
    op = " ".join([tool, *words[:at + 1]])
    positional = words[at + 1:]
    # `eksctl delete cluster --name prod`: the flag names it, the word is only its type.
    targets = [*a.get(*_CLOUD_TARGET_FLAGS)[:1], *positional]
    targets = [re.sub(r"^(?:gs|s3)://([^/]+).*", r"\1", t) for t in targets]
    if words[0] in ("config", "auth", "account", "login") and tool in ("gcloud", "az", "doctl"):
        cls = READ                         # local client settings
    if _is_dry_run(a):
        cls = READ
    hints = [*a.get("--project", "--subscription", "--context", "--configuration", "--account",
                    "-g", "--resource-group", "--cluster", "--app", "-a", "-f", "--config-file"),
             *(cmd.env.get(k, "") for k in ("CLOUDSDK_CORE_PROJECT", "AWS_PROFILE"))]
    return CommandIntent(op, targets[0] if targets else "", True,
                         f"{tool} {words[at]} on {targets[0] if targets else '?'}",
                         op_class=cls, targets=targets, cwd=cmd.cwd, hints=[h for h in hints if h])


# ---------------------------------------------------------------------------
# Configuration management, task runners, files
# ---------------------------------------------------------------------------

_TEARDOWN = re.compile(r"(?:^|[-_:./])(destroy|teardown|tear-?down|undeploy|uninstall|nuke|purge|"
                       r"wipe|decommission)(?:$|[-_:./])", re.I)
_ANSIBLE_VALUED = frozenset({"-i", "--inventory", "--inventory-file", "-l", "--limit", "-e",
                             "--extra-vars", "-m", "--module-name", "-a", "--args", "-u", "--user",
                             "-t", "--tags", "--skip-tags", "-f", "--forks", "--vault-password-file"})


def _engram(cmd: SimpleCommand) -> CommandIntent:
    """An agent should not quietly switch off the check it is subject to."""
    sub = cmd.argv[1] if len(cmd.argv) > 1 else ""
    if sub not in ("hook-uninstall", "clear"):
        return _none("engram")
    return CommandIntent(f"engram {sub}", "Engram's safety hook" if sub == "hook-uninstall" else
                         "Engram's database", True, "engram", op_class=DESTRUCTIVE, cwd=cmd.cwd,
                         precise=False)


# Hosting and data CLIs where only deletion is worth a question. Extra words that delete:
_HOSTING: dict[str, tuple[str, ...]] = {
    **dict.fromkeys((
        "vercel", "vc", "netlify", "firebase", "supabase", "neonctl", "neon", "serverless", "sls",
        "sst", "consul", "wrangler", "turso", "pscale", "linode-cli", "hcloud", "oci", "scw",
        "vultr-cli", "civo", "atlas", "confluent", "avn", "eb", "copilot", "sam", "amplify",
        "zappa", "istioctl", "linkerd", "cilium", "upstash", "render", "influx"), ()),
    "heroku": ("reset",), "vault": ("disable",), "etcdctl": ("del",), "nomad": ("stop",),
    "talosctl": ("reset",), "kubeadm": ("reset",), "rclone": ("sync", "deletefile"), "mc": (),
}


def _hosting(cmd: SimpleCommand) -> CommandIntent:
    tool, extra = cmd.argv[0], _HOSTING[cmd.argv[0]]
    # `heroku pg:reset` and `netlify sites:delete` join group and verb with a colon.
    words = [w for i, t in enumerate(cmd.argv[1:]) for w in
             (t.split(":") if i == 0 and re.fullmatch(r"[a-z]+(:[a-z-]+)+", t) else [t])]
    plain = [w for w in words if not w.startswith("-")]
    a = _parse_args(words, _CLOUD_VALUED | {"--stage", "-e", "--env", "--environment"})
    sql = datastores.sql_danger("; ".join(words))
    at = next((i for i, w in enumerate(plain[:4]) if w in _DESTRUCTIVE_VERBS or w in extra), -1)
    if "--local" in words or _is_dry_run(a) or (at < 0 and not sql):
        return _none(f"{tool} without a delete")
    op = f"{tool}: {sql}" if sql else " ".join([tool, *plain[:at + 1]])
    names = [*a.get(*_CLOUD_TARGET_FLAGS)[:1], *(plain[at + 1:at + 2] if at >= 0 else [])]
    hints = a.get("--stage", "-s", "-e", "--env", "--environment", "--project", "-a", "--app")
    return CommandIntent(op, names[0] if names else "", True, op, op_class=DESTRUCTIVE,
                         targets=names, cwd=cmd.cwd, hints=hints)


def _ansible(cmd: SimpleCommand) -> CommandIntent:
    tool = cmd.argv[0]
    a = _parse_args(cmd.argv[1:], _ANSIBLE_VALUED)
    if not a.positional:
        return _none(f"bare {tool}")
    module = a.first("-m", "--module-name")
    if a.has("-C", "--check", "--syntax-check", "--list-hosts", "--list-tasks", "--version") or \
            module in ("ping", "setup", "debug", "stat"):
        cls = READ
    elif _TEARDOWN.search(a.positional[0]) or _inner_destructive([a.first("-a", "--args") or ""]):
        cls = DESTRUCTIVE
    else:
        cls = MUTATING
    playbooks = a.positional if tool == "ansible-playbook" else []
    hints = [*a.get("-i", "--inventory", "--inventory-file", "-l", "--limit", "-e", "--extra-vars"),
             *a.positional]
    return CommandIntent(f"{tool} {a.positional[0]}", "", True, "ansible run", op_class=cls,
                         cwd=cmd.cwd, paths=_paths(cmd, playbooks), hints=hints)


def _task_runner(cmd: SimpleCommand) -> CommandIntent:
    """`make destroy`, `just teardown-prod`, `npm run infra:destroy`: only when the name says so."""
    tool = cmd.argv[0]
    a = _parse_args(cmd.argv[1:], frozenset({"-C", "--directory", "-f", "--file", "-j", "--prefix"}))
    names = a.positional
    if tool in ("npm", "pnpm", "yarn", "bun"):
        if names[:1] in (["uninstall"], ["remove"], ["rm"]):
            return _none("package manager")
        names = names[1:] if names[:1] in (["run"], ["run-script"]) else []
    hit = next((n for n in names if _TEARDOWN.search(n) and "=" not in n), "")
    if not hit:
        return _none(f"{tool} target is not a teardown")
    where = (_paths(cmd, [a.first("-C", "--directory", "--prefix")]) or [cmd.cwd])[0]
    return CommandIntent(f"{tool} {hit}", "", True, "teardown target", op_class=DESTRUCTIVE,
                         cwd=where, directory_scoped=True, precise=False,
                         hints=[hit, *[n for n in names if "=" in n]])


def _rm(cmd: SimpleCommand) -> CommandIntent:
    """rm matters when it is recursive or forced, or when it removes Terraform state."""
    flags: list[str] = []
    names: list[str] = []
    for i, tok in enumerate(cmd.argv[1:], start=1):
        if tok == "--":
            names += cmd.argv[i + 1:]
            break
        (flags if tok.startswith("-") and tok != "-" else names).append(tok)
    recursive = any(f in ("--recursive", "--force") or
                    (not f.startswith("--") and set(f) & set("rRf")) for f in flags)
    state = [n for n in names if ".tfstate" in os.path.basename(n)]
    if not names or not (recursive or state):
        return _none("rm without -r/-f flags")
    return CommandIntent("rm -rf" if recursive else "rm", names[0], True,
                         f"rm of {len(names)} path(s)", op_class=DESTRUCTIVE, targets=names,
                         cwd=cmd.cwd, paths=_paths(cmd, names))


def _find(cmd: SimpleCommand) -> CommandIntent:
    args = cmd.argv[1:]
    runs_rm = any(t in ("-exec", "-execdir", "-ok") and basename(args[i + 1]) == "rm"
                  for i, t in enumerate(args[:-1]))
    if "-delete" not in args and not runs_rm:
        return _none("find without -delete")
    roots = []
    for tok in args:
        if tok.startswith(("-", "(", "!")):
            break
        roots.append(tok)
    roots = roots or ["."]
    return CommandIntent("find -delete", roots[0], True, "find that deletes", op_class=DESTRUCTIVE,
                         targets=roots, cwd=cmd.cwd, paths=_paths(cmd, roots))


_HANDLERS: dict[str, Callable[[SimpleCommand], CommandIntent]] = {
    "terraform": _terraform, "tofu": _terraform, "terragrunt": _terraform,
    "pulumi": _pulumi_cdk, "cdk": _pulumi_cdk, "cdktf": _pulumi_cdk,
    "kubectl": _kubectl, "oc": _kubectl, "kustomize": _kubectl, "k": _kubectl,
    "helm": _helm, "helmfile": _helm,
    "docker": _docker, "podman": _docker, "nerdctl": _docker,
    "docker-compose": _docker_compose, "podman-compose": _docker_compose,
    "aws": _aws, "awslocal": lambda _cmd: _none("localstack"),
    "gcloud": _generic, "az": _generic, "azure": _generic, "doctl": _generic,
    "ibmcloud": _generic, "eksctl": _generic, "kops": _generic, "argocd": _generic,
    "flux": _generic, "velero": _generic, "bq": _generic, "fly": _generic, "flyctl": _generic,
    "railway": _generic, "gsutil": _generic,
    "ansible": _ansible, "ansible-playbook": _ansible,
    "make": _task_runner, "just": _task_runner, "task": _task_runner, "npm": _task_runner,
    "pnpm": _task_runner, "yarn": _task_runner, "bun": _task_runner,
    "rm": _rm, "find": _find, "engram": _engram,
    **dict.fromkeys(_HOSTING, _hosting), **datastores.HANDLERS,
}

# Used only when the string cannot be parsed as shell.
_LOOKS_DESTRUCTIVE = re.compile(
    r"\b(?:terraform|tofu|terragrunt|pulumi|cdk)\b[^\n;|&]*\bdestroy\b"
    r"|\b(?:kubectl|oc)\b[^\n;|&]*\bdelete\b|\bhelm\b[^\n;|&]*\b(?:uninstall|delete)\b"
    r"|\baws\b[^\n;|&]*\b(?:delete|terminate|remove)-\w+"
    r"|\b(?:gcloud|az)\b[^\n;|&]*\bdelete\b", re.I)


def classify_all(command: str, cwd: str = "") -> list[CommandIntent]:
    """Every infrastructure command in `command`, in the order the shell would reach it."""
    text = (command or "").strip()
    if not text:
        return []
    cwd = local_path(cwd)
    try:
        commands = parse(text, cwd)
    except (ShellParseError, RecursionError):
        m = _LOOKS_DESTRUCTIVE.search(text)
        if not m:
            return []
        # The words are there but we can't tell what runs: assess it as untargeted.
        return [CommandIntent(" ".join(m[0].split())[:80], "", True, "could not parse the command",
                              op_class=DESTRUCTIVE, cwd=cwd, directory_scoped=True,
                              precise=False)]
    out = []
    for cmd in commands:
        handler = _HANDLERS.get(cmd.argv[0])
        if handler is None:
            continue
        intent = handler(cmd)
        if not intent.is_infra_command:
            continue
        if cmd.via:
            intent.rationale += f" (via {cmd.via})"
            if cmd.via.startswith("ssh "):
                intent.hints.append(cmd.via[4:])
                if intent.operation.startswith("rm"):
                    if all(re.match(r"/(?:var/)?tmp/.", t) for t in intent.targets):
                        continue
                    intent.paths = []          # another machine's files: the index can't help
        out.append(intent)
    return out


def classify(command: str, cwd: str = "") -> CommandIntent:
    """The most dangerous infrastructure command in `command` (the first, on a tie)."""
    intents = classify_all(command, cwd)
    if not intents:
        return _none("no infra-affecting command found")
    return max(intents, key=lambda i: _RANK.get(i.op_class, 1))
