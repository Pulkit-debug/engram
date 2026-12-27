"""End to end: real `engram` commands against stand-in provider CLIs.

tests/_fake_cloud.py puts `aws`, `gcloud`, `bq`, `az` and `kubectl` on PATH. They
reject any command line the real ones would reject. No live account is involved.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

import _fake_cloud as fake
import pytest
from click.testing import CliRunner

from engram.cli import cli
from engram.cloud import common
from engram.cloud.aws_import import SERVICES as AWS
from engram.cloud.azure_import import SERVICES as AZURE
from engram.cloud.gcp_import import SERVICES as GCP
from engram.cloud.kubectl_import import KINDS as K8S

DB = "payments-prod.c9akciq32rgz.us-east-1.rds.amazonaws.com"
DENIED = {"code": 254, "stderr": "\nAn error occurred (AccessDenied) when calling the X operation: "
                                 "User is not authorized [user@example.com]\n"}


class Cloud:
    """The stand-in clouds, and an engram that talks to them."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.state = fake.company()
        self.log = root / "log.jsonl"
        fake.install(root / "bin")
        for name in ("home", "repo"):
            (root / name).mkdir()

    @property
    def env(self) -> dict[str, str | None]:
        home = str(self.root / "home")
        return {
            "HOME": home, "USERPROFILE": home, "ENGRAM_DATA_DIR": str(self.root / "db"),
            "PATH": str(self.root / "bin") + os.pathsep + os.environ["PATH"],
            "FAKE_CLOUD_STATE": str(self.root / "state.json"), "FAKE_CLOUD_LOG": str(self.log),
            "AWS_REGION": None, "AWS_DEFAULT_REGION": None, "AWS_PROFILE": None,
        }

    def run(self, *args: str, exit_code: int | None = 0, **env: str) -> str:
        (self.root / "state.json").write_text(json.dumps(self.state), encoding="utf-8")
        result = CliRunner().invoke(cli, list(args), env={**self.env, **env})
        if exit_code is not None:
            assert result.exit_code == exit_code, f"{args}: {result.output}\n{result.exception!r}"
        return result.output

    def rows(self, sql: str, *args) -> list[tuple]:
        conn = sqlite3.connect(self.root / "db" / "engram.db")
        try:
            return conn.execute(sql, args).fetchall()
        finally:
            conn.close()

    def names(self, kind: str) -> list[str]:
        return [r[0] for r in self.rows("SELECT name FROM resource WHERE kind = ? ORDER BY name", kind)]

    def props(self, kind: str, name: str) -> dict:
        return json.loads(self.rows("SELECT properties FROM resource WHERE kind = ? AND name = ?",
                                    kind, name)[0][0])

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def aws(self, region: str = "us-east-1", account: str = fake.ACCOUNT) -> dict:
        return self.state["aws"]["accounts"][account][region]

    def write(self, name: str, text: str) -> str:
        path = self.root / "repo" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return str(path)

    def index(self) -> None:
        self.run("index", "--path", str(self.root / "repo"))

    def links(self) -> set[tuple[str, str]]:
        """(variable, resource name) of every inferred link."""
        return {(json.loads(p)["via_entity"], name) for p, name in self.rows(
            "SELECT e.properties, r.name FROM edge e JOIN resource r ON r.uid = e.dst_id "
            "WHERE e.properties LIKE '%\"inferred_from\": \"value_match\"%'")}


@pytest.fixture()
def cloud(tmp_path, monkeypatch) -> Cloud:
    monkeypatch.setattr(common, "_RETRY_DELAYS_S", (0.0, 0.0))
    return Cloud(tmp_path)


@pytest.fixture(scope="module")
def company(tmp_path_factory) -> Cloud:
    """Everything imported once: two AWS regions, GCP, Azure, two clusters. Read only."""
    made = Cloud(tmp_path_factory.mktemp("company"))
    made.run("import-cloud")
    made.run("import-cloud", "--region", "eu-west-1")
    made.run("import-cloud", "--provider", "gcp")
    made.run("import-cloud", "--provider", "azure")
    made.run("import-cluster")
    made.run("import-cluster", "--context", "dev-west")
    return made


