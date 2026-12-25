"""Data source resolution and connection lifecycle for dq-doctor 1.0.

- ``resolve()`` turns a CLI/config string (URL, path, or registered alias)
  into a ``DataSource``. PostgreSQL/MySQL go through SQLAlchemy, DuckDB
  files and CSV/Parquet/JSON files go through DuckDB directly (file
  registration lives in ``dqdoctor.fileviews``).
- ``DataSource.open()`` returns a ``Connection``: identifier quoting, schema
  selection, session read-only enforcement, statement timeouts. Metadata
  queries live in ``dqdoctor.queries``.
- ``describe()`` never leaks credentials.

Security model: identifiers are allowlist-validated before quoting (the
only variable text spliced into SQL), session settings run as literals
with bound values, and every query elsewhere binds its values. The single
value-in-SQL-text case (file paths in DuckDB DDL) is isolated in
``dqdoctor.fileviews``.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from dqdoctor.fileviews import register_file_views

FILE_EXTENSIONS = {
    ".csv": "csv",
    ".tsv": "csv",
    ".parquet": "parquet",
    ".pq": "parquet",
    ".json": "json",
    ".jsonl": "json",
    ".ndjson": "json",
}


class DatasourceError(Exception):
    """User-facing error: bad spec, missing file, unreadable source."""


class IdentifierError(DatasourceError):
    """An identifier (table/column/schema name) failed validation."""


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
# Anything a database can legally hold in an identifier once quoted: letters
# (including CJK), digits, underscore, dollar, space, hyphen, dot. Control
# characters and quotes are rejected; quotes are escaped by the caller.
_IDENT_ANY_RE = re.compile(r"^[^\x00-\x1f\x7f\"]+$")


def validate_identifier(name: str, what: str = "identifier") -> str:
    """Validate a name that will be spliced into SQL as a quoted identifier.

    Accepts any non-empty name without control characters or double quotes
    (CJK column names, hyphens, spaces and digits-first names are legal
    once quoted - 0.7 supported them). Callers must pass the result through
    ``quote_identifier``, which escapes quotes for the backend.
    """
    if not name or not name.strip():
        raise IdentifierError(f"Empty {what}.")
    if not _IDENT_ANY_RE.fullmatch(name):
        raise IdentifierError(
            f"Invalid {what} {name!r}: control characters and double quotes "
            "are not allowed."
        )
    return name


def is_simple_identifier(name: str) -> bool:
    """True when the name needs no quoting on any supported backend."""
    return bool(_IDENT_RE.fullmatch(name))


# ---------------------------------------------------------------------------
# Spec parsing


@dataclass
class ConnectionSpec:
    kind: str  # duckdb | files | postgresql | mysql
    original: str = field(repr=False)
    display: str  # redacted for logs/reports
    url: str | None = field(default=None, repr=False)
    path: Path | None = None  # duckdb file
    files: list[Path] | None = None  # csv/parquet/json files
    schema: str | None = None  # non-default schema/database for sql backends


# Query-string keys whose values must never be printed or persisted.
_SECRET_QUERY_KEYS = (
    "password", "passwd", "pwd", "secret", "token", "api_key", "apikey",
    "access_token", "auth", "credential", "credentials", "sslkey",
)


def _is_secret_query_key(key: str) -> bool:
    lowered = key.lower()
    return any(secret in lowered for secret in _SECRET_QUERY_KEYS)


def redact_url(url: str) -> str:
    """Mask userinfo passwords AND secret query parameters for display.

    ``postgresql://u@h/db?password=s3cret`` is as sensitive as
    ``postgresql://u:s3cret@h/db``; both forms are used in the wild, so both
    are redacted. Non-secret parameters (``sslmode=require``) are kept so the
    display still describes the connection.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid-url>"

    query_pairs = parse_qsl(parts.query, keep_blank_values=True) if parts.query else []
    redacted_query = urlencode([
        (key, "***" if _is_secret_query_key(key) else value)
        for key, value in query_pairs
    ], safe="*")
    has_secret_query = any(_is_secret_query_key(k) for k, _ in query_pairs)
    if parts.password is None and not has_secret_query:
        return url

    netloc = parts.netloc
    if parts.password is not None:
        username = parts.username or ""
        netloc = f"{username}:***@{parts.netloc.rpartition('@')[2]}"
    return urlunsplit((parts.scheme, netloc, parts.path, redacted_query, ""))


