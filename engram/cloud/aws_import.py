"""Discover AWS resources through the user's own `aws` CLI.

Engram never sees AWS credentials: `aws` authenticates, Engram parses its JSON.
`SERVICES` maps each `--kinds` word to the listings behind it. Most listings are
one paginated command. The CLI follows pagination itself unless a service's own
paging flag is passed, so none is, except where an operation has no paginator.
"""

from __future__ import annotations

import os
import re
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
    last_part,
    pick,
    rows,
    run_cli,
    tag_map,
)

_REGION = re.compile(r"[a-z]{2,}(?:-[a-z]+)+-\d")
_FALLBACK_REGION = "us-east-1"
_INSTALL_HINT = ("AWS CLI not found. Install it (https://aws.amazon.com/cli/) and run "
                 "`aws configure` or `aws sso login`.")


class Aws(Importer):
    source = "aws-cli"
    technology = "aws"

    def __init__(self, conn: sqlite3.Connection, stats: CloudImportStats, *, cli: str,
                 region: str | None, profile: str | None) -> None:
        super().__init__(conn, stats)
        self.cli = cli
        self.profile = profile
        self._tags: dict[str, dict[str, dict[str, str]]] = {}
        try:
            identity = self.call("sts", "get-caller-identity", region=region or "")
        except CliError as exc:
            raise SessionError(f"{str(exc).rstrip('.')}. Check the login with `aws configure` or `aws sso login`"
                               + (f" (profile {profile})." if profile else ".")) from exc
        self.account = str(dig(identity, "Account", "unknown"))
        self.partition = (dig(identity, "Arn").split(":") + ["", ""])[1] or "aws"
        self.location = self.region = region or self._configured_region()
        stats.scope = f"account {self.account}, {self.region}"

    def _configured_region(self) -> str:
        found = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or ""
        if not found:
            try:
                found = run_cli([self.cli, "configure", "get", "region", *self._profile()],
                                "configure get region").strip()
            except CliError:           # exits 1 when nothing is set
                found = ""
        if _REGION.fullmatch(found):
            return found
        self.warn(f"No AWS region is configured, so this looked in {_FALLBACK_REGION} only. "
                  "Pass --region to look elsewhere.")
        return _FALLBACK_REGION

    def _profile(self) -> list[str]:
        return ["--profile", self.profile] if self.profile else []

    def call(self, *args: str, region: str | None = None) -> dict:
        region = self.region if region is None else region
        argv = [self.cli, *args, "--output", "json"]
        if region:
            argv += ["--region", region]
        answer = self.json(argv + self._profile(), " ".join(args[:2]))
        return answer if isinstance(answer, dict) else {}

    def arn(self, service: str, rest: str, region: str | None = None) -> str:
        region = self.region if region is None else region
        return f"arn:{self.partition}:{service}:{region}:{self.account}:{rest}"

    def tags(self, arn: str, region: str | None = None) -> dict[str, str]:
        """Tags of a resource whose own listing leaves them out."""
        region = region or self.region
        if region not in self._tags:
            found: list[dict] = []
            try:
                found = rows(self.call("resourcegroupstaggingapi", "get-resources", region=region),
                             "ResourceTagMappingList")
            except SessionError:
                raise
            except CliError as exc:
                self.warn(f"Some environments may be missing: no tags for {region} ({exc}).")
            self._tags[region] = {dig(r, "ResourceARN"): tag_map(r.get("Tags")) for r in found}
        return self._tags[region].get(arn, {})

    def scope(self, resource: CloudResource) -> dict[str, str]:
        return {"account": self.account, "region": resource.location}

    def file_path(self, service: str, resource: CloudResource) -> str:
        return f"aws://{self.account}/{resource.location}/{service}"

    def scan_path(self, service: str, listing: Listing) -> str:
        return f"aws://{self.account}/{'global' if listing.everywhere else self.region}/{service}"

    def covers(self, service: str, listing: Listing, file_path: str, location: str) -> bool:
        if service == "s3":            # buckets used to be stored once per --region
            return file_path.startswith(f"aws://{self.account}/") and file_path.endswith("/s3")
        return file_path == self.scan_path(service, listing)


def import_aws(
    conn: sqlite3.Connection,
    *,
    kinds: Iterable[str],
    region: str | None = None,
    profile: str | None = None,
    aws_cli: str = "aws",
) -> CloudImportStats:
    """Import the given kinds (keys of SERVICES) from one account and region."""
    stats = CloudImportStats()
    try:
        cli = find_cli(aws_cli, _INSTALL_HINT)
        for value, what in ((region, "--region"), (profile, "--profile")):
            if value:
                check_argument(value, what, cli)
        Aws(conn, stats, cli=cli, region=region, profile=profile).run(SERVICES, kinds)
    except CliError as exc:
        stats.errors.append(("aws", str(exc)))
    return stats


# ---------------------------------------------------------------------------
# Listings.
# ---------------------------------------------------------------------------

Build = Callable[[Aws, dict], "CloudResource | None"]


