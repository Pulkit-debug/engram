"""End-to-end crawler test."""

from engram.crawler import content_hash, index_paths
from engram.graph import graph_stats


def test_crawler_indexes_fixture(tmp_db, tmp_cfg, fixture_repo):
    tmp_cfg.watch_paths = [fixture_repo]
    stats = index_paths(tmp_db, tmp_cfg)
    assert stats.files_indexed >= 3
    assert stats.resources_extracted >= 2
    assert "python" in stats.technologies
    assert "terraform" in stats.technologies or "aws" in stats.technologies


def test_crawler_skips_unchanged(tmp_db, tmp_cfg, fixture_repo):
    tmp_cfg.watch_paths = [fixture_repo]
    first = index_paths(tmp_db, tmp_cfg)
    # Second run with no changes should skip everything.
    second = index_paths(tmp_db, tmp_cfg)
    assert second.files_indexed == 0
    assert second.files_skipped >= first.files_indexed


def test_crawler_populates_graph(tmp_db, tmp_cfg, fixture_repo):
    tmp_cfg.watch_paths = [fixture_repo]
    index_paths(tmp_db, tmp_cfg)
    counts = graph_stats(tmp_db)
    assert counts["file"] >= 3
    assert counts["resource"] >= 2
    assert counts["technology"] >= 2
    assert counts["edge"] >= 1


def test_content_hash_is_what_the_crawler_stores(tmp_db, tmp_cfg, tmp_path):
    """`engram label` edits a file and then stores its new hash itself."""
    from pathlib import Path
    chart = tmp_path / "repo" / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("name: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("name: one\n")
    (chart / "templates" / "cm.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: '{{ .Values.name }}'}\n")
    (chart / "main.tf").write_text('resource "aws_eip" "e" {}\n')
    index_paths(tmp_db, tmp_cfg, paths=[tmp_path / "repo"])
    rows = tmp_db.execute("SELECT path, content_hash FROM file").fetchall()
    assert len(rows) == 4
    for path, stored in rows:
        assert content_hash(Path(path).read_bytes(), Path(path)) == stored

    # New default values render the untouched template differently.
    (chart / "values.yaml").write_text("name: two\n")
    index_paths(tmp_db, tmp_cfg, paths=[tmp_path / "repo"])
    assert tmp_db.execute("SELECT name FROM resource WHERE kind = 'k8s:ConfigMap'").fetchall()[0][0] == "two"
