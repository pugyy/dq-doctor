"""Use the same live SQL databases and requirements as the integration job."""
from __future__ import annotations

import os
from datetime import UTC, datetime

import pytest

from dqdoctor.contract import Contract, TableRules
from dqdoctor.datasources import resolve
from dqdoctor.engine import CheckEngine, decide_exit
from dqdoctor.models import GatePolicy, RuleSpec, RuleStatus
from dqdoctor.profiling import profile_table
from dqdoctor.sqlexec import run_operator_query


@pytest.fixture(params=["PG", "MYSQL"])
def server(request):
    key = "DQTEST_" + request.param
    url = os.getenv(key)
    if not url:
        if os.getenv("DQ_LIVE_REQUIRED") == "1":
            pytest.fail(f"Missing {key}")
        pytest.skip(f"Missing {key}")
    ds = resolve(url)
    con = ds.open(read_only=False)
    dtype = "TIMESTAMP" if ds.kind == "postgresql" else "DATETIME"
    try:
        for sql in (
            "DROP TABLE IF EXISTS dq_verify",
            "CREATE TABLE dq_verify (item_id INTEGER, category INTEGER, value_text VARCHAR(40),"
            f" refreshed_at {dtype})",
            "INSERT INTO dq_verify VALUES (1, 2, 'one', '2025-01-01 00:00:00'), "
            "(1, 2, 'two', NULL), (2, 3, 'three', NULL), (1, NULL, NULL, NULL)",
        ):
            con._raw.exec_driver_sql(sql)
        con._raw.commit()
        yield ds
    finally:
        con._raw.exec_driver_sql("DROP TABLE IF EXISTS dq_verify")
        con._raw.commit()
        con.close()


def run(server, *rules, **kwargs):
    contract = Contract(tables={"dq_verify": TableRules(rules=list(rules))})
    engine = CheckEngine(
        server, include_heuristic_fk=False, clock=lambda: datetime(2025, 1, 2, tzinfo=UTC),
        **kwargs,
    )
    return engine.run(tables=["dq_verify"], contract=contract, policy=GatePolicy())


def test_sample_on_sql_backend(server):
    con = server.open()
    try:
        profile = profile_table(con, "test", "dq_verify", sample_rows=2)
        assert profile.row_count == 4
        assert profile.sampling.sample_size == 2
        assert all(c.stats_row_count == 2 for c in profile.columns)
    finally:
        con.close()


def test_rule_parity(server):
    outcome = run(server,
        RuleSpec(id="unique", type="unique_combination",
                 params={"columns": ["item_id", "category"]}),
        RuleSpec(id="schema", type="schema", params={"columns": {"value_text": "*"}}),
        RuleSpec(id="ratio", type="null_rate", column="category", params={"max": 0.25}),
        RuleSpec(id="age", type="freshness", column="refreshed_at",
                 params={"max_age_hours": 48}),
        RuleSpec(id="set", type="accepted_values", column="category",
                 params={"values": [2, 3], "null_policy": "fail"}),
        RuleSpec(id="like", type="sql", params={
            "query": "SELECT COUNT(*) FROM dq_verify WHERE value_text LIKE 't%'",
            "expect": {"value": 2},
        }),
    )
    assert [(r.status.value, r.failed_count) for r in outcome.tables[0].rule_results] == [
        ("fail", 1), ("pass", 0), ("pass", 0), ("pass", 0), ("fail", 1), ("pass", 0),
    ]
    assert decide_exit(outcome, outcome.gate_policy) == 1


def test_invalid_statement_does_not_poison_later_checks(server):
    outcome = run(server,
        RuleSpec(id="bad_regex", type="regex", column="value_text", params={"pattern": "["}),
        RuleSpec(id="good_regex", type="regex", column="value_text", params={"pattern": "^[a-z]"}),
        RuleSpec(id="bad_sql", type="sql", params={
            "query": "SELECT no_such_column FROM dq_verify", "expect": {"value": 0},
        }),
        RuleSpec(id="good_sql", type="sql", params={"query": "SELECT 1", "expect": {"value": 1}}),
    )
    assert [r.status for r in outcome.tables[0].rule_results] == [
        RuleStatus.ERROR, RuleStatus.PASS, RuleStatus.ERROR, RuleStatus.PASS,
    ]
    assert decide_exit(outcome, outcome.gate_policy) == 2


