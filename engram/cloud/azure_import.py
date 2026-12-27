"""Discover Azure resources through the user's own `az` CLI.

Engram never sees Azure credentials. `SERVICES` maps each `--kinds` word to the
listings behind it. `az` follows pagination by itself, and names repeat between
resource groups, so the ARM id is what identifies a resource here.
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
    environment_for,
    find_cli,
    pick,
    rows,
    run_cli,
    tag_map,
)

_INSTALL_HINT = ("az CLI not found. Install it (https://learn.microsoft.com/cli/azure/install-azure-cli) "
                 "and run `az login`.")


class Azure(Importer):
    source = "az-cli"
    technology = "azure"
    location = "global"

    def __init__(self, conn: sqlite3.Connection, stats: CloudImportStats, *, cli: str,
                 subscription: str | None) -> None:
        super().__init__(conn, stats)
        self.cli = cli
        # A subscription can be given by name. Store the id, so both land in one place.
        argv = [cli, "account", "show", "--query", "id", "--output", "tsv"]
        found = run_cli(argv + (["--subscription", subscription] if subscription else []),
                        "account show").strip()
        if not found:
            raise SessionError("No Azure subscription is selected. Run `az login`, or pass "
                               "--subscription.")
        self.subscription = found
        stats.scope = f"subscription {found}, all regions"

    def call(self, *args: str) -> list[dict]:
        what = " ".join(a for a in args if not a.startswith("-"))
        return rows(self.json([self.cli, *args, "--subscription", self.subscription,
                               "--output", "json"], what))

    def scope(self, resource: CloudResource) -> dict[str, str]:
        return {"subscription": self.subscription, "region": resource.location}

    def file_path(self, service: str, resource: CloudResource) -> str:
        return f"azure://{self.subscription}/{resource.location}/{service}"

    def scan_path(self, service: str, listing: Listing) -> str:
        return f"azure://{self.subscription}/*/{service}"

    def covers(self, service: str, listing: Listing, file_path: str, location: str) -> bool:
        return (file_path.startswith(f"azure://{self.subscription}/")
                and file_path.endswith(f"/{service}"))


def import_azure(
    conn: sqlite3.Connection,
    *,
    kinds: Iterable[str],
    subscription: str | None = None,
    az_cli: str = "az",
) -> CloudImportStats:
    """Import the given kinds (keys of SERVICES) from one subscription."""
    stats = CloudImportStats()
    try:
        cli = find_cli(az_cli, _INSTALL_HINT)
        if subscription:
            check_argument(subscription, "--subscription", cli)
        Azure(conn, stats, cli=cli, subscription=subscription).run(SERVICES, kinds)
    except CliError as exc:
        stats.errors.append(("azure", str(exc)))
    return stats


# ---------------------------------------------------------------------------
# Listings.
# ---------------------------------------------------------------------------

Extra = Callable[[dict], dict[str, Any]]


def _resource(kind: str, item: dict, ids: dict | None = None, props: dict | None = None,
              **more: Any) -> CloudResource:
    # AKS keeps what it creates in a resource group of its own.
    more["auto_created"] = more.get("auto_created") or dig(item, "resourceGroup").startswith("MC_")
    return CloudResource(
        kind, item["name"], dig(item, "location").lower() or "global", key=dig(item, "id"),
        tags=item.get("tags"), ids={"id": dig(item, "id"), **(ids or {})},
        props={"resource_group": dig(item, "resourceGroup"), "location": dig(item, "location"),
               **(props or {})}, **more)


def _list(command: str, kind: str, ids: Extra = lambda item: {}, props: Extra = lambda item: {},
          ) -> tuple[Listing, ...]:
    def load(azure: Azure) -> Iterator[CloudResource]:
        yield from azure.each(azure.call(*command.split()),
                              lambda item: _resource(kind, item, ids(item), props(item)))
    return (Listing((kind,), load),)


def _picked(**paths: str) -> Extra:
    return lambda item: pick(item, **paths)


def _storage_hosts(account: dict) -> dict[str, Any]:
    endpoints = dig(account, "primaryEndpoints", {})
    return {"endpoint": dig(endpoints, "blob"), "hostnames": [v for v in endpoints.values() if v]}


def _databases(azure: Azure) -> Iterator[CloudResource]:
    for server in azure.call("sql", "server", "list"):
        name, group = dig(server, "name"), dig(server, "resourceGroup")
        env = environment_for(tag_map(server.get("tags")), name)

        def build(database: dict) -> CloudResource:
            return _resource(
                "azure:sql:Database", database, props={"server": name}
                | pick(database, sku="sku.name", status="status"),
                fallback_env=env, auto_created=database["name"] == "master",
                uses={"server": dig(server, "id")})

        with azure.guard():
            check_argument(name, "server", azure.cli)
            check_argument(group, "resource group", azure.cli)
            found = azure.call("sql", "db", "list", "--resource-group", group, "--server", name)
            yield from azure.each(found, build)


SERVICES: dict[str, tuple[Listing, ...]] = {
    "rg": _list("group list", "azure:resources:ResourceGroup",
                props=_picked(provisioning_state="properties.provisioningState")),
    "vm": _list("vm list", "azure:compute:VirtualMachine",
                props=_picked(vm_size="hardwareProfile.vmSize",
                              os_type="storageProfile.osDisk.osType"))
    + _list("disk list", "azure:compute:Disk",
            props=lambda d: {"disk_size_gb": dig(d, "diskSizeGB", 0) or dig(d, "diskSizeGb", 0),
                             "sku": dig(d, "sku.name")}),
    "storage": _list("storage account list", "azure:storage:Account", ids=_storage_hosts,
                     props=_picked(kind="kind", sku="sku.name")),
    "sql": _list("sql server list", "azure:sql:Server",
                 ids=_picked(fully_qualified_domain_name="fullyQualifiedDomainName"),
                 props=_picked(version="version"))
    + (Listing(("azure:sql:Database",), _databases),),
    "cosmosdb": _list("cosmosdb list", "azure:cosmosdb:DatabaseAccount",
                      ids=_picked(endpoint="documentEndpoint"), props=_picked(kind="kind")),
    "aks": _list("aks list", "azure:containerservice:ManagedCluster", ids=_picked(fqdn="fqdn"),
                 props=lambda c: {"kubernetes_version": dig(c, "kubernetesVersion"),
                                  "node_pool_count": len(rows(c, "agentPoolProfiles"))}),
    # siteConfig.appSettings holds secrets. It is never read.
    "functions": _list("functionapp list", "azure:web:FunctionApp",
                       ids=_picked(default_host_name="defaultHostName", hostnames="hostNames"),
                       props=_picked(state="state", kind="kind")),
    "servicebus": _list("servicebus namespace list", "azure:servicebus:Namespace",
                        ids=_picked(endpoint="serviceBusEndpoint"), props=_picked(sku="sku.name")),
    "eventhubs": _list("eventhubs namespace list", "azure:eventhub:Namespace",
                       ids=_picked(endpoint="serviceBusEndpoint"), props=_picked(sku="sku.name")),
    "appservice": _list("webapp list", "azure:web:Site",
                        ids=_picked(default_host_name="defaultHostName", hostnames="hostNames"),
                        props=_picked(state="state"))
    + _list("containerapp list", "azure:app:ContainerApp",
            ids=_picked(fqdn="properties.configuration.ingress.fqdn")),
    "network": _list("network vnet list", "azure:network:VirtualNetwork",
                     props=_picked(address_space="addressSpace.addressPrefixes"))
    + _list("network nsg list", "azure:network:NetworkSecurityGroup")
    + _list("network private-dns zone list", "azure:network:PrivateDnsZone"),
    # The listing has no vaultUri, but it always follows from the name.
    "keyvault": _list("keyvault list", "azure:keyvault:Vault",
                      ids=lambda v: {"vault_uri": dig(v, "properties.vaultUri")
                                     or f"https://{v['name'].lower()}.vault.azure.net/"}),
}
