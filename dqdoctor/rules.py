"""Rule types, validation and pure evaluation logic.

The SQL execution lives in ``dqdoctor.rulecheck``; this module owns the
rule contract semantics: which rule types exist, what parameters they
take, and the non-SQL parts of evaluation (freshness clock math, row
count comparisons, timestamp parsing).

Decimal/float boundaries keep their numeric identity end to end: contract
loaders parse numeric strings to ``Decimal`` when precision matters, and
values are bound as parameters so the engine never reformats them.
"""
from __future__ import annotations

import math
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

RULE_TYPES = (
    "not_null",
    "unique",
    "accepted_values",
    "range",
    "freshness",
    "regex",
    "row_count",
    "cross_field",
    "sql",
    "null_rate",
    "unique_combination",
    "foreign_key",
    "schema",
)

CROSS_FIELD_OPS = ("<", "<=", ">", ">=", "=", "!=", "<>")


def default_rule_id(rule_type: str, column: str) -> str:
    return f"{rule_type}:{column}"


def scope_rule_id(rule_id: str, table: str) -> str:
    """Prefix a rule id with its table, once (``orders/not_null:user_id``).

    Rule ids are unique across a contract that holds several tables, so this
    is applied at validation time - hand-written and migrated contracts get
    the same guarantee as ``rules-init``.
    """
    if not table or rule_id.startswith(table + "/"):
        return rule_id
    return f"{table}/{rule_id}"


def validate_spec(spec: dict, index: int, table: str = "") -> dict:
    """Validate one raw rule mapping; raise ValueError with a clear message.

    ``table`` prefixes the id (``orders/not_null:user_id``) so contracts that
    hold several tables cannot collide. Applied at validation time, so
    hand-written and migrated contracts get the same guarantee as
    ``rules-init``.
    """
    extra = spec.keys() - {"type", "id", "column", "params", "severity",
                           "reason", "source", "enabled"}
    if extra:
        raise ValueError(f"Rule #{index}: unknown rule field {next(iter(extra))!r}")
    for field in ("id", "type", "column", "severity", "source"):
        if field in spec and not _nonempty(spec[field]):
            raise ValueError(f"Rule #{index}: {field} must be a non-empty string")
    rule_id = str(spec.get("id") or "")
    rule_type = str(spec.get("type") or "")
    column = str(spec.get("column") or "*")
    if not rule_id:
        if rule_type and (column != "*" or rule_type in ("row_count", "schema")):
            rule_id = default_rule_id(rule_type, column)
        else:
            raise ValueError(f"Rule #{index}: 'id' is required")
    rule_id = scope_rule_id(rule_id, table)
    if rule_type not in RULE_TYPES:
        raise ValueError(
            f"Rule '{rule_id}': unknown type {rule_type!r}. "
            f"Supported: {', '.join(RULE_TYPES)}"
        )
    table_rules = {"sql", "row_count", "cross_field", "unique_combination",
                   "foreign_key", "schema"}
    if rule_type not in table_rules and column == "*":
        raise ValueError(f"Rule '{rule_id}': 'column' is required for {rule_type}")
    severity = str(spec.get("severity") or "medium")
    if severity not in ("high", "medium", "low"):
        raise ValueError(f"Rule '{rule_id}': severity must be high/medium/low")
    params = spec.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError(f"Rule '{rule_id}': params must be a mapping")
    enabled = spec.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"Rule '{rule_id}': enabled must be a boolean")
    if enabled:
        try:
            validate_params(rule_type, params)
        except ValueError as exc:
            raise ValueError(f"Rule '{rule_id}': {exc}") from exc
    return {
        "id": rule_id,
        "type": rule_type,
        "column": column,
        "params": params,
        "severity": severity,
        "reason": str(spec.get("reason") or ""),
        "source": str(spec.get("source") or "contract"),
        "enabled": enabled,
    }


# ---------------------------------------------------------------------------
# Numeric parameter handling (Decimal-safe)


def as_number(value: Any) -> Decimal | int | float:
    """Best numeric form of a rule boundary.

    Strings with a decimal point become ``Decimal`` (precision preserved);
    ints stay ints; floats stay floats. Anything invalid raises ValueError.
    """
    if isinstance(value, bool):
        raise ValueError(f"Expected a number, got bool {value!r}")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Expected a finite number")
    if isinstance(value, Decimal) and not value.is_finite():
        raise ValueError("Expected a finite number")
    if isinstance(value, int | float | Decimal):
        return value
    text = str(value).strip()
    try:
        if "." in text or "e" in text.lower():
            result = Decimal(text)
            if not result.is_finite():
                raise ValueError("Expected a finite number")
            return result
        return int(text)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Expected a number, got {value!r}") from exc


# ---------------------------------------------------------------------------
# Freshness evaluation (pure; clock injected for testability)


