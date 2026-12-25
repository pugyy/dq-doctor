# Upgrading to dq-doctor 1.1

## From 1.0.x

The contract remains `version: 1`, baseline files remain version 2, and the JSON report and score versions remain `"1.0"`. Reports now include a run summary, elapsed time, enabled contract fingerprint, policy when applicable, and baseline changes. Readers should tolerate additive fields.

1. Run `dqdoctor validate --rules contract.yml`. Duplicate keys, unknown settings, ambiguous rule IDs and invalid enabled checks now fail early. Keep unfinished checks in the contract with `enabled: false`.
2. Run `dqdoctor check --rules contract.yml --ci --no-split --json current.json` against a reviewed batch. A missing column, an unsupported freshness type, or an enabled custom SQL rule against a file source is an error. A scope with no enabled rules is an error.
3. Review the combined report. The requested HTML and JSON paths now exist for multi-table runs. Per-table companions are still written unless `--no-split` is used. JUnit includes independent FK checks and marks exempt or tolerated failures as skipped.
4. Reassess accepted failures. Old v2 baselines still load. Where a previous SQL, freshness or schema entry lacks sufficient comparison evidence, it cannot exempt a failure. Re-capture only after review. Version 1 baselines must be replaced.
5. Generate a candidate contract separately if desired. Compare it with the approved one before changing any job.

```bash
dqdoctor rules-init --db reference.duckdb --all-tables --strict-schema --pin-fks --out proposed.yml
dqdoctor validate --rules proposed.yml --against contract.yml
```

Existing contracts do not gain new checks automatically. New contracts from nonempty references include a minimum row count. Identifier ranges are no longer inferred from a reference batch. `--strict-schema` and `--pin-fks` are opt-in. A pinned relationship has a rule ID and follows severity policy. Review any independent FK exemptions before moving that relationship into the contract.

## From 0.7

Use the migration command once per file. Give each conversion its own output path.

```bash
dqdoctor migrate --in rules.yml --out converted.yml
dqdoctor migrate --in legacy-config.yml --out settings.yml
dqdoctor validate --rules converted.yml
dqdoctor check --db reference.duckdb --rules converted.yml --ci
```

- A single-table rules file without a table name receives `TABLE_NAME`. Replace it with the real name. Counter suffixes are removed when doing so keeps distinct IDs. IDs become table scoped on load.
- SQL and freshness overrides from a legacy config are converted to explicit rules. Matching severity and disabled switches apply to the converted entries. A bare disabled type affects matching rules. Legacy settings alone cannot reconstruct every rule learned from data. Merge your reviewed overrides into a newly generated reference contract.
- Check the migrated datasource. Use an alias if it contained credentials. Move relative paths with their contract or update them explicitly.
- `.dqdoctor.yml` is now a registry. See [configuration](config.md). Generate a reference with `rules-init` and run checks with `--rules`. Exploration suggestions never count as passes.
- `unique` evaluates non-null values. Add `not_null` for required IDs. An empty table may satisfy column rules, so add `row_count` when data must exist.
- Use `profile --out` for a single profile, `drift --old --new` to compare two saved profiles and `serve --report` to read an existing JSON check report. The LLM helper is optional and separate from checks.

## Exit codes

`0` indicates completion within policy or an inactive quality gate. `1` means a quality gate or explicit contract-diff policy failed. `2` means the input or execution was incomplete, with or without `--ci`. Never treat `2` as an accepted data exception.
