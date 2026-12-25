# Contributing to dq-doctor

## Local development

Use Python 3.12 or later and an isolated environment.

```bash
python -m pip install -e ".[dev,sql,dashboard,mcp]"
python -m ruff check dqdoctor tests
python -m pytest -q
```

The default suite includes DuckDB, file batches, contracts, CLI, reports and adapter tests. Tests for absent services or optional extras can skip. Fixtures use pytest-managed temporary directories. Keep generated data and test credentials outside the checkout.

## SQL integration

Use **disposable test databases**. Fixtures create and drop tables, exercise database selection and require an administrative MySQL account for a second test database. Never point these variables at a production database.

Configure `DQTEST_PG`, `DQTEST_MYSQL` and `DQTEST_MYSQL_ADMIN` in the test environment. Each is a full URL. Set `DQ_LIVE_REQUIRED=1` so missing settings or unavailable services fail the job. Then run the integration subset.

```bash
python -m pytest tests/test_backends.py tests/test_live_backends.py tests/test_backend_resilience.py -v --no-cov
```

The repository [CI workflow](.github/workflows/ci.yml) defines its disposable PostgreSQL and MySQL services. It also checks the cross-platform CLI, output counts and a clean installation.

## Review expectations

- Include a small reproducer that fails before the fix. Assert the quality verdict and error code, not only the console text.
- Cover missing, empty and nullable inputs. Check that rule IDs stay stable and baseline exemptions cannot conceal regressions or execution errors.
- Bind data values and quote identifiers through the connection helpers. Keep real rows, sample values and credentials out of fixtures, logs and issues.
- If a contract, report or adapter changes, update the relevant [architecture](docs/architecture.md), [migration](docs/migration-1.0.md) or [export](docs/exporters.md) notes.
- For packaging changes, run `python -m build` and install the resulting wheel in a clean environment. Run `dqdoctor doctor` and the [quickstart](README.md#quickstart) outside the source tree. Inspect both archives before release.
