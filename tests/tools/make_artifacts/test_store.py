"""Tests for config resolution, HTML metadata extraction, and ArtifactStore."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.make_artifacts.config import (
    ENV_ARTIFACTS_DIR,
    ENV_ARTIFACTS_URL,
    ArtifactsConfigError,
    render_example_toml,
    resolve_config,
)
from tools.make_artifacts.store import (
    ArtifactExistsError,
    ArtifactNotFoundError,
    ArtifactStore,
    ArtifactStoreError,
    extract_html_meta,
)

SAMPLE_HTML = """<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8" />
  <title>認証リファクタ作業報告書</title>
  <meta name="description" content="JWT 検証周りの整理とテスト追加のまとめ" />
  <meta name="artifact:kind" content="report" />
  <meta name="artifact:project" content="peanuts" />
  <meta name="artifact:tags" content="auth, security, Auth" />
</head>
<body>
  <h1>Fallback Heading</h1>
  <p>Hello</p>
</body>
</html>
"""


def test_extract_html_meta_parses_title_and_artifact_tags() -> None:
    meta = extract_html_meta(SAMPLE_HTML)
    assert meta.title == "認証リファクタ作業報告書"
    assert meta.kind == "report"
    assert meta.project == "peanuts"
    assert meta.tags == ("auth", "security")
    assert meta.summary == "JWT 検証周りの整理とテスト追加のまとめ"


def test_extract_html_meta_falls_back_to_h1() -> None:
    meta = extract_html_meta("<html><body><h1>Visual Explainer</h1></body></html>")
    assert meta.title == "Visual Explainer"
    assert meta.kind is None


def test_store_add_list_update_remove_and_static_build(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "hub", site_title="My Artifacts")
    rec = store.add_artifact(SAMPLE_HTML)
    assert rec.title == "認証リファクタ作業報告書"
    assert rec.kind == "report"
    assert rec.project == "peanuts"
    assert rec.tags == ("auth", "security")
    assert (store.root_dir / rec.file).is_file()
    assert store.index_path.is_file()
    assert "My Artifacts" in store.index_path.read_text(encoding="utf-8")

    # Japanese title produces safe ASCII id with kind prefix
    assert rec.id.isascii()

    # Filtering
    assert len(store.list_artifacts(kind="report", project="peanuts", tag="security")) == 1
    assert len(store.list_artifacts(query="JWT")) == 1
    assert len(store.list_artifacts(kind="explain")) == 0

    # Pin & update metadata
    updated = store.update_artifact(rec.id, pinned=True, tags="auth,done")
    assert updated.pinned is True
    assert updated.tags == ("auth", "done")
    assert len(store.list_artifacts(pinned_only=True)) == 1

    # Remove
    removed = store.remove_artifact(rec.id)
    assert removed.id == rec.id
    assert not (store.root_dir / rec.file).exists()
    assert store.list_artifacts() == []

    with pytest.raises(ArtifactNotFoundError):
        store.get_artifact(rec.id)


def test_store_custom_slug_overwrite_and_path_traversal_rejection(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "hub")
    rec = store.add_artifact("<h1>V1</h1>", slug="security-diagram", kind="explain")
    assert rec.id == "security-diagram"

    with pytest.raises(ArtifactExistsError):
        store.add_artifact("<h1>V2</h1>", slug="security-diagram")

    replaced = store.add_artifact("<h1>V2</h1>", slug="security-diagram", overwrite=True)
    assert replaced.id == "security-diagram"
    assert "V2" in store.artifact_file_path("security-diagram").read_text(encoding="utf-8")

    with pytest.raises(ArtifactStoreError):
        store.add_artifact("<h1>Bad</h1>", slug="../escape")

    with pytest.raises(ArtifactStoreError):
        store.artifact_file_path("../etc/passwd")


def test_store_auto_discovers_manually_dropped_html_files(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "hub")
    store.ensure_initialized()

    dropped = store.artifacts_subdir / "manual-guide.html"
    dropped.write_text(
        "<!DOCTYPE html><html><head><title>Dropped Diagram</title>"
        '<meta name="artifact:kind" content="architecture" />'
        '<meta name="artifact:project" content="infra" />'
        '<meta name="description" content="AWS VPC構成図" /></head><body>SVG</body></html>',
        encoding="utf-8",
    )

    records = store.scan_artifacts(prune=True)
    assert len(records) == 1
    rec = records[0]
    assert rec.id == "manual-guide"
    assert rec.title == "Dropped Diagram"
    assert rec.kind == "architecture"
    assert rec.project == "infra"
    assert rec.summary == "AWS VPC構成図"
    assert rec.discovered is True

    # Build static site writes clean manifest.json & index.html
    manifest = store.build_static_site(prune=True)
    assert manifest["count"] == 1
    parsed = json.loads(store.manifest_path.read_text(encoding="utf-8"))
    assert parsed["artifacts"][0]["id"] == "manual-guide"

    # Deleting the file from disk and pruning removes it from manifest
    dropped.unlink()
    assert store.scan_artifacts(prune=True) == []


def test_config_resolution_precedence_and_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "make-artifacts.toml"
    base = resolve_config(artifacts_dir=tmp_path / "store", host="127.0.0.1", port=9001, site_title="Custom Hub")
    cfg_file.write_text(render_example_toml(base), encoding="utf-8")

    monkeypatch.delenv(ENV_ARTIFACTS_DIR, raising=False)
    monkeypatch.delenv(ENV_ARTIFACTS_URL, raising=False)

    loaded = resolve_config(config_path=cfg_file)
    assert loaded.artifacts_dir == (tmp_path / "store").resolve()
    assert loaded.port == 9001
    assert loaded.site_title == "Custom Hub"
    assert loaded.direct_url("abc") == "http://127.0.0.1:9001/artifacts/abc.html"

    # Env var overrides public URL & dir
    monkeypatch.setenv(ENV_ARTIFACTS_DIR, str(tmp_path / "env-store"))
    monkeypatch.setenv(ENV_ARTIFACTS_URL, "https://artifacts.example.com/")
    overridden = resolve_config(config_path=cfg_file)
    assert overridden.artifacts_dir == (tmp_path / "env-store").resolve()
    assert overridden.viewer_url("abc") == "https://artifacts.example.com/#artifact=abc"
    assert overridden.direct_url("abc") == "https://artifacts.example.com/artifacts/abc.html"

    with pytest.raises(ArtifactsConfigError):
        resolve_config(artifacts_dir=tmp_path / "store", port=70000)
