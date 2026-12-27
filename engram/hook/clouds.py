"""What a cloud or hosting CLI command would do.

The verb tables are checked against every command of the AWS, Google Cloud and Azure CLIs:
see tests/test_cloud_verbs.py.
"""

from __future__ import annotations

import re

from engram.hook import datastores
from engram.hook.intent import (
    DESTRUCTIVE, MUTATING, READ, CommandIntent, _is_dry_run, _none, _parse_args,
)
from engram.hook.shell import SimpleCommand, read_text

# Switching off the thing that would have stopped a delete is the first half of the delete.
_PROTECTION_OFF = re.compile(
    r"--no-(?:enable-)?(?:deletion|termination)-protect(?:ion|ed)(?:-enabled)?(?=\s|$)"
    r"|--no-disable-api-termination\b|deletion_protection\.enabled,\s*Value=false"
    r"|--(?:enable-)?(?:deletion-protection|purge-protection|soft-delete)(?:-enabled)?[= ]false\b"
    r"|--backup-retention-period[= ]0\b|--no-backup(?=\s|$)|--no-versioning(?=\s|$)|Status=Suspended", re.I)


def _turns_off_protection(cmd: SimpleCommand, action: str) -> bool:
    return bool(_PROTECTION_OFF.search(" ".join(cmd.argv))) and \
        not action.startswith(("create", "run", "restore", "deploy"))      # a new resource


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
                    "schedule-key-deletion", "release", "disable-key", "rb", "rm", "reset", "abort",
                    "drop", "disassociate", "detach", "close-account", "dispose", "undeploy",
                    "deprovision")
_AWS_PREFIX = re.compile(r"^(?:admin|batch|bulk|force|start-remote)-(?=delete|remove|terminate|describe|get|list)")
_AWS_TAGS = re.compile(r"^(?:untag|(?:remove|delete)-tags)\b")
# Route 53 and DynamoDB take the delete inside a JSON document.
_AWS_JSON_DELETE = re.compile(r"[\"']?Action[\"']?\s*[:=]\s*[\"']?DELETE\b|\bDeleteRequest\b")


def _verb_match(action: str, verbs: tuple[str, ...]) -> bool:
    return any(action == v or action.startswith(v + "-") for v in verbs)


def aws(cmd: SimpleCommand) -> CommandIntent:
    a = _parse_args(cmd.argv[1:], _AWS_GLOBAL_VALUED, greedy=frozenset(_AWS_IDENTIFIER_FLAGS),
                    all_valued=True)
    if len(a.positional) < 2:
        return _none("incomplete aws command")
    service, action = a.positional[0].lower(), a.positional[1].lower()
    op = f"aws {service} {action}"
    verb = _AWS_PREFIX.sub("", action)
    targets = a.get(*_AWS_IDENTIFIER_FLAGS)

    if service in ("configure", "sso", "help") or \
            (service, action) in (("eks", "update-kubeconfig"), ("sts", "assume-role")):
        cls = READ                         # changes local files or issues a login only
    elif _AWS_TAGS.match(action):
        cls = MUTATING
    elif _verb_match(verb, _AWS_DESTRUCTIVE):
        cls = DESTRUCTIVE
    elif _verb_match(verb, _AWS_READ):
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
            # Moving a local file up only removes the local one.
            cls = DESTRUCTIVE if a.positional[2:3] and a.positional[2].startswith("s3://") else MUTATING
    elif "0" in (a.first("--desired-count"), a.first("--desired-capacity"), a.first("--max-size")) \
            and action in ("update-service", "set-desired-capacity", "update-auto-scaling-group"):
        cls = DESTRUCTIVE
    elif (service, action) in (("route53", "change-resource-record-sets"),
                               ("dynamodb", "batch-write-item"),
                               ("dynamodb", "transact-write-items")):
        for value in a.get("--change-batch", "--request-items", "--transact-items", "--cli-input-json"):
            text = read_text(value[7:], cmd.cwd) if value.startswith("file://") else value
            if _AWS_JSON_DELETE.search(text) or "\"Delete\"" in text:
                op, cls = f"{op} (deletes records)", DESTRUCTIVE
    if cls == MUTATING and _turns_off_protection(cmd, action):
        op, cls = f"{op} (turns off protection)", DESTRUCTIVE
    if _is_dry_run(a) or a.has("--generate-cli-skeleton"):
        cls = READ

    hints = [h for h in (a.first("--profile"), cmd.env.get("AWS_PROFILE", "")) if h]
    return CommandIntent(op, targets[0] if targets else "", True,
                         f"aws {service} {action} on {targets[0] if targets else '?'}",
                         op_class=cls, targets=targets, cwd=cmd.cwd, hints=hints)


