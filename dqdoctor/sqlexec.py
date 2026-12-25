"""Execution primitive for operator-authored SQL rules.

One job: run a statement the *operator* wrote in their own contract, with
a read-only session, a timeout and a one-value contract. Callers validate
the statement first via ``dqdoctor.sqlpolicy.read_only_problem``.

The statement is the product's input (like a dbt test body): dq-doctor
never assembles it and never interpolates a value into it. Guardrails:
read-only sessions, single-statement SELECT/WITH, statement timeout, and
an exactly-one-row/one-column result contract.
"""
from __future__ import annotations

import threading
import time
from typing import Any


def _mysql_timeouts(con):
    """MySQL can return a scalar on interruption. Inspect this session only."""
    con.query_count += 1
    row = con._raw.exec_driver_sql(
        "SHOW SESSION STATUS WHERE Variable_name = 'Max_execution_time_exceeded'"
    ).one()
    return int(row[1])


def run_operator_query(con, statement: str, timeout: float) -> Any:
    """Run one validated operator statement; return its single scalar."""
    if con.backend == "duckdb":
        return _duckdb_scalar(con, statement, timeout)
    # Limit parameter interpretation to our own SQL. Operator statements can
    # legitimately contain percent signs in LIKE patterns and modulo expressions.
    from sqlalchemy.exc import DBAPIError

    raw = con._raw
    pg = con.backend == "postgresql"
    prior = raw.exec_driver_sql(
        "SHOW statement_timeout" if pg else "SELECT @@SESSION.max_execution_time"
    ).scalar_one()
    try:
        with raw.begin_nested():
            timeouts = None if pg else _mysql_timeouts(con)
            con.set_statement_timeout(timeout)
            con.query_count += 1
            started = time.perf_counter()
            with raw.exec_driver_sql(
                statement, execution_options={"no_parameters": True, "stream_results": True},
            ) as result:
                rows = result.fetchmany(2)
            # Some interrupted MySQL expressions yield a numeric sentinel
            # instead of an exception. Never treat a late value as a verdict.
            elapsed = time.perf_counter() - started
            if elapsed >= timeout or (not pg and _mysql_timeouts(con) > timeouts):
                raise TimeoutError(f"query exceeded {timeout:g}s timeout")
            return _one_scalar(rows)
    except DBAPIError as exc:
        code = getattr(exc.orig, "sqlstate", None)
        if code == "57014" or exc.orig.args[:1] == (3024,):
            raise TimeoutError(f"query exceeded {timeout:g}s timeout") from exc
        raise
    finally:
        if pg:
            raw.exec_driver_sql("SELECT set_config('statement_timeout', %s, true)", (prior,))
        else:
            raw.exec_driver_sql("SET SESSION max_execution_time = %s", (prior,))


def _duckdb_scalar(con, statement: str, timeout: float) -> Any:
    """DuckDB has no statement timeout; run off-thread and interrupt."""
    outcome: dict[str, Any] = {}
    done = threading.Event()
    cursor = con._raw.cursor()

    def _worker() -> None:
        try:
            outcome["rows"] = cursor.sql(statement).limit(2).fetchall()
        except Exception as exc:  # noqa: BLE001 - transported to caller
            outcome["error"] = exc
        finally:
            cursor.close()
            done.set()

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()
    if not done.wait(timeout):
        if not done.is_set():
            cursor.interrupt()
            done.wait(1.0)
        raise TimeoutError(f"query exceeded {timeout:g}s timeout")
    if "error" in outcome:
        raise outcome["error"]
    return _one_scalar(outcome["rows"])


def _one_scalar(rows) -> Any:
    if not rows:
        raise ValueError("query returned no rows; a scalar result is required")
    if len(rows) != 1:
        raise ValueError("query returned multiple rows; a single scalar is required")
    row = rows[0]
    if len(row) != 1:
        raise ValueError(
            f"query returned {len(row)} columns; exactly one scalar column is required"
        )
    return row[0]
