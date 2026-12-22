import importlib
import sys

import pytest

pytest.importorskip("psycopg")

from pydantic import ValidationError

from oold.backend.postgres import PostgresDocumentStore


@pytest.mark.parametrize("table", ["", "1abc", "a-b", 'x"; DROP TABLE y;--', "a" * 64])
def test_invalid_table_name_is_rejected_before_connecting(table):
    with pytest.raises(ValidationError):
        PostgresDocumentStore(dsn="postgresql://unused", table=table)


def test_missing_driver_names_the_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    monkeypatch.delitem(sys.modules, "oold.backend.postgres")

    with pytest.raises(ImportError, match=r"oold\[postgres\]"):
        importlib.import_module("oold.backend.postgres")


@pytest.mark.postgres
def test_close_is_idempotent_and_the_store_reconnects(postgres_store):
    postgres_store.store_json_dicts({"ex:a": {"name": "one"}})
    postgres_store.close()
    postgres_store.close()

    assert postgres_store.resolve_iris(["ex:a"]) == {"ex:a": {"name": "one"}}


@pytest.mark.postgres
def test_store_overwrites_existing_iri(postgres_store):
    postgres_store.store_json_dicts({"ex:a": {"name": "one"}})
    postgres_store.store_json_dicts({"ex:a": {"name": "two"}})

    assert postgres_store.resolve_iris(["ex:a"]) == {"ex:a": {"name": "two"}}


@pytest.mark.postgres
def test_resolve_skips_unknown_iris(postgres_store):
    postgres_store.store_json_dicts({"ex:a": {"name": "one"}})

    assert postgres_store.resolve_iris(["ex:a", "ex:missing"]) == {"ex:a": {"name": "one"}}
    assert postgres_store.resolve_iris([]) == {}


@pytest.mark.postgres
def test_nested_json_roundtrips(postgres_store):
    doc = {
        "name": "Zoë",
        "tags": ["a", "b"],
        "nested": {"n": 1, "f": 1.5, "flag": True, "none": None, "list": [{"k": "v"}]},
    }
    postgres_store.store_json_dicts({"ex:doc": doc})

    assert postgres_store.resolve_iris(["ex:doc"]) == {"ex:doc": doc}


@pytest.mark.postgres
def test_data_persists_across_instances(postgres_store):
    postgres_store.store_json_dicts({"ex:a": {"name": "one"}})
    postgres_store.close()

    reopened = PostgresDocumentStore(dsn=postgres_store.dsn, table=postgres_store.table)
    try:
        assert reopened.resolve_iris(["ex:a"]) == {"ex:a": {"name": "one"}}
    finally:
        reopened.close()


class _Stop(Exception):
    pass


def _captured_connect_kwargs(monkeypatch, dsn: str) -> dict:
    import oold.backend.postgres as postgres

    seen: dict = {}

    def fake_connect(conninfo, **kwargs):
        seen.update(kwargs)
        raise _Stop

    monkeypatch.setattr(postgres.psycopg, "connect", fake_connect)
    with pytest.raises(_Stop):
        PostgresDocumentStore(dsn=dsn)
    return seen


def test_a_connect_timeout_is_set_by_default(monkeypatch):
    """psycopg's own default retried for minutes per address before giving up."""
    assert _captured_connect_kwargs(monkeypatch, "postgresql://h/db")["connect_timeout"] == 10


def test_a_connect_timeout_in_the_dsn_wins(monkeypatch):
    assert "connect_timeout" not in _captured_connect_kwargs(monkeypatch, "postgresql://h/db?connect_timeout=3")


@pytest.mark.postgres
def test_a_role_with_only_dml_on_an_existing_table_can_open_the_store(postgres_store):
    """CREATE TABLE IF NOT EXISTS needs CREATE on the schema even when the table
    exists - which a least-privilege role lacks, by default since PostgreSQL 15."""
    import uuid

    from psycopg import conninfo, sql

    role = f"oold_dml_{uuid.uuid4().hex[:12]}"
    admin = postgres_store._connection()
    admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'pw'").format(sql.Identifier(role)))
    try:
        # no REVOKE needed: since PostgreSQL 15 a non-owner has no CREATE on
        # public, and the CI matrix is 16-18. Revoking here would change the
        # database of whoever points OOLD_TEST_POSTGRES_URL at a real server.
        admin.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(role)))
        admin.execute(
            sql.SQL("GRANT SELECT, INSERT, UPDATE ON {} TO {}").format(
                sql.Identifier(postgres_store.table), sql.Identifier(role)
            )
        )
        dml_dsn = conninfo.make_conninfo(postgres_store.dsn, user=role, password="pw")
        store = PostgresDocumentStore(dsn=dml_dsn, table=postgres_store.table)
        try:
            store.store_json_dicts({"ex:a": {"name": "one"}})
            assert store.resolve_iris(["ex:a"]) == {"ex:a": {"name": "one"}}
        finally:
            store.close()
    finally:
        admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
        admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


@pytest.mark.postgres
def test_the_first_call_after_a_dropped_connection_succeeds(postgres_store):
    """psycopg marks a connection broken only after a call failed on it, so
    without a retry one request fails per server restart or idle timeout."""
    import psycopg

    postgres_store.store_json_dicts({"ex:a": {"name": "one"}})
    pid = postgres_store._connection().info.backend_pid
    with psycopg.connect(postgres_store.dsn, autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(%s)", (pid,))

    assert postgres_store.resolve_iris(["ex:a"]) == {"ex:a": {"name": "one"}}


@pytest.mark.postgres
def test_resolve_answers_in_request_order(postgres_store):
    postgres_store.store_json_dicts({"ex:zz": {"n": 1}, "ex:bb": {"n": 2}, "ex:aa": {"n": 3}})

    assert list(postgres_store.resolve_iris(["ex:aa", "ex:zz", "ex:bb"])) == ["ex:aa", "ex:zz", "ex:bb"]


@pytest.mark.postgres
def test_a_batch_is_written_in_one_transaction(postgres_store):
    """A row JSONB cannot hold - here a NUL character - rolls the whole batch back."""
    import psycopg

    with pytest.raises(psycopg.Error):
        postgres_store.store_json_dicts({"ex:ok": {"name": "fine"}, "ex:bad": {"name": "a\x00b"}})

    assert postgres_store.resolve_iris(["ex:ok"]) == {}