def _sql_url(spec: str) -> tuple[str, str, str | None]:
    """Normalize a SQL URL to (kind, sqlalchemy_url, schema).

    - PostgreSQL: every accepted form (``postgres``, ``postgresql``,
      ``postgresql+psycopg``, ``postgres+psycopg``, ``postgresql+psycopg2``)
      normalizes to ``postgresql+psycopg://`` - including URLs this module
      itself produced earlier, so contract/config round-trips work. The
      pinned driver resolves identically on SQLAlchemy 2.0 and 2.1.
    - MySQL ``?schema=`` **replaces** the database segment: appending
      produced ``dqtest/other``, which MySQL rejects with access denied.
    """
    parts = urlsplit(spec)
    scheme = parts.scheme.lower()
    if scheme in ("postgres", "postgresql", "postgres+psycopg",
                  "postgresql+psycopg", "postgresql+psycopg2"):
        kind = "postgresql"
        driver = "postgresql+psycopg"
    elif scheme in ("mysql", "mysql+pymysql"):
        kind = "mysql"
        driver = "mysql+pymysql"
    else:
        raise DatasourceError(
            f"Unsupported database scheme {scheme!r} in {redact_url(spec)}. "
            "Supported: postgresql://, postgresql+psycopg://, mysql://, "
            "DuckDB file path, CSV/Parquet/JSON file or directory."
        )
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    schemas = [v for k, v in pairs if k == "schema"]
    if len(schemas) > 1 or (schemas and not schemas[0].strip()):
        raise DatasourceError("Specify one non-empty schema.")
    timeouts = [v for k, v in pairs if k == "connect_timeout"]
    if len(timeouts) > 1 or (timeouts and not timeouts[0].strip()):
        raise DatasourceError("Specify one positive connect_timeout.")
    schema = schemas[0] if schemas else None
    path = parts.path
    if schema is not None:
        validate_identifier(schema, "schema")
        if kind == "mysql":
            if any(c in schema for c in "/?#"):
                raise DatasourceError("Invalid MySQL database name.")
            path = "/" + schema
            schema = None
    query = urlencode([(k, v) for k, v in pairs if k != "schema"])
    url = urlunsplit((driver, parts.netloc, path, query, ""))
    return kind, url, schema


def parse_spec(spec: str, base_dir: Path | None = None) -> ConnectionSpec:
    """Parse a datasource string into a ConnectionSpec (light I/O for dirs)."""
    spec = spec.strip()
    if not spec:
        raise DatasourceError("Empty datasource spec.")
    if "://" in spec:
        if "***" in spec:
            raise DatasourceError("Cannot connect to a redacted datasource. Use an alias or --db.")
        try:
            kind, url, schema = _sql_url(spec)
        except ValueError as exc:
            raise DatasourceError("Invalid SQL datasource URL.") from exc
        return ConnectionSpec(
            kind=kind, original=spec, display=redact_url(spec), url=url, schema=schema
        )

    path = Path(spec)
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    suffix = path.suffix.lower()
    if not path.is_dir() and suffix in (".duckdb", ".db", ".ddb"):
        return ConnectionSpec(kind="duckdb", original=spec, display=str(path), path=path)
    if not path.is_dir() and suffix in FILE_EXTENSIONS:
        if not path.is_file():
            raise DatasourceError(f"File not found: {path}")
        return ConnectionSpec(kind="files", original=spec, display=str(path), files=[path])
    if path.is_dir():
        files = sorted(
            p for p in path.iterdir() if p.is_file() and p.suffix.lower() in FILE_EXTENSIONS
        )
        if not files:
            raise DatasourceError(f"No CSV/Parquet/JSON files found in {path}.")
        return ConnectionSpec(
            kind="files", original=spec, display=str(path), path=path, files=files,
        )
    implied = path.with_suffix(".duckdb")
    if implied.exists():
        return ConnectionSpec(
            kind="duckdb", original=spec, display=str(implied), path=implied
        )
    raise DatasourceError(
        f"Cannot resolve datasource {spec!r}: not a URL, and no matching "
        "DuckDB file or CSV/Parquet/JSON file/directory exists."
    )


