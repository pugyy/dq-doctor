"""Portable reports. Serialize profile statistics only after redaction."""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections import Counter
from functools import lru_cache
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from dqdoctor.datasources import redact_url
from dqdoctor.engine import decide_exit, participating_failures
from dqdoctor.models import CheckOutcome, RuleStatus, TableProfile
from dqdoctor.redact import redact_scalar, redact_value
from dqdoctor.storage import atomic_write

_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
_INVALID_XML = re.compile(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _safe_bound(col, value):
    if col.pii_type and value is not None:
        return redact_value(value)
    return redact_scalar(value)


def _safe_profile(profile: TableProfile) -> TableProfile:
    # Redact before JSON serialization. Otherwise a Decimal or timestamp will
    # already look like text and arbitrary byte strings may break serialization.
    columns = [
        col.model_copy(update={
            "min_value": _safe_bound(col, col.min_value),
            "max_value": _safe_bound(col, col.max_value),
        }) for col in profile.columns
    ]
    return profile.model_copy(update={
        "columns": columns, "datasource": redact_url(profile.datasource),
    })


def json_safe_profile(profile: TableProfile) -> str:
    return _safe_profile(profile).model_dump_json(indent=2)


def run_summary(outcome: CheckOutcome) -> dict:
    """Run-wide verdict and supporting counts shared by UI, JSON and JUnit."""
    policy = outcome.gate_policy
    code = decide_exit(outcome, policy)
    rules = [r for table in outcome.tables for r in table.rule_results]
    fks = outcome.fk_issues
    counts = Counter(r.status for r in rules)
    changes = Counter(r.baseline_change for r in [*rules, *fks] if r.baseline_change)
    counted = len(participating_failures(outcome, policy))
    orphans = sum(bool(fk.orphan_rows and not fk.error and not fk.exempted) for fk in fks)
    if code == 2:
        verdict = "error"
    elif code == 1:
        verdict = "blocked"
    elif outcome.mode == "explore":
        verdict = "explored"
    elif not any(r.executed for r in rules):
        verdict = "unchecked"
    elif policy:
        verdict = "passed"
    else:
        verdict = "findings" if counted or orphans else "checked"
    return {
        "verdict": verdict, "exit_code": code, "tables": len(outcome.tables),
        "rows": sum(t.profile.row_count for t in outcome.tables),
        "rules": {status.value: counts[status] for status in RuleStatus},
        "executed": counts[RuleStatus.PASS] + counts[RuleStatus.FAIL],
        "errors": counts[RuleStatus.ERROR] + sum(bool(fk.error) for fk in fks),
        "participating_failures": counted, "orphan_relationships": orphans,
        "exempted": sum(r.exempted for r in [*rules, *fks]),
        "baseline_changes": dict(changes),
    }


def _redacted_payload(outcome: CheckOutcome) -> dict:
    safe = outcome.model_copy(update={
        "datasource": redact_url(outcome.datasource),
        "tables": [t.model_copy(update={"profile": _safe_profile(t.profile)})
                   for t in outcome.tables],
    })
    data = json.loads(safe.model_dump_json())
    data["summary"] = run_summary(outcome)
    return data


def write_json(outcome: CheckOutcome, path: Path) -> Path:
    return atomic_write(path, json.dumps(
        _redacted_payload(outcome), indent=2, ensure_ascii=False, allow_nan=False,
    ))


def _case(suite, name, status, message, kind, tolerated=False):
    case = ET.SubElement(suite, "testcase", {"classname": suite.get("name"), "name": name})
    if status is RuleStatus.ERROR:
        ET.SubElement(case, "error", {"type": "execution", "message": message}).text = message
    elif status is RuleStatus.FAIL and not tolerated:
        attrs = {"type": f"quality.{kind}", "message": message}
        ET.SubElement(case, "failure", attrs).text = message
    elif status is not RuleStatus.PASS:
        prefix = "suggestion: " if status is RuleStatus.SUGGESTION else ""
        ET.SubElement(case, "skipped", {"message": prefix + message})


def write_junit(outcome: CheckOutcome, path: Path) -> Path:
    """One case per rule and one per relationship, including execution errors."""
    root = ET.Element("testsuites", {"name": "dq-doctor"})
    policy = outcome.gate_policy
    counted = participating_failures(outcome, policy)
    gating = {id(r) for r in counted} if not policy or len(counted) > policy.max_failures else set()
    for table in outcome.tables:
        suite = ET.SubElement(root, "testsuite", {"name": f"dq-doctor.{table.table_name}"})
        for r in table.rule_results:
            tolerated = r.status is RuleStatus.FAIL and id(r) not in gating
            prefix = "baseline-exempted: " if r.exempted else "within policy: " if tolerated else ""
            _case(suite, r.rule_id, r.status, prefix + r.message, r.rule_type, tolerated)
    if outcome.fk_issues:
        suite = ET.SubElement(root, "testsuite", {"name": "dq-doctor.foreign-keys"})
        for fk in outcome.fk_issues:
            name = f"{fk.from_table}.{fk.from_column} -> {fk.to_table}.{fk.to_column}"
            status = RuleStatus.ERROR if fk.error else (
                RuleStatus.FAIL if fk.orphan_rows else RuleStatus.PASS
            )
            msg = fk.error or f"{fk.orphan_rows}/{fk.total_rows} orphan rows"
            if fk.exempted:
                msg = "baseline-exempted: " + msg
            _case(suite, name, status, msg, "foreign_key", fk.exempted)
    for suite in [root, *root]:
        for attr, elem in (("tests", "testcase"), ("failures", "failure"),
                           ("errors", "error"), ("skipped", "skipped")):
            suite.set(attr, str(len(suite.findall(f".//{elem}"))))
    ET.indent(root, space="  ")
    xml = ET.tostring(root, encoding="unicode", xml_declaration=True)
    return atomic_write(path, _INVALID_XML.sub("\ufffd", xml))


@lru_cache(maxsize=1)
def _template():
    env = Environment(loader=FileSystemLoader(str(_TEMPLATE_DIR)), autoescape=True)
    return env.get_template("report.html")


def render_html(outcome: CheckOutcome, *, redacted: bool = False) -> str:
    return _template().render(
        outcome=outcome, summary=run_summary(outcome), datasource=redact_url(outcome.datasource),
        sort_rules=lambda rules: sorted(rules, key=lambda r: (
            r.status is not RuleStatus.ERROR, r.status is not RuleStatus.FAIL, r.exempted,
        )),
        redact=(lambda col, value: value) if redacted else _safe_bound,
    )


def write_html(outcome: CheckOutcome, path: Path) -> Path:
    return atomic_write(path, render_html(outcome))
