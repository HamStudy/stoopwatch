#!/usr/bin/env python3
"""Apply and build the pinned Sentry bridge; export only verified runtime files."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "manifest.json"
RECEIPT = ".stoopwatch-build.json"
OVERLAY_MANIFEST = "stoopwatch-overlay.json"
ASSETS = Path("src/sentry/static/sentry/dist")


def digest(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def metadata() -> dict:
    return json.loads(MANIFEST.read_text())


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def safe_path(root: Path, relative: str) -> Path:
    path = root / relative
    require(
        not Path(relative).is_absolute() and ".." not in Path(relative).parts,
        f"Invalid manifest path: {relative}",
    )
    require(path.resolve().is_relative_to(root.resolve()), f"Path leaves tree: {relative}")
    return path


def verify_source(source: Path, *, patched: bool = True) -> None:
    manifest = metadata()
    key = "after" if patched else "before"
    for relative, entry in manifest["files"].items():
        require(
            digest(safe_path(source, relative)) == entry[key],
            f"Unexpected source content: {relative}; expected pinned {key} content",
        )
    for relative, expected in manifest["build_inputs"].items():
        require(digest(safe_path(source, relative)) == expected, f"Unexpected pinned build input: {relative}")


def apply(source: Path) -> None:
    try:
        verify_source(source)
    except ValueError:
        verify_source(source, patched=False)
        patch = HERE / metadata()["patch"]
        require(digest(patch) == metadata()["patch_sha256"], "Patch digest does not match manifest")
        subprocess.run(["git", "apply", "--check", str(patch)], cwd=source, check=True)
        subprocess.run(["git", "apply", str(patch)], cwd=source, check=True)
        verify_source(source)
        print("Applied pinned Hunch integration.")
    else:
        print("Pinned Hunch integration is already applied.")


def tree_hashes(root: Path) -> dict[str, str]:
    result = {}
    for path in sorted(root.rglob("*")):
        require(not path.is_symlink(), f"Unexpected build-output symlink: {path}")
        if path.is_file():
            result[path.relative_to(root).as_posix()] = digest(path)
    return result


def build(source: Path, allow_node_version_mismatch: bool = False) -> None:
    verify_source(source)
    node = subprocess.check_output(["node", "--version"], text=True).strip().removeprefix("v")
    pnpm = subprocess.check_output(["pnpm", "--version"], text=True).strip()
    expected_node = (source / ".node-version").read_text().strip()
    expected_pnpm = json.loads((source / "package.json").read_text())["packageManager"].split("@")[1]
    require(
        node == expected_node or allow_node_version_mismatch, f"Use pinned Node {expected_node}, found {node}"
    )
    require(pnpm == expected_pnpm, f"Use pinned pnpm {expected_pnpm}, found {pnpm}")
    (source / RECEIPT).unlink(missing_ok=True)
    if (source / ASSETS).exists():
        shutil.rmtree(source / ASSETS)
    subprocess.run(["pnpm", "run", "build-production"], cwd=source, check=True)
    verify_source(source)
    require((source / ASSETS / "entrypoints/app.js").is_file(), "Build did not produce app.js")
    receipt = {
        "source_commit": metadata()["source_commit"],
        "patch_sha256": metadata()["patch_sha256"],
        "node": node,
        "pnpm": pnpm,
        "assets": tree_hashes(source / ASSETS),
    }
    (source / RECEIPT).write_text(json.dumps(receipt, indent=2) + "\n")
    print("Clean production build verified and recorded.")


def export(source: Path, output: Path) -> None:
    verify_source(source)
    receipt = json.loads((source / RECEIPT).read_text())
    manifest = metadata()
    require(
        receipt["source_commit"] == manifest["source_commit"]
        and receipt["patch_sha256"] == manifest["patch_sha256"],
        "Build receipt is stale; rebuild",
    )
    require(receipt["assets"] == tree_hashes(source / ASSETS), "Build assets changed; rebuild")
    require(not output.exists(), "Choose a new output directory; export does not overwrite artifacts")
    output.mkdir(parents=True)
    runtime_sources = {}
    for relative, entry in manifest["files"].items():
        if relative.startswith("src/sentry/") and relative.endswith(".py"):
            target = safe_path(output, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / relative, target)
            runtime_sources[relative] = entry
    shutil.copytree(source / ASSETS, output / ASSETS)
    exported = {
        "source_commit": manifest["source_commit"],
        "patch_sha256": manifest["patch_sha256"],
        "node": receipt["node"],
        "pnpm": receipt["pnpm"],
        "runtime_sources": runtime_sources,
        "files": tree_hashes(output),
    }
    (output / OVERLAY_MANIFEST).write_text(json.dumps(exported, indent=2) + "\n")
    verify_overlay(output)
    print(f"Exported verified runtime overlay to {output}")


def verify_overlay(overlay: Path, runtime_root: Path | None = None) -> None:
    exported = json.loads((overlay / OVERLAY_MANIFEST).read_text())
    manifest = metadata()
    require(
        exported["source_commit"] == manifest["source_commit"]
        and exported["patch_sha256"] == manifest["patch_sha256"],
        "Overlay belongs to another bridge version",
    )
    actual = tree_hashes(overlay)
    actual.pop(OVERLAY_MANIFEST)
    require(actual == exported["files"], "Overlay files are missing, changed, or unexpected")
    expected_sources = {
        p: e for p, e in manifest["files"].items() if p.startswith("src/sentry/") and p.endswith(".py")
    }
    require(exported["runtime_sources"] == expected_sources, "Overlay source manifest differs")
    for relative in actual:
        require(
            relative in expected_sources or Path(relative).is_relative_to(ASSETS),
            f"Unexpected runtime overlay file: {relative}",
        )
    for relative, entry in expected_sources.items():
        require(actual.get(relative) == entry["after"], f"Wrong patched Python file: {relative}")
        if runtime_root is not None:
            require(
                digest(safe_path(runtime_root, relative)) in (entry["before"], entry["after"]),
                f"Runtime base does not match pinned source: {relative}",
            )
    require(str(ASSETS / "entrypoints/app.js") in actual, "Overlay has no app.js")
    print("Runtime overlay verified.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("apply", "build", "export"):
        command = commands.add_parser(name)
        command.add_argument("--source", type=Path, required=True)
        if name == "build":
            command.add_argument(
                "--allow-node-version-mismatch",
                action="store_true",
                help="Development validation only; recorded in the build receipt",
            )
        if name == "export":
            command.add_argument("--output", type=Path, required=True)
    verify = commands.add_parser("verify-overlay")
    verify.add_argument("--overlay", type=Path, required=True)
    verify.add_argument("--runtime-root", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "apply":
            apply(args.source.resolve())
        elif args.command == "build":
            build(args.source.resolve(), args.allow_node_version_mismatch)
        elif args.command == "export":
            export(args.source.resolve(), args.output.resolve())
        else:
            verify_overlay(args.overlay.resolve(), args.runtime_root.resolve() if args.runtime_root else None)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"error: {error}\n")


if __name__ == "__main__":
    main()