def _list(command: str, items: str, build: Build, region: str | None = None,
          ) -> Callable[[Aws], Iterator[CloudResource]]:
    """A listing that is one command: run it and build a resource from each item."""
    def load(aws: Aws) -> Iterator[CloudResource]:
        found = rows(aws.call(*command.split(), region=region), items)
        yield from aws.each(found, lambda item: build(aws, item))
    return load


def _pages(aws: Aws, command: str, items: str, token_flag: str, token: str,
           region: str | None = None) -> Iterator[list[dict]]:
    """Page by hand, for operations where the AWS CLI does not do it."""
    after: list[str] = []
    seen: set[str] = set()
    while True:
        page = aws.call(*command.split(), *after, region=region)
        found = rows(page, items)
        yield found
        following = dig(page, token)
        # WAF sends a marker even with the last page.
        if not found or not following or following in seen:
            return
        seen.add(following)
        after = [token_flag, following]


def _name_tag(tags: Any, otherwise: str) -> str:
    return tag_map(tags).get("Name", "").strip() or otherwise


def _db_instance(aws: Aws, db: dict) -> CloudResource:
    arn, cluster = dig(db, "DBInstanceArn"), dig(db, "DBClusterIdentifier")
    return CloudResource(
        "aws:rds:DBInstance", db["DBInstanceIdentifier"], tags=db.get("TagList"),
        ids={"arn": arn, "endpoint": dig(db, "Endpoint.Address")},
        props=pick(db, engine="Engine", engine_version="EngineVersion", multi_az="MultiAZ",
                   instance_class="DBInstanceClass", status="DBInstanceStatus",
                   deletion_protection="DeletionProtection",
                   db_subnet_group="DBSubnetGroup.DBSubnetGroupName"),
        uses={"security_group_ids": _ids(db, "VpcSecurityGroups", "VpcSecurityGroupId"),
              "subnet_ids": _ids(db, "DBSubnetGroup.Subnets", "SubnetIdentifier"),
              "kms_key_arn": dig(db, "KmsKeyId"),
              "cluster_arn": arn.rpartition(":db:")[0] + f":cluster:{cluster}" if cluster else ""})


def _db_cluster(aws: Aws, db: dict) -> CloudResource:
    return CloudResource(
        "aws:rds:DBCluster", db["DBClusterIdentifier"], tags=db.get("TagList"),
        ids={"arn": dig(db, "DBClusterArn"), "endpoint": dig(db, "Endpoint"),
             "reader_endpoint": dig(db, "ReaderEndpoint"),
             "hostnames": dig(db, "CustomEndpoints", [])},
        props=pick(db, engine="Engine", engine_version="EngineVersion", status="Status",
                   multi_az="MultiAZ", deletion_protection="DeletionProtection")
        | {"members": _ids(db, "DBClusterMembers", "DBInstanceIdentifier")},
        uses={"security_group_ids": _ids(db, "VpcSecurityGroups", "VpcSecurityGroupId"),
              "kms_key_arn": dig(db, "KmsKeyId")})


def _ids(item: dict, path: str, key: str) -> list[str]:
    return [r[key] for r in rows(item, path) if r.get(key)]


def _instances(aws: Aws) -> Iterator[CloudResource]:
    reservations = rows(aws.call("ec2", "describe-instances"), "Reservations")
    yield from aws.each((i for r in reservations for i in rows(r, "Instances")), _instance)


def _instance(inst: dict) -> CloudResource | None:
    state = dig(inst, "State.Name")
    if state in ("terminated", "shutting-down"):     # listed for an hour after they are gone
        return None
    tags = tag_map(inst.get("Tags"))
    subnet, vpc = dig(inst, "SubnetId"), dig(inst, "VpcId")
    return CloudResource(
        "aws:ec2:Instance", _name_tag(tags, inst["InstanceId"]), key=inst["InstanceId"], tags=tags,
        ids={"instance_id": inst["InstanceId"], "vpc_id": vpc, "subnet_id": subnet,
             **pick(inst, private_ip="PrivateIpAddress", public_ip="PublicIpAddress"),
             "hostnames": [h for h in (inst.get("PrivateDnsName"), inst.get("PublicDnsName")) if h]},
        props={"instance_type": dig(inst, "InstanceType"), "state": state},
        auto_created="aws:autoscaling:groupName" in tags,
        uses={"security_group_ids": _ids(inst, "SecurityGroups", "GroupId"),
              "subnet_ids": [subnet], "vpc_ids": [vpc],
              "volume_ids": [dig(b, "Ebs.VolumeId") for b in rows(inst, "BlockDeviceMappings")],
              "iam_instance_profile_arn": dig(inst, "IamInstanceProfile.Arn")})


