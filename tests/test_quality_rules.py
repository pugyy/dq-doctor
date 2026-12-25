"""Functional checks for table, composite and ratio rules."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import duckdb
import pytest

from dqdoctor import baseline
from dqdoctor.contract import Contract, TableRules, load_contract, save_contract
from dqdoctor.datasources import resolve
from dqdoctor.engine import CheckEngine, decide_exit
from dqdoctor.models import GatePolicy, RuleSpec, RuleStatus
from dqdoctor.profiling import infer_semantic_type, is_numeric, is_temporal
from dqdoctor.suggest import suggest_for_table


@pytest.fixture()
def events(tmp_path):
    db = tmp_path / "events.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute('CREATE TABLE events ("order" INTEGER, region VARCHAR, qty INTEGER)')
        conn.execute("INSERT INTO events VALUES (1,'a',1), (1,'a',NULL), (1,'b',2),"
                     "(2,NULL,3), (2,NULL,2), (2,NULL,2)")
    return db


def check(db, *rules):
    contract = Contract(tables={"events": TableRules(rules=list(rules))})
    path = save_contract(contract, db.with_suffix(".yml"))
    return CheckEngine(resolve(str(db))).run(
        contract=load_contract(path), policy=GatePolicy(),
    )


def test_composite_key_ignores_partial_nulls_and_counts_excess_rows(events):
    outcome = check(events, RuleSpec(
        id="key", type="unique_combination", params={"columns": ["order", "region"]},
    ))
    rule = outcome.tables[0].rule_results[0]
    assert rule.status == RuleStatus.FAIL
    assert rule.total_count == 3 and rule.failed_count == 1
    assert decide_exit(outcome, GatePolicy()) == 1


def test_schema_reports_removal_type_change_and_unexpected_column(events):
    outcome = check(events, RuleSpec(id="shape", type="schema", params={
        "columns": {"order": "integer", "region": "INTEGER", "lost": "*"},
        "allow_extra": False,
    }), RuleSpec(id="required", type="schema", params={"columns": {"order": "*"}}))
    bad, good = outcome.tables[0].rule_results
    assert bad.failed_count == 3
    assert "missing lost" in bad.message
    assert "unexpected qty" in bad.message and "found VARCHAR" in bad.message
    assert good.status == RuleStatus.PASS


@pytest.mark.parametrize(("limit", "status"), [
    ("0.16666666666666666", RuleStatus.FAIL),
    ("0.16666666666666667", RuleStatus.PASS),
    (1, RuleStatus.PASS),
    (0, RuleStatus.FAIL),
])
def test_null_rate_uses_exact_counts(events, limit, status):
    outcome = check(events, RuleSpec(
        id="ratio", type="null_rate", column="qty", params={"max": limit},
    ))
    r = outcome.tables[0].rule_results[0]
    assert r.status == status and r.total_count == 6


def test_null_rate_regression_with_same_null_count_is_not_exempt(events):
    rule = RuleSpec(id="ratio", type="null_rate", column="qty", params={"max": 0.1})
    reference = check(events, rule)
    accepted = baseline.capture(reference, "now")
    with duckdb.connect(str(events)) as conn:
        conn.execute('DELETE FROM events WHERE "order" = 2')
    changed = check(events, rule)
    baseline.apply_baseline(changed, accepted)
    assert decide_exit(changed, GatePolicy(), accepted) == 1


def test_row_count_deficit_deterioration(events):
    minimum = RuleSpec(id="volume", type="row_count", params={"min": 10})
    accepted = baseline.capture(check(events, minimum), "now")
    with duckdb.connect(str(events)) as conn:
        conn.execute("DELETE FROM events")
    changed = check(events, minimum)
    baseline.apply_baseline(changed, accepted)
    assert decide_exit(changed, GatePolicy(), accepted) == 1


def test_empty_new_batch_is_caught_by_generated_contract(events):
    engine = CheckEngine(resolve(str(events)))
    reference = engine.run(explore=True).tables[0].profile
    contract = Contract(tables={"events": TableRules(rules=suggest_for_table(reference))})
    with duckdb.connect(str(events)) as conn:
        conn.execute("DELETE FROM events")
    outcome = engine.run(contract=contract)
    assert any(r.rule_type == "row_count" for r in outcome.non_exempt_failures)


def test_semantic_type_boundaries():
    for name in ("valid", "paid", "width", "middle", "holiday"):
        assert infer_semantic_type(name, "INTEGER") != "identifier"
    assert infer_semantic_type("customerId", "INTEGER") == "identifier"
    assert infer_semantic_type("user_id", "INTEGER") == "identifier"
    assert is_temporal("datetime")
    assert not is_numeric("INTERVAL")
    assert is_numeric("UBIGINT")


def test_rate_rounded_to_zero_does_not_infer_not_null(tmp_path):
    db = tmp_path / "rare.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute("CREATE TABLE events AS SELECT nullif(i,0) AS v FROM range(50000) t(i)")
    profile = CheckEngine(resolve(str(db))).run(explore=True).tables[0].profile
    assert profile.columns[0].null_count == 1
    assert not any(r.type == "not_null" for r in suggest_for_table(profile))


def test_nonfinite_reference_and_pii_categories_are_not_frozen(tmp_path):
    db = tmp_path / "pii.duckdb"
    with duckdb.connect(str(db)) as conn:
        conn.execute("CREATE TABLE events AS SELECT 'private@example.com' AS status, "
                     "'NaN'::DOUBLE AS amount")
    profile = CheckEngine(resolve(str(db))).run(explore=True).tables[0].profile
    rules = suggest_for_table(profile)
    assert not any(r.type in ("accepted_values", "range") for r in rules)

def test_sql_baseline_compares_scalar_direction_and_magnitude(events, tmp_path):
    rule = RuleSpec(id="missing", type="sql", params={
        "query": "SELECT COUNT(*) FROM events",
        "expect": {"mode": "between", "min": 2, "max": 4},
    })
    initial = check(events, rule)
    path = baseline.save_baseline(baseline.capture(initial, "now"), tmp_path / "base.json")
    base = baseline.load_baseline(path)
    for count, expected, code in [(6, "known", 0), (5, "improved", 0), (1000, "worse", 1),
                                   (1, "changed", 1), (4, "resolved", 0)]:
        with duckdb.connect(str(events)) as conn:
            conn.execute("DELETE FROM events")
            conn.execute("INSERT INTO events SELECT i, 'a', i FROM range(?) t(i)", [count])
        current = check(events, rule)
        baseline.apply_baseline(current, base)
        assert current.tables[0].rule_results[0].baseline_change == expected
        assert decide_exit(current, GatePolicy()) == code
        if expected == "worse":
            result = current.tables[0].rule_results[0]
            assert result.baseline_metric == "above"
            assert (result.baseline_value, result.current_value) == (2, 996)
    # Earlier v2 files had no scalar magnitude evidence. They stay loadable.
    old = json.loads(path.read_text())
    old["entries"][0].pop("failure_details", None)
    path.write_text(json.dumps(old))
    baseline.apply_baseline(initial, baseline.load_baseline(path))
    assert decide_exit(initial, GatePolicy()) == 1


def test_schema_baseline_only_accepts_subsets_of_known_changes(events):
    rule = RuleSpec(id="layout", type="schema", params={
        "columns": {"order": "integer"}, "allow_extra": False,
    })
    base = baseline.capture(check(events, rule), "now")
    with duckdb.connect(str(events)) as conn:
        conn.execute("ALTER TABLE events DROP COLUMN region")
    improved = check(events, rule)
    baseline.apply_baseline(improved, base)
    assert decide_exit(improved, GatePolicy()) == 0
    with duckdb.connect(str(events)) as conn:
        conn.execute("ALTER TABLE events RENAME qty TO units")
    changed = check(events, rule)
    baseline.apply_baseline(changed, base)
    assert decide_exit(changed, GatePolicy()) == 1


def test_freshness_baseline_blocks_further_delays_and_missing_evidence(events):
    with duckdb.connect(str(events)) as conn:
        conn.execute("ALTER TABLE events ADD COLUMN at_time TIMESTAMPTZ")
        conn.execute("UPDATE events SET at_time = '2025-05-01 12:00:00+00'")
    rule = RuleSpec(id="sla", type="freshness", column="at_time", params={"max_age_hours": 1})
    contract = Contract(tables={"events": TableRules(rules=[rule])})
    now = datetime(2025, 5, 2, tzinfo=UTC)
    engine = CheckEngine(resolve(str(events)), clock=lambda: now)
    base = baseline.capture(engine.run(contract=contract), "now")
    assert decide_exit(engine.run(contract=contract, baseline=base), GatePolicy()) == 0
    now += timedelta(hours=1)
    assert decide_exit(engine.run(contract=contract, baseline=base), GatePolicy()) == 1
    with duckdb.connect(str(events)) as conn:
        conn.execute("UPDATE events SET at_time = NULL")
    assert decide_exit(engine.run(contract=contract, baseline=base), GatePolicy()) == 1


def test_freshness_messages_resolve_the_threshold_boundary():
    from dqdoctor.rules import freshness_verdict

    assert freshness_verdict(24, 24)[0]
    ok, msg = freshness_verdict(24.0001, 24)
    assert not ok and "less than 1s" in msg
    ok, msg = freshness_verdict(24 + 10 / 3600, 24)
    assert not ok and "10.0s" in msg