# ---------------------------------------------------------------------------
# What is supported, and whether all of it arrives.
# ---------------------------------------------------------------------------

def test_every_supported_kind_is_found(company):
    """Also the source of the numbers in the README."""
    assert (len(AWS), len(GCP), len(AZURE), len(K8S)) == (32, 12, 12, 21)
    claimed = {k for table in (AWS, GCP, AZURE) for listings in table.values()
               for listing in listings for k in listing.kinds} | {f"k8s:{k}" for k in K8S}
    claimed.discard("aws:route53:RecordSet:AAAA")       # none in the sample data
    found = {r[0] for r in company.rows("SELECT DISTINCT kind FROM resource")}
    assert claimed <= found
    assert company.rows("SELECT count(*) FROM resource")[0][0] > 200


def test_resources_that_share_a_name_stay_apart(company):
    def count(kind: str, name: str) -> int:
        return company.rows("SELECT count(*) FROM resource WHERE kind = ? AND name = ?",
                            kind, name)[0][0]
    assert count("aws:ec2:Instance", "web") == 12       # six per region, all tagged Name=web
    assert count("aws:ec2:Subnet", "private") == 8
    assert count("aws:ecs:Service", "api") == 4         # two clusters per region
    assert count("aws:apigateway:RestApi", "public-api") == 4
    assert count("aws:route53:HostedZone", "acme.io") == 2        # public and private
    assert count("gcp:cloudfunctions:Function", "resize") == 2    # two regions
    assert count("gcp:compute:Subnetwork", "main") == 2
    assert count("azure:compute:Disk", "os-disk") == 2            # two resource groups


def test_things_that_are_easy_to_miss(company):
    assert "ledger-prod" in company.names("aws:rds:DBCluster")
    assert "site-down-prod" in company.names("aws:cloudwatch:Alarm")       # composite alarm
    assert "order-created" in company.names("aws:events:Rule")             # custom event bus
    assert "*.acme.io" in company.names("aws:acm:Certificate")             # EC key
    assert "edge" in company.names("aws:wafv2:WebACL")                     # CLOUDFRONT scope
    assert sum(n.startswith("regional-") for n in company.names("aws:wafv2:WebACL")) == 10
    assert len(company.names("gcp:bigquery:Dataset")) == 60                # bq stops at 50
    assert "old-box" not in company.names("aws:ec2:Instance")              # terminated
    redis = company.props("aws:elasticache:ReplicationGroup", "sessions-prod")
    assert redis["endpoint"] == "sessions-prod.7ab1cd.ng.0001.use1.cache.amazonaws.com"
    assert company.props("aws:opensearch:Domain", "search-prod")["endpoint"].startswith("vpc-search")
    assert company.props("azure:keyvault:Vault", "kv-acme")["vault_uri"] \
        == "https://kv-acme.vault.azure.net/"


def test_cognito_is_not_cut_off_at_one_page(cloud):
    """The AWS CLI requires --max-results here, and does not page when it is given."""
    cloud.aws()["cognito-idp list-user-pools"] = {
        "UserPools": [{"Id": f"us-east-1_{i:09d}", "Name": f"pool-{i}"} for i in range(75)]}
    cloud.run("import-cloud", "--kinds", "cognito")
    assert len(cloud.names("aws:cognito:UserPool")) == 75


