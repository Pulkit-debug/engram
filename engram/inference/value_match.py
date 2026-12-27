"""Value-match inference: link env-var values to the cloud resources they point at.

A `.env` file says `DATABASE_URL=postgres://...@payments-prod.x.us-east-1.rds.amazonaws.com`,
and `engram import-cloud` found an RDS instance with that endpoint. This pass adds
a DEPENDS_ON edge from the file to the database, although no IaC links the two.

Matching is exact, never by substring: `prod-db` is not `prod-db-replica`. What
varies is how a resource can be written down, so both sides are reduced to keys:

  * hosts, whatever surrounds them: scheme, credentials, port, path, JDBC prefix,
    connection string, list. Case and a trailing dot do not matter.
  * ids: ARNs, ARM ids, GCP paths, `vpc-...`, also when more follows, as in
    `<function arn>:live` or `projects/p/secrets/s/versions/latest`.
  * buckets, in every URL style.
  * a bare name, only if the variable says what it names: UPLOADS_BUCKET, ORDERS_TABLE.

A host that is a DNS record also links to whatever the record points at.

The edges are rebuilt on every run, so one disappears when the value changes.
"""

from __future__ import annotations

import ipaddress
import json
import re
import sqlite3
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Iterator

from engram.db import transaction
from engram.graph import EdgeSpec, upsert_edge

_VALUE_BEARING_ENTITY_TYPES = (
    "env_var", "env_def", "env_ref", "secret_ref", "config_value", "variable", "make_var",
    "build_arg",
)

_HOST_KEYS = (
    "endpoint", "reader_endpoint", "dns_name", "address", "host", "hostnames", "api_endpoint",
    "url", "queue_url", "fqdn", "default_host_name", "fully_qualified_domain_name", "vault_uri",
    "private_ip", "public_ip", "internal_ip",
)
_ID_KEYS = (
    "arn", "topic_arn", "function_arn", "native_id", "id", "path", "paths", "self_link",
    "connection_name", "email", "dataset_id", "aliases", "instance_profile_arns",
)
# Other resources carry these too, as references. Only the owner is the thing itself.
_OWN_ID = {
    "aws:ec2:VPC": "vpc_id", "aws:ec2:Subnet": "subnet_id", "aws:ec2:SecurityGroup": "group_id",
    "aws:ec2:Instance": "instance_id", "aws:ec2:Volume": "volume_id", "aws:kms:Key": "key_id",
    "aws:ec2:LaunchTemplate": "launch_template_id", "aws:route53:HostedZone": "zone_id",
}
_BUCKET_KINDS = {"aws:s3:Bucket": "s3", "gcp:storage:Bucket": "gs"}

# A bare name counts only if the last words of the variable say what kind of thing it is.
_NAME_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (r"bucket", ("aws:s3:Bucket", "gcp:storage:Bucket")),
    (r"table", ("aws:dynamodb:Table",)),
    (r"queue", ("aws:sqs:Queue",)),
    (r"topic", ("aws:sns:Topic", "gcp:pubsub:Topic")),
    (r"subscription", ("gcp:pubsub:Subscription",)),
    (r"stream", ("aws:kinesis:Stream",)),
    (r"(function|lambda)", ("aws:lambda:Function", "gcp:cloudfunctions:Function",
                            "azure:web:FunctionApp")),
    (r"(secret|secret_?id)", ("aws:secretsmanager:Secret", "gcp:secretmanager:Secret")),
    (r"(parameter|param|ssm_path)", ("aws:ssm:Parameter",)),
    # Not DB_NAME: that is the database inside the server.
    (r"((db|rds|database)_?(instance|cluster)(_?(identifier|id))?|(db|rds)_?identifier)",
     ("aws:rds:DBInstance", "aws:rds:DBCluster", "gcp:sqladmin:Instance")),
    (r"cluster", ("aws:eks:Cluster", "aws:ecs:Cluster", "gcp:container:Cluster",
                  "azure:containerservice:ManagedCluster", "aws:redshift:Cluster")),
    (r"dataset", ("gcp:bigquery:Dataset",)),
    (r"log_?group", ("aws:logs:LogGroup",)),
    (r"state_?machine", ("aws:states:StateMachine",)),
    (r"storage_?account", ("azure:storage:Account",)),
    (r"key_?vault", ("azure:keyvault:Vault",)),
)
_NAME_HINT_RES = tuple((re.compile(rf"(?:^|_){words}(_name)?$"), kinds) for words, kinds in _NAME_HINTS)

