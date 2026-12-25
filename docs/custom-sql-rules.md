# Custom SQL rules

Use a SQL rule for a business invariant that the built-in checks cannot express. Select a numeric aggregate and give it an explicit bound. The result and comparison message can appear in reports. Avoid selecting identifiers, secrets or row samples.

```yaml
version: 1
tables:
  orders:
    rules:
      - id: refunds_without_reference
        type: sql
        severity: high
        params:
          query: |
            SELECT COUNT(*) FROM orders
            WHERE status = 'refunded' AND refund_id IS NULL
          expect: {mode: lte, max: 0}
```

| Comparison | Example |
|---|---|
| Equality, the default | `{value: 0}` |
| Upper bound | `{mode: lte, max: 5}` |
| Lower bound | `{mode: gte, min: 100}` |
| Inclusive interval | `{mode: between, min: "1.25", max: "2.75"}` |

The contract must specify one valid expectation. A query returning no rows, multiple rows, multiple columns, NULL or a non-numeric result is an execution error. A valid number outside bounds is a quality failure. A v2 baseline records the side and size of the miss. A change of side or a larger miss does not qualify for the old exemption.

## Execution

- Use a single SELECT, a read-only WITH query or a scalar VALUES expression where supported by the backend. The shape check rejects common writes, multi-statement input and known external readers.
- Review SQL and use an account with only the required read permissions. The shape check cannot prove that a user-defined function, view or remote database is harmless. Treat the contract as trusted code.
- DuckDB databases open read-only with external access disabled. Filesystem-backed views require their source files to remain readable. Enabled SQL rules on a CSV, TSV, JSON or Parquet source produce an error. Load data into a DuckDB database first to use SQL.
- `--sql-timeout 30` sets a per-operator-query budget in seconds. DuckDB uses an interrupt, PostgreSQL a statement timeout, and MySQL a session time limit plus an interruption counter. The previous setting is restored. A scheduler timeout should cover slow connections, scans, locks, output writes and the full job.
- PostgreSQL uses savepoints so a failed operator query does not invalidate later rules. Errors still force exit 2.

```bash
dqdoctor validate --rules checks.yml
dqdoctor check --db warehouse --rules checks.yml --sql-timeout 15 --ci
```

Offline validation checks structure and policy. Run the contract on the intended backend to verify the dialect, permissions and actual scalar result.
