"""CloudFormation template extractor.

CloudFormation templates are YAML or JSON dicts with a top-level `Resources`
section mapping logical names → resource definitions:

  Resources:
    PaymentsDb:
      Type: AWS::RDS::DBInstance
      Properties:
        DBInstanceIdentifier: payments-prod
        Tags:
          - Key: Environment
            Value: production

We emit:
  * one ExtractedResource per Resources entry, kind = "tf:<aws_type>"
    (we reuse the tf: prefix so cross-format detection joins with
    Terraform-defined resources).
  * Tags become entities + env-from-tags inference.
  * `Ref` and `Fn::GetAtt` references become DEPENDS_ON edges (best-effort).

YAML CFN uses short-form intrinsics (`!Ref`, `!GetAtt`, `!Sub`); the loader turns
them into the same {"Ref": ...} objects JSON templates use, so both are read alike.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from engram.extractors.base import (
    BaseExtractor,
    ExtractedEdge,
    ExtractedEntity,
    ExtractedResource,
    ExtractionResult,
    TolerantLoader,
    as_dict,
    as_list,
    best_environment,
    environment_from_name,
    environment_from_tags,
    load_yaml_documents,
)
from engram.redact import redact_value


# AWS::Service::Resource → tf:aws_resource_kind (so cross-format hits Terraform).
_TYPE_PREFIX_MAP = {
    "AWS::RDS::DBInstance":              "tf:aws_db_instance",
    "AWS::RDS::DBCluster":               "tf:aws_rds_cluster",
    "AWS::EC2::Instance":                "tf:aws_instance",
    "AWS::EC2::Volume":                  "tf:aws_ebs_volume",
    "AWS::EC2::VPC":                     "tf:aws_vpc",
    "AWS::EC2::Subnet":                  "tf:aws_subnet",
    "AWS::EC2::SecurityGroup":           "tf:aws_security_group",
    "AWS::Lambda::Function":             "tf:aws_lambda_function",
    "AWS::S3::Bucket":                   "tf:aws_s3_bucket",
    "AWS::ECS::Cluster":                 "tf:aws_ecs_cluster",
    "AWS::ECS::Service":                 "tf:aws_ecs_service",
    "AWS::ECS::TaskDefinition":          "tf:aws_ecs_task_definition",
    "AWS::EKS::Cluster":                 "tf:aws_eks_cluster",
    "AWS::IAM::Role":                    "tf:aws_iam_role",
    "AWS::IAM::Policy":                  "tf:aws_iam_policy",
    "AWS::SecretsManager::Secret":       "tf:aws_secretsmanager_secret",
    "AWS::SSM::Parameter":               "tf:aws_ssm_parameter",
    "AWS::Route53::HostedZone":          "tf:aws_route53_zone",
    "AWS::CloudFront::Distribution":     "tf:aws_cloudfront_distribution",
    "AWS::ApiGateway::RestApi":          "tf:aws_api_gateway_rest_api",
    "AWS::ApiGatewayV2::Api":            "tf:aws_apigatewayv2_api",
    "AWS::AutoScaling::AutoScalingGroup": "tf:aws_autoscaling_group",
    "AWS::AutoScaling::LaunchConfiguration": "tf:aws_launch_configuration",
    "AWS::EC2::LaunchTemplate":          "tf:aws_launch_template",
    "AWS::ElastiCache::CacheCluster":    "tf:aws_elasticache_cluster",
    "AWS::ElastiCache::ReplicationGroup": "tf:aws_elasticache_replication_group",
    "AWS::Logs::LogGroup":               "tf:aws_cloudwatch_log_group",
    "AWS::CloudWatch::Alarm":            "tf:aws_cloudwatch_metric_alarm",
    "AWS::Events::Rule":                 "tf:aws_cloudwatch_event_rule",
    "AWS::StepFunctions::StateMachine":  "tf:aws_sfn_state_machine",
    "AWS::KMS::Key":                     "tf:aws_kms_key",
    "AWS::CertificateManager::Certificate": "tf:aws_acm_certificate",
    "AWS::Cognito::UserPool":            "tf:aws_cognito_user_pool",
    "AWS::Kinesis::Stream":              "tf:aws_kinesis_stream",
    "AWS::OpenSearchService::Domain":    "tf:aws_opensearch_domain",
    "AWS::Redshift::Cluster":            "tf:aws_redshift_cluster",
    "AWS::WAFv2::WebACL":                "tf:aws_wafv2_web_acl",
    "AWS::DynamoDB::Table":              "tf:aws_dynamodb_table",
    "AWS::SQS::Queue":                   "tf:aws_sqs_queue",
    "AWS::SNS::Topic":                   "tf:aws_sns_topic",
    "AWS::ElasticLoadBalancingV2::LoadBalancer": "tf:aws_lb",
    "AWS::ElasticLoadBalancingV2::TargetGroup":  "tf:aws_lb_target_group",
}


_SUB_RE = re.compile(r"\$\{([A-Za-z0-9]+)(?:\.[\w.]+)?\}")


class CloudFormationExtractor(BaseExtractor):
    """Parse a CloudFormation template (YAML or JSON)."""

    def extract(self, path: Path, content: str) -> ExtractionResult:
        result = ExtractionResult(file_path=str(path))
        result.technologies.append("cloudformation")
        result.technologies.append("aws")

        template = _parse_template(content)
        resources = as_dict(template.get("Resources"))
        params = {
            str(k): str(v["Default"]) for k, v in as_dict(template.get("Parameters")).items()
            if isinstance(v, dict) and isinstance(v.get("Default"), (str, int))
            and str(v.get("NoEcho", "")).lower() != "true" and redact_value(str(k), str(v["Default"])) == str(v["Default"])
        }

        identity: dict[str, tuple[str, str]] = {}   # logical id -> (kind, name)
        for logical_id, res_def in resources.items():
            if not isinstance(res_def, dict) or not isinstance(res_def.get("Type"), str):
                continue
            logical_id, cfn_type = str(logical_id), res_def["Type"]
            kind = _TYPE_PREFIX_MAP.get(cfn_type, f"cfn:{cfn_type}")
            properties = as_dict(res_def.get("Properties"))
            tags = _tags_to_dict(properties.get("Tags"), params)
            named = _text(properties.get(_NAME_PROPS.get(cfn_type, "")), params) or tags.get("Name", "")
            # A name that still has ${} in it depends on the stack, so the logical
            # id identifies the resource instead.
            has_name_prop = _NAME_PROPS.get(cfn_type) in properties
            name = named if has_name_prop and named and "${" not in named else logical_id
            identity[logical_id] = (kind, name)

            env, source = best_environment(
                environment_from_tags(tags), environment_from_name(named),
                environment_from_name(name))
            props: dict[str, Any] = {
                "logical_id": logical_id,
                "cfn_type": cfn_type,
                **_capture_useful_props(cfn_type, properties, params),
            }
            if named:
                props["cloud_name"] = named
            result.resources.append(ExtractedResource(
                name=name, kind=kind, environment=env, environment_source=source,
                properties=props,
                context_snippet=f"CloudFormation {cfn_type} '{logical_id}' in {path.name}",
            ))
            for k, v in tags.items():
                result.entities.append(ExtractedEntity(
                    name=k, entity_type="tag", value=v, owner=logical_id,
                    context_snippet=f"tag on {logical_id}",
                ))

        for logical_id, (kind, name) in identity.items():
            res_def = resources[logical_id]
            depends = res_def.get("DependsOn")
            found = [(d, "cfn_dependson") for d in ([depends] if isinstance(depends, str) else as_list(depends))]
            found += _references(res_def.get("Properties"))
            for target_id, via in dict.fromkeys((str(t), v) for t, v in found):
                if target_id != logical_id and target_id in identity:
                    target_kind, target_name = identity[target_id]
                    result.edges.append(ExtractedEdge(
                        source_name=name, source_kind="resource", source_type=kind,
                        target_name=target_name, target_kind="resource", target_type=target_kind,
                        rel_type="DEPENDS_ON", properties={"via": via},
                    ))
        return result


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _CfnLoader(TolerantLoader):
    """Reads `!Ref X` as {"Ref": "X"} and `!GetAtt A.B` as {"Fn::GetAtt": ["A", "B"]}."""


def _construct_intrinsic(loader: Any, suffix: str, node: Any) -> dict[str, Any]:
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
        if suffix == "GetAtt":
            value = value.split(".", 1)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return {suffix if suffix in ("Ref", "Condition") else f"Fn::{suffix}": value}


_CfnLoader.add_multi_constructor("!", _construct_intrinsic)


def _parse_template(content: str) -> dict:
    """Parse a JSON or YAML CloudFormation template."""
    if content.lstrip().startswith("{"):
        try:
            return as_dict(json.loads(content))
        except (ValueError, RecursionError):
            pass
    return as_dict(next((d for d in load_yaml_documents(content, _CfnLoader) if d), None))


def _references(node: Any) -> list[tuple[str, str]]:
    """(logical id, how) for every Ref, GetAtt and Sub below node."""
    out: list[tuple[str, str]] = []
    stack = [node]
    for _ in range(20_000):
        if not stack:
            break
        cur = stack.pop()
        if isinstance(cur, list):
            stack.extend(reversed(cur))
        elif isinstance(cur, dict):
            if isinstance(ref := cur.get("Ref"), str):
                out.append((ref, "cfn_ref"))
            attr = cur.get("Fn::GetAtt")
            if isinstance(attr, str):
                out.append((attr.split(".")[0], "cfn_getatt"))
            elif attr and isinstance(attr, list):
                out.append((str(attr[0]), "cfn_getatt"))
            sub = cur.get("Fn::Sub")
            if text := sub if isinstance(sub, str) else sub[0] if sub and isinstance(sub, list) else "":
                out += [(name, "cfn_sub") for name in _SUB_RE.findall(str(text))]
            stack.extend(reversed(list(cur.values())))
    return out


def _text(value: Any, params: dict[str, str]) -> str:
    """A property as text. Parameters with a default are filled in, anything
    else keeps its `${}` form."""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (str, int, float)):
        return str(value)
    if not isinstance(value, dict):
        return ""
    if isinstance(ref := value.get("Ref"), str):
        return params.get(ref, f"${{{ref}}}")
    sub = value.get("Fn::Sub")
    if isinstance(sub, str):
        return _SUB_RE.sub(lambda m: params.get(m[1], m[0]), sub)
    join = value.get("Fn::Join")
    if isinstance(join, list) and len(join) == 2 and isinstance(join[1], list):
        return str(join[0]).join(_text(part, params) for part in join[1])
    return ""


def _tags_to_dict(tags: Any, params: dict[str, str]) -> dict[str, str]:
    """Tags are a list of {Key, Value} dicts, or a plain map in SAM."""
    if isinstance(tags, dict):
        return {str(k): _text(v, params) for k, v in tags.items()}
    return {str(t["Key"]): _text(t.get("Value"), params)
            for t in as_list(tags) if isinstance(t, dict) and t.get("Key")}


# Per-type name properties (CFN doesn't have a universal "name" field).
_NAME_PROPS = {
    "AWS::RDS::DBInstance":              "DBInstanceIdentifier",
    "AWS::RDS::DBCluster":               "DBClusterIdentifier",
    "AWS::Lambda::Function":             "FunctionName",
    "AWS::S3::Bucket":                   "BucketName",
    "AWS::ECS::Cluster":                 "ClusterName",
    "AWS::ECS::Service":                 "ServiceName",
    "AWS::EKS::Cluster":                 "Name",
    "AWS::IAM::Role":                    "RoleName",
    "AWS::IAM::Policy":                  "PolicyName",
    "AWS::DynamoDB::Table":              "TableName",
    "AWS::SQS::Queue":                   "QueueName",
    "AWS::SNS::Topic":                   "TopicName",
    "AWS::SecretsManager::Secret":       "Name",
    "AWS::Logs::LogGroup":               "LogGroupName",
    "AWS::CloudWatch::Alarm":            "AlarmName",
    "AWS::Events::Rule":                 "Name",
    "AWS::StepFunctions::StateMachine":  "StateMachineName",
    "AWS::AutoScaling::AutoScalingGroup": "AutoScalingGroupName",
    "AWS::Route53::HostedZone":          "Name",
    "AWS::ElastiCache::ReplicationGroup": "ReplicationGroupId",
    "AWS::ElastiCache::CacheCluster":    "ClusterName",
    "AWS::ElasticLoadBalancingV2::LoadBalancer": "Name",
    "AWS::ElasticLoadBalancingV2::TargetGroup":  "Name",
    "AWS::Kinesis::Stream":              "Name",
    "AWS::Redshift::Cluster":            "ClusterIdentifier",
    "AWS::OpenSearchService::Domain":    "DomainName",
    "AWS::Serverless::Function":         "FunctionName",
}


# Per-type "useful properties" capture — keep the noise low.
def _capture_useful_props(cfn_type: str, props: dict, params: dict[str, str]) -> dict:
    """Pull the 3-5 most important properties per CFN type."""
    keep_keys = {
        "AWS::RDS::DBInstance": ("Engine", "DBInstanceClass", "MultiAZ", "Encrypted"),
        "AWS::EC2::Instance": ("InstanceType", "ImageId", "SubnetId"),
        "AWS::Lambda::Function": ("Runtime", "Handler", "MemorySize", "Timeout"),
        "AWS::S3::Bucket": ("VersioningConfiguration", "BucketEncryption"),
        "AWS::DynamoDB::Table": ("BillingMode", "TableName"),
        "AWS::IAM::Role": ("RoleName", "Path"),
    }
    keys = keep_keys.get(cfn_type, ())
    return {k: _text(props[k], params) if isinstance(props[k], dict) and len(props[k]) == 1 else props[k]
            for k in keys if k in props}
