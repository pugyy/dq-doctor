# How a check runs

The CLI, Python gate runner and MCP tools use `CheckEngine.run`. Each adapter chooses a datasource, contract and scope, then renders the same result model.

```text
registry / CLI   → DataSource
YAML / JSON      → Contract    → CheckEngine.run → CheckOutcome
known failures   → Baseline                         ├─ run_summary / decide_exit
                                                    ├─ HTML / JSON / JUnit
                                                    └─ scheduler / MCP
```

## Execution

1. `storage` and `contract` reject duplicate keys, malformed rules and unknown settings. `validate` works without a live database. The fingerprint covers enabled table-scoped definitions.
2. `datasources` resolves the alias and creates one read-only connection. `queries.catalog` obtains scoped column metadata. SQL engines request repeatable reads. For local files, the engine compares file identity, size and modification times before and after a run.
3. `fkdeclared` and `fkcheck` build a relationship plan for the selected child tables. Declared keys take priority. Columns with an enabled manual `foreign_key` check do not get a second inferred relationship.
4. `profiling`, `aggregates` and `samples` compute exact counters in groups of up to 32 columns. DuckDB and PostgreSQL batch small enumerations. MySQL fetches individual typed sets. High-cardinality evidence shares a bounded window, with fallback reads for sparse columns.
5. `suggest` proposes checks during exploration. In contract mode, `rulecheck` reuses full profiles for null counts, single-column uniqueness, row counts, freshness and schema checks. Other rules use bound values, quoted identifiers and backend aggregate queries. `sqlpolicy` and `sqlexec` handle operator-authored SQL separately.
6. `scoring` calculates weighted scores. `baseline` classifies changes, preserving failed statuses. `decide_exit` applies execution errors first, qualifying rule failures second and independent relationship failures third.
7. `outputs` builds redacted JSON, self-contained HTML and JUnit XML. Writers replace each file only after a successful write. The combined JSON is the preferred input for downstream jobs.

File views read each selected path literally, including names such as `orders[1].csv`.
DuckDB's automatic Hive partition detection is disabled for these views. The schema
and values come from the file, so a directory named `status=paid` cannot supply or
replace a `status` column.

## Interpretation

| Status | Score | Gate |
|---|---|---|
| `pass` | Weighted success | No failure |
| `fail` | Weighted failure, even when known | Subject to policy and baseline |
| `skip` | Excluded | Explicitly disabled |
| `suggestion` | Excluded | Unverified |
| `error` | Excluded | Always exit 2 |

A table score summarizes its executed rules. Independently discovered foreign keys and PII findings have separate sections. Use `summary.exit_code` for automation.

## Extending the engine

Add a rule's shape in `rules.py` and its checker in `rulecheck.py`. Exercise it on empty, all-null, duplicate and out-of-contract batches. For a non-count measure, specify what makes one failure worse than another. Verify both the output and the exit code. An exporter without an equivalent must record the unsupported ID. See [export formats](exporters.md).
