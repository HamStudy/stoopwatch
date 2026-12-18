"""Disposable real Git workspaces, backed by private PostgreSQL snapshots."""

import asyncio
import contextlib
import io
import json
import re
import shutil
import stat
import tarfile
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path, PurePosixPath

from .domain import StoopwatchError

Git = Callable[[list[str], Path | None], Awaitable[str]]


async def archive_io(operation, *args, **kwargs):
    """Join filesystem work before cancellation can delete its scratch directory."""
    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Cancelling to_thread does not stop its OS thread. Wait even through a
        # second cancellation so extraction cannot recreate already-cleaned data.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                pass
            except Exception:
                break
        with contextlib.suppress(Exception, asyncio.CancelledError):
            task.result()
        raise


def relative_path(value: str) -> PurePosixPath:
    if not isinstance(value, str):
        raise StoopwatchError("unsafe_archive", "Archive contains an unsafe path")
    path = PurePosixPath(value)
    if not value or path.is_absolute() or any(part in {"", ".", ".."} for part in value.split("/")) or "\x00" in value:
        raise StoopwatchError("unsafe_archive", "Archive contains an unsafe path")
    return path


def restore_tree(data: bytes | Path, destination: Path) -> None:
    """Stream file bodies and defer links; never follow archive links while writing."""
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    if any(destination.iterdir()):
        raise StoopwatchError("unsafe_archive", "Archive restoration requires an empty destination")
    names: set[str] = set()
    links: dict[str, str] = {}
    with (data.open("rb") if isinstance(data, Path) else io.BytesIO(data)) as source_archive, \
            tarfile.open(fileobj=source_archive, mode="r|*", stream=True) as archive:
        for member in archive:
            # Ordinary POSIX/npm archives use ./ prefixes; normalize without
            # allowing traversal, duplicate entries or writes through symlinks.
            if member.name.startswith("/") or ".." in member.name.split("/"):
                raise StoopwatchError("unsafe_archive", "Archive contains an unsafe path")
            name = "/".join(part for part in member.name.split("/") if part not in {"", "."})
            if not name and member.isdir():
                continue
            path = relative_path(name)
            if name in names or not (member.isdir() or member.isfile() or member.issym()):
                raise StoopwatchError("unsafe_archive", "Archive contains duplicate or unsupported entries")
            names.add(name)
            if any(parent.as_posix() in links for parent in path.parents):
                raise StoopwatchError("unsafe_archive", "Archive attempts to write through a symbolic link")
            if member.issym():
                if "\x00" in member.linkname:
                    raise StoopwatchError("unsafe_archive", "Archive contains an invalid symbolic link")
                links[name] = member.linkname
                continue
            target = destination.joinpath(*path.parts)
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if member.isdir():
                target.mkdir(exist_ok=True, mode=0o700)
            else:
                source = archive.extractfile(member)
                if source is None:
                    raise StoopwatchError("unsafe_archive", "Archive file data is missing")
                with source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(0o700 if member.mode & 0o111 else 0o600)
    # A later link may name an ancestor of an earlier file. Validate every path
    # before installing any links, so even hostile archive order cannot escape.
    if any(parent.as_posix() in links for name in names for parent in PurePosixPath(name).parents):
        raise StoopwatchError("unsafe_archive", "Archive attempts to write through a symbolic link")
    for name, link in links.items():
        target = destination.joinpath(*PurePosixPath(name).parts)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        target.symlink_to(link)


def snapshot_tree(root: Path, destination: Path, *, exclude: frozenset[str] = frozenset()) -> None:
    """Stream a workspace archive to configured scratch; never buffer it in RAM."""
    if destination.resolve().is_relative_to(root.resolve()):
        raise StoopwatchError("invalid_request", "Snapshot archive must be outside its source tree")
    with destination.open("wb") as output, tarfile.open(fileobj=output, mode="w:gz", dereference=False) as archive:
        def add(directory: Path) -> None:
            for item in sorted(directory.iterdir()):
                if item.relative_to(root).as_posix() in exclude:
                    continue
                mode = item.lstat().st_mode
                if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
                    raise StoopwatchError("unsafe_archive", "Workspace contains a socket, device or unsupported entry")
                info = archive.gettarinfo(item, arcname=item.relative_to(root).as_posix())
                if stat.S_ISREG(mode):
                    # A workspace may contain ordinary hardlinked build output.
                    # Store its bytes independently rather than emitting extraction links.
                    info.type, info.linkname, info.size = tarfile.REGTYPE, "", item.stat().st_size
                    with item.open("rb") as content:
                        archive.addfile(info, content)
                else:
                    archive.addfile(info)
                if stat.S_ISDIR(mode):
                    add(item)
        add(root)


