"""Durable scoped request claims; unknown model outcomes never replay inference."""
from contextlib import asynccontextmanager
from controlplane_accounting import AccountingError

from importlib.resources import files
SCHEMA = files('ai_service').joinpath('migrations/0001_accounting.sql').read_text()



class PostgresJournal:
    def __init__(self, dsn):
        self.dsn = dsn

    @asynccontextmanager
    async def transaction(self, scope, request_id, initial=None):
        import psycopg
        from psycopg.types.json import Jsonb
        key = (scope.tenant_id, scope.subject_id, request_id)
        try:
            async with await psycopg.AsyncConnection.connect(self.dsn, connect_timeout=2) as conn:
                await conn.execute("SET LOCAL statement_timeout = '10s'")
                await conn.execute("SET LOCAL lock_timeout = '5s'")
                await conn.execute("SELECT set_config('app.current_tenant_id',%s,true), set_config('app.current_subject_id',%s,true)", (scope.tenant_id, scope.subject_id))
                if initial is not None:
                    await conn.execute('INSERT INTO ai_accounting_requests VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING', (*key, Jsonb(initial)))
                cursor = await conn.execute('SELECT state FROM ai_accounting_requests WHERE tenant_id=%s AND subject_id=%s AND request_id=%s FOR UPDATE', key)
                result = await cursor.fetchone()
                if result is None:
                    raise AccountingError('not_found')
                row = result[0]
                yield row
                await conn.execute('UPDATE ai_accounting_requests SET state=%s WHERE tenant_id=%s AND subject_id=%s AND request_id=%s', (Jsonb(row), *key))
        except psycopg.Error:
            raise AccountingError('unavailable') from None

    async def create(self, scope, request_id, initial):
        async with self.transaction(scope, request_id, initial) as row:
            return dict(row)

    async def read(self, scope, request_id):
        async with self.transaction(scope, request_id) as row:
            return dict(row)

    async def transition(self, scope, request_id, expected, update, *, strict=False):
        async with self.transaction(scope, request_id) as row:
            if row['stage'] == expected:
                row.update(update)
            elif strict:
                raise AccountingError('conflict')
            return dict(row)
