"""Export and optional interfaces must preserve data-quality semantics."""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest
import yaml

from dqdoctor.contract import Contract, TableRules
from dqdoctor.datasources import resolve
from dqdoctor.engine import CheckEngine
from dqdoctor.exporters import dbt, deequ, gx, markdown, soda
from dqdoctor.llm import client
from dqdoctor.models import ColumnProfile, RuleSpec
from dqdoctor.outputs import write_json


@pytest.fixture()
def contract():
    return Contract(
        datasource="postgresql://user:hidden@host/db?password=hidden",
        tables={
            "orders": TableRules(rules=[
                RuleSpec(id="volume", type="row_count", params={"exact": 8}),
                RuleSpec(id="code", type="accepted_values", column="status",
                         params={"values": ["a|b", None, "open"], "null_policy": "fail"}),
                RuleSpec(id="text", type="regex", column="status", params={"pattern": "a|b"}),
            ]),
            "empty": TableRules(rules=[
                RuleSpec(id="never", type="unique", column="id", enabled=False),
            ]),
        },
    )


def test_export_preserves_exact_count_and_explicit_null_policy(contract):
    soda_text = soda.export_soda(contract)
    checks = yaml.safe_load(soda_text)["checks for orders"]
    assert "row_count = 8" in checks and "missing_count(status) = 0" in checks
    assert "Unmapped: 'text'" in soda_text
    assert "checks for empty" not in soda_text
    values = checks[1]["invalid_count(status) = 0"]["valid values"]
    assert values == ["a|b", "open"]
    dbt_tests = yaml.safe_load(dbt.export_dbt(contract))["models"][1]["columns"][0]["data_tests"]
    assert "not_null" in dbt_tests
    gx_rules = json.loads(gx.export_gx(contract))["suites"][1]["expectations"]
    assert any(r["type"] == "expect_column_values_to_not_be_null" for r in gx_rules)
    assert next(r["kwargs"]["value_set"] for r in gx_rules if "value_set" in r["kwargs"]) == values
    deequ_checks = json.loads(deequ.export_deequ(contract))["datasets"][1]["checks"]
    assert deequ_checks[0]["kwargs"] == {"min_size": 8, "max_size": 8}
    assert any(r["constraint"] == "HasCompleteness" for r in deequ_checks)


def test_markdown_masks_dsn_and_escapes_pipes(contract):
    text = markdown.export_markdown(contract)
    assert "hidden" not in text
    assert "a&#124;b" in text


def test_dashboard_renders_existing_report_and_handles_bad_refresh(tmp_path, clean_db):
    pytest.importorskip("flask")
    from dqdoctor.dashboard import create_app

    outcome = CheckEngine(resolve(str(clean_db))).run(tables=["users"])
    outcome.tables[0].rule_results[0].message = "<b>unsafe</b>"
    report = write_json(outcome, tmp_path / "report.json")
    browser = create_app(report).test_client()
    response = browser.get("/")
    assert response.status_code == 200 and b"&lt;b&gt;unsafe&lt;/b&gt;" in response.data
    assert b"<b>unsafe</b>" not in response.data
    assert response.headers["Cache-Control"] == "no-store"
    assert browser.get("/report.json").get_json()["summary"]["verdict"] == "explored"
    assert browser.post("/").status_code == 405
    report.write_text('{"junk":1}', encoding="utf8")
    for url in ("/", "/report.json"):
        assert browser.get(url).status_code == 503
    with pytest.raises(ValueError, match="report"):
        create_app(report)


@pytest.mark.parametrize("payload", ["null", "broken", '{"rules":["bad"]}', '{}'])
def test_model_protocol_errors_are_visible(payload):
    with pytest.raises(ValueError):
        client._parse_response(payload)


def test_llm_only_sees_metadata_and_returns_disabled_suggestions(monkeypatch):
    calls = []
    columns = [ColumnProfile(
        name="kind", dtype="VARCHAR", null_rate=0, null_count=0, distinct_count=1,
        distinct_rate=1, min_value="private", sample_values=["private"],
        distinct_values=["private"], max_value="private",
    )]
    response = {"rules": [{"type": "row_count", "params": {"min": 1}, "enabled": True}]}

    def create(**kwargs):
        calls.append(kwargs)
        msg = SimpleNamespace(content=json.dumps(response))
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=lambda **kw: fake))
    assert not client.suggest_rules_llm(columns)
    suggestions = client.suggest_rules_llm(columns, api_key="unused")
    assert "private" not in str(calls)
    assert not suggestions[0].enabled and suggestions[0].column == "*"
    assert suggestions[0].source == "llm"
    response["rules"][0]["params"] = {"min": -1}
    with pytest.raises(ValueError, match="Invalid model suggestion"):
        client.suggest_rules_llm(columns, api_key="unused")


def test_dbt_exports_simple_relationship_and_lists_composite_mapping(contract):
    from dqdoctor.models import RuleSpec

    table = contract.tables["orders"]
    for source, target in [(["uid"], ["id"]), (["shop", "uid"], ["store", "id"])]:
        table.rules.append(RuleSpec(
            id="ref_" + str(len(source)), type="foreign_key",
            params={"columns": source, "to_table": "users", "to_columns": target},
        ))
    text = dbt.export_dbt(contract)
    assert "ref_2" in text and "composite" in text
    model = next(m for m in yaml.safe_load(text)["models"] if m["name"] == "orders")
    column = next(c for c in model["columns"] if c["name"] == "uid")
    assert column["data_tests"] == [
        {"relationships": {"arguments": {"to": "ref('users')", "field": "id"}}}
    ]
