<h1 align="center">dq-doctor</h1>

<p align="center">
  <strong>Data quality gates for SQL and file pipelines.</strong><br>
  从参考数据生成契约，在 CI 中拦截新增和恶化的问题。
</p>

<p align="center">
  <a href="https://pypi.org/project/dq-doctor/"><img alt="PyPI · pip install dq-doctor" src="https://img.shields.io/badge/PyPI-pip%20install%20dq--doctor-2267a5?logo=pypi&amp;logoColor=white"></a>
  <a href="https://github.com/pugyy/dq-doctor/releases/latest"><img alt="GitHub release" src="https://img.shields.io/github/v/release/pugyy/dq-doctor?color=087569"></a>
  <a href="https://github.com/pugyy/dq-doctor/actions/workflows/ci.yml"><img alt="CI on main" src="https://github.com/pugyy/dq-doctor/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="pyproject.toml"><img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-3776ab"></a>
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-59616a"></a>
</p>

<p align="center">
  <a href="#english"><strong>English</strong></a> &nbsp;·&nbsp;
  <a href="#简体中文"><strong>简体中文</strong></a> &nbsp;·&nbsp;
  <a href="#quickstart">Quickstart</a> &nbsp;·&nbsp;
  <a href="RELEASE_NOTES.md">What's new</a> &nbsp;·&nbsp;
  <a href="docs/limitations.md">Limits</a> &nbsp;·&nbsp;
  <a href="CONTRIBUTING.md">Contributing</a>
</p>

Generate a contract from **DuckDB, PostgreSQL, MySQL, CSV, Parquet or JSON**. Review it once. Check each batch against the same rules and see exactly what changed.

![Offline report showing null user IDs and missing references in a batch of orders](docs/screenshot.png)

## English

Three orders have no user ID. Two more point to users that do not exist. If yesterday's exception covered three missing IDs, should today's batch ship?

dq-doctor checks new batches against an editable YAML or JSON contract. You can accept a specific existing failure, block new or worsening issues, and see which rule made the decision. File checks run in-process with DuckDB. SQL checks run where the data lives. The core workflow needs no service or model API.

| When this happens | What the gate can tell you |
|---|---|
| Three known null IDs become four | The same rule got worse. Block the batch |
| The parent table is empty | A pinned relationship still counts missing references |
| Someone weakens a threshold | An offline contract diff shows the changed rule ID |
| A query times out | Execution failed. Return 2 so the job can retry or alert |

### Quickstart

