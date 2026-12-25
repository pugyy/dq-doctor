"""SodaCL check lists with explicit comments for unmapped rules."""
from __future__ import annotations

from pathlib import Path

import yaml

from dqdoctor.contract import Contract
from dqdoctor.models import RuleSpec
from dqdoctor.storage import atomic_write


def _checks(rule: RuleSpec) -> list:
    column = rule.column
    params = rule.params
    if rule.type == "not_null":
        return [f"missing_count({column}) = 0"]
    if rule.type == "unique":
        return [f"duplicate_count({column}) = 0"]
    if rule.type == "accepted_values":
        values = [v for v in params["values"] if v is not None]
        result = [{f"invalid_count({column}) = 0": {"valid values": values}}]
        if params.get("null_policy") == "fail":
            result.append(f"missing_count({column}) = 0")
        return result
    if rule.type == "range":
        return [
            f"{key}({column}) {op} {params[key]}" for key, op in (("min", ">="), ("max", "<="))
            if params.get(key) is not None
        ]
    if rule.type == "freshness":
        return [f"freshness({column}) <= {params.get('max_age_hours', 24)}h"]
    if rule.type == "row_count":
        return [
            f"row_count {op} {params[key]}"
            for key, op in (("exact", "="), ("min", ">="), ("max", "<="))
            if params.get(key) is not None
        ]
    return []


def export_soda(contract: Contract) -> str:
    checks = {}
    notes = []
    for table, tr in sorted(contract.tables.items()):
        entries = []
        for rule in tr.rules:
            if not rule.enabled:
                continue
            mapped = _checks(rule)
            if not mapped:
                notes.append(f"# Unmapped: {rule.id!r} ({rule.type})\n")
            for check in mapped:
                if check not in entries:
                    entries.append(check)
        if entries:
            checks[f"checks for {table}"] = entries
    text = yaml.safe_dump(checks, sort_keys=False, allow_unicode=True)
    return "".join(notes) + text


def save(contract: Contract, out: Path) -> Path:
    return atomic_write(out, export_soda(contract))
