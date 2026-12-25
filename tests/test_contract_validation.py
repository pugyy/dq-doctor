"""Contract mistakes that must not turn into a successful empty check."""
from __future__ import annotations

import json

import pytest
import yaml
from typer.testing import CliRunner

from dqdoctor.cli import app
from dqdoctor.contract import ContractError, load_contract, save_contract


def contract_file(tmp_path, rule, suffix=".yml"):
    path = tmp_path / ("rules" + suffix)
    doc = {"version": 1, "tables": {"orders": {"rules": [rule]}}}
    path.write_text(yaml.safe_dump(doc) if suffix == ".yml" else json.dumps(doc),
                    encoding="utf8")
    return path


@pytest.mark.parametrize("text", [
    "version: 1\ntables: []",
    "version: 1\ntables: {}",
    "version: 1\ntables: {t: {rule: []}}",
    "version: 1\ntables: {t: {rules: []}, t: {rules: []}}",
    "version: 1\ntables: {t: {rules: [], rules: []}}",
    "version: true\ntables: {t: {rules: []}}",
    "version: 1\ntables: {3: {rules: []}}",
    "version: 1\ntables: {t: {rules: []}}\ntabels: {}",
])
def test_invalid_contract_structure(tmp_path, text):
    path = tmp_path / "bad.yml"
    path.write_text(text, encoding="utf8")
    with pytest.raises(ContractError):
        load_contract(path)


def test_duplicate_json_keys(tmp_path):
    path = tmp_path / "rules.json"
    path.write_text('{"version":1,"tables":{"t":{"rules":[],"rules":[]}}}')
    with pytest.raises(ContractError, match="duplicate"):
        load_contract(path)


@pytest.mark.parametrize(("kind", "params"), [
    ("range", {"min": "n/a"}), ("range", {"max": 3, "min": 4}),
    ("range", {"min": "1e99999999999999999999"}), ("range", {"min": True}),
    ("range", {"min": 1, "mx": 5}), ("range", {}),
    ("row_count", {"exact": -1}), ("row_count", {"min": 1.5}),
    ("row_count", {"exact": 4, "min": 10}),
    ("foreign_key", {"columns": [], "to_table": "x", "to_columns": []}),
    ("foreign_key", {"columns": ["a"], "to_table": "x", "to_columns": ["k", "v"]}),
    ("foreign_key", {"columns": ["a", "b"], "to_table": "x", "to_columns": ["k", "k"]}),
    ("foreign_key", {"columns": ["a"], "to_table": "", "to_columns": ["b"]}),
    ("regex", {}), ("regex", {"pattern": 12}),
    ("accepted_values", {"values": "ABC"}), ("accepted_values", {"values": [None]}),
    ("accepted_values", {"values": [[1]]}),
    ("accepted_values", {"values": ["yes"], "null_policy": "pass"}),
    ("cross_field", {"left": "a", "right": "b", "op": "bad"}),
    ("freshness", {"max_age_hours": -1}), ("freshness", {"max_age_hours": "nan"}),
    ("sql", {"query": "SELECT 1"}),
    ("sql", {"query": "SELECT 1", "expect": {"mode": "gte", "max": 1}}),
    ("sql", {"query": "SELECT 1", "expect": {"mode": "between", "min": 1}}),
    ("sql", {"query": "SELECT 1", "expect": {"mode": "eq", "value": True}}),
])
def test_invalid_params_are_configuration_errors(tmp_path, kind, params):
    path = contract_file(tmp_path, {"id": "r", "type": kind, "column": "v", "params": params})
    with pytest.raises(ContractError, match="orders"):
        load_contract(path)


def test_cross_field_and_row_count_roundtrip_and_offline_validate(tmp_path):
    path = tmp_path / "rules.YAML"
    path.write_text("""version: 1
tables:
  t:
    rules:
      - {id: bounds, type: cross_field, params: {left: x, op: "<", right: y}}
      - {type: row_count, params: {min: 1}}
      - {id: placeholder, type: range, column: x, enabled: false}
""")
    contract = load_contract(path)
    assert [r.id for r in contract.specs_for("t")] == ["t/bounds", "t/row_count:*",
                                                       "t/placeholder"]
    saved = save_contract(contract, tmp_path / "rules.JSON")
    assert json.loads(saved.read_text())["version"] == 1
    assert load_contract(saved) == contract
    result = CliRunner().invoke(app, ["validate", "--rules", str(path)])
    assert result.exit_code == 0, result.output
    assert "2 enabled" in result.output and "1 disabled" in result.output


def test_validate_does_not_print_bad_yaml_contents(tmp_path):
    path = tmp_path / "bad.yml"
    path.write_text("version: [private-test-marker\n")
    result = CliRunner().invoke(app, ["validate", "--rules", str(path)])
    assert result.exit_code == 2
    assert "private-test-marker" not in result.output
    assert "parse" in result.output.lower()


def test_bad_rule_typo(tmp_path):
    path = contract_file(tmp_path, {"type": "not_null", "column": "v", "enabld": False})
    with pytest.raises(ContractError):
        load_contract(path)

def test_migrate_legacy_switches_and_matching_ids(tmp_path):
    old = tmp_path / "legacy.yml"
    old.write_text("""table: orders
rules:
  - {rule_id: range:qty.2, rule_type: range, column: qty, params: {min: 1}}
  - {rule_id: range:qty.3, rule_type: range, column: qty, params: {max: 30}}
""")
    out = tmp_path / "migrated.yml"
    args = ["migrate", "--in", str(old), "--out", str(out)]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    migrated = load_contract(out).specs_for("orders")
    assert len({r.id for r in migrated}) == 2
    before = out.read_bytes()
    old.write_text("""table: orders
rules:
  - {rule_type: not_null, column: qty, enabled: "false"}
""")
    result = CliRunner().invoke(app, [*args, "--force"])
    assert result.exit_code == 2 and out.read_bytes() == before


def test_migrate_reversed_legacy_disabled_keys(tmp_path):
    old = tmp_path / "legacy.yml"
    old.write_text("""tables:
  orders:
    disable_rules: [positive:sql, qty:range, updated:freshness]
    severity: {qty:range: low}
    sql_rules: [{name: positive, query: SELECT 1, expect: 0}]
    freshness: {updated: {max_age_hours: 36}}
""")
    out = tmp_path / "migrated.json"
    result = CliRunner().invoke(app, ["migrate", "--in", str(old), "--out", str(out)])
    assert result.exit_code == 0, result.output
    rules = load_contract(out).specs_for("orders")
    assert {r.id for r in rules} == {"orders/range:qty", "orders/sql:positive",
                                    "orders/freshness:updated"}
    assert not any(r.enabled for r in rules)
    assert next(r for r in rules if r.type == "range").severity == "low"


def test_save_contract_does_not_replace_good_file_with_invalid_rules(tmp_path):
    path = contract_file(tmp_path, {"type": "not_null", "column": "qty"})
    before = path.read_bytes()
    contract = load_contract(path)
    contract.tables["orders"].rules *= 2
    with pytest.raises(ContractError):
        save_contract(contract, path)
    assert path.read_bytes() == before
