"""Worker lifecycle contracts; real database fencing is covered by test_store."""

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from stoopwatch.activity import Activity
from stoopwatch.domain import Actor, Job, Principal, Scope, StoopwatchError
from stoopwatch.worker import Worker


def fixture(stage="investigate"):
    job = Job(command_id=uuid4(), run_id=19, scope=Scope(organization_id=41, project_id=4, group_id=12),
              principal=Principal(actor=Actor(type="user", id=7), organization_id=41, project_id=4),
              capability="fixture", stage=stage, owner="worker-test", revision=1, instruction=None)
    store = SimpleNamespace(recover_expired=AsyncMock(return_value=[]), claim=AsyncMock(return_value=job),
        heartbeat=AsyncMock(return_value=True), fail=AsyncMock(), complete=AsyncMock())
    stream = io.StringIO()
    worker = Worker(SimpleNamespace(worker_concurrency=1, lease_seconds=0.003, poll_seconds=0.001),
                    store, SimpleNamespace(run=AsyncMock()), Activity(stream=stream))
    return worker, store, job, stream


def events(stream):
    return [json.loads(line) for line in stream.getvalue().splitlines()]


async def test_expired_command_activity_has_full_scope_and_identity():
    worker, store, job, stream = fixture()
    store.recover_expired.return_value = [{"command_id": str(job.command_id), "run_id": job.run_id,
                                          **job.scope.model_dump(), "stage": job.stage}]
    store.claim.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await worker.loop("test")
    [event] = events(stream)
    assert event["event"] == "command_failed" and event["level"] == "warn"
    assert event["command_id"] == str(job.command_id) and event["run_id"] == job.run_id
    assert event["project_id"] == job.scope.project_id


@pytest.mark.parametrize("heartbeat_error", [False, True])
async def test_lease_loss_cancels_active_work_and_never_completes(heartbeat_error):
    worker, store, job, stream = fixture()
    started, lose_lease, cleaned = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def run(_job):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    async def heartbeat(*args):
        await lose_lease.wait()
        if heartbeat_error:
            raise RuntimeError("PRIVATE-DATABASE-ERROR")
        return False

    worker.workflow.run = run
    store.heartbeat.side_effect = heartbeat
    store.fail.side_effect = StoopwatchError("cancelled", "Ownership already changed")
    execution = asyncio.create_task(worker.execute(job))
    await asyncio.wait_for(started.wait(), 1)
    lose_lease.set()
    await asyncio.wait_for(execution, 1)
    assert cleaned.is_set()
    store.complete.assert_not_awaited()
    store.fail.assert_awaited_once_with(job, "worker_interrupted", "Worker stopped before completion; retry with a new request")
    lines = events(stream)
    assert any(line["event"] == "command_stopped" and "Lease lost" in line["reason"] for line in lines)
    assert any(line["event"] == "lease_renewal_failed" for line in lines) is heartbeat_error
    assert "PRIVATE-DATABASE-ERROR" not in stream.getvalue()


@pytest.mark.parametrize("error", [RuntimeError("PRIVATE-WORKFLOW-ERROR"),
    StoopwatchError("model_response_error", "The model returned an unusable response")])
async def test_original_failure_is_logged_even_when_recording_failure_fails(error):
    worker, store, job, stream = fixture()
    worker.workflow.run.side_effect = error
    store.fail.side_effect = RuntimeError("PRIVATE-DATABASE-ERROR")
    await worker.execute(job)
    store.complete.assert_not_awaited()
    lines = events(stream)
    original = next(line for line in lines if line["event"] == "command_failed")
    assert original["error_kind"] == getattr(error, "kind", "internal_error")
    assert original["reason"] == getattr(error, "safe_message", "Unexpected service error")
    assert original["command_id"] == str(job.command_id)
    assert any(line["event"] == "command_failure_persistence_failed" for line in lines)
    assert "PRIVATE-" not in stream.getvalue()


async def test_graceful_close_waits_for_child_cleanup_and_reports_persistence_failure():
    worker, store, _, stream = fixture()
    started, cleanup_started, allow_cleanup, cleaned = (asyncio.Event() for _ in range(4))

    async def run(_job):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            await allow_cleanup.wait()
            cleaned.set()

    worker.workflow.run = run
    store.fail.side_effect = RuntimeError("PRIVATE-DATABASE-ERROR")
    worker.start()
    await asyncio.wait_for(started.wait(), 1)
    closing = asyncio.create_task(worker.close())
    await asyncio.wait_for(cleanup_started.wait(), 1)
    assert not closing.done() and not cleaned.is_set()
    allow_cleanup.set()
    await asyncio.wait_for(closing, 1)
    assert cleaned.is_set() and all(task.done() for task in worker.tasks)
    store.complete.assert_not_awaited()
    lines = events(stream)
    assert any(line["event"] == "command_failure_persistence_failed" for line in lines)
    assert any(line["event"] == "command_stopped" and line["reason"] == "Worker shutting down" for line in lines)
    assert "PRIVATE-DATABASE-ERROR" not in stream.getvalue()


@pytest.mark.parametrize("stage,event", [("investigate", "command_completed"), ("refine", "command_completed")])
async def test_success_commits_result_then_logs_scope_duration_and_usage(stage, event):
    worker, store, job, stream = fixture(stage)
    usage = {"model_calls": 4, "tool_calls": 7, "input_tokens": 100, "output_tokens": 50, "total_tokens": 150}
    result = {"summary": "PRIVATE-ARTIFACT", "usage": usage}
    checkpoint = {"base": str(uuid4()), "state": str(uuid4())}
    worker.workflow.run.return_value = result, checkpoint
    await worker.execute(job)
    store.complete.assert_awaited_once_with(job, result, checkpoint)
    store.fail.assert_not_awaited()
    finished = next(line for line in events(stream) if line["event"] == event)
    assert finished.items() >= usage.items()
    assert finished["run_id"] == 19 and finished["command_id"] == str(job.command_id)
    assert finished["organization_id"] == 41 and finished["project_id"] == 4 and finished["group_id"] == 12
    assert finished["duration_ms"] >= 0
    assert "PRIVATE-" not in stream.getvalue()