_NAME_SCORE = 0.8
_DEFAULT_MIN_SCORE = 0.6
_MIN_VALUE_LEN = 6
_MAX_HITS = 5                          # more than this and the value says nothing

_HOST_RE = re.compile(r"(?:\*\.)?(?:[a-z0-9_](?:[\w-]*[a-z0-9_])?\.)+[a-z](?:[a-z0-9-]*[a-z0-9])?\.?"
                      r"(?![\w-])", re.IGNORECASE)
_URLISH_RE = re.compile(rf"({_HOST_RE.pattern})(?::\d+)?(/[^\s\"'<>,;?#]*)?", re.IGNORECASE)
# root@db.x1y2.us-east-1.rds.amazonaws.com is a login, help@www.acme.io is a mailbox.
_EMAIL_RE = re.compile(r"(mailto:)?[\w.+-]+@[a-z0-9-]+(\.[a-z0-9-]+)?\.[a-z]{2,}", re.IGNORECASE)
_IP_RE = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?![\w.]|/\d{1,2}(?!\d))")
_TOKEN_RE = re.compile(r"[^\s,;|\"'`<>()\[\]{}]+")
_BUCKET_URL_RE = re.compile(r"\b(s3|s3a|s3n|gs|gcs)://([a-z0-9][\w.-]{1,221}[a-z0-9])", re.IGNORECASE)
_S3_HOST_RE = re.compile(r"^(?:(?P<bucket>.+)\.)?s3(?:[.-][a-z0-9.-]+)?\.amazonaws\.com(?:\.cn)?$")
_GCS_HOST_RE = re.compile(r"^(?:(?P<bucket>.+)\.)?storage\.(?:googleapis|cloud\.google)\.com$")
_ACCOUNT_RE = re.compile(r"(?i)\bAccountName=([a-z0-9]{3,24})\b")


@dataclass
class ValueMatchStats:
    entities_scanned: int = 0
    resources_indexed: int = 0
    candidates_extracted: int = 0
    edges_inferred: int = 0
    edges_new: int = 0
    edges_removed: int = 0
    skipped_too_short: int = 0
    skipped_low_score: int = 0
    skipped_ambiguous: int = 0


@dataclass(frozen=True)
class Hit:
    uid: str
    field: str                         # the resource property that matched
    value: str                         # what matched
    score: float = 1.0
    via_record: str = ""               # the DNS name that led here


# ---------------------------------------------------------------------------
# The index.
# ---------------------------------------------------------------------------

