"""Stand-ins for `aws`, `gcloud`, `bq`, `az` and `kubectl`, for tests/test_cloud_e2e.py.

`install(bin_dir)` puts one executable per CLI on disk. Each runs this file, which
checks the exact argv against what the official CLI reference accepts, answers from
a JSON state file ($FAKE_CLOUD_STATE), and appends the argv to $FAKE_CLOUD_LOG. An
unknown subcommand, flag or value fails the way the real CLI does, so a wrong
command line in an importer fails a test instead of hiding behind a mock.

AWS operations, flags and response keys were checked against botocore's service
models; gcloud, bq, az and kubectl against their reference pages. No live account
was involved.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from pathlib import Path

CLIS = ("aws", "gcloud", "bq", "az", "kubectl")

ACCOUNT, OTHER_ACCOUNT = "111122223333", "444455556666"
PROJECT = "acme-prod-1"
SUBSCRIPTION = "0b1f6471-1bf0-4dda-aec3-cb9272f09590"
SECRET = "hunter2-PLANTED-s3cr3t"          # must never reach the database


# ---------------------------------------------------------------------------
# What each CLI accepts.
# ---------------------------------------------------------------------------

# op: (scope, required flags, other flags, flags that take a list)
_PAGED = ("starting-token", "page-size", "max-items")
AWS_OPS: dict[str, tuple] = {
    "sts get-caller-identity": ("global", (), ()),
    "resourcegroupstaggingapi get-resources": ("region", (), ("resource-type-filters", *_PAGED)),
    "rds describe-db-instances": ("region", (), ("db-instance-identifier", *_PAGED)),
    "rds describe-db-clusters": ("region", (), ("db-cluster-identifier", *_PAGED)),
    "ec2 describe-instances": ("region", (), ("instance-ids", "filters", *_PAGED)),
    "ec2 describe-volumes": ("region", (), ("volume-ids", *_PAGED)),
    "ec2 describe-vpcs": ("region", (), ("vpc-ids", *_PAGED)),
    "ec2 describe-subnets": ("region", (), ("subnet-ids", *_PAGED)),
    "ec2 describe-security-groups": ("region", (), ("group-ids", *_PAGED)),
    "ec2 describe-launch-templates": ("region", (), _PAGED),
    "s3api list-buckets": ("global", (), ("prefix", "bucket-region", *_PAGED)),
    "eks list-clusters": ("region", (), _PAGED),
    "eks describe-cluster": ("region", ("name",), ()),
    "lambda list-functions": ("region", (), _PAGED),
    "elbv2 describe-load-balancers": ("region", (), _PAGED),
    "elb describe-load-balancers": ("region", (), _PAGED),
    "ecs list-clusters": ("region", (), _PAGED),
    "ecs list-services": ("region", (), ("cluster", "launch-type", *_PAGED)),
    "sqs list-queues": ("region", (), ("queue-name-prefix", *_PAGED)),
    "sns list-topics": ("region", (), ("starting-token", "max-items")),
    "dynamodb list-tables": ("region", (), _PAGED),
    "iam list-roles": ("global", (), ("path-prefix", *_PAGED)),
    "iam get-account-authorization-details": ("global", (), ("filter", *_PAGED)),
    "secretsmanager list-secrets": ("region", (), _PAGED),
    "ssm describe-parameters": ("region", (), _PAGED),
    "route53 list-hosted-zones": ("global", (), _PAGED),
    "route53 list-resource-record-sets": ("global", ("hosted-zone-id",), _PAGED),
    "cloudfront list-distributions": ("global", (), _PAGED),
    "apigateway get-rest-apis": ("region", (), _PAGED),
    "apigatewayv2 get-apis": ("region", (), _PAGED),
    "autoscaling describe-auto-scaling-groups": ("region", (), _PAGED),
    "elasticache describe-cache-clusters": (
        "region", (), ("show-cache-node-info", "show-cache-clusters-not-in-replication-groups",
                       *_PAGED)),
    "elasticache describe-replication-groups": ("region", (), _PAGED),
    "logs describe-log-groups": ("region", (), _PAGED),
    "cloudwatch describe-alarms": ("region", (), ("alarm-types", *_PAGED)),
    "events list-event-buses": ("region", (), ("name-prefix", "next-token", "limit")),
    "events list-rules": ("region", (), ("event-bus-name", *_PAGED)),
    "stepfunctions list-state-machines": ("region", (), _PAGED),
    "kms list-keys": ("region", (), _PAGED),
    "kms list-aliases": ("region", (), ("key-id", *_PAGED)),
    "acm list-certificates": ("region", (), ("includes", "certificate-statuses", *_PAGED)),
    # The model requires max-results, which the reference page hides. It turns the CLI's own
    # paging off, and cannot be combined with the CLI's paging flags.
    "cognito-idp list-user-pools": ("region", ("max-results",), ("next-token",)),
    "kinesis list-streams": ("region", (), _PAGED),
    "opensearch list-domain-names": ("region", (), ("engine-type",)),
    "opensearch describe-domains": ("region", ("domain-names",), ()),
    "redshift describe-clusters": ("region", (), _PAGED),
    "wafv2 list-web-acls": ("region", ("scope",), ("next-marker", "limit")),
}
_AWS_LIST_FLAGS = {"instance-ids", "domain-names", "resource-type-filters", "alarm-types"}
_AWS_BOOL_FLAGS = {"show-cache-node-info", "no-paginate", "no-cli-pager",
                   "show-cache-clusters-not-in-replication-groups"}
_AWS_GLOBAL_FLAGS = {"output", "region", "profile", "no-cli-pager", "no-paginate"}

GCLOUD_COMMANDS = {
    "config get-value project": set(),
    "compute instances list": {"zones"}, "compute disks list": {"zones"},
    "storage buckets list": {"raw"},
    "sql instances list": set(), "container clusters list": {"location", "region", "zone"},
    "functions list": {"regions", "v2"}, "run services list": {"region", "platform"},
    "pubsub topics list": set(), "pubsub subscriptions list": set(),
    "iam service-accounts list": set(),
    "compute networks list": set(), "compute networks subnets list": {"regions", "network"},
    "compute firewall-rules list": set(), "dns managed-zones list": set(),
    "secrets list": set(), "redis instances list": {"region"},
}
_GCLOUD_GLOBAL = {"project", "format", "quiet", "verbosity"}

AZ_COMMANDS = {
    "account show": (), "group list": (), "vm list": ("show-details",), "disk list": (),
    "storage account list": (), "sql server list": (),
    "sql db list": ("resource-group", "server"), "cosmosdb list": (), "aks list": (),
    "functionapp list": (), "servicebus namespace list": (), "eventhubs namespace list": (),
    "webapp list": (), "containerapp list": (), "network vnet list": (), "network nsg list": (),
    "network private-dns zone list": (), "keyvault list": ("resource-type",),
}

# plural/short names -> (Kind, namespaced)
K8S_KINDS = {
    "Deployment": ("deploy", True), "StatefulSet": ("sts", True), "DaemonSet": ("ds", True),
    "ReplicaSet": ("rs", True), "Pod": ("po", True), "Service": ("svc", True),
    "ConfigMap": ("cm", True), "Secret": ("secret", True), "Ingress": ("ing", True),
    "Job": ("job", True), "CronJob": ("cj", True), "ServiceAccount": ("sa", True),
    "Role": ("role", True), "RoleBinding": ("rolebinding", True),
    "ClusterRole": ("clusterrole", False), "ClusterRoleBinding": ("clusterrolebinding", False),
    "PersistentVolume": ("pv", False), "PersistentVolumeClaim": ("pvc", True),
    "StorageClass": ("sc", False), "HorizontalPodAutoscaler": ("hpa", True),
    "NetworkPolicy": ("netpol", True),
}


def _die(code: int, message: str) -> None:
    sys.stderr.write(message + "\n")
    sys.exit(code)


def _split(args: list[str], usage: int, bools: set[str] = frozenset(),
           lists: set[str] = frozenset(), short: dict[str, str] | None = None):
    """Separate a command's words from its flags, both `--x y` and `--x=y`."""
    words: list[str] = []
    flags: dict[str, str | list[str]] = {}
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if short and a in short:
            a = "--" + short[a]
        if not a.startswith("-"):
            words.append(a)
            continue
        if not a.startswith("--"):
            _die(usage, f"unrecognized arguments: {a}")
        name, eq, value = a[2:].partition("=")
        if name in bools:
            flags[name] = "true"
        elif eq:
            flags[name] = [value] if name in lists else value
        elif name in lists:
            values = []
            while i < len(args) and not args[i].startswith("--"):
                values.append(args[i])
                i += 1
            flags[name] = values
        else:
            if i >= len(args) or args[i].startswith("--"):
                _die(usage, f"argument --{name}: expected one argument")
            flags[name] = args[i]
            i += 1
    return words, flags


