"""Sample-value fetches for profiling and PII evidence.

Each branch assembles its own statement literal from a quoted identifier
and a scan fragment; limits are bound parameters.
"""
from __future__ import annotations

from dqdoctor.scanref import ScanRef


def sample_values(con, scan: ScanRef, qc: str, limit: int = 10) -> list:
    con.query_count += 1
    if con.backend == "duckdb":
        if scan.params is None:
            rows = con._raw.execute(
                "SELECT DISTINCT " + qc + " FROM " + scan.fragment
                + " WHERE " + qc + " IS NOT NULL LIMIT 10"
            ).fetchall()
        else:
            # the scan fragment's own bound LIMIT binds first
            rows = con._raw.execute(
                "SELECT DISTINCT " + qc + " FROM " + scan.fragment
                + " WHERE " + qc + " IS NOT NULL LIMIT ?",
                (scan.params[0], int(limit)),
            ).fetchall()
        return [r[0] for r in rows]
    from sqlalchemy import text

    if scan.params is None:
        rows = con._raw.execute(
            text(
                "SELECT DISTINCT " + qc + " FROM " + scan.fragment
                + " WHERE " + qc + " IS NOT NULL LIMIT 10"
            )
        ).fetchall()
    else:
        rows = con._raw.execute(
            text(
                "SELECT DISTINCT " + qc + " FROM " + scan.fragment
                + " WHERE " + qc + " IS NOT NULL LIMIT :k"
            ),
            {"n": scan.params[0], "k": int(limit)},
        ).fetchall()
    return [r[0] for r in rows]


def sample_columns(con, scan: ScanRef, columns: list[tuple[str, str]]) -> dict:
    """Collect up to 10 distinct non-null observations in bounded blocks.

    High-cardinality columns must not require an extra full DISTINCT scan
    per column. Fall back to individual samples for sparse columns if the
    small shared window contains no evidence.
    """
    result = {}
    for start in range(0, len(columns), 32):
        group = columns[start:start + 32]
        stmt = "SELECT " + ", ".join(qc for _, qc in group) + " FROM " + scan.fragment
        stmt += " LIMIT 128"
        con.query_count += 1
        if con.backend == "duckdb":
            rows = con._raw.execute(stmt, scan.params).fetchall()
        else:
            from sqlalchemy import text

            params = {"n": scan.params[0]} if scan.params else {}
            rows = con._raw.execute(text(stmt), params).fetchall()
        for i, (name, qc) in enumerate(group):
            values = []
            for row in rows:
                value = row[i]
                if value is not None and value not in values:
                    values.append(value)
                    if len(values) == 10:
                        break
            result[name] = values or sample_values(con, scan, qc)
    return result