_DESTRUCTIVE_VERBS = frozenset({
    "delete", "destroy", "remove", "rm", "terminate", "drop", "uninstall", "purge", "wipe",
    "erase", "teardown", "undeploy", "down", "nuke", "rb", "reimage", "decommission", "obliterate",
})
_READ_VERBS = frozenset({
    "get", "list", "ls", "describe", "show", "view", "status", "info", "version", "help", "logs",
    "log", "read", "tail", "diff", "history", "config", "auth", "login", "logout", "print",
    "validate", "lint", "whoami", "ps", "top", "explain", "search", "cat", "stat", "du", "query",
    "wait", "browse", "ssh", "doctor", "docs", "open", "export", "find", "interactive", "account",
    "exists", "download", "check", "test", "lookup", "verify", "what-if", "stats", "metrics", "url",
})
_MUTATING_VERBS = frozenset({
    "create", "update", "apply", "deploy", "modify", "set", "patch", "start", "stop", "restart",
    "scale", "add", "resize", "rollback", "sync", "upgrade", "promote", "import", "reset",
    "deallocate", "failover", "restore", "suspend", "resume", "run", "cp", "mv", "mb", "up",
    "enable", "disable", "replace", "rolling-update", "submit", "launch", "put", "edit",
    "cancel", "assign", "approve", "reject", "renew", "upload", "migrate", "move", "clear", "copy",
    "activate", "deactivate", "register", "unregister", "attach", "detach", "swap", "revert",
    "execute", "exec", "invoke", "publish", "pause", "switchover", "rotate", "rename", "enroll",
    "unenroll", "revoke", "grant", "lock", "unlock", "commit", "snapshot", "backup", "clone",
    "undelete", "recover", "abort", "close", "convert", "redeploy", "regenerate", "unset",
})
_VERBS = {**dict.fromkeys(_MUTATING_VERBS, MUTATING), **dict.fromkeys(_READ_VERBS, READ),
          **dict.fromkeys(_DESTRUCTIVE_VERBS, DESTRUCTIVE)}
# Words that also name a group: `az storage account delete`, `az webapp config ssl delete`.
# They count only when no real verb follows. Taken from the official command lists.
_GROUP_WORDS = frozenset({
    "account", "auth", "backup", "clone", "config", "copy", "export", "import", "info", "lock", "log",
    "logs", "metrics", "migrate", "move", "query", "restore", "scale", "search", "set", "snapshot",
    "stats", "test", "upgrade", "url", "version", "delete-policy", "soft-delete",
})
# In `remove-iam-policy-binding` the first part is the verb. In `restore-point` it is a name.
_FRONT_VERBS = _DESTRUCTIVE_VERBS | {"get", "list", "describe", "show", "add", "create"}

_ENDS_IN_DELETE = re.compile(r"[a-z]-(?:delete|destroy|remove|purge)$")


def _find_verb(tool: str, words: list[str]) -> tuple[int, str]:
    """Which word is the verb, and what it does. (-1, "") if none is known."""
    start = 1 if words[0] in ("alpha", "beta", "preview") else 0       # gcloud release tracks
    fallback = (-1, "")
    for i, word in enumerate(words[start:], start):
        w = word.lower()
        head, _, rest = w.partition("-")
        if _ENDS_IN_DELETE.search(w) and w not in _GROUP_WORDS:      # data-objects batch-delete
            return i, DESTRUCTIVE
        cls = _VERBS.get(w) or (w in _GROUP_WORDS and READ) or (_VERBS.get(head) if re.fullmatch(r"[a-z][a-z0-9-]+", rest) else None)
        if not cls:
            continue
        group = w in _GROUP_WORDS or (w not in _VERBS and head not in _FRONT_VERBS) or \
            (tool == "gcloud" and i == start and w in ("run", "deploy"))
        if not group:
            return i, cls
        if fallback[0] < 0 or (fallback[1], cls) == (READ, MUTATING):
            fallback = (i, cls)
    return fallback


