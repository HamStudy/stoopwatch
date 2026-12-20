"""Real PostgreSQL settlement/retention and process-owned scratch safety."""

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from database_fixtures import database as database

from stoopwatch.activity import Activity
from stoopwatch.capabilities.hunch import DEFINITION
from stoopwatch.cli import administer, parser
from stoopwatch.config import EnvironmentSecret
from stoopwatch.domain import Actor, Principal, Scope, StageRequest, StoopwatchError
from stoopwatch.lifecycle import MARKER, Maintenance, cleanup_scratch, command_scratch
from stoopwatch.native_delivery import NativeDelivery
from stoopwatch.native_seer import HOOK
from stoopwatch.store import Store

SCOPE = Scope(organization_id=41, project_id=59, group_id=71)
PRINCIPAL = Principal(actor=Actor(type="user", id=73), organization_id=41, project_id=59)


@pytest.fixture
async def store(database):
    result = Store(database, {"hunch": DEFINITION})
    await result.open()
    try:
        yield result
    finally:
        await result.close()


async def started(store, *, native=True):
    request = StageRequest(request_id=uuid4(), scope=SCOPE, capability="hunch", stage="investigate")
    transport = {"run_uuid": str(uuid4()), "hook": {"module_path": HOOK, "call_on_failure": True}} if native else None
    accepted = await store.submit(request, PRINCIPAL, native=transport)
    return accepted, await store.claim("worker", 60)


async def finished(store, *, native=True):
    accepted, job = await started(store, native=native)
    await store.complete(job, {"report": {"summary": "fixture"}})
    return accepted, job


@pytest.mark.parametrize(("kind", "http_status", "status"), [
    ("forbidden", 403, "dead_letter"), ("not_found", 404, "dead_letter"),
    ("sentry_unavailable", 400, "dead_letter"), ("sentry_unavailable", 429, "pending"),
    ("sentry_unavailable", 503, "pending"), ("sentry_unavailable", None, "pending"),
])
async def test_failure_settlement_preserves_phase_and_original_identity(store, kind, http_status, status):
    accepted, _ = await finished(store)
    bridge = SimpleNamespace(native_mirror_ready=AsyncMock(return_value=True), native_callback=AsyncMock())
    worker = NativeDelivery(SimpleNamespace(poll_seconds=0), store, bridge, Activity(stream=io.StringIO()))
    result = await store.native.claim("callback", 60)
    await worker.deliver(result)
    hook = await store.native.claim("callback", 60)
    assert hook["phase"] == "hook"
    error = StoopwatchError(kind, "Safe callback failure")
    error.details = {"http_status": http_status}
    assert await worker.record_failure(hook, error)
    row, = await store.native.list_deliveries(status=status)
    assert row["phase"] == "hook" and row["last_http_status"] == http_status
    assert "principal" not in row and "request" not in row
    run = await store.read(SCOPE, accepted.run_id)
    assert run["native_delivery_status"] == status
    assert run["native_delivery_pending"] == (status == "pending")
    if status == "dead_letter":
        assert await store.native.claim("unexpected", 60) is None
        response = await store.native.settle(41, accepted.command_id, action="retry")
        assert response["delivery_status"] == "pending"
    resumed = await store.native.claim("retry", 60)
    assert resumed["principal"] == PRINCIPAL.model_dump(mode="json")
    assert resumed["phase"] == "hook"
    assert not await store.native.advance(hook, "done"), "Stale acknowledgement must remain fenced"
    await worker.deliver(resumed)
    assert not (await store.read(SCOPE, accepted.run_id))["native_delivery_pending"]


async def test_operators_cannot_steal_live_callbacks_or_retry_superseded_commands(store):
    accepted, _ = await finished(store)
    claimed = await store.native.claim("live", 60)
    with pytest.raises(StoopwatchError, match="active command or callback"):
        await store.native.settle(41, accepted.command_id, action="abandon")
    with pytest.raises(StoopwatchError, match="not found"):
        await store.native.settle(42, accepted.command_id, action="abandon")
    await store.native.advance(claimed, "result", status="dead_letter", error="forbidden")
    run = await store.read(SCOPE, accepted.run_id)
    continuation = StageRequest(request_id=uuid4(), scope=SCOPE, capability="hunch", stage="refine",
        run_id=accepted.run_id, expected_revision=run["revision"])
    await store.submit(continuation, PRINCIPAL, native={"run_uuid": str(claimed["run_uuid"])})
    with pytest.raises(StoopwatchError, match="newer command"):
        await store.native.settle(41, accepted.command_id, action="retry")
    assert (await store.native.settle(41, accepted.command_id, action="abandon"))["delivery_status"] == "abandoned"


