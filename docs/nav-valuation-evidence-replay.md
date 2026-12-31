# NAV 估值证据恢复

本流程只用于“估值已经完成、随后被 cash-flow gate 阻断”的 NAV。它不会绕过
Holdings 或 cash-flow 校验，也不会接受本地路径或任意 JSON。

## 新失败记录

受支持的 daily-job cash-flow gate 失败会返回 `valuation_ref`。处理 blocker 后，
用同一账户和日期重放：

```bash
./mino admin job daily-job \
  --account demo \
  --nav-date 2026-08-13 \
  --valuation-ref 'nav-valuation-evidence:v1:...' \
  --write --confirm --json
```

重放会先重新校验证据作用域、当前 Holdings digest 和当前 cash-flow fingerprint/
gate，再复用已保存的估值；不会重新取价格。NAV 份额、现金流、收益和 Holdings
snapshot 仍由现有正式写入路径计算和保存。

## 旧失败记录：先生成历史证据

前提：

- 已处理目标日期的 cash-flow blocker，当前 gate 能通过；
- 失败运行的 durable NAV receipt 仍在本机 outbox，且包含完整 Holdings
  validation records；
- OpenD 可用，且能访问 Eastmoney 历史基金净值接口；
- 使用失败运行原始的 FX 和 valuation-as-of，不使用当前汇率。

命令仍会先执行当前 Holdings preflight。若当前 digest 已因后续合法同步而变化，
只允许按精确 `source-run-id` 读取对应 outbox receipt：逐条重算 record/raw digest，
用当前纯 Holdings validator 重新验证，再要求 normalized digest 等于命令中的
expected digest。不会修改或回滚当前 Holdings。

先 preview。以下为示例账户 `demo / 2026-08-13` 的命令模板（请替换为实际账户与失败回执中的已确认输入）：

```bash
./mino admin job nav-evidence \
  --account demo \
  --nav-date 2026-08-13 \
  --source-run-id 'daily-nav-job-20260814T081131264745-multi-00fc7d67:demo' \
  --expected-holdings-digest c5c224999115a39638ffc46e1e83cf49562804fea76d00df73af4e77286df815 \
  --expected-cash-flow-fingerprint 667bad901de6a740e84124c76d02bd9a3c14cc97982fdc97e91d6d4265b17009 \
  --source-effect-store-revision cfs_d39268c5b600401ab5b83eb367294984 \
  --valuation-as-of 2026-08-14T08:11:45.216546 \
  --usdcny 6.757 \
  --hkdcny 0.8611 \
  --json
```

Preview 必须返回顶层 `status=ok` 且 `data.status=preview`（不写 artifact），并产出 `data.artifact_digest`。核对：

- Holdings 来源为 `current_preflight` 或 `nav_receipt_outbox`；后一种必须显示
  精确的 `source_receipt_key`，且 historical digest 与失败回执一致；
- cash-flow fingerprint 未变化；
- A/H/US 股票及场内基金的 `provider=futu_opend`、`fact_date=2026-08-13`；
- 场外基金的 `provider=eastmoney` 且 `fact_date <= 2026-08-13`；
- CASH/MMF/crypto 的 FX 与命令输入一致；
- 总资产和逐项价格符合原始运行证据。

核对后，原样重跑并增加 preview 返回的 digest：

```bash
./mino admin job nav-evidence \
  ...与 preview 完全相同的参数... \
  --write --confirm \
  --expected-digest '<PREVIEW_ARTIFACT_DIGEST>' \
  --json
```

成功会返回顶层 `status=ok`、`data.status=written` 和 `data.valuation_ref`。随后使用上一节的 `daily-job
--valuation-ref` 命令先 dry-run，再在核对输出后执行 `--write --confirm`。

`historical_receipt_recovery` replay 仍要求当前 Holdings preflight 成功，但允许
当前 digest 与历史 digest 不同；NAV 和目标日期 Holdings snapshot 使用 artifact
中的历史事实，fresh digest 和 source receipt key 会写入 finality provenance。

任一日期、历史/预期 digest、provider fact、FX、当前 Holdings preflight 失败或
cash-flow fingerprint/gate 不符都会 fail closed（普通重放要求当前 Holdings digest 一致，`historical_receipt_recovery` 仅允许在当前 preflight 通过且历史回执摘要精确匹配的前提下与当前 Holdings digest 不同）；
不要修改 artifact 文件或改用当前价格规避失败。

## 从受阻晨间封存（`daily_pending_prior_gap`）补齐历史收盘价

当定时晨跑 Phase 1 已封存 `daily_pending_prior_gap` 证据（保留当日持仓、富途汇率与期权收盘价），但历史遗留版本导致部分股票/ETF/场外基金价格缺失时，可通过 `--source-valuation-ref` 基于已验签的源封存件补齐历史收盘价，生成 `historical_gap_recovery` 正式估值证据：

- 仅接受通过完整摘要与作用域校验且 `preparation == "daily_pending_prior_gap"` 的源证据；
- 若同时传入 `--expected-holdings-digest`、`--usdcny`、`--hkdcny` 等显式参数，必须与源封存件一致，否则 fail closed；
- 仍会实时重建当前 cash-flow 数据集，校验金融指纹与汇率确认指纹均未漂移；
- 对 T+2 QDII 等尚未公布目标日净值的场外基金，可显式传入有界回看窗口 `--allow-prior-fund-nav-days N`（默认 `0`，仅允许 `0..15` 且绝不读取晚于 `nav-date` 的未来净值），结果中如实保留各基金实际 `fact_date`。

先预览并核对 `artifact_digest`、总资产、持仓数与 `fund_fact_dates`：

```bash
./mino admin job nav-evidence \
  --account demo \
  --nav-date 2026-12-30 \
  --source-valuation-ref 'nav-valuation-evidence:v1:demo:2026-12-30:0000000000000000000000000000000000000000000000000000000000000000' \
  --allow-prior-fund-nav-days 5 \
  --json
```

核对后携带预览返回的 `artifact_digest` 落盘，再通过 `mino admin job nav-close`（传入 `--valuation-ref`）先预览后正式入账：

```bash
./mino admin job nav-evidence \
  --account demo \
  --nav-date 2026-12-30 \
  --source-valuation-ref 'nav-valuation-evidence:v1:demo:2026-12-30:0000000000000000000000000000000000000000000000000000000000000000' \
  --allow-prior-fund-nav-days 5 \
  --write --confirm \
  --expected-digest '<PREVIEW_ARTIFACT_DIGEST>' \
  --json
```

```bash
./mino admin job nav-close \
  --account demo \
  --nav-date 2026-12-30 \
  --valuation-ref 'nav-valuation-evidence:v1:demo:2026-12-30:<NEW_ARTIFACT_DIGEST>' \
  --execution direct \
  --write --confirm --json
```
