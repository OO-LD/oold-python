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

from oold.backend.interface import (
    Backend,
    ComparisonOperator,
    Condition,
    LinkedDataFormat,
    Query,
    QueryParam,
    ResolveResult,
    StoreResult,
    field_path,
)

# Fragments only: field names and values are always bound parameters.
_COMPARISONS = {
    ComparisonOperator.LT: "<",
    ComparisonOperator.LE: "<=",
    ComparisonOperator.GT: ">",
    ComparisonOperator.GE: ">=",
}


def _json_type(value: Any) -> str:
    if isinstance(value, bool):  # before the number test: bool is an int subclass
        return "boolean"
    return "string" if isinstance(value, str) else "null" if value is None else "number"


def _where(node: Query | Condition) -> tuple[str, list[Any]]:
    """Render a query tree as a WHERE clause and its parameters.

    Equality is jsonb containment, which a GIN index serves. Ranges compare the
    value at the path and only against values of the same JSON type: jsonb
    orders across types (null sorts below every number), Python raises.
    """
    if isinstance(node, Query):
        if node.operator not in ("and", "or"):
            raise NotImplementedError(f"Operator {node.operator} not implemented")
        left, left_params = _where(node.op1)
        right, right_params = _where(node.op2)
        return f"({left}) {node.operator.upper()} ({right})", left_params + right_params
    if not isinstance(node, Condition):
        raise TypeError("Invalid query type")

    path = field_path(node.field)
    operator = node.operator or ComparisonOperator.EQ
    if operator == ComparisonOperator.EQ:
        contained: Any = node.value
        for segment in reversed(path):
            contained = {segment: contained}
        return "data @> %s", [Jsonb(contained)]
    if operator == ComparisonOperator.NE:
        return "(data #> %s::text[]) <> %s", [path, Jsonb(node.value)]
    return (
        f"(jsonb_typeof(data #> %s::text[]) = %s AND (data #> %s::text[]) {_COMPARISONS[operator]} %s)",
        [path, _json_type(node.value), path, Jsonb(node.value)],
    )


_T = TypeVar("_T")


class PostgresDocumentStore(Backend):
    """Persist entities as JSONB rows in PostgreSQL, one row per IRI.

    ``index`` adds a GIN index (``jsonb_path_ops``), which serves equality
    conditions on any path; range conditions scan the table.
    """

    dsn: str
    table: str = Field(default="entities", pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,57}$")
    format: LinkedDataFormat = LinkedDataFormat.JSON
    index: bool = True
    query_limit: int | None = Field(default=None, gt=0)
    connect_timeout: int | None = 10
    """Seconds to wait for a connection. psycopg's own default retries for minutes
    per resolved address, so an unreachable server blocked construction for over
    four minutes on Windows. Ignored when the DSN sets ``connect_timeout``."""
    _conn: psycopg.Connection | None = None

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._ensure_schema()

    def _exists(self, conn: psycopg.Connection, name: str) -> bool:
        quoted = sql.Identifier(name).as_string(conn)
        return conn.execute("SELECT to_regclass(%s)", (quoted,)).fetchone()[0] is not None

    def _ensure_schema(self) -> None:
        """Create the table and index unless they already exist.

        Checked first, because both CREATE statements need privileges even when
        the object is there - CREATE on the schema for the table, ownership of
        the table for the index - which a role granted only DML on an existing
        table lacks. Since PostgreSQL 15 non-owners lack CREATE on ``public`` by
        default.

        Two processes may create an object at once: IF NOT EXISTS does not
        serialise concurrent creation, and the loser fails on the catalog's
        unique index. The object exists then, which is all this asked for.
        """
        conn = self._connection()
        table = sql.Identifier(self.table)
        if not self._exists(conn, self.table):
            with contextlib.suppress(errors.DuplicateTable, errors.UniqueViolation):
                conn.execute(sql.SQL("CREATE TABLE IF NOT EXISTS {} (id TEXT PRIMARY KEY, data JSONB)").format(table))
        index = f"{self.table}_gin"
        if self.index and not self._exists(conn, index):
            with contextlib.suppress(errors.DuplicateTable, errors.UniqueViolation):
                conn.execute(
                    sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {} USING GIN (data jsonb_path_ops)").format(
                        sql.Identifier(index), table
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

    def _fetch(self, statement: sql.Composable, params: Any) -> dict[str, dict]:
        def read(conn: psycopg.Connection) -> dict[str, dict]:
            with conn.cursor() as cur:
                cur.execute(statement, params)
                return dict(cur.fetchall())

        return self._run(read)

    def resolve_iris(self, iris: list[str]) -> dict[str, dict]:
        query = sql.SQL("SELECT id, data FROM {} WHERE id = ANY(%s::text[])").format(sql.Identifier(self.table))
        rows = self._fetch(query, (iris,))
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

    def _select(self, query: Query | Condition) -> tuple[sql.Composable, list[Any]]:
        where, params = _where(query)
        statement = sql.SQL("SELECT id, data FROM {} WHERE ").format(sql.Identifier(self.table)) + sql.SQL(where)
        statement += sql.SQL(" ORDER BY id")
        if self.query_limit is not None:
            statement += sql.SQL(" LIMIT %s")
            params.append(self.query_limit)
        return statement, params

    def query(self, param: QueryParam) -> ResolveResult:
        model_cls = self._model_cls_for(param.model_cls)
        statement, params = self._select(param.query)
        return self._to_nodes(self._fetch(statement, params), model_cls)
