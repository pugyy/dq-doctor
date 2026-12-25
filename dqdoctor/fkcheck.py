"""Heuristic FK candidates and referential-integrity checks.

Heuristic discovery (``*_id`` name matching) is gated by type compatibility
and target-key uniqueness to cut 0.7's false positives; declared keys
always win. Checks count orphans over NULL-safe join predicates
(MySQL ``<=>`` / ``IS NOT DISTINCT FROM``) so composite keys behave. Orphan
samples are never materialized - counts only.
"""
from __future__ import annotations

from dqdoctor.fkdeclared import FKPlan, FKRelationship
from dqdoctor.models import FKIssue


def build_plan(
    con, include_heuristic: bool = True, *, schemas=None, selected=None, contract=None,
) -> FKPlan:
    """Prefer declared relationships and only gate outgoing links in scope."""
    from dqdoctor.fkdeclared import declared_foreign_keys

    declared = declared_foreign_keys(con)
    relationships = []
    seen = set()
    for rel in declared:
        key = (rel.from_table, tuple(rel.from_columns), rel.to_schema,
               rel.to_table, tuple(rel.to_columns))
        if key not in seen and (selected is None or rel.from_table in selected):
            seen.add(key)
            relationships.append(rel)
    notes = [f"declared relationships: {len(relationships)}"]
    if include_heuristic:
        pinned = {
            (table, column)
            for table, tr in (contract.tables.items() if contract else [])
            for rule in tr.rules if rule.enabled and rule.type == "foreign_key"
            for column in rule.params.get("columns", []) if isinstance(column, str)
        }
        inferred = heuristic_candidates(
            con, schemas=schemas, selected=selected, declared=declared, pinned=pinned
        )
        notes.append(f"heuristic candidates added: {len(inferred)}")
        relationships.extend(inferred)
    return FKPlan(relationships=relationships, discovery_notes=notes)


def heuristic_candidates(
    con, *, schemas=None, selected=None, declared=(), pinned=(),
) -> list[FKRelationship]:
    """Infer only unambiguous parent keys. Shared names alone do not imply an FK."""
    from dqdoctor.queries import catalog

    if schemas is None:
        schemas = catalog(con)
    reserved = {(r.from_table, c) for r in declared for c in r.from_columns}
    reserved.update(pinned)
    targets = {}
    for table, cols in schemas.items():
        for col in cols:
            name = col["name"].lower()
            if name != "id" and not name.endswith("_id"):
                continue
            for stem in _table_stems(table):
                key = (stem, name, _family(col["dtype"]))
                targets.setdefault(key, []).append((table, col["name"]))
    candidates = []
    verified = {}
    for src, cols in schemas.items():
        if selected is not None and src not in selected:
            continue
        for col in cols:
            name = col["name"]
            lower = name.lower()
            if not lower.endswith("_id") or (src, name) in reserved:
                continue
            stem = lower[:-3]
            if not stem or stem in _table_stems(src):
                continue
            family = _family(col["dtype"])
            if family not in ("text", "int", "uuid"):
                continue
            matches = targets.get((stem, lower, family), []) or targets.get(
                (stem, "id", family), []
            )
            if len(matches) != 1:
                continue
            tgt, key = matches[0]
            if (tgt, key) in reserved:
                continue
            if (tgt, key) not in verified:
                verified[tgt, key] = _is_unique(con, tgt, key)
            if verified[tgt, key]:
                candidates.append(FKRelationship(
                    from_table=src, from_columns=[name],
                    to_table=tgt, to_columns=[key], declared=False, confidence=0.6,
                ))
    return candidates


def _table_stems(table: str) -> set[str]:
    """Match users, dim_users and order_items without substring matches."""
    t = table.lower()
    stems = set()
    for candidate in (t, t.partition("_")[2]):
        if not candidate:
            continue
        stems.add(candidate)
        if candidate.endswith("s"):
            stems.add(candidate[:-1])
        if candidate.endswith("ies"):
            stems.add(candidate[:-3] + "y")
        if candidate.endswith(("ses", "xes", "ches", "shes")):
            stems.add(candidate[:-2])
    return stems


