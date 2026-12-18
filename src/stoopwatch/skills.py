"""Restore every locked skill as verified files; never execute installers or skill code."""

import asyncio
import hashlib
import io
import json
import re
import shutil
import stat
import tarfile
import tempfile
import zipfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

from .domain import StoopwatchError
from .workspace import Git, relative_path, restore_tree

Fetch = Callable[[str], Awaitable[bytes]]
EXCLUDED_DIRS = {".git", "__pycache__", "__pypackages__"}
FRONTMATTER = re.compile(r"^(\ufeff?\s*---\r?\n)(.*?)(\r?\n---(?:\r?\n|$))", re.DOTALL)


def content_hash(files: dict[str, bytes], version: int) -> str:
    """Match skills 1.11's portable v2 and installed-tree legacy v1 contracts."""
    if version == 1:
        from icu import Collator, Locale
        order = Collator.createInstance(Locale("en_US")).getSortKey
        names = sorted((name for name in files if "node_modules" not in name.split("/")[:-1]), key=order)
    elif version == 2:
        names = sorted(files, key=lambda name: name.replace("\\", "/").encode())
    else:
        raise StoopwatchError("invalid_lock", "Unsupported skill lock version")
    digest = hashlib.sha256()
    for name in names:
        content = files[name]
        digest.update(name.replace("\\", "/").encode())
        if version == 2:
            if b"\0" not in content:
                content = content.replace(b"\r\n", b"\n")
            digest.update(b"\0" + str(len(content)).encode() + b"\0")
        digest.update(content)
    return digest.hexdigest()


def _inside(root: Path, path: Path) -> Path:
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root.resolve()) or ".git" in [part.lower() for part in resolved.relative_to(root.resolve()).parts]:
        raise StoopwatchError("unsafe_source", "Skill source escapes its authorized repository")
    return resolved


def _rename(content: bytes, name: str) -> bytes:
    # skills-lock aliases hash the installed name, so preserve npx skills' exact
    # frontmatter rename without implementing skill parsing or presentation.
    raw = content.decode("utf-8")
    match = FRONTMATTER.match(raw)
    if match is None:
        return content
    scalar = name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", name) and name.lower() not in {"true", "false", "null"} else json.dumps(name, ensure_ascii=False)
    line = "name: " + scalar
    lines = re.split(r"\r?\n", match[2])
    start = next((index for index, value in enumerate(lines) if re.match(r"^name\s*:", value)), None)
    if start is None:
        lines.insert(0, line)
    else:
        end = start + 1
        while end < len(lines) and lines[end].startswith((" ", "\t")):
            end += 1
        lines[start:end] = [line]
    newline = "\r\n" if match[1].endswith("\r\n") else "\n"
    return (match[1] + newline.join(lines) + match[3] + raw[match.end():]).encode()


def collect_files(selected: Path, boundary: Path) -> tuple[dict[str, bytes], dict[str, list[str]], dict[str, int], list[str]]:
    files, paths, modes = {}, {}, {}
    warnings: set[str] = set()

    def visit(path: Path, relative: str, ancestors: set[Path]) -> None:
        try:
            actual = _inside(boundary, path)
        except (OSError, RuntimeError):
            warnings.add("broken_symlink")
            return
        except StoopwatchError:
            warnings.add("symlink_outside_repository")
            return
        if actual in ancestors:
            warnings.add("symlink_cycle")
            return
        mode = actual.stat().st_mode
        if stat.S_ISDIR(mode):
            for child in sorted(path.iterdir()):
                if child.name == "metadata.json" or child.name in EXCLUDED_DIRS:
                    continue
                visit(child, f"{relative}/{child.name}".lstrip("/"), ancestors | {actual})
        elif stat.S_ISREG(mode):
            files[relative] = actual.read_bytes()
            paths[relative] = sorted({path.relative_to(boundary).as_posix(), actual.relative_to(boundary.resolve()).as_posix()})
            modes[relative] = 0o700 if mode & 0o111 else 0o600
        else:
            raise StoopwatchError("unsafe_source", "Unsupported skill source file")

    visit(selected, "", set())
    return files, paths, modes, sorted(warnings)


def _verified_files(selected: Path, boundary: Path, entry: dict, name: str, version: int, *, rename: bool):
    files, paths, modes, warnings = collect_files(selected, boundary)
    if "SKILL.md" not in files:
        raise StoopwatchError("skill_missing", "The locked skill is missing SKILL.md")
    if rename and entry.get("skillName", name) != name:
        files["SKILL.md"] = _rename(files["SKILL.md"], name)
    if entry.get("computedHashScope") == "skill-file":
        files = {"SKILL.md": files["SKILL.md"]}
        warnings.append("only_skill_file_is_locked")
    elif entry.get("computedHashScope") is not None:
        raise StoopwatchError("invalid_lock", "Unsupported skill hash scope")
    if content_hash(files, version) != entry["computedHash"]:
        raise StoopwatchError("integrity_mismatch", "Skill files do not match their recorded lock hash")
    return files, paths, modes, warnings


