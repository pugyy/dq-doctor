"""Minimal stdio MCP server for dq-doctor.

Tools: ``list_datasets``, ``profile_table``, ``run_check``, ``get_summary``.
All tools reuse :class:`dqdoctor.engine.CheckEngine` - the same code path
as the CLI. stdout is reserved for the MCP protocol; logs go to stderr.
Datasources come from the startup config (.dqdoctor.yml) or its registry
aliases - never free-form URLs from callers.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger("dqdoctor.mcp")
logger.addHandler(logging.StreamHandler(sys.stderr))


def _config_path(config: Path | None) -> Path:
    return Path(config) if config else Path(".dqdoctor.yml")


def _resolve(name: str, config: Path | None):
    from dqdoctor.datasources import (
        DataSource,
        DatasourceError,
        alias_spec,
        load_registry,
        parse_spec,
    )

    path = _config_path(config)
    registry = load_registry(path)
    spec = registry.datasources.get(name)
    if spec is None:
        raise DatasourceError(
            "Unknown datasource alias. Use list_datasets to find available aliases."
        )
    return DataSource(parse_spec(alias_spec(spec), base_dir=path.parent))


def _contract_file(name: str, config: Path | None) -> Path:
    root = _config_path(config).resolve().parent
    path = (root / name).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() not in {".yml", ".yaml", ".json"}:
        raise ValueError("Choose a contract file under the MCP configuration directory.")
    return path


def _check(
    datasource, table, all_tables, rules_path, config, *,
    baseline_path=None, max_failures=0, fail_on="low", include_heuristic_fk=True,
):
    from dqdoctor.baseline import load_baseline
    from dqdoctor.contract import load_contract
    from dqdoctor.engine import CheckEngine
    from dqdoctor.models import GatePolicy

    if (table and all_tables is True) or (not table and all_tables is False):
        raise ValueError("Specify one table or request all tables.")
    ds = _resolve(datasource, config)
    contract = load_contract(_contract_file(rules_path, config)) if rules_path else None
    if not contract and (baseline_path or max_failures or fail_on != "low"):
        raise ValueError("Provide rules_path when using a gate policy.")
    baseline = load_baseline(_contract_file(baseline_path, config)) if baseline_path else None
    policy = GatePolicy(max_failures=max_failures, fail_on=fail_on) if contract else None
    selected = [table] if table else None
    if not table and contract and not all_tables:
        selected = list(contract.tables)
    return CheckEngine(ds, include_heuristic_fk=include_heuristic_fk).run(
        tables=selected, contract=contract, baseline=baseline, policy=policy,
    )


def serve(config: Path | None = None) -> None:
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise ImportError(
            "The MCP SDK is required. Install with: pip install 'dq-doctor[mcp]'"
        ) from exc

    from dqdoctor.datasources import load_registry

    load_registry(_config_path(config), required=True)
    mcp = FastMCP("dq-doctor")

    @mcp.tool()
    def list_datasets() -> dict[str, Any]:
        """List registered datasource aliases from the startup config."""
        from dqdoctor.datasources import load_registry

        registry = load_registry(_config_path(config), required=config is not None)
        return {
            "datasources": sorted(registry.datasources),
            "default": registry.default,
        }

    @mcp.tool()
    def profile_table(datasource: str, table: str) -> dict[str, Any]:
        """Profile one table: row count, per-column stats, PII evidence.

        Raw sample values are never returned; text min/max are redacted.
        """
        import json

        from dqdoctor.outputs import json_safe_profile
        from dqdoctor.profiling import profile_table as _profile

        ds = _resolve(datasource, config)
        con = ds.open()
        try:
            result = _profile(con, ds.describe(), table)
        finally:
            con.close()
        return json.loads(json_safe_profile(result))

    @mcp.tool()
    def run_check(
        datasource: str,
        table: str | None = None,
        all_tables: bool | None = None,
        rules_path: str | None = None,
        baseline_path: str | None = None,
        max_failures: int = 0,
        fail_on: str = "low",
        include_heuristic_fk: bool = True,
    ) -> dict[str, Any]:
        """Run a check and return the full JSON outcome.

        Use YAML/JSON contract and baseline paths relative to the config directory.
        Without rules_path this is explore mode (suggestions only).
        """
        from dqdoctor.outputs import _redacted_payload

        outcome = _check(
            datasource, table, all_tables, rules_path, config, baseline_path=baseline_path,
            max_failures=max_failures, fail_on=fail_on, include_heuristic_fk=include_heuristic_fk,
        )
        return _redacted_payload(outcome)

    @mcp.tool()
    def get_summary(
        datasource: str,
        table: str,
        rules_path: str | None = None,
        baseline_path: str | None = None,
        max_failures: int = 0,
        fail_on: str = "low",
        include_heuristic_fk: bool = True,
    ) -> dict[str, Any]:
        """One-table summary: score, status counts, PII list."""
        from dqdoctor.outputs import run_summary

        outcome = _check(
            datasource, table, False, rules_path, config, baseline_path=baseline_path,
            max_failures=max_failures, fail_on=fail_on, include_heuristic_fk=include_heuristic_fk,
        )
        t = outcome.tables[0]
        counts: dict[str, int] = {}
        for r in t.rule_results:
            counts[r.status.value] = counts.get(r.status.value, 0) + 1
        return {
            "table": t.table_name,
            "contract_fingerprint": outcome.contract_fingerprint,
            "open_rules": [r.rule_id for r in outcome.non_exempt_failures],
            "rule_errors": [r.rule_id for r in outcome.rule_errors],
            "score": t.score,
            "rule_counts": counts,
            "summary": run_summary(outcome),
            "pii": [p.model_dump() for p in t.pii_findings],
        }

    logger.info("starting dq-doctor MCP server (stdio)")
    mcp.run()
