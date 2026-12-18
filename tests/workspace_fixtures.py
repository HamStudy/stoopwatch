import asyncio
import os
from pathlib import Path


async def git(argv: list[str], cwd: Path | None = None) -> str:
    environment = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                   "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                   "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
                   "GIT_TERMINAL_PROMPT": "0"}
    process = await asyncio.create_subprocess_exec("git", "-c", "protocol.file.allow=always", *argv,
        cwd=cwd, env=environment, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await process.communicate()
    if process.returncode:
        raise RuntimeError(stderr.decode())
    return stdout.decode()


async def repository(path: Path, files: dict[str, bytes]) -> Path:
    await asyncio.to_thread(path.mkdir, parents=True)
    await git(["init", "-b", "main"], path)
    for name, content in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    await commit(path)
    return path


async def commit(path: Path) -> str:
    await git(["add", "--all"], path)
    await git(["commit", "--allow-empty", "-m", "fixture"], path)
    return (await git(["rev-parse", "HEAD"], path)).strip()