async def _definition(directory: Path, name: str, scratch: Path):
    """Use an isolated standard library view; upstream owns all name/YAML rules."""
    from pydantic_ai.workspaces import LocalWorkspaceBackend
    from pydantic_ai_harness import Skills

    relative_path(name)
    if "/" in name:
        raise StoopwatchError("invalid_lock", "Invalid locked skill name")
    library = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="validate-", dir=scratch))
    try:
        actual = await asyncio.to_thread(directory.resolve)
        await asyncio.to_thread((library / name).symlink_to, actual, target_is_directory=True)
        catalog = await Skills(library, workspace=LocalWorkspaceBackend(scratch)).load()
        return catalog.skills[0] if len(catalog.skills) == 1 else None
    finally:
        await asyncio.to_thread(shutil.rmtree, library, True)


async def validate_skill_packages(rows: list[dict], work_root: Path) -> list[dict]:
    """Validate final installed bytes and migrate cached rows without refetching.

    The lock name remains the installed directory/hash identity. The official
    loader's canonical name is the tool/citation identity. Rejected packages are
    removed from this prepared library so they cannot collide with a valid one.
    """
    await asyncio.to_thread(work_root.mkdir, parents=True, exist_ok=True, mode=0o700)
    output, names = [], set()
    for row in rows:
        if row.get("status") != "ready":
            output.append(row)
            continue
        lock_name = row.get("lock_name", row["name"])
        directory = Path(row["path"])
        try:
            definition = await _definition(directory, lock_name, work_root)
            if definition is None:
                raise StoopwatchError("invalid_skill", "The installed skill is invalid under the official Agent Skills format")
            if definition.name in names:
                raise StoopwatchError("skill_name_conflict", "Another locked skill has the same canonical Agent Skills name; rename this lock entry")
            names.add(definition.name)
            output.append({**row, "lock_name": lock_name, "name": definition.name,
                           "description": definition.description})
        except (StoopwatchError, OSError, ValueError) as error:
            await asyncio.to_thread(shutil.rmtree, directory, True)
            output.append({"name": lock_name, "lock_name": lock_name, "status": "error",
                           "code": getattr(error, "kind", "skill_unavailable"),
                           "message": error.safe_message if isinstance(error, StoopwatchError)
                           else "The installed skill could not be validated"})
    return output


def _unpack(data: bytes, destination: Path) -> None:
    if zipfile.is_zipfile(io.BytesIO(data)):
        # Convert zip entries to the same audited tar extractor rather than
        # maintaining a second traversal/link implementation.
        converted = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as source, tarfile.open(fileobj=converted, mode="w") as output:
            for item in source.infolist():
                info = tarfile.TarInfo(item.filename.rstrip("/"))
                info.mode = item.external_attr >> 16
                if item.is_dir():
                    info.type = tarfile.DIRTYPE
                    output.addfile(info)
                elif stat.S_ISLNK(info.mode):
                    info.type, info.linkname = tarfile.SYMTYPE, source.read(item).decode()
                    output.addfile(info)
                else:
                    content = source.read(item)
                    info.size = len(content)
                    output.addfile(info, io.BytesIO(content))
        data = converted.getvalue()
    restore_tree(data, destination)


