# PostgreSQL and MySQL

Install with `python -m pip install ".[sql]"` from the checkout, or add `[sql]` to the path of a downloaded wheel. Use a dedicated read-only account with permission to read the required tables and relevant metadata. Configure TLS through the database driver for your deployment.

## Connection settings

```yaml
# .dqdoctor.yml
datasources:
  warehouse: env:WAREHOUSE_URL
  billing: env:BILLING_URL
```

Use a secret manager or job environment to provide the full URL. The following shapes show non-secret examples.

```text
postgresql://reader@db.example.org:5432/warehouse?schema=analytics&connect_timeout=5
mysql+pymysql://reader@db.example.org:3306/billing?connect_timeout=5
```

```bash
dqdoctor tables --db warehouse
dqdoctor rules-init --db warehouse --table orders --strict-schema --out orders.yml
dqdoctor validate --rules orders.yml
dqdoctor check --db warehouse --rules orders.yml --ci --no-split --json report.json
```

| Feature | PostgreSQL | MySQL |
|---|---|---|
| Driver | SQLAlchemy + psycopg 3 | SQLAlchemy + PyMySQL |
| Scope | `public` by default. `schema` sets metadata scope and search path | URL database. `schema` replaces the database path |
| Session | Read-only with repeatable reads | Session read-only with repeatable reads on transactional tables |
| Custom SQL limit | `statement_timeout` | `max_execution_time` and session interruption counter |
| Regex | PostgreSQL operators | `REGEXP_LIKE` |
| Declared keys | `pg_catalog` with positional source and target mapping | `information_schema.key_column_usage` |

The client accepts `postgres://`, `postgresql://` and the explicitly supported driver-qualified PostgreSQL forms. They normalize to `postgresql+psycopg`. MySQL accepts `mysql://` and `mysql+pymysql://`. Percent-encode reserved characters in URL components.

A positive integer `connect_timeout` in the URL overrides `DQ_CONNECT_TIMEOUT`, which overrides the 10-second default. The driver controls DNS, retries and per-host behavior. Use `--sql-timeout` for operator-written SQL. For a hard end-to-end deadline configure the job runner.

## Consistency and cost

Each check uses one database connection. A repeatable-read transaction keeps repeated aggregate queries on a consistent snapshot for engines that support it. A long scan can retain old row versions. Schedule large checks outside critical write windows and set an appropriate job timeout.

A selected child table can read a parent outside the selection when checking a relationship. Database-declared cross-schema keys can require additional privileges. Explicit `foreign_key` rules refer to catalogued tables within the selected database scope.

Type names, collations, regular expressions and time zones differ across database engines. Strict contracts retain reported character widths, decimal precision and scale where available. Use `"*"` for a required column whose type is deliberately portable. Run [integration tests](../CONTRIBUTING.md) only against disposable test databases.
