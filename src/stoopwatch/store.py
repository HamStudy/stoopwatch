"""PostgreSQL-owned work queue and immutable command snapshots.

No broker or process-local state determines ownership. Capabilities currently
perform read-only investigation; interrupted work fails and requires an explicit
new request to retry, without automatically repeating billable model calls.
"""

import asyncio
import hashlib
import json
import math
import secrets
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from stoopwatch.domain import (
    Accepted,
    CapabilityDefinition,
    Job,
    Principal,
    Scope,
    StageRequest,
    StoopwatchError,
)

from .configuration_store import SCHEMA as CONFIGURATION_SCHEMA
from .configuration_store import ConfigurationStore
from .native_store import SCHEMA as NATIVE_SCHEMA
from .native_store import NativeStore

VERSION_SCHEMA = """
CREATE SCHEMA IF NOT EXISTS stoopwatch;
CREATE TABLE IF NOT EXISTS stoopwatch.schema_version (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton), version integer NOT NULL
);
INSERT INTO stoopwatch.schema_version VALUES (true, 3) ON CONFLICT DO NOTHING;
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS stoopwatch.runs (
    id bigint GENERATED ALWAYS AS IDENTITY (MAXVALUE 9007199254740991) PRIMARY KEY,
    organization_id bigint NOT NULL, project_id bigint NOT NULL, group_id bigint NOT NULL,
    owner_user_id bigint NOT NULL,
    capability text NOT NULL,
    revision bigint NOT NULL DEFAULT 0,
    status text NOT NULL CHECK (status IN ('queued','running','completed','failed','cancelled')),
    current_stage text NOT NULL,
    completed_stage text,
    artifacts jsonb NOT NULL DEFAULT '{}',
    checkpoint jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (id, organization_id, project_id, group_id)
);
CREATE TABLE IF NOT EXISTS stoopwatch.commands (
    id uuid PRIMARY KEY, run_id bigint NOT NULL,
    organization_id bigint NOT NULL, project_id bigint NOT NULL, group_id bigint NOT NULL,
    request_id uuid NOT NULL, request_digest text NOT NULL,
    request jsonb NOT NULL, principal jsonb NOT NULL, payload jsonb NOT NULL,
    capability text NOT NULL, stage text NOT NULL,
    accepted_revision bigint NOT NULL,
    revision bigint NOT NULL DEFAULT 0,
    status text NOT NULL CHECK (status IN ('queued','running','completed','failed','cancelled')),
    owner text, lease_until timestamptz, checkpoint jsonb,
    result jsonb, error_kind text, error_message text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (organization_id, project_id, group_id, request_id),
    FOREIGN KEY (run_id, organization_id, project_id, group_id)
      REFERENCES stoopwatch.runs(id, organization_id, project_id, group_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_command_per_run ON stoopwatch.commands(run_id)
    WHERE status IN ('queued','running');
CREATE INDEX IF NOT EXISTS queued_runs ON stoopwatch.runs(created_at,id) WHERE status='queued';
CREATE INDEX IF NOT EXISTS commands_by_run ON stoopwatch.commands(run_id,accepted_revision);
CREATE TABLE IF NOT EXISTS stoopwatch.snapshots (
    id uuid PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES stoopwatch.runs(id) DEFERRABLE INITIALLY DEFERRED,
    command_id uuid NOT NULL REFERENCES stoopwatch.commands(id) DEFERRABLE INITIALLY DEFERRED,
    byte_count bigint NOT NULL CHECK (byte_count >= 0),
    sha256 text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS snapshots_by_run ON stoopwatch.snapshots(run_id);
CREATE TABLE IF NOT EXISTS stoopwatch.snapshot_chunks (
    snapshot_id uuid NOT NULL REFERENCES stoopwatch.snapshots(id) ON DELETE CASCADE,
    position bigint NOT NULL CHECK (position >= 0),
    data bytea NOT NULL,
    PRIMARY KEY (snapshot_id, position)
);
CREATE TABLE IF NOT EXISTS stoopwatch.cancellations (
    run_id bigint NOT NULL,
    organization_id bigint NOT NULL, project_id bigint NOT NULL, group_id bigint NOT NULL,
    request_id uuid NOT NULL, request_digest text NOT NULL, receipt jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (organization_id,project_id,group_id,run_id,request_id),
    FOREIGN KEY (run_id,organization_id,project_id,group_id)
      REFERENCES stoopwatch.runs(id,organization_id,project_id,group_id)
);

"""

