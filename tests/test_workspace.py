import asyncio
import io
import os
import shutil
import tarfile
import threading
from pathlib import Path

import pytest
from workspace_fixtures import commit, git, repository

from stoopwatch.domain import StoopwatchError
from stoopwatch.workspace import Workspace, archive_io, restore_tree, snapshot_tree


async def test_real_git_snapshot_preserves_recursive_pins_links_and_large_source(tmp_path):
    leaf = await repository(tmp_path / "leaf", {"leaf.txt": b"pinned leaf\n"})
    child = await repository(tmp_path / "child", {"child.txt": b"child\n"})
    await git(["submodule", "add", leaf.as_uri(), "nested"], child)
    await commit(child)
    source = await repository(tmp_path / "source", {"large.txt": b"original\n" * 300_000, "binary": b"\0\r\n"})
    (source / "alias").symlink_to("large.txt")
    (source / "external").symlink_to("/does/not/exist")
    (source / "empty").touch()
    await git(["submodule", "add", child.as_uri(), "deps/child"], source)
    await git(["submodule", "add", leaf.as_uri(), "deps/repeated"], source)
    original = await commit(source)
    workspace = await Workspace.create(tmp_path / "scratch", git, source.as_uri(), "main")
    assert workspace.base_commit == original
    assert set(workspace.dependencies) == {"deps/child", "deps/child/nested", "deps/repeated"}
    assert (workspace.path / "deps/child/nested/leaf.txt").read_text() == "pinned leaf\n"
    (workspace.state_dir / "history.json").write_text('{"private":true}')
    await workspace.assert_unchanged()
    archive = tmp_path / "workspace.tar.gz"
    await workspace.snapshot(archive)
    await workspace.close()
    (source / "large.txt").write_text("upstream moved")
    await commit(source)
    calls = []

    async def restore_git(argv, cwd):
        calls.append(argv)
        assert argv[0] not in {"clone", "fetch", "submodule"}
        return await git(argv, cwd)

    restored = await Workspace.create(tmp_path / "elsewhere", restore_git, source.as_uri(), "main", archive)
    assert restored.base_commit == original
    assert (restored.path / "alias").is_symlink()
    assert os.readlink(restored.path / "external") == "/does/not/exist"
    assert (restored.state_dir / "history.json").read_text() == '{"private":true}'
    assert (restored.path / "large.txt").read_bytes() == b"original\n" * 300_000
    assert (restored.path / "binary").read_bytes() == b"\0\r\n"
    await restored.assert_unchanged()
    rebound = await Workspace.load(restored.root, restore_git)
    assert rebound.base_commit == original
    await restored.close()


async def test_changed_source_cannot_claim_original_commit_provenance(tmp_path):
    child = await repository(tmp_path / "child", {"code": b"base"})
    source = await repository(tmp_path / "source", {"root": b"root"})
    await git(["submodule", "add", child.as_uri(), "child"], source)
    await commit(source)
    workspace = await Workspace.create(tmp_path / "scratch", git, source.as_uri())
    (workspace.path / "child/new-source.py").write_text("new source")
    with pytest.raises(StoopwatchError, match="changed"):
        await workspace.assert_unchanged()
    (workspace.path / "child/new-source.py").unlink()
    (workspace.path / "child/code").write_text("edited")
    with pytest.raises(StoopwatchError, match="changed"):
        await workspace.assert_unchanged()
    await git(["checkout", "--", "code"], workspace.path / "child")
    (workspace.path / "child/code").write_text("new child commit")
    await commit(workspace.path / "child")
    with pytest.raises(StoopwatchError, match="changed"):
        await workspace.assert_unchanged()
    await workspace.close()


def archive_entries(entries):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        for name, kind, value in entries:
            info = tarfile.TarInfo(name)
            info.type = kind
            if kind in {tarfile.SYMTYPE, tarfile.LNKTYPE}:
                info.linkname = value
                archive.addfile(info)
            elif kind == tarfile.REGTYPE:
                info.size = len(value)
                archive.addfile(info, io.BytesIO(value))
            else:
                archive.addfile(info)
    return output.getvalue()


