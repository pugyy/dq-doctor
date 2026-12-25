# Configuration

The registry names data sources. The contract defines checks. The baseline records approved failures. Keep those three files separate.

```yaml
# .dqdoctor.yml
datasources:
  local: warehouse.duckdb
  incoming: batches/ready/
  reporting: env:REPORTING_DATABASE_URL
default: local
```

`dqdoctor init` writes a starter registry in the current directory. Pass `--config /path/to/registry.yml` to select a different file. An explicitly selected file must exist. The default must name an existing alias.

## Which data gets checked

1. `--db` selects a registered alias, direct SQL URL, local database file, single data file or directory.
2. With no `--db`, contract checks and baseline capture use the contract's `datasource` when present.
3. Otherwise the registry default applies. Missing configuration produces exit 2.

An alias resolves a relative path from the registry's directory. A direct relative path in a contract resolves from the contract's directory. Direct paths on the command line use the process working directory. Generated contracts store an alias when one was supplied, an absolute local path otherwise, or a redacted SQL URL.

`env:NAME` is supported as a registry value for an entire SQL URL. Arbitrary shell expressions and partial substitutions are not evaluated. Keep credentials out of shell history, task templates and version control. A masked contract URL requires a fresh `--db` or an alias. See [SQL backends](postgres-mysql.md).

## File batches

```bash
dqdoctor tables --db incoming
dqdoctor rules-init --db incoming --table orders --out orders.yml --strict-schema
dqdoctor check --db daily/orders_0421.parquet --as-table orders --rules orders.yml --ci
```

A directory is scanned one level deep. CSV, TSV, Parquet, PQ, JSON, JSONL and NDJSON files appear as independent views. Check the reported table names after adding files whose stems may collide. `--as-table` requires exactly one input file and replaces `--table` or `--all-tables`. For relationships between files, use a directory with stable names or load them into DuckDB.

For a contract run, omitting the table options selects contract tables. `--table` narrows the run. `--all-tables` includes the full catalog plus missing contract tables, which surface as errors. A selected scope must contain at least one enabled rule. Additional tables without rules have no quality score.

## MCP

Start with `dqdoctor mcp --config .dqdoctor.yml`. Tools accept aliases only. Keep the registry and reviewed YAML/JSON contract and baseline files in a dedicated directory. The service resolves the latter paths inside the registry directory. It never takes inline SQL. Anyone with permission to modify these files can change what the service runs.

```json
{
  "datasource": "reporting",
  "table": "orders",
  "rules_path": "checks.yml",
  "baseline_path": "accepted.json",
  "fail_on": "medium",
  "max_failures": 0,
  "include_heuristic_fk": false
}
```

Pass these arguments to `get_summary` for a compact verdict or `run_check` for the full report. Read `summary.exit_code` for the gate decision. A successful MCP request can return a blocked or incomplete check.