def _fail_if_told(state: dict, key: str) -> None:
    for pattern, how in state.get("fail", {}).items():
        if not (key == pattern or key.startswith(pattern + " ")):
            continue
        if how.get("times") is not None:            # fail the first N calls only
            counter = Path(os.environ["FAKE_CLOUD_LOG"] + "." + pattern.replace(" ", "_"))
            seen = int(counter.read_text()) if counter.exists() else 0
            counter.write_text(str(seen + 1))
            if seen >= how["times"]:
                continue
        if how.get("sleep"):
            Path(os.environ["FAKE_CLOUD_LOG"] + ".pid").write_text(str(os.getpid()))
            time.sleep(how["sleep"])
        sys.stdout.write(how.get("stdout", ""))
        sys.stderr.write(how.get("stderr", ""))
        if how.get("code", 0) or "stdout" in how:
            sys.exit(how.get("code", 0))


def _emit(state: dict, payload) -> None:
    if state.get("warn"):
        sys.stderr.write(state["warn"] + "\n")
    sys.stdout.write(state.get("preamble", "") + json.dumps(payload, indent=4) + "\n")


# ---------------------------------------------------------------------------
# aws
# ---------------------------------------------------------------------------

def aws(state: dict, args: list[str]) -> None:
    aws_state = state["aws"]
    if args[:3] == ["configure", "get", "region"]:
        region = aws_state.get("default_region", "")
        if not region:
            sys.exit(1)
        print(region)
        return
    words, flags = _split(args, 252, _AWS_BOOL_FLAGS, _AWS_LIST_FLAGS)
    op = " ".join(words)
    if op not in AWS_OPS:
        _die(252, f"aws: error: argument operation: Invalid choice: '{op}'")
    scope, required, optional = AWS_OPS[op]
    for name in flags:
        if name not in _AWS_GLOBAL_FLAGS and name not in required and name not in optional:
            _die(252, f"Unknown options: --{name}")
    for name in required:
        if name not in flags:
            _die(252, f"aws: error: the following arguments are required: --{name}")
    if flags.get("output") != "json":
        _die(1, "test harness: engram must ask for --output json")

    profile = flags.get("profile", "default")
    if profile not in aws_state["profiles"]:
        _die(255, f"The config profile ({profile}) could not be found")
    _fail_if_told(state, f"aws {op}")
    account = aws_state["accounts"][aws_state["profiles"][profile]]
    if op == "sts get-caller-identity":
        number = aws_state["profiles"][profile]
        _emit(state, {"UserId": "AIDASAMPLEUSERID", "Account": number,
                      "Arn": f"arn:aws:iam::{number}:user/DevAdmin"})
        return

    region = (flags.get("region") or os.environ.get("AWS_REGION")
              or os.environ.get("AWS_DEFAULT_REGION") or aws_state.get("default_region", ""))
    if scope == "global":
        table = account.get("global", {})
    elif not region:
        _die(253, 'You must specify a region. You can also configure your region by running '
                  '"aws configure".')
    else:
        table = account.get(region, {})

    if op == "wafv2 list-web-acls":
        if flags["scope"] == "CLOUDFRONT" and region != "us-east-1":
            _die(254, "An error occurred (WAFInvalidParameterException) when calling the "
                      "ListWebACLs operation: Error reason: The scope is not valid., field: "
                      "SCOPE_VALUE, parameter: CLOUDFRONT")
        acls = table.get(op, {}).get(flags["scope"], [])
        start = int(flags.get("next-marker", "0"))
        page = acls[start:start + 2]               # not a CLI-paginated operation
        out: dict = {"WebACLs": page}
        if page:
            out["NextMarker"] = str(start + len(page))
        _emit(state, out)
        return
    if op == "opensearch describe-domains":
        if len(flags["domain-names"]) > 5:
            _die(254, "An error occurred (ValidationException): Please provide at most 5 domains")
        _emit(state, {"DomainStatusList": [table[op][n] for n in flags["domain-names"]]})
        return
    if op == "events list-event-buses":
        buses = table.get(op, {"EventBuses": [{"Name": "default", "Arn": f"arn:aws:events:{region}:"
                                               f"{ACCOUNT}:event-bus/default"}]})
        _emit(state, buses)
        return
    if op == "cognito-idp list-user-pools":
        pools = table.get(op, {"UserPools": []})["UserPools"]
        start = int(flags.get("next-token", 0))
        end = start + int(flags["max-results"])
        _emit(state, {"UserPools": pools[start:end],
                      **({"NextToken": str(end)} if len(pools) > end else {})})
        return
    if op == "s3api list-buckets" and "page-size" not in flags:
        # BucketRegion is only returned when the request carries a parameter.
        buckets = [{k: v for k, v in b.items() if k != "BucketRegion"}
                   for b in table.get(op, {}).get("Buckets", [])]
        _emit(state, {"Buckets": buckets, "Owner": {"ID": "owner"}})
        return
    if op == "acm list-certificates" and "keyTypes" not in str(flags.get("includes", "")):
        certs = table.get(op, {}).get("CertificateSummaryList", [])
        _emit(state, {"CertificateSummaryList": [
            c for c in certs if c.get("KeyAlgorithm") in ("RSA_1024", "RSA_2048")]})
        return
    if op == "elasticache describe-cache-clusters" and "show-cache-node-info" not in flags:
        clusters = [{k: v for k, v in c.items() if k != "CacheNodes"}
                    for c in table.get(op, {}).get("CacheClusters", [])]
        _emit(state, {"CacheClusters": clusters})
        return

    response = table.get(op, {})
    for key, choices in response.items():
        if key.startswith("@"):                    # answer depends on a parameter
            asked = flags.get(key[1:], "default")
            asked = str(asked).rsplit("/", 1)[-1] if key == "@cluster" else asked
            if asked not in choices:
                _die(254, f"An error occurred (ResourceNotFoundException) when calling {op}: "
                          f"{asked} not found")
            response = choices[asked]
            break
    _emit(state, response)


# ---------------------------------------------------------------------------
# gcloud, bq, az, kubectl
# ---------------------------------------------------------------------------

def gcloud(state: dict, args: list[str]) -> None:
    words, flags = _split(args, 2, {"quiet", "raw", "v2"}, short={"-q": "quiet"})
    command = " ".join(words)
    if command not in GCLOUD_COMMANDS:
        _die(2, f"ERROR: (gcloud) Invalid choice: '{command}'.")
    for name in flags:
        if name not in _GCLOUD_GLOBAL and name not in GCLOUD_COMMANDS[command]:
            _die(2, f"ERROR: (gcloud.{'.'.join(words)}) unrecognized arguments: --{name}")
    _fail_if_told(state, f"gcloud {command}")
    if command == "config get-value project":
        project = state["gcloud"].get("project", "")
        print(project) if project else _die(0, "(unset)")
        return
    if flags.get("format") != "json":
        _die(1, "test harness: engram must ask for --format=json")
    if command == "redis instances list" and not flags.get("region"):
        _die(1, "ERROR: (gcloud.redis.instances.list) Error parsing [region]. The [region] "
                "resource is not properly specified.")
    items = state["gcloud"]["projects"].get(flags.get("project"), {}).get(command, [])
    if command == "redis instances list" and flags["region"] != "-":
        items = [i for i in items if f"/locations/{flags['region']}/" in i["name"]]
    _emit(state, items)


def bq(state: dict, args: list[str]) -> None:
    words, flags = _split(args, 2, {"headless", "quiet", "all"}, short={"-n": "max_results"})
    if words != ["ls"]:
        _die(2, f"FATAL Flags parsing error: unknown command {words}")
    for name in flags:
        if name not in ("headless", "quiet", "format", "project_id", "max_results", "all"):
            _die(1, f"FATAL Flags parsing error: Unknown command line flag '{name}'")
    _fail_if_told(state, "bq ls")
    datasets = state["gcloud"]["projects"].get(flags.get("project_id"), {}).get("bq ls", [])
    _emit(state, datasets[:int(flags.get("max_results", 50))])