def _buckets(aws: Aws) -> Iterator[CloudResource]:
    try:
        # BucketRegion only comes back when the request has a parameter.
        answer = aws.call("s3api", "list-buckets", "--page-size", "1000")
    except CliError as exc:
        if "Unknown options" not in str(exc):
            raise
        answer = aws.call("s3api", "list-buckets")   # an older AWS CLI
    def build(bucket: dict) -> CloudResource:
        arn = f"arn:{aws.partition}:s3:::{bucket['Name']}"
        region = dig(bucket, "BucketRegion")
        return CloudResource(
            "aws:s3:Bucket", bucket["Name"], tags=aws.tags(arn, region),
            ids={"arn": arn, "bucket_name": bucket["Name"], "bucket_region": region},
            props=pick(bucket, creation_date="CreationDate"))
    yield from aws.each(rows(answer, "Buckets"), build)


def _eks(aws: Aws) -> Iterator[CloudResource]:
    def build(name: str) -> CloudResource:
        check_argument(name, "cluster", aws.cli)
        c = dig(aws.call("eks", "describe-cluster", "--name", name), "cluster", {})
        return CloudResource(
            "aws:eks:Cluster", name, tags=c.get("tags"),
            ids={"arn": dig(c, "arn"), "endpoint": dig(c, "endpoint"),
                 "vpc_id": dig(c, "resourcesVpcConfig.vpcId")},
            props=pick(c, version="version", status="status"),
            uses={"security_group_ids": [*dig(c, "resourcesVpcConfig.securityGroupIds", []),
                                         dig(c, "resourcesVpcConfig.clusterSecurityGroupId")],
                  "subnet_ids": dig(c, "resourcesVpcConfig.subnetIds", []),
                  "role_arn": dig(c, "roleArn")})
    yield from aws.each(dig(aws.call("eks", "list-clusters"), "clusters", []), build)


def _function(aws: Aws, fn: dict) -> CloudResource:
    # fn["Environment"] holds the function's secrets. It is never read.
    return CloudResource(
        "aws:lambda:Function", fn["FunctionName"], tags=aws.tags(dig(fn, "FunctionArn")),
        ids={"arn": dig(fn, "FunctionArn")},
        props=pick(fn, runtime="Runtime", handler="Handler", memory_size="MemorySize",
                   timeout="Timeout"),
        uses={"security_group_ids": dig(fn, "VpcConfig.SecurityGroupIds", []),
              "subnet_ids": dig(fn, "VpcConfig.SubnetIds", []), "role_arn": dig(fn, "Role"),
              "kms_key_arn": dig(fn, "KMSKeyArn")})


def _load_balancer(aws: Aws, lb: dict) -> CloudResource:
    arn = dig(lb, "LoadBalancerArn")
    return CloudResource(
        "aws:elbv2:LoadBalancer", lb["LoadBalancerName"], tags=aws.tags(arn),
        ids={"arn": arn, "dns_name": dig(lb, "DNSName"), "vpc_id": dig(lb, "VpcId")},
        props=pick(lb, type="Type", scheme="Scheme"),
        uses={"security_group_ids": dig(lb, "SecurityGroups", []),
              "subnet_ids": _ids(lb, "AvailabilityZones", "SubnetId")})


def _classic_load_balancer(aws: Aws, lb: dict) -> CloudResource:
    arn = aws.arn("elasticloadbalancing", f"loadbalancer/{lb['LoadBalancerName']}")
    return CloudResource(
        "aws:elb:LoadBalancer", lb["LoadBalancerName"], tags=aws.tags(arn),
        ids={"arn": arn, "dns_name": dig(lb, "DNSName"), "vpc_id": dig(lb, "VPCId")},
        props={"type": "classic", "scheme": dig(lb, "Scheme")},
        uses={"security_group_ids": dig(lb, "SecurityGroups", []),
              "subnet_ids": dig(lb, "Subnets", []),
              "instance_ids": _ids(lb, "Instances", "InstanceId")})


def _ecs_clusters(aws: Aws) -> Iterator[CloudResource]:
    def build(arn: str) -> CloudResource:
        return CloudResource("aws:ecs:Cluster", last_part(arn), ids={"arn": arn}, tags=aws.tags(arn))
    yield from aws.each(dig(aws.call("ecs", "list-clusters"), "clusterArns", []), build)


def _ecs_services(aws: Aws) -> Iterator[CloudResource]:
    for cluster in _ecs_clusters(aws):
        cluster_arn = cluster.ids["arn"]
        env = environment_for(tag_map(cluster.tags), cluster.name)

        def build(arn: str) -> CloudResource:
            return CloudResource(
                "aws:ecs:Service", last_part(arn), key=arn, ids={"arn": arn}, tags=aws.tags(arn),
                props={"cluster": cluster.name}, uses={"cluster_arn": cluster_arn}, fallback_env=env)

        with aws.guard():
            found = aws.call("ecs", "list-services", "--cluster", cluster_arn)
            yield from aws.each(dig(found, "serviceArns", []), build)


def _queues(aws: Aws) -> Iterator[CloudResource]:
    def build(url: str) -> CloudResource:
        arn = aws.arn("sqs", last_part(url))
        return CloudResource("aws:sqs:Queue", last_part(url), tags=aws.tags(arn),
                             ids={"arn": arn, "queue_url": url})
    yield from aws.each(dig(aws.call("sqs", "list-queues"), "QueueUrls", []), build)


