"""engram drift: what runs in the cloud without code behind it, and the reverse.

Both sides are compared by kind and real-world name: an `aws_db_instance` whose
identifier is "payments-prod" and an `aws:rds:DBInstance` called "payments-prod".
The Terraform label ("main") only counts when the block sets no name.

  untracked          in the cloud, and nothing in the indexed code declares it
  possibly managed   the declared name has an unresolved variable that would fit, or
                     the resource says a tool manages it (tags, Helm)
  stale              declared under a known name, but not in the cloud

Only kinds that `engram import-cloud` or `import-cluster` listed successfully are
compared. An import that never ran, or failed, says nothing about what exists.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from engram.cloud.common import scanned_kinds
from engram.cloud.kubectl_import import KINDS as K8S_KINDS
from engram.safety.blast_radius import infer_environment_from_path, tier_for_environment

# Discovered kind -> the Terraform types that create it. CloudFormation resources are
# stored under the same tf: kinds.
_TERRAFORM: dict[str, str] = {
    "aws:rds:DBInstance": "aws_db_instance aws_rds_cluster_instance aws_docdb_cluster_instance "
                          "aws_neptune_cluster_instance",
    "aws:rds:DBCluster": "aws_rds_cluster aws_docdb_cluster aws_neptune_cluster",
    "aws:ec2:Instance": "aws_instance aws_spot_instance_request",
    "aws:ec2:Volume": "aws_ebs_volume",
    "aws:ec2:VPC": "aws_vpc",
    "aws:ec2:Subnet": "aws_subnet",
    "aws:ec2:SecurityGroup": "aws_security_group",
    "aws:ec2:LaunchTemplate": "aws_launch_template",
    "aws:s3:Bucket": "aws_s3_bucket",
    "aws:eks:Cluster": "aws_eks_cluster",
    "aws:lambda:Function": "aws_lambda_function",
    "aws:elbv2:LoadBalancer": "aws_lb aws_alb",
    "aws:elb:LoadBalancer": "aws_elb",
    "aws:ecs:Cluster": "aws_ecs_cluster",
    "aws:ecs:Service": "aws_ecs_service",
    "aws:sqs:Queue": "aws_sqs_queue",
    "aws:sns:Topic": "aws_sns_topic",
    "aws:dynamodb:Table": "aws_dynamodb_table aws_dynamodb_global_table",
    "aws:iam:Role": "aws_iam_role",
    "aws:secretsmanager:Secret": "aws_secretsmanager_secret",
    "aws:ssm:Parameter": "aws_ssm_parameter",
    "aws:route53:HostedZone": "aws_route53_zone",
    "aws:route53:RecordSet:A": "aws_route53_record",
    "aws:route53:RecordSet:AAAA": "aws_route53_record",
    "aws:route53:RecordSet:CNAME": "aws_route53_record",
    "aws:cloudfront:Distribution": "aws_cloudfront_distribution",
    "aws:apigateway:RestApi": "aws_api_gateway_rest_api",
    "aws:apigatewayv2:Api": "aws_apigatewayv2_api",
    "aws:autoscaling:Group": "aws_autoscaling_group",
    "aws:elasticache:CacheCluster": "aws_elasticache_cluster",
    "aws:elasticache:ReplicationGroup": "aws_elasticache_replication_group",
    "aws:logs:LogGroup": "aws_cloudwatch_log_group",
    "aws:cloudwatch:Alarm": "aws_cloudwatch_metric_alarm aws_cloudwatch_composite_alarm",
    "aws:events:Rule": "aws_cloudwatch_event_rule",
    "aws:states:StateMachine": "aws_sfn_state_machine",
    "aws:kms:Key": "aws_kms_key aws_kms_alias aws_kms_external_key",
    "aws:acm:Certificate": "aws_acm_certificate",
    "aws:cognito:UserPool": "aws_cognito_user_pool",
    "aws:kinesis:Stream": "aws_kinesis_stream",
    "aws:opensearch:Domain": "aws_opensearch_domain aws_elasticsearch_domain",
    "aws:redshift:Cluster": "aws_redshift_cluster",
    "aws:wafv2:WebACL": "aws_wafv2_web_acl",
    "gcp:compute:Instance": "google_compute_instance",
    "gcp:compute:Disk": "google_compute_disk google_compute_region_disk",
    "gcp:compute:Network": "google_compute_network",
    "gcp:compute:Subnetwork": "google_compute_subnetwork",
    "gcp:compute:Firewall": "google_compute_firewall",
    "gcp:storage:Bucket": "google_storage_bucket",
    "gcp:sqladmin:Instance": "google_sql_database_instance",
    "gcp:container:Cluster": "google_container_cluster",
    "gcp:container:NodePool": "google_container_node_pool",
    "gcp:cloudfunctions:Function": "google_cloudfunctions_function google_cloudfunctions2_function",
    "gcp:run:Service": "google_cloud_run_service google_cloud_run_v2_service",
    "gcp:pubsub:Topic": "google_pubsub_topic",
    "gcp:pubsub:Subscription": "google_pubsub_subscription",
    "gcp:bigquery:Dataset": "google_bigquery_dataset",
    "gcp:iam:ServiceAccount": "google_service_account",
    "gcp:dns:ManagedZone": "google_dns_managed_zone",
    "gcp:secretmanager:Secret": "google_secret_manager_secret",
    "gcp:redis:Instance": "google_redis_instance",
    "azure:resources:ResourceGroup": "azurerm_resource_group",
    "azure:compute:VirtualMachine": "azurerm_virtual_machine azurerm_linux_virtual_machine "
                                    "azurerm_windows_virtual_machine",
    "azure:compute:Disk": "azurerm_managed_disk",
    "azure:storage:Account": "azurerm_storage_account",
    "azure:sql:Server": "azurerm_mssql_server azurerm_sql_server",
    "azure:sql:Database": "azurerm_mssql_database azurerm_sql_database",
    "azure:cosmosdb:DatabaseAccount": "azurerm_cosmosdb_account",
    "azure:containerservice:ManagedCluster": "azurerm_kubernetes_cluster",
    "azure:web:FunctionApp": "azurerm_function_app azurerm_linux_function_app "
                             "azurerm_windows_function_app",
    "azure:web:Site": "azurerm_app_service azurerm_linux_web_app azurerm_windows_web_app",
    "azure:app:ContainerApp": "azurerm_container_app",
    "azure:servicebus:Namespace": "azurerm_servicebus_namespace",
    "azure:eventhub:Namespace": "azurerm_eventhub_namespace",
    "azure:network:VirtualNetwork": "azurerm_virtual_network",
    "azure:network:NetworkSecurityGroup": "azurerm_network_security_group",
    "azure:network:PrivateDnsZone": "azurerm_private_dns_zone",
    "azure:keyvault:Vault": "azurerm_key_vault",
}
_CLOUD_KINDS: dict[str, set[str]] = defaultdict(set)
for _kind, _types in _TERRAFORM.items():
    for _type in _types.split():
        _CLOUD_KINDS[f"tf:{_type}"].add(_kind)
for _kind in K8S_KINDS:
    _CLOUD_KINDS[f"k8s:{_kind}"].add(f"k8s:{_kind}")
    _snake = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", _kind).lower()
    for _type in (_snake, f"{_snake}_v1", f"{_snake}_v2"):
        _CLOUD_KINDS[f"tf:kubernetes_{_type}"].add(f"k8s:{_kind}")

_HOLE_RE = re.compile(r"\$\{[^}]*\}|\{\{.*?\}\}|\$\([^)]*\)")
_MIN_FIXED_CHARS = 3                   # "${var.name}" would fit anything


@dataclass
class DriftReport:
    untracked_cloud: list[dict[str, Any]] = field(default_factory=list)
    possibly_managed: list[dict[str, Any]] = field(default_factory=list)
    stale_iac: list[dict[str, Any]] = field(default_factory=list)
    compared_scopes: list[str] = field(default_factory=list)
    unverifiable_iac: int = 0          # declared, but its real name could not be read
    has_cloud_data: bool = True

    @property
    def has_drift(self) -> bool:
        return bool(self.untracked_cloud or self.stale_iac)

    @property
    def exit_code(self) -> int:
        """0: code and cloud agree. 1: drift. 2: nothing to compare with yet."""
        return 2 if not self.has_cloud_data else int(self.has_drift)

    @property
    def untracked_prod_count(self) -> int:
        return sum(1 for r in self.untracked_cloud if _is_prod(r))

    def as_dict(self) -> dict[str, Any]:
        return {
            "has_cloud_data": self.has_cloud_data,
            "compared_scopes": self.compared_scopes,
            "untracked_cloud": self.untracked_cloud,
            "possibly_managed": self.possibly_managed,
            "stale_iac": self.stale_iac,
            "unverifiable_iac": self.unverifiable_iac,
            "untracked_prod_count": self.untracked_prod_count,
        }


@dataclass
class _Declared:
    """A resource in the indexed code."""
    row: sqlite3.Row
    kinds: set[str]                    # discovered kinds it could turn up as; empty for a module
    name: str                          # may contain ${...}; "" if the code sets none
    found: bool = False

    @property
    def pattern(self) -> re.Pattern[str] | None:
        if not _HOLE_RE.search(self.name):
            return None
        fixed = _HOLE_RE.split(self.name)
        if len(re.sub(r"[^A-Za-z0-9]", "", "".join(fixed))) < _MIN_FIXED_CHARS:
            return None
        return re.compile(".*".join(re.escape(part) for part in fixed), re.IGNORECASE)


# ---------------------------------------------------------------------------
# Comparing.
# ---------------------------------------------------------------------------

def detect_drift(conn: sqlite3.Connection) -> DriftReport:
    report = DriftReport()
    rows = [(row, _properties(row)) for row in conn.execute(
        "SELECT uid, file_path, kind, name, namespace, environment, risk_tier, properties "
        "FROM resource ORDER BY kind, name, file_path")]
    live = [(row, props) for row, props in rows if props.get("discovered_from")]
    declared = [d for row, props in rows if not props.get("discovered_from")
                and (d := _declaration(row, props))]

    scans = {(row["path"], kind) for row in conn.execute("SELECT path, content_hash FROM file")
             for kind in scanned_kinds(row["content_hash"])}
    # Rows from before scans were recorded still prove that their kind was listed.
    scans |= {(row["file_path"], row["kind"]) for row, _ in live}
    report.has_cloud_data = bool(scans)
    if not scans:
        return report
    report.compared_scopes = sorted({path.rpartition("/")[0].removesuffix("/*") for path, _ in scans})

    exact: dict[tuple[str, str], list[_Declared]] = defaultdict(list)
    loose: dict[str, list[_Declared]] = defaultdict(list)
    for item in declared:
        for kind in item.kinds or {""}:
            if item.name and not _HOLE_RE.search(item.name) and item.kinds:
                exact[kind, _plain(kind, item.name)].append(item)
            else:
                loose[kind].append(item)
                if not item.name:      # the label is all there is to go by
                    exact[kind, _plain(kind, item.row["name"])].append(item)

    annotated = {row["target_uid"]: row["value"] for row in conn.execute(
        "SELECT target_uid, value FROM annotation_user WHERE key = 'environment'")}
    references: dict[str, list[str]] = defaultdict(list)
    for edge in conn.execute(
            "SELECT DISTINCT src_id, dst_id FROM edge WHERE src_kind = 'file' "
            "AND dst_kind = 'resource' AND rel_type = 'DEPENDS_ON' ORDER BY src_id"):
        references[edge["dst_id"]].append(edge["src_id"])

    for row, props in live:
        tracked = [d for name in _names(row, props) for d in exact.get((row["kind"], name), ())
                   if _same_namespace(d.row, row)]
        for item in tracked:
            item.found = True
        if tracked or props.get("auto_created"):
            continue
        said = annotated.get(row["uid"], "")
        env = infer_environment_from_path(said) or said or row["environment"]
        entry = {
            "uid": row["uid"], "kind": row["kind"], "name": row["name"],
            "namespace": row["namespace"], "environment": env,
            "risk_tier": tier_for_environment(env) if said else row["risk_tier"],
            "discovered_from": props["discovered_from"],
            "scope": row["file_path"].rpartition("/")[0],
            "referenced_by": references.get(row["uid"], []),
        }
        if reason := _maybe_managed(row, props, loose):
            report.possibly_managed.append({**entry, "reason": reason})
        else:
            by_variable = sorted({d.row["file_path"] for d in loose.get(row["kind"], ())
                                  if d.name and d.pattern is None})
            report.untracked_cloud.append(
                {**entry, **({"maybe_declared_in": by_variable[:3]} if by_variable else {})})

    for item in declared:
        if item.found or not item.kinds or not any(_covers(scan, item) for scan in scans):
            continue
        if not item.name or _HOLE_RE.search(item.name):
            report.unverifiable_iac += 1
            continue
        report.stale_iac.append({
            "uid": item.row["uid"], "kind": item.row["kind"], "name": item.name,
            "label": item.row["name"], "namespace": item.row["namespace"],
            "environment": item.row["environment"] or "", "file_path": item.row["file_path"],
        })
    for entries in (report.untracked_cloud, report.possibly_managed, report.stale_iac):
        entries.sort(key=lambda r: (not _is_prod(r), r["environment"] != "staging",
                                    r["kind"], r["name"]))
    return report


def _declaration(row: sqlite3.Row, props: dict[str, Any]) -> _Declared | None:
    kinds = _CLOUD_KINDS.get(row["kind"], set())
    name = str(props.get("cloud_name") or "")
    if row["kind"].startswith("k8s:"):
        name = name or row["name"]
    if not kinds and not (row["kind"] == "tf:module" and name):
        return None
    return _Declared(row, kinds, name)


def _plain(kind: str, name: str) -> str:
    """A name the way both sides would write it."""
    if kind == "gcp:iam:ServiceAccount":
        name = name.split("@", 1)[0]
    return name.removeprefix("alias/").rstrip(".").lower()


def _names(row: sqlite3.Row, props: dict[str, Any]) -> list[str]:
    """What the code may call a live resource."""
    names = [_plain(row["kind"], row["name"])]
    if row["kind"].startswith("aws:route53:RecordSet:"):
        # Terraform accepts "www" for www.acme.io.
        labels = names[0].split(".")
        names += [".".join(labels[:i]) for i in range(1, len(labels))]
    names += [_plain(row["kind"], a) for a in props.get("aliases") or []]
    return names


def _same_namespace(declared: sqlite3.Row, live: sqlite3.Row) -> bool:
    # A manifest without a namespace goes wherever it is applied.
    return (not live["kind"].startswith("k8s:") or not declared["namespace"]
            or _HOLE_RE.search(declared["namespace"]) is not None
            or declared["namespace"] == live["namespace"])


def _maybe_managed(row: sqlite3.Row, props: dict[str, Any],
                   loose: dict[str, list[_Declared]]) -> str:
    """Why this resource may well have code behind it; '' if nothing suggests so."""
    if tool := props.get("managed_by"):
        return f"managed by {tool}"
    # Without a name of its own the provider made one up, so code would not have it either.
    nameless = (row["name"] == props.get("native_id") or row["name"].startswith("terraform-")
                or row["kind"] == "aws:cloudfront:Distribution")
    for item in [*loose.get(row["kind"], ()), *loose.get("", ())]:
        where = item.row["file_path"]
        if (pattern := item.pattern) and pattern.fullmatch(row["name"]):
            return f"fits the name {item.name} in {where}"
        if not item.name and nameless:
            return f"{where} declares one without a name"
        if not item.kinds and _plain("", item.name) == _plain("", row["name"]):
            return f"module {item.row['name']} in {where} has this name"
    return ""


def _covers(scan: tuple[str, str], item: _Declared) -> bool:
    """Did this scan look where the declared resource would be?"""
    path, kind = scan
    if kind not in item.kinds:
        return False
    namespace = item.row["namespace"]
    if not kind.startswith("k8s:") or not K8S_KINDS[kind[4:]][1] or not namespace:
        return True
    return path.rsplit("/", 1)[-1] in ("*", namespace)


def _is_prod(entry: dict[str, Any]) -> bool:
    return entry["environment"] == "production" or entry.get("risk_tier") == "red"


def _properties(row: sqlite3.Row) -> dict[str, Any]:
    try:
        props = json.loads(row["properties"] or "{}")
    except ValueError:
        return {}
    return props if isinstance(props, dict) else {}


# ---------------------------------------------------------------------------
# Text output.
# ---------------------------------------------------------------------------

NO_CLOUD_DATA = (
    "Nothing to compare with: no cloud resources have been imported yet.\n"
    "Run `engram import-cloud --provider aws` (or gcp, azure), or `engram import-cluster`.")


def render_drift(report: DriftReport, *, max_rows: int = 30) -> str:
    """The report as plain text."""
    rule = "=" * 76
    lines = ["", rule, "  ENGRAM DRIFT REPORT", rule]
    if not report.has_cloud_data:
        return "\n".join([*lines, "", *(f"  {line}" for line in NO_CLOUD_DATA.splitlines()), ""])
    lines += ["", "Compared with:", *(f"  {scope}" for scope in report.compared_scopes)]

    def section(title: str, entries: list[dict[str, Any]], show: Any, none: str) -> None:
        lines.extend(["", title, "-" * 76])
        if not entries:
            lines.append(f"  (none: {none})")
        for entry in entries[:max_rows]:
            lines.extend(show(entry))
        if len(entries) > max_rows:
            lines.append(f"  ... and {len(entries) - max_rows} more")

    def cloud(entry: dict[str, Any]) -> list[str]:
        out = [f"  {'❗ ' if _is_prod(entry) else '   '}{entry['kind']:30s} {entry['name']:30s}  "
               f"{entry['environment'] or '-':12s} {entry['namespace']}"]
        if entry.get("reason"):
            out.append(f"       {entry['reason']}")
        if files := entry["referenced_by"]:
            more = f" and {len(files) - 3} more" if len(files) > 3 else ""
            out.append(f"       used by {', '.join(files[:3])}{more}")
        if files := entry.get("maybe_declared_in"):
            out.append(f"       unless its name comes from a variable in {', '.join(files)}")
        return out

    section("RESOURCES IN CLOUD BUT NOT IN IaC (untracked)", report.untracked_cloud, cloud,
            "everything that was imported is declared in indexed code")
    if report.possibly_managed:
        section("POSSIBLY MANAGED (not counted as drift)", report.possibly_managed, cloud, "")
    section("RESOURCES IN IaC BUT NOT IN CLOUD (stale, or not applied yet)", report.stale_iac,
            lambda r: [f"     {r['kind']:30s} {r['name']:30s}  {r['file_path']}"],
            "every declared resource with a readable name exists")

    lines += [
        "", "SUMMARY", "-" * 76,
        f"  {len(report.untracked_cloud):>4} cloud resources have no matching IaC reference.",
        f"  {report.untracked_prod_count:>4}    of those are tagged or named as production.",
        f"  {len(report.possibly_managed):>4} cloud resources are possibly managed.",
        f"  {len(report.stale_iac):>4} IaC-declared resources have no matching cloud resource.",
    ]
    if report.unverifiable_iac:
        lines.append(f"  {report.unverifiable_iac:>4} IaC-declared resources could not be checked: "
                     "their real name is not in the code.")
    return "\n".join([*lines, ""])