def az(state: dict, args: list[str]) -> None:
    words, flags = _split(args, 2, {"only-show-errors", "show-details"},
                          short={"-o": "output", "-g": "resource-group", "-s": "server"})
    command = " ".join(words)
    if command not in AZ_COMMANDS:
        _die(2, f"ERROR: '{command}' is misspelled or not recognized by the system.")
    for name in flags:
        if name not in ("subscription", "output", "query", "only-show-errors") \
                and name not in AZ_COMMANDS[command]:
            _die(2, f"ERROR: unrecognized arguments: --{name}")
    _fail_if_told(state, f"az {command}")
    subs = state["az"]["subscriptions"]
    asked = flags.get("subscription") or state["az"].get("default", "")
    if not asked:
        _die(1, "ERROR: Please run 'az login' to setup account.")
    sub = next((s for s in subs if asked in (s, subs[s]["name"])), None)
    if sub is None:
        _die(1, f"ERROR: The subscription of '{asked}' doesn't exist in cloud 'AzureCloud'.")
    if command == "account show":
        print(sub) if flags.get("output") == "tsv" else _emit(
            state, {"id": sub, "name": subs[sub]["name"], "isDefault": True})
        return
    if flags.get("output") != "json":
        _die(1, "test harness: engram must ask for --output json")
    items = subs[sub].get(command, [])
    if command == "sql db list":
        if "server" not in flags or "resource-group" not in flags:
            _die(2, "ERROR: (--name --resource-group --server | --ids) are required")
        items = items.get(flags["server"], [])
    _emit(state, items)


def kubectl(state: dict, args: list[str]) -> None:
    kube = state["kubectl"]
    if args == ["config", "current-context"]:
        _fail_if_told(state, "kubectl config current-context")
        current = kube.get("current", "")
        print(current) if current else _die(1, "error: current-context is not set")
        return
    words, flags = _split(args, 1, {"all-namespaces"},
                          short={"-o": "output", "-n": "namespace", "-A": "all-namespaces"})
    if len(words) != 2 or words[0] != "get":
        _die(1, f"error: unknown command {words}")
    for name in flags:
        if name not in ("output", "namespace", "all-namespaces", "context", "request-timeout"):
            _die(1, f"error: unknown flag: --{name}")
    context = flags.get("context") or kube.get("current") or "in-cluster"
    if context not in kube["contexts"]:
        _die(1, f'error: context "{context}" does not exist')
    asked = words[1].lower()
    kind = next((k for k, (short, _) in K8S_KINDS.items()
                 if asked in (k.lower(), k.lower() + "s", k.lower() + "es", short,
                              k.lower()[:-1] + "ies")), None)
    if kind is None:
        _die(1, f'error: the server doesn\'t have a resource type "{words[1]}"')
    _fail_if_told(state, f"kubectl get {kind}")
    items = kube["contexts"][context].get(kind, [])
    if K8S_KINDS[kind][1] and flags.get("namespace"):
        items = [i for i in items if i["metadata"]["namespace"] == flags["namespace"]]
    if not items:
        sys.stderr.write("No resources found\n")
    _emit(state, {"apiVersion": "v1", "items": items, "kind": "List",
                  "metadata": {"resourceVersion": ""}})


