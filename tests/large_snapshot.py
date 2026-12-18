"""Explicit >1 GiB snapshot acceptance; uses and removes a disposable database.

Run from the repository root with STOOPWATCH_TEST_DATABASE_URL configured.
Uses approximately 2 GiB of temporary file space; never accesses Sentry or SCM.
"""

import asyncio
import hashlib
import json
import time

from test_store import DATABASE, StoreTests


async def main():
    fixture = StoreTests()
    await fixture.asyncSetUp()
    try:
        _, job = await fixture.accepted_job()
        await fixture.store.heartbeat(job, 3600)
        source = fixture.scratch / 'over-one-gib.bin'
        size = 1024 ** 3 + 65537
        with source.open('wb') as output:
            output.truncate(size)
            output.seek(0)
            output.write(b'HEAD')
            output.seek(size - 4)
            output.write(b'TAIL')
        def digest(path):
            with path.open('rb') as stream:
                return hashlib.file_digest(stream, 'sha256').hexdigest()
        expected = await asyncio.to_thread(digest, source)
        started = time.monotonic()
        identifier = await fixture.store.save_snapshot(job, source)
        await fixture.store.checkpoint(job, {'base': identifier})
        destination = fixture.scratch / 'restored.bin'
        await fixture.store.restore_snapshot(job, identifier, destination)
        assert destination.stat().st_size == size
        assert await asyncio.to_thread(digest, destination) == expected
        chunks = await fixture.scalar('SELECT count(*) FROM stoopwatch.snapshot_chunks')
        assert chunks == 129
        print(json.dumps({'status': 'passed', 'archive_bytes': size, 'chunks': chunks,
                          'sha256_verified': True, 'duration_seconds': round(time.monotonic()-started, 2)}))
    finally:
        await fixture.asyncTearDown()
if __name__ == "__main__":
    if not DATABASE:
        raise SystemExit("Set STOOPWATCH_TEST_DATABASE_URL to a disposable *_test database")
    asyncio.run(main())
