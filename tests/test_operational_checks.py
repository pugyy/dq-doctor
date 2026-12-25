"""End-to-end check invariants for schedulers and report consumers."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb
import pytest
from typer.testing import CliRunner

from dqdoctor import baseline
from dqdoctor.cli import app
from dqdoctor.contract import Contract, TableRules, load_contract
from dqdoctor.datasources import DatasourceError, resolve
from dqdoctor.engine import CheckEngine, decide_exit
from dqdoctor.models import GatePolicy, RuleSpec, RuleStatus
from dqdoctor.outputs import run_summary, write_json, write_junit
from dqdoctor.storage import atomic_write, read_text

runner = CliRunner()


@pytest.fixture()
def shop(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "shop.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE orders AS SELECT * FROM (VALUES "
                    "(1, 1, 'a'), (2, 7, NULL)) t(order_id, user_id, status)")
        con.execute("CREATE TABLE users AS SELECT 1 AS user_id")
        con.execute("CREATE TABLE notes AS SELECT 1 AS n")
    return db


def test_reports_reflect_fk_only_gate_and_baseline(shop):
    args = ["check", "--db", str(shop), "--all-tables", "--json", "r.json",
            "--junit", "j.xml", "--ci"]
    result = runner.invoke(app, args)
    assert result.exit_code == 1, result.output
    doc = json.loads(Path("r.json").read_bytes())
    assert doc["summary"]["exit_code"] == 1
    assert doc["summary"]["orphan_relationships"] == 1
    assert len(doc["tables"]) == 3
    assert Path("report.html").is_file() and Path("r_orders.json").is_file()
    root = ET.parse("j.xml").getroot()
    assert root.get("failures") == "1"
    assert len(root.findall(".//failure")) == 1
    assert root.find(".//failure").get("type") == "quality.foreign_key"
    assert runner.invoke(app, ["baseline", "capture", "--db", str(shop)]).exit_code == 0
    result = runner.invoke(app, args + ["--baseline", "baseline.json"])
    assert result.exit_code == 0, result.output
    root = ET.parse("j.xml").getroot()
    assert root.get("failures") == "0"
    assert int(root.get("skipped")) == len(root.findall(".//skipped"))
    doc = json.loads(Path("r.json").read_bytes())
    assert doc["summary"]["exempted"] == 1 and doc["fk_issues"][0]["exempted"]
    assert doc["summary"]["baseline_changes"] == {"known": 1}


def test_selected_table_and_declared_only_limit_fk_scope(shop):
    engine = CheckEngine(resolve(str(shop)))
    assert not engine.run(tables=["notes"]).fk_issues
    assert not engine.run(tables=["users"]).fk_issues
    result = runner.invoke(app, ["check", "--db", str(shop), "--table", "orders",
                                "--ci", "--no-heuristic-fk", "--no-html"])
    assert result.exit_code == 0, result.output
    assert not Path("report.html").exists()


def test_same_column_on_unrelated_tables_is_not_a_foreign_key(shop):
    with duckdb.connect(str(shop)) as con:
        con.execute("CREATE TABLE logs AS SELECT 9 AS campaign_id")
        con.execute("CREATE TABLE views_ AS SELECT 19 AS campaign_id")
    outcome = CheckEngine(resolve(str(shop))).run(tables=["logs", "views_"])
    assert not outcome.fk_issues


def test_disabled_only_or_wrong_table_never_yields_green(shop):
    Path("rules.yml").write_text(
        "version: 1\ntables:\n  users:\n    rules:\n"
        "      - {type: not_null, column: user_id, enabled: false}\n"
        "  notes:\n    rules:\n      - {type: not_null, column: n}\n"
    )
    for table in ("users", "orders"):
        result = runner.invoke(app, ["check", "--db", str(shop), "--table", table,
                                     "--rules", "rules.yml", "--ci"])
        assert result.exit_code == 2
        assert "No enabled" in result.output


def test_invalid_input_does_not_destroy_contract_or_data(shop):
    saved = shop.read_bytes()
    Path("rules.yml").write_text("keep")
    for args in (
        ["rules-init", "--table", "missing", "--out", "rules.yml", "--force"],
        ["rules-init", "--all-tables", "--out", str(shop), "--force"],
        ["profile", "--table", "orders", "--out", str(shop)],
        ["check", "--table", "orders", "--out", str(shop)],
        ["check", "--table", "orders", "--out", "rules.yml", "--json", "rules.yml"],
        ["check", "--all-tables", "--json", "data.json", "--junit", "data_orders.json"],
        ["check", "--table", "notes", "--all-tables"],
        ["check", "--table", "notes", "--max-failures", "-1", "--ci"],
        ["check", "--table", "notes", "--sample-rows", "0"],
        ["check", "--table", "notes", "--sql-timeout", "nan"],
    ):
        result = runner.invoke(app, [*args, "--db", str(shop)])
        assert result.exit_code == 2, (args, result.output)
    assert Path("rules.yml").read_text() == "keep"
    assert shop.read_bytes() == saved
    assert not Path("data.json").exists()


def test_contract_only_default_scope_and_strict_schema(shop):
    created = runner.invoke(app, ["rules-init", "--db", str(shop), "--table", "notes",
                                  "--strict-schema", "--out", "rules.yml"])
    assert created.exit_code == 0, created.output
    with duckdb.connect(str(shop)) as con:
        con.execute("ALTER TABLE notes ADD COLUMN source VARCHAR")
    result = runner.invoke(app, ["check", "--rules", "rules.yml", "--ci", "--json", "r.json"])
    assert result.exit_code == 1, result.output
    doc = json.loads(Path("r.json").read_bytes())
    assert [t["table_name"] for t in doc["tables"]] == ["notes"]
    assert doc["summary"]["participating_failures"] == 1
    assert "unexpected source" in result.output


def test_relative_registry_and_env_alias(shop, monkeypatch):
    config = Path("cfg/test.yml")
    config.parent.mkdir()
    config.write_text("datasources:\n  local: ../shop.duckdb\n  sql: env:DQ_TEST_DSN\n"
                      "default: local\n")
    result = runner.invoke(app, ["rules-init", "--config", str(config), "--table", "notes"])
    assert result.exit_code == 0, result.output
    assert load_contract(Path("contract.yml")).datasource == "local"
    result = runner.invoke(app, ["check", "--config", str(config), "--rules", "contract.yml",
                                "--ci", "--no-html"])
    assert result.exit_code == 0, result.output
    monkeypatch.delenv("DQ_TEST_DSN", raising=False)
    with pytest.raises(DatasourceError, match="DQ_TEST_DSN"):
        resolve("sql", config)
    monkeypatch.setenv("DQ_TEST_DSN", "postgresql://u:marker@db/test")
    ds = resolve("sql", config)
    assert "marker" not in repr(ds.spec)
    assert ds.safe_persistent_ref() == "sql"


def test_combined_json_with_temporal_and_decimal_redaction(shop):
    from dqdoctor.drift import save_profile

    with duckdb.connect(str(shop)) as con:
        con.execute("CREATE TABLE audit AS SELECT 'secret text' AS name, "
                    "12.30::DECIMAL(8,2) AS amount, DATE '2020-02-03' AS created")
    outcome = CheckEngine(resolve(str(shop))).run(tables=["audit"])
    profile = outcome.tables[0].profile
    report = write_json(outcome, Path("nested/report.json"))
    snapshot = save_profile(profile, Path("nested/drift.json"))
    for file in [report, snapshot]:
        text = file.read_text(encoding="utf8")
        assert "secret text" not in text
        assert "12.30" in text and "2020-02-03" in text and "<str:" in text


def test_junit_policy_threshold_and_control_chars(shop):
    spec = RuleSpec(id="custom\x01name", type="range", column="n", params={"min": 9})
    outcome = CheckEngine(resolve(str(shop))).run(
        tables=["notes"], contract=Contract(tables={"notes": TableRules(rules=[spec])}),
        policy=GatePolicy(max_failures=1),
    )
    xml = ET.parse(write_junit(outcome, Path("report.xml"))).getroot()
    assert xml.get("failures") == "0" and xml.get("skipped") == "1"
    assert run_summary(outcome)["exit_code"] == 0
    assert outcome.tables[0].rule_results[0].status == RuleStatus.FAIL


def test_baseline_reapplication_and_recovery(shop):
    spec = RuleSpec(id="required", type="not_null", column="status")
    engine = CheckEngine(resolve(str(shop)))
    contract = Contract(tables={"orders": TableRules(rules=[spec])})
    outcome = engine.run(tables=["orders"], contract=contract)
    known = baseline.capture(outcome, "then")
    baseline.apply_baseline(outcome, known)
    assert decide_exit(outcome, GatePolicy()) == 0
    baseline.apply_baseline(outcome, baseline.Baseline())
    assert decide_exit(outcome, GatePolicy()) == 1
    with duckdb.connect(str(shop)) as con:
        con.execute("UPDATE orders SET status = 'ok', user_id = 1")
    fixed = engine.run(tables=["orders"], contract=contract, baseline=known)
    assert run_summary(fixed)["baseline_changes"] == {"resolved": 2}


def test_atomic_write_concurrent(tmp_path):
    dest = tmp_path / "test.json"
    versions = [json.dumps({"value": str(i) * 5000}) for i in range(16)]

    def writer(version):
        atomic_write(dest, version)
        assert read_text(dest) in versions

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(writer, versions))
    assert list(tmp_path.iterdir()) == [dest]


def test_demo_failure_preserves_destination(tmp_path, monkeypatch):
    from dqdoctor import demo

    src = tmp_path / "bad.sql"
    src.write_text("invalid SQL")
    dest = tmp_path / "existing.duckdb"
    dest.write_bytes(b"original")
    monkeypatch.setattr(demo, "SEED_SQL_PATH", src)
    with pytest.raises(duckdb.Error):
        demo.create_demo_db(dest)
    assert dest.read_bytes() == b"original"


def test_pinned_relationship_survives_parent_emptiness_and_disappearance(shop):
    args = ["rules-init", "--db", str(shop), "--table", "orders", "--pin-fks"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    rules = load_contract(Path("contract.yml")).specs_for("orders")
    fk, = [r for r in rules if r.type == "foreign_key"]
    assert fk.params == {"columns": ["user_id"], "to_table": "users", "to_columns": ["user_id"]}
    args = ["check", "--rules", "contract.yml", "--ci", "--no-html", "--json", "report.json"]
    assert runner.invoke(app, args).exit_code == 1
    doc = json.loads(Path("report.json").read_bytes())
    assert not doc["fk_issues"] and doc["summary"]["rules"]["fail"] == 1
    assert runner.invoke(app, ["baseline", "capture", "--rules", "contract.yml"]).exit_code == 0
    args.extend(["--baseline", "baseline.json", "--no-heuristic-fk"])
    assert runner.invoke(app, args).exit_code == 0
    with duckdb.connect(str(shop)) as db:
        db.execute("DELETE FROM users")
    assert runner.invoke(app, args).exit_code == 1
    doc = json.loads(Path("report.json").read_bytes())
    assert doc["summary"]["baseline_changes"] == {"worse": 1}
    with duckdb.connect(str(shop)) as db:
        db.execute("DROP TABLE users")
    assert runner.invoke(app, args).exit_code == 2
    doc = json.loads(Path("report.json").read_bytes())
    assert doc["summary"]["errors"] == 1 and doc["summary"]["exempted"] == 0


def test_composite_relationship_respects_order_and_ignores_null_parts(shop):
    with duckdb.connect(str(shop)) as db:
        db.execute("CREATE TABLE child AS SELECT * FROM (VALUES "
                   "(1,'x'),(NULL,'x'),(2,'x'),(2,NULL)) t(n,region)")
        db.execute("CREATE TABLE parent AS SELECT 'x' AS zone, 1 AS code")
    rule = RuleSpec(id="parent", type="foreign_key", severity="high", params={
        "columns": ["n", "region"], "to_table": "parent", "to_columns": ["code", "zone"],
    })
    contract = Contract(tables={"child": TableRules(rules=[rule])})
    engine = CheckEngine(resolve(str(shop)))
    outcome = engine.run(tables=["child"], contract=contract)
    result, = outcome.tables[0].rule_results
    assert result.status is RuleStatus.FAIL
    assert (result.failed_count, result.total_count) == (1, 2)
    rule.params["to_columns"] = ["missing", "zone"]
    result, = engine.run(tables=["child"], contract=contract).tables[0].rule_results
    assert result.status is RuleStatus.ERROR and "missing" in result.message


def test_enum_type_metadata_does_not_publish_values(shop):
    from dqdoctor.llm.client import _build_prompt

    with duckdb.connect(str(shop)) as db:
        db.execute("CREATE TYPE users_enum AS ENUM ('hidden@example.net', 'hidden2@example.net')")
        db.execute("CREATE TABLE messages AS SELECT 'hidden@example.net'::users_enum AS sender")
    ds = resolve(str(shop))
    outcome = CheckEngine(ds).run(tables=["messages"])
    profile = outcome.tables[0].profile
    assert profile.columns[0].dtype == "ENUM"
    assert "hidden" not in _build_prompt(profile.columns)
    assert "hidden" not in write_json(outcome, Path("r.json")).read_text()
    result = runner.invoke(app, ["rules-init", "--db", str(shop), "--table", "messages",
                                 "--strict-schema"])
    assert result.exit_code == 0
    assert "hidden" not in Path("contract.yml").read_text()