@pytest.mark.parametrize("kind, name, environment", [
    ("aws:rds:DBInstance", "analytics-p1", "production"),          # tag value "PRD"
    ("aws:dynamodb:Table", "sessions", "production"),              # tag from a second call
    ("aws:s3:Bucket", "acme-invoices", "production"),              # tagged in another region
    ("aws:iam:Role", "payments-task-role", "production"),
    ("aws:s3:Bucket", "product-images-latest", ""),                # neither "prod" nor "test"
    ("gcp:compute:Instance", "worker-prod", "production"),         # not its label tier=backend
    ("gcp:sqladmin:Instance", "crm", "production"),                # settings.userLabels
    ("azure:storage:Account", "stacmeprodfiles", "production"),    # cannot contain dashes
    ("azure:sql:Database", "invoices", "production"),              # inherited from the server
])
def test_environment(company, kind, name, environment):
    found = {r[0] for r in company.rows(
        "SELECT environment FROM resource WHERE kind = ? AND name = ? "
        "AND namespace != 'eu-west-1'", kind, name)}
    assert found == {environment}


def test_cluster_context_decides_when_labels_do_not(company):
    found = dict(company.rows("SELECT json_extract(properties, '$.context'), environment "
                              "FROM resource WHERE kind = 'k8s:Deployment' AND name = 'api'"))
    assert found == {"prod-east": "production", "dev-west": "dev"}
    # Cluster-scoped objects have no namespace, like in a manifest.
    assert {r[0] for r in company.rows("SELECT namespace FROM resource "
                                       "WHERE kind = 'k8s:ClusterRole'")} == {""}


def test_no_secret_reaches_the_database(company):
    """Lambda and Cloud Run env vars, app settings, startup scripts, descriptions, TXT
    records, CloudFront headers, Secrets, and kubectl's last-applied annotation."""
    planted = [fake.SECRET.encode(), b"aHVudGVyMi1QTEFOVEVELXMzY3IzdA"]
    files = list((company.root / "db").glob("engram.db*"))
    assert files
    for path in files:
        raw = path.read_bytes()
        assert not any(secret in raw for secret in planted), path.name


# ---------------------------------------------------------------------------
# Failures.
# ---------------------------------------------------------------------------

def test_one_denied_service_does_not_stop_the_others(cloud):
    cloud.state["fail"] = {"aws rds describe-db-instances": DENIED, "aws elasticache": DENIED}
    out = cloud.run("import-cloud", "--kinds", "rds,elasticache,vpc")
    assert "rds describe-db-instances: An error occurred (AccessDenied)" in out
    assert "elasticache describe-replication-groups" in out       # used to be swallowed
    assert "[user@example.com]" in out                            # rich used to eat this
    assert cloud.names("aws:rds:DBCluster") and cloud.names("aws:ec2:VPC")


@pytest.mark.parametrize("args, failing, says", [
    ((), {"aws sts": {"code": 255, "stderr": "Error when retrieving token from sso: "
                                             "Token has expired and refresh failed"}},
     "Token has expired and refresh failed"),
    (("--provider", "gcp"), {"gcloud": {"code": 1, "stderr": (
        "ERROR: (gcloud.x) You do not currently have an active account selected.\n"
        "Please run:\n\n  $ gcloud auth login\n")}}, "You do not currently have an active account"),
    (("--provider", "azure"), {"az": {"code": 1, "stderr": "ERROR: Please run 'az login' to setup "
                                                           "account."}}, "Please run 'az login'"),
    (("--kinds", "rds"), {"aws rds": DENIED}, "AccessDenied"),
    (("--kinds", "vpc"), {"aws ec2": {"stdout": "<html>captive portal</html>"}}, "expected JSON"),
    (("--kinds", "vpc"), {"aws ec2": {"code": 137}}, "exit code 137"),
])
def test_exit_code_when_nothing_worked(cloud, args, failing, says):
    cloud.state["fail"] = failing
    out = cloud.run("import-cloud", *args, exit_code=1)
    assert says in out
    assert out.count("\n  error ") <= 2      # not once per kind
    assert "Nothing was imported" in out


def test_missing_cli(cloud):
    for args, says in ((("import-cloud",), "AWS CLI not found"),
                       (("import-cloud", "--provider", "gcp"), "gcloud CLI not found"),
                       (("import-cloud", "--provider", "azure"), "az CLI not found"),
                       (("import-cluster",), "kubectl not found")):
        assert says in cloud.run(*args, exit_code=1, PATH=str(cloud.root / "home"))


