"""Table profiling: orchestration over the batched aggregate SQL.

The aggregate planner limits query width to bound memory on wide tables.
This module maps aggregate results onto the
``TableProfile`` model, attaches sampling info, semantic guesses and PII
evidence.
"""
from __future__ import annotations

from datetime import UTC

from dqdoctor import aggregates, samples
from dqdoctor.models import ColumnProfile, SamplingInfo, TableProfile
from dqdoctor.pii import detect_pii
from dqdoctor.queries import table_columns
from dqdoctor.scanref import full_scan, sampled_scan

_NUMERIC_PREFIXES = (
    "int", "bigint", "smallint", "tinyint", "numeric", "decimal",
    "float", "double", "real", "hugeint", "uint", "ubigint", "usmallint", "utinyint",
    "uhugeint", "uinteger", "mediumint",
)
_NUMERIC_EXACT = {"money"}
_TEXTISH = ("varchar", "char", "text", "string", "bpchar", "enum")


def is_numeric(dtype: str) -> bool:
    base = dtype.strip().lower().split("(")[0].split(" ")[0]
    return base in _NUMERIC_EXACT or base in _NUMERIC_PREFIXES or base in {
        "integer", "int2", "int4", "int8", "float4", "float8",
    }


def is_temporal(dtype: str) -> bool:
    d = dtype.strip().lower()
    return d.startswith("timestamp") or d in ("date", "datetime")


def is_text(dtype: str) -> bool:
    """Text-like types can also supply low-cardinality value sets."""
    d = dtype.strip().lower()
    return any(d.startswith(p) for p in _TEXTISH)


_SEMANTIC_PATTERNS: list[tuple[str, list[str]]] = [
    ("identifier", ["id"]),
    ("measure", ["price", "amount", "cost", "total", "fee", "salary", "revenue",
                 "qty", "quantity"]),
    ("category", ["status", "type", "category", "method", "level", "grade",
                  "class", "region", "gender", "channel"]),
    ("event_time", ["created_at", "updated_at", "deleted_at", "event_time",
                    "order_time", "occurred_at"]),
    ("birthdate", ["birth", "birthday", "dob"]),
]


def infer_semantic_type(column_name: str, dtype: str) -> str:
    """Semantic guess combining name and physical type.

    ``event_time`` requires an actual TIMESTAMP/DATE dtype - a VARCHAR or
    INTEGER column merely named ``*_time*`` is not freshness material
    (0.7 crash). ``birthdate`` outranks generic time words so birth dates
    never become freshness checks.
    """
    import re

    lower = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", column_name).lower()
    tokens = set(re.split(r"[^a-z0-9]+", lower))
    for sem, patterns in _SEMANTIC_PATTERNS:
        for pattern in patterns:
            if pattern == "id" and "id" not in tokens:
                continue
            if pattern not in lower:
                continue
            if sem == "event_time" and not is_temporal(dtype):
                continue
            return sem
    if is_temporal(dtype) and tokens.intersection({"time", "date", "at"}):
        return "event_time"
    return "unknown"


