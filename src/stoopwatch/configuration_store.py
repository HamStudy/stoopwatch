"""Additive, organization-scoped configuration records in the existing database."""

from contextlib import asynccontextmanager

from psycopg.types.json import Jsonb

from .domain import StoopwatchError

SCHEMA = """
CREATE SEQUENCE IF NOT EXISTS stoopwatch.model_profile_revision;
CREATE TABLE IF NOT EXISTS stoopwatch.model_profiles (
    organization_id bigint NOT NULL,
    name text NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    profile jsonb NOT NULL,
    encrypted_api_key text NOT NULL,
    credential_fields jsonb NOT NULL DEFAULT '["api_key"]'::jsonb,
    updated_by bigint NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (organization_id, name)
);
ALTER TABLE stoopwatch.model_profiles ADD COLUMN IF NOT EXISTS credential_fields
    jsonb NOT NULL DEFAULT '["api_key"]'::jsonb;
CREATE TABLE IF NOT EXISTS stoopwatch.project_settings (
    organization_id bigint NOT NULL,
    project_id bigint NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    settings jsonb NOT NULL,
    updated_by bigint NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (organization_id, project_id)
);
"""


class ConfigurationStore:
    def __init__(self, pool):
        self.pool = pool

    @asynccontextmanager
    async def session(self, organization_id: int, *, write: bool = False):
        async with self.pool.connection() as connection:
            if write:
                # Serialize reference validation and writes across pods: a profile
                # cannot be deleted concurrently with a project selecting it.
                await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                                         (f"stoopwatch:configuration:{organization_id}",))
            yield ConfigurationSession(connection, organization_id)


class ConfigurationSession:
    def __init__(self, connection, organization_id):
        self.connection, self.organization_id = connection, organization_id

    async def project(self, project_id):
        return await (await self.connection.execute(
            "SELECT * FROM stoopwatch.project_settings WHERE organization_id=%s AND project_id=%s",
            (self.organization_id, project_id))).fetchone()

    async def projects(self):
        return await (await self.connection.execute(
            "SELECT * FROM stoopwatch.project_settings WHERE organization_id=%s",
            (self.organization_id,))).fetchall()

    async def profile(self, name):
        return await (await self.connection.execute(
            "SELECT * FROM stoopwatch.model_profiles WHERE organization_id=%s AND name=%s",
            (self.organization_id, name))).fetchone()

    async def profiles(self):
        return await (await self.connection.execute(
            "SELECT * FROM stoopwatch.model_profiles WHERE organization_id=%s ORDER BY name",
            (self.organization_id,))).fetchall()

    @staticmethod
    def expect_revision(row, expected):
        if (row["revision"] if row else 0) != expected:
            raise StoopwatchError("conflict", "Settings changed; reload before saving")

    async def save_project(self, project_id, settings, revision, user_id):
        await self.connection.execute("""
            INSERT INTO stoopwatch.project_settings
                (organization_id,project_id,settings,revision,updated_by) VALUES (%s,%s,%s,%s,%s)
            ON CONFLICT (organization_id,project_id) DO UPDATE SET
                settings=EXCLUDED.settings, revision=EXCLUDED.revision,
                updated_by=EXCLUDED.updated_by, updated_at=clock_timestamp()
            """, (self.organization_id, project_id, Jsonb(settings), revision, user_id))

    async def save_profile(self, name, profile, encrypted_api_key, user_id, *, credential_fields):
        await self.connection.execute("""
            INSERT INTO stoopwatch.model_profiles
                (organization_id,name,profile,encrypted_api_key,credential_fields,revision,updated_by)
                VALUES (%s,%s,%s,%s,%s,nextval('stoopwatch.model_profile_revision'),%s)
            ON CONFLICT (organization_id,name) DO UPDATE SET
                profile=EXCLUDED.profile, encrypted_api_key=EXCLUDED.encrypted_api_key,
                credential_fields=EXCLUDED.credential_fields,
                revision=EXCLUDED.revision, updated_by=EXCLUDED.updated_by, updated_at=clock_timestamp()
            """, (self.organization_id, name, Jsonb(profile), encrypted_api_key, Jsonb(credential_fields), user_id))

    async def delete_profile(self, name):
        await self.connection.execute("DELETE FROM stoopwatch.model_profiles WHERE organization_id=%s AND name=%s",
                                      (self.organization_id, name))