def test_bigquery_without_bq(cloud):
    (cloud.root / "bin" / ("bq.cmd" if os.name == "nt" else "bq")).unlink()
    if shutil.which("bq"):
        pytest.skip("a real bq is installed")
    out = cloud.run("import-cloud", "--provider", "gcp", "--kinds", "bigquery,storage")
    assert "gcloud components install bq" in out
    assert cloud.names("gcp:storage:Bucket")


def test_throttling_is_retried(cloud):
    cloud.state["fail"] = {"aws ec2 describe-vpcs": {
        "code": 254, "times": 2, "stderr": "An error occurred (RequestLimitExceeded) when calling "
                                           "the DescribeVpcs operation: Request limit exceeded."}}
    assert "error" not in cloud.run("import-cloud", "--kinds", "vpc")
    assert len(cloud.names("aws:ec2:VPC")) == 2


def test_notices_around_the_json(cloud):
    cloud.state |= {"preamble": "\ufeffA new version is available [2.0]\n", "warn": "Warning: old Python"}
    cloud.run("import-cloud", "--kinds", "vpc")
    assert len(cloud.names("aws:ec2:VPC")) == 2


@pytest.mark.skipif(os.name == "nt", reason="checks a POSIX pid")
def test_a_hanging_cli_is_stopped_with_its_children(cloud, monkeypatch):
    monkeypatch.setattr(common, "CLI_TIMEOUT_S", 0.7)
    cloud.state["fail"] = {"aws ec2 describe-vpcs": {"sleep": 60}}
    started = time.monotonic()
    out = cloud.run("import-cloud", "--kinds", "vpc", exit_code=1)
    assert "no answer after" in out
    assert time.monotonic() - started < 20
    pid = int(Path(f"{cloud.log}.pid").read_text())       # the launcher's child
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    pytest.fail("the CLI is still running")


def test_no_region_configured_is_not_silent(cloud):
    cloud.state["aws"]["default_region"] = ""
    assert "No AWS region is configured" in cloud.run("import-cloud", "--kinds", "vpc")
    assert "No AWS region" not in cloud.run("import-cloud", "--kinds", "vpc", AWS_REGION="eu-west-1")


def test_unreadable_tags_are_a_warning(cloud):
    cloud.state["fail"] = {"aws resourcegroupstaggingapi": DENIED}
    out = cloud.run("import-cloud", "--kinds", "sqs,lambda")
    assert out.count("no tags for us-east-1") == 1
    assert len(cloud.names("aws:sqs:Queue")) == 5


def test_an_item_with_an_odd_shape_does_not_lose_the_rest(cloud):
    cloud.aws()["ec2 describe-vpcs"]["Vpcs"].insert(0, {"CidrBlock": "10.9.0.0/16"})
    out = cloud.run("import-cloud", "--kinds", "vpc")
    assert "unexpected shape" in out
    assert len(cloud.names("aws:ec2:VPC")) == 2


def test_malformed_items_and_odd_names(cloud):
    rds, bad = cloud.aws()["rds describe-db-instances"]["DBInstances"], "\ud83d"
    before = len(rds)
    rds += [None, "x", {}, {"DBInstanceIdentifier": ""}, {"DBInstanceIdentifier": "née", "Endpoint": None, "TagList": None},
            {"DBInstanceIdentifier": f"half{bad}"}]      # SQLite refuses a lone surrogate
    cloud.run("import-cloud", "--kinds", "rds")
    names = cloud.names("aws:rds:DBInstance")
    assert len(names) == before + 2
    assert {"née", "half?"} <= set(names)