def profile_table(
    con,
    display: str,
    table: str,
    sample_rows: int | None = None,
    *,
    columns: list[dict] | None = None,
) -> TableProfile:
    """Profile one table on an open connection using bounded aggregate batches."""
    if sample_rows is not None and sample_rows <= 0:
        raise ValueError("sample_rows must be positive")
    if columns is None:
        columns = table_columns(con, table)
    if not columns:
        from dqdoctor.datasources import DatasourceError

        raise DatasourceError(f"Table not found or no visible columns: {table}")
    qt = con.table_ref(table)

    sampled = sample_rows is not None and sample_rows > 0
    if sampled:
        scan = sampled_scan(con, qt, sample_rows)
        full_rows = aggregates.count_scan(con, full_scan(qt))
    else:
        scan = full_scan(qt)
        full_rows = None

    quoted = []
    for col in columns:
        qc = con.quote_identifier(col["name"])
        want_mm = (
            is_numeric(col["dtype"])
            or is_temporal(col["dtype"])
            or col["dtype"].strip().lower().startswith(_TEXTISH)
        )
        # PostgreSQL JSON has no equality operator for COUNT(DISTINCT ...).
        # For profiling its stored representation, use the same text semantics as JSON files.
        if con.backend == "postgresql" and col["dtype"].lower() == "json":
            qc = f"CAST({qc} AS TEXT)"
        quoted.append((col["name"], qc, want_mm))

    utc_columns = {
        c["name"] for c in columns if con.backend == "duckdb" and
        c["dtype"].upper() in {"TIMESTAMP WITH TIME ZONE", "TIMESTAMPTZ"}
    }
    row_count, stats = aggregates.aggregate(con, scan, quoted, utc_columns=utc_columns)
    for name in utc_columns:
        for key in ("min", "max"):
            if stats[name][key] is not None:
                stats[name][key] = stats[name][key].replace(tzinfo=UTC)
    # `row_count` is the count over the SAME scan the per-column counters came
    # from (sample when sampling, full otherwise). TableProfile.row_count below
    # may be larger (full-table count) and is only for display/row_count rules;
    # rules must never mix the two, hence ColumnProfile.stats_row_count.
    stats_row_count = row_count
    sampling = SamplingInfo(
        method="sample" if sampled else "full",
        sample_size=row_count,
        row_count=full_rows if full_rows is not None else row_count,
        random=False,
    )

    # Distinct value lists are only fetched where they carry information:
    # categorical columns (enumeration drives accepted_values suggestions)
    # and text columns (PII evidence). Numeric/id columns keep just the
    # counts from the aggregate unless PII sampling is indicated.
    enum_cols = []
    for col_meta, (name, qc, _mm) in zip(columns, quoted, strict=True):
        sem = infer_semantic_type(name, col_meta["dtype"])
        if (0 < stats[name]["distinct"] <= 20 and name not in utc_columns
                and (sem == "category" or is_text(col_meta["dtype"]))):
            enum_cols.append((name, qc))
    low_card = {} if sampled else aggregates.low_cardinality_values(con, qt, enum_cols)

    evidence_columns = []
    for col in columns:
        name = col["name"]
        dtype = col["dtype"]
        if name in low_card or not stats[name]["nonnull"]:
            continue
        if is_text(dtype) or (is_numeric(dtype) and _sensitive_number(name, stats[name])):
            evidence_columns.append((name, con.quote_identifier(name)))
    evidence_values = samples.sample_columns(con, scan, evidence_columns)
    profiles: list[ColumnProfile] = []
    pii_evidence: dict[str, object] = {}
    for col in columns:
        name = col["name"]
        s = stats[name]
        distinct_values = low_card.get(name, [])
        sample_vals = distinct_values[:10] or evidence_values.get(name, [])
        evidence = detect_pii(name, sample_vals)
        profiles.append(
            ColumnProfile(
                name=name,
                dtype=col["dtype"],
                declared_type=col.get("declared_type"),
                null_count=stats_row_count - s["nonnull"],
                null_rate=round((stats_row_count - s["nonnull"]) / stats_row_count, 4)
                if stats_row_count
                else 0.0,
                distinct_count=s["distinct"],
                distinct_rate=round(s["distinct"] / stats_row_count, 4)
                if stats_row_count
                else 0.0,
                stats_row_count=stats_row_count,
                min_value=s.get("min"),
                max_value=s.get("max"),
                sample_values=sample_vals,
                distinct_values=distinct_values,
                inferred_semantic_type=infer_semantic_type(name, col["dtype"]),
                pii_type=evidence.pii_type if evidence else None,
            )
        )
        if evidence is not None:
            pii_evidence[name] = evidence
    table_profile = TableProfile(
        datasource=display,
        table_name=table,
        row_count=sampling.row_count,
        columns=profiles,
        sampling=sampling,
    )
    # Evidence travels with the profile (object attribute, not serialized);
    # the engine turns it into PIIFinding rows for reports.
    object.__setattr__(table_profile, "pii_evidence", pii_evidence)
    return table_profile


def _sensitive_number(name, stats):
    """CSV inference often interprets phone and card values as integers."""
    import re

    return bool(
        re.search(r"(?:^|_)(phone|mobile|tel|msisdn|card|pan|identity)(?:_|$)", name, re.I)
        or detect_pii(name, [stats.get("min")])
        or detect_pii(name, [stats.get("max")])
    )