def _topic(aws: Aws, topic: dict) -> CloudResource:
    arn = topic["TopicArn"]
    return CloudResource("aws:sns:Topic", arn.rsplit(":", 1)[-1], tags=aws.tags(arn),
                         ids={"arn": arn, "topic_arn": arn})


def _tables(aws: Aws) -> Iterator[CloudResource]:
    def build(name: str) -> CloudResource:
        arn = aws.arn("dynamodb", f"table/{name}")
        return CloudResource("aws:dynamodb:Table", name, ids={"arn": arn}, tags=aws.tags(arn))
    yield from aws.each(dig(aws.call("dynamodb", "list-tables"), "TableNames", []), build)


def _vpc(aws: Aws, vpc: dict) -> CloudResource:
    return CloudResource(
        "aws:ec2:VPC", _name_tag(vpc.get("Tags"), vpc["VpcId"]), key=vpc["VpcId"],
        tags=vpc.get("Tags"), ids={"vpc_id": vpc["VpcId"]}, auto_created=dig(vpc, "IsDefault", False),
        props=pick(vpc, cidr_block="CidrBlock", state="State")
        | {"is_default": dig(vpc, "IsDefault", False)})


def _subnet(aws: Aws, subnet: dict) -> CloudResource:
    return CloudResource(
        "aws:ec2:Subnet", _name_tag(subnet.get("Tags"), subnet["SubnetId"]), key=subnet["SubnetId"],
        tags=subnet.get("Tags"), auto_created=dig(subnet, "DefaultForAz", False),
        ids={"subnet_id": subnet["SubnetId"], "vpc_id": dig(subnet, "VpcId"),
             "arn": dig(subnet, "SubnetArn")},
        props=pick(subnet, cidr_block="CidrBlock", availability_zone="AvailabilityZone"),
        uses={"vpc_ids": [dig(subnet, "VpcId")]})


def _security_group(aws: Aws, group: dict) -> CloudResource:
    name = dig(group, "GroupName") or group["GroupId"]
    return CloudResource(
        "aws:ec2:SecurityGroup", name, key=group["GroupId"], tags=group.get("Tags"),
        ids={"group_id": group["GroupId"], "group_name": name, "vpc_id": dig(group, "VpcId")},
        props={"description": dig(group, "Description"),
               "ingress_rule_count": len(rows(group, "IpPermissions")),
               "egress_rule_count": len(rows(group, "IpPermissionsEgress"))},
        auto_created=name == "default", uses={"vpc_ids": [dig(group, "VpcId")]})


def _roles(aws: Aws) -> Iterator[CloudResource]:
    roles = rows(aws.call("iam", "list-roles"), "Roles")
    # list-roles has neither tags nor instance profiles.
    details: dict[str, dict] = {}
    try:
        answer = aws.call("iam", "get-account-authorization-details", "--filter", "Role")
        details = {dig(d, "Arn"): d for d in rows(answer, "RoleDetailList")}
    except SessionError:
        raise
    except CliError as exc:
        aws.warn(f"IAM roles were imported without tags or instance profiles ({exc}).")

    def build(role: dict) -> CloudResource:
        detail = details.get(dig(role, "Arn"), {})
        return CloudResource(
            "aws:iam:Role", role["RoleName"], tags=detail.get("Tags"),
            ids={"arn": dig(role, "Arn"), "role_id": dig(role, "RoleId"),
                 "instance_profile_arns": _ids(detail, "InstanceProfileList", "Arn")},
            props=pick(role, path="Path", create_date="CreateDate"),
            auto_created=dig(role, "Path").startswith("/aws-service-role/"))
    yield from aws.each(roles, build)


def _secret(aws: Aws, secret: dict) -> CloudResource:
    return CloudResource(
        "aws:secretsmanager:Secret", secret["Name"], tags=secret.get("Tags"),
        ids={"arn": dig(secret, "ARN")},
        props=pick(secret, description="Description", last_changed="LastChangedDate"),
        auto_created=bool(secret.get("OwningService")), uses={"kms_key_arn": dig(secret, "KmsKeyId")})


def _parameter(aws: Aws, param: dict) -> CloudResource:
    name = param["Name"]
    arn = dig(param, "ARN") or aws.arn("ssm", f"parameter/{name.lstrip('/')}")
    return CloudResource(
        "aws:ssm:Parameter", name, tags=aws.tags(arn), ids={"arn": arn},
        props=pick(param, type="Type", tier="Tier", last_modified="LastModifiedDate",
                   version="Version"))


def _zone(aws: Aws, zone: dict) -> CloudResource:
    zone_id = last_part(zone["Id"])
    arn = f"arn:{aws.partition}:route53:::hostedzone/{zone_id}"
    return CloudResource(
        "aws:route53:HostedZone", _dns(zone["Name"]), key=zone_id, tags=aws.tags(arn, _GLOBAL_TAGS),
        ids={"zone_id": zone_id, "arn": arn},
        props={"private_zone": dig(zone, "Config.PrivateZone", False),
               "record_count": dig(zone, "ResourceRecordSetCount", 0)})