class Workspace:
    def __init__(self, root: Path, git: Git, metadata: dict):
        self.root, self.git = root, git
        self.path, self.state_dir, self.skills_dir = root / "repo", root / "state", root / "skills"
        self.url, self.branch, self.base_commit = metadata["url"], metadata["branch"], metadata["base_commit"]
        self.dependencies: dict[str, str] = metadata["dependencies"]

    @classmethod
    async def create(cls, work_root: Path, git: Git, url: str, branch: str | None = None,
                     archive: bytes | Path | None = None) -> "Workspace":
        await asyncio.to_thread(work_root.mkdir, parents=True, exist_ok=True, mode=0o700)
        root = Path(tempfile.mkdtemp(prefix="workspace-", dir=work_root))
        try:
            if archive is not None:
                await archive_io(restore_tree, archive, root)
                workspace = await cls.load(root, git)
                if workspace.url != url or branch is not None and workspace.branch != branch:
                    raise StoopwatchError("conflict", "Workspace snapshot belongs to another repository or branch")
                return workspace
            if not isinstance(url, str) or not url or url.startswith("-"):
                raise StoopwatchError("invalid_request", "A repository clone URL is required")
            argv = ["clone", "--depth=1", "--recurse-submodules", "--shallow-submodules"]
            if branch is not None:
                if not branch or branch.startswith("-"):
                    raise StoopwatchError("invalid_request", "A valid source branch is required")
                argv.extend(["--branch", branch])
            argv.extend(["--", url, str(root / "repo")])
            await git(argv, None)
            base = (await git(["rev-parse", "HEAD"], root / "repo")).strip()
            selected_branch = branch or (await git(["branch", "--show-current"], root / "repo")).strip() or None
            metadata = {"version": 1, "url": url, "branch": selected_branch, "base_commit": base, "dependencies": {}}
            workspace = cls(root, git, metadata)
            workspace.state_dir.mkdir(mode=0o700)
            workspace.skills_dir.mkdir(mode=0o700)
            workspace.dependencies = await workspace._dependency_pins()
            await workspace.assert_dependencies_unchanged()
            workspace._save_metadata()
            return workspace
        except BaseException:
            await asyncio.to_thread(shutil.rmtree, root)
            raise

    @classmethod
    async def load(cls, root: Path, git: Git) -> "Workspace":
        metadata_path = root / "metadata.json"
        if metadata_path.is_symlink() or not metadata_path.is_file():
            raise StoopwatchError("unsafe_archive", "Workspace metadata is missing")
        metadata = json.loads(metadata_path.read_text())
        if not isinstance(metadata, dict) or metadata.get("version") != 1 or not isinstance(metadata.get("url"), str) or not {"branch", "base_commit", "dependencies"} <= metadata.keys():
            raise StoopwatchError("unsafe_archive", "Workspace metadata is invalid")
        for name in ("repo", "state", "skills"):
            path = root / name
            if path.is_symlink() or not path.is_dir():
                raise StoopwatchError("unsafe_archive", "Workspace directories are invalid")
        if (root / "repo/.git").is_symlink() or not (root / "repo/.git").is_dir():
            raise StoopwatchError("unsafe_archive", "Workspace Git metadata is invalid")
        workspace = cls(root, git, metadata)
        await workspace._validate_metadata()
        return workspace

    def _save_metadata(self) -> None:
        (self.root / "metadata.json").write_text(json.dumps({"version": 1, "url": self.url, "branch": self.branch,
            "base_commit": self.base_commit, "dependencies": self.dependencies}, sort_keys=True))

    async def _validate_metadata(self) -> None:
        if not isinstance(self.base_commit, str) or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", self.base_commit) is None:
            raise StoopwatchError("unsafe_archive", "Workspace base commit is invalid")
        if not isinstance(self.dependencies, dict) or any(not isinstance(key, str) or not isinstance(value, str)
                                                         for key, value in self.dependencies.items()):
            raise StoopwatchError("unsafe_archive", "Workspace dependency metadata is invalid")
        # Resolve the recorded object, not a branch which may have moved remotely.
        actual = (await self.git(["rev-parse", "--verify", self.base_commit + "^{commit}"], self.path)).strip()
        if actual != self.base_commit or await self._dependency_pins() != self.dependencies:
            raise StoopwatchError("conflict", "Workspace snapshot does not match its frozen source graph")

    async def _dependency_pins(self) -> dict[str, str]:
        result: dict[str, str] = {}

        async def visit(directory: Path, revision: str, prefix: str) -> None:
            entries = await self.git(["ls-tree", "-rz", "--full-tree", revision], directory)
            for entry in entries.split("\0"):
                if not entry:
                    continue
                attributes, name = entry.split("\t", 1)
                mode, _, commit = attributes.split(" ")
                if mode != "160000":
                    continue
                relative_path(name)
                path = directory / name
                if path.is_symlink() or not path.is_dir() or not path.resolve().is_relative_to(self.path.resolve()):
                    raise StoopwatchError("source_unavailable", "A pinned submodule is unavailable or replaced by a link")
                mounted = f"{prefix}{name}"
                result[mounted] = commit
                await visit(path, commit, mounted + "/")

        await visit(self.path, self.base_commit, "")
        return result

    async def assert_dependencies_unchanged(self) -> None:
        for name, expected in self.dependencies.items():
            relative_path(name)
            path = self.path / name
            if path.is_symlink() or not path.is_dir() or not path.resolve().is_relative_to(self.path.resolve()):
                raise StoopwatchError("submodule_changed", "A source submodule changed during investigation")
            head = (await self.git(["rev-parse", "HEAD"], path)).strip()
            dirty = await self.git(["status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching"], path)
            if head != expected or dirty:
                raise StoopwatchError("submodule_changed", "A source submodule changed during investigation")

    async def snapshot(self, destination: Path) -> None:
        self._save_metadata()
        await archive_io(snapshot_tree, self.root, destination)

    async def assert_unchanged(self) -> None:
        """Ensure commit provenance still describes every file exposed to Hunch."""
        head = (await self.git(["rev-parse", "HEAD"], self.path)).strip()
        dirty = await self.git(["status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching"], self.path)
        if head != self.base_commit or dirty:
            raise StoopwatchError("source_changed", "The source checkout changed during investigation")
        await self.assert_dependencies_unchanged()

    async def close(self) -> None:
        await asyncio.to_thread(shutil.rmtree, self.root, True)
