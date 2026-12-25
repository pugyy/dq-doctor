"""Known-failure baselines for onboarding legacy systems.

A baseline records the failures that were accepted at capture time. At
check time, a failing rule is exempted only when the *same* rule on the
*same* table fails with **no worse** counts - a new failure on the same
rule, or a deteriorating count, still trips the gate. Execution errors
are never exempted.
"""
from __future__ import annotations

import json
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, Field

from dqdoctor.models import CheckOutcome, FKIssue, RuleSpec, RuleStatus
from dqdoctor.storage import atomic_write, read_document

Magnitude = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]


class BaselineEntry(BaseModel):
    table: str
    rule_id: str
    rule_type: str
    column: str
    failed_count: int = Field(ge=0, strict=True)
    total_count: int | None = Field(default=None, ge=0, strict=True)
    definition_hash: str
    failure_details: dict[str, Magnitude] = Field(default_factory=dict)


class FKBaselineEntry(BaseModel):
    key: tuple[str, str, str, str]
    orphan_rows: int = Field(ge=0, strict=True)


class Baseline(BaseModel):
    version: int = Field(default=2, strict=True)
    captured_at: str = ""
    entries: list[BaselineEntry] = Field(default_factory=list)
    fk_entries: list[FKBaselineEntry] = Field(default_factory=list)


def definition_hash(spec: RuleSpec) -> str:
    definition = spec.model_dump(mode="json", include={"type", "column", "params", "severity"})
    return sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()


def capture(outcome: CheckOutcome, captured_at: str) -> Baseline:
    """Record current failures (and failing FK pairs) as the new baseline."""
    entries = []
    for table in outcome.tables:
        for r in table.rule_results:
            if r.status is RuleStatus.FAIL and r.definition_hash:
                entries.append(
                    BaselineEntry(
                        table=table.table_name,
                        rule_id=r.rule_id,
                        rule_type=r.rule_type,
                        column=r.column,
                        failed_count=max(r.failed_count, 1),
                        total_count=r.total_count,
                        definition_hash=r.definition_hash,
                        failure_details=r.failure_details,
                    )
                )
    fk_entries = [
        FKBaselineEntry(key=_fk_key(fk), orphan_rows=fk.orphan_rows)
        for fk in outcome.fk_issues
        if fk.orphan_rows > 0 and not fk.error
    ]
    return Baseline(captured_at=captured_at, entries=entries, fk_entries=fk_entries)


def save_baseline(baseline: Baseline, path: Path) -> Path:
    return atomic_write(path, baseline.model_dump_json(indent=2))


def load_baseline(path: Path) -> Baseline:
    if not path.exists():
        raise FileNotFoundError(f"Baseline file not found: {path}")
    data = read_document(path)
    if isinstance(data, dict) and data.get("version") != 2:
        raise ValueError("Unsupported baseline version. Re-create it with baseline capture.")
    try:
        result = Baseline.model_validate(data)
    except ValueError:
        raise ValueError("Invalid baseline entries, capture a new baseline.") from None
    if len({(e.table, e.rule_id) for e in result.entries}) != len(result.entries):
        raise ValueError("Duplicate rule in baseline.")
    if len({e.key for e in result.fk_entries}) != len(result.fk_entries):
        raise ValueError("Duplicate relationship in baseline.")
    return result


def apply_baseline(outcome: CheckOutcome, baseline: Baseline) -> None:
    """Mark matching failures as exempted, in place.

    Check rule identity and counts first. SQL and freshness also require
    comparable magnitudes, and schema failures must be a subset of known ones.
    Errors never match.
    """
    index: dict[tuple[str, str], BaselineEntry] = {}
    for entry in baseline.entries:
        index[(entry.table, entry.rule_id)] = entry

    fk_index = {entry.key: entry.orphan_rows for entry in baseline.fk_entries}
    for fk in outcome.fk_issues:
        previous = fk_index.get(_fk_key(fk))
        fk.baseline_orphan_rows = previous
        fk.baseline_change = None
        if not fk.error:
            fk.baseline_change = _change(previous, fk.orphan_rows)
        fk.exempted = bool(
            not fk.error and fk.baseline_orphan_rows is not None
            and 0 < fk.orphan_rows <= fk.baseline_orphan_rows
        )
    for table in outcome.tables:
        for r in table.rule_results:
            r.exempted = False
            r.exempt_reason = ""
            r.baseline_failed_count = r.baseline_total_count = None
            r.baseline_metric = r.baseline_value = r.current_value = None
            r.baseline_change = None
            if not r.executed:
                continue
            entry = index.get((table.table_name, r.rule_id))
            if entry is None:
                if r.status is RuleStatus.FAIL:
                    r.baseline_change = "new"
                continue
            if not r.definition_hash or entry.definition_hash != r.definition_hash:
                r.baseline_change = "changed"
                continue
            r.baseline_failed_count = entry.failed_count
            r.baseline_total_count = entry.total_count
            r.baseline_change = _change(entry.failed_count, r.failed_count)
            if r.status is RuleStatus.PASS:
                continue
            if r.rule_type in {"sql", "freshness", "schema"}:
                details, previous = r.failure_details, entry.failure_details
                if not details or not details.keys() <= previous.keys():
                    r.baseline_change = "changed"
                    continue
                if r.rule_type in {"sql", "freshness"} and "missing" not in details:
                    key = next(iter(details))
                    r.baseline_metric = f"{key}_hours" if r.rule_type == "freshness" else key
                    r.baseline_value = previous[key]
                    r.current_value = details[key]
                if any(value > previous[key] for key, value in details.items()):
                    r.baseline_change = "worse"
                    continue
                if details != previous and r.failed_count <= entry.failed_count:
                    r.baseline_change = "improved"
            if r.rule_type == "null_rate":
                if not entry.total_count or not r.total_count:
                    r.baseline_change = "changed"
                    continue
                difference = r.failed_count * entry.total_count - entry.failed_count * r.total_count
                if difference > 0:
                    r.baseline_change = "worse"
                    continue
                if difference < 0 and r.failed_count <= entry.failed_count:
                    r.baseline_change = "improved"
            if r.failed_count <= entry.failed_count:
                r.exempted = True
                r.exempt_reason = "within the recorded failure baseline"
            # else: deterioration -> stays a gating failure


def _change(previous: int | None, current: int):
    if previous is None:
        return "new" if current else None
    if not current:
        return "resolved"
    if current > previous:
        return "worse"
    return "improved" if current < previous else "known"


def fk_is_exempt(fk: FKIssue, baseline: Baseline) -> bool:
    return not fk.error and any(
        entry.key == _fk_key(fk) and fk.orphan_rows <= entry.orphan_rows
        for entry in baseline.fk_entries
    )


def _fk_key(fk: FKIssue) -> tuple[str, str, str, str]:
    return (fk.from_table, fk.from_column, fk.to_table, fk.to_column)
