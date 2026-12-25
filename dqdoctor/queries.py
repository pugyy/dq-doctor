"""Named query helpers for dq-doctor 1.0.

Each function runs one fixed statement with bound parameter values:
named binds through SQLAlchemy ``text()`` on SQL backends, positional
``?`` binds on DuckDB. There is no generic ``execute(sql)`` entry point;
statements are literals at their execution site and values only travel
through the driver's bind path.
"""
from __future__ import annotations


def list_tables(con) -> list[str]:
    """List user tables for the connection's backend and scope.

    ``DATABASE()`` is MySQL-only; PostgreSQL must use the search_path schema
    (default ``public``). Branching on ``backend`` rather than on "schema is
    set" is what keeps the default PostgreSQL URL working.
    """
    if con.backend == "duckdb":
        rows = con._raw.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main' ORDER BY table_name"
        ).fetchall()
        con.query_count += 1
        return [r[0] for r in rows]
    from sqlalchemy import text

    con.query_count += 1
    if con.backend == "mysql":
        # MySQL has no separate schema: ?schema= selects the database in the
        # URL, so the current database is always the right filter.
        rows = con._raw.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = DATABASE() ORDER BY table_name"
            )
        ).fetchall()
        return [r[0] for r in rows]
    result = con._raw.execute(
        text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = :schema ORDER BY table_name"
        ),
        {"schema": con.sql_schema},
    )
    return [r[0] for r in result.fetchall()]


def table_columns(con, table: str) -> list[dict]:
    """Use the same scoped metadata for profile and contract checks."""
    return catalog(con, table=table).get(table, [])


def _type_metadata(dtype, length=None, precision=None, scale=None, unsigned=False):
    # DuckDB includes literal ENUM members (including in nested types) in
    # information_schema. Never expose them in profiles, contracts or LLM prompts.
    if "ENUM(" in dtype.upper():
        dtype = dtype.partition("(")[0].strip()
    result = {"dtype": dtype}
    kind = dtype.lower()
    detailed = dtype
    if kind in ("varchar", "char", "character varying", "character", "binary", "varbinary"):
        if length is not None:
            detailed = f"{dtype}({length})"
    elif kind in ("decimal", "numeric") and precision is not None and scale is not None:
        detailed = f"{dtype}({precision},{scale})"
    if unsigned:
        detailed += " unsigned"
    if detailed != dtype:
        result["declared_type"] = detailed
    return result


def catalog(con, table: str | None = None) -> dict[str, list[dict]]:
    """Fetch column definitions in one statement per scope."""
    con.query_count += 1
    if con.backend == "duckdb":
        sql = (
            "SELECT table_name, column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'main' AND table_catalog = current_database() "
        )
        params = []
        if table is not None:
            sql += "AND table_name = ? "
            params.append(table)
        rows = con._raw.execute(sql + "ORDER BY table_name, ordinal_position", params).fetchall()
    else:
        from sqlalchemy import text

        params = {}
        sql = (
            "SELECT table_name, column_name, data_type, character_maximum_length, "
            "numeric_precision, numeric_scale"
        )
        if con.backend == "postgresql":
            sql += " FROM information_schema.columns WHERE table_schema = :schema "
            params["schema"] = con.sql_schema
        else:
            sql += (
                ", (data_type IN ('int', 'bigint', 'smallint', 'mediumint', 'tinyint', "
                "'decimal', 'float', 'double') AND LOCATE('unsigned', column_type) > 0) "
                "FROM information_schema.columns WHERE table_schema = DATABASE() "
            )
        if table is not None:
            sql += "AND table_name = :table "
            params["table"] = table
        rows = con._raw.execute(text(sql + "ORDER BY table_name, ordinal_position"), params).all()
    tables = {}
    for table_name, name, *metadata in rows:
        info = {"name": name, **_type_metadata(*metadata)}
        tables.setdefault(table_name, []).append(info)
    return tables