def test_scalar_timeout_restores_session_state(server):
    con = server.open()
    try:
        is_pg = server.kind == "postgresql"
        setting = "SHOW statement_timeout" if is_pg else "SELECT @@SESSION.max_execution_time"
        before = con._raw.exec_driver_sql(setting).scalar_one()
        assert run_operator_query(con, "SELECT 4 % 3", 0.3) == 1
        after = con._raw.exec_driver_sql(setting).scalar_one()
        assert before == after
        query = "SELECT 1 FROM pg_sleep(0.5)" if is_pg else "SELECT SLEEP(0.5) + 1"
        with pytest.raises(TimeoutError, match="timeout"):
            run_operator_query(con, query, 0.04)
        assert con._raw.exec_driver_sql(setting).scalar_one() == before
        assert run_operator_query(con, "SELECT 1", 1.0) == 1
    finally:
        con.close()


def test_snapshot_remains_stable_across_aggregate_queries(server):
    reader = server.open()
    writer = server.open(read_only=False)
    try:
        statement = "SELECT COUNT(*) FROM dq_verify"
        assert reader._raw.exec_driver_sql(statement).scalar_one() == 4
        writer._raw.exec_driver_sql("INSERT INTO dq_verify (item_id) VALUES (77)")
        writer._raw.commit()
        assert reader._raw.exec_driver_sql(statement).scalar_one() == 4
    finally:
        reader.close()
        writer.close()


def test_pinned_relationship_on_sql_backend(server):
    outcome = run(server, RuleSpec(id="parent", type="foreign_key", params={
        "columns": ["category"], "to_table": "dq_verify", "to_columns": ["item_id"],
    }))
    result, = outcome.tables[0].rule_results
    assert result.status is RuleStatus.FAIL
    assert (result.failed_count, result.total_count) == (1, 3)


def test_server_timeout_with_a_coarse_client_clock(server, monkeypatch):
    """A server interruption must win even when the client clock shows no delay."""
    from types import SimpleNamespace

    from dqdoctor import sqlexec

    monkeypatch.setattr(sqlexec, "time", SimpleNamespace(perf_counter=lambda: 0.0))
    reader = server.open()
    try:
        query = "SELECT SLEEP(0.5) + 1" if server.kind == "mysql" else "SELECT 1 FROM pg_sleep(0.5)"
        with pytest.raises(TimeoutError, match="timeout"):
            run_operator_query(reader, query, 0.04)
        assert run_operator_query(reader, "SELECT 2", 1.0) == 2
    finally:
        reader.close()


def test_strict_sql_types_include_length_and_precision(server, tmp_path):
    from typer.testing import CliRunner

    from dqdoctor.cli import app
    from dqdoctor.contract import load_contract

    writer = server.open(read_only=False)
    path = tmp_path / "strict.yml"
    pg = server.kind == "postgresql"
    try:
        writer._raw.exec_driver_sql("ALTER TABLE dq_verify ADD COLUMN amount DECIMAL(18,4)")
        writer._raw.commit()
        args = ["rules-init", "--db", server.spec.original, "--table", "dq_verify",
                "--out", str(path), "--strict-schema"]
        assert CliRunner().invoke(app, args).exit_code == 0
        contract = load_contract(path)
        schema = next(r for r in contract.specs_for("dq_verify") if r.type == "schema")
        columns = schema.params["columns"]
        assert columns["value_text"].endswith("(40)")
        assert columns["amount"].endswith("(18,4)")
        assert run(server, schema).tables[0].rule_results[0].status is RuleStatus.PASS
        for name, desired in (("value_text", "VARCHAR(10)"), ("amount", "DECIMAL(18,2)")):
            change = f"ALTER COLUMN {name} TYPE" if pg else f"MODIFY COLUMN {name}"
            writer._raw.exec_driver_sql(f"ALTER TABLE dq_verify {change} {desired}")
        writer._raw.commit()
        rule, = run(server, schema).tables[0].rule_results
        assert rule.status is RuleStatus.FAIL and rule.failed_count == 2
        assert "(10)" in rule.message and "(18,2)" in rule.message
        # Existing contracts with a base type remain valid.
        columns["value_text"] = "character varying" if pg else "varchar"
        columns["amount"] = "numeric" if pg else "decimal"
        assert run(server, schema).tables[0].rule_results[0].status is RuleStatus.PASS
    finally:
        writer.close()