@pytest.mark.parametrize("args, says", [
    (("import-cloud", "--kinds", "rdss,s3"), "Did you mean 'rds'?"),
    (("import-cloud", "--provider", "gcp", "--kinds", "rds"), "Supported: bigquery"),
    (("import-cloud", "--kinds", ","), "no kinds given"),
    (("import-cluster", "--kinds", "Deploymnet"), "Did you mean 'Deployment'?"),
])
def test_kind_typos_are_refused(cloud, args, says):
    assert says in cloud.run(*args, exit_code=2)
    assert not cloud.log.exists()            # nothing was asked


def test_empty_account_advice_fits_the_provider(cloud):
    cloud.state["gcloud"]["projects"][fake.PROJECT] = {}
    out = cloud.run("import-cloud", "--provider", "gcp")
    assert "No resources found" in out and "gcloud auth list" in out and "aws" not in out


def test_values_cannot_become_flags(cloud):
    for args in (("--profile=--endpoint-url=http://evil",), ("--region=--no-verify-ssl",),
                 ("--provider", "azure", "--subscription=-o"), ("--provider", "gcp", "--project=-x")):
        assert "is not a valid name" in cloud.run("import-cloud", *args, exit_code=1)
    assert "is not a valid name" in cloud.run("import-cluster", "--context=--kubeconfig=/x", exit_code=1)
    assert not cloud.log.exists()
    # cmd.exe would run what follows the &.
    with pytest.raises(common.CliError):
        common.check_argument("prod&calc.exe", "--context", r"C:\aws\kubectl.cmd")
    assert common.check_argument("R&D subscription", "--subscription", "/usr/bin/az")


def test_clis_run_by_full_path_without_a_terminal(cloud, monkeypatch):
    """On Windows Popen does not find `az.cmd` when asked for `az`."""
    seen = []
    real = common.run_process
    monkeypatch.setattr(common, "run_process", lambda argv, timeout: seen.append(argv) or real(argv, timeout))
    cloud.run("import-cloud", "--provider", "gcp", "--kinds", "bigquery")
    assert {Path(argv[0]).is_absolute() for argv in seen} == {True}
    assert {Path(argv[0]).stem for argv in seen} == {"gcloud", "bq"}


# ---------------------------------------------------------------------------
# Importing again.
# ---------------------------------------------------------------------------

def test_a_deleted_resource_goes_away(cloud):
    cloud.write(".env", "DATABASE_URL=postgres://u:p@orders-prod.c9akciq32rgz.us-east-1."
                        "rds.amazonaws.com/x\n")
    cloud.index()
    cloud.run("import-cloud", "--kinds", "rds")
    assert ("DATABASE_URL", "orders-prod") in cloud.links()
    rds = cloud.aws()["rds describe-db-instances"]
    rds["DBInstances"] = [d for d in rds["DBInstances"] if d["DBInstanceIdentifier"] != "orders-prod"]

    cloud.state["fail"] = {"aws rds describe-db-instances": DENIED}      # says nothing about it
    cloud.run("import-cloud", "--kinds", "rds")
    assert "orders-prod" in cloud.names("aws:rds:DBInstance")

    cloud.state["fail"] = {}
    assert "no longer there" in cloud.run("import-cloud", "--kinds", "rds")
    assert "orders-prod" not in cloud.names("aws:rds:DBInstance")
    assert "payments-prod" in cloud.names("aws:rds:DBInstance")
    assert not cloud.links()
    assert not cloud.rows("SELECT 1 FROM edge WHERE dst_kind = 'resource' "
                          "AND dst_id NOT IN (SELECT uid FROM resource)")


def test_a_partial_listing_removes_nothing(cloud):
    cloud.run("import-cloud", "--kinds", "ecs")
    before = cloud.names("aws:ecs:Service")
    services = cloud.aws()["ecs list-services"]["@cluster"]
    del services["batch-prod"]               # this call now fails, the other one works
    assert "not found" in cloud.run("import-cloud", "--kinds", "ecs")
    assert cloud.names("aws:ecs:Service") == before