_GLOBAL_TAGS = "us-east-1"             # where the tagging API keeps CloudFront and Route 53
_LINKABLE_RECORDS = ("A", "AAAA", "CNAME")


def _dns(name: str) -> str:
    return name.replace("\\052", "*").rstrip(".").lower()


def _records(aws: Aws) -> Iterator[CloudResource]:
    for zone in _list("route53 list-hosted-zones", "HostedZones", _zone)(aws):
        env = environment_for(tag_map(zone.tags), zone.name)

        def build(record: dict) -> CloudResource | None:
            if record.get("Type") not in _LINKABLE_RECORDS:
                return None
            name, alias = _dns(record["Name"]), _dns(dig(record, "AliasTarget.DNSName"))
            targets = [alias] if alias else _ids(record, "ResourceRecords", "Value")
            return CloudResource(
                f"aws:route53:RecordSet:{record['Type']}", name, fallback_env=env,
                key="|".join((zone.key, name, record["Type"], dig(record, "SetIdentifier"))),
                ids={"dns_name": name, "values": targets, "zone_id": zone.key},
                props={"record_type": record["Type"], "ttl": dig(record, "TTL", 0),
                       "alias": bool(alias)},
                uses={"record_targets": targets})

        with aws.guard():
            check_argument(zone.key, "hosted zone", aws.cli)
            answer = aws.call("route53", "list-resource-record-sets", "--hosted-zone-id", zone.key)
            yield from aws.each(rows(answer, "ResourceRecordSets"), build)


def _distribution(aws: Aws, dist: dict) -> CloudResource:
    arn = dig(dist, "ARN")
    return CloudResource(
        "aws:cloudfront:Distribution", dig(dist, "DomainName") or dist["Id"],
        tags=aws.tags(arn, _GLOBAL_TAGS),
        ids={"id": dist["Id"], "arn": arn, "domain_name": dig(dist, "DomainName"),
             "hostnames": [dig(dist, "DomainName"), *dig(dist, "Aliases.Items", [])]},
        props=pick(dist, status="Status", enabled="Enabled", price_class="PriceClass"),
        uses={"origins": _ids(dist, "Origins.Items", "DomainName")})


def _rest_api(aws: Aws, api: dict) -> CloudResource:
    return CloudResource(
        "aws:apigateway:RestApi", dig(api, "name") or api["id"], key=api["id"], tags=api.get("tags"),
        ids={"id": api["id"], "hostnames": [f"{api['id']}.execute-api.{aws.region}.amazonaws.com"]},
        props=pick(api, endpoint_configuration="endpointConfiguration", created_date="createdDate"))


def _http_api(aws: Aws, api: dict) -> CloudResource:
    return CloudResource(
        "aws:apigatewayv2:Api", dig(api, "Name") or api["ApiId"], key=api["ApiId"],
        tags=api.get("Tags"), ids={"id": api["ApiId"], "api_endpoint": dig(api, "ApiEndpoint")},
        props=pick(api, protocol_type="ProtocolType"))


def _scaling_group(aws: Aws, group: dict) -> CloudResource:
    template = (dig(group, "LaunchTemplate", None)
                or dig(group, "MixedInstancesPolicy.LaunchTemplate.LaunchTemplateSpecification", {}))
    return CloudResource(
        "aws:autoscaling:Group", group["AutoScalingGroupName"], tags=group.get("Tags"),
        ids={"arn": dig(group, "AutoScalingGroupARN")},
        props=pick(group, desired="DesiredCapacity", min="MinSize", max="MaxSize",
                   vpc_zone_identifier="VPCZoneIdentifier")
        | {"launch_template": dig(template, "LaunchTemplateName")},
        uses={"launch_template_id": dig(template, "LaunchTemplateId"),
              "subnet_ids": [s for s in dig(group, "VPCZoneIdentifier").split(",") if s]})


def _launch_template(aws: Aws, template: dict) -> CloudResource:
    template_id = template["LaunchTemplateId"]
    return CloudResource(
        "aws:ec2:LaunchTemplate", dig(template, "LaunchTemplateName") or template_id,
        ids={"id": template_id, "launch_template_id": template_id}, tags=template.get("Tags"),
        props=pick(template, default_version="DefaultVersionNumber",
                   latest_version="LatestVersionNumber"))


def _volume(aws: Aws, volume: dict) -> CloudResource:
    attached = _ids(volume, "Attachments", "InstanceId")
    return CloudResource(
        "aws:ec2:Volume", _name_tag(volume.get("Tags"), volume["VolumeId"]), key=volume["VolumeId"],
        tags=volume.get("Tags"),
        ids={"volume_id": volume["VolumeId"], "attached_instance": attached[0] if attached else ""},
        props=pick(volume, size_gb="Size", volume_type="VolumeType", state="State",
                   encrypted="Encrypted", availability_zone="AvailabilityZone"),
        uses={"kms_key_arn": dig(volume, "KmsKeyId")})