async def test_expired_callback_and_concurrent_operator_retry_are_fenced(store):
    accepted, _ = await finished(store)
    claimed = await store.native.claim("dead-process", 60)
    async with store.pool.connection() as connection:
        await connection.execute("UPDATE stoopwatch.native_requests SET lease_until=clock_timestamp()-interval '1 second'")
    await store.native.settle(41, accepted.command_id, action="abandon")
    assert not await store.native.advance(claimed, "done")
    results = await asyncio.gather(*(store.native.settle(41, accepted.command_id, action="retry") for _ in range(2)),
                                   return_exceptions=True)
    assert sum(isinstance(result, dict) for result in results) == 1
    assert sum(isinstance(result, StoopwatchError) for result in results) == 1


async def test_explicit_deletion_requires_revision_terminal_state_and_settled_callbacks(store, tmp_path):
    accepted, job = await started(store)
    snapshot = tmp_path / "snapshot"
    snapshot.write_bytes(b"repository snapshot")
    identifier = await store.save_snapshot(job, snapshot)
    await store.checkpoint(job, {"base": identifier})
    run = await store.read(SCOPE, accepted.run_id)
    with pytest.raises(StoopwatchError, match="Active runs"):
        await store.delete_run(41, accepted.run_id, run["revision"])
    await store.complete(job, {}, {"base": identifier})
    with pytest.raises(StoopwatchError, match="current run revision"):
        await store.delete_run(41, accepted.run_id, run["revision"])
    run = await store.read(SCOPE, accepted.run_id)
    with pytest.raises(StoopwatchError, match="outstanding callbacks"):
        await store.delete_run(41, accepted.run_id, run["revision"])
    callback = await store.native.claim("callback", 60)
    await store.native.advance(callback, "result", error="not_found", status="dead_letter")
    with pytest.raises(StoopwatchError, match="outstanding callbacks"):
        await store.delete_run(41, accepted.run_id, run["revision"])
    await store.native.settle(41, accepted.command_id, action="abandon")
    removed = await store.delete_run(41, accepted.run_id, run["revision"])
    assert removed["snapshots"] == 1 and removed["snapshot_bytes"] == len(b"repository snapshot")
    async with store.pool.connection() as connection:
        for table in ("runs", "commands", "native_requests", "snapshots", "snapshot_chunks", "cancellations"):
            assert (await (await connection.execute(f"SELECT count(*) AS count FROM stoopwatch.{table}")).fetchone())["count"] == 0


async def test_retention_is_opt_in_and_concurrent_sweeps_preserve_active_or_unsettled_history(store, tmp_path):
    deletable, _ = await finished(store, native=False)
    await finished(store)
    dead, _ = await finished(store)
    pending = await store.native.claim("pending", 60)
    await store.native.advance(pending, "result", retry_seconds=3600)
    failure = await store.native.claim("dead", 60)
    assert failure["command_id"] == dead.command_id
    await store.native.advance(failure, "result", error="forbidden", status="dead_letter")
    active, _ = await started(store, native=False)
    async with store.pool.connection() as connection:
        await connection.execute("UPDATE stoopwatch.runs SET updated_at=clock_timestamp()-interval '30 days'")
        await connection.execute("UPDATE stoopwatch.native_requests SET updated_at=clock_timestamp()-interval '30 days'")
    maintenance = Maintenance(SimpleNamespace(work_root=tmp_path, history_retention_days=None), store, Activity(stream=io.StringIO()))
    await maintenance.sweep()
    assert (await store.read(SCOPE, deletable.run_id))["status"] == "completed"
    results = await asyncio.gather(store.prune_history(7), store.prune_history(7))
    assert [row["run_id"] for rows in results for row in rows] == [deletable.run_id]
    assert (await store.read(SCOPE, active.run_id))["status"] == "running"
    assert (await store.read(SCOPE, dead.run_id))["native_delivery_status"] == "dead_letter"


async def test_recent_settlement_resets_retention_age(store):
    accepted, _ = await finished(store)
    async with store.pool.connection() as connection:
        await connection.execute("UPDATE stoopwatch.runs SET updated_at=clock_timestamp()-interval '30 days'")
    await store.native.settle(41, accepted.command_id, action="abandon")
    assert await store.prune_history(7) == []
    async with store.pool.connection() as connection:
        await connection.execute("UPDATE stoopwatch.native_requests SET updated_at=clock_timestamp()-interval '30 days'")
    assert (await store.prune_history(7))[0]["run_id"] == accepted.run_id