def test_scopes_do_not_overwrite_each_other(cloud):
    cloud.run("import-cloud", "--kinds", "rds")
    cloud.run("import-cloud", "--kinds", "rds", "--profile", "other")
    assert cloud.names("aws:rds:DBInstance").count("payments-prod") == 2         # two accounts
    cloud.run("import-cloud", "--kinds", "rds", "--region", "eu-west-1")
    assert {"payments-prod", "payments-staging"} <= set(cloud.names("aws:rds:DBInstance"))

    cloud.run("import-cluster", "--kinds", "deploy")
    cloud.run("import-cluster", "--kinds", "deployments", "--context", "dev-west")
    assert cloud.names("k8s:Deployment").count("api") == 2                       # two clusters
    cloud.state["kubectl"]["contexts"]["prod-east"]["Deployment"] = []
    cloud.run("import-cluster", "--kinds", "Deployment", "-n", "payments")
    # Only the namespace that was listed is swept, and only in that cluster.
    left = cloud.rows("SELECT json_extract(properties, '$.context'), name FROM resource "
                      "WHERE kind = 'k8s:Deployment' ORDER BY 1, 2")
    assert left == [("dev-west", "api"), ("dev-west", "coredns"), ("dev-west", "grafana"),
                    ("prod-east", "coredns"), ("prod-east", "grafana")]


def test_subscription_by_name_and_by_id_is_one_place(cloud):
    cloud.run("import-cloud", "--provider", "azure", "--kinds", "rg")
    cloud.run("import-cloud", "--provider", "azure", "--kinds", "rg", "--subscription", "Acme Production")
    assert cloud.names("azure:resources:ResourceGroup") == ["core-rg", "dev-rg"]


def test_annotations_survive(cloud):
    cloud.run("import-cloud", "--kinds", "s3,ec2")
    cloud.run("annotate", "aws:s3:Bucket:data", "--env", "prod", "--owner", "data team")
    cloud.run("import-cloud", "--kinds", "s3")
    assert "production" in cloud.run("annotate", "data")

    # Earlier versions keyed buckets by region and instances by Name tag.
    from engram.graph import FileRow, resource_uid, upsert_file
    conn = sqlite3.connect(cloud.root / "db" / "engram.db")
    bucket = conn.execute("SELECT uid FROM resource WHERE name = 'data'").fetchone()[0]
    old_path = f"aws://{fake.ACCOUNT}/us-east-1/s3"
    old_uid = resource_uid("aws:s3:Bucket", "data", "us-east-1", old_path)
    upsert_file(conn, FileRow(path=old_path, project_path="", name="aws:s3"))
    conn.execute("UPDATE resource SET uid = ?, file_path = ?, namespace = 'us-east-1' WHERE uid = ?",
                 (old_uid, old_path, bucket))
    conn.execute("UPDATE annotation_user SET target_uid = ?", (old_uid,))
    conn.commit()
    conn.close()
    cloud.run("import-cloud", "--kinds", "s3")
    assert cloud.names("aws:s3:Bucket").count("data") == 1
    assert "data team" in cloud.run("annotate", "data")


def test_indexing_keeps_what_was_imported(cloud):
    cloud.write("main.tf", 'resource "aws_sqs_queue" "q" { name = "x" }\n')
    cloud.run("import-cloud", "--kinds", "rds")
    before = cloud.names("aws:rds:DBInstance")
    cloud.index()
    cloud.run("index", "--force", "--path", str(cloud.root / "repo"))
    assert cloud.names("aws:rds:DBInstance") == before


# ---------------------------------------------------------------------------
# Links.
# ---------------------------------------------------------------------------

