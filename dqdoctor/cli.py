"""dq-doctor CLI: parameter handling and rendering only.

All execution lives in ``dqdoctor.engine.CheckEngine``. Exit codes:
0 = success or within gate policy, 1 = quality gate tripped,
2 = input/configuration/execution error.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import NoReturn

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from dqdoctor import __version__
from dqdoctor import baseline as baseline_mod
from dqdoctor import contract as contract_mod
from dqdoctor.contract import ContractError
from dqdoctor.datasources import (
    DataSource,
    DatasourceError,
)
from dqdoctor.datasources import (
    resolve as resolve_datasource,
)
from dqdoctor.engine import CheckEngine, decide_exit
from dqdoctor.models import CheckOutcome, GatePolicy, RuleSpec, RuleStatus
from dqdoctor.outputs import json_safe_profile, run_summary, write_html, write_json, write_junit
from dqdoctor.storage import atomic_write, check_paths

app = typer.Typer(
    name="dqdoctor",
    help="Profile tables, pin a data quality contract, gate new batches.",
    add_completion=False,
    no_args_is_help=True,
)
# emoji=False and markup-friendly defaults matter on Windows: Rich turns
# ``rule_id`` text like ``not_null:a`` into an emoji glyph (🅰), which a GBK
# console cannot encode - the CLI then crashes *after* a successful check and
# exits 1. Plain ASCII output is correct on every console.
console = Console(emoji=False, safe_box=True, highlight=False)

EXIT_OK, EXIT_GATE, EXIT_ERROR = 0, 1, 2


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"dq-doctor {__version__}")
        raise typer.Exit(EXIT_OK)


@app.callback()
def main(
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True,
        help="Show version and exit",
    ),
) -> None:
    """dq-doctor: one command to profile, contract and gate data quality."""


def _fail(msg: str, code: int = EXIT_ERROR) -> NoReturn:
    console.print(f"[red]Error:[/red] {escape(msg)}")
    raise typer.Exit(code)


def _safe_stem(name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", name).strip("._") or "table"
    return stem[:80]


def _multi_out(out: Path, table: str) -> Path:
    """Stable, collision-free per-table output path."""
    return out.with_name(f"{out.stem}_{_safe_stem(table)}{out.suffix}")


def _resolve_ds(
    db: str | None, config: Path | None, base_dir: Path | None = None
) -> DataSource:
    """Resolve --db / config default / contract datasource into a DataSource.

    ``resolve`` raises a descriptive DatasourceError (including the
    registered aliases) when nothing usable is available, so there is no
    separate pre-check here. ``base_dir`` makes relative paths resolve
    against the contract's directory rather than the process cwd.
    """
    try:
        return resolve_datasource(db or "", config_path=config, base_dir=base_dir)
    except DatasourceError as exc:
        _fail(str(exc))


def _guard(command):
    """Keep all command failures distinct from a quality rejection (exit 1)."""
    @wraps(command)
    def wrapped(*args, **kwargs):
        try:
            return command(*args, **kwargs)
        except typer.Exit:
            raise
        except (DatasourceError, ContractError, OSError, ImportError) as exc:
            _fail(str(exc))
        except Exception as exc:
            # DB drivers and validation libraries may include row values or DSNs.
            _fail(f"{command.__name__} failed ({type(exc).__name__}). Check input and options.")
    return wrapped


def _check_paths(outputs, ds=None, inputs=()):
    protected = list(inputs)
    if ds is not None:
        protected.extend([ds.spec.path, *(ds.spec.files or [])])
    protected.append(Path(".dqdoctor.yml"))
    try:
        check_paths(outputs, protected)
    except ValueError as exc:
        _fail(str(exc))


def _contract_source(db, config, rules, contract):
    if db is None and contract and contract.datasource:
        if "***" in contract.datasource:
            _fail("The contract records a redacted datasource. Pass --db or an alias.")
        return _resolve_ds(contract.datasource, config, base_dir=rules.parent)
    return _resolve_ds(db, config)


# ---------------------------------------------------------------------------
# demo / init


@app.command()
@_guard
def demo(
    output: str | None = typer.Option(None, "--output", "-o", help="Output DuckDB path"),
    dirty: bool = typer.Option(False, "--dirty", help="Demo data with intentional issues"),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing file"),
) -> None:
    """Create a demo DuckDB database (refuses to overwrite without --force)."""
    from dqdoctor.demo import create_demo_db, create_dirty_db

    db_path = Path(output) if output else Path("dirty.duckdb" if dirty else "demo.duckdb")
    if db_path.exists() and not force:
        _fail(
            f"{db_path} already exists. Pass --force to overwrite "
            "(the file is fully rebuilt in a temp sibling before replacing)."
        )
    creator = create_dirty_db if dirty else create_demo_db
    creator(str(db_path))
    console.print(f"[green]Demo database created:[/green] {db_path}")
    console.print(f"[dim]Next: dqdoctor check --db {db_path} --all-tables[/dim]")


@app.command()
@_guard
def doctor() -> None:
    """Check installation health: core deps, optional extras, package data."""
    import importlib
    import sys
    from importlib import metadata

    console.print(Panel(f"[bold]dq-doctor[/bold]  v{__version__}", border_style="blue",
                        expand=False))
    checks: list[tuple[str, bool, str, bool]] = []  # name, ok, detail, optional

    py = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 12)
    checks.append(("Python version", py_ok,
                   py + (" OK" if py_ok else " FAIL: dq-doctor needs 3.12+"), False))
    checks.append(("dq-doctor version", True, __version__, False))

    try:
        import duckdb

        checks.append(("DuckDB", True, duckdb.__version__, False))
    except ImportError:
        checks.append(("DuckDB", False, "not installed", False))

    root = Path(__file__).parent
    for label, folder, filenames in (
        ("Report template", "templates", ("report.html", "report.css", "report.js")),
        ("Demo SQL", "data", ("seed.sql", "dirty_seed.sql")),
    ):
        missing = [name for name in filenames if not (root / folder / name).is_file()]
        detail = f"Missing {', '.join(missing)}" if missing else "OK"
        checks.append((label, not missing, detail, False))
    for name, extra in (("sqlalchemy", "sql"), ("psycopg", "sql"),
                        ("pymysql", "sql"), ("openai", "llm"),
                        ("flask", "dashboard"), ("mcp", "mcp")):
        try:
            importlib.import_module(name)
            checks.append((name, True, metadata.version(name), True))
        except ImportError:
            checks.append((f"{name} [{extra}]", False, f"not installed "
                           f"(pip install 'dq-doctor[{extra}]')", True))

    table = Table()
    table.add_column("Check", style="bold")
    table.add_column("Status")
    table.add_column("Detail")
    core_ok = True
    for name, ok, detail, optional in checks:
        icon = ("[green]OK[/green]" if ok
                else "[yellow]--[/yellow]" if optional
                else "[red]MISS[/red]")
        if not ok and not optional:
            core_ok = False
        table.add_row(name, icon, detail)
    console.print(table)
    console.print("[green]All core checks passed.[/green]" if core_ok
                  else "[red]Some core checks failed.[/red]")
    if not core_ok:
        raise typer.Exit(EXIT_ERROR)


@app.command()
@_guard
def init(
    force: bool = typer.Option(False, "--force", help="Overwrite existing config"),
) -> None:
    """Create a .dqdoctor.yml with datasource aliases."""
    path = Path(".dqdoctor.yml")
    if path.exists() and not force:
        _fail(f"{path} already exists; pass --force to overwrite.")
    content = (
        "# dq-doctor configuration: named datasources\n"
        "datasources:\n"
        "  demo: demo.duckdb\n"
        "  # prod: env:WAREHOUSE_URL\n"
        "default: demo\n"
    )
    atomic_write(path, content)
    console.print("[green]Created .dqdoctor.yml[/green] with a 'demo' datasource alias.")


# ---------------------------------------------------------------------------
# tables / profile


@app.command()
@_guard
def tables(
    db: str | None = typer.Option(None, "--db", help="Datasource spec or alias"),
    config: Path | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """List tables in a datasource."""
    ds = _resolve_ds(db, config)
    t = Table(show_header=True, header_style="bold")
    t.add_column("#", style="dim", width=4)
    t.add_column("Table", style="bold")
    t.add_column("Columns", justify="right")
    con = ds.open()
    try:
        from dqdoctor.queries import catalog

        for i, (name, columns) in enumerate(catalog(con).items(), 1):
            t.add_row(str(i), escape(name), str(len(columns)))
    finally:
        con.close()
    console.print(t)


@app.command()
@_guard
def profile(
    db: str | None = typer.Option(None, "--db", help="Datasource spec or alias"),
    table: str = typer.Option(..., "--table", help="Table name"),
    sample_rows: int | None = typer.Option(
        None, "--sample-rows", min=1, help="Profile the first N rows returned by the engine"
    ),
    out: Path | None = typer.Option(None, "--out", help="Save profile JSON (redacted)"),
    config: Path | None = typer.Option(None, "--config", help="Datasource aliases"),
) -> None:
    """Profile one table (batched aggregates + PII evidence)."""
    ds = _resolve_ds(db, config)
    if out:
        _check_paths([out], ds, [config])
    con = ds.open()
    try:
        from dqdoctor.profiling import profile_table

        result = profile_table(con, ds.describe(), table, sample_rows=sample_rows)
    except DatasourceError as exc:
        _fail(str(exc))
    except Exception as exc:
        _fail(f"profiling failed ({type(exc).__name__})")
    finally:
        con.close()
    t = Table(title=f"Profile: {escape(table)}")
    for header in ("Column", "Type", "Null%", "Distinct", "Semantic", "PII"):
        t.add_column(header)
    for col in result.columns:
        t.add_row(
            escape(col.name), escape(col.declared_type or col.dtype),
            f"{col.null_rate:.1%}", str(col.distinct_count),
            col.inferred_semantic_type, col.pii_type or "-",
        )
    console.print(t)
    if result.sampling.method == "sample":
        console.print(
            f"[yellow]sampled[/yellow]: {result.sampling.sample_size}/"
            f"{result.sampling.row_count} rows (first-N slice, not random)"
        )
    if out:
        payload = json_safe_profile(result)
        atomic_write(out, payload)
        console.print(f"[green]Profile saved:[/green] {out} (redacted)")


# ---------------------------------------------------------------------------
# check / rules-init


@app.command()
@_guard
def check(
    db: str | None = typer.Option(None, "--db", help="Datasource spec or alias"),
    table: str | None = typer.Option(None, "--table", help="Table to check"),
    all_tables: bool = typer.Option(False, "--all-tables", help="Check every table"),
    rules: Path | None = typer.Option(
        None, "--rules", help="1.0 contract file (pinned rules; no re-learning)"
    ),
    out: Path = typer.Option(Path("report.html"), "--out", help="HTML report path"),
    json_out: Path | None = typer.Option(None, "--json", help="JSON report path"),
    junit_out: Path | None = typer.Option(None, "--junit", help="JUnit XML path"),
    ci: bool = typer.Option(False, "--ci", help="Apply gate and exit codes"),
    as_table: str | None = typer.Option(
        None, "--as-table", help="Bind one file to a logical contract table name"
    ),
    no_html: bool = typer.Option(False, "--no-html", help="Skip HTML output"),
    no_split: bool = typer.Option(False, "--no-split", help="Only write combined reports"),
    no_heuristic_fk: bool = typer.Option(
        False, "--no-heuristic-fk", help="Only check declared foreign keys"
    ),
    max_failures: int = typer.Option(0, "--max-failures", min=0, help="Gate: allowed failures"),
    fail_on: str = typer.Option(
        "low", "--fail-on", help="Gate: trip on failures at this severity or higher"
    ),
    baseline: Path | None = typer.Option(None, "--baseline", help="Known-failure baseline"),
    sample_rows: int | None = typer.Option(None, "--sample-rows", min=1, help="Profiling sampling"),
    sql_timeout: float = typer.Option(
        30.0, "--sql-timeout", min=0.001, help="SQL rule timeout (s)"
    ),
    config: Path | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """Run a check.

    Without --rules this is explore mode: learned bounds appear as
    SUGGESTIONs, never as verified passes. With --rules the contract is
    executed as pinned; CI exit codes: 0 ok, 1 gate, 2 error.
    """
    if fail_on not in ("high", "medium", "low"):
        _fail(f"--fail-on must be high/medium/low, got {fail_on!r}")
    contract = contract_mod.load_contract(rules) if rules else None
    ds = _contract_source(db, config, rules, contract)
    if as_table:
        if table or all_tables:
            _fail("--as-table replaces --table or --all-tables for one input file.")
        ds = ds.as_table(as_table)
        table = as_table
    base = None
    if baseline is not None:
        try:
            base = baseline_mod.load_baseline(baseline)
        except (FileNotFoundError, ValueError) as exc:
            _fail(f"baseline: {exc}")
        if base is not None and not isinstance(base, baseline_mod.Baseline):
            _fail(f"baseline: unexpected content in {baseline}")

    if all_tables and table:
        _fail("Choose either --table or --all-tables.")
    if not all_tables and not table and not contract:
        _fail("--table or --all-tables is required in explore mode.")
    selected = None if all_tables else [table] if table else list(contract.tables)
    if contract and sample_rows is not None:
        console.print("[yellow]Contract check uses all rows. Ignoring --sample-rows.[/yellow]")

    policy = GatePolicy(max_failures=max_failures, fail_on=fail_on,
                        baseline_active=base is not None) if ci else None
    engine = CheckEngine(
        ds, sql_timeout=sql_timeout, include_heuristic_fk=not no_heuristic_fk,
    )
    try:
        outcome = engine.run(
            tables=selected,
            contract=contract, baseline=base,
            explore=contract is None,
            sample_rows=sample_rows, policy=policy,
        )
    except DatasourceError as exc:
        _fail(str(exc))

    _render_outcome(outcome, contract_mode=contract is not None)
    targets = []
    if not no_html:
        targets.extend(_report_targets(out, outcome, write_html, no_split))
    if json_out:
        targets.extend(_report_targets(json_out, outcome, write_json, no_split))
    if junit_out:
        targets.append((junit_out, write_junit, outcome))
    _check_paths([path for path, _, _ in targets], ds, [rules, baseline, config])
    for path, writer, report in targets:
        writer(report, path)
    if targets:
        main_paths = [str(p) for p, _, report in targets if report is outcome]
        console.print("Reports: " + ", ".join(main_paths), markup=False)
    summary = run_summary(outcome)
    console.print(
        f"Result: {summary['verdict']}  |  checked {summary['executed']} rules  |  "
        f"errors {summary['errors']}  |  baseline exemptions {summary['exempted']}"
    )
    if ci and summary["exit_code"] == EXIT_GATE:
        console.print(
            f"[red]CI gate tripped:[/red] {summary['participating_failures']} rule failure(s) "
            f"at or above '{fail_on}' (allowed {max_failures}), "
            f"{summary['orphan_relationships']} orphan relationship(s)."
        )
    raise typer.Exit(summary["exit_code"])


def _report_targets(out: Path, outcome: CheckOutcome, writer, no_split: bool):
    yield out, writer, outcome
    if no_split or len(outcome.tables) < 2:
        return
    used_names: set[str] = set()
    for table in outcome.tables:
        target = _multi_out(out, table.table_name)
        stem = target.stem
        sequence = 2
        while target.name.casefold() in used_names:
            target = target.with_name(f"{stem}_{sequence}{out.suffix}")
            sequence += 1
        used_names.add(target.name.casefold())
        sub = outcome.model_copy(update={"tables": [table], "fk_issues": [
            fk for fk in outcome.fk_issues if fk.from_table in (table.table_name, "*")
        ]})
        yield target, writer, sub


def _render_outcome(outcome: CheckOutcome, contract_mode: bool) -> None:
    mode = "contract" if contract_mode else "explore (suggestions, nothing verified)"
    console.print(Panel(f"mode: {mode}  datasource: {escape(outcome.datasource)}"))
    for table in outcome.tables:
        score = "n/a" if table.score is None else f"{table.score}/100"
        counts = {s: 0 for s in RuleStatus}
        for r in table.rule_results:
            counts[r.status] += 1
        console.print(
            f"  [bold]{escape(table.table_name)}[/bold]  score {score}  "
            f"[green]pass {counts[RuleStatus.PASS]}[/green]  "
            f"[red]fail {counts[RuleStatus.FAIL]}[/red]  "
            f"[yellow]skip {counts[RuleStatus.SKIP]}[/yellow]  "
            f"[cyan]suggest {counts[RuleStatus.SUGGESTION]}[/cyan]  "
            f"[magenta]error {counts[RuleStatus.ERROR]}[/magenta]"
        )
        for r in table.rule_results:
            style = {
                RuleStatus.PASS: "green", RuleStatus.FAIL: "red",
                RuleStatus.SKIP: "yellow", RuleStatus.SUGGESTION: "cyan",
                RuleStatus.ERROR: "magenta",
            }[r.status]
            exempt = " [dim](baseline-exempted)[/dim]" if r.exempted else ""
            if r.baseline_metric:
                exempt += f" ({r.baseline_change}, {r.baseline_metric}: "
                exempt += f"{r.baseline_value} -> {r.current_value})"
            elif r.baseline_change and (
                r.baseline_failed_count is None or r.rule_type in {"sql", "freshness"}
            ):
                exempt += f" ({r.baseline_change})"
            elif r.baseline_change:
                exempt += f" ({r.baseline_change}, before: {r.baseline_failed_count}, "
                exempt += f"now: {r.failed_count})"
            console.print(f"    [{style}]{r.status.value.upper()}[/{style}] "
                          f"{escape(r.rule_id)}: {escape(r.message)}{exempt}")
        for p in table.pii_findings:
            console.print(f"    [yellow]PII[/yellow] {escape(p.column)}: {p.pii_type} "
                          f"({p.sample_size} samples)")
    for fk in outcome.fk_issues:
        if fk.error:
            console.print(f"  [magenta]FK ERROR[/magenta] {fk.error}")
        elif fk.orphan_rows:
            console.print(
                f"  [red]ORPHAN[/red] {fk.from_table}.{fk.from_column} -> "
                f"{fk.to_table}.{fk.to_column}: {fk.orphan_rows}/{fk.total_rows} "
                f"({'declared' if fk.declared else 'heuristic'}) "
                f"{fk.baseline_change or ''}"
            )


@app.command()
@_guard
def validate(
    rules: Path = typer.Option(..., "--rules", help="Contract YAML or JSON"),
    against: Path | None = typer.Option(None, "--against", help="Compare enabled rules"),
    fail_on_change: bool = typer.Option(
        False, "--fail-on-change", help="Exit 1 on an enabled rule change"
    ),
) -> None:
    """Validate a contract offline without connecting to its datasource."""
    try:
        contract = contract_mod.load_contract(rules)
    except ContractError as exc:
        _fail(str(exc))
    if fail_on_change and not against:
        _fail("--fail-on-change requires --against.")
    specs = [r for table in contract.tables.values() for r in table.rules]
    enabled = sum(r.enabled for r in specs)
    if not enabled:
        _fail("Contract has no enabled rules.")
    console.print(
        f"[green]Valid contract[/green] v{contract.version} · {len(contract.tables)} tables · "
        f"{enabled} enabled · {len(specs) - enabled} disabled"
    )
    console.print(f"Contract fingerprint {contract.fingerprint()[:12]}")
    if against:
        old = contract_mod.load_contract(against)
        changes = contract_mod.compare_contracts(old, contract)
        for kind, identifiers in changes.items():
            for rule_id in identifiers:
                console.print(f"  {kind}  {rule_id}", markup=False)
        if not any(changes.values()):
            console.print("No enabled rule changes.")
        elif fail_on_change:
            raise typer.Exit(EXIT_GATE)


@app.command("rules-init")
@_guard
def rules_init(
    db: str | None = typer.Option(None, "--db", help="Datasource spec or alias"),
    table: str | None = typer.Option(
        None, "--table", help="Table name (use --all-tables for every table)"
    ),
    all_tables: bool = typer.Option(False, "--all-tables", help="Contract for every table"),
    out: Path = typer.Option(Path("contract.yml"), "--out", help="Contract output path"),
    config: Path | None = typer.Option(None, "--config", help="Datasource aliases"),
    pin_fks: bool = typer.Option(
        False, "--pin-fks", help="Include inferred relationships as editable foreign_key rules"
    ),
    strict_schema: bool = typer.Option(
        False, "--strict-schema", help="Pin exact column names and backend type names"
    ),
    force: bool = typer.Option(False, "--force", help="Replace an existing contract"),
) -> None:
    """Generate an editable 1.0 contract from current (reference) data."""
    if bool(table) == all_tables:
        _fail("Choose either --table or --all-tables.")
    ds = _resolve_ds(db, config)
    _check_paths([out], ds, [config])
    if out.exists() and not force:
        _fail(f"{out} already exists. Use --force to replace it.")
    engine = CheckEngine(ds, include_heuristic_fk=pin_fks)
    outcome = engine.run(tables=None if all_tables else [table], explore=True)
    if decide_exit(outcome, None) == EXIT_ERROR:
        _render_outcome(outcome, contract_mode=False)
        _fail("Cannot generate a contract from an incomplete profile.")
    specs = {}
    from dqdoctor.suggest import suggest_for_table, table_scoped

    for tc in outcome.tables:
        suggestions = suggest_for_table(tc.profile)
        if strict_schema or not suggestions:
            suggestions.insert(0, RuleSpec(
                id="schema:*", type="schema", severity="high",
                params={
                    "columns": {
                        c.name: (c.declared_type or c.dtype) if strict_schema else "*"
                        for c in tc.profile.columns
                    },
                    "allow_extra": not strict_schema,
                },
                reason="Pin the reference columns.",
            ))
        if pin_fks:
            for fk in tc.fk_issues:
                if not fk.declared and fk.from_table == tc.table_name:
                    suggestions.append(RuleSpec(
                        id=f"foreign_key:{fk.from_column}", type="foreign_key", severity="high",
                        params={"columns": [fk.from_column], "to_table": fk.to_table,
                                "to_columns": [fk.to_column]},
                        reason="Inferred from a unique reference key. Review before enforcing.",
                    ))
        specs[tc.table_name] = [table_scoped(s, tc.table_name) for s in suggestions]
    contract = contract_mod.build_contract(
        # Never persist credentials: URL datasources are stored redacted and
        # supplied at check time via --db or an alias; file datasources carry
        # no secrets and stay usable as-is.
        [tc.profile for tc in outcome.tables], specs,
        datasource=ds.safe_persistent_ref(),
    )
    contract_mod.save_contract(contract, out)
    total = sum(len(v) for v in specs.values())
    console.print(f"[green]Contract written:[/green] {out} ({total} rules, "
                  f"{len(specs)} table(s))")
    if ds.requires_secret_handling() and not ds.alias:
        console.print(
            "[yellow]Note:[/yellow] this datasource embeds credentials, so the "
            "contract stores the redacted form only. Pass the real URL at check "
            "time (`--db`), or register an alias in .dqdoctor.yml and use it."
        )
        console.print(f"[dim]Next: dqdoctor check --db <your-url> --all-tables "
                      f"--rules {out} --ci[/dim]")
    else:
        console.print(f"[dim]Next: dqdoctor check --rules {out} "
                      f"--ci  (the contract records the datasource)[/dim]")


# ---------------------------------------------------------------------------
# baseline


@app.command()
@_guard
def baseline(
    action: str = typer.Argument(..., help="capture | help"),
    db: str | None = typer.Option(None, "--db", help="Datasource spec or alias"),
    rules: Path | None = typer.Option(None, "--rules", help="Contract file"),
    all_tables: bool = typer.Option(False, "--all-tables", help="Capture across all tables"),
    config: Path | None = typer.Option(None, "--config", help="Datasource aliases"),
    force: bool = typer.Option(False, "--force", help="Replace an existing baseline"),
    no_heuristic_fk: bool = typer.Option(False, "--no-heuristic-fk"),
    out: Path = typer.Option(Path("baseline.json"), "--out", help="Baseline output"),
) -> None:
    """Capture current failures as the known-failure baseline."""
    if action != "capture":
        _fail("usage: dqdoctor baseline capture --db ... --rules ...")
    contract = contract_mod.load_contract(rules) if rules else None
    ds = _contract_source(db, config, rules, contract)
    _check_paths([out], ds, [config, rules])
    if out.exists() and not force:
        _fail(f"{out} already exists. Use --force to replace it.")
    engine = CheckEngine(ds, include_heuristic_fk=not no_heuristic_fk)
    outcome = engine.run(
        tables=None if all_tables or contract is None else list(contract.tables),
        contract=contract, explore=contract is None,
    )
    if decide_exit(outcome, None) == EXIT_ERROR:
        _render_outcome(outcome, contract_mode=contract is not None)
        _fail("Cannot capture a baseline for a run with execution errors.")
    base = baseline_mod.capture(outcome, datetime.now(UTC).isoformat())
    baseline_mod.save_baseline(base, out)
    console.print(f"[green]Baseline captured:[/green] {out} "
                  f"({len(base.entries)} known rule failures, "
                  f"{len(base.fk_entries)} failing FK pairs)")


# ---------------------------------------------------------------------------
# migrate / export / drift / mcp / serve


@app.command()
@_guard
def migrate(
    legacy: Path = typer.Option(..., "--in", help="Legacy 0.7 rules.yml or .dqdoctor.yml"),
    out: Path = typer.Option(Path("contract.yml"), "--out", help="1.0 contract output"),
    force: bool = typer.Option(False, "--force", help="Replace an existing contract"),
) -> None:
    """One-time migration of a 0.7 rules file or config into a 1.0 contract."""
    _check_paths([out], inputs=[legacy])
    if out.exists() and not force:
        _fail(f"{out} already exists. Use --force to replace it.")
    try:
        contract = contract_mod.migrate_legacy(legacy)
    except ContractError as exc:
        _fail(str(exc))
    contract_mod.save_contract(contract, out)
    total = sum(len(tr.rules) for tr in contract.tables.values())
    console.print(f"[green]Migrated:[/green] {legacy} -> {out} ({total} rules)")


@app.command()
@_guard
def export(
    rules: Path = typer.Option(..., "--rules", help="1.0 contract file"),
    fmt: str = typer.Option(..., "--format", help="dbt | gx | soda | deequ | markdown"),
    out: Path = typer.Option(..., "--out", help="Output file"),
) -> None:
    """Export a contract (preserving overrides/disables/params)."""
    from dqdoctor.exporters import dbt, deequ, gx, markdown, soda

    try:
        contract = contract_mod.load_contract(rules)
    except ContractError as exc:
        _fail(str(exc))
    exporters = {
        "dbt": dbt.save, "gx": gx.save, "soda": soda.save,
        "deequ": deequ.save, "markdown": markdown.save,
    }
    if fmt not in exporters:
        _fail(f"Unknown format {fmt!r}; choose from {', '.join(exporters)}")
    _check_paths([out], inputs=[rules])
    path = exporters[fmt](contract, out)
    console.print(f"[green]Exported {fmt}:[/green] {path}")


@app.command()
@_guard
def drift(
    old: Path = typer.Option(..., "--old", help="Old profile JSON"),
    new: Path = typer.Option(..., "--new", help="New profile JSON"),
) -> None:
    """Compare two saved profiles."""
    from dqdoctor.drift import compare_profiles, load_profile

    try:
        result = compare_profiles(load_profile(old), load_profile(new))
    except Exception as exc:
        _fail(f"Cannot read drift profiles ({type(exc).__name__}).")
    if "cannot compare" in result.summary:
        _fail(result.summary)
    console.print(f"[bold]{result.summary}[/bold]")
    for d in result.drifts:
        color = {"high": "red", "medium": "yellow", "low": "green"}[d.severity]
        console.print(f"  [{color}]{d.severity.upper()}[/{color}] "
                      f"{d.column}.{d.metric}: {d.change}")


@app.command()
@_guard
def mcp(
    config: Path | None = typer.Option(None, "--config", help="Config file path"),
) -> None:
    """Run a stdio MCP server (tools: list/profile/check/summary)."""
    try:
        from dqdoctor.mcp_server import serve
    except ImportError as exc:
        _fail(f"MCP extra missing: {exc} (pip install 'dq-doctor[mcp]')")
    serve(config)


@app.command()
@_guard
def serve(
    report: Path = typer.Option(..., "--report", help="JSON report to serve"),
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8501, "--port"),
) -> None:
    """Serve an existing JSON report as a read-only web page."""
    from dqdoctor.dashboard import run_dashboard

    run_dashboard(report, host=host, port=port)


if __name__ == "__main__":
    app()
