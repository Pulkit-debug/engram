"""Link cloud resources to the ones they cannot run without.

Importers store what a resource is attached to in its `_attachments` property:
security groups, subnets, a role, a cluster, DNS targets. They cannot resolve
those ids themselves, because the other resource may be imported later. This pass
runs after an import and turns every id it knows into a USES edge, so that
deleting a security group shows the databases behind it.

The edges carry `inferred_from: cloud_attachment` and are rebuilt on every run.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from engram.inference.value_match import ResourceIndex, replace_inferred_edges


@dataclass
class AttachmentStats:
    resources_with_attachments: int = 0
    edges_inferred: int = 0
    unresolved: int = 0


def link_cloud_attachments(conn: sqlite3.Connection) -> AttachmentStats:
    """Rebuild the USES edges between discovered resources."""
    stats = AttachmentStats()
    rows = conn.execute("SELECT uid, properties FROM resource "
                        "WHERE properties LIKE '%\"_attachments\"%'").fetchall()
    index = ResourceIndex.build(conn)
    wanted: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        try:
            attachments = json.loads(row["properties"]).get("_attachments")
        except (ValueError, TypeError, AttributeError):
            continue
        if not isinstance(attachments, dict) or not attachments:
            continue
        stats.resources_with_attachments += 1
        for field, values in attachments.items():
            for value in values if isinstance(values, list) else [values]:
                if not isinstance(value, str) or not value:
                    continue
                hits = index.by_id(value) or index.match(value)
                stats.unresolved += not hits
                for hit in hits:
                    if hit.uid != row["uid"]:
                        wanted[("resource", row["uid"], hit.uid)] = {
                            "inferred_from": "cloud_attachment",
                            "attachment_field": field, "attachment_id": value,
                        }
    replace_inferred_edges(conn, "cloud_attachment", "USES", wanted)
    stats.edges_inferred = len(wanted)
    return stats
