# Operating limits and deployment checklist

## Before a production rollout

- Start with a trusted reference. Review permitted categories, numeric ranges, time windows and expected parent keys. Run the approved contract against known good and known bad batches.
- Put reviewed contracts and baselines under explicit change control. Give CI a read-only account and a job deadline. Capture JSON and JUnit even on exit 1 or 2.
- Keep input batches immutable while checks run. Place reports in a separate directory. For parallel jobs use distinct output paths. Each file is replaced individually, so a run writing several reports is not a single filesystem transaction.
- Run integration tests only on disposable databases. The fixtures create and remove tables and exercise schema selection. See [contributor setup](../CONTRIBUTING.md).

## Scope and cost

Contract checks use all rows. A first-N exploration sample uses LIMIT without ORDER BY and may vary between reads. It does not supply a statistical estimate. Finding the full row count and checking independent relationships can still scan the source. For very large tables, expose a view containing only the batch that should be verified.

The profiler computes exact distinct counts in column groups. More columns, high cardinality and many custom rules increase CPU, memory or scan cost. Native collation, numeric coercion, regex dialect and date handling can differ between backends. Performance tests guard query counts and correctness. Establish throughput targets with your own data.

DuckDB databases are scoped to `main`. File sources use DuckDB's type and delimiter inference. Inferred types can change with content, especially all-null columns, numeric-looking strings and timestamps. When types must be stable, stage typed data or use Parquet. The file-change check compares identity, size and modification time on the selected inputs. It cannot detect all in-place edits or give files a transactional snapshot.

## Rule interpretation

- Null-sensitive checks are explicit. Single and composite uniqueness skip incomplete keys. A `foreign_key` check verifies membership, and a separate `unique` or `unique_combination` check on the parent verifies uniqueness.
- Inference looks for unambiguous compatible `*_id` references to nonempty parent keys. A plausible match can still be wrong. Pin reviewed links or turn off guesses. A new child value that cannot join to a pinned empty parent counts as an orphan.
- `schema` checks column names and reported types, including common SQL character lengths and decimal dimensions. It does not compare default expressions, indexes, all type modifiers, column order or enum members. Use an explicit `accepted_values` rule for a business enumeration.
- `freshness` evaluates the newest DATE or timestamp. Naive timestamps are local wall time. Ensure workers use the expected time zone and synchronized clocks. Future timestamps fail.
- A baseline compares rule definitions, counts and available scalar evidence. It does not record row identities. Two batches can have the same number of failures on different rows. Use separate baselines for unrelated datasets. Removing a rule is a contract change. Review it with `validate --against`.
- Scores summarize evaluated rules. An independent FK issue or execution error can block an otherwise high-scoring table. Integrations should inspect the exit code.

## Data exposure

Reports omit raw samples and enumerations. Text extrema and extrema classified as sensitive are fingerprinted. Statistical values, identifiers, table and column names, datasource paths, hosts, rule IDs and numeric SQL results can remain visible. Short fingerprints permit equality comparisons and are unsuitable for anonymizing low-entropy values.

PII detection uses a small set of observations and name hints. Both false positives and misses are possible. Review generated contracts and exports before sharing them. An approved enum, range or operator query can itself convey business data. The optional LLM helper receives column metadata, which may also be sensitive.

Use registered aliases with environment-provided SQL URLs. Restrict SQL permissions at the database. Operator SQL is trusted input with additional [guardrails](custom-sql-rules.md). File sources do not run operator SQL. The dashboard is a local report viewer without authentication. Keep it on loopback unless a separately secured service handles access. Keep MCP configuration files under trusted control.

## Integration boundaries

The repository workflow covers multiple Python versions, SQL services and installation from a wheel. Consult the [actual run history](https://github.com/pugyy/dq-doctor/actions/workflows/ci.yml) for the revision you deploy. Export mappings cover a subset of native rules. Check unmapped IDs and run the downstream tool in your project. Full Airflow scheduling, Spark/Deequ execution, managed database services and external LLM endpoints require environment-specific verification.