_CLOUD_VALUED = frozenset({
    "-g", "--resource-group", "-n", "--name", "-p", "-r", "-l", "--id", "--ids", "-s", "-a", "-c",
    "--cluster", "--app", "--subscription", "--project", "--zone", "--region", "--location",
    "--instance", "--account-name", "--vault-name", "--server", "--format", "--filter", "--query",
    "-o", "--output", "--context", "--configuration", "--account", "-f", "--config-file",
    "--namespace", "--namespace-name", "--state", "--limit", "--sort-by",
})
_CLOUD_TARGET_FLAGS = ("--name", "-n", "--id", "--ids", "--cluster", "--app", "-a",
                       "--vault-name", "--account-name", "--resource-group", "-g")


def generic(cmd: SimpleCommand) -> CommandIntent:
    """gcloud / az / doctl / eksctl / ...: <cli> <group...> <verb> [target] [flags]."""
    tool = cmd.argv[0]
    # For the storage tools -r means "recursive"; elsewhere it takes a value.
    storage = tool in ("gsutil", "bq") or "storage" in cmd.argv[1:3]
    valued = _CLOUD_VALUED - {"-r", "-a", "-f", "-n"} if storage else _CLOUD_VALUED
    if tool == "az":
        valued = valued | {"--method", "-m", "--url", "-u", "--uri"}
    a = _parse_args(cmd.argv[1:], valued)
    words = a.positional
    if not words:
        return _none(f"bare {tool}")
    if tool == "az" and words[0] == "rest":
        # The raw API: `az rest --method delete --url https://management.azure.com/...`
        if a.first("--method", "-m").lower() != "delete":
            return _none("az rest without a delete")
        url = re.sub(r"[?#].*", "", a.first("--url", "-u", "--uri"))
        name = url.rstrip("/").rsplit("/", 1)[-1]
        return CommandIntent("az rest DELETE", name, True, "az rest DELETE", op_class=DESTRUCTIVE,
                             targets=[name] if name else [], cwd=cmd.cwd,
                             precise=bool(re.match(r"https://management\.azure\.com/|/", url)),
                             hints=[url] if url else [])
    at, cls = _find_verb(tool, words)
    if at < 0:
        return _none(f"no known verb in {tool} command")
    op = " ".join([tool, *words[:at + 1]])
    positional = words[at + 1:]
    # `eksctl delete cluster --name prod`: the flag names it, the word is only its type.
    targets = [*a.get(*_CLOUD_TARGET_FLAGS)[:1], *positional]
    targets = [re.sub(r"^(?:gs|s3)://([^/]+).*", r"\1", t) for t in targets]
    if tool in ("gcloud", "az", "doctl") and (
            words[0] in ("config", "auth", "login") or
            # `az account lock delete` and `az account management-group delete` are real.
            (words[0] == "account" and not (tool == "az" and len(words[:at + 1]) > 2))):
        cls = READ                         # local client settings
    if cls == MUTATING and _turns_off_protection(cmd, words[at].lower()):
        op, cls = f"{op} (turns off protection)", DESTRUCTIVE
    if _is_dry_run(a):
        cls = READ
    hints = [*a.get("--project", "--subscription", "--context", "--configuration", "--account",
                    "-g", "--resource-group", "--cluster", "--app", "-a", "-f", "--config-file"),
             *(cmd.env.get(k, "") for k in ("CLOUDSDK_CORE_PROJECT", "AWS_PROFILE"))]
    return CommandIntent(op, targets[0] if targets else "", True,
                         f"{tool} {words[at]} on {targets[0] if targets else '?'}",
                         op_class=cls, targets=targets, cwd=cmd.cwd, hints=[h for h in hints if h])



