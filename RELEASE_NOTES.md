# dq-doctor 1.1.0

[English](#english) · [简体中文](#简体中文) · [Changelog](https://github.com/pugyy/dq-doctor/blob/v1.1.0/CHANGELOG.md)

## English

**Let known failures through. Stop the next regression.**

A check that found three missing IDs yesterday can fail again today for a very different reason. In 1.1, each batch carries the fingerprint of the rules it ran against. The report shows which failures are new, known, improving, getting worse or resolved. Changed rules and incomparable failures require a fresh review.

| In your pipeline | New in 1.1 |
|---|---|
| Review a pull request | `validate --against` compares active rule definitions without a live database |
| Receive daily exports | `--as-table` binds a new filename to an existing contract |
| Catch schema drift | `--strict-schema` pins names, types and supported SQL dimensions |
| Keep relationships stable | `--pin-fks` turns inferred links into editable rules, including checks against empty parents |
| Debug a failed job | One offline HTML report, JSON verdict and JUnit file across tables |

The contract supports 13 rule types, including null-rate limits, composite uniqueness and explicit multi-column foreign keys. A baseline can now distinguish a larger SQL miss, additional staleness or a different schema failure even when each appears as one failed rule.

### Install and run

```bash
python -m pip install https://github.com/pugyy/dq-doctor/releases/download/v1.1.0/dq_doctor-1.1.0-py3-none-any.whl
dqdoctor demo --dirty
dqdoctor rules-init --db dirty.duckdb --all-tables
dqdoctor validate --rules contract.yml
dqdoctor check --db dirty.duckdb --rules contract.yml --ci --no-split --json report.json --junit report.xml
```

The dirty demo intentionally returns **1**. Open `report.html` to see three missing user IDs and two orphan references. Exit **2** means the job could not complete reliably.

**Upgrade notes.** Python 3.12+ is required. Existing v1 contracts and v2 baselines remain readable. Invalid enabled rules and empty enforcement scopes now return an error. Old exceptions with insufficient evidence require review. See the [migration guide](https://github.com/pugyy/dq-doctor/blob/v1.1.0/docs/migration-1.0.md).

## 简体中文

**允许已经审核的历史问题通过，拦住下一次数据回归。**

昨天有 3 个用户 ID 为空，今天有 4 个。规则失败数始终为 1，数据却变差了。v1.1.0 会记录契约指纹，并在报告中区分新增、已知、改善、恶化、恢复和变化。规则定义变了，或旧记录缺少足够证据时，需要重新审核。

| 工作场景 | 本次更新 |
|---|---|
| 审核契约变更 | `validate --against` 离线比较启用的规则，直接列出变化的 ID |
| 接收每天不同文件名的批次 | `--as-table` 把新文件映射到同一个逻辑表 |
| 识别表结构变化 | `--strict-schema` 固定列名、类型及支持的 SQL 长度和精度 |
| 长期检查跨表关系 | `--pin-fks` 固定推断关系，父表变空后仍会检查 |
| 排查 CI 失败 | 多表汇总为离线 HTML、JSON 摘要与 JUnit，用同一份结果追踪异常 |

现有 13 种规则，新增空值率、复合唯一键、表结构与显式外键。基线会比较 SQL 偏差、数据时龄和具体的结构差异。自定义 SQL 超时或检查不完整会返回执行错误。

### 安装与验证

在 Python 3.12+ 的独立环境中，运行上方安装和演示命令。预期退出码是 **1**。打开 `report.html`，切换到“未豁免问题”，可看到 3 个缺失用户 ID 和 2 个孤儿引用。退出码 **2** 表示任务没有可靠完成。

旧版 v1 契约和 v2 基线仍可读取。无效的启用规则、没有可执行规则的范围会明确报错。缺少比较依据的历史豁免需要重新审核。[查看升级指南](https://github.com/pugyy/dq-doctor/blob/v1.1.0/docs/migration-1.0.md)

[Documentation / 使用说明](https://github.com/pugyy/dq-doctor/tree/v1.1.0#readme) · [Compare v1.0.9 → v1.1.0](https://github.com/pugyy/dq-doctor/compare/v1.0.9...v1.1.0)