def _cache_cluster(aws: Aws, cluster: dict) -> CloudResource:
    arn, group = dig(cluster, "ARN"), dig(cluster, "ReplicationGroupId")
    nodes = [dig(n, "Endpoint.Address") for n in rows(cluster, "CacheNodes")]
    return CloudResource(
        "aws:elasticache:CacheCluster", cluster["CacheClusterId"], tags=aws.tags(arn),
        ids={"arn": arn, "endpoint": dig(cluster, "ConfigurationEndpoint.Address")
             or next(iter(nodes), ""), "hostnames": [n for n in nodes if n]},
        props=pick(cluster, engine="Engine", engine_version="EngineVersion",
                   node_type="CacheNodeType", num_nodes="NumCacheNodes", status="CacheClusterStatus"),
        auto_created=bool(group),
        uses={"security_group_ids": _ids(cluster, "SecurityGroups", "SecurityGroupId"),
              "replication_group_arn": aws.arn("elasticache", f"replicationgroup:{group}")
              if group else ""})


def _replication_group(aws: Aws, group: dict) -> CloudResource:
    # Only a group in cluster mode has a ConfigurationEndpoint.
    hosts = [dig(n, f"{e}.Address") for n in rows(group, "NodeGroups")
             for e in ("PrimaryEndpoint", "ReaderEndpoint")]
    hosts = [h for h in (dig(group, "ConfigurationEndpoint.Address"), *hosts) if h]
    return CloudResource(
        "aws:elasticache:ReplicationGroup", group["ReplicationGroupId"],
        tags=aws.tags(dig(group, "ARN")),
        ids={"arn": dig(group, "ARN"), "endpoint": hosts[0] if hosts else "", "hostnames": hosts},
        props=pick(group, description="Description", status="Status",
                   cluster_enabled="ClusterEnabled"),
        uses={"kms_key_arn": dig(group, "KmsKeyId")})


def _log_group(aws: Aws, group: dict) -> CloudResource:
    arn = dig(group, "arn").removesuffix(":*")
    return CloudResource(
        "aws:logs:LogGroup", group["logGroupName"], ids={"arn": arn}, tags=aws.tags(arn),
        props=pick(group, retention_days="retentionInDays", stored_bytes="storedBytes"),
        auto_created=group["logGroupName"].startswith("/aws/"),
        uses={"kms_key_arn": dig(group, "kmsKeyId")})


def _alarms(aws: Aws) -> Iterator[CloudResource]:
    # Without --alarm-types only metric alarms come back.
    answer = aws.call("cloudwatch", "describe-alarms", "--alarm-types", "MetricAlarm", "CompositeAlarm")

    def build(alarm: dict) -> CloudResource:
        return CloudResource(
            "aws:cloudwatch:Alarm", alarm["AlarmName"], tags=aws.tags(dig(alarm, "AlarmArn")),
            ids={"arn": dig(alarm, "AlarmArn")},
            props=pick(alarm, state="StateValue", metric_name="MetricName", namespace="Namespace",
                       threshold="Threshold", comparison="ComparisonOperator",
                       actions_enabled="ActionsEnabled"))
    yield from aws.each([*rows(answer, "MetricAlarms"), *rows(answer, "CompositeAlarms")], build)


def _rules(aws: Aws) -> Iterator[CloudResource]:
    buses = ["default"]
    with aws.guard():
        found = _ids(aws.call("events", "list-event-buses"), "EventBuses", "Name")
        buses = found or buses

    def build(rule: dict) -> CloudResource:
        return CloudResource(
            "aws:events:Rule", rule["Name"], key=dig(rule, "Arn"), tags=aws.tags(dig(rule, "Arn")),
            ids={"arn": dig(rule, "Arn"), "event_bus": dig(rule, "EventBusName")},
            props=pick(rule, state="State", schedule_expression="ScheduleExpression",
                       event_pattern="EventPattern"),
            auto_created=bool(rule.get("ManagedBy")), uses={"role_arn": dig(rule, "RoleArn")})

    for bus in buses:
        with aws.guard():
            check_argument(bus, "event bus", aws.cli)
            answer = aws.call("events", "list-rules", "--event-bus-name", bus)
            yield from aws.each(rows(answer, "Rules"), build)


def _state_machine(aws: Aws, machine: dict) -> CloudResource:
    arn = dig(machine, "stateMachineArn")
    return CloudResource("aws:states:StateMachine", machine["name"], ids={"arn": arn},
                         tags=aws.tags(arn), props=pick(machine, type="type",
                                                        creation_date="creationDate"))


def _keys(aws: Aws) -> Iterator[CloudResource]:
    keys = rows(aws.call("kms", "list-keys"), "Keys")
    aliases: dict[str, list[str]] = {}
    with aws.guard():
        for alias in rows(aws.call("kms", "list-aliases"), "Aliases"):
            aliases.setdefault(dig(alias, "TargetKeyId"), []).append(dig(alias, "AliasName"))

    def build(key: dict) -> CloudResource:
        key_id, arn = key["KeyId"], dig(key, "KeyArn")
        names = sorted(aliases.get(key_id, []))
        return CloudResource(
            "aws:kms:Key", names[0].removeprefix("alias/") if names else key_id, key=key_id,
            ids={"key_id": key_id, "arn": arn, "aliases": names}, tags=aws.tags(arn),
            auto_created=any(n.startswith("alias/aws/") for n in names))
    yield from aws.each(keys, build)


