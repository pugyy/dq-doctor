"""Shared gate entry point for schedulers (Airflow, Prefect, cron, MCP).

Wraps the engine with the same semantics as the CLI:
- gate trip -> ``QualityGateError`` (CLI exit 1)
- input/config/execution error -> ``RunnerError`` (CLI exit 2)
- success -> per-table summary dict (CLI exit 0)

Kept free of framework imports so any scheduler adapter can delegate here.
"""
from __future__ import annotations

from pathlib import Path


class QualityGateError(RuntimeError):
    """The quality gate tripped (CLI equivalent: exit 1)."""


class RunnerError(RuntimeError):
    """Input, configuration or execution error (CLI equivalent: exit 2)."""


def run_gate(
    source: str,
    table_name: str | None = None,
    all_tables: bool = False,
    rules_path: str | None = None,
    baseline_path: str | None = None,
    max_failures: int = 0,
    fail_on: str = "low",
    out_path: str = "report.json",
    *,
    config_path: str | None = None,
    as_table: str | None = None,
    include_heuristic_fk: bool = True,
    sql_timeout: float = 30.0,
) -> dict:
    """Run a contract check and enforce the gate; returns a per-table summary.

    ``baseline_path`` gives schedulers the same known-failure exemption the
    CLI has. Without it, a legacy datasource with pre-existing orphan rows
    would fail forever on Airflow/MCP even though `dqdoctor check --baseline`
    passes.
    """
    from dqdoctor import baseline as baseline_mod
    from dqdoctor.contract import ContractError, load_contract
    from dqdoctor.datasources import DatasourceError
    from dqdoctor.datasources import resolve as resolve_ds
    from dqdoctor.engine import CheckEngine
    from dqdoctor.models import GatePolicy
    from dqdoctor.outputs import run_summary, write_json
    from dqdoctor.storage import check_paths

    if as_table:
        if table_name or all_tables:
            raise RunnerError("as_table replaces table_name or all_tables.")
        table_name = as_table
    if table_name and all_tables:
        raise RunnerError("Choose one of table_name or all_tables")
    if not table_name and not all_tables and not rules_path:
        raise RunnerError("Either table_name or all_tables must be set in explore mode")
    try:
        contract = load_contract(Path(rules_path)) if rules_path else None
        baseline = baseline_mod.load_baseline(Path(baseline_path)) if baseline_path else None
        tables = None
        if table_name:
            tables = [table_name]
        elif not all_tables and contract:
            tables = list(contract.tables)
        config = Path(config_path) if config_path else None
        ds = resolve_ds(source, config_path=config)
        if as_table:
            ds = ds.as_table(as_table)
        check_paths([Path(out_path)], [
            ds.spec.path, *(ds.spec.files or []), config or Path(".dqdoctor.yml"),
            Path(rules_path) if rules_path else None,
            Path(baseline_path) if baseline_path else None,
        ])
        engine = CheckEngine(
            ds, include_heuristic_fk=include_heuristic_fk, sql_timeout=sql_timeout,
        )
        policy = GatePolicy(max_failures=max_failures, fail_on=fail_on)
        outcome = engine.run(
            tables=tables, contract=contract, baseline=baseline, policy=policy,
        )
        write_json(outcome, Path(out_path))
    except (ContractError, DatasourceError, OSError, ValueError) as exc:
        raise RunnerError(str(exc)) from exc
    except Exception as exc:
        raise RunnerError(f"Check execution failed ({type(exc).__name__})") from exc

    stats = run_summary(outcome)
    if stats["exit_code"] == 2:
        raise RunnerError(f"execution error ({stats['errors']} rule or relationship errors)")
    if stats["exit_code"] == 1:
        raise QualityGateError(
            f"{stats['participating_failures']} counted rule failure(s), "
            f"{stats['orphan_relationships']} orphan relationship(s) "
            f"(max-failures={max_failures}, fail-on={fail_on})"
        )
    return summarize(outcome)


def summarize(outcome) -> dict:
    """Per-table score / pass / fail counts."""
    summary = {}
    for table in outcome.tables:
        passed = 0
        failed = 0
        for result in table.rule_results:
            if result.status.value == "pass":
                passed += 1
            elif result.status.value == "fail":
                failed += 1
        summary[table.table_name] = {
            "score": table.score, "passed": passed, "failed": failed,
        }
    return summary


# ---------------------------------------------------------------------------
# Airflow adapter (optional dependency; import-safe without Airflow).
#


def _base_operator():
    try:
        try:
            from airflow.sdk import BaseOperator
        except ImportError:
            from airflow.models import BaseOperator

        return BaseOperator
    except ImportError:
        return object


_BASE_OPERATOR = _base_operator()


class DQDoctorOperator(_BASE_OPERATOR):  # type: ignore[misc, valid-type]
    """Run dq-doctor checks as an Airflow task (all tables, then one gate)."""

    template_fields = (
        "source", "table_name", "out", "rules_path", "baseline_path", "as_table", "config_path"
    )

    def __init__(
        self,
        source: str,
        table_name=None,
        all_tables: bool = False,
        rules_path=None,
        baseline_path=None,
        max_failures: int = 0,
        fail_on: str = "low",
        out: str = "report.json",
        config_path: str | None = None,
        as_table: str | None = None,
        include_heuristic_fk: bool = True,
        sql_timeout: float = 30.0,
        **kwargs,
    ):
        if _BASE_OPERATOR is not object:
            kwargs.setdefault("task_id", "dq_doctor")
            super().__init__(**kwargs)
        self.source = source
        self.table_name = table_name
        self.all_tables = all_tables
        self.rules_path = rules_path
        self.baseline_path = baseline_path
        self.max_failures = max_failures
        self.fail_on = fail_on
        self.out = out
        self.config_path = config_path
        self.as_table = as_table
        self.include_heuristic_fk = include_heuristic_fk
        self.sql_timeout = sql_timeout

    def task_settings(self) -> dict:
        """Settings mapping for the shared gate runner."""
        return {
            "source": self.source,
            "table_name": self.table_name,
            "all_tables": self.all_tables,
            "rules_path": self.rules_path,
            "baseline_path": self.baseline_path,
            "max_failures": self.max_failures,
            "fail_on": self.fail_on,
            "out_path": self.out,
            "config_path": self.config_path,
            "as_table": self.as_table,
            "include_heuristic_fk": self.include_heuristic_fk,
            "sql_timeout": self.sql_timeout,
        }

    def _task_body(self, context=None) -> dict:
        return {"summary": run_gate(**self.task_settings())}

    # Airflow's task protocol looks up a callable named "execute". It must be
    # defined explicitly: BaseOperator defines its own ``execute`` and the
    # class MRO resolves before __getattr__, so exposing the body that way is
    # silently shadowed (an earlier version did exactly that).
    execute = _task_body

