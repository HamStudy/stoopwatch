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
    owner text, lease_until timestamptz,
    next_attempt timestamptz NOT NULL DEFAULT clock_timestamp(),
    attempts integer NOT NULL DEFAULT 0,
    last_error text,
    UNIQUE (organization_id,request_id)
);
CREATE INDEX IF NOT EXISTS native_mirror ON stoopwatch.native_requests(organization_id,run_uuid);
CREATE INDEX IF NOT EXISTS native_delivery_pending ON stoopwatch.native_requests(next_attempt)
    WHERE phase <> 'done';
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
            "WHERE c.run_id=%s AND n.phase<>'done') AS pending", (run_id,))).fetchone()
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

    async def claim(self, owner, lease_seconds):
        async with self.pool.connection() as connection:
            row = await (await connection.execute(
                "SELECT n.command_id FROM stoopwatch.native_requests n JOIN stoopwatch.commands c ON c.id=n.command_id "
                "WHERE n.phase<>'done' AND c.status IN ('completed','failed','cancelled') "
                "AND n.next_attempt<=clock_timestamp() AND (n.owner IS NULL OR n.lease_until<=clock_timestamp()) "
                "ORDER BY n.next_attempt,n.command_id FOR UPDATE OF n SKIP LOCKED LIMIT 1")).fetchone()
            if row is None:
                return None
            return await (await connection.execute(
                "UPDATE stoopwatch.native_requests n SET owner=%s,lease_until=clock_timestamp()+%s*interval '1 second',"
                "attempts=n.attempts+1 FROM stoopwatch.commands c WHERE n.command_id=%s AND c.id=n.command_id "
                "RETURNING n.*,c.run_id,c.project_id,c.group_id,c.principal,c.stage,c.status,c.error_kind,c.error_message",
                (owner, lease_seconds, row["command_id"]))).fetchone()

    async def advance(self, delivery, phase, *, error=None, retry_seconds=0):
        async with self.pool.connection() as connection:
            cursor = await connection.execute(
                "UPDATE stoopwatch.native_requests SET phase=%s,owner=NULL,lease_until=NULL,last_error=%s,"
                "next_attempt=clock_timestamp()+%s*interval '1 second' "
                "WHERE command_id=%s AND owner=%s AND attempts=%s AND phase=%s AND lease_until>clock_timestamp()",
                (phase, error, retry_seconds, delivery["command_id"], delivery["owner"], delivery["attempts"], delivery["phase"]))
            return cursor.rowcount == 1