def _certificate(aws: Aws, cert: dict) -> CloudResource:
    arn = cert["CertificateArn"]
    return CloudResource(
        "aws:acm:Certificate", dig(cert, "DomainName") or arn, key=arn, tags=aws.tags(arn),
        ids={"arn": arn, "domain_name": dig(cert, "DomainName")},
        props=pick(cert, status="Status", type="Type", in_use="InUse"))


# Without this, list-certificates silently leaves out EC and larger RSA keys.
_ALL_KEY_TYPES = ("keyTypes=RSA_1024,RSA_2048,RSA_3072,RSA_4096,"
                  "EC_prime256v1,EC_secp384r1,EC_secp521r1")


def _user_pools(aws: Aws) -> Iterator[CloudResource]:
    # The CLI insists on --max-results (60 at most), and then stops after one page.
    for pools in _pages(aws, "cognito-idp list-user-pools --max-results 60", "UserPools",
                        "--next-token", "NextToken"):
        yield from aws.each(pools, lambda pool: _user_pool(aws, pool))


def _user_pool(aws: Aws, pool: dict) -> CloudResource:
    arn = aws.arn("cognito-idp", f"userpool/{pool['Id']}")
    return CloudResource(
        "aws:cognito:UserPool", dig(pool, "Name") or pool["Id"], key=pool["Id"], tags=aws.tags(arn),
        ids={"id": pool["Id"], "arn": arn},
        props=pick(pool, creation_date="CreationDate", last_modified_date="LastModifiedDate"))


def _streams(aws: Aws) -> Iterator[CloudResource]:
    def build(name: str) -> CloudResource:
        arn = aws.arn("kinesis", f"stream/{name}")
        return CloudResource("aws:kinesis:Stream", name, ids={"arn": arn}, tags=aws.tags(arn))
    yield from aws.each(dig(aws.call("kinesis", "list-streams"), "StreamNames", []), build)


def _domains(aws: Aws) -> Iterator[CloudResource]:
    names = _ids(aws.call("opensearch", "list-domain-names"), "DomainNames", "DomainName")
    for start in range(0, len(names), 5):            # describe-domains takes at most five
        chunk = names[start:start + 5]
        with aws.guard():
            for name in chunk:
                check_argument(name, "domain", aws.cli)
            answer = aws.call("opensearch", "describe-domains", "--domain-names", *chunk)
            details = {dig(d, "DomainName"): d for d in rows(answer, "DomainStatusList")}

            def build(name: str) -> CloudResource:
                d = details.get(name, {})
                hosts = [dig(d, "Endpoint"), *dig(d, "Endpoints", {}).values()]
                hosts = [h for h in hosts if h]
                return CloudResource(
                    "aws:opensearch:Domain", name, tags=aws.tags(dig(d, "ARN")),
                    ids={"arn": dig(d, "ARN"), "endpoint": hosts[0] if hosts else ""},
                    props=pick(d, engine_version="EngineVersion",
                               instance_count="ClusterConfig.InstanceCount"),
                    uses={"security_group_ids": dig(d, "VPCOptions.SecurityGroupIds", []),
                          "subnet_ids": dig(d, "VPCOptions.SubnetIds", [])})
            yield from aws.each(chunk, build)


def _warehouse(aws: Aws, cluster: dict) -> CloudResource:
    name = cluster["ClusterIdentifier"]
    return CloudResource(
        "aws:redshift:Cluster", name, tags=cluster.get("Tags"),
        ids={"arn": aws.arn("redshift", f"cluster:{name}"), "vpc_id": dig(cluster, "VpcId"),
             "endpoint": dig(cluster, "Endpoint.Address")},
        props=pick(cluster, node_type="NodeType", status="ClusterStatus", num_nodes="NumberOfNodes",
                   encrypted="Encrypted"),
        uses={"security_group_ids": _ids(cluster, "VpcSecurityGroups", "VpcSecurityGroupId"),
              "kms_key_arn": dig(cluster, "KmsKeyId")})


def _web_acls(scope: str) -> Callable[[Aws], Iterator[CloudResource]]:
    region = "us-east-1" if scope == "CLOUDFRONT" else None      # the only place it answers

    def load(aws: Aws) -> Iterator[CloudResource]:
        def build(acl: dict) -> CloudResource:
            arn = dig(acl, "ARN")
            return CloudResource("aws:wafv2:WebACL", acl["Name"], key=arn, tags=aws.tags(arn, region),
                                 ids={"arn": arn, "id": dig(acl, "Id")}, props={"scope": scope})
        for acls in _pages(aws, f"wafv2 list-web-acls --scope {scope} --limit 100", "WebACLs",
                           "--next-marker", "NextMarker", region):
            yield from aws.each(acls, build)
    return load