def main(cli: str, args: list[str]) -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    with open(os.environ["FAKE_CLOUD_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps([cli, *args]) + "\n")
    state = json.loads(Path(os.environ["FAKE_CLOUD_STATE"]).read_text(encoding="utf-8"))
    {"aws": aws, "gcloud": gcloud, "bq": bq, "az": az, "kubectl": kubectl}[cli](state, args)


def install(bin_dir: Path, clis: tuple[str, ...] = CLIS) -> None:
    """Write one launcher per CLI: a script on POSIX, a .cmd shim on Windows."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    for cli in clis:
        if os.name == "nt":
            (bin_dir / f"{cli}.cmd").write_text(
                f'@"{sys.executable}" -I -S "{Path(__file__).resolve()}" {cli} %*\r\n',
                encoding="utf-8")
            continue
        launcher = bin_dir / cli
        # A child process, not exec: gcloud's own launcher works that way.
        launcher.write_text(f'#!/bin/sh\n"{sys.executable}" -I -S "{Path(__file__).resolve()}" '
                            f'{cli} "$@"\nexit $?\n', encoding="utf-8")
        launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)


# ---------------------------------------------------------------------------
# A realistic mid-size company.
# ---------------------------------------------------------------------------

def tags(**kv) -> list[dict]:
    return [{"Key": k, "Value": v} for k, v in kv.items()]


def _aws_region(region: str, env: str) -> dict:
    """One region of the account. `env` is the short name used inside identifiers."""
    long = {"prod": "production", "staging": "staging"}[env]
    tail = f"{region}.rds.amazonaws.com"

    def arn(service: str, rest: str) -> str:
        return f"arn:aws:{service}:{region}:{ACCOUNT}:{rest}"

    h = {"us-east-1": "0a1", "eu-west-1": "0b2"}[region]
    vpc = f"vpc-{h}c2d3e4f5a6b7c8"
    subnets = [f"subnet-{h}{i}1e2f3a4b5c6d" for i in range(4)]
    groups = [f"sg-{h}{i}2f3a4b5c6d7e" for i in range(6)]
    services = ["payments", "orders", "users", "search", "billing"]

    def db(name: str, tagged: dict, **extra) -> dict:
        return {
            "DBInstanceIdentifier": name, "DBInstanceClass": "db.r6g.large", "Engine": "postgres",
            "DBInstanceStatus": "available", "MasterUsername": "postgres", "DBName": "app",
            "Endpoint": {"Address": f"{name}.c9akciq32rgz.{tail}", "Port": 5432,
                         "HostedZoneId": "Z2R2ITUGPM61AM"},
            "AllocatedStorage": 100, "EngineVersion": "15.4", "MultiAZ": True,
            "VpcSecurityGroups": [{"VpcSecurityGroupId": groups[0], "Status": "active"}],
            "DBSubnetGroup": {"DBSubnetGroupName": "main", "VpcId": vpc, "Subnets": [
                {"SubnetIdentifier": subnets[0], "SubnetStatus": "Active"},
                {"SubnetIdentifier": subnets[1], "SubnetStatus": "Active"}]},
            "PendingModifiedValues": {"MasterUserPassword": SECRET},
            "DBInstanceArn": arn("rds", f"db:{name}"), "TagList": tags(**tagged), **extra,
        }

    functions = [{
        "FunctionName": f"{s}-worker-{env}", "FunctionArn": arn("lambda", f"function:{s}-worker-{env}"),
        "Runtime": "python3.12", "Role": f"arn:aws:iam::{ACCOUNT}:role/{s}-task-role",
        "Handler": "app.handler", "CodeSize": 1024, "Description": "", "Timeout": 30,
        "MemorySize": 256, "LastModified": "2026-01-05T09:00:00.000+0000", "Version": "$LATEST",
        "VpcConfig": {"SubnetIds": subnets[:2], "SecurityGroupIds": [groups[1]], "VpcId": vpc},
        "Environment": {"Variables": {"DB_PASSWORD": SECRET, "STAGE": env}},
        "PackageType": "Zip", "Architectures": ["arm64"],
    } for s in services]

    instances = [{
        "InstanceId": f"i-{h}{i:02d}4d5e6f7a8b9c", "InstanceType": "t3.medium",
        "State": {"Code": 16, "Name": "running"}, "PrivateIpAddress": f"10.0.{i}.{10 + i}",
        "PrivateDnsName": f"ip-10-0-{i}-{10 + i}.ec2.internal",
        "PublicDnsName": "", "VpcId": vpc, "SubnetId": subnets[i % 4],
        "SecurityGroups": [{"GroupName": "web", "GroupId": groups[2]}],
        "IamInstanceProfile": {"Arn": f"arn:aws:iam::{ACCOUNT}:instance-profile/web",
                               "Id": "AIPAEXAMPLE"},
        "BlockDeviceMappings": [{"DeviceName": "/dev/xvda", "Ebs": {
            "VolumeId": f"vol-{h}{i:02d}6d7e8f9a0b1c", "Status": "attached"}}],
        # Every instance of an auto scaling group carries the same Name tag.
        "Tags": tags(Name="web", Environment=long),
    } for i in range(6)]
    instances.append({"InstanceId": f"i-{h}99dead00beef00", "InstanceType": "t3.nano",
                      "State": {"Code": 48, "Name": "terminated"}, "Tags": tags(Name="old-box")})

    log_names = [f"/aws/lambda/{s}-worker-{env}" for s in services] + [f"/ecs/{s}-{env}" for s in services]
    state: dict = {
        "rds describe-db-instances": {"DBInstances": [
            db(f"payments-{env}", {"Environment": long}),
            db(f"orders-{env}", {"env": env}),
            db(f"analytics-{env[0]}1", {"Environment": "PRD" if env == "prod" else "stg"}),
            db(f"aurora-{env}-1", {}, DBClusterIdentifier=f"ledger-{env}"),
        ]},
        "rds describe-db-clusters": {"DBClusters": [{
            "DBClusterIdentifier": f"ledger-{env}", "Status": "available", "Engine": "aurora-postgresql",
            "EngineVersion": "15.4", "Endpoint": f"ledger-{env}.cluster-c9akciq32rgz.{tail}",
            "ReaderEndpoint": f"ledger-{env}.cluster-ro-c9akciq32rgz.{tail}", "Port": 5432,
            "MultiAZ": True, "MasterUsername": "admin", "DBSubnetGroup": "main",
            "DBClusterMembers": [{"DBInstanceIdentifier": f"aurora-{env}-1", "IsClusterWriter": True}],
            "VpcSecurityGroups": [{"VpcSecurityGroupId": groups[0], "Status": "active"}],
            "DBClusterArn": arn("rds", f"cluster:ledger-{env}"), "TagList": tags(Environment=long)}]},
        "ec2 describe-instances": {"Reservations": [
            {"ReservationId": f"r-{i}", "OwnerId": ACCOUNT, "Groups": [], "Instances": [inst]}
            for i, inst in enumerate(instances)]},
        "ec2 describe-volumes": {"Volumes": [{
            "VolumeId": f"vol-{h}{i:02d}6d7e8f9a0b1c", "Size": 100, "VolumeType": "gp3",
            "State": "in-use", "Encrypted": True, "AvailabilityZone": f"{region}a",
            "Attachments": [{"InstanceId": f"i-{h}{i:02d}4d5e6f7a8b9c", "State": "attached"}],
            "Tags": []} for i in range(6)]},
        "ec2 describe-vpcs": {"Vpcs": [
            {"VpcId": vpc, "CidrBlock": "10.0.0.0/16", "IsDefault": False, "State": "available",
             "OwnerId": ACCOUNT, "Tags": tags(Name=f"{env}-vpc", Environment=long)},
            {"VpcId": f"vpc-{h}default00000", "CidrBlock": "172.31.0.0/16", "IsDefault": True,
             "State": "available", "OwnerId": ACCOUNT}]},
        "ec2 describe-subnets": {"Subnets": [{
            "SubnetId": s, "VpcId": vpc, "CidrBlock": f"10.0.{i}.0/24", "State": "available",
            "AvailabilityZone": f"{region}{'ab'[i % 2]}", "DefaultForAz": False,
            "SubnetArn": arn("ec2", f"subnet/{s}"),
            "Tags": tags(Name="private")} for i, s in enumerate(subnets)]},
        "ec2 describe-security-groups": {"SecurityGroups": [{
            "GroupId": g, "GroupName": "default" if i == 5 else f"{name}-{env}",
            "Description": "managed by hand", "VpcId": vpc, "OwnerId": ACCOUNT,
            "IpPermissions": [{"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
                               "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}],
            "IpPermissionsEgress": [], "Tags": []}
            for i, (g, name) in enumerate(zip(groups, ["db", "lambda", "web", "cache", "lb", "x"]))]},
        "ec2 describe-launch-templates": {"LaunchTemplates": [{
            "LaunchTemplateId": f"lt-{h}8e9f0a1b2c3d", "LaunchTemplateName": f"web-{env}",
            "CreatedBy": f"arn:aws:iam::{ACCOUNT}:root", "DefaultVersionNumber": 1,
            "LatestVersionNumber": 4, "Tags": []}]},
        "eks list-clusters": {"clusters": [f"{env}-cluster"]},
        "eks describe-cluster": {"@name": {f"{env}-cluster": {"cluster": {
            "name": f"{env}-cluster", "arn": arn("eks", f"cluster/{env}-cluster"),
            "version": "1.31", "status": "ACTIVE", "roleArn": f"arn:aws:iam::{ACCOUNT}:role/eks-role",
            "endpoint": f"https://{h.upper()}EXAMPLE1234567890ABCDEF.gr7.{region}.eks.amazonaws.com",
            "resourcesVpcConfig": {"subnetIds": subnets, "securityGroupIds": [groups[2]],
                                   "clusterSecurityGroupId": groups[2], "vpcId": vpc},
            "certificateAuthority": {"data": "LS0tLS1CRUdJTg=="},
            "tags": {"Environment": long}}}}},
        "lambda list-functions": {"Functions": functions},
        "elbv2 describe-load-balancers": {"LoadBalancers": [{
            "LoadBalancerArn": arn("elasticloadbalancing", f"loadbalancer/app/{n}/50dc6c495c0c9188"),
            "DNSName": f"{n}-1234567890.{region}.elb.amazonaws.com", "LoadBalancerName": n,
            "CanonicalHostedZoneId": "Z35SXDOTRQ7X7K", "Scheme": "internet-facing", "VpcId": vpc,
            "State": {"Code": "active"}, "Type": "application", "SecurityGroups": [groups[4]],
            "AvailabilityZones": [{"ZoneName": f"{region}a", "SubnetId": subnets[2]}],
            "IpAddressType": "ipv4"} for n in (f"public-{env}", f"internal-{env}")]},
        "elb describe-load-balancers": {"LoadBalancerDescriptions": [{
            "LoadBalancerName": "legacy-portal", "Scheme": "internet-facing", "VPCId": vpc,
            "DNSName": f"legacy-portal-987654321.{region}.elb.amazonaws.com",
            "Subnets": [subnets[2]], "SecurityGroups": [groups[4]],
            "Instances": [{"InstanceId": instances[0]["InstanceId"]}]}]},
        "ecs list-clusters": {"clusterArns": [arn("ecs", f"cluster/{c}") for c in ("main", f"batch-{env}")]},
        "ecs list-services": {"@cluster": {
            "main": {"serviceArns": [arn("ecs", f"service/main/{s}-{env}") for s in services]
                     + [arn("ecs", "service/main/api")]},
            f"batch-{env}": {"serviceArns": [arn("ecs", f"service/batch-{env}/api")]}}},
        "sqs list-queues": {"QueueUrls": [
            f"https://sqs.{region}.amazonaws.com/{ACCOUNT}/{s}-events-{env}" for s in services]},
        "sns list-topics": {"Topics": [{"TopicArn": arn("sns", f"{s}-alerts-{env}")} for s in services]},
        "dynamodb list-tables": {"TableNames": ["sessions", f"carts-{env}", f"locks-{env}"]},
        "secretsmanager list-secrets": {"SecretList": [
            {"ARN": arn("secretsmanager", f"secret:{env}/db-AbCdEf"), "Name": f"{env}/db",
             "Description": f"password={SECRET}", "LastChangedDate": "2026-01-01T00:00:00+00:00",
             "SecretVersionsToStages": {"v1": ["AWSCURRENT"]}, "Tags": []},
            {"ARN": arn("secretsmanager", "secret:stripe-XyZ123"), "Name": "stripe",
             "Tags": tags(Environment=long)}]},
        "ssm describe-parameters": {"Parameters": [
            {"Name": f"/{env}/payments/db_url", "ARN": arn("ssm", f"parameter/{env}/payments/db_url"),
             "Type": "SecureString", "Version": 3, "Tier": "Standard", "DataType": "text",
             "LastModifiedDate": "2026-01-01T00:00:00+00:00"},
            {"Name": "/shared/feature-flags", "Type": "String", "Version": 1, "Tier": "Standard"}]},
        "apigateway get-rest-apis": {"items": [
            {"id": "a1b2c3d4e5", "name": "public-api", "createdDate": "2025-01-01T00:00:00+00:00",
             "endpointConfiguration": {"types": ["REGIONAL"]}, "tags": {"Environment": long}},
            {"id": "f6g7h8i9j0", "name": "public-api", "createdDate": "2025-02-01T00:00:00+00:00",
             "endpointConfiguration": {"types": ["REGIONAL"]}}]},
        "apigatewayv2 get-apis": {"Items": [{
            "ApiId": "k1l2m3n4o5", "Name": f"events-{env}", "ProtocolType": "HTTP",
            "ApiEndpoint": f"https://k1l2m3n4o5.execute-api.{region}.amazonaws.com",
            "RouteSelectionExpression": "$request.method $request.path", "Tags": {}}]},
        "autoscaling describe-auto-scaling-groups": {"AutoScalingGroups": [{
            "AutoScalingGroupName": f"web-{env}", "MinSize": 2, "MaxSize": 10, "DesiredCapacity": 6,
            "AutoScalingGroupARN": arn("autoscaling", f"autoScalingGroup:930d940e:autoScalingGroupName/web-{env}"),
            "LaunchTemplate": {"LaunchTemplateId": f"lt-{h}8e9f0a1b2c3d",
                               "LaunchTemplateName": f"web-{env}", "Version": "$Latest"},
            "VPCZoneIdentifier": ",".join(subnets[:2]), "AvailabilityZones": [f"{region}a"],
            "Tags": [{"ResourceId": f"web-{env}", "ResourceType": "auto-scaling-group",
                      "Key": "Environment", "Value": long, "PropagateAtLaunch": True}]}]},
        "elasticache describe-cache-clusters": {"CacheClusters": [
            {"CacheClusterId": f"sessions-{env}-001", "Engine": "redis", "EngineVersion": "7.1.0",
             "CacheNodeType": "cache.r7g.large", "CacheClusterStatus": "available",
             "NumCacheNodes": 1, "ReplicationGroupId": f"sessions-{env}",
             "SecurityGroups": [{"SecurityGroupId": groups[3], "Status": "active"}],
             "CacheNodes": [{"CacheNodeId": "0001", "CacheNodeStatus": "available", "Endpoint": {
                 "Address": f"sessions-{env}-001.7ab1cd.0001.use1.cache.amazonaws.com", "Port": 6379}}],
             "ARN": arn("elasticache", f"cluster:sessions-{env}-001")},
            {"CacheClusterId": f"pagecache-{env}", "Engine": "memcached", "NumCacheNodes": 2,
             "CacheClusterStatus": "available", "SecurityGroups": [],
             "ConfigurationEndpoint": {
                 "Address": f"pagecache-{env}.7ab1cd.cfg.use1.cache.amazonaws.com", "Port": 11211},
             "ARN": arn("elasticache", f"cluster:pagecache-{env}")}]},
        "elasticache describe-replication-groups": {"ReplicationGroups": [{
            "ReplicationGroupId": f"sessions-{env}", "Description": "sessions", "Status": "available",
            "MemberClusters": [f"sessions-{env}-001"], "ClusterEnabled": False,
            # Cluster mode is off, so there is no ConfigurationEndpoint.
            "NodeGroups": [{"NodeGroupId": "0001", "Status": "available",
                            "PrimaryEndpoint": {"Address": f"sessions-{env}.7ab1cd.ng.0001.use1.cache.amazonaws.com", "Port": 6379},
                            "ReaderEndpoint": {"Address": f"sessions-{env}-ro.7ab1cd.ng.0001.use1.cache.amazonaws.com", "Port": 6379}}],
            "ARN": arn("elasticache", f"replicationgroup:sessions-{env}")}]},
        "logs describe-log-groups": {"logGroups": [{
            "logGroupName": n, "arn": arn("logs", f"log-group:{n}:*"), "storedBytes": 1000,
            "logGroupArn": arn("logs", f"log-group:{n}"), "creationTime": 1735689600000}
            for n in log_names]},
        "cloudwatch describe-alarms": {
            "MetricAlarms": [{
                "AlarmName": f"{s}-{env}-errors", "AlarmArn": arn("cloudwatch", f"alarm:{s}-{env}-errors"),
                "StateValue": "OK", "MetricName": "Errors", "Namespace": "AWS/Lambda",
                "Threshold": 1.0, "ComparisonOperator": "GreaterThanThreshold",
                "ActionsEnabled": True} for s in services],
            "CompositeAlarms": [{"AlarmName": f"site-down-{env}", "StateValue": "OK",
                                 "AlarmArn": arn("cloudwatch", f"alarm:site-down-{env}"),
                                 "AlarmRule": "ALARM(x)", "ActionsEnabled": True}]},
        "events list-event-buses": {"EventBuses": [
            {"Name": "default", "Arn": arn("events", "event-bus/default")},
            {"Name": "domain-events", "Arn": arn("events", "event-bus/domain-events")}]},
        "events list-rules": {"@event-bus-name": {
            "default": {"Rules": [{"Name": f"nightly-{env}", "Arn": arn("events", f"rule/nightly-{env}"),
                                   "State": "ENABLED", "ScheduleExpression": "cron(0 3 * * ? *)",
                                   "EventBusName": "default"}]},
            "domain-events": {"Rules": [{"Name": "order-created", "State": "ENABLED",
                                         "Arn": arn("events", "rule/domain-events/order-created"),
                                         "EventPattern": "{\"source\":[\"orders\"]}",
                                         "EventBusName": "domain-events"}]}}},
        "stepfunctions list-state-machines": {"stateMachines": [{
            "stateMachineArn": arn("states", f"stateMachine:refund-{env}"), "name": f"refund-{env}",
            "type": "STANDARD", "creationDate": "2025-01-01T00:00:00+00:00"}]},
        "kms list-keys": {"Keys": [
            {"KeyId": f"1234abcd-12ab-34cd-56ef-{h}4567890ab"[:36],
             "KeyArn": arn("kms", f"key/1234abcd-12ab-34cd-56ef-{h}4567890ab")},
            {"KeyId": f"0987dcba-09fe-87dc-65ba-{h}4567890ab", "KeyArn": arn("kms", f"key/0987dcba-09fe-87dc-65ba-{h}4567890ab")}]},
        "kms list-aliases": {"Aliases": [
            {"AliasName": f"alias/{env}-data", "AliasArn": arn("kms", f"alias/{env}-data"),
             "TargetKeyId": f"1234abcd-12ab-34cd-56ef-{h}4567890ab"[:36]},
            {"AliasName": "alias/aws/ebs", "AliasArn": arn("kms", "alias/aws/ebs"),
             "TargetKeyId": f"0987dcba-09fe-87dc-65ba-{h}4567890ab"},
            {"AliasName": "alias/aws/unused", "AliasArn": arn("kms", "alias/aws/unused")}]},
        "acm list-certificates": {"CertificateSummaryList": [
            {"CertificateArn": arn("acm", f"certificate/12345678-1234-1234-1234-{h}456789012"),
             "DomainName": "www.acme.io", "Status": "ISSUED", "Type": "AMAZON_ISSUED",
             "KeyAlgorithm": "RSA_2048", "InUse": True},
            {"CertificateArn": arn("acm", f"certificate/87654321-4321-4321-4321-{h}456789012"),
             "DomainName": "*.acme.io", "Status": "ISSUED", "Type": "AMAZON_ISSUED",
             "KeyAlgorithm": "EC_prime256v1", "InUse": True}]},
        "cognito-idp list-user-pools": {"UserPools": [{
            "Id": f"{region}_Ab1Cd2Ef3", "Name": f"customers-{env}", "LambdaConfig": {},
            "CreationDate": 1681502497.741, "LastModifiedDate": 1681502497.741}]},
        "kinesis list-streams": {"StreamNames": [f"clicks-{env}"], "HasMoreStreams": False,
                                 "StreamSummaries": [{
                                     "StreamName": f"clicks-{env}", "StreamStatus": "ACTIVE",
                                     "StreamARN": arn("kinesis", f"stream/clicks-{env}")}]},
        "opensearch list-domain-names": {"DomainNames": [
            {"DomainName": n, "EngineType": "OpenSearch"} for n in
            [f"search-{env}"] + [f"logs-{i}" for i in range(6)]]},
        "opensearch describe-domains": {n: {
            "DomainId": f"{ACCOUNT}/{n}", "DomainName": n, "ARN": arn("es", f"domain/{n}"),
            "Endpoints": {"vpc": f"vpc-{n}-ibhl2f.{region}.es.amazonaws.com"},
            "EngineVersion": "OpenSearch_2.11", "ClusterConfig": {"InstanceCount": 3},
            "AccessPolicies": "{\"Statement\": []}",
            "VPCOptions": {"VPCId": vpc, "SubnetIds": [subnets[0]], "SecurityGroupIds": [groups[3]]}}
            for n in [f"search-{env}"] + [f"logs-{i}" for i in range(6)]},
        "redshift describe-clusters": {"Clusters": [{
            "ClusterIdentifier": f"warehouse-{env}", "NodeType": "ra3.xlplus", "ClusterStatus": "available",
            "MasterUsername": "awsuser", "DBName": "dev", "NumberOfNodes": 3, "Encrypted": True,
            "Endpoint": {"Address": f"warehouse-{env}.cg034hpkmmjt.{region}.redshift.amazonaws.com", "Port": 5439},
            "VpcSecurityGroups": [{"VpcSecurityGroupId": groups[0], "Status": "active"}],
            "VpcId": vpc, "PendingModifiedValues": {"MasterUserPassword": SECRET},
            "Tags": tags(Environment=long)}]},
        "wafv2 list-web-acls": {
            "REGIONAL": [{"Name": f"regional-{i}", "Id": f"a1b2c3d4-5678-90ab-cdef-{h}00000000{i}",
                          "Description": "", "LockToken": "x",
                          "ARN": arn("wafv2", f"regional/webacl/regional-{i}/a1b2")} for i in range(5)],
            "CLOUDFRONT": [{"Name": "edge", "Id": "a1b2c3d4-5678-90ab-cdef-EXAMPLE11111",
                            "Description": "", "LockToken": "x",
                            "ARN": f"arn:aws:wafv2:us-east-1:{ACCOUNT}:global/webacl/edge/a1b2"}]
            if region == "us-east-1" else []},
    }
    # Everything whose own listing carries no tags.
    tagged = {
        arn("sqs", f"payments-events-{env}"): {"Environment": long},
        arn("dynamodb", "table/sessions"): {"Environment": long},
        arn("lambda", f"function:search-worker-{env}"): {"Environment": long, "Owner": "search"},
        arn("elasticloadbalancing", "loadbalancer/legacy-portal"): {"environment": long},
        arn("ecs", "service/main/api"): {"Environment": long},
        arn("cognito-idp", f"userpool/{region}_Ab1Cd2Ef3"): {"Stage": env},
        arn("logs", f"log-group:/ecs/payments-{env}"): {"Environment": long},
    }
    if region == "us-east-1":
        tagged |= {"arn:aws:s3:::acme-uploads": {"Environment": "production"},
                   f"arn:aws:cloudfront::{ACCOUNT}:distribution/E2QWRUHEXAMPLE": {"Environment": "production"},
                   "arn:aws:route53:::hostedzone/Z1PA6795UKMFR9": {"Environment": "production"}}
    else:
        tagged |= {"arn:aws:s3:::acme-invoices": {"Environment": "production"}}
    state["resourcegroupstaggingapi get-resources"] = {"ResourceTagMappingList": [
        {"ResourceARN": a, "Tags": tags(**t)} for a, t in tagged.items()]}
    return state


def _aws_global() -> dict:
    roles = [{"Path": "/", "RoleName": f"{s}-task-role", "RoleId": f"AROA{i}EXAMPLE",
              "Arn": f"arn:aws:iam::{ACCOUNT}:role/{s}-task-role", "CreateDate": "2025-01-01T00:00:00+00:00",
              "AssumeRolePolicyDocument": {}, "MaxSessionDuration": 3600}
             for i, s in enumerate(["payments", "orders", "users", "search", "billing"])]
    roles += [
        {"Path": "/", "RoleName": "web-role", "RoleId": "AROAWEB",
         "Arn": f"arn:aws:iam::{ACCOUNT}:role/web-role", "CreateDate": "2025-01-01T00:00:00+00:00"},
        {"Path": "/", "RoleName": "eks-role", "RoleId": "AROAEKS",
         "Arn": f"arn:aws:iam::{ACCOUNT}:role/eks-role", "CreateDate": "2025-01-01T00:00:00+00:00"},
        {"Path": "/aws-service-role/rds.amazonaws.com/", "RoleName": "AWSServiceRoleForRDS",
         "RoleId": "AROARDS", "CreateDate": "2025-01-01T00:00:00+00:00",
         "Arn": f"arn:aws:iam::{ACCOUNT}:role/aws-service-role/rds.amazonaws.com/AWSServiceRoleForRDS"}]
    web_profile = {"Path": "/", "InstanceProfileName": "web", "InstanceProfileId": "AIPAEXAMPLE",
                   "Arn": f"arn:aws:iam::{ACCOUNT}:instance-profile/web", "Roles": [{"RoleName": "web-role"}]}
    return {
        "iam list-roles": {"Roles": roles},
        "iam get-account-authorization-details": {"RoleDetailList": [
            {"RoleName": r["RoleName"], "Arn": r["Arn"],
             "InstanceProfileList": [web_profile] if r["RoleName"] == "web-role" else [],
             "RolePolicyList": [{"PolicyName": "inline", "PolicyDocument": {"note": SECRET}}],
             "Tags": tags(Environment="production") if r["RoleName"] == "payments-task-role" else []}
            for r in roles]},
        "s3api list-buckets": {"Buckets": [
            {"Name": n, "CreationDate": "2024-01-01T00:00:00+00:00", "BucketRegion": r} for n, r in (
                ("acme-uploads", "us-east-1"), ("acme-invoices", "eu-west-1"),
                ("acme-prod-backups", "us-east-1"), ("acme-staging-assets", "eu-west-1"),
                ("data", "us-east-1"), ("product-images-latest", "us-east-1"))],
            "Owner": {"ID": "owner"}},
        "route53 list-hosted-zones": {"HostedZones": [
            {"Id": "/hostedzone/Z1PA6795UKMFR9", "Name": "acme.io.", "CallerReference": "a",
             "Config": {"PrivateZone": False}, "ResourceRecordSetCount": 6},
            {"Id": "/hostedzone/Z2PRIVATE00001", "Name": "acme.io.", "CallerReference": "b",
             "Config": {"PrivateZone": True}, "ResourceRecordSetCount": 2}]},
        "route53 list-resource-record-sets": {"@hosted-zone-id": {
            "Z1PA6795UKMFR9": {"ResourceRecordSets": [
                {"Name": "acme.io.", "Type": "NS", "TTL": 172800, "ResourceRecords": [{"Value": "ns-1.awsdns-00.com."}]},
                {"Name": "acme.io.", "Type": "TXT", "TTL": 300, "ResourceRecords": [{"Value": f"\"token={SECRET}\""}]},
                {"Name": "www.acme.io.", "Type": "A", "AliasTarget": {
                    "HostedZoneId": "Z35SXDOTRQ7X7K", "EvaluateTargetHealth": False,
                    "DNSName": "dualstack.public-prod-1234567890.us-east-1.elb.amazonaws.com."}},
                {"Name": "\\052.apps.acme.io.", "Type": "CNAME", "TTL": 300, "ResourceRecords": [
                    {"Value": "internal-prod-1234567890.us-east-1.elb.amazonaws.com"}]}]},
            "Z2PRIVATE00001": {"ResourceRecordSets": [
                {"Name": "ledger-db.acme.io.", "Type": "CNAME", "TTL": 60, "ResourceRecords": [
                    {"Value": "ledger-prod.cluster-c9akciq32rgz.us-east-1.rds.amazonaws.com"}]}]}}},
        "cloudfront list-distributions": {"DistributionList": {
            "Marker": "", "MaxItems": 100, "IsTruncated": False, "Quantity": 1, "Items": [{
                "Id": "E2QWRUHEXAMPLE", "DomainName": "d111111abcdef8.cloudfront.net",
                "ARN": f"arn:aws:cloudfront::{ACCOUNT}:distribution/E2QWRUHEXAMPLE",
                "Status": "Deployed", "Enabled": True, "PriceClass": "PriceClass_All",
                "Aliases": {"Quantity": 1, "Items": ["cdn.acme.io"]},
                "Origins": {"Quantity": 1, "Items": [{
                    "Id": "s3", "DomainName": "acme-uploads.s3.us-east-1.amazonaws.com",
                    "CustomHeaders": {"Quantity": 1, "Items": [
                        {"HeaderName": "X-Origin-Verify", "HeaderValue": SECRET}]}}]}}]}},
    }


def _gcp() -> dict:
    base = f"https://www.googleapis.com/compute/v1/projects/{PROJECT}"
    zone = f"{base}/zones/us-central1-a"
    return {
        "compute instances list": [{
            "name": n, "zone": zone, "status": "RUNNING", "id": str(100 + i),
            "machineType": f"{zone}/machineTypes/e2-medium", "labels": labels,
            "metadata": {"items": [{"key": "startup-script", "value": f"export PASSWORD={SECRET}"}]},
            "networkInterfaces": [{"networkIP": f"10.128.0.{i + 2}", "accessConfigs": [
                {"name": "External NAT", "natIP": f"34.72.10.{i + 2}", "type": "ONE_TO_ONE_NAT"}]}],
        } for i, (n, labels) in enumerate([("api-1", {"env": "prod"}), ("worker-prod", {"tier": "backend"})])],
        "compute disks list": [{"name": "api-1", "zone": zone, "sizeGb": "100", "status": "READY",
                                "type": f"{zone}/diskTypes/pd-ssd", "users": [f"{zone}/instances/api-1"]}],
        "storage buckets list": [
            {"name": "acme-exports", "location": "US", "default_storage_class": "STANDARD",
             "creation_time": "2024-01-01T00:00:00+0000", "storage_url": "gs://acme-exports/",
             "versioning_enabled": True, "labels": {"env": "production"}},
            {"name": "acme-prod-media", "location": "US-CENTRAL1", "default_storage_class": "NEARLINE",
             "creation_time": "2024-01-01T00:00:00+0000", "storage_url": "gs://acme-prod-media/"}],
        "sql instances list": [{
            "name": "crm", "databaseVersion": "POSTGRES_15", "state": "RUNNABLE", "region": "us-central1",
            "settings": {"tier": "db-custom-2-7680", "userLabels": {"environment": "production"}},
            "ipAddresses": [{"ipAddress": "10.20.0.3", "type": "PRIVATE"},
                            {"ipAddress": "34.71.10.5", "type": "PRIMARY"}],
            "connectionName": f"{PROJECT}:us-central1:crm", "gceZone": "us-central1-a"}],
        "container clusters list": [{
            "name": "gke-prod", "location": "us-central1", "endpoint": "35.202.1.7", "status": "RUNNING",
            "currentMasterVersion": "1.30.5-gke.100", "currentNodeCount": 3,
            "masterAuth": {"clientKey": SECRET}, "resourceLabels": {},
            "nodePools": [{"name": "default-pool", "initialNodeCount": 3, "status": "RUNNING",
                           "config": {"machineType": "e2-standard-4"}}]}],
        "functions list": [
            {"name": f"projects/{PROJECT}/locations/us-central1/functions/resize", "status": "ACTIVE",
             "runtime": "nodejs20", "environmentVariables": {"API_KEY": SECRET},
             "httpsTrigger": {"url": f"https://us-central1-{PROJECT}.cloudfunctions.net/resize"}},
            {"name": f"projects/{PROJECT}/locations/europe-west1/functions/resize", "state": "ACTIVE",
             "environment": "GEN_2", "buildConfig": {"runtime": "nodejs20"},
             "serviceConfig": {"uri": "https://resize-abc123-ew.a.run.app",
                               "environmentVariables": {"API_KEY": SECRET}}}],
        "run services list": [{
            "apiVersion": "serving.knative.dev/v1", "kind": "Service",
            "metadata": {"name": "checkout", "namespace": "123456789012",
                         "labels": {"cloud.googleapis.com/location": r, "env": "prod"}},
            "spec": {"template": {"spec": {"containers": [
                {"image": "gcr.io/acme/checkout", "env": [{"name": "SECRET", "value": SECRET}]}]}}},
            "status": {"url": f"https://checkout-abc123-{s}.a.run.app",
                       "address": {"url": f"https://checkout-abc123-{s}.a.run.app"}}}
            for r, s in (("us-central1", "uc"), ("europe-west1", "ew"))],
        "pubsub topics list": [{"name": f"projects/{PROJECT}/topics/orders", "labels": {"env": "prod"}}],
        "pubsub subscriptions list": [{
            "name": f"projects/{PROJECT}/subscriptions/orders-billing", "ackDeadlineSeconds": 10,
            "topic": f"projects/{PROJECT}/topics/orders",
            "pushConfig": {"pushEndpoint": f"https://hooks.acme.io/x?token={SECRET}"}}],
        "bq ls": [{"kind": "bigquery#dataset", "id": f"{PROJECT}:ds_{i}", "location": "US",
                   "datasetReference": {"datasetId": f"ds_{i}", "projectId": PROJECT}}
                  for i in range(60)],
        "iam service-accounts list": [{
            "name": f"projects/{PROJECT}/serviceAccounts/deployer@{PROJECT}.iam.gserviceaccount.com",
            "email": f"deployer@{PROJECT}.iam.gserviceaccount.com", "displayName": "Deployer",
            "uniqueId": "1090"}],
        "compute networks list": [{"name": "main", "selfLink": f"{base}/global/networks/main",
                                   "autoCreateSubnetworks": False}],
        "compute networks subnets list": [{
            "name": "main", "region": f"{base}/regions/{r}", "ipCidrRange": "10.128.0.0/20",
            "network": f"{base}/global/networks/main"} for r in ("us-central1", "europe-west1")],
        "compute firewall-rules list": [{
            "name": "allow-ssh", "network": f"{base}/global/networks/main", "direction": "INGRESS",
            "priority": 1000, "sourceRanges": ["0.0.0.0/0"]}],
        "dns managed-zones list": [{"name": "acme-zone", "dnsName": "acme.dev.", "visibility": "public"}],
        "secrets list": [{"name": "projects/123456789012/secrets/db-password",
                          "createTime": "2025-01-01T00:00:00Z", "labels": {"env": "prod"}}],
        "redis instances list": [{
            "name": f"projects/{PROJECT}/locations/europe-west1/instances/cache", "host": "10.30.0.4",
            "port": 6379, "tier": "STANDARD_HA", "memorySizeGb": 5, "locationId": "europe-west1-b",
            "labels": {"env": "prod"}, "state": "READY"}],
    }


def _azure() -> dict:
    root = f"/subscriptions/{SUBSCRIPTION}/resourceGroups"

    def item(name: str, provider: str, group: str = "core-rg", **extra) -> dict:
        return {"id": f"{root}/{group}/providers/{provider}/{name}", "name": name,
                "location": "eastus", "resourceGroup": group, "type": provider, "tags": None, **extra}

    return {
        "name": "Acme Production",
        "group list": [{"id": f"{root}/{g}", "name": g, "location": "eastus", "tags": t,
                        "properties": {"provisioningState": "Succeeded"}}
                       for g, t in (("core-rg", {"Environment": "Production"}), ("dev-rg", {}))],
        "vm list": [item("jump", "Microsoft.Compute/virtualMachines", tags={"ENV": "prd"},
                         hardwareProfile={"vmSize": "Standard_D2s_v5"},
                         osProfile={"adminUsername": "azureuser", "customData": SECRET},
                         storageProfile={"osDisk": None})],
        "disk list": [item("os-disk", "Microsoft.Compute/disks", group=g, diskSizeGB=128,
                           sku={"name": "Premium_LRS"}) for g in ("core-rg", "dev-rg")],
        "storage account list": [item(
            "stacmeprodfiles", "Microsoft.Storage/storageAccounts", kind="StorageV2",
            sku={"name": "Standard_LRS"}, primaryEndpoints={
                "blob": "https://stacmeprodfiles.blob.core.windows.net/",
                "file": "https://stacmeprodfiles.file.core.windows.net/",
                "queue": "https://stacmeprodfiles.queue.core.windows.net/",
                "table": "https://stacmeprodfiles.table.core.windows.net/"})],
        "sql server list": [item("sql-acme", "Microsoft.Sql/servers", version="12.0",
                                 fullyQualifiedDomainName="sql-acme.database.windows.net",
                                 administratorLogin="sa", administratorLoginPassword=None,
                                 tags={"environment": "production"})],
        "sql db list": {"sql-acme": [
            item("sql-acme/databases/master", "Microsoft.Sql/servers") | {"name": "master"},
            item("sql-acme/databases/invoices", "Microsoft.Sql/servers") | {
                "name": "invoices", "status": "Online", "sku": {"name": "GP_Gen5"}}]},
        "cosmosdb list": [item("cosmos-acme", "Microsoft.DocumentDB/databaseAccounts", kind="MongoDB",
                               documentEndpoint="https://cosmos-acme.documents.azure.com:443/",
                               tags={"environment": "production"})],
        "aks list": [item("aks-prod", "Microsoft.ContainerService/managedClusters",
                          kubernetesVersion="1.30.5", fqdn="aks-prod-dns-1a2b.hcp.eastus.azmk8s.io",
                          agentPoolProfiles=[{"name": "system"}])],
        "functionapp list": [item("fn-mailer", "Microsoft.Web/sites", kind="functionapp,linux",
                                  state="Running", defaultHostName="fn-mailer.azurewebsites.net",
                                  siteConfig={"appSettings": [{"name": "KEY", "value": SECRET}]})],
        "servicebus namespace list": [item(
            "sb-acme", "Microsoft.ServiceBus/namespaces", sku={"name": "Standard"},
            serviceBusEndpoint="https://sb-acme.servicebus.windows.net:443/", tags={"env": "prod"})],
        "eventhubs namespace list": [item(
            "eh-acme", "Microsoft.EventHub/namespaces", sku={"name": "Standard"},
            serviceBusEndpoint="https://eh-acme.servicebus.windows.net:443/")],
        "webapp list": [item("app-portal", "Microsoft.Web/sites", kind="app,linux", state="Running",
                             defaultHostName="app-portal.azurewebsites.net",
                             hostNames=["app-portal.azurewebsites.net", "portal.acme.io"])],
        "containerapp list": [
            item("ca-public", "Microsoft.App/containerApps", properties={"configuration": {
                "ingress": {"fqdn": "ca-public.niceriver-1a2b.eastus.azurecontainerapps.io"},
                "secrets": [{"name": "db", "value": SECRET}]}}),
            item("ca-worker", "Microsoft.App/containerApps", properties={"configuration": {
                "ingress": None}})],
        "network vnet list": [item("vnet", "Microsoft.Network/virtualNetworks", group=g,
                                   addressSpace={"addressPrefixes": ["10.0.0.0/16"]})
                              for g in ("core-rg", "dev-rg")],
        "network nsg list": [item("default-nsg", "Microsoft.Network/networkSecurityGroups")],
        "network private-dns zone list": [item("corp.acme.io", "Microsoft.Network/privateDnsZones")
                                          | {"location": "global"}],
        # `az keyvault list` returns bare resources: no properties, so no vaultUri.
        "keyvault list": [item("kv-acme", "Microsoft.KeyVault/vaults", tags={"env": "production"})],
    }


def _cluster(env: str) -> dict:
    def obj(kind: str, name: str, ns: str | None = "payments", spec=None, labels=None,
            annotations=None, owner=None, **extra) -> dict:
        meta = {"name": name, "creationTimestamp": "2026-01-01T00:00:00Z", "uid": f"{kind}-{name}"}
        if ns:
            meta["namespace"] = ns
        if labels:
            meta["labels"] = labels
        if annotations:
            meta["annotations"] = annotations
        if owner:
            meta["ownerReferences"] = [{"kind": owner[0], "name": owner[1], "controller": True}]
        return {"apiVersion": "v1", "kind": kind, "metadata": meta,
                **({"spec": spec} if spec is not None else {}), **extra}

    pod = {"containers": [{"name": "api", "image": "ghcr.io/acme/api:v2", "env": [
        {"name": "DB_PASSWORD", "value": SECRET}]}]}
    applied = {"kubectl.kubernetes.io/last-applied-configuration":
               json.dumps({"kind": "Secret", "stringData": {"password": SECRET}})}
    return {
        "Deployment": [
            obj("Deployment", "api", labels={"app": "api", "tier": "backend"},
                spec={"replicas": 3, "selector": {"matchLabels": {"app": "api"}},
                      "template": {"spec": pod}}, annotations=applied),
            obj("Deployment", "grafana", ns="monitoring", spec={"replicas": 1, "template": {"spec": pod}},
                labels={"app.kubernetes.io/managed-by": "Helm"},
                annotations={"meta.helm.sh/release-name": "grafana"}),
            obj("Deployment", "coredns", ns="kube-system", spec={"replicas": 2})],
        "StatefulSet": [obj("StatefulSet", "kafka", spec={"replicas": 3, "serviceName": "kafka"})],
        "DaemonSet": [obj("DaemonSet", "node-agent", spec={})],
        "ReplicaSet": [obj("ReplicaSet", "api-6d4b75cb6d", spec={"replicas": 3},
                           owner=("Deployment", "api"))],
        "Pod": [obj("Pod", f"api-6d4b75cb6d-{s}", spec=pod, owner=("ReplicaSet", "api-6d4b75cb6d"))
                for s in ("hwtsj", "x2x9k")],
        "Service": [
            obj("Service", "api", spec={"type": "LoadBalancer", "clusterIP": "10.100.3.4",
                                        "selector": {"app": "api"}},
                status={"loadBalancer": {"ingress": [
                    {"hostname": f"a1b2c3-{env}.us-east-1.elb.amazonaws.com"}]}}),
            obj("Service", "kubernetes", ns="default", spec={"type": "ClusterIP", "clusterIP": "10.100.0.1"})],
        "ConfigMap": [obj("ConfigMap", "api-config", data={"DB_URL": f"postgres://u:{SECRET}@db/x"}),
                      obj("ConfigMap", "kube-root-ca.crt", data={"ca.crt": "x"})],
        "Secret": [obj("Secret", "api-secrets", type="Opaque", annotations=applied,
                       data={"password": "aHVudGVyMi1QTEFOVEVELXMzY3IzdA=="})],
        "Ingress": [obj("Ingress", "api", spec={"rules": [{"host": f"api.{env}.acme.io"}]})],
        "Job": [obj("Job", "migrate", spec={"template": {"spec": pod}})],
        "CronJob": [obj("CronJob", "backup", spec={"schedule": "0 3 * * *"})],
        "ServiceAccount": [obj("ServiceAccount", "default"), obj("ServiceAccount", "api")],
        "Role": [obj("Role", "reader")], "RoleBinding": [obj("RoleBinding", "reader")],
        "ClusterRole": [obj("ClusterRole", "system:node", ns=None), obj("ClusterRole", "auditor", ns=None)],
        "ClusterRoleBinding": [obj("ClusterRoleBinding", "auditor", ns=None)],
        "PersistentVolume": [obj("PersistentVolume", "pvc-0a1b2c3d", ns=None, spec={"storageClassName": "gp3"})],
        "PersistentVolumeClaim": [obj("PersistentVolumeClaim", "data-kafka-0", spec={"storageClassName": "gp3"})],
        "StorageClass": [obj("StorageClass", "gp3", ns=None)],
        "HorizontalPodAutoscaler": [obj("HorizontalPodAutoscaler", "api", spec={})],
        "NetworkPolicy": [obj("NetworkPolicy", "deny-all", spec={})],
    }


def company() -> dict:
    """The whole estate: two AWS regions, a second account, GCP, Azure, two clusters."""
    return {
        "aws": {
            "default_region": "us-east-1",
            "profiles": {"default": ACCOUNT, "other": OTHER_ACCOUNT},
            "accounts": {
                ACCOUNT: {"global": _aws_global(), "us-east-1": _aws_region("us-east-1", "prod"),
                          "eu-west-1": _aws_region("eu-west-1", "staging")},
                OTHER_ACCOUNT: {"us-east-1": {"rds describe-db-instances": {"DBInstances": [{
                    "DBInstanceIdentifier": "payments-prod", "Engine": "mysql",
                    "DBInstanceArn": f"arn:aws:rds:us-east-1:{OTHER_ACCOUNT}:db:payments-prod",
                    "Endpoint": {"Address": "payments-prod.zzz999.us-east-1.rds.amazonaws.com", "Port": 3306},
                    "TagList": []}]}}, "global": {}}},
        },
        "gcloud": {"project": PROJECT, "projects": {PROJECT: _gcp()}},
        "az": {"default": SUBSCRIPTION, "subscriptions": {SUBSCRIPTION: _azure()}},
        "kubectl": {"current": "prod-east", "contexts": {
            "prod-east": _cluster("prod"), "dev-west": _cluster("dev")}},
        "fail": {},
    }


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
