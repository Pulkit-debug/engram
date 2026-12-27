"""Every command of the AWS, Google Cloud and Azure CLIs, checked by its own name.

tests/data/cloud_commands.txt.gz lists them all, from botocore, the gcloud completion tree and
the azure-cli source (December 2026). In all three the last word says what a command does, so the
list is its own answer key. A delete that is not recognised runs without a question.
"""

from __future__ import annotations

import gzip
import re
from pathlib import Path

import pytest

from engram.hook.classifier import classify

_ALL = gzip.decompress((Path(__file__).parent / "data" / "cloud_commands.txt.gz").read_bytes()).decode()
_COMMANDS = {tool: [c for c in _ALL.splitlines() if c.startswith(tool + " ")]
             for tool in ("aws", "gcloud", "az")}
_DELETES = re.compile(r"(?:admin-|batch-)?(?:delete|destroy|remove|purge|terminate|uninstall|undeploy)\b")
_READS = re.compile(r"(?:batch-)?(?:list|describe|show|get)\b")
# Tags only, or settings on this computer.
_HARMLESS = re.compile(r"aws \S+ (?:delete|remove)-tags|gcloud config |az config |az account clear")


@pytest.mark.parametrize("tool, at_least", [("aws", 2600), ("gcloud", 700), ("az", 780)])
def test_every_delete_is_recognised(tool, at_least):
    deletes = [c for c in _COMMANDS[tool] if _DELETES.match(c.split()[-1]) and not _HARMLESS.match(c)]
    assert len(deletes) > at_least
    assert [c for c in deletes if classify(c).op_class != "destructive"] == []


@pytest.mark.parametrize("tool, at_least", [("aws", 8000), ("gcloud", 2000), ("az", 2000)])
def test_reading_is_never_questioned(tool, at_least):
    reads = [c for c in _COMMANDS[tool] if _READS.match(c.split()[-1])]
    assert len(reads) > at_least
    assert [c for c in reads if classify(c).op_class not in ("read", "")] == []