def parse_timestamp(value: Any) -> datetime:
    """Parse a driver-returned timestamp value into a datetime.

    Strings are parsed as ISO-8601; invalid strings raise ValueError so the
    caller can surface a concrete ERROR result (1.0 requirement: a
    configured string timestamp with invalid values is an error, not a
    silent pass).
    """
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError("Invalid ISO-8601 timestamp") from exc
        return parsed
    raise ValueError(f"Cannot interpret timestamp from {type(value).__name__}")


def evaluate_freshness(
    max_value: Any,
    max_age_hours: float,
    clock: Callable[[], datetime],
) -> tuple[bool, str]:
    """Evaluate freshness against an injected clock.

    Timezone policy (documented): naive timestamps are treated as local
    wall-clock time - the convention of most ETL-written TIMESTAMP columns.
    Future timestamps fail with an explicit message; data from the future
    is a quality problem, not a bonus.
    """
    return freshness_verdict(age_in_hours(max_value, clock()), max_age_hours)


def age_in_hours(max_value: Any, now: datetime) -> float:
    ts = parse_timestamp(max_value)
    # Apply the local DST offset at each timestamp, not today's offset.
    return (now.astimezone(UTC) - ts.astimezone(UTC)).total_seconds() / 3600.0


def freshness_verdict(age_hours: float, max_age_hours: float) -> tuple[bool, str]:
    if age_hours < -1e-9:
        return False, (
            f"Newest value is {-age_hours:.1f}h in the future "
            f"(max age {max_age_hours}h)."
        )
    if age_hours <= max_age_hours:
        return True, f"Newest value is {age_hours:.1f}h old (max {max_age_hours}h)."
    excess = (age_hours - max_age_hours) * 3600
    if excess < 360:
        delay = "less than 1s" if excess < 1 else f"{excess:.1f}s"
        return False, f"Newest value exceeds the {max_age_hours:g}h threshold by {delay}."
    return False, f"Data is {age_hours:.1f}h old, exceeds {max_age_hours:g}h threshold."


# ---------------------------------------------------------------------------
# Row-count comparison (pure)


def evaluate_row_count(
    actual: int,
    params: dict[str, Any],
) -> tuple[bool, str]:
    exact = params.get("exact")
    minimum = params.get("min")
    maximum = params.get("max")
    checks = []
    if exact is not None:
        checks.append(("eq", as_number(exact)))
    if minimum is not None:
        checks.append(("ge", as_number(minimum)))
    if maximum is not None:
        checks.append(("le", as_number(maximum)))
    if not checks:
        return False, "row_count rule needs one of exact/min/max"
    for op, bound in checks:
        if op == "eq" and actual != bound:
            return False, f"Row count {actual} != expected {bound}"
        if op == "ge" and actual < bound:
            return False, f"Row count {actual} < minimum {bound}"
        if op == "le" and actual > bound:
            return False, f"Row count {actual} > maximum {bound}"
    return True, f"Row count {actual} within contract bounds"


# ---------------------------------------------------------------------------
# SQL rule scalar contract


def evaluate_scalar(actual: Any, expect: dict[str, Any]) -> tuple[bool, str]:
    """Evaluate a custom SQL rule's scalar result against its contract."""
    details, message = scalar_comparison(actual, expect)
    return not details, message


def scalar_comparison(actual: Any, expect: dict) -> tuple[dict[str, Decimal], str]:
    """Return distance outside the allowed interval, grouped by direction."""
    try:
        value = Decimal(str(as_number(actual)))
    except ValueError as exc:
        raise ValueError("SQL rule must return a numeric scalar") from exc
    mode = expect.get("mode", "eq")
    if mode == "between":
        lo = Decimal(str(as_number(expect["min"])))
        hi = Decimal(str(as_number(expect["max"])))
        description = f"between {lo} and {hi}"
    elif mode in ("eq", "lte", "gte"):
        bound = Decimal(str(as_number(expect.get("value", expect.get(
            "min" if mode == "gte" else "max"
        )))))
        lo = None if mode == "lte" else bound
        hi = None if mode == "gte" else bound
        op = {"eq": "==", "lte": "<=", "gte": ">="}[mode]
        description = f"{op} {bound}"
    else:
        raise ValueError("SQL rule requires eq, lte, gte or between")
    details = {}
    with localcontext() as context:
        # Accommodate fixed-point values with more than 28 digits.
        context.prec = max(80, len(value.as_tuple().digits) + 1)
        if lo is not None and value < lo:
            details["below"] = lo - value
        elif hi is not None and value > hi:
            details["above"] = value - hi
    return details, f"got {value}, expected {description}"


def max_age_from(params: dict[str, Any]) -> float:
    value = params.get("max_age_hours", 24)
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"freshness max_age_hours must be a number, got {value!r}"
        ) from exc


def future_ts(now: datetime, hours: float) -> datetime:  # test helper
    return now + timedelta(hours=hours)


