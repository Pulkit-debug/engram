"""Discover GCP resources through the user's own `gcloud` and `bq` CLIs.

Engram never sees Google credentials. `SERVICES` maps each `--kinds` word to the
listings behind it. gcloud follows pagination by itself. All listings cover every
region of the project; `--region` narrows down what is stored.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Callable, Iterable, Iterator

from engram.cloud.common import (
    CliError,
    CloudImportStats,
    CloudResource,
    Importer,
    Listing,
    SessionError,
    check_argument,
    dig,
    find_cli,
    last_part,
    pick,
    rows,
    run_cli,
)

_INSTALL_HINT = ("gcloud CLI not found. Install it (https://cloud.google.com/sdk/docs/install) "
                 "and run `gcloud auth login`.")
_BQ_LIMIT = 1000


class Gcp(Importer):
    source = "gcloud-cli"
    technology = "gcp"
    tags_key = "labels"
    location = "global"

    def __init__(self, conn: sqlite3.Connection, stats: CloudImportStats, *, cli: str,
                 project: str | None, region: str | None) -> None:
        super().__init__(conn, stats)
        self.cli = cli
        self.region = region or ""
        self.project = project or self._configured_project()
        stats.scope = f"project {self.project}, {self.region or 'all regions'}"

    def _configured_project(self) -> str:
        found = run_cli([self.cli, "config", "get-value", "project", "--quiet"],
                        "config get-value project").strip()
        if not found or found == "(unset)":
            raise SessionError("No GCP project is set. Pass --project, or run "
                               "`gcloud config set project PROJECT_ID`.")
        return found

    def call(self, *args: str) -> list[dict]:
        what = " ".join(a for a in args if not a.startswith("-"))
        return rows(self.json([self.cli, *args, f"--project={self.project}", "--format=json",
                               "--quiet"], what))

    def in_region(self, location: str) -> bool:
        return not self.region or location == self.region or location.startswith(self.region + "-")

    def scope(self, resource: CloudResource) -> dict[str, str]:
        return {"project": self.project, "region": resource.location}

    def file_path(self, service: str, resource: CloudResource) -> str:
        return f"gcp://{self.project}/{resource.location}/{service}"

    def scan_path(self, service: str, listing: Listing) -> str:
        return f"gcp://{self.project}/{self.region or '*'}/{service}"

    def covers(self, service: str, listing: Listing, file_path: str, location: str) -> bool:
        return (file_path.startswith(f"gcp://{self.project}/") and file_path.endswith(f"/{service}")
                and self.in_region(last_part(location)))


def import_gcp(
    conn: sqlite3.Connection,
    *,
    kinds: Iterable[str],
    project: str | None = None,
    region: str | None = None,
    gcloud_cli: str = "gcloud",
) -> CloudImportStats:
    """Import the given kinds (keys of SERVICES) from one project."""
    stats = CloudImportStats()
    try:
        cli = find_cli(gcloud_cli, _INSTALL_HINT)
        for value, what in ((project, "--project"), (region, "--region")):
            if value:
                check_argument(value, what, cli)
        Gcp(conn, stats, cli=cli, project=project, region=region).run(SERVICES, kinds)
    except CliError as exc:
        stats.errors.append(("gcp", str(exc)))
    return stats


# ---------------------------------------------------------------------------
# Listings.
# ---------------------------------------------------------------------------

Build = Callable[[Gcp, dict], "CloudResource | None"]


def _list(command: str, build: Build) -> Callable[[Gcp], Iterator[CloudResource]]:
    def load(gcp: Gcp) -> Iterator[CloudResource]:
        for resource in gcp.each(gcp.call(*command.split()), lambda item: build(gcp, item)):
            if gcp.in_region(resource.location):
                yield resource
    return load


def _part(name: Any, collection: str) -> str:
    """`_part("projects/p/locations/r/functions/f", "locations")` -> "r"."""
    parts = str(name or "").split("/")
    return parts[parts.index(collection) + 1] if collection in parts[:-1] else ""


def _instance(gcp: Gcp, inst: dict) -> CloudResource:
    nics = rows(inst, "networkInterfaces")
    public = [dig(a, "natIP") for n in nics for a in rows(n, "accessConfigs")]
    zone = last_part(dig(inst, "zone"))
    # inst["metadata"] holds startup scripts and keys. It is never read.
    return CloudResource(
        "gcp:compute:Instance", inst["name"], zone, tags=inst.get("labels"),
        ids={"internal_ip": next((dig(n, "networkIP") for n in nics), ""),
             "public_ip": next(iter(public), ""), "zone": zone, "self_link": dig(inst, "selfLink")},
        props={"machine_type": last_part(dig(inst, "machineType")), "status": dig(inst, "status")},
        auto_created="goog-gke-node" in dig(inst, "labels", {}),
        uses={"disks": [dig(d, "source") for d in rows(inst, "disks")]})


def _disk(gcp: Gcp, disk: dict) -> CloudResource:
    return CloudResource(
        "gcp:compute:Disk", disk["name"], last_part(dig(disk, "zone") or dig(disk, "region")),
        tags=disk.get("labels"), ids={"self_link": dig(disk, "selfLink")},
        props={"size_gb": dig(disk, "sizeGb", "0"), "type": last_part(dig(disk, "type")),
               "status": dig(disk, "status")})


def _bucket(gcp: Gcp, bucket: dict) -> CloudResource:
    # gcloud prints snake_case; the API, and gcloud --raw, print camelCase.
    return CloudResource(
        "gcp:storage:Bucket", bucket["name"], dig(bucket, "location").lower(),
        tags=bucket.get("labels"), ids={"bucket_name": bucket["name"]},
        props={"storage_class": dig(bucket, "default_storage_class") or dig(bucket, "storageClass"),
               "created": dig(bucket, "creation_time") or dig(bucket, "timeCreated"),
               "versioning": bool(dig(bucket, "versioning_enabled")
                                  or dig(bucket, "versioning.enabled")),
               "location": dig(bucket, "location")})


def _sql_instance(gcp: Gcp, inst: dict) -> CloudResource:
    ips = {dig(a, "type"): dig(a, "ipAddress") for a in rows(inst, "ipAddresses")}
    return CloudResource(
        "gcp:sqladmin:Instance", inst["name"], dig(inst, "region"),
        tags=dig(inst, "settings.userLabels", {}),
        ids={"endpoint": ips.get("PRIMARY") or ips.get("PRIVATE") or "",
             "private_ip": ips.get("PRIVATE", ""), "hostnames": [h for h in (inst.get("dnsName"),) if h],
             "connection_name": dig(inst, "connectionName")},
        props=pick(inst, database_version="databaseVersion", tier="settings.tier", state="state"))


def _gke_cluster(gcp: Gcp, cluster: dict) -> CloudResource:
    return CloudResource(
        "gcp:container:Cluster", cluster["name"], _place(cluster),
        tags=cluster.get("resourceLabels"),
        ids={"endpoint": dig(cluster, "endpoint"), "self_link": dig(cluster, "selfLink"),
             "path": f"projects/{gcp.project}/locations/{_place(cluster)}/clusters/{cluster['name']}"},
        props=pick(cluster, current_node_count="currentNodeCount", status="status",
                   master_version="currentMasterVersion"))


def _place(item: dict) -> str:
    return dig(item, "location") or last_part(dig(item, "zone")) or "global"


def _node_pools(gcp: Gcp) -> Iterator[CloudResource]:
    for cluster in gcp.call("container", "clusters", "list"):
        with gcp.guard():
            parent = _gke_cluster(gcp, cluster)
            if not gcp.in_region(parent.location):
                continue

            def build(pool: dict) -> CloudResource:
                return CloudResource(
                    "gcp:container:NodePool", pool["name"], parent.location,
                    key=f"{parent.ids['path']}/nodePools/{pool['name']}", tags=parent.tags,
                    props={"cluster": parent.name}
                    | pick(pool, machine_type="config.machineType", status="status",
                           initial_node_count="initialNodeCount"),
                    uses={"cluster": parent.ids["path"]})
            yield from gcp.each(rows(cluster, "nodePools"), build)


def _function(gcp: Gcp, fn: dict) -> CloudResource:
    # Environment variables are left out: they hold secrets.
    name = fn["name"]
    return CloudResource(
        "gcp:cloudfunctions:Function", last_part(name), _part(name, "locations") or "global",
        tags=fn.get("labels"),
        ids={"path": name, "url": dig(fn, "url") or dig(fn, "serviceConfig.uri")
             or dig(fn, "httpsTrigger.url")},
        props={"runtime": dig(fn, "runtime") or dig(fn, "buildConfig.runtime"),
               "status": dig(fn, "state") or dig(fn, "status")})


def _run_service(gcp: Gcp, service: dict) -> CloudResource:
    labels = dig(service, "metadata.labels", {})
    # metadata.namespace is the project number, not the region.
    region = labels.get("cloud.googleapis.com/location") or dig(service, "region") or "global"
    return CloudResource(
        "gcp:run:Service", dig(service, "metadata.name") or last_part(service["name"]), region,
        tags=labels, ids={"url": dig(service, "status.url") or dig(service, "uri"),
                          "hostnames": [u for u in dig(service, "urls", []) if u]})


def _topic(gcp: Gcp, topic: dict) -> CloudResource:
    return CloudResource("gcp:pubsub:Topic", last_part(topic["name"]), tags=topic.get("labels"),
                         ids={"path": topic["name"]})


def _subscription(gcp: Gcp, sub: dict) -> CloudResource:
    topic = dig(sub, "topic")
    return CloudResource(
        "gcp:pubsub:Subscription", last_part(sub["name"]), tags=sub.get("labels"),
        ids={"path": sub["name"]}, uses={"topic": topic},
        props={"topic": last_part(topic), "ack_deadline_seconds": dig(sub, "ackDeadlineSeconds", 0),
               "push_endpoint": dig(sub, "pushConfig.pushEndpoint").split("?", 1)[0]})


def _datasets(gcp: Gcp) -> Iterator[CloudResource]:
    bq = find_cli_beside("bq", gcp.cli)
    # bq stops at 50 rows unless told otherwise, and says nothing about it.
    found = rows(gcp.json([bq, "--headless", "--format=json", f"--project_id={gcp.project}", "ls",
                           f"--max_results={_BQ_LIMIT}"], "bq ls"))
    if len(found) == _BQ_LIMIT:
        gcp.problems.append(f"bq ls: only the first {_BQ_LIMIT} datasets were listed")

    def build(dataset: dict) -> CloudResource:
        name = dig(dataset, "datasetReference.datasetId") or dataset["id"].rsplit(":", 1)[-1]
        return CloudResource(
            "gcp:bigquery:Dataset", name, dig(dataset, "location").lower(), tags=dataset.get("labels"),
            ids={"dataset_id": f"{gcp.project}.{name}"},
            props=pick(dataset, location="location", creation_time="creationTime"))
    for resource in gcp.each(found, build):
        if gcp.in_region(resource.location):
            yield resource


def find_cli_beside(name: str, other: str) -> str:
    try:
        return find_cli(name, "")
    except SessionError:
        raise CliError(f"{name} not found. It is part of the Google Cloud SDK, next to {other}: "
                       f"`gcloud components install {name}`.") from None


def _service_account(gcp: Gcp, account: dict) -> CloudResource:
    email = account["email"]
    return CloudResource(
        "gcp:iam:ServiceAccount", email, ids={"email": email, "unique_id": dig(account, "uniqueId")},
        props={"display_name": dig(account, "displayName"),
               "disabled": dig(account, "disabled", False)},
        auto_created=email.endswith(("-compute@developer.gserviceaccount.com",
                                     "@appspot.gserviceaccount.com")))


def _network(gcp: Gcp, item: dict) -> CloudResource:
    return CloudResource("gcp:compute:Network", item["name"], ids={"self_link": dig(item, "selfLink")},
                         props=pick(item, autoCreateSubnetworks="autoCreateSubnetworks",
                                    routingConfig="routingConfig"),
                         auto_created=item["name"] == "default")


def _subnetwork(gcp: Gcp, item: dict) -> CloudResource:
    return CloudResource(
        "gcp:compute:Subnetwork", item["name"], last_part(dig(item, "region")) or "global",
        ids={"self_link": dig(item, "selfLink")},
        props={"ipCidrRange": dig(item, "ipCidrRange"), "network": last_part(dig(item, "network"))},
        uses={"network": dig(item, "network")}, auto_created=item["name"] == "default")


def _firewall(gcp: Gcp, item: dict) -> CloudResource:
    return CloudResource(
        "gcp:compute:Firewall", item["name"], ids={"self_link": dig(item, "selfLink")},
        props=pick(item, direction="direction", priority="priority", sourceRanges="sourceRanges",
                   targetTags="targetTags") | {"network": last_part(dig(item, "network"))},
        uses={"network": dig(item, "network")}, auto_created=item["name"].startswith("default-allow-"))


def _managed_zone(gcp: Gcp, zone: dict) -> CloudResource:
    return CloudResource("gcp:dns:ManagedZone", zone["name"], tags=zone.get("labels"),
                         ids={"zone_name": dig(zone, "dnsName").rstrip(".")},
                         props=pick(zone, visibility="visibility"))


def _secret(gcp: Gcp, secret: dict) -> CloudResource:
    # The listing names the project by number; code usually names it by id.
    name = last_part(secret["name"])
    return CloudResource(
        "gcp:secretmanager:Secret", name, tags=secret.get("labels"),
        ids={"path": secret["name"], "paths": [f"projects/{gcp.project}/secrets/{name}"]},
        props=pick(secret, created="createTime"))


def _redis(gcp: Gcp) -> Iterator[CloudResource]:
    def build(inst: dict) -> CloudResource:
        name = inst["name"]
        host, port = dig(inst, "host"), dig(inst, "port", 0)
        return CloudResource(
            "gcp:redis:Instance", last_part(name), _part(name, "locations") or "global",
            tags=inst.get("labels"),
            ids={"path": name, "endpoint": f"{host}:{port}" if host else "", "host": host},
            props=pick(inst, port="port", memory_size_gb="memorySizeGb", tier="tier"))
    # This listing insists on a region; "-" is the API's word for all of them.
    yield from gcp.each(gcp.call("redis", "instances", "list", f"--region={gcp.region or '-'}"), build)


SERVICES: dict[str, tuple[Listing, ...]] = {
    "compute": (
        Listing(("gcp:compute:Instance",), _list("compute instances list", _instance)),
        Listing(("gcp:compute:Disk",), _list("compute disks list", _disk))),
    "storage": (Listing(("gcp:storage:Bucket",), _list("storage buckets list", _bucket)),),
    "sql": (Listing(("gcp:sqladmin:Instance",), _list("sql instances list", _sql_instance)),),
    "gke": (
        Listing(("gcp:container:Cluster",), _list("container clusters list", _gke_cluster)),
        Listing(("gcp:container:NodePool",), _node_pools)),
    "functions": (Listing(("gcp:cloudfunctions:Function",), _list("functions list", _function)),),
    "run": (Listing(("gcp:run:Service",), _list("run services list", _run_service)),),
    "pubsub": (
        Listing(("gcp:pubsub:Topic",), _list("pubsub topics list", _topic)),
        Listing(("gcp:pubsub:Subscription",), _list("pubsub subscriptions list", _subscription))),
    "bigquery": (Listing(("gcp:bigquery:Dataset",), _datasets),),
    "iam": (Listing(("gcp:iam:ServiceAccount",),
                    _list("iam service-accounts list", _service_account)),),
    "network": (
        Listing(("gcp:compute:Network",), _list("compute networks list", _network)),
        Listing(("gcp:compute:Subnetwork",), _list("compute networks subnets list", _subnetwork)),
        Listing(("gcp:compute:Firewall",), _list("compute firewall-rules list", _firewall))),
    "dns": (Listing(("gcp:dns:ManagedZone",), _list("dns managed-zones list", _managed_zone)),),
    "secrets": (
        Listing(("gcp:secretmanager:Secret",), _list("secrets list", _secret)),
        Listing(("gcp:redis:Instance",), _redis)),
}
