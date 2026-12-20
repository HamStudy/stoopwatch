"""Native mirror correlation and a durable, leased Sentry callback outbox.

Commands remain owned by Store. A native mapping is inserted in the same
transaction as admission; terminal commands automatically become deliverable.
"""

from psycopg.types.json import Jsonb

from .domain import Scope, StoopwatchError

SCHEMA = """
CREATE TABLE IF NOT EXISTS stoopwatch.native_requests (
    command_id uuid PRIMARY KEY REFERENCES stoopwatch.commands(id),
    organization_id bigint NOT NULL,
    run_uuid uuid NOT NULL,
    request_id uuid NOT NULL,
    request jsonb NOT NULL,
    phase text NOT NULL DEFAULT 'result' CHECK (phase IN ('result','hook','done')),
    delivery_status text NOT NULL DEFAULT 'pending' CHECK (delivery_status IN ('pending','dead_letter','abandoned','done')),
    owner text, lease_until timestamptz,
    next_attempt timestamptz NOT NULL DEFAULT clock_timestamp(),
    attempts integer NOT NULL DEFAULT 0,
    last_error text,
    last_http_status integer,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (organization_id,request_id)
);
CREATE INDEX IF NOT EXISTS native_mirror ON stoopwatch.native_requests(organization_id,run_uuid);
CREATE INDEX IF NOT EXISTS native_delivery_pending ON stoopwatch.native_requests(next_attempt)
    WHERE delivery_status = 'pending';
"""


