"""Cross-entrypoint contract checks, recovery and data privacy."""
from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest
from typer.testing import CliRunner

from dqdoctor import engine, mcp_server
from dqdoctor.cli import app
from dqdoctor.contract import ContractError, load_contract
from dqdoctor.datasources import DatasourceError, parse_spec, resolve
from dqdoctor.gate import DQDoctorOperator, QualityGateError, RunnerError, run_gate
from dqdoctor.outputs import render_html, write_json

runner = CliRunner()


@pytest.fixture()
def batches(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("orders.csv").write_text("order_id,status\n1,open\n2,closed\n")
    Path("next.csv").write_text("order_id,status\n3,open\n4,lost\n")
    result = runner.invoke(app, ["rules-init", "--db", "orders.csv", "--all-tables"])
    assert result.exit_code == 0, result.output
    return Path("contract.yml")


def test_batch_identity_across_files(batches):
    args = ["check", "--db", "next.csv", "--rules", str(batches), "--ci", "--json", "r.json"]
    assert runner.invoke(app, args).exit_code == 2
    res = runner.invoke(app, [*args, "--as-table", "orders"])
    assert res.exit_code == 1, res.output
    doc = json.loads(Path("r.json").read_bytes())
    assert doc["summary"]["rules"]["fail"] == 1
    assert doc["tables"][0]["table_name"] == "orders"
    assert doc["contract_fingerprint"] == load_contract(batches).fingerprint()
    assert "range:order_id" not in batches.read_text()
    with pytest.raises(QualityGateError, match="1 counted"):
        run_gate("next.csv", as_table="orders", rules_path=str(batches))
    Path("next.csv").write_text("order_id,status\n3,open\n4,closed\n")
    assert runner.invoke(app, [*args, "--as-table", "orders"]).exit_code == 0
    assert resolve("next.csv").as_table("orders").tables() == ["orders"]
    with pytest.raises(DatasourceError, match="single"):
        resolve(".").as_table("orders")


@pytest.mark.parametrize("filename", ["orders[1].csv", "status=paid/orders.csv"])
def test_gate_checks_rows_in_the_selected_file(tmp_path, monkeypatch, filename):
    monkeypatch.chdir(tmp_path)
    Path("rules.yml").write_text(
        """version: 1
tables:
  orders:
    rules:
      - id: order_state
        type: accepted_values
        column: status
        severity: high
        params: {values: [paid], null_policy: fail}
"""
    )
    # A glob match or a Hive partition value would both hide the two bad rows.
    Path("orders1.csv").write_text("id,status\n1,paid\n2,paid\n")
    source = Path(filename)
    source.parent.mkdir(exist_ok=True)
    source.write_text("id,status\n1,paid\n2,void\n3,\n")
    args = [
        "check", "--db", filename, "--as-table", "orders", "--rules", "rules.yml",
        "--ci", "--no-html", "--no-split", "--json", "job.json",
    ]
    result = runner.invoke(app, args)
    assert result.exit_code == 1, result.output
    report = json.loads(Path("job.json").read_bytes())
    assert report["summary"]["verdict"] == "blocked"
    rule = report["tables"][0]["rule_results"][0]
    assert rule["rule_id"] == "orders/order_state"
    assert (rule["failed_count"], rule["total_count"]) == (2, 3)


def test_semantic_contract_comparison(batches):
    original = load_contract(batches)
    newer = Path("next.yml")
    newer.write_text(batches.read_text().replace("orders.csv", "next.csv"))
    args = ["validate", "--rules", str(newer), "--against", str(batches), "--fail-on-change"]
    assert runner.invoke(app, args).exit_code == 0
    assert load_contract(newer).fingerprint() == original.fingerprint()
    newer.write_text(newer.read_text().replace("severity: high", "severity: low", 1)
                     .replace("enabled: true", "enabled: false", 1)
                     .replace("severity: medium", "severity: high"))
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert "removed" in result.output and "changed" in result.output
    assert load_contract(newer).fingerprint() != original.fingerprint()
    assert "closed" not in result.output


def test_capture_and_approval_flow(batches):
    args = ["baseline", "capture", "--rules", str(batches)]
    assert runner.invoke(app, args).exit_code == 0
    assert runner.invoke(app, args).exit_code == 2
    assert runner.invoke(app, [*args, "--force"]).exit_code == 0
    op = DQDoctorOperator(source="orders.csv", rules_path=str(batches),
                          baseline_path="baseline.json", out="job.json")
    summary = op.execute({})["summary"]
    assert summary["orders"]["score"] == 100
    assert json.loads(Path("job.json").read_bytes())["summary"]["verdict"] == "passed"
    with pytest.raises(RunnerError):
        run_gate("orders.csv", rules_path=str(batches), out_path=str(batches))
    with pytest.raises(RunnerError):
        run_gate("orders.csv", rules_path=str(batches), max_failures=-1)
    with pytest.raises(RunnerError):
        run_gate("orders.csv", table_name="orders", all_tables=True)


def test_mcp_gate_uses_config_directory(batches, monkeypatch, tmp_path):
    cfg = tmp_path / "mcp.yml"
    cfg.write_text("datasources:\n  a: orders.csv\n")
    monkeypatch.chdir(tmp_path.parent)
    outcome = mcp_server._check("a", None, None, batches.name, cfg)
    assert outcome.tables[0].score == 100
    with pytest.raises(ValueError):
        mcp_server._contract_file("../unregistered.yaml", cfg)
    with pytest.raises(ValueError):
        mcp_server._contract_file("other.txt", cfg)


def test_incomplete_file_snapshot_rejected(batches, monkeypatch):
    from dqdoctor.datasources import Connection

    ds = resolve("orders.csv")
    # Some Windows DuckDB versions hold an exclusive file handle while the
    # view exists. Simulate an update after release, before the end-state check.
    original = Connection.close

    def changed(con):
        original(con)
        with Path("orders.csv").open("a") as stream:
            stream.write("3,lost\n")

    monkeypatch.setattr(Connection, "close", changed)
    with pytest.raises(DatasourceError, match="changed"):
        engine.CheckEngine(ds).run()


def test_numeric_phone_bounds_do_not_leave_process(tmp_path):
    db = tmp_path / "contacts.csv"
    db.write_text("phone,region\n13800138001,north\n13900139002,south\n")
    result = engine.CheckEngine(resolve(str(db))).run()
    assert result.tables[0].pii_findings[0].pii_type == "phone_cn"
    output = tmp_path / "c.yml"
    assert runner.invoke(app, ["rules-init", "--db", str(db), "--all-tables",
                               "--out", str(output)]).exit_code == 0
    payload = write_json(result, tmp_path / "r.json").read_text(encoding="utf8")
    for text in [output.read_text(), payload, render_html(result)]:
        assert "13800138001" not in text and "13900139002" not in text


def test_missing_table_postgres_alias_and_empty_data(tmp_path):
    empty = tmp_path / "empty.duckdb"
    with duckdb.connect(str(empty)):
        pass
    result = runner.invoke(app, ["check", "--db", str(empty), "--all-tables", "--ci"])
    assert result.exit_code == 2 and "No tables" in result.output
    spec = parse_spec("POSTGRESQL://user@host/db?sslmode=require&schema=My%20Data&connect_timeout=4")
    assert spec.schema == "My Data"
    assert spec.url == "postgresql+psycopg://user@host/db?sslmode=require&connect_timeout=4"
    with pytest.raises(DatasourceError):
        parse_spec("mysql://user@host/db?schema=a&schema=b")


def test_nonfinite_and_text_ranges_stop_check(tmp_path):
    db = tmp_path / "bad.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE t AS SELECT 'NaN'::DOUBLE AS a, '1' AS b")
    rules = tmp_path / "r.yml"
    rules.write_text("""version: 1
tables:
  t:
    rules:
      - {type: range, column: a, params: {min: 0}}
      - {type: range, column: b, params: {min: 0}}
""")
    outcome = engine.CheckEngine(resolve(str(db))).run(contract=load_contract(rules))
    assert len(outcome.rule_errors) == 2
    assert engine.decide_exit(outcome, None) == 2


def test_bad_contract_with_boolean_rule_id_has_context(tmp_path):
    path = tmp_path / "invalid.yml"
    path.write_text("version: 1\ntables: {t: {rules: [{id: false, type: not_null, column: x}]}}")
    with pytest.raises(ContractError, match="id must be"):
        load_contract(path)