class SkillsResolver:
    def __init__(self, work_root: Path, git: Git, fetch: Fetch | None = None):
        self.work_root, self.git, self.fetch = work_root, git, fetch

    async def restore(self, workspace: Path, destination: Path) -> list[dict]:
        lock = workspace / "skills-lock.json"
        if not lock.exists() and not lock.is_symlink():
            return []
        try:
            value = json.loads(_inside(workspace, lock).read_bytes())
            if type(value.get("version")) is not int or value["version"] not in {1, 2} or not isinstance(value.get("skills"), dict):
                raise StoopwatchError("invalid_lock", "Invalid skills-lock.json document")
        except (OSError, ValueError, AttributeError, StoopwatchError) as error:
            return [{"name": "skills-lock.json", "status": "error", "code": getattr(error, "kind", "invalid_lock"),
                     "message": "Repair the project skills-lock.json and its repository-contained path"}]
        await asyncio.to_thread(self.work_root.mkdir, parents=True, exist_ok=True, mode=0o700)
        scratch = Path(tempfile.mkdtemp(prefix="skill-sources-", dir=self.work_root))
        cache: dict[tuple[str, str | None], Path] = {}
        output = []
        try:
            await asyncio.to_thread(destination.mkdir, parents=True, exist_ok=True, mode=0o700)
            for name, entry in value["skills"].items():
                try:
                    relative_path(name)
                    if "/" in name or not isinstance(entry, dict) or not isinstance(entry.get("source"), str) or not isinstance(entry.get("computedHash"), str) or not re.fullmatch(r"[a-f0-9]{64}", entry["computedHash"]):
                        raise StoopwatchError("invalid_lock", "Invalid locked skill identity or hash")
                    for field in ("skillName", "skillPath", "sourceUrl", "sourceType", "commit"):
                        if field in entry and not isinstance(entry[field], str):
                            raise StoopwatchError("invalid_lock", "Invalid locked skill source metadata")
                    prepared = await self._installed(workspace, entry, name, value["version"], scratch)
                    if prepared is None:
                        source, boundary, commit = await self._source(entry, workspace, scratch, cache, name)
                        selected, definition = await self._select(source, entry, name, scratch)
                        prepared = (await asyncio.to_thread(_verified_files, selected, boundary, entry, name,
                                                           value["version"], rename=True), definition, commit)
                    (files, paths, modes, warnings), definition, commit = prepared
                    description = definition.description
                    target = destination / name
                    if target.exists() or target.is_symlink():
                        raise StoopwatchError("conflict", "Skill destination must be empty before restoration")
                    for path, content in files.items():
                        filename = target / path
                        filename.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                        filename.write_bytes(content)
                        filename.chmod(modes[path])
                    output.append({"name": name, "status": "ready", "description": description, "path": str(target),
                                   "source": entry["source"], "source_type": entry.get("sourceType"), "commit": commit,
                                   "files": sorted(files), "source_paths": {path: paths[path] for path in files}, "warnings": warnings})
                except (StoopwatchError, OSError, ValueError, KeyError) as error:
                    output.append({"name": name, "status": "error", "code": getattr(error, "kind", "source_unavailable"),
                                   "message": error.safe_message if isinstance(error, StoopwatchError) else "Locked skill source could not be restored or verified"})
            return await validate_skill_packages(output, scratch)
        finally:
            await asyncio.to_thread(shutil.rmtree, scratch, True)

    async def _installed(self, workspace: Path, entry: dict, name: str, version: int, scratch: Path):
        """Reuse npx skills' canonical installed tree only when its lock still verifies."""
        installed = workspace / ".agents" / "skills" / name
        if not installed.exists():
            return None
        try:
            _inside(workspace, installed)
            selected, definition = await self._select(installed, {"skillName": name}, name, scratch)
            verified = await asyncio.to_thread(_verified_files, selected, workspace, entry, name,
                                               version, rename=False)
            return verified, definition, entry.get("commit")
        except (StoopwatchError, OSError, ValueError, KeyError):
            return None  # Changed or incomplete installs are restored from the recorded source.

    async def _select(self, root: Path, entry: dict, name: str, scratch: Path) -> tuple[Path, object]:
        expected = entry.get("skillName", name)
        if entry.get("skillPath"):
            path = root.joinpath(*relative_path(entry["skillPath"]).parts)
            if path.name.lower() == "skill.md":
                path = path.parent
            _inside(root, path)
            candidates = [path]
        else:
            candidates = []

            def discover(directory: Path, ancestors: set[Path]) -> None:
                try:
                    actual = _inside(root, directory)
                except (StoopwatchError, OSError, RuntimeError):
                    return
                if actual in ancestors:
                    return
                entries = list(directory.iterdir())
                if any(path.name.lower() == "skill.md" and path.is_file() for path in entries):
                    candidates.append(directory)
                for child in entries:
                    if child.name not in EXCLUDED_DIRS and child.is_dir():
                        discover(child, ancestors | {actual})

            discover(root, set())
        matches = []
        for candidate in candidates:
            try:
                _inside(root, candidate / "SKILL.md")
                original = await _definition(candidate, candidate.name, scratch)
                selected = await _definition(candidate, expected, scratch)
                # Name-omitted skills derive identity from their real directory.
                # Explicit names stored in differently named source folders can
                # still be selected using the lock's recorded skillName.
                if selected is not None and (original is None or original.name == selected.name):
                    matches.append((candidate, selected))
            except (StoopwatchError, OSError, ValueError):
                continue
        if len(matches) != 1:
            raise StoopwatchError("skill_missing", "The locked skill name or path is missing, invalid, or ambiguous")
        return matches[0]

    async def _source(self, entry: dict, workspace: Path, scratch: Path, cache: dict, name: str) -> tuple[Path, Path, str | None]:
        kind, source = entry.get("sourceType"), entry["source"]
        if kind == "local":
            if Path(source).is_absolute():
                raise StoopwatchError("unsafe_source", "Local skills must be inside their project repository")
            path = workspace / source
            _inside(workspace, path)
            return path, workspace, None
        if kind in {"git", "github", "gitlab"}:
            url = entry.get("sourceUrl", source)
            if kind == "github" and ":" not in url:
                url = "https://github.com/" + url
            ref = entry.get("commit") or entry.get("ref")
            if ref is not None and (not isinstance(ref, str) or not ref or ref.startswith("-") or any(part in ref for part in (":", "..", "\0", "\n"))):
                raise StoopwatchError("invalid_lock", "Invalid locked Git revision")
            key = (url, ref)
            if key not in cache:
                target = scratch / f"git-{len(cache)}"
                await self.git(["clone", "--depth=1", "--no-checkout", "--", url, str(target)], None)
                if ref is not None:
                    await self.git(["fetch", "--depth=1", "origin", ref], target)
                await self.git(["checkout", "--detach", "FETCH_HEAD" if ref else "HEAD"], target)
                await self.git(["submodule", "update", "--init", "--recursive", "--depth=1"], target)
                cache[key] = target
            target = cache[key]
            commit = (await self.git(["rev-parse", "HEAD"], target)).strip()
            if entry.get("commit") and entry["commit"] != commit:
                raise StoopwatchError("integrity_mismatch", "Git source does not match its locked commit")
            return target, target, commit
        target = Path(tempfile.mkdtemp(prefix="download-", dir=scratch))
        if kind == "node_modules":
            version = entry.get("version")
            if not isinstance(version, str) or not version or not re.fullmatch(r"(?:@[a-z0-9_.-]+/)?[a-z0-9_.-]+", source):
                raise StoopwatchError("invalid_lock", "npm skills require an exact recorded package version")
            url = None
            package_lock = workspace / "package-lock.json"
            if package_lock.exists():
                package = json.loads(_inside(workspace, package_lock).read_bytes()).get("packages", {}).get("node_modules/" + source, {})
                if package.get("version") == version:
                    url = package.get("resolved")
            if url is None:
                package = json.loads(await self._download(f"https://registry.npmjs.org/{quote(source, safe='')}/{quote(version, safe='')}"))
                if package.get("name") != source or package.get("version") != version:
                    raise StoopwatchError("integrity_mismatch", "Registry metadata does not match the locked npm package")
                url = package["dist"]["tarball"]
            await asyncio.to_thread(_unpack, await self._download(url), target)
        elif kind == "download":
            url = entry.get("sourceUrl", source)
            data = await self._download(url)
            if urlsplit(url).path.lower().endswith("/skill.md"):
                (target / "SKILL.md").write_bytes(data)
            else:
                await asyncio.to_thread(_unpack, data, target)
        elif kind == "well-known":
            base = entry.get("sourceUrl", source).rstrip("/")
            base = re.sub(r"/\.well-known/(?:agent-skills|skills)(?:/.*)?$", "", base)
            index_url = base + "/.well-known/agent-skills/index.json"
            index = json.loads(await self._download(index_url))
            matches = [value for value in index.get("skills", []) if value.get("name") == entry.get("skillName", name)]
            if len(matches) != 1:
                raise StoopwatchError("skill_missing", "The well-known index does not identify one locked skill")
            skill = matches[0]
            if "files" in skill:
                for path in skill["files"]:
                    relative_path(path)
                    content = await self._download(base + "/.well-known/agent-skills/" + quote(skill["name"], safe="") + "/" + quote(path, safe="/"))
                    file = target / path
                    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    file.write_bytes(content)
            else:
                data = await self._download(urljoin(index_url, skill["url"]))
                if "sha256:" + hashlib.sha256(data).hexdigest() != skill.get("digest"):
                    raise StoopwatchError("integrity_mismatch", "The well-known artifact digest does not match")
                if skill.get("type") == "skill-md":
                    (target / "SKILL.md").write_bytes(data)
                elif skill.get("type") == "archive":
                    await asyncio.to_thread(_unpack, data, target)
                else:
                    raise StoopwatchError("unsupported_source", "Unknown well-known artifact type")
        else:
            raise StoopwatchError("unsupported_source", "Skill source type is not supported")
        return target, target, None

    async def _download(self, url: str) -> bytes:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise StoopwatchError("unsafe_source", "Skill download requires an HTTP(S) URL without credentials")
        if self.fetch is None:
            raise StoopwatchError("source_unavailable", "Public skill downloads require a configured HTTP transport")
        return await self.fetch(url)