def test_attachments_link_to_the_thing_itself(company):
    def uses(name: str) -> set[tuple[str, str]]:
        return set(company.rows(
            "SELECT d.kind, d.name FROM edge e JOIN resource s ON s.uid = e.src_id "
            "JOIN resource d ON d.uid = e.dst_id WHERE e.rel_type = 'USES' AND s.name = ? "
            "AND s.namespace IN ('us-east-1', 'global')", name))
    assert uses("web") >= {("aws:ec2:VPC", "prod-vpc"), ("aws:ec2:SecurityGroup", "web-prod"),
                           ("aws:iam:Role", "web-role"), ("aws:ec2:Subnet", "private")}
    assert not {n for k, n in uses("web") if k == "aws:ec2:SecurityGroup"} - {"web-prod"}
    assert ("aws:rds:DBCluster", "ledger-prod") in uses("aurora-prod-1")
    assert ("aws:s3:Bucket", "acme-uploads") in uses("d111111abcdef8.cloudfront.net")
    assert ("aws:rds:DBCluster", "ledger-prod") in uses("ledger-db.acme.io")


def test_links_follow_the_value(cloud):
    cloud.run("import-cloud", "--kinds", "rds,sqs,s3,elasticache,route53,elb,secrets")
    cloud.write(".env", f"""\
DATABASE_URL=postgres://app:pw123@{DB}:5432/app
JDBC_URL=jdbc:postgresql://LEDGER-prod.cluster-c9akciq32rgz.us-east-1.rds.amazonaws.com:5432/l
QUEUE_URL=https://sqs.us-east-1.amazonaws.com/{fake.ACCOUNT}/orders-events-prod
UPLOADS_BUCKET=acme-uploads
REDIS_URL=redis://sessions-prod.7ab1cd.ng.0001.use1.cache.amazonaws.com:6379/0
LEDGER_HOST=ledger-db.acme.io.
REPLICA_URL=postgres://u@payments-prod-replica.c9akciq32rgz.us-east-1.rds.amazonaws.com/app
CATALOG=data
SUPPORT=help@www.acme.io
BETA=https://beta.www.acme.io
""")
    cloud.index()
    assert cloud.links() == {
        ("DATABASE_URL", "payments-prod"), ("JDBC_URL", "ledger-prod"),
        ("QUEUE_URL", "orders-events-prod"), ("UPLOADS_BUCKET", "acme-uploads"),
        ("REDIS_URL", "sessions-prod"), ("LEDGER_HOST", "ledger-db.acme.io")}
    cloud.write(".env", "DATABASE_URL=postgres://localhost/app\n")
    cloud.index()
    assert cloud.links() == set()


# ---------------------------------------------------------------------------
# annotate
# ---------------------------------------------------------------------------

def test_annotate_targets(cloud):
    cloud.run("import-cluster", "--kinds", "clusterroles,deploy")
    cloud.run("import-cloud", "--kinds", "ec2,secrets")
    assert "Annotated" in cloud.run("annotate", "k8s:ClusterRole:system:node", "--note", "x")
    assert "Annotated" in cloud.run("annotate", "aws:ssm:Parameter:/prod/payments/db_url", "--note", "x")
    instance = cloud.aws()["ec2 describe-instances"]["Reservations"][0]["Instances"][0]["InstanceId"]
    assert "Annotated" in cloud.run("annotate", instance, "--env", "PRD")
    out = cloud.run("annotate", "aws:ec2:Instance:web", "--env", "dev", exit_code=1)
    assert "matches 6 resources" in out      # used to pick one of them silently
    assert "No resource matched" in cloud.run("annotate", "nope", "--env", "dev", exit_code=1)
    assert cloud.rows("SELECT value FROM annotation_user WHERE key = 'environment'") == [("production",)]


def test_annotate_options(cloud):
    cloud.run("import-cloud", "--kinds", "s3")
    for args in (("--key", "team"), ("--value", "x"), ("--runbook", "wiki/page"), ("--owner", " "),
                 ("--runbook", "javascript:alert(1)"), ("--remove", "--env", "dev")):
        cloud.run("annotate", "data", *args, exit_code=2)
    cloud.run("annotate", "data", "--owner", "a", "--key", "team", "--value", "b",
              "--runbook", "https://wiki.acme.io/x")
    cloud.run("annotate", "data", "--remove", "--key", "team")
    assert {r[0] for r in cloud.rows("SELECT key FROM annotation_user")} == {"owner", "runbook"}
    cloud.run("annotate", "data", "--remove")
    assert not cloud.rows("SELECT 1 FROM annotation_user")


