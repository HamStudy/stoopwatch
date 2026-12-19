"""The source bridge fails closed and exports only its freshly built runtime files."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SOURCE_TOOL = Path(__file__).parents[1] / "deploy/sentry/frontend/apply.py"
spec = importlib.util.spec_from_file_location("sentry_frontend_apply", SOURCE_TOOL)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


@pytest.fixture
def fixture_tree(tmp_path, monkeypatch):
    package = tmp_path / "package"
    package.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    python = source / "src/sentry/example.py"
    python.parent.mkdir(parents=True)
    python.write_text("enabled = False\n")
    (source / ".node-version").write_text("26.13.1\n")
    (source / "package.json").write_text('{"packageManager":"pnpm@12.10.1"}')
    patch = package / "integration.patch"
    patch.write_text(
        "diff --git a/src/sentry/example.py b/src/sentry/example.py\n"
        "--- a/src/sentry/example.py\n+++ b/src/sentry/example.py\n"
        "@@ -1 +1 @@\n-enabled = False\n+enabled = True\n"
    )
    before = bridge.digest(python)
    python.write_text("enabled = True\n")
    after = bridge.digest(python)
    python.write_text("enabled = False\n")
    manifest = {
        "source_commit": "pinned",
        "patch": patch.name,
        "patch_sha256": bridge.digest(patch),
        "files": {"src/sentry/example.py": {"before": before, "after": after}},
        "build_inputs": {p: bridge.digest(source / p) for p in (".node-version", "package.json")},
    }
    manifest_path = package / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    monkeypatch.setattr(bridge, "HERE", package)
    monkeypatch.setattr(bridge, "MANIFEST", manifest_path)
    return source, tmp_path / "overlay"


def record_test_build(source):
    """Synthetic build receipt for export-unit tests; no frontend-build claim."""
    assets = source / bridge.ASSETS
    (assets / "entrypoints").mkdir(parents=True)
    (assets / "entrypoints/app.js").write_text("tested asset")
    manifest = bridge.metadata()
    (source / bridge.RECEIPT).write_text(
        json.dumps(
            {
                "source_commit": manifest["source_commit"],
                "patch_sha256": manifest["patch_sha256"],
                "node": "26.13.1",
                "pnpm": "12.10.1",
                "assets": bridge.tree_hashes(assets),
            }
        )
    )


def test_apply_is_exact_and_idempotent(fixture_tree):
    source, _ = fixture_tree
    bridge.apply(source)
    bridge.verify_source(source)
    bridge.apply(source)
    assert (source / "src/sentry/example.py").read_text() == "enabled = True\n"


def test_apply_refuses_different_base_without_mutation(fixture_tree):
    source, _ = fixture_tree
    path = source / "src/sentry/example.py"
    path.write_text("custom = True\n")
    with pytest.raises(ValueError, match="Unexpected source"):
        bridge.apply(source)
    assert path.read_text() == "custom = True\n"


def test_apply_refuses_changed_build_inputs(fixture_tree):
    source, _ = fixture_tree
    (source / ".node-version").write_text("another-version\n")
    with pytest.raises(ValueError, match="build input"):
        bridge.apply(source)
    assert (source / "src/sentry/example.py").read_text() == "enabled = False\n"


def test_export_includes_only_verified_runtime_files(fixture_tree):
    source, overlay = fixture_tree
    bridge.apply(source)
    record_test_build(source)
    (source / ".env").write_text("not a real credential")
    bridge.export(source, overlay)
    bridge.verify_overlay(overlay, source)
    assert not (overlay / ".env").exists()
    assert (overlay / bridge.ASSETS / "entrypoints/app.js").read_text() == "tested asset"
    exported = json.loads((overlay / bridge.OVERLAY_MANIFEST).read_text())
    assert set(exported["files"]) == {"src/sentry/example.py", str(bridge.ASSETS / "entrypoints/app.js")}


def test_export_refuses_unrecorded_build(fixture_tree):
    source, overlay = fixture_tree
    bridge.apply(source)
    with pytest.raises(FileNotFoundError):
        bridge.export(source, overlay)
    assert not overlay.exists()


def test_export_refuses_stale_assets(fixture_tree):
    source, overlay = fixture_tree
    bridge.apply(source)
    record_test_build(source)
    (source / bridge.ASSETS / "entrypoints/app.js").write_text("changed")
    with pytest.raises(ValueError, match="assets changed"):
        bridge.export(source, overlay)
    assert not overlay.exists()


def test_verify_rejects_wrong_runtime_base_and_changed_overlay(fixture_tree):
    source, overlay = fixture_tree
    bridge.apply(source)
    record_test_build(source)
    bridge.export(source, overlay)
    (source / "src/sentry/example.py").write_text("unexpected = True\n")
    with pytest.raises(ValueError, match="Runtime base"):
        bridge.verify_overlay(overlay, source)
    (overlay / ".env").write_text("unexpected file")
    with pytest.raises(ValueError, match="unexpected"):
        bridge.verify_overlay(overlay)


def test_failed_build_cannot_leave_a_valid_receipt(fixture_tree, monkeypatch):
    source, overlay = fixture_tree
    bridge.apply(source)
    record_test_build(source)
    monkeypatch.setattr(
        bridge.subprocess, "check_output", lambda args, **_: "v26.13.1" if args[0] == "node" else "12.10.1"
    )

    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, args[0])

    monkeypatch.setattr(bridge.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        bridge.build(source)
    assert not (source / bridge.RECEIPT).exists()
    assert not (source / bridge.ASSETS).exists()
    with pytest.raises(FileNotFoundError):
        bridge.export(source, overlay)