# ---------------------------------------------------------------------------
# Registry (.dqdoctor.yml datasources section)


@dataclass
class Registry:
    datasources: dict[str, str] = field(default_factory=dict)
    default: str | None = None


def load_registry(path: Path, *, required: bool = False) -> Registry:
    from dqdoctor.storage import read_document

    if not path.exists():
        if required:
            raise DatasourceError(f"Config file not found: {path}")
        return Registry()
    try:
        data = read_document(path)
    except (OSError, ValueError) as exc:
        raise DatasourceError(f"Could not read config file: {path} ({type(exc).__name__})") from exc
    if data is None:
        return Registry()
    if not isinstance(data, dict):
        raise DatasourceError(f"Config file must contain a mapping: {path}")
    datasources = data.get("datasources", {})
    if not isinstance(datasources, dict):
        raise DatasourceError("'datasources' in config must be a name -> spec mapping.")
    for alias, spec in datasources.items():
        if not (isinstance(alias, str) and alias.strip() and isinstance(spec, str)
                and spec.strip()):
            raise DatasourceError("Datasource names and specs must be non-empty strings.")
    default = data.get("default")
    if default is not None and (not isinstance(default, str) or default not in datasources):
        raise DatasourceError("Config default must name a registered datasource.")
    return Registry(datasources=datasources, default=default)


def alias_spec(spec: str) -> str:
    """An explicit env:NAME reference injects a whole DSN, never shell text."""
    if not spec.startswith("env:"):
        return spec
    name = spec[4:]
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise DatasourceError("Invalid env:NAME datasource reference.")
    value = os.environ.get(name)
    if not value or not value.strip():
        raise DatasourceError(f"Datasource environment variable {name} is not set.")
    if "://" not in value:
        raise DatasourceError(f"{name} must contain a SQL datasource URL.")
    return value


# ---------------------------------------------------------------------------
# Connection: lifecycle, identifiers, session settings.


