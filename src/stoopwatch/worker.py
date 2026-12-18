"""Leased work executes in one pod; database ownership fences every checkpoint."""

import asyncio
import time
from uuid import uuid4

from .activity import Activity, scope_fields
from .config import Settings
from .domain import StoopwatchError
from .store import Store


class Worker:
    def __init__(self, settings: Settings, store: Store, workflow, activity: Activity):
        self.settings, self.store, self.workflow, self.activity = settings, store, workflow, activity
        self.tasks: list[asyncio.Task] = []

    def start(self):
        self.tasks = [asyncio.create_task(self.loop(f"{uuid4()}:{number}"))
                      for number in range(self.settings.worker_concurrency)]

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def loop(self, owner: str):
        while True:
            try:
                expired = await self.store.recover_expired()
                for command in expired:
                    self.activity.emit("command_failed", "warn", **command, error_kind="worker_interrupted",
                                       reason="Worker lease expired; retry with a new request")
                job = await self.store.claim(owner, self.settings.lease_seconds)
                if job:
                    await self.execute(job)
                else:
                    await asyncio.sleep(self.settings.poll_seconds)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.activity.failure("worker_failed", error, worker=owner)
                await asyncio.sleep(self.settings.poll_seconds)

    async def execute(self, job):
        started = time.monotonic()
        fields = scope_fields(job)
        self.activity.emit("command_started", **fields)
        execution = asyncio.create_task(self.workflow.run(job))
        lease_lost = False

        async def heartbeat():
            nonlocal lease_lost
            while True:
                await asyncio.sleep(self.settings.lease_seconds / 3)
                try:
                    if await self.store.heartbeat(job, self.settings.lease_seconds):
                        continue
                except Exception as error:
                    self.activity.failure("lease_renewal_failed", error, **fields)
                lease_lost = True
                execution.cancel()
                return

        lease = asyncio.create_task(heartbeat())
        try:
            result, checkpoint = await execution
            await self.store.complete(job, result, checkpoint)
            usage = result.get("usage", {})
            self.activity.emit("command_completed",
                               **fields, duration_ms=round((time.monotonic() - started) * 1000), **usage)
        except asyncio.CancelledError:
            execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)
            error = StoopwatchError("worker_interrupted", "Worker stopped before completion; retry with a new request")
            await self._record_failure(job, error)
            self.activity.emit("command_stopped", "warn", **fields,
                               reason="Lease lost or run cancelled" if lease_lost else "Worker shutting down")
            if not lease_lost:
                raise
        except Exception as error:
            failure = error if isinstance(error, StoopwatchError) else StoopwatchError("internal_error", "Unexpected service error")
            self.activity.failure("command_failed", error, **fields,
                                  duration_ms=round((time.monotonic() - started) * 1000))
            await self._record_failure(job, failure)
        finally:
            lease.cancel()
            await asyncio.gather(lease, return_exceptions=True)

    async def _record_failure(self, job, failure: StoopwatchError):
        try:
            await self.store.fail(job, failure.kind, failure.safe_message)
        except StoopwatchError:
            # Revocation or a lost lease already fenced this worker's writes.
            pass
        except Exception as error:
            self.activity.failure("command_failure_persistence_failed", error, **scope_fields(job))