SERVICES: dict[str, tuple[Listing, ...]] = {
    "rds": (
        Listing(("aws:rds:DBCluster",),
                _list("rds describe-db-clusters", "DBClusters", _db_cluster)),
        Listing(("aws:rds:DBInstance",),
                _list("rds describe-db-instances", "DBInstances", _db_instance))),
    "ec2": (Listing(("aws:ec2:Instance",), _instances),),
    "s3": (Listing(("aws:s3:Bucket",), _buckets, everywhere=True),),
    "eks": (Listing(("aws:eks:Cluster",), _eks),),
    "lambda": (Listing(("aws:lambda:Function",),
                       _list("lambda list-functions", "Functions", _function)),),
    "elb": (
        Listing(("aws:elbv2:LoadBalancer",),
                _list("elbv2 describe-load-balancers", "LoadBalancers", _load_balancer)),
        Listing(("aws:elb:LoadBalancer",),
                _list("elb describe-load-balancers", "LoadBalancerDescriptions",
                      _classic_load_balancer))),
    "ecs": (Listing(("aws:ecs:Cluster",), _ecs_clusters),
            Listing(("aws:ecs:Service",), _ecs_services)),
    "sqs": (Listing(("aws:sqs:Queue",), _queues),),
    "sns": (Listing(("aws:sns:Topic",), _list("sns list-topics", "Topics", _topic)),),
    "dynamodb": (Listing(("aws:dynamodb:Table",), _tables),),
    "vpc": (Listing(("aws:ec2:VPC",), _list("ec2 describe-vpcs", "Vpcs", _vpc)),),
    "subnet": (Listing(("aws:ec2:Subnet",), _list("ec2 describe-subnets", "Subnets", _subnet)),),
    "sg": (Listing(("aws:ec2:SecurityGroup",),
                   _list("ec2 describe-security-groups", "SecurityGroups", _security_group)),),
    "iam": (Listing(("aws:iam:Role",), _roles, everywhere=True),),
    "secrets": (
        Listing(("aws:secretsmanager:Secret",),
                _list("secretsmanager list-secrets", "SecretList", _secret)),
        Listing(("aws:ssm:Parameter",),
                _list("ssm describe-parameters", "Parameters", _parameter))),
    "route53": (
        Listing(("aws:route53:HostedZone",),
                _list("route53 list-hosted-zones", "HostedZones", _zone), everywhere=True),
        Listing(tuple(f"aws:route53:RecordSet:{t}" for t in _LINKABLE_RECORDS), _records,
                everywhere=True)),
    "cloudfront": (Listing(("aws:cloudfront:Distribution",),
                           _list("cloudfront list-distributions", "DistributionList.Items",
                                 _distribution), everywhere=True),),
    "apigateway": (
        Listing(("aws:apigateway:RestApi",), _list("apigateway get-rest-apis", "items", _rest_api)),
        Listing(("aws:apigatewayv2:Api",), _list("apigatewayv2 get-apis", "Items", _http_api))),
    "asg": (
        Listing(("aws:autoscaling:Group",),
                _list("autoscaling describe-auto-scaling-groups", "AutoScalingGroups",
                      _scaling_group)),
        Listing(("aws:ec2:LaunchTemplate",),
                _list("ec2 describe-launch-templates", "LaunchTemplates", _launch_template))),
    "ebs": (Listing(("aws:ec2:Volume",), _list("ec2 describe-volumes", "Volumes", _volume)),),
    "elasticache": (
        Listing(("aws:elasticache:CacheCluster",),
                _list("elasticache describe-cache-clusters --show-cache-node-info", "CacheClusters",
                      _cache_cluster)),
        Listing(("aws:elasticache:ReplicationGroup",),
                _list("elasticache describe-replication-groups", "ReplicationGroups",
                      _replication_group))),
    "logs": (Listing(("aws:logs:LogGroup",),
                     _list("logs describe-log-groups", "logGroups", _log_group)),),
    "alarms": (Listing(("aws:cloudwatch:Alarm",), _alarms),),
    "events": (Listing(("aws:events:Rule",), _rules),),
    "stepfunctions": (Listing(("aws:states:StateMachine",),
                              _list("stepfunctions list-state-machines", "stateMachines",
                                    _state_machine)),),
    "kms": (Listing(("aws:kms:Key",), _keys),),
    "acm": (Listing(("aws:acm:Certificate",),
                    _list(f"acm list-certificates --includes {_ALL_KEY_TYPES}",
                          "CertificateSummaryList", _certificate)),),
    "cognito": (Listing(("aws:cognito:UserPool",), _user_pools),),
    "kinesis": (Listing(("aws:kinesis:Stream",), _streams),),
    "opensearch": (Listing(("aws:opensearch:Domain",), _domains),),
    "redshift": (Listing(("aws:redshift:Cluster",),
                         _list("redshift describe-clusters", "Clusters", _warehouse)),),
    "waf": (Listing(("aws:wafv2:WebACL",), _web_acls("REGIONAL")),
            Listing(("aws:wafv2:WebACL",), _web_acls("CLOUDFRONT"), everywhere=True)),
}