class Connection:
    """Backend-agnostic connection handle.

    Attributes used by ``dqdoctor.queries``: ``backend`` (duckdb /
    postgresql / mysql), ``source_kind`` (duckdb / files / postgresql /
    mysql), ``sql_schema`` (schema for postgresql; MySQL has no separate
    schema - ``?schema=`` selects the database in the URL itself), ``_raw``
    (the driver connection) and ``query_count`` (instrumentation).
    """

    def __init__(self, raw: Any, backend: str, source_kind: str | None = None,
                 sql_schema: str = "public"):
        self._raw = raw
        self.backend = backend
        self.source_kind = source_kind or backend
        self.sql_schema = sql_schema
        self.query_count = 0

    # -- Identifiers -------------------------------------------------------

    def quote_identifier(self, name: str, what: str = "identifier") -> str:
        """Quote a name for this backend, escaping the quote character.

        ``validate_identifier`` rejects control characters and double quotes;
        escaping here is defence in depth and makes CJK/hyphen/space names
        usable (0.7 supported them, an earlier 1.0 draft did not).
        """
        validate_identifier(name, what)
        if self.backend == "mysql":
            return "`" + name.replace("`", "``") + "`"
        return '"' + name.replace('"', '""') + '"'

    def quote_qualified(self, table: str, schema: str | None = None) -> str:
        parts = []
        if schema:
            parts.append(self.quote_identifier(schema, "schema name"))
        parts.append(self.quote_identifier(table, "table name"))
        return ".".join(parts)

    def table_ref(self, table: str) -> str:
        """Quoted table reference for this connection's scope."""
        if self.backend == "postgresql":
            return self.quote_qualified(table, self.sql_schema)
        return self.quote_identifier(table, "table name")

    # -- Session settings ---------------------------------------------------

    def enforce_read_only(self) -> None:
        """Session-level read-only enforcement for custom SQL rules."""
        if self.backend == "postgresql":
            self.query_count += 1
            self._raw.exec_driver_sql(
                "SELECT set_config('default_transaction_read_only', 'on', false)"
            )
        elif self.backend == "mysql":
            self.query_count += 1
            self._raw.exec_driver_sql("SET SESSION TRANSACTION READ ONLY")

    def set_statement_timeout(self, seconds: float) -> None:
        if seconds <= 0:
            return
        self.query_count += 1
        if self.backend == "postgresql":
            self._raw.exec_driver_sql(
                "SELECT set_config('statement_timeout', %s, true)",
                (str(max(1, int(seconds * 1000))),),
            )
        elif self.backend == "mysql":
            self._raw.exec_driver_sql(
                "SET SESSION max_execution_time = %s", (max(1, int(seconds * 1000)),)
            )
        # duckdb: the SQL-rule executor interrupts via a watchdog thread.

    def interrupt(self) -> None:
        if self.backend == "duckdb":
            try:
                self._raw.interrupt()
            except Exception:  # pragma: no cover - best effort
                pass

    def close(self) -> None:
        try:
            if self.backend != "duckdb":
                engine = self._raw.engine
                self._raw.close()
                engine.dispose()
            else:
                self._raw.close()
        except Exception:  # pragma: no cover
            pass


# ---------------------------------------------------------------------------
# Data sources