@pytest.mark.parametrize("entries", [
    [("../escape", tarfile.REGTYPE, b"secret")],
    [("/absolute", tarfile.REGTYPE, b"secret")],
    [("a", tarfile.SYMTYPE, "../external"), ("a/file", tarfile.REGTYPE, b"secret")],
    [("a/file", tarfile.REGTYPE, b"secret"), ("a", tarfile.SYMTYPE, "../external")],
    [("a", tarfile.LNKTYPE, "../external")],
    [("device", tarfile.CHRTYPE, "")],
    [("a", tarfile.REGTYPE, b"one"), ("./a", tarfile.REGTYPE, b"two")],
])
def test_archive_rejects_traversal_links_special_entries_and_duplicates(tmp_path, entries):
    with pytest.raises(StoopwatchError):
        restore_tree(archive_entries(entries), tmp_path / "restore")
    assert not (tmp_path / "escape").exists()


def test_archive_expands_hardlinks_preserves_symlinks_and_accepts_posix_prefix(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "file").write_bytes(b"content")
    (root / "same").hardlink_to(root / "file")
    (root / "dangling").symlink_to("../outside")
    restored = tmp_path / "restored"
    archive = tmp_path / "links.tar.gz"
    snapshot_tree(root, archive)
    restore_tree(archive, restored)
    assert (restored / "same").read_bytes() == b"content"
    assert (restored / "same").stat().st_ino != (restored / "file").stat().st_ino
    assert os.readlink(restored / "dangling") == "../outside"
    restore_tree(archive_entries([("./", tarfile.DIRTYPE, ""), ("./package/file", tarfile.REGTYPE, b"npm")]), tmp_path / "npm")
    assert (tmp_path / "npm/package/file").read_bytes() == b"npm"


async def test_repository_exceeds_former_file_and_byte_limits_on_configured_scratch(tmp_path):
    # Exceed all former limits together: 2,000 files, 2 MB per file, 32 MB total.
    files = {f"modules/{index}.txt": f"module {index}\n".encode() + b"context\n" * 2048
             for index in range(2200)}
    files["large.txt"] = b"large source\n" * 300_000
    assert len(files) > 2000
    assert len(files["large.txt"]) > 2 * 1024 * 1024
    assert sum(map(len, files.values())) > 32 * 1024 * 1024
    source = await repository(tmp_path / "large-origin", files)
    scratch = tmp_path / "mounted-volume" / "configured-scratch"
    workspace = await Workspace.create(scratch, git, source.as_uri(), "main")
    assert workspace.root.is_relative_to(scratch)
    assert len((await git(["ls-files", "-z"], workspace.path)).split("\0")) - 1 == len(files)
    await workspace.assert_unchanged()
    archive = tmp_path / "workspace.tar.gz"
    await workspace.snapshot(archive)
    await workspace.close()
    restored = await Workspace.create(scratch, git, source.as_uri(), "main", archive)
    assert restored.root.is_relative_to(scratch)
    for name in ("large.txt", "modules/0.txt", "modules/2199.txt"):
        assert (restored.path / name).read_bytes() == files[name]
    await restored.assert_unchanged()
    await restored.close()
    assert not list(scratch.iterdir())


async def test_cancelled_archive_restore_finishes_before_cleanup_even_after_repeated_cancel(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    root = scratch / "run"
    archive = archive_entries([("first.txt", tarfile.REGTYPE, b"first"),
                               ("nested/second.txt", tarfile.REGTYPE, b"private source")])
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    cleanup_started = asyncio.Event()
    original_chmod = Path.chmod
    second_member_created = False

    def pause_after_first_member(path, *args, **kwargs):
        original_chmod(path, *args, **kwargs)
        if path == root / "first.txt":
            entered.set()
            assert release.wait(5), "The test did not release its restore thread"

    monkeypatch.setattr(Path, "chmod", pause_after_first_member)

    def restore():
        nonlocal second_member_created
        try:
            restore_tree(archive, root)
            second_member_created = (root / "nested/second.txt").exists()
        finally:
            finished.set()

    async def operation():
        try:
            await archive_io(restore)
        finally:
            cleanup_started.set()
            await asyncio.to_thread(shutil.rmtree, scratch, True)

    task = asyncio.create_task(operation())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert not cleanup_started.is_set()
            assert (root / "first.txt").exists()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert finished.is_set() and second_member_created
        assert cleanup_started.is_set() and not scratch.exists()
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.to_thread(finished.wait, 5)
        shutil.rmtree(scratch, ignore_errors=True)