# A transfer chunk is not a repository or archive size limit.
SNAPSHOT_CHUNK_BYTES = 8 * 1024 * 1024


def _scope(scope: Scope) -> tuple[int, int, int]:
    return scope.organization_id, scope.project_id, scope.group_id


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                     allow_nan=False).encode()).hexdigest()


def _lease(seconds: float) -> None:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
        raise StoopwatchError("invalid_request", "Lease duration must be a finite positive number")


def _row_scope(row: dict[str, Any]) -> Scope:
    return Scope(organization_id=row["organization_id"], project_id=row["project_id"], group_id=row["group_id"])


def _job(row: dict[str, Any]) -> Job:
    return Job(command_id=row["id"], run_id=row["run_id"], scope=_row_scope(row),
               principal=Principal.model_validate(row["principal"]), capability=row["capability"], stage=row["stage"],
               owner=row["owner"], revision=row["revision"], instruction=row["request"].get("instruction"),
               payload=row["payload"], checkpoint=row["checkpoint"], created_at=row["created_at"])


class Store:
    def __init__(self, dsn: str, definitions: Mapping[str, CapabilityDefinition], *, worker_concurrency: int = 1):
        self.definitions = dict(definitions)
        if any(key != value.name for key, value in self.definitions.items()):
            raise ValueError("Capability definition keys must match their names")
        # Snapshot transfers hold one connection per active worker. Keep room
        # for heartbeats and ingress even when every worker is transferring.
        self.pool = AsyncConnectionPool(dsn, open=False, max_size=max(4, worker_concurrency + 2),
                                        kwargs={"row_factory": dict_row})
        self.configuration = ConfigurationStore(self.pool)
        self.native = NativeStore(self.pool)

    async def open(self) -> None:
        await self.pool.open(wait=True)
        try:
            async with self.pool.connection() as connection:
                await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                                         ("stoopwatch:schema",))
                # Check before applying the new schema. Older prototypes are
                # deliberately not migrated into this native protocol store.
                await connection.execute(VERSION_SCHEMA)
                row = await (await connection.execute("SELECT version FROM stoopwatch.schema_version")).fetchone()
                if row["version"] != 3:
                    raise StoopwatchError("conflict", "Unsupported Stoopwatch store schema version")
                fresh = await (await connection.execute("SELECT to_regclass('stoopwatch.runs') IS NULL AS fresh")).fetchone()
                await connection.execute(SCHEMA)
                if fresh["fresh"]:
                    # Sentry keeps provider run IDs under a global uniqueness
                    # constraint, including history from previously configured
                    # services. Give each fresh database a random origin above
                    # ordinary counters, while preserving exact JS integers.
                    # The schema lock makes initialization once-only across
                    # replicas; subsequent opens never reset the sequence.
                    await connection.execute(
                        "SELECT setval(pg_get_serial_sequence('stoopwatch.runs','id'),%s,false)",
                        ((1 << 51) + secrets.randbelow(1 << 51),))
                await connection.execute(CONFIGURATION_SCHEMA)
                await connection.execute(NATIVE_SCHEMA)
        except BaseException:
            await self.pool.close()
            raise

    async def close(self) -> None:
        await self.pool.close()

    async def submit(self, request: StageRequest, principal: Principal, *, native: dict | None = None) -> Accepted:
        principal.assert_scope(request.scope)
        definition = self.definitions.get(request.capability)
        if definition is None or request.stage not in definition.stages:
            raise StoopwatchError("invalid_request", "Unknown capability or stage")
        raw = request.model_dump(mode="json")
        actor = principal.model_dump(mode="json")
        digest = _digest({"request": raw, "principal": actor, "native": native})
        identity = json.dumps([*_scope(request.scope), str(request.request_id)])
        async with self.pool.connection() as connection:
            # Serializes even a first request whose run does not exist yet. The
            # unique scoped request key remains the authoritative deduplication rule.
            if native is not None:
                await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                    (json.dumps(["native-mirror", request.scope.organization_id, native["run_uuid"]]),))
                identity = json.dumps(["native-request", request.scope.organization_id, str(request.request_id)])
            await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (identity,))
            if native is not None:
                mapped = await self.native.find_request(connection, request.scope.organization_id, request.request_id)
                if mapped and mapped["request_digest"] != digest:
                    raise StoopwatchError("conflict", "The native run reference is already bound to different work or identity")
            existing = await (await connection.execute(
                "SELECT id,run_id,request_digest,accepted_revision FROM stoopwatch.commands WHERE organization_id=%s AND project_id=%s "
                "AND group_id=%s AND request_id=%s", (*_scope(request.scope), request.request_id))).fetchone()
            if existing:
                if existing["request_digest"] != digest:
                    raise StoopwatchError("conflict", "The request ID is already bound to different work or identity")
                return Accepted(existing["run_id"], existing["id"], existing["accepted_revision"])
            if native is not None:
                mirror = await self.native.find_mirror(connection, request.scope.organization_id, native["run_uuid"])
                if mirror is not None and mirror["run_id"] != request.run_id:
                    raise StoopwatchError("conflict", "The native mirror is already bound to a different Hunch run")
                if request.run_id is not None and mirror is None:
                    raise StoopwatchError("not_found", "The native mirror does not belong to this Hunch run")
            if request.run_id is None:
                if request.stage != definition.initial_stage or request.expected_revision not in (None, 0):
                    raise StoopwatchError("conflict", "A new run must start with its capability's initial stage")
                run = await (await connection.execute(
                    "INSERT INTO stoopwatch.runs(organization_id,project_id,group_id,owner_user_id,capability,status,current_stage) "
                    "VALUES(%s,%s,%s,%s,%s,'queued',%s) RETURNING *",
                    (*_scope(request.scope), principal.actor.user_id, request.capability, request.stage))).fetchone()
            else:
                run = await self._run(connection, request.scope, request.run_id, lock=True)
                self._initiator(run, principal)
                if request.capability != run["capability"]:
                    raise StoopwatchError("conflict", "A run cannot change capabilities")
                if request.expected_revision is None or request.expected_revision != run["revision"]:
                    raise StoopwatchError("conflict", "Continuation requires the current run revision")
                if native is not None and await self.native.pending(connection, run["id"]):
                    raise StoopwatchError("conflict", "Sentry is still receiving the previous result; retry shortly")
                if run["status"] not in ("completed", "failed"):
                    raise StoopwatchError("conflict", "The run has active or cancelled work")
                failed_retry = run["status"] == "failed" and request.stage == run["current_stage"]
                allowed = definition.transitions.get(run["completed_stage"], set())
                if not failed_retry and request.stage not in allowed:
                    raise StoopwatchError("conflict", "The requested stage does not follow the completed stage")
            revision = run["revision"] + 1
            identifier = uuid4()
            payload = {"artifacts": run["artifacts"], "completed_stage": run["completed_stage"]}
            await connection.execute(
                "INSERT INTO stoopwatch.commands(id,run_id,organization_id,project_id,group_id,request_id,"
                "request_digest,request,principal,payload,capability,stage,accepted_revision,status) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'queued')",
                (identifier, run["id"], *_scope(request.scope), request.request_id, digest,
                 Jsonb(raw), Jsonb(actor), Jsonb(payload), request.capability, request.stage, revision))
            await connection.execute(
                "UPDATE stoopwatch.runs SET revision=%s,status='queued',current_stage=%s,"
                "updated_at=clock_timestamp() WHERE id=%s", (revision, request.stage, run["id"]))
            if native is not None:
                await self.native.insert(connection, identifier, request.scope.organization_id,
                                         request.request_id, native)
            return Accepted(run["id"], identifier, revision)

    async def claim(self, owner: str, lease_seconds: float) -> Job | None:
        _lease(lease_seconds)
        if not isinstance(owner, str) or not owner.strip():
            raise StoopwatchError("invalid_request", "A worker owner is required")
        async with self.pool.connection() as connection:
            # All transitions lock run before command. SKIP LOCKED allows other
            # pods to claim unrelated runs without competing for the same owner.
            run = await (await connection.execute(
                "SELECT id FROM stoopwatch.runs WHERE status='queued' "
                "ORDER BY created_at,id FOR UPDATE SKIP LOCKED LIMIT 1")).fetchone()
            if run is None:
                return None
            row = await (await connection.execute(
                "UPDATE stoopwatch.commands SET status='running',owner=%s,revision=revision+1,"
                "lease_until=clock_timestamp()+%s*interval '1 second',updated_at=clock_timestamp() "
                "WHERE run_id=%s AND status='queued' RETURNING *", (owner, lease_seconds, run["id"]))).fetchone()
            if row is None:
                raise StoopwatchError("conflict", "Queued run has no queued command")
            await connection.execute("UPDATE stoopwatch.runs SET status='running',revision=revision+1,"
                                     "updated_at=clock_timestamp() WHERE id=%s", (run["id"],))
            return _job(row)

    async def heartbeat(self, job: Job, lease_seconds: float) -> bool:
        _lease(lease_seconds)
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                "UPDATE stoopwatch.commands SET lease_until=clock_timestamp()+%s*interval '1 second',"
                "updated_at=clock_timestamp() WHERE id=%s AND run_id=%s AND organization_id=%s AND project_id=%s "
                "AND group_id=%s AND capability=%s AND stage=%s AND status='running' AND owner=%s AND revision=%s AND lease_until>clock_timestamp()",
                (lease_seconds, job.command_id, job.run_id, *_scope(job.scope), job.capability, job.stage, job.owner, job.revision))
            return cursor.rowcount == 1

    async def save_snapshot(self, job: Job, archive_path: Path) -> str:
        """Upload immutable archive chunks without blocking worker heartbeats."""
        identifier, digest, byte_count = uuid4(), hashlib.sha256(), 0
        async with self.pool.connection() as connection:
            await self._owned(connection, job, lock=False)
            # Deferred run/command foreign keys avoid holding key-share locks
            # during a long transfer; ownership is fenced before commit below.
            await connection.execute(
                "INSERT INTO stoopwatch.snapshots(id,run_id,command_id,byte_count,sha256) VALUES(%s,%s,%s,0,'')",
                (identifier, job.run_id, job.command_id))
            with archive_path.open("rb") as source:
                position = 0
                while block := await asyncio.to_thread(source.read, SNAPSHOT_CHUNK_BYTES):
                    digest.update(block)
                    byte_count += len(block)
                    await connection.execute(
                        "INSERT INTO stoopwatch.snapshot_chunks(snapshot_id,position,data) VALUES(%s,%s,%s)",
                        (identifier, position, block))
                    position += 1
            await connection.execute("UPDATE stoopwatch.snapshots SET byte_count=%s,sha256=%s WHERE id=%s",
                                     (byte_count, digest.hexdigest(), identifier))
            # Lock only after all I/O. Cancellation/lease loss rolls back both
            # manifest and chunks, so an obsolete worker cannot publish a blob.
            await self._run(connection, job.scope, job.run_id, lock=True)
            await self._owned(connection, job)
        return str(identifier)

    async def restore_snapshot(self, job: Job, snapshot_id: str, destination: Path) -> None:
        """Write one authorized archive to disk, validating its length and digest."""
        identifier = self._snapshot_id(snapshot_id)
        created = False
        try:
            async with self.pool.connection() as connection:
                await self._owned(connection, job, lock=False)
                metadata = await (await connection.execute(
                    "SELECT byte_count,sha256 FROM stoopwatch.snapshots WHERE id=%s AND run_id=%s",
                    (identifier, job.run_id))).fetchone()
                if metadata is None:
                    raise StoopwatchError("not_found", "Snapshot was not found in this run")
                digest, byte_count, position = hashlib.sha256(), 0, 0
                with destination.open("xb") as output:
                    created = True
                    while True:
                        row = await (await connection.execute(
                            "SELECT position,data FROM stoopwatch.snapshot_chunks WHERE snapshot_id=%s AND position>=%s "
                            "ORDER BY position LIMIT 1", (identifier, position))).fetchone()
                        if row is None:
                            break
                        if row["position"] != position:
                            raise StoopwatchError("snapshot_corrupt", "Snapshot chunks are incomplete")
                        block = row["data"]
                        digest.update(block)
                        byte_count += len(block)
                        await asyncio.to_thread(output.write, block)
                        position += 1
                if byte_count != metadata["byte_count"] or digest.hexdigest() != metadata["sha256"]:
                    raise StoopwatchError("snapshot_corrupt", "Snapshot integrity verification failed")
                await self._owned(connection, job, lock=False)
        except BaseException:
            if created:
                await asyncio.to_thread(destination.unlink, missing_ok=True)
            raise

    async def checkpoint(self, job: Job, checkpoint: dict[str, str]) -> None:
        async with self.pool.connection() as connection:
            await self._run(connection, job.scope, job.run_id, lock=True)
            await self._owned(connection, job)
            checkpoint = await self._validate_checkpoint(connection, job, checkpoint)
            await connection.execute(
                "UPDATE stoopwatch.commands SET checkpoint=%s,updated_at=clock_timestamp() WHERE id=%s",
                (Jsonb(checkpoint), job.command_id))
            await self._prune_snapshots(connection, job.run_id, job.command_id)

    async def complete(self, job: Job, result: dict, checkpoint: dict[str, str] | None = None) -> None:
        if not isinstance(result, dict):
            raise TypeError("Completion requires an object result")
        async with self.pool.connection() as connection:
            run = await self._run(connection, job.scope, job.run_id, lock=True)
            command = await self._owned(connection, job)
            invalidated = self.definitions[job.capability].invalidates.get(job.stage, set())
            artifacts = {stage: value for stage, value in run["artifacts"].items() if stage not in invalidated}
            artifacts[job.stage] = result
            saved_checkpoint = checkpoint if checkpoint is not None else command["checkpoint"]
            if saved_checkpoint is not None:
                saved_checkpoint = await self._validate_checkpoint(connection, job, saved_checkpoint)
            saved = Jsonb(saved_checkpoint) if saved_checkpoint is not None else None
            await connection.execute(
                "UPDATE stoopwatch.commands SET status='completed',result=%s,checkpoint=%s,"
                "owner=NULL,lease_until=NULL,revision=revision+1,updated_at=clock_timestamp() WHERE id=%s",
                (Jsonb(result), saved, job.command_id))
            await connection.execute(
                "UPDATE stoopwatch.runs SET status='completed',completed_stage=%s,artifacts=%s,"
                "checkpoint=COALESCE(%s,checkpoint),revision=revision+1,updated_at=clock_timestamp() WHERE id=%s",
                (job.stage, Jsonb(artifacts), saved, job.run_id))
            await self._prune_snapshots(connection, job.run_id, job.command_id)

    @staticmethod
    def _snapshot_id(value: str) -> UUID:
        if not isinstance(value, str):
            raise StoopwatchError("invalid_request", "Snapshot reference must be a UUID string")
        try:
            return UUID(value)
        except ValueError:
            raise StoopwatchError("invalid_request", "Snapshot reference must be a UUID string") from None

    async def _validate_checkpoint(self, connection, job: Job, checkpoint: dict[str, str]) -> dict[str, str]:
        if not isinstance(checkpoint, dict) or any(not isinstance(key, str) or not key for key in checkpoint):
            raise TypeError("Checkpoint must map component names to snapshot IDs")
        references = {name: self._snapshot_id(value) for name, value in checkpoint.items()}
        identifiers = set(references.values())
        if identifiers:
            rows = await (await connection.execute(
                "SELECT id FROM stoopwatch.snapshots WHERE run_id=%s AND id=ANY(%s)",
                (job.run_id, list(identifiers)))).fetchall()
            if {row["id"] for row in rows} != identifiers:
                raise StoopwatchError("not_found", "A checkpoint snapshot was not found in this run")
        return {name: str(identifier) for name, identifier in references.items()}

    @staticmethod
    async def _prune_snapshots(connection, run_id: int, command_id: UUID | None = None) -> None:
        """Remove superseded/unattached blobs, retaining every durable reference.

        Callers hold the run lock, so another command cannot attach references
        concurrently. Active transfers are uncommitted and are never selected.
        """
        await connection.execute(
            "DELETE FROM stoopwatch.snapshots s WHERE s.run_id=%s "
            + ("AND s.command_id=%s " if command_id is not None else "")
            + "AND NOT EXISTS (SELECT 1 FROM stoopwatch.runs r, "
            "jsonb_each_text(COALESCE(r.checkpoint,'{}'::jsonb)) reference WHERE r.id=s.run_id AND reference.value=s.id::text) "
            "AND NOT EXISTS (SELECT 1 FROM stoopwatch.commands c, "
            "jsonb_each_text(COALESCE(c.checkpoint,'{}'::jsonb)) reference WHERE c.run_id=s.run_id AND reference.value=s.id::text)",
            (run_id, command_id) if command_id is not None else (run_id,))

    async def fail(self, job: Job, kind: str, safe_message: str) -> None:
        async with self.pool.connection() as connection:
            await self._run(connection, job.scope, job.run_id, lock=True)
            await self._owned(connection, job)
            await connection.execute(
                "UPDATE stoopwatch.commands SET status='failed',error_kind=%s,error_message=%s,"
                "owner=NULL,lease_until=NULL,revision=revision+1,updated_at=clock_timestamp() WHERE id=%s",
                (kind, safe_message, job.command_id))
            await connection.execute("UPDATE stoopwatch.runs SET status='failed',revision=revision+1,"
                                     "updated_at=clock_timestamp() WHERE id=%s", (job.run_id,))
            await self._prune_snapshots(connection, job.run_id, job.command_id)

    async def read(self, scope: Scope, run_id: int) -> dict:
        async with self.pool.connection() as connection:
            run = await self._run(connection, scope, run_id, lock=True)
            commands = await (await connection.execute(
                "SELECT id,stage,status,revision,accepted_revision,updated_at,error_kind,error_message FROM stoopwatch.commands "
                "WHERE run_id=%s ORDER BY accepted_revision", (run_id,))).fetchall()
            return {"id": run["id"], "scope": scope.model_dump(), "revision": run["revision"], "status": run["status"],
                    "capability": run["capability"], "current_stage": run["current_stage"],
                    "completed_stage": run["completed_stage"], "owner_user_id": run["owner_user_id"],
                    "artifacts": run["artifacts"], "updated_at": run["updated_at"].isoformat(),
                    "native_delivery_pending": await self.native.pending(connection, run_id),
                    "native_delivery_status": await self.native.delivery_status(connection, run_id),
                    "native_stopping_point": await self.native.stopping_point(connection, run_id),
                    "native_delivery_error": await self.native.delivery_error(connection, run_id), "commands": [
                        {"id": str(row["id"]), "stage": row["stage"], "status": row["status"], "revision": row["revision"],
                         "accepted_revision": row["accepted_revision"], "updated_at": row["updated_at"].isoformat(),
                         "error": None if row["error_kind"] is None else {"kind": row["error_kind"],
                             "message": row["error_message"]}} for row in commands]}

    async def read_private(self, job: Job) -> dict:
        async with self.pool.connection() as connection:
            run = await self._run(connection, job.scope, job.run_id, lock=True)
            command = await self._owned(connection, job)
            return {"id": run["id"], "scope": job.scope.model_dump(), "revision": run["revision"],
                    "artifacts": run["artifacts"], "completed_stage": run["completed_stage"],
                    "checkpoint": run["checkpoint"], "command_checkpoint": command["checkpoint"],
                    "payload": command["payload"]}

    @staticmethod
    async def _delete_history(connection, run, *, retention_days=None):
        """The caller holds the run lock; lock callbacks before testing them.

        This lock order also serializes admission and operator settlement. Live
        deliveries can neither be deleted mid-request nor claimed after deletion.
        Dead letters remain evidence until an operator resolves or abandons them.
        """
        if run["status"] in {"queued", "running"}:
            if retention_days is not None:
                return None
            raise StoopwatchError("conflict", "Active runs cannot be deleted")
        commands = await (await connection.execute(
            "SELECT status FROM stoopwatch.commands WHERE run_id=%s", (run["id"],))).fetchall()
        if any(command["status"] in {"queued", "running"} for command in commands):
            if retention_days is not None:
                return None
            raise StoopwatchError("conflict", "Active commands cannot be deleted")
        deliveries = await (await connection.execute(
            "SELECT n.delivery_status,n.updated_at,(n.lease_until>clock_timestamp()) AS leased FROM stoopwatch.native_requests n "
            "JOIN stoopwatch.commands c ON c.id=n.command_id WHERE c.run_id=%s FOR UPDATE OF n",
            (run["id"],))).fetchall()
        if any(row["delivery_status"] not in {"done", "abandoned"} or row["leased"] for row in deliveries):
            if retention_days is not None:
                return None
            raise StoopwatchError("conflict", "Resolve or explicitly abandon outstanding callbacks before deleting this run")
        if retention_days is not None:
            cutoff = await (await connection.execute(
                "SELECT clock_timestamp()-%s*interval '1 day' AS cutoff", (retention_days,))).fetchone()
            if run["updated_at"] >= cutoff["cutoff"] or any(row["updated_at"] >= cutoff["cutoff"] for row in deliveries):
                return None
        counts = await (await connection.execute(
            "SELECT count(*) AS snapshots,COALESCE(sum(byte_count),0) AS snapshot_bytes "
            "FROM stoopwatch.snapshots WHERE run_id=%s", (run["id"],))).fetchone()
        await connection.execute("DELETE FROM stoopwatch.native_requests WHERE command_id IN "
                                 "(SELECT id FROM stoopwatch.commands WHERE run_id=%s)", (run["id"],))
        await connection.execute("DELETE FROM stoopwatch.snapshots WHERE run_id=%s", (run["id"],))
        await connection.execute("DELETE FROM stoopwatch.cancellations WHERE run_id=%s", (run["id"],))
        await connection.execute("DELETE FROM stoopwatch.commands WHERE run_id=%s", (run["id"],))
        await connection.execute("DELETE FROM stoopwatch.runs WHERE id=%s", (run["id"],))
        return {"run_id": run["id"], "organization_id": run["organization_id"], "commands": len(commands), **counts}

    async def delete_run(self, organization_id, run_id, expected_revision):
        """Explicit deployment-admin deletion, fenced against new work."""
        async with self.pool.connection() as connection:
            run = await (await connection.execute(
                "SELECT * FROM stoopwatch.runs WHERE organization_id=%s AND id=%s FOR UPDATE",
                (organization_id, run_id))).fetchone()
            if run is None:
                raise StoopwatchError("not_found", "The run was not found in this organization")
            if run["revision"] != expected_revision:
                raise StoopwatchError("conflict", "Deletion requires the current run revision")
            return await self._delete_history(connection, run)

    async def prune_history(self, retention_days):
        """Delete one eligible run per transaction, without a history size cap.

        Re-evaluate age and callbacks after taking locks: concurrent replicas,
        a new stage, or an operator retry must never race a stale selection.
        """
        _lease(retention_days)
        deleted = []
        while True:
            async with self.pool.connection() as connection:
                run = await (await connection.execute(
                    "SELECT r.* FROM stoopwatch.runs r WHERE r.status IN ('completed','failed','cancelled') "
                    "AND r.updated_at<clock_timestamp()-%s*interval '1 day' "
                    "AND NOT EXISTS(SELECT 1 FROM stoopwatch.commands c WHERE c.run_id=r.id AND c.status IN ('queued','running')) "
                    "AND NOT EXISTS(SELECT 1 FROM stoopwatch.native_requests n JOIN stoopwatch.commands c ON c.id=n.command_id "
                    "WHERE c.run_id=r.id AND (n.delivery_status NOT IN ('done','abandoned') "
                    "OR n.updated_at>=clock_timestamp()-%s*interval '1 day')) "
                    "ORDER BY r.updated_at,r.id FOR UPDATE OF r SKIP LOCKED LIMIT 1",
                    (retention_days, retention_days))).fetchone()
                if run is None:
                    return deleted
                # Callback settlement takes the same run lock. A claimed pending
                # callback is excluded above; no pending transition can now race.
                if result := await self._delete_history(connection, run, retention_days=retention_days):
                    deleted.append(result)

    async def scratch_is_abandoned(self, command_id, revision):
        async with self.pool.connection() as connection:
            row = await (await connection.execute(
                "SELECT status,revision FROM stoopwatch.commands WHERE id=%s", (command_id,))).fetchone()
        # Missing commands were deleted only after terminal state. An expired
        # lease alone is insufficient; normal recovery must first fence it.
        return row is None or (row["status"] in {"completed", "failed", "cancelled"} and row["revision"] > revision)

    async def cancel(self, scope: Scope, run_id: int, principal: Principal, expected_revision: int,
                     request_id: UUID | None = None) -> dict:
        principal.assert_scope(scope)
        if request_id is not None and not isinstance(request_id, UUID):
            raise StoopwatchError("invalid_request", "Cancellation request_id must be a UUID")
        digest = _digest({"principal": principal.model_dump(mode="json"), "expected_revision": expected_revision})
        async with self.pool.connection() as connection:
            run = await self._run(connection, scope, run_id, lock=True)
            self._initiator(run, principal)
            if request_id is not None:
                existing = await (await connection.execute(
                    "SELECT request_digest,receipt FROM stoopwatch.cancellations "
                    "WHERE organization_id=%s AND project_id=%s AND group_id=%s AND run_id=%s AND request_id=%s",
                    (*_scope(scope), run_id, request_id))).fetchone()
                if existing:
                    if existing["request_digest"] != digest:
                        raise StoopwatchError("conflict", "The cancellation request ID is bound to different work or identity")
                    return existing["receipt"]
            if run["revision"] != expected_revision:
                raise StoopwatchError("conflict", "Cancellation requires the current run revision")
            # Cancellation atomically fences the old worker before returning.
            status, revision = run["status"], run["revision"]
            if status != "cancelled":
                status, revision = "cancelled", revision + 1
                await connection.execute(
                    "UPDATE stoopwatch.commands SET status=%s,owner=NULL,lease_until=NULL,"
                    "error_kind=%s,error_message=%s,revision=revision+1,updated_at=clock_timestamp() "
                    "WHERE run_id=%s AND status IN ('queued','running')",
                    (status, "cancelled", "Cancelled by the initiating user",
                     run_id))
                await connection.execute("UPDATE stoopwatch.runs SET status=%s,revision=%s,"
                                         "updated_at=clock_timestamp() WHERE id=%s", (status, revision, run_id))
                await self._prune_snapshots(connection, run_id)
            receipt = {"cancelled": status == "cancelled", "status": status, "revision": revision}
            if request_id is not None:
                await connection.execute(
                    "INSERT INTO stoopwatch.cancellations(organization_id,project_id,group_id,run_id,"
                    "request_id,request_digest,receipt) VALUES(%s,%s,%s,%s,%s,%s,%s)",
                    (*_scope(scope), run_id, request_id, digest, Jsonb(receipt)))
            return receipt

    async def recover_expired(self) -> list[dict]:
        async with self.pool.connection() as connection:
            runs = await (await connection.execute(
                "SELECT r.id FROM stoopwatch.runs r WHERE r.status='running' AND EXISTS "
                "(SELECT 1 FROM stoopwatch.commands c WHERE c.run_id=r.id AND c.status='running' "
                "AND c.lease_until<=clock_timestamp()) ORDER BY r.id FOR UPDATE OF r SKIP LOCKED")).fetchall()
            changed = []
            for run in runs:
                cursor = await connection.execute(
                    "UPDATE stoopwatch.commands SET status='failed',owner=NULL,lease_until=NULL,"
                    "error_kind='worker_interrupted',error_message='Worker lease expired; retry with a new request',"
                    "revision=revision+1,updated_at=clock_timestamp() WHERE run_id=%s "
                    "AND status='running' AND lease_until<=clock_timestamp() "
                    "RETURNING id,run_id,organization_id,project_id,group_id,capability,stage", (run["id"],))
                if cursor.rowcount:
                    await connection.execute("UPDATE stoopwatch.runs SET status='failed',revision=revision+1,"
                                             "updated_at=clock_timestamp() WHERE id=%s", (run["id"],))
                    await self._prune_snapshots(connection, run["id"])
                    changed.extend({"command_id": str(row["id"]), **{key: value for key, value in row.items() if key != "id"}}
                                   for row in await cursor.fetchall())
            return changed

    @staticmethod
    def _initiator(run: dict, principal: Principal) -> None:
        if run["owner_user_id"] != principal.actor.user_id:
            raise StoopwatchError("forbidden", "Only the initiating user may change this run")

    @staticmethod
    async def _run(connection, scope: Scope, run_id: int, *, lock: bool = False) -> dict:
        row = await (await connection.execute(
            "SELECT id,organization_id,project_id,group_id,owner_user_id,capability,revision,status,current_stage,"
            "completed_stage,artifacts,checkpoint,updated_at FROM stoopwatch.runs WHERE id=%s AND organization_id=%s AND project_id=%s AND group_id=%s"
            + (" FOR UPDATE" if lock else ""), (run_id, *_scope(scope)))).fetchone()
        if row is None:
            raise StoopwatchError("not_found", "Run was not found in the requested scope")
        return row

    @staticmethod
    async def _owned(connection, job: Job, *, lock: bool = True) -> dict:
        row = await (await connection.execute(
            "SELECT id,payload,checkpoint FROM stoopwatch.commands WHERE id=%s AND run_id=%s AND organization_id=%s AND project_id=%s "
            "AND group_id=%s AND capability=%s AND stage=%s AND status='running' AND owner=%s AND revision=%s AND lease_until>clock_timestamp()"
            + (" FOR UPDATE" if lock else ""),
            (job.command_id, job.run_id, *_scope(job.scope), job.capability, job.stage, job.owner, job.revision))).fetchone()
        if row is None:
            raise StoopwatchError("cancelled", "Command ownership or lease changed")
        return row
