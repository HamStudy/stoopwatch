"""Opt-in durable history retention and fenced cleanup of abandoned scratch.

Scratch ownership is not inferred from age, PID, pod name or hostname. A private
marker identifies the command, a held file lock protects a live process, and
PostgreSQL must already have fenced the command before orphan cleanup proceeds.
Shared scratch filesystems must support coherent POSIX advisory file locks.
"""

import asyncio
import fcntl
import json
import os
import shutil
import stat
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

MARKER = ".stoopwatch-scratch.json"


async def _remove(path):
    # Keep the ownership lock through cancellation until filesystem work ends.
    task = asyncio.create_task(asyncio.to_thread(shutil.rmtree, path))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


@asynccontextmanager
async def command_scratch(work_root, job):
    work_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = Path(tempfile.mkdtemp(prefix=f"run-{job.run_id}-", dir=work_root))
    descriptor = None
    try:
        descriptor = os.open(path / MARKER, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        marker = {"version": 1, "command_id": str(job.command_id), "revision": job.revision, "run_id": job.run_id}
        os.write(descriptor, json.dumps(marker).encode())
        yield path
    finally:
        try:
            await _remove(path)
        finally:
            if descriptor is not None:
                os.close(descriptor)


def _scratch_entries(work_root):
    if not work_root.exists():
        return []
    return [entry for entry in work_root.iterdir() if entry.name.startswith("run-") and not entry.is_symlink()
            and entry.is_dir()]


def _open_marker(path):
    descriptor = None
    try:
        descriptor = os.open(path / MARKER, os.O_RDWR | os.O_NOFOLLOW)
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_size > 4096:
            raise ValueError("Not an owned marker")
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = (path / MARKER).lstat()
        if (current.st_dev, current.st_ino) != (metadata.st_dev, metadata.st_ino):
            raise ValueError("Marker changed while acquiring its lock")
        marker = json.loads(os.read(descriptor, 4096))
        if (marker["version"] != 1 or type(marker["revision"]) is not int or marker["revision"] < 0
                or type(marker["run_id"]) is not int or not path.name.startswith(f"run-{marker['run_id']}-")):
            raise ValueError("Invalid marker")
        marker["command_id"] = UUID(marker["command_id"])
        return descriptor, marker
    except (OSError, ValueError, KeyError, TypeError):
        if descriptor is not None:
            os.close(descriptor)
        return None


async def cleanup_scratch(work_root, store):
    count = 0
    for path in await asyncio.to_thread(_scratch_entries, work_root):
        owned = await asyncio.to_thread(_open_marker, path)
        if owned is None:
            continue
        descriptor, marker = owned
        try:
            if await store.scratch_is_abandoned(marker["command_id"], marker["revision"]):
                await _remove(path)
                count += 1
        finally:
            os.close(descriptor)
    return count


class Maintenance:
    def __init__(self, settings, store, activity):
        self.settings, self.store, self.activity = settings, store, activity
        self.task = None

    def start(self):
        self.task = asyncio.create_task(self.loop())

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def sweep(self):
        removed = await cleanup_scratch(self.settings.work_root, self.store)
        if removed:
            self.activity.emit("scratch_reclaimed", count=removed)
        if self.settings.history_retention_days is not None:
            deleted = await self.store.prune_history(self.settings.history_retention_days)
            if deleted:
                self.activity.emit("history_pruned", count=len(deleted))

    async def loop(self):
        while True:
            try:
                await self.sweep()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.activity.failure("maintenance_failed", error)
            await asyncio.sleep(self.settings.maintenance_interval_seconds)
