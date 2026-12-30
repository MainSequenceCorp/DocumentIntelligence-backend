"""Run requests compiled by the installed MetaTables SDK against local SQLite."""

from functools import partial

from src.document_intelligence import store


def bind_sqlite(monkeypatch, engine, source):
    for function in ("compile_sqlalchemy_statement", "compile_sqlalchemy_statements"):
        monkeypatch.setattr(
            store,
            function,
            partial(getattr(store, function), dialect="sqlite", data_source_uid=source),
        )

    def execute(connection, statement):
        return connection.exec_driver_sql(statement.sql, tuple(statement.parameters))

    def select(request):
        with engine.connect() as conn:
            return {"rows": [dict(r) for r in execute(conn, request.statement).mappings()]}

    def transaction(request):
        with engine.begin() as conn:
            assert request.statements[0].expect_rows == 1
            for stmt in request.statements:
                result = execute(conn, stmt)
                if stmt.expect_rows is not None and result.rowcount != stmt.expect_rows:
                    raise store.Conflict()

    monkeypatch.setattr(store.MetaTable, "execute_operation", select)
    monkeypatch.setattr(store.MetaTable, "execute_transaction", transaction)
