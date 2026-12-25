# Exporting reviewed rules

Exports start from a versioned contract and never connect to a database. Runnable formats use enabled rules. The Markdown dictionary also lists disabled rules. Each target has its own semantics and coverage, so keep the original contract as the source of truth for the native gate.

```bash
dqdoctor export --rules contract.yml --format dbt --out schema.yml
dqdoctor export --rules contract.yml --format gx --out suite.json
dqdoctor export --rules contract.yml --format soda --out checks.yml
dqdoctor export --rules contract.yml --format deequ --out deequ.json
dqdoctor export --rules contract.yml --format markdown --out dictionary.md
```

| Rule | dbt | GX | SodaCL | Deequ mapping |
|---|---|---|---|---|
| `not_null`, `unique`, `accepted_values` | Yes | Yes | Yes | Yes |
| `range` | dbt-utils | Yes | Yes | Yes |
| `row_count` | — | Yes | Yes | Yes |
| `regex` | — | Yes | — | Yes |
| `freshness` | — | — | Yes | — |
| `foreign_key` | Single-column links with simple identifiers | — | — | — |
| `null_rate`, `unique_combination`, `schema`, `cross_field`, `sql` | — | — | — | — |

- **dbt** targets 1.10.5+ using `data_tests` with nested `arguments`. Place the file under a model path and make sure model and table names match. For a pinned single-column relationship the target must resolve through `ref()`. Install `dbt-utils` for `expression_is_true` range tests. Run `dbt parse` and `dbt test` in your own project.
- **Great Expectations** emits a JSON object with one entry per table in `suites`. Pass an entry to `gx.ExpectationSuite(**entry)` in GX 1.x, then validate against the corresponding batch.
- **SodaCL** emits check lists for each table with at least one mapped check. Configure the Soda datasource independently. A Soda freshness check can have different timezone and future-date behavior.
- **Deequ** is a mapping for a pydeequ integration script. It carries dataset names, selected constraint names, keyword arguments and rule IDs. A Spark runner is required to interpret the mapping.
- **Markdown** includes the contract parameters, including any business constants and custom SQL. Review the file before sharing it outside your team.

The exporters add a separate non-null condition for `accepted_values` with `null_policy: fail`. Unmapped rules appear in YAML comments or `unmapped_rule_ids` metadata. Review these before switching a job to a downstream runner. Gate policies, baseline exemptions, inferred relationships, scoring and permissions remain outside the exported checks.