Install from [PyPI](https://pypi.org/project/dq-doctor/) in a Python 3.12+ environment. Run the demo in an empty directory.

```bash
python -m pip install -U dq-doctor
dqdoctor doctor
dqdoctor demo --dirty
dqdoctor rules-init --db dirty.duckdb --all-tables --out contract.yml
dqdoctor validate --rules contract.yml
dqdoctor check --db dirty.duckdb --rules contract.yml --ci --no-split --out report.html --json report.json --junit report.xml
```

**Expected exit 1.** Open `report.html` and choose **Open issues**. The sample has 3 null IDs among 20 orders and 2 orphan references among 17 complete IDs. The HTML file works offline, with English and Chinese labels, search and a baseline filter. The JSON summary and JUnit cases cover the same run.

The demo illustrates how to read failures. For real jobs, learn from a trusted reference, review generated bounds and categories, then keep that contract fixed while the input changes.

### Check tomorrow's file

```bash
dqdoctor rules-init --db reference/orders.parquet --all-tables --strict-schema --out orders.yml
dqdoctor check --db incoming/orders_20261225.parquet --as-table orders --rules orders.yml --ci --no-split
```

`--as-table` maps exactly one file to a logical table. A directory creates separate views for its supported files. Inspect names with `dqdoctor tables --db incoming`. Write reports outside input directories so that JSON outputs do not become input on the next run.

File paths are literal. The checker uses the columns in each file and ignores Hive partition values in directory names such as `status=paid`.

### Review the contract

```yaml
version: 1
tables:
  orders:
    rules:
      - {type: row_count, params: {min: 1}, severity: high}
      - {type: not_null, column: order_id, severity: high}
      - {type: null_rate, column: email, params: {max: "0.02"}}
      - id: order_line
        type: unique_combination
        params: {columns: [order_id, line_number]}
        severity: high
      - id: customer_reference
        type: foreign_key
        params: {columns: [user_id], to_table: users, to_columns: [id]}
        severity: high
      - {type: accepted_values, column: status, params: {values: [open, paid, void], null_policy: fail}}
```

The example expects `orders` and `users` in the same datasource. Referenced tables need no separate rule block. Give distinct IDs to multiple checks of the same kind on one column. IDs are scoped to their table. `enabled: false` keeps an explicit skipped rule.

```bash
dqdoctor validate --rules proposed.yml --against approved.yml --fail-on-change
```

Validation runs offline. Changes to enabled rule IDs, types, columns, parameters or severity affect the fingerprint. Comments, source location and rule order do not. The comparison prints IDs without dumping parameters or SQL. With `--fail-on-change`, changed definitions return 1. Invalid input returns 2.

| Rule | What it checks |
|---|---|
| `not_null` · `null_rate` | Required fields or an exact upper bound on the null fraction from 0 to 1 |
| `unique` · `unique_combination` | Excess copies of non-null keys or complete tuples. Add `not_null` for required parts |
| `foreign_key` | Complete keys must match the referenced columns in the same order. Supports composite keys |
| `schema` | Required column names and reported types. `"*"` allows any type. `allow_extra` defaults to true |
| `accepted_values` · `regex` | Set membership or backend regex matching. NULL is ignored unless `null_policy: fail` is set on the enum |
| `range` · `row_count` | Inclusive numeric bounds or record count. `row_count` also accepts `exact` |
| `freshness` | Age of the newest date or timestamp. Missing or future values fail. Naive times use local time |
| `cross_field` | Compare `left` and `right` using `op`. A NULL comparison fails |
| `sql` | One numeric result compared with `eq`, `lte`, `gte` or `between`. [SQL guide](docs/custom-sql-rules.md) |

`rules-init --strict-schema` pins names and reported types and rejects extra columns. `--pin-fks` adds inferred links as editable high-severity rules. Review them before adoption. A pinned link survives an empty parent table. A missing parent or missing column produces an execution error. Use `check --no-heuristic-fk` to turn off any remaining guesses. Native database constraints and pinned rules still run.

### Gate a batch in CI

```bash
dqdoctor baseline capture --db reviewed.duckdb --rules checks.yml --out accepted.json
dqdoctor check --db today.duckdb --rules checks.yml --baseline accepted.json --ci --fail-on medium --max-failures 0 --no-split --json report.json --junit report.xml
```

Capture once after reviewing the failures. A scheduled job should read the accepted baseline. Recreating it on each run would approve the batch being checked. Existing contracts, migrated contracts and baselines require `--force` to replace.

| Exit | Meaning |
|---|---|
| `0` | The run completed within policy, or the gate was off |
| `1` | With `--ci`, qualifying failures exceeded the allowance or an independent FK check found unexempted orphans |
| `2` | Bad input, inaccessible data or an incomplete check. Applies even without `--ci` |

- Each failed rule uses one slot regardless of the number of affected rows. Explicit `foreign_key` rules use the rule policy. Independent declared and inferred relationships gate separately. Execution errors are never exempt.
- A v2 baseline matches the table, rule ID and definition. Counts may improve. A worse null fraction, larger row-count gap or SQL miss, further delay, new schema mismatch or new orphan relationship can block the batch.
- `report.json` includes `summary.verdict`, `summary.exit_code`, `summary.baseline_changes`, `contract_fingerprint` and per-check results. Store the combined files as CI artifacts even on failure. `--no-split` suppresses additional per-table files. `--no-html` supports machine-only jobs.
- Without `--rules`, `check --all-tables` explores the data. Suggestions cannot count as tested rules. Independent FK checks still run. `--sample-rows` requests a non-random first-N profile. Contract checks use all rows.
- Scores use only evaluated rules. High, medium and low receive weights 1, 0.5 and 0.25. Known failures remain visible in the score. A table without evaluated rules has no score.

### Connect and automate

For PostgreSQL or MySQL, run `python -m pip install -U "dq-doctor[sql]"`. Use `dq-doctor[mcp]` for MCP or `dq-doctor[dashboard]` for the local report viewer. To pin this release in CI, use `dq-doctor==1.1.0` or download the [wheel and checksums](https://github.com/pugyy/dq-doctor/releases/tag/v1.1.0).

```yaml
# .dqdoctor.yml
datasources:
  staging: ./staging.duckdb
  warehouse: env:WAREHOUSE_URL
default: staging
```

Use a read-only account. `WAREHOUSE_URL` holds the entire connection URL. The URL's `connect_timeout` takes precedence over `DQ_CONNECT_TIMEOUT`, then the 10-second default. A SQL rule has a separate 30-second default timeout. These limits do not cap the entire scan.

```bash
dqdoctor tables --db warehouse
dqdoctor profile --db warehouse --table orders --out today.json
dqdoctor drift --old yesterday.json --new today.json
dqdoctor export --rules checks.yml --format dbt --out schema.yml
dqdoctor serve --report report.json
dqdoctor mcp --config .dqdoctor.yml
```

The last two commands are separate server entry points. MCP exposes `list_datasets`, `profile_table`, `run_check` and `get_summary` for registered aliases. The latter two accept a contract and a baseline inside the configuration directory. For Python jobs, `dqdoctor.gate.run_gate` writes JSON and raises `QualityGateError` or `RunnerError`. Airflow can use `DQDoctorOperator`.

### Install prompt for an AI coding agent

> In an isolated Python 3.12+ environment, install with `python -m pip install dq-doctor==1.1.0`. Run `dqdoctor doctor` and the dirty demo in an empty working directory. Use `rules-init`, `validate` and `check --ci` with HTML, JSON and JUnit outputs. Verify exit 1 and the two expected issues. Keep existing contracts intact. Ask for a reviewed data source before using production data.

[Configuration](docs/config.md) · [PostgreSQL and MySQL](docs/postgres-mysql.md) · [Exports](docs/exporters.md) · [Architecture](docs/architecture.md) · [Migration](docs/migration-1.0.md) · [Changelog](CHANGELOG.md)

---

## 简体中文

20 笔订单里有 3 笔缺少用户 ID，剩余的 17 笔里又有 2 笔找不到对应用户。昨天批准的例外只覆盖了 3 笔缺失 ID，今天的批次还能放行吗？

dq-doctor 用同一份 YAML 或 JSON 契约逐批检查数据。已审核的问题可以进入基线，新增或恶化的问题会按策略拦截。报告能定位具体规则和前后差异。文件由本地 DuckDB 读取，数据库检查尽量在库内完成。核心流程无需部署服务，也无需调用模型。

| 遇到的情况 | 门禁如何处理 |
|---|---|
| 已知的 3 个空 ID 变成了 4 个 | 识别为同一规则恶化，拦截这批数据 |
| 父表变空了 | 固定的外键关系继续检查，统计无法关联的记录 |
| 有人放宽了阈值 | 离线比较契约，列出变化的规则 ID |
| 查询超时 | 以执行错误返回 2，便于调度系统重试或告警 |

### 快速上手

在独立的 Python 3.12+ 环境中从 [PyPI](https://pypi.org/project/dq-doctor/) 安装。在空目录运行下面的命令，生成带有两类问题的演示数据。

```bash
python -m pip install -U dq-doctor
dqdoctor doctor
dqdoctor demo --dirty
dqdoctor rules-init --db dirty.duckdb --all-tables --out contract.yml
dqdoctor validate --rules contract.yml
dqdoctor check --db dirty.duckdb --rules contract.yml --ci --no-split --out report.html --json report.json --junit report.xml
```

**预期退出码为 1。** 打开 `report.html`，切换到“未豁免问题”，可以看到 3/20 的用户 ID 为空，2/17 的完整 ID 找不到对应用户。报告支持离线打开、切换中英文、检索规则和筛选基线变化。JSON 摘要和 JUnit 测试用例来自同一次检查。

演示重点是读懂失败原因。生产中请用可信参考批次生成契约，人工确认枚举、范围和外键，再把审核后的契约交给后续任务固定使用。

### 每天文件名都变，契约照常复用

```bash
dqdoctor rules-init --db reference/orders.parquet --all-tables --strict-schema --out orders.yml
dqdoctor check --db incoming/orders_20261225.parquet --as-table orders --rules orders.yml --ci --no-split
```

`--as-table` 把单个新文件映射到契约中的逻辑表名。目录数据源会为每个支持的文件建立独立视图，可用 `dqdoctor tables --db incoming` 查看表名。报告应放在输入目录外，以免下一批把 JSON 报告当成输入数据。

文件路径按字面读取。检查只使用文件内的列，不会从 `status=paid` 等目录名推断 Hive 分区值。

### 契约示例

```yaml
version: 1
tables:
  orders:
    rules:
      - {type: row_count, params: {min: 1}, severity: high}
      - {type: not_null, column: order_id, severity: high}
      - {type: null_rate, column: email, params: {max: "0.02"}}
      - id: order_line
        type: unique_combination
        params: {columns: [order_id, line_number]}
        severity: high
      - id: customer_reference
        type: foreign_key
        params: {columns: [user_id], to_table: users, to_columns: [id]}
        severity: high
      - {type: accepted_values, column: status, params: {values: [open, paid, void], null_policy: fail}}
```

此例需要同一数据源中存在 `orders` 和 `users`，被引用的父表可以没有自己的规则。规则 ID 自动加表名前缀。同一列上有多条同类规则时，给每条指定不同的 `id`。用 `enabled: false` 显式停用一条规则。

```bash
dqdoctor validate --rules proposed.yml --against approved.yml --fail-on-change
```

离线校验无需连接数据源。修改启用规则的 ID、类型、列名、参数或严重级会改变契约指纹。注释、路径和规则排列顺序不影响指纹。比较时只列出变化类型和 ID，避免直接输出参数或 SQL。使用 `--fail-on-change` 后，规则变化返回 1，配置错误返回 2。

| 规则 | 检查内容 |
|---|---|
| `not_null` · `null_rate` | 必填字段或空值率上限。用原始计数比较 0 到 1 之间的阈值 |
| `unique` · `unique_combination` | 非空单键或完整复合键的多余副本。必填部分需配合 `not_null` |
| `foreign_key` | 按指定列顺序检查完整键能否在父表找到对应记录，支持复合外键 |
| `schema` | 列名与类型。`"*"` 允许任意类型，`allow_extra` 默认允许新增列 |
| `accepted_values` · `regex` | 枚举集合与正则匹配。默认忽略 NULL，枚举可设置 `null_policy: fail` |
| `range` · `row_count` | 含端点的数值范围或行数，行数也支持 `exact` |
| `freshness` | 最新日期或时间戳的时龄。全空或未来时间失败，无时区时间按本地时区解释 |
| `cross_field` | 用 `op` 比较 `left` 和 `right` 两列，NULL 比较计为失败 |
| `sql` | 返回一个数值，用 `eq`、`lte`、`gte` 或 `between` 判断。[SQL 使用说明](docs/custom-sql-rules.md) |

`rules-init --strict-schema` 固定列名和后端报告的类型，拒绝新增列。`--pin-fks` 把推断出的关系写成可编辑的高严重级规则，使用前请审核。固定关系在父表为空时仍然有效，父表或引用列缺失会产生执行错误。`check --no-heuristic-fk` 可关闭其余猜测，数据库声明的外键和已固定的规则继续执行。

### 在 CI 中只拦截新增或恶化的问题

```bash
dqdoctor baseline capture --db reviewed.duckdb --rules checks.yml --out accepted.json
dqdoctor check --db today.duckdb --rules checks.yml --baseline accepted.json --ci --fail-on medium --max-failures 0 --no-split --json report.json --junit report.xml
```

基线应在审核后单独生成，日常任务只读取它。每次检查前重建基线会把当批故障一起批准。覆盖已有契约、迁移结果或基线需要 `--force`。

| 退出码 | 含义 |
|---|---|
| `0` | 执行完成且符合门禁策略，或未启用门禁 |
| `1` | 启用 `--ci` 后，参与门禁的失败规则数超出容忍量，或存在未豁免的独立外键异常 |
| `2` | 配置无效、数据源不可用或执行不完整。未使用 `--ci` 也会返回 2 |

- 每条失败规则占用一个容忍名额，与受影响的行数无关。显式 `foreign_key` 按规则严重级执行。数据库声明和另外推断出的关系独立拦截。执行错误始终无法豁免。
- v2 基线按表、规则 ID 和定义匹配。空值率升高、行数缺口扩大、SQL 偏差增大、数据继续变旧、结构出现新的差异、孤儿关系新增或恶化，都可能阻止放行。
- `report.json` 包含 `summary.verdict`、`summary.exit_code`、`summary.baseline_changes`、`contract_fingerprint` 和逐项明细。CI 失败时也应保留报告。`--no-split` 只生成汇总文件，`--no-html` 适合仅需机器读取的作业。
- 省略 `--rules` 时，`check --all-tables` 进入探索模式。建议不计分，独立外键仍会检查。`--sample-rows` 仅在探索时对前 N 行做非随机画像，契约检查始终使用全量数据。
- 高、中、低严重级权重依次是 1、0.5、0.25。评分只统计实际执行并得到通过或失败结果的规则。已豁免的失败仍影响分数，未执行规则的表没有分数。

### 接入数据库和调度系统

连接 PostgreSQL 或 MySQL 时，运行 `python -m pip install -U "dq-doctor[sql]"`。MCP 和本地报告查看器分别使用 `dq-doctor[mcp]` 和 `dq-doctor[dashboard]`。在 CI 中可用 `dq-doctor==1.1.0` 固定版本，也可获取 [wheel 和校验值](https://github.com/pugyy/dq-doctor/releases/tag/v1.1.0)。

```yaml
# .dqdoctor.yml
datasources:
  staging: ./staging.duckdb
  warehouse: env:WAREHOUSE_URL
default: staging
```

为数据库使用只读账号，`WAREHOUSE_URL` 保存完整连接地址。连接超时按 URL 的 `connect_timeout`、环境变量 `DQ_CONNECT_TIMEOUT`、默认 10 秒依次取值。自定义 SQL 规则另有默认 30 秒的执行时限，两者均不限制整个画像任务的总时长。

```bash
dqdoctor tables --db warehouse
dqdoctor profile --db warehouse --table orders --out today.json
dqdoctor drift --old yesterday.json --new today.json
dqdoctor export --rules checks.yml --format dbt --out schema.yml
dqdoctor serve --report report.json
dqdoctor mcp --config .dqdoctor.yml
```

最后两条命令分别启动独立服务。MCP 面向已注册别名，提供 `list_datasets`、`profile_table`、`run_check`、`get_summary`。后两项支持传入配置目录内的契约和基线。Python 作业可调用 `dqdoctor.gate.run_gate`，结果写入 JSON，质量拦截和执行异常分别抛出 `QualityGateError` 与 `RunnerError`。Airflow 可使用 `DQDoctorOperator`。

### AI 编程助手安装提示词

> 请用 Python 3.12 或更高版本建立独立环境，运行 `python -m pip install dq-doctor==1.1.0`。在空工作目录运行 `dqdoctor doctor` 和带脏数据的演示，依次执行 `rules-init`、`validate`、`check --ci`，生成 HTML、JSON 和 JUnit 报告。核对退出码 1 和两项预期异常，保留现有契约。接入生产数据前请先确认数据源和规则范围。

[配置](docs/config.md) · [PostgreSQL 和 MySQL](docs/postgres-mysql.md) · [导出](docs/exporters.md) · [架构](docs/architecture.md) · [升级与迁移](docs/migration-1.0.md) · [使用边界](docs/limitations.md) · [更新记录](CHANGELOG.md)