class NativeStore:
    def __init__(self, pool):
        self.pool = pool

    @staticmethod
    async def find_request(connection, organization_id, request_id):
        return await (await connection.execute(
            "SELECT c.request_digest FROM stoopwatch.native_requests n "
            "JOIN stoopwatch.commands c ON c.id=n.command_id WHERE n.organization_id=%s AND n.request_id=%s",
            (organization_id, request_id))).fetchone()

    @staticmethod
    async def find_mirror(connection, organization_id, run_uuid):
        return await (await connection.execute(
            "SELECT c.run_id FROM stoopwatch.native_requests n JOIN stoopwatch.commands c ON c.id=n.command_id "
            "WHERE n.organization_id=%s AND n.run_uuid=%s LIMIT 1", (organization_id, run_uuid))).fetchone()

    @staticmethod
    async def insert(connection, command_id, organization_id, request_id, request):
        await connection.execute(
            "INSERT INTO stoopwatch.native_requests(command_id,organization_id,run_uuid,request_id,request) VALUES(%s,%s,%s,%s,%s)",
            (command_id, organization_id, request["run_uuid"], request_id, Jsonb(request)))

    @staticmethod
    async def pending(connection, run_id):
        row = await (await connection.execute(
            "SELECT EXISTS(SELECT 1 FROM stoopwatch.native_requests n JOIN stoopwatch.commands c ON c.id=n.command_id "
            "WHERE c.run_id=%s AND n.delivery_status='pending') AS pending", (run_id,))).fetchone()
        return row["pending"]

    @staticmethod
    async def stopping_point(connection, run_id):
        row = await (await connection.execute(
            "SELECT n.request->>'stopping_point' AS stopping_point FROM stoopwatch.native_requests n "
            "JOIN stoopwatch.commands c ON c.id=n.command_id WHERE c.run_id=%s "
            "ORDER BY c.accepted_revision DESC LIMIT 1", (run_id,))).fetchone()
        return row["stopping_point"] if row else None

    @staticmethod
    async def delivery_error(connection, run_id):
        row = await (await connection.execute(
            "SELECT n.last_error FROM stoopwatch.native_requests n JOIN stoopwatch.commands c ON c.id=n.command_id "
            "WHERE c.run_id=%s ORDER BY c.accepted_revision DESC LIMIT 1", (run_id,))).fetchone()
        return row["last_error"] if row and row["last_error"] not in {None, "mirror_pending"} else None

    @staticmethod
    async def delivery_status(connection, run_id):
        row = await (await connection.execute(
            "SELECT n.delivery_status FROM stoopwatch.native_requests n JOIN stoopwatch.commands c ON c.id=n.command_id "
            "WHERE c.run_id=%s ORDER BY c.accepted_revision DESC LIMIT 1", (run_id,))).fetchone()
        return row["delivery_status"] if row else None

    async def scope(self, organization_id, run_id):
        async with self.pool.connection() as connection:
            row = await (await connection.execute(
                "SELECT r.organization_id,r.project_id,r.group_id FROM stoopwatch.runs r "
                "WHERE r.organization_id=%s AND r.id=%s AND EXISTS (SELECT 1 FROM stoopwatch.commands c "
                "JOIN stoopwatch.native_requests n ON n.command_id=c.id WHERE c.run_id=r.id)",
                (organization_id, run_id))).fetchone()
        if row is None:
            raise StoopwatchError("not_found", "The Hunch run was not found in this organization")
        return Scope.model_validate(row)

    async def reference(self, organization_id, run_id):
        """Return the persisted Sentry UUID, not an inferred numeric identity."""
        async with self.pool.connection() as connection:
            row = await (await connection.execute(
                "SELECT n.run_uuid FROM stoopwatch.native_requests n "
                "JOIN stoopwatch.commands c ON c.id=n.command_id "
                "WHERE n.organization_id=%s AND c.run_id=%s LIMIT 1",
                (organization_id, run_id))).fetchone()
        if row is None:
            raise StoopwatchError("not_found", "The native investigation reference was not found")
        return str(row["run_uuid"])

    async def claim(self, owner, lease_seconds):
        async with self.pool.connection() as connection:
            row = await (await connection.execute(
                "SELECT n.command_id FROM stoopwatch.native_requests n JOIN stoopwatch.commands c ON c.id=n.command_id "
                "WHERE n.delivery_status='pending' AND c.status IN ('completed','failed','cancelled') "
                "AND n.next_attempt<=clock_timestamp() AND (n.owner IS NULL OR n.lease_until<=clock_timestamp()) "
                "ORDER BY n.next_attempt,n.command_id FOR UPDATE OF n SKIP LOCKED LIMIT 1")).fetchone()
            if row is None:
                return None
            return await (await connection.execute(
                "UPDATE stoopwatch.native_requests n SET owner=%s,lease_until=clock_timestamp()+%s*interval '1 second',"
                "attempts=n.attempts+1 FROM stoopwatch.commands c WHERE n.command_id=%s AND c.id=n.command_id "
                "RETURNING n.*,c.run_id,c.project_id,c.group_id,c.principal,c.stage,c.status,c.error_kind,c.error_message",
                (owner, lease_seconds, row["command_id"]))).fetchone()

    async def advance(self, delivery, phase, *, error=None, retry_seconds=0, status=None, http_status=None):
        status = status or ("done" if phase == "done" else "pending")
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                "UPDATE stoopwatch.native_requests SET phase=%s,delivery_status=%s,owner=NULL,lease_until=NULL,last_error=%s,"
                "last_http_status=%s,updated_at=clock_timestamp(),"
                "next_attempt=clock_timestamp()+%s*interval '1 second' "
                "WHERE command_id=%s AND owner=%s AND attempts=%s AND phase=%s AND delivery_status='pending' "
                "AND lease_until>clock_timestamp()",
                (phase, status, error, http_status, retry_seconds, delivery["command_id"], delivery["owner"],
                 delivery["attempts"], delivery["phase"]))
            return cursor.rowcount == 1

    async def list_deliveries(self, *, organization_id=None, status="dead_letter"):
        """Deployment-admin view: IDs and operational metadata, never saved inputs."""
        clauses, parameters = [], []
        if organization_id is not None:
            clauses.append("n.organization_id=%s")
            parameters.append(organization_id)
        if status is not None:
            clauses.append("n.delivery_status=%s")
            parameters.append(status)
        async with self.pool.connection() as connection:
            return await (await connection.execute(
                "SELECT n.command_id,n.organization_id,c.project_id,c.group_id,c.run_id,r.revision AS run_revision,"
                "n.run_uuid,c.stage,n.phase,n.delivery_status,n.attempts,n.last_error,n.last_http_status,"
                "n.next_attempt,n.lease_until,n.updated_at FROM stoopwatch.native_requests n "
                "JOIN stoopwatch.commands c ON c.id=n.command_id JOIN stoopwatch.runs r ON r.id=c.run_id "
                + ("WHERE " + " AND ".join(clauses) + " " if clauses else "")
                + "ORDER BY n.updated_at,n.command_id", parameters)).fetchall()

    async def settle(self, organization_id, command_id, *, action):
        """Act as a database operator, preserving the original Sentry principal.

        Never reset or steal a live callback lease. Retrying an older command
        would overwrite a newer native mirror, so only the latest is retryable.
        """
        if action not in {"retry", "abandon"}:
            raise StoopwatchError("invalid_request", "Choose retry or abandon")
        async with self.pool.connection() as connection:
            run = await (await connection.execute(
                "SELECT r.id FROM stoopwatch.runs r JOIN stoopwatch.commands c ON c.run_id=r.id "
                "WHERE c.id=%s AND r.organization_id=%s FOR UPDATE OF r", (command_id, organization_id))).fetchone()
            if run is None:
                raise StoopwatchError("not_found", "The callback was not found in this organization")
            row = await (await connection.execute(
                "SELECT n.*,c.status,c.accepted_revision,(n.lease_until>clock_timestamp()) AS leased "
                "FROM stoopwatch.native_requests n JOIN stoopwatch.commands c ON c.id=n.command_id "
                "WHERE n.command_id=%s FOR UPDATE OF n", (command_id,))).fetchone()
            if row is None:
                raise StoopwatchError("not_found", "The command has no native callback")
            if row["leased"] or row["status"] in {"queued", "running"}:
                raise StoopwatchError("conflict", "An active command or callback cannot be settled")
            if row["delivery_status"] == "done":
                raise StoopwatchError("conflict", "The callback has already been delivered")
            if action == "retry":
                if row["delivery_status"] not in {"dead_letter", "abandoned"}:
                    raise StoopwatchError("conflict", "The callback is already scheduled for delivery")
                newer = await (await connection.execute(
                    "SELECT EXISTS(SELECT 1 FROM stoopwatch.commands WHERE run_id=%s AND accepted_revision>%s) AS newer",
                    (run["id"], row["accepted_revision"]))).fetchone()
                if newer["newer"]:
                    raise StoopwatchError("conflict", "A newer command supersedes this callback; abandon it instead")
            target = "pending" if action == "retry" else "abandoned"
            await connection.execute(
                "UPDATE stoopwatch.native_requests SET delivery_status=%s,owner=NULL,lease_until=NULL,"
                "attempts=attempts+1,next_attempt=clock_timestamp(),updated_at=clock_timestamp() WHERE command_id=%s",
                (target, command_id))
            return {"command_id": str(command_id), "organization_id": organization_id,
                    "run_id": run["id"], "phase": row["phase"], "delivery_status": target}
