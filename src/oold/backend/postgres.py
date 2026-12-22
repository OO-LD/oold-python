try:
    import psycopg
    from psycopg import errors, sql
    from psycopg.types.json import Jsonb
except ImportError as exc:
    raise ImportError("PostgresDocumentStore needs psycopg, install it with: pip install 'oold[postgres]'") from exc

import contextlib
from collections.abc import Callable
from typing import Any, TypeVar

from pydantic import Field

from oold.backend.interface import Backend, LinkedDataFormat, StoreResult

_T = TypeVar("_T")


class PostgresDocumentStore(Backend):
    """Persist entities as JSONB rows in PostgreSQL, one row per IRI."""

    dsn: str
    table: str = Field(default="entities", pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
    format: LinkedDataFormat = LinkedDataFormat.JSON
    connect_timeout: int | None = 10
    """Seconds to wait for a connection. psycopg's own default retries for minutes
    per resolved address, so an unreachable server blocked construction for over
    four minutes on Windows. Ignored when the DSN sets ``connect_timeout``."""
    _conn: psycopg.Connection | None = None

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._ensure_table()

    def _ensure_table(self) -> None:
        """Create the table unless it already exists.

        Checked first, because ``CREATE TABLE IF NOT EXISTS`` needs CREATE on the
        schema even when the table is there - which a role granted only DML on an
        existing table lacks, and since PostgreSQL 15 non-owners lack it on
        ``public`` by default.
        """
        conn = self._connection()
        name = sql.Identifier(self.table).as_string(conn)
        if conn.execute("SELECT to_regclass(%s)", (name,)).fetchone()[0] is not None:
            return
        # Two processes may create it at once: IF NOT EXISTS does not serialise
        # concurrent creation, and the loser fails on the catalog's unique index.
        # The table exists then, which is all this asked for.
        with contextlib.suppress(errors.DuplicateTable, errors.UniqueViolation):
            conn.execute(
                sql.SQL("CREATE TABLE IF NOT EXISTS {} (id TEXT PRIMARY KEY, data JSONB)").format(
                    sql.Identifier(self.table)
                )
            )

    def _connection(self) -> psycopg.Connection:
        if self._conn is None or self._conn.closed:
            kwargs: dict[str, Any] = {"autocommit": True}
            if self.connect_timeout is not None and "connect_timeout" not in self.dsn:
                kwargs["connect_timeout"] = self.connect_timeout
            self._conn = psycopg.connect(self.dsn, **kwargs)
        return self._conn

    def _run(self, operation: Callable[[psycopg.Connection], _T]) -> _T:
        """Run ``operation``, reconnecting once if the connection turns out dead.

        psycopg only marks a connection broken after a call has failed on it, so
        after a server restart or an idle timeout the first call would otherwise
        raise. Retrying is safe: reads have no effect, and writes are an upsert
        in one transaction, which either did not commit or commits the same rows.
        """
        try:
            return operation(self._connection())
        except psycopg.OperationalError:
            if self._conn is None or not self._conn.broken:
                raise  # a statement error, not a dead connection
            self.close()
            return operation(self._connection())

    def close(self):
        """Close the connection if it is open."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def resolve_iris(self, iris: list[str]) -> dict[str, dict]:
        query = sql.SQL("SELECT id, data FROM {} WHERE id = ANY(%s::text[])").format(sql.Identifier(self.table))

        def read(conn: psycopg.Connection) -> dict[str, dict]:
            with conn.cursor() as cur:
                cur.execute(query, (iris,))
                return dict(cur.fetchall())

        rows = self._run(read)
        # request order, as the in-memory store answers; the heap order of the
        # rows is arbitrary
        return {iri: rows[iri] for iri in iris if iri in rows}

    def store_json_dicts(self, json_dicts: dict[str, dict]) -> StoreResult:
        query = sql.SQL(
            "INSERT INTO {} (id, data) VALUES (%s, %s) ON CONFLICT (id) DO UPDATE SET data = EXCLUDED.data"
        ).format(sql.Identifier(self.table))
        params = [(iri, Jsonb(d)) for iri, d in json_dicts.items()]

        def write(conn: psycopg.Connection) -> None:
            with conn.transaction(), conn.cursor() as cur:
                cur.executemany(query, params)

        self._run(write)
        return StoreResult(success=True)