@dataclass
class ResourceIndex:
    """Everything a discovered resource can be called -> the resource."""

    size: int = 0
    _keys: dict[tuple[str, str], list[tuple[str, str]]] = field(default_factory=dict)
    _targets: dict[str, list[str]] = field(default_factory=dict)      # DNS record uid -> targets

    @classmethod
    def build(cls, conn: sqlite3.Connection) -> "ResourceIndex":
        index = cls()
        for row in conn.execute("SELECT uid, kind, name, properties FROM resource "
                                "WHERE properties LIKE '%\"discovered_from\"%'"):
            try:
                props = json.loads(row["properties"])
            except (ValueError, TypeError):
                continue
            if isinstance(props, dict):
                index._add(row["uid"], row["kind"], row["name"], props)
                index.size += 1
        return index

    def _add(self, uid: str, kind: str, name: str, props: dict[str, Any]) -> None:
        for key in _HOST_KEYS:
            for value in _strings(props.get(key)):
                for host, path in _addresses(value):
                    # sqs.us-east-1.amazonaws.com/1/orders: the host alone is everybody's.
                    self._put("address", host + path, uid, key)
        for key in (*_ID_KEYS, _OWN_ID.get(kind, "")):
            for value in _strings(props.get(key)):
                self._put("id", _id_key(value), uid, key)
        if kind == "aws:secretsmanager:Secret":
            # AWS also takes a secret's ARN without the six random characters at its end.
            self._put("id", re.sub(r"-\w{6}$", "", str(props.get("arn", ""))), uid, "arn")
        if kind in _BUCKET_KINDS:
            self._put(_BUCKET_KINDS[kind], name, uid, "bucket_name")
        self._put(kind, name, uid, "name")
        if kind.startswith("aws:route53:RecordSet:"):
            self._targets[uid] = _strings(props.get("values"))

    def _put(self, space: str, key: str, uid: str, prop: str) -> None:
        hits = self._keys.setdefault((space, key), [])
        if key and all(uid != u for u, _ in hits):
            hits.append((uid, prop))

    def _get(self, space: str, key: str, score: float = 1.0) -> list[Hit]:
        return [Hit(uid, prop, key, score) for uid, prop in self._keys.get((space, key), ())]

    # -- Lookups ---------------------------------------------------------

    def match(self, value: str, name: str = "") -> list[Hit]:
        """The resources a value points at. `name` is the variable that holds it."""
        found: dict[str, Hit] = {}
        for hits in self._matches(value, name):
            for hit in self._follow(hits):
                found.setdefault(hit.uid, hit)
        return list(found.values())

    def by_id(self, value: str) -> list[Hit]:
        """Exact id, then the same id without what may follow it."""
        key = _id_key(value)
        while True:
            if hits := self._get("id", key):
                return hits
            cut = max(key.rfind("/"), key.rfind(":"))
            # The part of an ARN before the resource itself names no resource.
            if cut <= 0 or (key.startswith("arn:") and key.count(":", 0, cut) < 5):
                return []
            key = key[:cut]

    def _matches(self, value: str, name: str) -> Iterator[list[Hit]]:
        for token in _TOKEN_RE.findall(value):
            yield self._by_token(token)
        for scheme, bucket in _BUCKET_URL_RE.findall(value):
            yield self._get("gs" if scheme.lower().startswith("g") else "s3", bucket)
        for account in _ACCOUNT_RE.findall(value):
            yield self._get("azure:storage:Account", account)
        for host, path in _addresses(_TOKEN_RE.sub(
                lambda m: " " if _EMAIL_RE.fullmatch(m[0]) else m[0], value)):
            yield self._by_address(host, path)
        yield self._by_name(value.strip().strip("\"'"), name)

    def _by_token(self, token: str) -> list[Hit]:
        for text in (token, token.rpartition("=")[2]):       # KEY=<id> inside a longer string
            text = text.removeprefix("/cloudsql/")
            if (text.startswith(("arn:", "projects/", "alias/")) or "/subscriptions/" in text[:16]
                    or not re.search(r"[/@]", text)):
                if hits := self.by_id(text):
                    return hits
        if "/" in token:                                     # .../us-east-1_Ab1Cd2Ef3/.well-known
            for part in token.split("/"):
                if len(part) >= 8 and re.search(r"\d", part) and (hits := self._get("id", part)):
                    return hits
        return self._get("id", token) if "@" in token else []    # a service account

    def _by_address(self, host: str, path: str) -> list[Hit]:
        address = host + path.rstrip("/")
        while address:
            if hits := self._get("address", address):
                return hits
            address = address.rpartition("/")[0]
        for pattern, space in ((_S3_HOST_RE, "s3"), (_GCS_HOST_RE, "gs")):
            if m := pattern.match(host):
                bucket = m["bucket"] or path.strip("/").split("/", 1)[0]
                return self._get(space, bucket)
        labels = host.split(".")
        for i in range(1, len(labels) - 1):                  # a wildcard record covers any depth
            if hits := self._get("address", ".".join(["*", *labels[i:]])):
                return hits
        return []

    def _by_name(self, value: str, name: str) -> list[Hit]:
        if len(value) < 3 or re.search(r"\s", value):
            return []
        variable = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower().replace("-", "_")
        for pattern, kinds in _NAME_HINT_RES:
            if pattern.search(variable):
                return [hit for kind in kinds for hit in self._get(kind, value, _NAME_SCORE)]
        return []

    def _follow(self, hits: list[Hit]) -> Iterator[Hit]:
        """The hits, and for a DNS record also what it resolves to."""
        seen: set[str] = set()
        queue = list(hits)
        while queue:
            hit = queue.pop(0)
            if hit.uid in seen:
                continue
            seen.add(hit.uid)
            yield hit
            for target in self._targets.get(hit.uid, ()):
                for host, path in _addresses(target):
                    queue += [Hit(h.uid, h.field, h.value, h.score, hit.via_record or hit.value)
                              for h in self._by_address(host, path)]


def _strings(value: Any) -> list[str]:
    return [v for v in (value if isinstance(value, list) else [value]) if isinstance(v, str) and v]


def _id_key(value: str) -> str:
    # ARM ids are case-insensitive, and Azure's own tools disagree on the case.
    return value.lower() if value.lower().startswith("/subscriptions/") else value.rstrip("/")


