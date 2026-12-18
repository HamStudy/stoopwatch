"""Isolated disposable PostgreSQL databases shared by integration tests."""

import os
from urllib.parse import unquote, urlsplit, urlunsplit
from uuid import uuid4

import pytest
from psycopg import AsyncConnection, sql


class PrivateDSN(str):
    def __repr__(self):
        return "'<disposable local PostgreSQL test database>'"


@pytest.fixture
async def database():
    configured = os.getenv("STOOPWATCH_TEST_DATABASE_URL")
    if not configured:
        pytest.skip("Set STOOPWATCH_TEST_DATABASE_URL to a disposable *_test PostgreSQL database")
    base = urlsplit(configured)
    assert unquote(base.path).endswith("_test")
    name = "stoopwatch_workflow_" + uuid4().hex + "_test"
    admin = await AsyncConnection.connect(configured, autocommit=True)
    await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield PrivateDSN(urlunsplit((base.scheme, base.netloc, "/" + name, base.query, base.fragment)))
    finally:
        await admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
        await admin.close()