def _family(dtype: str) -> str:
    d = dtype.strip().lower()
    if d.split("(")[0] in {
        "int", "integer", "bigint", "smallint", "tinyint", "hugeint", "mediumint",
        "uinteger", "ubigint", "usmallint", "utinyint", "uhugeint",
    }:
        return "int"
    if d.startswith(("varchar", "char", "text", "string")):
        return "text"
    return d.split("(")[0]


def _is_unique(con, table: str, column: str) -> bool:
    """Target column must hold distinct non-null values to look like a key."""
    qt = con.table_ref(table)
    qc = con.quote_identifier(column)
    con.query_count += 1
    if con.backend == "duckdb":
        row = con._raw.execute(
            "SELECT COUNT(" + qc + "), COUNT(DISTINCT " + qc + ") FROM " + qt
            + " WHERE " + qc + " IS NOT NULL"
        ).fetchone()
    else:
        from sqlalchemy import text

        row = con._raw.execute(
            text("SELECT COUNT(" + qc + "), COUNT(DISTINCT " + qc + ") FROM "
                 + qt + " WHERE " + qc + " IS NOT NULL")
        ).fetchone()
    # An empty (or all-NULL) column is trivially "0 == 0" but is not a key;
    # requiring at least one value stops empty tables from becoming targets.
    return row[0] > 0 and row[0] == row[1]


def check_relationship(con, rel: FKRelationship) -> FKIssue:
    """Count orphan rows for one relationship (single or composite key)."""
    qsrc = con.table_ref(rel.from_table)
    qtgt = (
        con.quote_qualified(rel.to_table, rel.to_schema)
        if rel.to_schema else con.table_ref(rel.to_table)
    )
    not_null = " AND ".join(
        "s." + con.quote_identifier(c) + " IS NOT NULL" for c in rel.from_columns
    )
    match = _null_safe_match(con, rel)
    predicate = "NOT EXISTS (SELECT 1 FROM " + qtgt + " t WHERE " + match + ")"

    con.query_count += 1
    statement = (
        "SELECT COUNT(*), COUNT(CASE WHEN " + predicate + " THEN 1 END) FROM "
        + qsrc + " s WHERE " + not_null
    )
    if con.backend == "duckdb":
        total, orphans = con._raw.execute(statement).fetchone()
    else:
        from sqlalchemy import text

        total, orphans = con._raw.execute(text(statement)).fetchone()
    return FKIssue(
        from_table=rel.from_table,
        from_column="+".join(rel.from_columns),
        to_table=f"{rel.to_schema}.{rel.to_table}" if rel.to_schema else rel.to_table,
        to_column="+".join(rel.to_columns),
        orphan_rows=orphans,
        total_rows=total,
        declared=rel.declared,
    )


def _null_safe_match(con, rel: FKRelationship) -> str:
    """NULL-safe join predicate across backends (MySQL <=>, others IS NOT
    DISTINCT FROM) so composite keys with NULL parts match correctly."""
    parts = []
    for src_c, tgt_c in zip(rel.from_columns, rel.to_columns, strict=True):
        s = "s." + con.quote_identifier(src_c)
        t = "t." + con.quote_identifier(tgt_c)
        if con.backend == "mysql":
            parts.append(t + " <=> " + s)
        else:
            parts.append(t + " IS NOT DISTINCT FROM " + s)
    return " AND ".join(parts)


def check_all(con, plan: FKPlan) -> list[FKIssue]:
    from contextlib import nullcontext

    issues = []
    for rel in plan.relationships:
        try:
            with con._raw.begin_nested() if con.backend == "postgresql" else nullcontext():
                issues.append(check_relationship(con, rel))
        except Exception as exc:
            issues.append(FKIssue(
                from_table=rel.from_table, from_column="+".join(rel.from_columns),
                to_table=f"{rel.to_schema}.{rel.to_table}" if rel.to_schema else rel.to_table,
                to_column="+".join(rel.to_columns), declared=rel.declared,
                orphan_rows=0, total_rows=0,
                error=f"FK check failed ({type(exc).__name__})",
            ))
    return issues