# Hosting and data CLIs where only deletion is worth a question. Extra words that delete:
_HOSTING: dict[str, tuple[str, ...]] = {
    **dict.fromkeys((
        "vercel", "vc", "netlify", "firebase", "supabase", "neonctl", "neon", "serverless", "sls",
        "sst", "consul", "wrangler", "turso", "pscale", "linode-cli", "hcloud", "oci", "scw", "exo",
        "vultr-cli", "civo", "atlas", "confluent", "avn", "eb", "copilot", "sam", "amplify",
        "zappa", "istioctl", "linkerd", "cilium", "upstash", "render", "influx", "openstack", "dokku",
        "vagrant", "ceph", "s5cmd", "mc", "azcopy", "glab", "barman"), ()),
    "heroku": ("reset",), "vault": ("disable",), "etcdctl": ("del",), "nomad": ("stop",),
    "talosctl": ("reset",), "kubeadm": ("reset",), "rclone": ("sync", "deletefile"),
    "s3cmd": ("del",), "airflow": ("reset",), "nats": ("purge",),
    # Virtual machines and storage
    "qm": ("delsnapshot",), "pct": ("delsnapshot",), "pvesm": ("free",), "virsh": ("undefine",),
    "lxc": (), "incus": (), "zfs": (), "zpool": ("labelclear",), "rbd": (), "rados": ("rmpool",),
    # Backups: often all that is left after a mistake
    "restic": ("forget", "prune"), "borg": ("prune",), "pgbackrest": ("expire",), "wal-g": (),
    # Queues
    "rabbitmqctl": ("delete_queue", "delete_vhost", "delete_user", "purge_queue", "force_reset", "reset"),
}

def hosting(cmd: SimpleCommand) -> CommandIntent:
    tool, extra = cmd.argv[0], _HOSTING[cmd.argv[0]]
    # `heroku pg:reset` and `netlify sites:delete` join group and verb with a colon.
    words = [w for i, t in enumerate(cmd.argv[1:]) for w in
             (t.split(":") if i == 0 and re.fullmatch(r"[a-z]+(:[a-z-]+)+", t) else [t])]
    plain = [w for w in words if not w.startswith("-")]
    a = _parse_args(words, _CLOUD_VALUED | {"--stage", "-e", "--env", "--environment", "--repo"})
    if tool == "restic":                       # restic -r s3:... forget --keep-last 1
        plain = a.positional[:1]
    sql = datastores.sql_danger("; ".join(words))
    at = next((i for i, w in enumerate(plain[:4]) if w in _DESTRUCTIVE_VERBS or w in extra or
               _ENDS_IN_DELETE.search(w)), -1)
    if tool == "azcopy" and plain[:1] == ["sync"] and "--delete-destination=true" in words:
        at = 0
    dry = _is_dry_run(a) or (tool in ("restic", "borg", "rclone", "zfs") and "-n" in words)
    if "--local" in words or dry or (at < 0 and not sql):
        return _none(f"{tool} without a delete")
    op = f"{tool}: {sql}" if sql else " ".join([tool, *plain[:at + 1]])
    names = [*a.get(*_CLOUD_TARGET_FLAGS)[:1], *(plain[at + 1:at + 2] if at >= 0 else [])]
    hints = [*a.get("--stage", "-s", "-e", "--env", "--environment", "--project", "-a", "--app", "-r",
                    "--repo"),
             *(v for k in ("RESTIC_REPOSITORY", "BORG_REPO") if (v := cmd.env.get(k, "")))]
    return CommandIntent(op, names[0] if names else "", True, op, op_class=DESTRUCTIVE,
                         targets=names, cwd=cmd.cwd, hints=hints)


HANDLERS = {
    "aws": aws, "awslocal": lambda _cmd: _none("localstack"),
    **dict.fromkeys(("gcloud", "az", "azure", "doctl", "ibmcloud", "eksctl", "kops", "argocd", "flux",
                     "velero", "bq", "fly", "flyctl", "railway", "gsutil"), generic),
    **dict.fromkeys(_HOSTING, hosting),
}