_PARAM_KEYS = {
    "not_null": set(), "unique": set(), "range": {"min", "max"},
    "accepted_values": {"values", "null_policy"},
    "row_count": {"min", "max", "exact"}, "regex": {"pattern"},
    "freshness": {"max_age_hours"}, "cross_field": {"left", "right", "op"},
    "sql": {"query", "expect"}, "null_rate": {"max"},
    "foreign_key": {"columns", "to_table", "to_columns"},
    "unique_combination": {"columns"}, "schema": {"columns", "allow_extra"},
}


def _nonempty(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _bounds(kind: str, params: dict) -> None:
    numbers = {k: as_number(v) for k, v in params.items() if v is not None}
    if not numbers:
        raise ValueError(f"{kind} requires at least one bound")
    if kind == "row_count" and any(v < 0 or v % 1 for v in numbers.values()):
        raise ValueError("row_count requires non-negative integer bounds")
    lo, hi = numbers.get("min"), numbers.get("max")
    if lo is not None and hi is not None and lo > hi:
        raise ValueError("min exceeds max")
    if "exact" in numbers and not evaluate_row_count(numbers["exact"], numbers)[0]:
        raise ValueError("exact is inconsistent with min/max")


def _validate_sql(params: dict) -> None:
    from dqdoctor.sqlpolicy import expect_problem, read_only_problem

    if not _nonempty(params.get("query")):
        raise ValueError("sql requires a query")
    expect = params.get("expect")
    error = read_only_problem(params["query"]) or expect_problem(expect)
    if error:
        raise ValueError(error)
    permitted = {
        "eq": [{"value"}, {"max"}], "lte": [{"value"}, {"max"}],
        "gte": [{"value"}, {"min"}], "between": [{"min", "max"}],
    }
    mode = expect.get("mode", "eq")
    keys = expect.keys() - {"mode"}
    if keys not in permitted[mode] or any(expect[k] is None for k in keys):
        raise ValueError(f"invalid expect bounds for mode {mode}")
    _bounds("sql", {k: expect[k] for k in keys})


def validate_params(kind: str, params: dict) -> None:
    """Validate all enabled rules before opening a database connection."""
    if kind not in _PARAM_KEYS:
        raise ValueError(f"unsupported rule type: {kind}")
    extra = params.keys() - _PARAM_KEYS[kind]
    if extra:
        raise ValueError(f"unknown {kind} parameter {next(iter(extra))!r}")
    if kind in ("range", "row_count"):
        _bounds(kind, params)
    elif kind == "regex":
        if not _nonempty(params.get("pattern")):
            raise ValueError("regex requires a pattern")
    elif kind == "accepted_values":
        values = params.get("values")
        if not isinstance(values, list) or not any(v is not None for v in values):
            raise ValueError("values must be a list with at least one non-null value")
        for v in values:
            if v is not None and not isinstance(v, str | int | float | bool | Decimal):
                raise ValueError("values must be scalars, quote dates and timestamps")
            if isinstance(v, float | Decimal):
                as_number(v)
        if params.get("null_policy", "ignore") not in ("ignore", "fail"):
            raise ValueError("null_policy must be ignore or fail")
    elif kind == "freshness":
        age = as_number(params.get("max_age_hours", 24))
        if age < 0 or age > 1.7976931348623157e308:
            raise ValueError("max_age_hours must be finite and non-negative")
    elif kind == "cross_field":
        if not all(_nonempty(params.get(k)) for k in ("left", "right")):
            raise ValueError("cross_field requires left and right columns")
        if params.get("op", ">=") not in CROSS_FIELD_OPS:
            raise ValueError(f"op must be one of {CROSS_FIELD_OPS}")
    elif kind == "sql":
        _validate_sql(params)
    elif kind == "null_rate":
        if not 0 <= as_number(params.get("max")) <= 1:
            raise ValueError("null_rate max must be between 0 and 1")
    elif kind == "foreign_key":
        source, target = params.get("columns"), params.get("to_columns")
        if not _nonempty(params.get("to_table")):
            raise ValueError("foreign_key requires to_table")
        for names in (source, target):
            if (not isinstance(names, list) or not names or not all(map(_nonempty, names))
                    or len(set(names)) != len(names)):
                raise ValueError("foreign_key requires distinct column names on each side")
        if len(source) != len(target):
            raise ValueError("foreign_key columns and to_columns must have the same length")
    elif kind == "unique_combination":
        names = params.get("columns")
        if (not isinstance(names, list) or len(names) < 2 or not all(map(_nonempty, names))
                or len(set(names)) != len(names)):
            raise ValueError("unique_combination needs at least two different columns")
    elif kind == "schema":
        columns = params.get("columns")
        if (not isinstance(columns, dict) or not columns
                or not all(_nonempty(k) and _nonempty(v) for k, v in columns.items())):
            raise ValueError("schema columns must map column names to type names or '*'")
        if not isinstance(params.get("allow_extra", True), bool):
            raise ValueError("allow_extra must be boolean")