def _addresses(value: str) -> Iterator[tuple[str, str]]:
    """(host, path) of everything in `value` that reads like a host or an IP address."""
    for m in _URLISH_RE.finditer(value):
        host = m[1].lower().rstrip(".").removeprefix("dualstack.")
        yield host, (m[2] or "").rstrip("/")
    for m in _IP_RE.finditer(value):
        try:
            ip = ipaddress.ip_address(m[1])
        except ValueError:
            continue
        if not (ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast):
            yield m[1], ""


# ---------------------------------------------------------------------------
# The pass.
# ---------------------------------------------------------------------------

def infer_value_matches(
    conn: sqlite3.Connection,
    *,
    min_score: float = _DEFAULT_MIN_SCORE,
) -> ValueMatchStats:
    """Rebuild the inferred DEPENDS_ON edges. An exact host or id scores 1.0, a bare
    name in a variable that names its kind 0.8; `min_score` drops what is below it."""
    stats = ValueMatchStats()
    index = ResourceIndex.build(conn)
    stats.resources_indexed = index.size

    wanted: dict[tuple[str, str], dict[str, Any]] = {}
    marks = ",".join("?" * len(_VALUE_BEARING_ENTITY_TYPES))
    for entity in conn.execute(
            f"SELECT name, entity_type, value, file_path FROM entity WHERE entity_type IN ({marks}) "
            "AND value != '' ORDER BY file_path, name", _VALUE_BEARING_ENTITY_TYPES).fetchall():
        stats.entities_scanned += 1
        value = entity["value"]
        hits = index.match(value, entity["name"]) if index.size else []
        if not hits:
            stats.skipped_too_short += len(value) < _MIN_VALUE_LEN
            continue
        stats.candidates_extracted += len({h.value for h in hits})
        good = [h for h in hits if h.score >= min_score]
        stats.skipped_low_score += len(hits) - len(good)
        same = Counter(h.value for h in good if not h.via_record)
        if any(n > _MAX_HITS for n in same.values()):
            stats.skipped_ambiguous += 1
            good = [h for h in good if same[h.value] <= _MAX_HITS]
        for hit in good:
            properties = wanted.setdefault((entity["file_path"], hit.uid), {
                "inferred_from": "value_match",
                "via_entity": entity["name"],
                "via_entity_type": entity["entity_type"],
                "match_field": hit.field,
                "match_score": hit.score,
                "match_value": hit.value,
            })
            if properties["via_entity"] != entity["name"]:
                also = properties.setdefault("also_via", [])
                if entity["name"] not in also:
                    also.append(entity["name"])
            if hit.via_record:
                properties["via_dns_record"] = hit.via_record
            if same[hit.value] > 1:
                properties["ambiguous"] = True

    stats.edges_new, stats.edges_removed = replace_inferred_edges(
        conn, "value_match", "DEPENDS_ON",
        {("file", path, uid): properties for (path, uid), properties in wanted.items()})
    stats.edges_inferred = len(wanted)
    return stats


def replace_inferred_edges(
    conn: sqlite3.Connection,
    source: str,
    rel_type: str,
    wanted: dict[tuple[str, str, str], dict[str, Any]],
) -> tuple[int, int]:
    """Make the edges marked `inferred_from: source` exactly `wanted`, which maps
    (src_kind, src_id, resource uid) to edge properties. Edges declared in source files
    stay as they are. Writes nothing if nothing changed. Returns (added, removed)."""
    existing: dict[tuple[str, str, str], tuple[int, str]] = {}
    declared: set[tuple[str, str, str]] = set()
    for row in conn.execute("SELECT id, src_kind, src_id, dst_id, properties FROM edge "
                            "WHERE dst_kind = 'resource' AND rel_type = ?", (rel_type,)):
        key = (row["src_kind"], row["src_id"], row["dst_id"])
        if f'"inferred_from": "{source}"' in row["properties"]:
            existing[key] = (row["id"], row["properties"])
        else:
            declared.add(key)
    stale = [row_id for key, (row_id, _) in existing.items() if key not in wanted]
    changed = {key: props for key, props in wanted.items() if key not in declared
               and existing.get(key, (0, ""))[1] != json.dumps(props)}
    if stale or changed:
        # The crawler may already hold a transaction.
        with nullcontext() if conn.in_transaction else transaction(conn):
            conn.executemany("DELETE FROM edge WHERE id = ?", [(i,) for i in stale])
            for (src_kind, src_id, uid), props in changed.items():
                upsert_edge(conn, EdgeSpec(src_kind=src_kind, src_id=src_id, dst_kind="resource",
                                           dst_id=uid, rel_type=rel_type, properties=props))
    return sum(key not in existing for key in changed), len(stale)
