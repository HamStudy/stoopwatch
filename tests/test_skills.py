import asyncio
import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest
from workspace_fixtures import commit, git, repository

from stoopwatch.domain import StoopwatchError
from stoopwatch.skills import SkillsResolver, content_hash
from stoopwatch.workspace import restore_tree, snapshot_tree

GUIDANCE = b"---\nname: repair\ndescription: Repair carefully\n---\nGuidance\n"


def lock(workspace, entries, version=2):
    (workspace / "skills-lock.json").write_text(json.dumps({"version": version, "skills": entries}))


def packed(files):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for path, content in files.items():
            entry = tarfile.TarInfo(path)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    return data.getvalue()


def test_hashes_match_skills_1_11_oracle_with_unicode_crlf_and_binary():
    # Generated from exact skills@1.11.0 hashSkillFiles and its legacy
    # Intl/localeCompare algorithm. Runtime/tests require no Node process.
    files = {"SKILL.md": GUIDANCE, "Ä.md": b"umlaut\r\n", "a.md": b"a\n", "A.md": b"capital\n",
             "z.md": b"last\n", "nested/😀.bin": b"\0\r\n\xff"}
    assert content_hash(files, 1) == "9f85ececa5b231777bc13515a10075eba3bf42651f913b9bdec98cffd773f617"
    assert content_hash(files, 2) == "f4b56f24834419484d1b89fae14ed7f9647ff1d2ebf5d452702f36b025f73992"


@pytest.mark.parametrize("version", [1, 2])
async def test_git_locked_commit_with_support_files_symlinks_and_per_entry_errors(tmp_path, version):
    files = {"SKILL.md": GUIDANCE, "scripts/check.sh": b"#!/bin/sh\necho check\n", "alias.md": b"shared\n"}
    source = await repository(tmp_path / "source", {"skills/repair/SKILL.md": GUIDANCE,
        "skills/repair/scripts/check.sh": files["scripts/check.sh"], "shared.txt": files["alias.md"]})
    (source / "skills/repair/alias.md").symlink_to("../../shared.txt")
    (source / "skills/repair/outside").symlink_to("/etc/passwd")
    (source / "skills/repair/loop").symlink_to(".")
    pinned = await commit(source)
    (source / "skills/repair/SKILL.md").write_text("upstream changed")
    await commit(source)
    workspace = tmp_path / "project"
    workspace.mkdir()
    entry = {"source": source.as_uri(), "sourceType": "gitlab", "skillPath": "skills/repair/SKILL.md",
             "computedHash": content_hash(files, version), "commit": pinned}
    lock(workspace, {"repair": entry, "broken": {**entry, "skillName": "repair", "computedHash": "0" * 64},
                     "invalid": {**entry, "computedHash": 42}}, version)
    result = await SkillsResolver(tmp_path / "scratch", git).restore(workspace, tmp_path / "installed")
    ready, broken, invalid = result
    assert ready["status"] == "ready" and ready["commit"] == pinned
    assert set(ready["files"]) == set(files)
    assert {"symlink_cycle", "symlink_outside_repository"} <= set(ready["warnings"])
    assert ready["source_paths"]["alias.md"] == ["shared.txt", "skills/repair/alias.md"]
    for path, content in files.items():
        assert (Path(ready["path"]) / path).read_bytes() == content
    assert broken["code"] == "integrity_mismatch" and invalid["code"] == "invalid_lock"
    assert list((tmp_path / "scratch").iterdir()) == []