# ---------------------------------------------------------------------------
# The whole story.
# ---------------------------------------------------------------------------

def test_clickops_database_from_import_to_drift(cloud):
    """A production database that exists in no code, only in a .env file."""
    env_file = cloud.write("app/.env", f"DATABASE_URL=postgres://app:{fake.SECRET}@{DB}:5432/app\n")
    main = cloud.write("infra/main.tf", """\
variable "suffix" {}
resource "aws_db_instance" "main" { identifier = "orders-prod" }
resource "aws_db_instance" "stats" { identifier = "analytics-${var.suffix}" }
resource "aws_db_instance" "old" { identifier = "decommissioned" }
resource "aws_sqs_queue" "payments" { name = "never-imported" }
""")
    cloud.write("Makefile", "payments-prod:\n\techo a target is not a database\n")
    cloud.index()
    assert cloud.run("drift", exit_code=2).count("no cloud resources have been imported") == 1
    assert json.loads(cloud.run("drift", "--json", exit_code=2))["stale_iac"] == []

    cloud.run("import-cloud", "--kinds", "rds,sg,subnet,vpc")
    cloud.run("infer")
    verdict = json.loads(cloud.run("assess", "aws rds delete-db-instance", "payments-prod", "--json",
                                   exit_code=None))
    assert verdict["environment"] == "production"
    assert verdict["risk_tier"] == "red"
    assert env_file in [d["id"] for d in verdict["dependents"]]

    report = json.loads(cloud.run("drift", "--json", exit_code=1))
    databases = {r["name"]: r for r in report["untracked_cloud"] if r["kind"] == "aws:rds:DBInstance"}
    assert databases["payments-prod"]["referenced_by"] == [env_file]
    assert "orders-prod" not in databases
    maybe = {r["name"]: r["reason"] for r in report["possibly_managed"]}
    assert main in maybe["analytics-p1"]
    # The queue is not stale: queues were not imported.
    assert [r["name"] for r in report["stale_iac"]] == ["decommissioned"]
    assert "payments-prod" in cloud.run("drift", exit_code=1)         # same exit code as --json
    raw = b"".join(p.read_bytes() for p in (cloud.root / "db").glob("engram.db*"))
    assert fake.SECRET.encode() not in raw


def test_drift_ignores_what_nobody_wrote_code_for(company):
    report = json.loads(company.run("drift", "--json", exit_code=1))
    untracked = {(r["kind"], r["name"]) for r in report["untracked_cloud"]}
    for auto in (("k8s:Pod", "api-6d4b75cb6d-hwtsj"), ("k8s:ReplicaSet", "api-6d4b75cb6d"),
                 ("k8s:ClusterRole", "system:node"), ("k8s:Deployment", "coredns"),
                 ("aws:iam:Role", "AWSServiceRoleForRDS"), ("aws:kms:Key", "aws/ebs"),
                 ("aws:ec2:SecurityGroup", "default"), ("azure:sql:Database", "master"),
                 ("aws:logs:LogGroup", "/aws/lambda/users-worker-prod")):
        assert auto not in untracked
    assert ("k8s:Deployment", "api") in untracked
    assert "Helm release grafana" in {r["reason"].removeprefix("managed by ")
                                      for r in report["possibly_managed"]}


def test_an_empty_listing_still_counts_for_drift(cloud):
    """"No queues" is an answer: a declared queue is then stale."""
    cloud.write("main.tf", 'resource "aws_sqs_queue" "q" { name = "gone" }\n')
    cloud.index()
    cloud.aws()["sqs list-queues"] = {}
    cloud.run("import-cloud", "--kinds", "sqs")
    assert [r["name"] for r in json.loads(cloud.run("drift", "--json", exit_code=1))["stale_iac"]] == ["gone"]
    cloud.run("clear", "--yes")
    cloud.index()
    cloud.run("drift", exit_code=2)
