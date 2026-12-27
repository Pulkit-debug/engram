"""`engram demo`: what Engram does, shown on a made-up company, with nothing to set up.

The files below are written to a temporary folder and indexed there. Then the same check the
hook makes is run on a handful of commands. The commands themselves are never run.
"""

from __future__ import annotations

import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from engram.config import Config

_FILES = {
    "infra/prod/main.tf": '''\
terraform {
  backend "s3" {
    bucket = "acme-tfstate"
    key    = "prod/terraform.tfstate"
  }
}

resource "aws_db_instance" "orders" {
  identifier          = "orders-prod"
  engine              = "postgres"
  deletion_protection = true
  tags = { Environment = "production", Owner = "payments-team" }
}

resource "aws_ecs_service" "checkout" {
  name       = "checkout"
  depends_on = [aws_db_instance.orders]
  tags       = { Environment = "production" }
}

resource "aws_lambda_function" "invoices" {
  function_name = "invoices"
  environment {
    variables = { DB_HOST = aws_db_instance.orders.address }
  }
  tags = { Environment = "production" }
}
''',
    "infra/staging/main.tf": '''\
resource "aws_db_instance" "orders" {
  identifier = "orders-staging"
  engine     = "postgres"
  tags = { Environment = "staging" }
}
''',
    "payments/k8s/payments.yaml": '''\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: payments
  namespace: prod
  labels: { app: payments, environment: production }
spec:
  replicas: 3
  selector: { matchLabels: { app: payments } }
  template:
    metadata: { labels: { app: payments } }
    spec:
      containers:
        - name: payments
          image: acme/payments:1.4
---
apiVersion: v1
kind: Service
metadata: { name: payments, namespace: prod }
spec:
  selector: { app: payments }
  ports: [{ port: 80 }]
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata: { name: shop, namespace: prod }
spec:
  rules:
    - host: shop.acme.example
      http:
        paths:
          - path: /pay
            pathType: Prefix
            backend: { service: { name: payments, port: { number: 80 } } }
''',
    "payments/docker-compose.yml": '''\
services:
  payments:
    build: .
    depends_on: [db]
  db:
    image: postgres:16
''',
}

# (what the agent wants to run, the folder it is in)
COMMANDS = (
    ("kubectl get pods -n prod", "payments"),
    ("docker compose down", "payments"),
    ("terraform apply -auto-approve", "infra/prod"),
    ("kubectl delete deployment payments -n prod", "payments"),
    ("terraform destroy -auto-approve", "infra/prod"),
    ("aws rds modify-db-instance --db-instance-identifier orders-prod --no-deletion-protection", "."),
    ("bash -c 'cd infra && rm -rf prod'", "."),
)


@dataclass
class Shown:
    command: str
    folder: str
    action: str         # proceed | confirm | block
    why: str


_WORDS = {"proceed": ("RUNS", "bold green"), "confirm": ("ASKS YOU", "bold yellow"),
          "block": ("BLOCKED", "bold red")}


def render(shown: list[Shown], console: Any) -> None:
    from rich.text import Text

    def line(*parts: str | tuple[str, str]) -> None:
        console.print(Text.assemble(*parts))

    line(("Acme", "bold"), " is a made-up company: Terraform for production and staging, and a "
                           "payments service.")
    line("An AI agent working there wants to run these. This is what Engram answers.\n")
    for s in shown:
        word, style = _WORDS[s.action]
        line((f"{word:<9}", style), ("$ ", "dim"), (s.command, "bold"),
             (f"   in {s.folder}/" if s.folder != "." else "", "dim"))
        line(" " * 11, s.why)
    line("\nNone of these commands was run. ",
         ("Engram checks them before they start, on this machine, with no account.\n", "dim"))
    line("Your turn:  ", ("engram init --path ~/code", "bold"), "   then   ", ("engram hook-install", "bold"))


def save_picture(shown: list[Shown], path: str) -> None:
    """The same output as an SVG, for the README."""
    from rich.console import Console

    # Its own console: a recording one also prints, and may be as narrow as the terminal.
    with open(os.devnull, "w", encoding="utf-8") as nowhere:
        console = Console(record=True, width=104, file=nowhere, force_terminal=True,
                          color_system="truecolor", highlight=False, emoji=False)
        render(shown, console)
        console.save_svg(path, title="engram demo", unique_id="engram")


@contextmanager
def _acme_shell() -> Iterator[None]:
    """Acme's environment, not yours: your current cluster and profiles would sway the answers."""
    saved = dict(os.environ)
    for name in ("AWS_PROFILE", "AWS_VAULT", "TF_WORKSPACE", "DOCKER_HOST"):
        os.environ.pop(name, None)
    os.environ |= {"KUBECONFIG": os.devnull, "DOCKER_CONTEXT": "default"}
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def run_demo() -> list[Shown]:
    from engram.crawler import index_paths
    from engram.db import open_db
    from engram.safety.blast_radius import assess_command

    shown = []
    with _acme_shell(), \
            tempfile.TemporaryDirectory(prefix="engram-demo-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp).resolve() / "acme"
        for name, text in _FILES.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        cfg = Config(data_dir=Path(tmp) / "data", log_dir=Path(tmp) / "logs", watch_paths=[root])
        conn = open_db(cfg)
        try:
            index_paths(conn, cfg)
            for command, folder in COMMANDS:
                result = assess_command(conn, command, cwd=str(root / folder))
                shown.append(Shown(command, folder, result.action if result else "proceed",
                                   _why(result)))
        finally:
            conn.close()
    return shown


def _why(result: Any) -> str:
    if result is None or result.operation_class == "read":
        return "It only reads."
    if result.action == "proceed":
        return "Local containers. The same files bring them back."
    where = result.environment or "somewhere Engram cannot place"
    names = [r["name"] for r in result.resolved_resources if r["environment"] == result.environment]
    what = ", ".join(dict.fromkeys(names))
    verb = {"destructive": "Destroys", "mutating": "Changes"}[result.operation_class]
    if result.operation.startswith("rm"):
        verb = "Deletes the only description of"
    if "protection" in result.operation:
        verb = "Switches off the delete protection of"
    needed_by = ", ".join(dict.fromkeys(d["label"].split(" ", 1)[-1] for d in result.dependents))
    return f"{verb} {what} in {where}." + (f" {needed_by} depend{'' if ',' in needed_by else 's'} on it."
                                          if needed_by else "")
