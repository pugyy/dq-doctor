"""Profile drift comparison over saved (redacted) profile JSON files."""
from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel

from dqdoctor.models import TableProfile
from dqdoctor.storage import read_text


class ColumnDrift(BaseModel):
    column: str
    metric: str
    old_value: object
    new_value: object
    change: str
    severity: str


class DriftResult(BaseModel):
    old_profile: str
    new_profile: str
    table_name: str
    drifts: list[ColumnDrift]
    summary: str


def save_profile(profile: TableProfile, path: Path) -> Path:
    from dqdoctor.outputs import json_safe_profile
    from dqdoctor.storage import atomic_write

    return atomic_write(path, json_safe_profile(profile))


def load_profile(path: Path) -> TableProfile:
    return TableProfile.model_validate_json(read_text(path))


def compare_profiles(
    old: TableProfile,
    new: TableProfile,
    null_rate_threshold: float = 0.05,
    distinct_rate_threshold: float = 0.1,
    row_count_threshold: float = 0.2,
) -> DriftResult:
    drifts: list[ColumnDrift] = []

    if old.table_name != new.table_name:
        return DriftResult(
            old_profile=old.db_path if hasattr(old, "db_path") else old.datasource,
            new_profile=new.db_path if hasattr(new, "db_path") else new.datasource,
            table_name=f"{old.table_name} vs {new.table_name}",
            drifts=[],
            summary="Tables differ, cannot compare.",
        )

    if abs(new.row_count - old.row_count) / max(old.row_count, 1) > row_count_threshold:
        drifts.append(
            ColumnDrift(
                column="*", metric="row_count", old_value=old.row_count,
                new_value=new.row_count,
                change=f"rows changed from {old.row_count} to {new.row_count}",
                severity="high",
            )
        )

    old_cols = {c.name: c for c in old.columns}
    new_cols = {c.name: c for c in new.columns}
    for name in sorted(set(old_cols) | set(new_cols)):
        if name not in new_cols:
            drifts.append(ColumnDrift(
                column=name, metric="existence", old_value="present",
                new_value="missing",
                change=f"column '{name}' was removed", severity="high"))
            continue
        if name not in old_cols:
            drifts.append(ColumnDrift(
                column=name, metric="existence", old_value="missing",
                new_value="present",
                change=f"column '{name}' was added", severity="low"))
            continue
        oc, nc = old_cols[name], new_cols[name]
        if abs(nc.null_rate - oc.null_rate) > null_rate_threshold:
            drifts.append(ColumnDrift(
                column=name, metric="null_rate",
                old_value=round(oc.null_rate, 4), new_value=round(nc.null_rate, 4),
                change=(f"null rate changed from {oc.null_rate:.2%} "
                        f"to {nc.null_rate:.2%}"),
                severity="high" if nc.null_rate > oc.null_rate else "low"))
        if abs(nc.distinct_rate - oc.distinct_rate) > distinct_rate_threshold:
            drifts.append(ColumnDrift(
                column=name, metric="distinct_rate",
                old_value=round(oc.distinct_rate, 4),
                new_value=round(nc.distinct_rate, 4),
                change=(f"distinct rate changed from {oc.distinct_rate:.2%} "
                        f"to {nc.distinct_rate:.2%}"),
                severity="medium"))
        before, after = oc.declared_type or oc.dtype, nc.declared_type or nc.dtype
        if before != after:
            drifts.append(ColumnDrift(
                column=name, metric="dtype", old_value=before,
                new_value=after,
                change=f"type changed from {before} to {after}",
                severity="high"))

    high = sum(1 for d in drifts if d.severity == "high")
    medium = sum(1 for d in drifts if d.severity == "medium")
    low = sum(1 for d in drifts if d.severity == "low")
    return DriftResult(
        old_profile=old.datasource, new_profile=new.datasource,
        table_name=old.table_name, drifts=drifts,
        summary=f"Found {len(drifts)} drift(s): {high} high, {medium} medium, {low} low",
    )