class DataSource:
    """A resolved datasource: opens connections and lists tables."""

    def __init__(self, spec: ConnectionSpec):
        self.spec = spec
        self.alias: str | None = None
        self.file_table: str | None = None
        if spec.kind in ("postgresql", "mysql"):
            try:
                import sqlalchemy  # noqa: F401

                self._sqlalchemy = True
            except ImportError as exc:
                raise DatasourceError(
                    "SQLAlchemy is required for PostgreSQL/MySQL. "
                    "Install with: pip install 'dq-doctor[sql]'"
                ) from exc

    @property
    def kind(self) -> str:
        return self.spec.kind

    def as_table(self, name: str) -> DataSource:
        """Bind a new single-file batch to its logical table in an existing contract."""
        if self.kind != "files" or self.spec.path or len(self.spec.files or []) != 1:
            raise DatasourceError("--as-table requires a single CSV, TSV, Parquet or JSON file.")
        ds = DataSource(self.spec)
        ds.alias = self.alias
        ds.file_table = validate_identifier(name, "logical table")
        return ds

    def file_state(self) -> dict:
        """Cheap guard against files being replaced while a check is in progress."""
        state = {}
        for path in self.spec.files or ():
            try:
                stat = path.stat()
            except OSError as exc:
                raise DatasourceError(f"File became unavailable during the check: {path}") from exc
            state[path] = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        return state

    def describe(self) -> str:
        """Redacted form, for display only (never persisted, never reconnected)."""
        return self.spec.display

    def safe_persistent_ref(self) -> str:
        """Datasource reference that is safe to write into a contract file.

        URL datasources **always** yield the redacted form - userinfo
        passwords and secret query parameters alike - and the real URL is
        supplied at check time via ``--db`` or an alias. Local paths are
        stored absolute: a contract that lives in another directory (or is
        moved) must still find its database.
        """
        if self.alias:
            return self.alias
        if self.spec.kind in ("postgresql", "mysql"):
            return redact_url(self.spec.original)
        if self.spec.path is not None:
            return str(self.spec.path.resolve())
        if self.spec.files:
            files = [f.resolve() for f in self.spec.files]
            # A single file must stay a single file: returning its parent
            # directory would silently widen the datasource (extra files,
            # different table names) the next time the contract is loaded.
            if len(files) == 1:
                return str(files[0])
            parents = {f.parent for f in files}
            if len(parents) == 1:
                return str(parents.pop())
        return self.spec.original

    def requires_secret_handling(self) -> bool:
        """True when the datasource embeds credentials anywhere in the URL."""
        if self.spec.kind not in ("postgresql", "mysql"):
            return False
        return redact_url(self.spec.original) != self.spec.original

    def open(self, read_only: bool = True) -> Connection:
        """Open a connection.

        DuckDB files are always opened with ``enable_external_access=false``:
        every table lives inside the file, so nothing legitimate needs file
        or network access, and it makes operator SQL unable to read paths via
        ``query_table``/``glob``/replacement scans. File datasources are the
        exception - their views re-read the file per query.
        """
        if self.spec.kind == "duckdb":
            path = self.spec.path
            if read_only and (path is None or not path.exists()):
                raise DatasourceError(
                    f"DuckDB database not found: {path}. "
                    "Create one with `dqdoctor demo` or point --db at an existing file."
                )
            import duckdb

            # DuckDB forbids opening the same file twice with different
            # configurations, so the restriction has to be decided once, at
            # open time. A DuckDB file needs no external access once attached:
            # every table is inside it. Blocking file/network access here means
            # operator SQL cannot escape via query_table/glob/replacement
            # scans even if the shape policy is bypassed.
            try:
                raw = duckdb.connect(
                    str(path),
                    read_only=read_only,
                    config={"enable_external_access": "false"},
                )
            except duckdb.Error as exc:
                raise DatasourceError(
                    f"Cannot open DuckDB file {path} ({type(exc).__name__})."
                ) from exc
            return Connection(raw, "duckdb")

        if self.spec.kind == "files":
            import duckdb

            raw = duckdb.connect(":memory:")
            con = Connection(raw, "duckdb", source_kind="files")
            try:
                names = register_file_views(raw, self.spec.files or [], self.file_table)
            except Exception as exc:
                raw.close()
                raise DatasourceError(
                    f"Cannot read file datasource {self.describe()} ({type(exc).__name__})."
                ) from exc
            con.query_count = len(names)
            # NOTE: external access must stay enabled here. DuckDB views over
            # CSV/Parquet re-read the file on every query, so disabling it
            # would block the datasource's own tables. SQL rules on file
            # sources are refused in the engine; see
            # docs/limitations.md.
            return con

        from sqlalchemy import create_engine
        from sqlalchemy.engine import make_url
        from sqlalchemy.exc import SQLAlchemyError

        connect_args: dict[str, Any] = {}
        # Read-only is a *request*, not a constant: `open(read_only=False)` is
        # used by fixtures and maintenance tooling, and hardcoding the session
        # flag made those connections read-only too (PostgreSQL then refused
        # even DROP TABLE IF EXISTS).
        if self.spec.kind == "postgresql" and read_only:
            connect_args["options"] = "-c default_transaction_read_only=on"
        # A default connect timeout: without one, an unreachable host hangs
        # until the OS TCP timeout (~2 minutes on Windows, longer elsewhere),
        # which stalls CI instead of failing fast. psycopg and PyMySQL both
        # accept ``connect_timeout``. An explicit ``?connect_timeout=`` in the
        # URL wins (passing both would collide in the DBAPI call), and
        # ``DQ_CONNECT_TIMEOUT`` overrides the default.
        if self.spec.kind == "postgresql" and self.spec.schema:
            validate_identifier(self.spec.schema, "schema")
        try:
            sql_url = make_url(self.spec.url)
        except (SQLAlchemyError, ValueError) as exc:
            raise DatasourceError("Invalid SQL datasource URL.") from exc
        url_timeout = sql_url.query.get("connect_timeout")
        timeout = url_timeout if url_timeout is not None else os.getenv("DQ_CONNECT_TIMEOUT", "10")
        try:
            seconds = int(timeout)
            if seconds <= 0:
                raise ValueError
        except (TypeError, ValueError) as exc:
            setting = "URL connect_timeout" if url_timeout is not None else "DQ_CONNECT_TIMEOUT"
            raise DatasourceError(f"{setting} must be a positive integer in seconds.") from exc
        if url_timeout is None:
            connect_args["connect_timeout"] = seconds
        engine = None
        try:
            options = {"isolation_level": "REPEATABLE READ"} if read_only else {}
            engine = create_engine(sql_url, connect_args=connect_args, **options)
            raw = engine.connect()
        except (SQLAlchemyError, ValueError, TypeError, ImportError, OverflowError, OSError) as exc:
            if engine is not None:
                engine.dispose()
            raise DatasourceError(
                f"Could not connect to {self.describe()} ({type(exc).__name__})."
            ) from exc
        con = Connection(raw, self.spec.kind, sql_schema=self.spec.schema or "public")
        try:
            if self.spec.kind == "mysql" and read_only:
                con.enforce_read_only()
            if self.spec.kind == "postgresql" and self.spec.schema:
                con.query_count += 1
                con._raw.exec_driver_sql(
                    "SELECT set_config('search_path', quote_ident(%s), false)",
                    (self.spec.schema,),
                )
        except SQLAlchemyError as exc:
            con.close()
            raise DatasourceError(
                f"Could not configure the session for {self.describe()} ({type(exc).__name__})."
            ) from exc
        return con

    def tables(self) -> list[str]:
        if self.spec.kind == "files":
            from dqdoctor.fileviews import unique_view_name

            if self.file_table:
                return [self.file_table]

            # Same collision resolution as register_file_views, so listed
            # names match the views that actually exist.
            names: list[str] = []
            taken: set[str] = set()
            for f in self.spec.files or []:
                name = unique_view_name(f, taken)
                taken.add(name)
                names.append(name)
            return names
        from dqdoctor import queries

        con = self.open(read_only=True)
        try:
            return queries.list_tables(con)
        finally:
            con.close()

    def columns(self, table: str) -> list[dict]:
        from dqdoctor import queries

        con = self.open(read_only=True)
        try:
            return queries.table_columns(con, table)
        finally:
            con.close()

    def dialect(self) -> dict:
        if self.spec.kind in ("duckdb", "files"):
            return {"regex": "duckdb"}
        if self.spec.kind == "postgresql":
            return {"regex": "postgresql"}
        return {"regex": "mysql"}


def resolve(
    spec: str,
    config_path: Path | None = None,
    base_dir: Path | None = None,
) -> DataSource:
    """Resolve a CLI/config datasource string (alias, URL, path, or default).

    An empty ``spec`` falls back to the registry's ``default`` alias, which
    is what makes `dqdoctor init` followed by `check --config` work.
    """
    registry = load_registry(
        config_path if config_path is not None else Path(".dqdoctor.yml"),
        required=config_path is not None,
    )
    if not spec and registry.default:
        spec = registry.default
    resolved = registry.datasources.get(spec, spec)
    if not resolved:
        available = ", ".join(sorted(registry.datasources)) or "none"
        raise DatasourceError(
            "Empty datasource spec: pass --db, or set 'default:' in the config "
            f"(registered aliases: {available})."
        )
    if spec in registry.datasources:
        directory = config_path.parent if config_path is not None else Path.cwd()
        ds = DataSource(parse_spec(alias_spec(resolved), base_dir=directory))
        ds.alias = spec
        return ds
    return DataSource(parse_spec(resolved, base_dir=base_dir))
