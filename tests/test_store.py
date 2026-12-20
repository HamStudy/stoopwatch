"""Real PostgreSQL acceptance tests; no SQL mocks and no existing database mutation."""

import asyncio
import hashlib
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit, urlunsplit
from uuid import uuid4

from psycopg import AsyncConnection, sql

from stoopwatch.domain import Actor, CapabilityDefinition, Principal, Scope, StageRequest, StoopwatchError
from stoopwatch.store import SNAPSHOT_CHUNK_BYTES, Store

DATABASE = os.environ.get("STOOPWATCH_TEST_DATABASE_URL")
SCOPE = Scope(organization_id=41, project_id=59, group_id=71)
PRINCIPAL = Principal(actor=Actor(type="user", id=73), organization_id=41, project_id=59)
DEFINITIONS = {name: CapabilityDefinition(name, "investigate", {"investigate": {"refine"}, "refine": {"refine"}})
               for name in ("fixture", "other")}


def request(stage="investigate", capability="fixture", **values):
    return StageRequest(request_id=uuid4(), scope=SCOPE, capability=capability, stage=stage, **values)


@unittest.skipUnless(DATABASE, "Set STOOPWATCH_TEST_DATABASE_URL to a disposable *_test PostgreSQL database")
class StoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        base = urlsplit(DATABASE)
        self.assertTrue(unquote(base.path).endswith("_test"), "Test database must end in _test")
        self.name = "stoopwatch_" + uuid4().hex + "_test"
        self.admin = await AsyncConnection.connect(DATABASE, autocommit=True)
        await self.admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(self.name)))
        self.dsn = urlunsplit((base.scheme, base.netloc, "/" + self.name, base.query, base.fragment))
        self.store = Store(self.dsn, DEFINITIONS)
        self.stores = [self.store]
        self.temporary = tempfile.TemporaryDirectory(prefix="stoopwatch-store-test-")
        self.scratch = Path(self.temporary.name)
        try:
            await self.store.open()
        except BaseException:
            await self.admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(self.name)))
            await self.admin.close()
            raise

    async def asyncTearDown(self):
        for store in self.stores:
            await store.close()
        await self.admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(self.name)))
        await self.admin.close()
        self.temporary.cleanup()

    async def snapshot(self, job, content=b"private-sdk-checkpoint"):
        path = self.scratch / str(uuid4())
        path.write_bytes(content)
        return await self.store.save_snapshot(job, path)

    async def scalar(self, query, args=()):
        async with self.store.pool.connection() as connection:
            row = await (await connection.execute(query, args)).fetchone()
            return next(iter(row.values()))

    async def current_revision(self, run_id):
        return (await self.store.read(SCOPE, run_id))["revision"]

    async def accepted_job(self):
        accepted = await self.store.submit(request(), PRINCIPAL)
        job = await self.store.claim("worker-a", 60)
        self.assertIsNotNone(job)
        return accepted, job

    async def test_concurrent_duplicate_acceptance_and_claim_have_single_identity(self):
        value = request()
        accepted = await asyncio.gather(*(self.store.submit(value, PRINCIPAL) for _ in range(12)))
        self.assertEqual(len(set(accepted)), 1)
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.runs"), 1)
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.commands"), 1)
        jobs = await asyncio.gather(*(self.store.claim(f"worker-{number}", 60) for number in range(8)))
        self.assertEqual(sum(job is not None for job in jobs), 1)
        self.assertEqual(await self.store.submit(value, PRINCIPAL), accepted[0])

    async def test_payload_and_actor_collisions_do_not_replace_accepted_work(self):
        value = request(instruction="original")
        accepted = await self.store.submit(value, PRINCIPAL)
        for changed, actor in [(value.model_copy(update={"instruction": "changed"}), PRINCIPAL),
                               (value, PRINCIPAL.model_copy(update={"actor": Actor(type="user", id=74)}))]:
            with self.assertRaisesRegex(StoopwatchError, "different work or identity"):
                await self.store.submit(changed, actor)
        job = await self.store.claim("worker", 60)
        self.assertEqual(job.instruction, "original")
        self.assertEqual(job.command_id, accepted.command_id)

    async def test_acceptance_failure_rolls_back_run_and_queue_together(self):
        async with self.store.pool.connection() as connection:
            await connection.execute("""CREATE FUNCTION stoopwatch.reject_insert() RETURNS trigger
                LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'injected acceptance failure'; END $$;
                CREATE TRIGGER reject_insert BEFORE INSERT ON stoopwatch.commands
                FOR EACH ROW EXECUTE FUNCTION stoopwatch.reject_insert();""")
        with self.assertRaisesRegex(Exception, "injected acceptance failure"):
            await self.store.submit(request(), PRINCIPAL)
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.runs"), 0)
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.commands"), 0)
        self.assertIsNone(await self.store.claim("worker", 60))

    async def test_scopes_and_initiating_user_are_enforced(self):
        accepted, job = await self.accepted_job()
        other_user = PRINCIPAL.model_copy(update={"actor": Actor(type="user", id=74)})
        other_scope = SCOPE.model_copy(update={"project_id": 60})
        with self.assertRaisesRegex(StoopwatchError, "not found"):
            await self.store.read(other_scope, accepted.run_id)
        self.assertFalse(await self.store.heartbeat(replace(job, scope=other_scope), 60))
        revision = await self.current_revision(accepted.run_id)
        with self.assertRaisesRegex(StoopwatchError, "initiating user"):
            await self.store.cancel(SCOPE, accepted.run_id, other_user, revision)
        await self.store.complete(job, {"summary": "root cause"})
        with self.assertRaisesRegex(StoopwatchError, "initiating user"):
            await self.store.submit(request("refine", run_id=accepted.run_id,
                                           expected_revision=await self.current_revision(accepted.run_id)), other_user)
        with self.assertRaisesRegex(StoopwatchError, "scope"):
            await self.store.submit(request(), PRINCIPAL.model_copy(update={"organization_id": 42}))

    async def test_all_stages_require_exact_revision_and_preserve_completed_artifacts(self):
        run_id = None
        artifacts = {}
        for index, stage in enumerate(["investigate", "refine", "refine"]):
            revision = None if run_id is None else await self.current_revision(run_id)
            accepted = await self.store.submit(request(stage, run_id=run_id, expected_revision=revision), PRINCIPAL)
            run_id = accepted.run_id
            job = await self.store.claim("worker", 60)
            self.assertEqual(job.payload["artifacts"], artifacts)
            result = {"summary": stage, "iteration": index}
            await self.store.complete(job, result, {"base": await self.snapshot(job, f"workspace-{index}".encode())})
            artifacts[stage] = result
            visible = await self.store.read(SCOPE, run_id)
            self.assertEqual(visible["artifacts"], artifacts)
            self.assertEqual(visible["owner_user_id"], 73)
            self.assertEqual(visible["current_stage"], stage)
            self.assertEqual(visible["status"], "completed")
            self.assertNotIn("workspace", json.dumps(visible))
            self.assertNotIn("principal", json.dumps(visible))
        with self.assertRaisesRegex(StoopwatchError, "current run revision"):
            await self.store.submit(request("refine", run_id=run_id), PRINCIPAL)
        with self.assertRaisesRegex(StoopwatchError, "completed stage"):
            await self.store.submit(request("investigate", run_id=run_id,
                                           expected_revision=await self.current_revision(run_id)), PRINCIPAL)

    async def test_hunch_root_rerun_preserves_prior_brief_until_success_then_invalidates_old_proposal(self):
        from stoopwatch.capabilities.hunch import DEFINITION

        self.store.definitions["hunch"] = DEFINITION
        accepted = await self.store.submit(request(capability="hunch"), PRINCIPAL)
        first = await self.store.claim("worker", 60)
        await self.store.complete(first, {"brief": "first diagnosis"})
        await self.store.submit(request("refine", capability="hunch", run_id=accepted.run_id,
            expected_revision=await self.current_revision(accepted.run_id)), PRINCIPAL)
        refined = await self.store.claim("worker", 60)
        await self.store.complete(refined, {"brief": "old refined proposal"})
        prior = (await self.store.read(SCOPE, accepted.run_id))["artifacts"]
        rerun = request(capability="hunch", run_id=accepted.run_id,
            expected_revision=await self.current_revision(accepted.run_id))
        receipt = await self.store.submit(rerun, PRINCIPAL)
        assert await self.store.submit(rerun, PRINCIPAL) == receipt
        assert (await self.store.read(SCOPE, accepted.run_id))["artifacts"] == prior
        failed = await self.store.claim("worker", 60)
        assert failed.payload["artifacts"] == prior
        await self.store.fail(failed, "model_truncated", "The model reply was cut off")
        assert (await self.store.read(SCOPE, accepted.run_id))["artifacts"] == prior
        retry = request(capability="hunch", run_id=accepted.run_id,
            expected_revision=await self.current_revision(accepted.run_id))
        await self.store.submit(retry, PRINCIPAL)
        successful = await self.store.claim("worker", 60)
        await self.store.complete(successful, {"brief": "new diagnosis"})
        visible = await self.store.read(SCOPE, accepted.run_id)
        assert visible["artifacts"] == {"investigate": {"brief": "new diagnosis"}}
        assert visible["owner_user_id"] == 73 and visible["completed_stage"] == "investigate"

    async def test_multiple_pools_skip_locked_runs_and_heartbeat_fences_stale_owners(self):
        first = await self.store.submit(request(), PRINCIPAL)
        second = await self.store.submit(request(), PRINCIPAL)
        other = Store(self.dsn, DEFINITIONS)
        self.stores.append(other)
        await other.open()
        async with self.store.pool.connection() as connection:
            await connection.execute("SELECT id FROM stoopwatch.runs WHERE id=%s FOR UPDATE", (first.run_id,))
            job = await other.claim("worker-b", 60)
            self.assertEqual(job.run_id, second.run_id)
        self.assertTrue(await self.store.heartbeat(job, 120))
        self.assertFalse(await self.store.heartbeat(replace(job, owner="intruder"), 60))
        self.assertFalse(await self.store.heartbeat(replace(job, revision=job.revision + 1), 60))
        with self.assertRaisesRegex(StoopwatchError, "ownership"):
            await self.store.checkpoint(replace(job, owner="intruder"), {})

    async def test_checkpoint_and_prior_artifacts_survive_new_store_without_public_disclosure(self):
        accepted, job = await self.accepted_job()
        references = {"base": await self.snapshot(job)}
        await self.store.checkpoint(job, references)
        self.assertTrue(await self.store.heartbeat(job, 60), "Checkpoint must not invalidate its lease generation")
        private = await self.store.read_private(job)
        self.assertEqual(private["command_checkpoint"], references)
        await self.store.complete(job, {"summary": "public"})
        second = Store(self.dsn, DEFINITIONS)
        self.stores.append(second)
        await second.open()
        await second.submit(request("refine", run_id=accepted.run_id,
                                    expected_revision=await self.current_revision(accepted.run_id)), PRINCIPAL)
        next_job = await second.claim("worker-b", 60)
        self.assertEqual(next_job.payload["artifacts"], {"investigate": {"summary": "public"}})
        self.assertIsNone(next_job.checkpoint, "A fresh stage must not masquerade as a resumed model turn")
        self.assertEqual((await second.read_private(next_job))["checkpoint"], references)
        destination = self.scratch / "restored"
        await second.restore_snapshot(next_job, references["base"], destination)
        self.assertEqual(destination.read_bytes(), b"private-sdk-checkpoint")
        self.assertNotIn("private-sdk", json.dumps(await second.read(SCOPE, accepted.run_id)))

    async def test_expired_readonly_work_fails_without_automatic_replay_and_can_retry(self):
        accepted, job = await self.accepted_job()
        await self.store.checkpoint(job, {"state": await self.snapshot(job, b"private-interrupted-request")})
        async with self.store.pool.connection() as connection:
            await connection.execute("UPDATE stoopwatch.commands SET lease_until=clock_timestamp()-interval '1 second' "
                                     "WHERE id=%s", (job.command_id,))
        self.assertFalse(await self.store.heartbeat(job, 60))
        expired = await self.store.recover_expired()
        self.assertEqual(expired, [{"command_id": str(job.command_id), "run_id": accepted.run_id,
                                  **SCOPE.model_dump(), "capability": "fixture", "stage": "investigate"}])
        self.assertIsNone(await self.store.claim("worker-b", 60), "Recovery must not repeat a billable request")
        visible = await self.store.read(SCOPE, accepted.run_id)
        self.assertEqual(visible["status"], "failed")
        self.assertEqual(visible["commands"][0]["error"]["kind"], "worker_interrupted")
        retried = await self.store.submit(request(run_id=accepted.run_id,
                                                 expected_revision=visible["revision"]), PRINCIPAL)
        self.assertNotEqual(retried.command_id, job.command_id)
        new_job = await self.store.claim("retry-worker", 60)
        self.assertIsNone(new_job.checkpoint)
        with self.assertRaisesRegex(StoopwatchError, "ownership"):
            await self.store.complete(job, {"summary": "late result"})
        await self.store.complete(new_job, {"summary": "retried result"})
        self.assertEqual((await self.store.read(SCOPE, accepted.run_id))["status"], "completed")

    async def test_definite_failure_allows_same_stage_retry_but_never_skips_a_stage(self):
        accepted, job = await self.accepted_job()
        await self.store.fail(job, "dependency_unavailable", "Configured service unavailable")
        revision = await self.current_revision(accepted.run_id)
        with self.assertRaisesRegex(StoopwatchError, "completed stage"):
            await self.store.submit(request("refine", run_id=accepted.run_id, expected_revision=revision), PRINCIPAL)
        await self.store.submit(request(run_id=accepted.run_id, expected_revision=revision), PRINCIPAL)
        self.assertEqual((await self.store.claim("retry-worker", 60)).stage, "investigate")

    async def test_cancellation_requires_current_revision_and_fences_old_writes(self):
        accepted, job = await self.accepted_job()
        with self.assertRaisesRegex(StoopwatchError, "current run revision"):
            await self.store.cancel(SCOPE, accepted.run_id, PRINCIPAL, accepted.revision)
        await self.store.cancel(SCOPE, accepted.run_id, PRINCIPAL, await self.current_revision(accepted.run_id))
        self.assertFalse(await self.store.heartbeat(job, 60))
        with self.assertRaisesRegex(StoopwatchError, "ownership"):
            await self.store.complete(job, {"summary": "stale"})
        self.assertIsNone(await self.store.claim("worker-b", 60))
        self.assertEqual((await self.store.read(SCOPE, accepted.run_id))["status"], "cancelled")

    async def test_cancel_retries_are_durable_and_do_not_increment_revision(self):
        accepted, _ = await self.accepted_job()
        revision = await self.current_revision(accepted.run_id)
        key = uuid4()
        receipts = await asyncio.gather(*(self.store.cancel(SCOPE, accepted.run_id, PRINCIPAL, revision, key)
                                          for _ in range(8)))
        self.assertTrue(all(receipt == {"cancelled": True, "status": "cancelled", "revision": revision + 1}
                            for receipt in receipts))
        self.assertEqual(await self.current_revision(accepted.run_id), revision + 1)
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.cancellations"), 1)
        restarted = Store(self.dsn, DEFINITIONS)
        self.stores.append(restarted)
        await restarted.open()
        self.assertEqual(await restarted.cancel(SCOPE, accepted.run_id, PRINCIPAL, revision, key), receipts[0])
        with self.assertRaisesRegex(StoopwatchError, "different work or identity"):
            await self.store.cancel(SCOPE, accepted.run_id, PRINCIPAL, revision + 1, key)
        delegated = PRINCIPAL.model_copy(update={"actor": Actor(type="agent", id=900, delegated_user_id=73)})
        with self.assertRaisesRegex(StoopwatchError, "different work or identity"):
            await self.store.cancel(SCOPE, accepted.run_id, delegated, revision, key)
        intruder = PRINCIPAL.model_copy(update={"actor": Actor(type="user", id=74)})
        with self.assertRaisesRegex(StoopwatchError, "initiating user"):
            await self.store.cancel(SCOPE, accepted.run_id, intruder, revision, key)


    async def test_cancel_receipt_failure_rolls_back_fencing(self):
        accepted, job = await self.accepted_job()
        async with self.store.pool.connection() as connection:
            await connection.execute("""CREATE FUNCTION stoopwatch.reject_cancel() RETURNS trigger
                LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'injected receipt failure'; END $$;
                CREATE TRIGGER reject_cancel BEFORE INSERT ON stoopwatch.cancellations
                FOR EACH ROW EXECUTE FUNCTION stoopwatch.reject_cancel();""")
        revision = await self.current_revision(accepted.run_id)
        with self.assertRaisesRegex(Exception, "injected receipt failure"):
            await self.store.cancel(SCOPE, accepted.run_id, PRINCIPAL, revision, uuid4())
        self.assertTrue(await self.store.heartbeat(job, 60))
        self.assertEqual(await self.current_revision(accepted.run_id), revision)


    async def test_completion_receipt_and_run_artifacts_roll_back_atomically(self):
        accepted, job = await self.accepted_job()
        async with self.store.pool.connection() as connection:
            await connection.execute("""CREATE FUNCTION stoopwatch.reject_completion() RETURNS trigger
                LANGUAGE plpgsql AS $$ BEGIN IF NEW.status='completed' THEN RAISE EXCEPTION 'injected completion failure';
                END IF; RETURN NEW; END $$;
                CREATE TRIGGER reject_completion BEFORE UPDATE ON stoopwatch.runs
                FOR EACH ROW EXECUTE FUNCTION stoopwatch.reject_completion();""")
        with self.assertRaisesRegex(Exception, "injected completion failure"):
            await self.store.complete(job, {"summary": "not committed"}, {})
        visible = await self.store.read(SCOPE, accepted.run_id)
        self.assertEqual(visible["artifacts"], {})
        self.assertEqual(visible["commands"][0]["status"], "running")
        self.assertIsNone((await self.store.read_private(job))["command_checkpoint"])

    async def test_private_command_snapshot_does_not_follow_later_run_artifact_mutations(self):
        accepted, job = await self.accepted_job()
        await self.store.complete(job, {"summary": "original"})
        await self.store.submit(request("refine", run_id=accepted.run_id,
                                       expected_revision=await self.current_revision(accepted.run_id)), PRINCIPAL)
        async with self.store.pool.connection() as connection:
            await connection.execute("UPDATE stoopwatch.runs SET artifacts='{}' WHERE id=%s", (accepted.run_id,))
        self.assertEqual((await self.store.claim("worker-b", 60)).payload["artifacts"],
                         {"investigate": {"summary": "original"}})


    async def test_unknown_capabilities_stages_and_cross_capability_continuations_are_rejected(self):
        for value in (request(capability="missing"), request("publish")):
            with self.assertRaisesRegex(StoopwatchError, "Unknown capability or stage"):
                await self.store.submit(value, PRINCIPAL)
        with self.assertRaisesRegex(StoopwatchError, "initial stage"):
            await self.store.submit(request("refine"), PRINCIPAL)
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.runs"), 0)
        accepted, job = await self.accepted_job()
        await self.store.complete(job, {"summary": "investigated"})
        with self.assertRaisesRegex(StoopwatchError, "cannot change capabilities"):
            await self.store.submit(request("refine", capability="other", run_id=accepted.run_id,
                expected_revision=await self.current_revision(accepted.run_id)), PRINCIPAL)
        state = await self.store.read(SCOPE, accepted.run_id)
        self.assertEqual(state["capability"], "fixture")
        self.assertEqual(state["completed_stage"], "investigate")
        self.assertEqual(state["commands"][0]["accepted_revision"], accepted.revision)
        self.assertTrue(state["commands"][0]["updated_at"])

    async def test_model_response_failure_does_not_block_a_readonly_run(self):
        accepted, job = await self.accepted_job()
        await self.store.fail(job, "model_connection_error", "The model response could not be received")
        state = await self.store.read(SCOPE, accepted.run_id)
        self.assertEqual(state["status"], "failed")
        self.assertIsNone(await self.store.claim("other-worker", 60))
        await self.store.submit(request(run_id=accepted.run_id, expected_revision=state["revision"]), PRINCIPAL)
        self.assertIsNotNone(await self.store.claim("retry-worker", 60))

    async def test_job_capability_and_stage_are_part_of_the_worker_fence(self):
        accepted, job = await self.accepted_job()
        for forged in (replace(job, capability="other"), replace(job, stage="refine")):
            self.assertFalse(await self.store.heartbeat(forged, 60))
            for operation in (self.store.checkpoint(forged, {}),
                              self.store.complete(forged, {"summary": "wrong stage"}),
                              self.store.fail(forged, "forged", "Wrong stage"),
                              self.store.read_private(forged)):
                with self.assertRaisesRegex(StoopwatchError, "ownership"):
                    await operation
        self.assertTrue(await self.store.heartbeat(job, 60))
        self.assertEqual((await self.store.read(SCOPE, accepted.run_id))["status"], "running")

    async def test_snapshot_streams_multiple_chunks_and_completion_shares_references(self):
        accepted, job = await self.accepted_job()
        content = self.scratch / "archive"
        with content.open("wb") as output:
            for number in range(17):
                output.write(bytes([number]) * (1024 * 1024))
        identifier = await self.store.save_snapshot(job, content)
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.snapshot_chunks"), 3)
        self.assertLessEqual(await self.scalar("SELECT max(octet_length(data)) FROM stoopwatch.snapshot_chunks"),
                             SNAPSHOT_CHUNK_BYTES)
        self.assertEqual(await self.scalar("SELECT byte_count FROM stoopwatch.snapshots"), content.stat().st_size)
        destination = self.scratch / "restored"
        await self.store.restore_snapshot(job, identifier, destination)
        with content.open("rb") as original, destination.open("rb") as restored:
            self.assertEqual(hashlib.file_digest(original, "sha256").digest(),
                             hashlib.file_digest(restored, "sha256").digest())
        references = {"base": identifier}
        await self.store.checkpoint(job, references)
        await self.store.complete(job, {"summary": "complete"})
        self.assertEqual(await self.scalar("SELECT checkpoint FROM stoopwatch.runs WHERE id=%s", (accepted.run_id,)), references)
        self.assertEqual(await self.scalar("SELECT checkpoint FROM stoopwatch.commands WHERE id=%s", (job.command_id,)), references)
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.snapshots"), 1)
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.snapshot_chunks"), 3)

    async def test_snapshot_restore_and_checkpoint_references_enforce_run_scope(self):
        _, job = await self.accepted_job()
        identifier = await self.snapshot(job)
        await self.store.submit(request(capability="other"), PRINCIPAL)
        other = await self.store.claim("other-worker", 60)
        destination = self.scratch / "forbidden"
        for unauthorized in (other, replace(job, scope=SCOPE.model_copy(update={"project_id": 60})),
                             replace(job, owner="intruder")):
            with self.assertRaises(StoopwatchError):
                await self.store.restore_snapshot(unauthorized, identifier, destination)
            self.assertFalse(destination.exists())
            with self.assertRaises(StoopwatchError):
                await self.store.checkpoint(unauthorized, {"base": identifier})
            with self.assertRaises(StoopwatchError):
                await self.store.complete(unauthorized, {"summary": "denied"}, {"base": identifier})
        for value in ("invalid", str(uuid4())):
            with self.assertRaises(StoopwatchError):
                await self.store.checkpoint(job, {"base": value})
        self.assertIsNone((await self.store.read_private(job))["command_checkpoint"])
        destination.write_text("existing file")
        with self.assertRaises(FileExistsError):
            await self.store.restore_snapshot(job, identifier, destination)
        self.assertEqual(destination.read_text(), "existing file")

    async def test_snapshot_upload_does_not_block_heartbeat_or_cancellation_and_rolls_back(self):
        accepted, job = await self.accepted_job()
        content = self.scratch / "archive"
        content.write_bytes(b"private source")
        entered, resume = asyncio.Event(), asyncio.Event()
        original = asyncio.to_thread

        async def pause_read(function, *args, **kwargs):
            if getattr(function, "__name__", "") == "read":
                entered.set()
                await resume.wait()
            return await original(function, *args, **kwargs)

        with patch("stoopwatch.store.asyncio.to_thread", new=pause_read):
            upload = asyncio.create_task(self.store.save_snapshot(job, content))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertTrue(await asyncio.wait_for(self.store.heartbeat(job, 60), 1))
                revision = await self.current_revision(accepted.run_id)
                receipt = await asyncio.wait_for(self.store.cancel(SCOPE, accepted.run_id, PRINCIPAL, revision), 1)
                self.assertEqual(receipt["status"], "cancelled")
            finally:
                resume.set()
                with self.assertRaisesRegex(StoopwatchError, "ownership"):
                    await upload
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.snapshots"), 0)
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.snapshot_chunks"), 0)

    async def test_snapshot_restore_does_not_block_heartbeat_and_cancellation_removes_partial_file(self):
        accepted, job = await self.accepted_job()
        identifier = await self.snapshot(job)
        await self.store.checkpoint(job, {"base": identifier})
        destination = self.scratch / "partial"
        entered, resume = asyncio.Event(), asyncio.Event()
        original = asyncio.to_thread

        async def pause_write(function, *args, **kwargs):
            if getattr(function, "__name__", "") == "write":
                entered.set()
                await resume.wait()
            return await original(function, *args, **kwargs)

        with patch("stoopwatch.store.asyncio.to_thread", new=pause_write):
            download = asyncio.create_task(self.store.restore_snapshot(job, identifier, destination))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertTrue(await asyncio.wait_for(self.store.heartbeat(job, 60), 1))
                revision = await self.current_revision(accepted.run_id)
                await asyncio.wait_for(self.store.cancel(SCOPE, accepted.run_id, PRINCIPAL, revision), 1)
            finally:
                resume.set()
                with self.assertRaisesRegex(StoopwatchError, "ownership"):
                    await download
        self.assertFalse(destination.exists())
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.snapshots"), 1)

    async def test_snapshot_integrity_failure_never_leaves_a_restored_archive(self):
        _, job = await self.accepted_job()
        for mutation in ("UPDATE stoopwatch.snapshot_chunks SET data='tampered' WHERE snapshot_id=%s",
                         "DELETE FROM stoopwatch.snapshot_chunks WHERE snapshot_id=%s",
                         "UPDATE stoopwatch.snapshot_chunks SET position=position+1 WHERE snapshot_id=%s"):
            identifier = await self.snapshot(job)
            async with self.store.pool.connection() as connection:
                await connection.execute(mutation, (identifier,))
            destination = self.scratch / str(uuid4())
            with self.assertRaises(StoopwatchError) as raised:
                await self.store.restore_snapshot(job, identifier, destination)
            self.assertEqual(raised.exception.kind, "snapshot_corrupt")
            self.assertFalse(destination.exists())

    async def test_state_polling_reads_only_metadata_and_never_snapshot_chunks(self):
        accepted, job = await self.accepted_job()
        references = {"base": await self.snapshot(job)}
        await self.store.complete(job, {"summary": "public"}, references)
        queries = []
        execute = AsyncConnection.execute

        async def observed(connection, query, *args, **kwargs):
            queries.append(str(query))
            return await execute(connection, query, *args, **kwargs)

        with patch.object(AsyncConnection, "execute", new=observed):
            visible = await self.store.read(SCOPE, accepted.run_id)
        self.assertTrue(queries)
        self.assertFalse(any("stoopwatch.snapshot" in query for query in queries))
        self.assertNotIn("checkpoint", json.dumps(visible))
        self.assertNotIn(references["base"], json.dumps(visible))

    async def test_snapshot_cleanup_preserves_historical_completed_references(self):
        accepted, job = await self.accepted_job()
        base = await self.snapshot(job, b"source")
        first = await self.snapshot(job, b"old history")
        await self.store.checkpoint(job, {"base": base.upper(), "state": first.upper()})
        second = await self.snapshot(job, b"new history")
        await self.store.checkpoint(job, {"base": base, "state": second})
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.snapshots"), 2)
        with self.assertRaisesRegex(StoopwatchError, "not found"):
            await self.store.restore_snapshot(job, first, self.scratch / "old")
        await self.snapshot(job, b"unattached")
        await self.store.complete(job, {"summary": "complete"})
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.snapshots"), 2)
        await self.store.submit(request("refine", run_id=accepted.run_id,
            expected_revision=await self.current_revision(accepted.run_id)), PRINCIPAL)
        refinement = await self.store.claim("refinement", 60)
        await self.snapshot(refinement, b"abandoned")
        await self.store.fail(refinement, "model_connection_error", "Model request failed")
        self.assertEqual(await self.scalar("SELECT count(*) FROM stoopwatch.snapshots"), 2)
        self.assertEqual(await self.scalar("SELECT checkpoint FROM stoopwatch.commands WHERE id=%s", (job.command_id,)),
                         {"base": base, "state": second})

    async def test_parallel_snapshot_transfers_leave_connections_for_heartbeats_and_state(self):
        transfer_store = Store(self.dsn, DEFINITIONS, worker_concurrency=4)
        self.stores.append(transfer_store)
        await transfer_store.open()
        jobs = []
        for number in range(4):
            await self.store.submit(request(), PRINCIPAL)
            jobs.append(await transfer_store.claim(f"worker-{number}", 60))
        content = self.scratch / "parallel-source"
        content.write_bytes(b"source")
        entered, resume, count = asyncio.Event(), asyncio.Event(), 0
        original = asyncio.to_thread

        async def pause_first_read(function, *args, **kwargs):
            nonlocal count
            if getattr(function, "__name__", "") == "read" and not resume.is_set():
                count += 1
                if count == len(jobs):
                    entered.set()
                await resume.wait()
            return await original(function, *args, **kwargs)

        with patch("stoopwatch.store.asyncio.to_thread", new=pause_first_read):
            uploads = [asyncio.create_task(transfer_store.save_snapshot(job, content)) for job in jobs]
            try:
                await asyncio.wait_for(entered.wait(), 3)
                renewed = await asyncio.wait_for(asyncio.gather(*(transfer_store.heartbeat(job, 60) for job in jobs)), 2)
                self.assertTrue(all(renewed))
                visible = await asyncio.wait_for(transfer_store.read(SCOPE, jobs[0].run_id), 2)
                self.assertEqual(visible["status"], "running")
            finally:
                resume.set()
                identifiers = await asyncio.gather(*uploads)
        self.assertEqual(len(set(identifiers)), 4)