async def test_local_lock_symlink_yaml_frontmatter_rename_and_secret_provenance(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    folder = workspace / "guidance/repair"
    folder.mkdir(parents=True)
    original = b'---\nname: original\ndescription: >\n  Multi-line\n  description\n---\nGuide\n'
    (folder / "SKILL.md").write_bytes(original)
    (workspace / ".env").write_bytes(b"PRIVATE_VALUE=secret")
    (folder / "alias.md").symlink_to("../../.env")
    files = {"SKILL.md": original.replace(b"name: original", b"name: repair"), "alias.md": b"PRIVATE_VALUE=secret"}
    lock(workspace, {"repair": {"source": "./guidance", "sourceType": "local", "skillName": "original",
                               "computedHash": content_hash(files, 2)}})
    (workspace / "skills-lock.json").rename(workspace / "actual-lock.json")
    (workspace / "skills-lock.json").symlink_to("actual-lock.json")
    [result] = await SkillsResolver(tmp_path / "scratch", git).restore(workspace, tmp_path / "installed")
    assert result["status"] == "ready" and result["description"] == "Multi-line description"
    assert result["source_paths"]["alias.md"] == [".env", "guidance/repair/alias.md"]
    assert (Path(result["path"]) / "SKILL.md").read_bytes() == files["SKILL.md"]


async def test_npm_uses_exact_lock_tarball_without_installer_and_keeps_all_files(tmp_path):
    files = {"SKILL.md": GUIDANCE, **{f"support/{i}.txt": f"file {i}".encode() for i in range(1005)}}
    archive = packed({f"./package/skills/repair/{name}": content for name, content in files.items()})
    workspace = tmp_path / "project"
    workspace.mkdir()
    lock(workspace, {"repair": {"source": "@example/guidance", "sourceType": "node_modules", "version": "1.2.3",
                               "computedHash": content_hash(files, 2)}})
    (workspace / "package-lock.json").write_text(json.dumps({"packages": {"node_modules/@example/guidance": {
        "version": "1.2.3", "resolved": "https://registry.example/guidance-1.2.3.tgz"}}}))
    requests = []

    async def fetch(url):
        requests.append(url)
        assert url == "https://registry.example/guidance-1.2.3.tgz"
        return archive

    [result] = await SkillsResolver(tmp_path / "scratch", git, fetch).restore(workspace, tmp_path / "installed")
    assert result["status"] == "ready" and len(result["files"]) == 1006
    assert requests == ["https://registry.example/guidance-1.2.3.tgz"]


@pytest.mark.parametrize("modern", [False, True])
async def test_well_known_manifest_and_artifact_integrity(tmp_path, modern):
    files = {"SKILL.md": GUIDANCE, "support/notes.md": b"notes"}
    archive = packed(files)
    workspace = tmp_path / "project"
    workspace.mkdir()
    lock(workspace, {"repair": {"source": "https://guidance.example", "sourceType": "well-known",
                               "computedHash": content_hash(files, 2)}})
    skill = {"name": "repair", "files": list(files)}
    if modern:
        skill = {"name": "repair", "type": "archive", "url": "repair.tgz", "digest": "sha256:" + hashlib.sha256(archive).hexdigest()}

    async def fetch(url):
        prefix = "https://guidance.example/.well-known/agent-skills/"
        assert url.startswith(prefix)
        path = url.removeprefix(prefix)
        if path == "index.json":
            return json.dumps({"skills": [skill]}).encode()
        if path == "repair.tgz":
            return archive
        return files[path.removeprefix("repair/")]

    [result] = await SkillsResolver(tmp_path / "scratch", git, fetch).restore(workspace, tmp_path / "installed")
    assert result["status"] == "ready" and result["files"] == sorted(files)
    if modern:
        skill["digest"] = "sha256:" + "0" * 64
        [bad] = await SkillsResolver(tmp_path / "scratch", git, fetch).restore(workspace, tmp_path / "other")
        assert bad["code"] == "integrity_mismatch"


async def test_malformed_or_external_locks_and_sources_have_safe_errors(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    (tmp_path / "outside").write_text('{"version":2,"skills":{}}')
    (workspace / "skills-lock.json").symlink_to("../outside")
    resolver = SkillsResolver(tmp_path / "scratch", git)
    [result] = await resolver.restore(workspace, tmp_path / "installed")
    assert result["status"] == "error" and result["code"] == "unsafe_source"
    (workspace / "skills-lock.json").unlink()
    lock(workspace, {"outside": {"sourceType": "local", "source": "/etc", "computedHash": "0" * 64},
                     "download": {"sourceType": "download", "source": "https://secret@example.com/SKILL.md", "computedHash": "0" * 64},
                     "missing": {"sourceType": "local", "source": "missing", "computedHash": "0" * 64}})
    results = await resolver.restore(workspace, tmp_path / "installed")
    assert len(results) == 3 and all(row["status"] == "error" for row in results)
    assert "secret" not in json.dumps(results) and "/etc" not in json.dumps(results)


async def test_single_file_scope_keeps_explicit_warning_and_unexpected_errors_propagate(tmp_path):
    workspace = await repository(tmp_path / "project", {"guidance/SKILL.md": GUIDANCE, "guidance/extra": b"unlocked"})
    lock(workspace, {"repair": {"source": "guidance", "sourceType": "local", "computedHashScope": "skill-file",
                               "computedHash": content_hash({"SKILL.md": GUIDANCE}, 2)}})
    [result] = await SkillsResolver(tmp_path / "scratch", git).restore(workspace, tmp_path / "installed")
    assert result["files"] == ["SKILL.md"] and "only_skill_file_is_locked" in result["warnings"]
    lock(workspace, {"repair": {"source": "https://example.com/SKILL.md", "sourceType": "download", "computedHash": "0" * 64}})

    async def unexpected(_):
        raise TypeError("internal bug")

    with pytest.raises(TypeError, match="internal bug"):
        await SkillsResolver(tmp_path / "scratch", git, unexpected).restore(workspace, tmp_path / "other")


async def test_workflow_cached_skills_rebind_after_restart_without_source_or_network(tmp_path, monkeypatch):
    from stoopwatch.capabilities.hunch.workflow import Workflow

    root = tmp_path / "job"
    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    (root / "skills").mkdir()
    (workspace / "guidance").mkdir()
    (workspace / "guidance/SKILL.md").write_bytes(GUIDANCE)
    lock(workspace, {"repair": {"source": "guidance", "sourceType": "local",
                               "computedHash": content_hash({"SKILL.md": GUIDANCE}, 2)}})
    workflow = object.__new__(Workflow)
    stored = {}
    [skill], changed = await workflow._skills(root, 1, stored, workspace, git)
    assert not changed and Path(skill["path"]).is_absolute()
    assert str(root) not in json.dumps(stored)
    other = tmp_path / "restarted"
    archive = tmp_path / "skills.tar.gz"
    snapshot_tree(root, archive)
    restore_tree(archive, other)
    (other / "workspace/guidance/SKILL.md").unlink()

    async def forbidden_restore(*_):
        raise AssertionError("A cached skill must not restore from its source again")

    monkeypatch.setattr(SkillsResolver, "restore", forbidden_restore)
    [rebound], changed = await workflow._skills(other, 1, stored, other / "workspace", git)
    assert not changed and Path(rebound["path"]).is_relative_to(other)
    assert (Path(rebound["path"]) / "SKILL.md").read_bytes() == GUIDANCE
    (Path(rebound["path"]) / "SKILL.md").write_bytes(b"tampered cached skill")
    with pytest.raises(StoopwatchError, match="verified skill snapshot changed"):
        await workflow._skills(other, 1, stored, other / "workspace", git)


async def test_workflow_lock_change_replaces_only_a_fully_prepared_snapshot(tmp_path, monkeypatch):
    from stoopwatch.capabilities.hunch.workflow import Workflow

    root = tmp_path / "job"
    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    (root / "skills").mkdir()
    (workspace / "guidance").mkdir()
    source = workspace / "guidance/SKILL.md"
    source.write_bytes(GUIDANCE)
    entry = {"source": "guidance", "sourceType": "local", "computedHash": content_hash({"SKILL.md": GUIDANCE}, 2)}
    lock(workspace, {"repair": entry})
    workflow, stored = object.__new__(Workflow), {}
    [original], _ = await workflow._skills(root, 1, stored, workspace, git)
    saved = json.loads(json.dumps(stored))
    changed_guidance = GUIDANCE + b"New verified guidance\n"
    source.write_bytes(changed_guidance)
    lock(workspace, {"repair": {**entry, "computedHash": content_hash({"SKILL.md": changed_guidance}, 2)}})

    async def interrupted(*_):
        raise TypeError("unexpected restore failure")

    with monkeypatch.context() as patch:
        patch.setattr(SkillsResolver, "restore", interrupted)
        with pytest.raises(TypeError, match="unexpected restore failure"):
            await workflow._skills(root, 1, stored, workspace, git)
    assert stored == saved
    assert (Path(original["path"]) / "SKILL.md").read_bytes() == GUIDANCE
    assert len(list((root / "skills").iterdir())) == 1
    [updated], changed = await workflow._skills(root, 1, stored, workspace, git)
    assert changed and (Path(updated["path"]) / "SKILL.md").read_bytes() == changed_guidance
    assert not await asyncio.to_thread(Path(original["path"]).exists)
    assert len(list((root / "skills").iterdir())) == 1


@pytest.mark.parametrize("version", [1, 2])
async def test_matching_canonical_install_is_reused_without_network_including_aliases(tmp_path, version):
    workspace = tmp_path / "project"
    installed = workspace / ".agents/skills/repair"
    installed.mkdir(parents=True)
    files = {"SKILL.md": GUIDANCE, "references/detail.md": b"Project-specific detail."}
    for path, content in files.items():
        target = installed / path
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(content)
    entry = {"source": "https://unreachable.invalid/skills.git", "sourceType": "gitlab",
             "skillName": "upstream-name", "commit": "a" * 40, "computedHash": content_hash(files, version)}
    lock(workspace, {"repair": entry}, version)

    async def unavailable(*_):
        raise AssertionError("A verified installed skill must not fetch or clone its upstream")

    [result] = await SkillsResolver(tmp_path / "scratch", unavailable, unavailable).restore(
        workspace, tmp_path / "prepared")
    assert result["status"] == "ready" and result["commit"] == entry["commit"]
    assert result["source"] == entry["source"] and result["source_type"] == "gitlab"
    assert result["source_paths"]["SKILL.md"] == [".agents/skills/repair/SKILL.md"]
    for path, content in files.items():
        assert (Path(result["path"]) / path).read_bytes() == content
    assert (installed / "SKILL.md").read_bytes() == GUIDANCE


@pytest.mark.parametrize("existing", [b"modified", None])
async def test_missing_or_changed_canonical_install_restores_recorded_source(tmp_path, existing):
    workspace = tmp_path / "project"
    source = workspace / "guidance"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_bytes(GUIDANCE)
    installed = workspace / ".agents/skills/repair"
    installed.mkdir(parents=True)
    if existing is not None:
        (installed / "SKILL.md").write_bytes(existing)
    lock(workspace, {"repair": {"source": "guidance", "sourceType": "local",
                               "computedHash": content_hash({"SKILL.md": GUIDANCE}, 2)}})
    [result] = await SkillsResolver(tmp_path / "scratch", git).restore(workspace, tmp_path / "prepared")
    assert result["status"] == "ready"
    assert (Path(result["path"]) / "SKILL.md").read_bytes() == GUIDANCE
    assert result["source_paths"]["SKILL.md"] == ["guidance/SKILL.md"]
    # Investigation never changes the checked-out source or its installed skills.
    if existing is not None:
        assert (installed / "SKILL.md").read_bytes() == existing
    else:
        assert not (installed / "SKILL.md").exists()


async def test_post_install_validation_rejects_invalid_alias_without_losing_other_skills(tmp_path):
    workspace = tmp_path / "project"
    (workspace / "guidance").mkdir(parents=True)
    (workspace / "guidance/SKILL.md").write_bytes(GUIDANCE)
    aliased = GUIDANCE.replace(b"name: repair", b"name: repair_alias")
    lock(workspace, {
        "repair_alias": {"source": "guidance", "sourceType": "local", "skillName": "repair",
                         "computedHash": content_hash({"SKILL.md": aliased}, 2)},
        "repair": {"source": "guidance", "sourceType": "local", "computedHash": content_hash({"SKILL.md": GUIDANCE}, 2)},
    })
    bad, good = await SkillsResolver(tmp_path / "scratch", git).restore(workspace, tmp_path / "prepared")
    assert bad["status"] == "error" and bad["code"] == "invalid_skill"
    assert bad["lock_name"] == "repair_alias" and not (tmp_path / "prepared/repair_alias").exists()
    assert good["status"] == "ready" and good["name"] == good["lock_name"] == "repair"


async def test_normalized_names_preserve_lock_identity_and_make_collisions_explicit(tmp_path):
    workspace = tmp_path / "project"
    (workspace / "guidance").mkdir(parents=True)
    (workspace / "guidance/SKILL.md").write_bytes(GUIDANCE)
    alias = "ｒｅｐａｉｒ"
    installed = GUIDANCE.replace(b"name: repair", f"name: {json.dumps(alias, ensure_ascii=False)}".encode())
    lock(workspace, {
        alias: {"source": "guidance", "sourceType": "local", "skillName": "repair",
                "computedHash": content_hash({"SKILL.md": installed}, 2)},
        "repair": {"source": "guidance", "sourceType": "local", "computedHash": content_hash({"SKILL.md": GUIDANCE}, 2)},
    })
    good, conflict = await SkillsResolver(tmp_path / "scratch", git).restore(workspace, tmp_path / "prepared")
    assert good["status"] == "ready" and good["name"] == "repair" and good["lock_name"] == alias
    assert Path(good["path"]).name == alias
    assert (Path(good["path"]) / "SKILL.md").read_bytes() == installed
    assert conflict["code"] == "skill_name_conflict" and conflict["lock_name"] == "repair"
    assert not (tmp_path / "prepared/repair").exists()


async def test_official_optional_name_uses_original_directory_during_source_discovery(tmp_path):
    workspace = tmp_path / "project"
    guidance = b"---\ndescription: Working guidance\n---\nUse source evidence.\n"
    for name in ("repair", "other"):
        directory = workspace / "guidance" / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_bytes(guidance)
    lock(workspace, {"repair": {"source": "guidance", "sourceType": "local",
                               "computedHash": content_hash({"SKILL.md": guidance}, 2)}})
    [result] = await SkillsResolver(tmp_path / "scratch", git).restore(workspace, tmp_path / "prepared")
    assert result["status"] == "ready" and result["name"] == "repair"
    assert result["source_paths"]["SKILL.md"] == ["guidance/repair/SKILL.md"]


async def test_cached_skill_names_are_migrated_from_verified_bytes_without_fetching(tmp_path, monkeypatch):
    from stoopwatch.capabilities.hunch.workflow import Workflow

    root = tmp_path / "job"
    workspace = root / "workspace"
    (workspace / "guidance").mkdir(parents=True)
    (root / "skills").mkdir()
    (workspace / "guidance/SKILL.md").write_bytes(GUIDANCE)
    alias = "ｒｅｐａｉｒ"
    installed = GUIDANCE.replace(b"name: repair", f"name: {json.dumps(alias, ensure_ascii=False)}".encode())
    lock(workspace, {alias: {"source": "guidance", "sourceType": "local", "skillName": "repair",
                             "computedHash": content_hash({"SKILL.md": installed}, 2)}})
    workflow = object.__new__(Workflow)
    stored = {}
    [prepared], _ = await workflow._skills(root, 1, stored, workspace, git)
    cache = stored["skills"]
    cache.pop("catalog_version")
    cache["rows"][0]["name"] = cache["rows"][0].pop("lock_name")
    (workspace / "guidance/SKILL.md").unlink()

    async def forbidden(*_):
        raise AssertionError("Migration must use the verified snapshot, not the upstream")

    monkeypatch.setattr(SkillsResolver, "restore", forbidden)
    [migrated], changed = await workflow._skills(root, 1, stored, workspace, git)
    assert not changed and migrated["name"] == "repair" and migrated["lock_name"] == alias
    assert migrated["path"] == prepared["path"] and stored["skills"]["catalog_version"] == 1
    assert (Path(migrated["path"]) / "SKILL.md").read_bytes() == installed