async def test_retention_and_new_stage_cannot_both_take_the_same_run(store):
    accepted, _ = await finished(store, native=False)
    run = await store.read(SCOPE, accepted.run_id)
    async with store.pool.connection() as connection:
        await connection.execute("UPDATE stoopwatch.runs SET updated_at=clock_timestamp()-interval '30 days'")
    continuation = StageRequest(request_id=uuid4(), scope=SCOPE, capability="hunch", stage="refine",
        run_id=accepted.run_id, expected_revision=run["revision"])
    pruned, continued = await asyncio.gather(store.prune_history(7), store.submit(continuation, PRINCIPAL),
                                           return_exceptions=True)
    assert not isinstance(pruned, Exception)
    if pruned:
        assert isinstance(continued, StoopwatchError) and continued.kind == "not_found"
    else:
        assert not isinstance(continued, Exception)
        assert (await store.read(SCOPE, accepted.run_id))["status"] == "queued"


async def test_retention_rechecks_settlement_age_after_taking_delivery_locks(store):
    accepted, _ = await finished(store)
    await store.native.settle(41, accepted.command_id, action="abandon")
    async with store.pool.connection() as connection:
        await connection.execute("UPDATE stoopwatch.runs SET updated_at=clock_timestamp()-interval '30 days'")
        run = await (await connection.execute("SELECT * FROM stoopwatch.runs WHERE id=%s FOR UPDATE", (accepted.run_id,))).fetchone()
        assert await store._delete_history(connection, run, retention_days=7) is None
    assert (await store.read(SCOPE, accepted.run_id))["native_delivery_status"] == "abandoned"


async def test_admin_cli_uses_database_authority_and_keeps_sentry_principal(store, database, monkeypatch, capsys):
    accepted, _ = await finished(store)
    claimed = await store.native.claim("worker", 60)
    await store.native.advance(claimed, "result", error="forbidden", status="dead_letter")
    monkeypatch.setenv("TEST_ADMIN_DATABASE", str(database))
    settings = SimpleNamespace(database=EnvironmentSecret(kind="env", name="TEST_ADMIN_DATABASE"))
    args = parser().parse_args(["retry-delivery", "--organization", "41", "--command", str(accepted.command_id)])
    assert not hasattr(args, "user")
    assert (await administer(args, settings, None))["delivery_status"] == "pending"
    assert (await store.native.claim("after-operator", 60))["principal"] == PRINCIPAL.model_dump(mode="json")
    assert "native_delivery_operator_retry" in capsys.readouterr().out


def orphan_marker(root, job, name=None):
    path = root / (name or f"run-{job.run_id}-{uuid4().hex}")
    path.mkdir()
    (path / MARKER).write_text(json.dumps({"version": 1, "command_id": str(job.command_id),
                                        "revision": job.revision, "run_id": job.run_id}))
    return path


async def test_scratch_cleanup_requires_both_process_lock_release_and_fenced_command(store, tmp_path):
    _, job = await started(store, native=False)
    orphan = orphan_marker(tmp_path, job)
    unmarked = tmp_path / "run-unowned"
    unmarked.mkdir()
    async with command_scratch(tmp_path, job) as live:
        assert await cleanup_scratch(tmp_path, store) == 0
        async with store.pool.connection() as connection:
            await connection.execute("UPDATE stoopwatch.commands SET lease_until=clock_timestamp()-interval '1 second'")
        assert await cleanup_scratch(tmp_path, store) == 0, "Expired lease alone is not ownership fencing"
        await store.recover_expired()
        assert await cleanup_scratch(tmp_path, store) == 1
        assert not orphan.exists() and live.exists() and unmarked.exists()
    assert not live.exists()
    assert await cleanup_scratch(tmp_path, store) == 0


async def test_concurrent_reapers_ignore_symlinks_and_delete_only_one_owned_directory(store, tmp_path):
    _, job = await finished(store, native=False)
    orphan = orphan_marker(tmp_path, job)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data").write_text("keep")
    (tmp_path / "run-link").symlink_to(outside, target_is_directory=True)
    marker_link = tmp_path / f"run-{job.run_id}-linked-marker"
    marker_link.mkdir()
    (marker_link / MARKER).symlink_to(orphan / MARKER)
    results = await asyncio.gather(cleanup_scratch(tmp_path, store), cleanup_scratch(tmp_path, store))
    assert sum(results) == 1 and not orphan.exists()
    assert outside.is_dir() and marker_link.is_dir()
    assert (marker_link / MARKER).is_symlink()
