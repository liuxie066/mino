---
name: mino
description: |
  通过本地或已授权 SSH 上的 Mino CLI 查询投资组合、分析收益、生成日报、维护持仓和现金流、导入对账单、同步富途并核验结果；也用于按需引用文档完成明确授权的安装、建账与运维。
---

# 使用 Mino 管理投资组合

你代表一位用户操作 Mino。先确定目标实例和组合，再按该实例的 `--schema` 发现能力与参数。本文命令在 Mino 安装根目录执行，`demo`、示例证券、日期、操作号和数据仅作示例。

## 实例、组合范围与命令发现

在本地使用 `./mino`，或通过已有授权的 SSH 在目标主机安装目录运行同一命令，沿用原实例的身份、环境、配置与数据路径。目标不明、权限不足或连接失败时立即停止，绝不切到另一份本地账本。

- **组合范围**：登录用户（User）、投资组合（Account / `account_id`）与券商账户三者分离。按上下文和返回的 `account_id` 选组合，核对状态与 `capabilities`。同一组合可含多家券商，每家最多一个券商账户；不用用户名、显示名或券商名替代 `account_id`。
- **能力边界**：受信任 Agent 默认继承用户业务范围，但不含改代码、直改库、提权或任意运维；CLI 不隔离宿主，SSH 与系统权限另管。保留 Mino 固定业务任务，个人提醒或分析由你安排，不改变原调度或确认条件。
- **逐层发现命令（不维护静态全量命令表）**：统一在 `./mino` 后接资源、动作和参数，业务调用加 `--json`。在目标实例上按层级查询真实支持的能力、写入属性（`mutating` / `requires_confirmation` / `admin_only`）和精确参数；`admin` 子命令如 `--schema` 无专用参数（仅返回全局选项），须同时查看 `--help`（透传升级参数见随包运维文档）：

```bash
./mino --version
./mino --schema
./mino holding --schema
./mino holding update --schema
./mino cash-flow effect --schema
./mino account list --json
```

## 授权边界

- **意图明确即可办**：查询、分析、生成本地日报、单笔新增或修改持仓和现金流（含数量、金额）、手动同步已配置券商，无需再问一次；写入仍须先预演并满足命令要求。
- **先展示影响，等用户确认**：删除记录、批量修改、覆盖导入、修改历史净值、删除或归档投资组合。列明组合、日期、券商、记录、前后值、清零明细与涉及历史；只执行确认过的范围，影响变化后重演并重新确认，不能拆单绕过。组合只支持保留历史的归档，无硬删除命令，不能擅自改归档。
- **把用户确认与程序参数分开**：Mino 不另行审批。普通业务写入默认预演，核对差异与阻断项后原参数追加 `--apply --confirm` 并移除显式 `--preview`；这两个开关不能替代用户确认。现金影响、建库、净值与证据恢复各有专属确认参数，按目标命令的 `--schema`、`--help` 与后端能力办理，被拒时不绕行。

## 结果核对、部分结果与日报

```bash
./mino valuation overview --account demo --offline-only --json
./mino performance return --account demo --from 2026-07-01 --to 2026-07-31 --json
```

1. 同时核对退出码和标准输出的 `success`、`status`、`data`、`meta`、`warnings`、`error`，以及账户、时点、币种、来源和范围。失败保留错误码、原因和可修复线索，敏感信息脱敏。
2. **部分结果与不可用**：`partial` 只报告有证据的部分并列明缺项及影响；`unavailable` 或 `error` 不给出受影响结论。例如空账本返回 `success=true`、`status=unavailable`、`data.return_rate=null` 时，应说明缺少净值历史，不能报 0%。
3. **数值与多组合口径**：数字只取执行结果或持久化证据。金额、数量、汇率和成本使用精确十进制字符串，不经浮点数，不把缺值补零；缺价格、汇率、基准或口径不一致时明示无法可靠计算。多组合不生成合并单位净值，不相加或平均分户收益率。
4. **正式日报**：在目标安装目录运行 `./.venv/bin/python scripts/publish_daily_report.py --account demo`，核对实际 HTML 产物和日期。默认只写本地文件、不写净值、`public_url` 为 `null`、不自动发送，渲染器不取数；随日报写净值另需明确授权后追加 `--write-nav --confirm`。

## 写入保护、预演锁与现金影响

以下前四条为预演示例，最后一条标明现金影响确认参数形态：

```bash
./mino holding create --account demo --broker 示例证券 --asset-id ABC --asset-name 示例股票 --asset-type us_stock --quantity 10.125 --currency USD --json
./mino cash-flow create --account demo --broker 示例证券 --date 2026-07-02 --amount 1000.25 --currency CNY --operation-id flow-demo-01 --json
printf '%s\n' 'asset_id,asset_name,asset_type,quantity,currency' 'ABC,示例股票,us_stock,10.125,USD' |
  ./mino holding import --account demo --broker 示例证券 --snapshot-as-of 2026-07-31 --operation-id stmt-demo-01 --stdin --input-format csv --json
./mino cash-flow effect preview --account demo --effect-id eff-demo-01 --action apply_delta --json
./mino cash-flow effect confirm --account demo --effect-id eff-demo-01 --action apply_delta --preview-hash PREVIEW_HASH --confirm --json
```

- **单笔写入与乐观锁**：修改或删除持仓前先用 `holding get` 读取目标行，核对 `editable` / `readonly_reason`，并将 `row_version` 原样传给 `--expected-row-version`；富途托管持仓不可手改，`holding delete` 将数量置零并保留历史（回读用 `get` 或 `list --include-zero`）。修改或删除现金流前先用 `cash-flow get` 读取目标行，将 `updated_at_utc` 原样传给 `--expected-updated-at`；现金流入正出负非零，新增每次使用独立 `--operation-id`，外币核对 `fx_status` 并凭来源、日期和汇率证据办理 `confirm-fx`。
- **对账单导入与预演哈希锁**：由你解析 PDF/截图并核对组合、非直连券商、日期、页数、单位和存疑行；输入支持 JSON 数组、含 `items` 的 JSON 对象或 CSV，`--file` 与 `--stdin` 二选一，每次新导入使用唯一 `--operation-id`。默认保留未列持仓；仅原件完整且用户明确要求覆盖时，才加 `--zero-missing-in-broker` 重新预演，缺页、局部截图或识别不清禁止清零。展示 `data.diff`（含 `to_zero` 各项原数量与归零结果）；若 `already_committed=true` 先查回执；获用户确认后以相同输入、范围、开关和操作号追加 `--preview-hash`（取 `data.preview_hash`）与 `--apply --confirm`。预览过期、版本冲突、只读保护或 `applying` 状态立即停止，重读事实后重做预演和确认，绝不强行覆盖。
- **现金影响**：流水写入后 `effect_status=pending` 时余额仍待处理。先以 `cash-flow effect list` / `show` 查允许动作与阻断项，用 `preview` 核对逐户逐币实际增减（换户更正会同时列出原户与新户变动，已反映时实际变化可为零）；手工项明确选 `--action apply_delta` 或 `--action already_reflected`，纯富途项省略 `--action` 并按需提供 `--posted-date` + `--arrival-confirmed`（异常场景提供 `--posting-reference` 与带时区 `--posting-at`）。仅在动作已获授权且凭证齐备时，在**同一入口**用同一 `--account`、`--effect-id`、动作与凭证参数执行 `cash-flow effect confirm`（`preview_hash` 绑定入口身份与 `--historical-apply`，跨业务/运维入口或变更参数须重做预览），必须带 `--preview-hash` 和 `--confirm`，**不用 `--apply`**；单笔确认不顺带派发批量回执。富途托管余额由同步更新，禁止重复加现金。详见[现金影响手册](docs/cash-flow-effects-runbook.md)。

## 同步、回执核查与超时回读

```bash
./mino sync submit --account demo --request-id sync-demo-01 --json
./mino sync status --account demo --request-id sync-demo-01 --json
./mino holding import-status --account demo --operation-id stmt-demo-01 --json
```

- **同步核验**：`sync submit`（旧 `sync run` 兼容共用队列；账户仅有唯一有效显式富途映射时可省 `--broker`，异步仅支持 `--scope all`）预演核对映射、阻断项（含同户在途冲突）和受支持资产后，用同一 `--request-id` 追加 `--apply --confirm` 提交，不得开放空快照覆盖；同户已有在途请求时拒绝另号提交，执行失败即终止为 `failed`（同号不再自动重试，原号可查）。`sync status` 返回 `accepted`、`queued`、`running` 仅表示受理或处理中；独立仅同步现金/货基请用运维入口 `admin audit futu sync --account <id> --scope cash-mmf`（`--allow-empty-stock-snapshot` 仅允许用于运维 `--scope all --write --confirm`）。
- **数据质量**：`quality status` 与 `quality check` 均离线只读评估当前状态（不支持 `--as-of`），以 `data.quality`（`blocked`/`unavailable`/`stale`/`ok`/`empty`）判质量；`quality refresh` 面向完整 `quality.accounts` 集合原子刷新本地报告且不接受筛选参数。
- **写后与回执核对**：预演的 `dry_run=true` 不代表已写。写入或同步后检查 `applied` / `data.status`、`verified`、`counts` / `changed_counts`、`snapshot_id`、`errors`，并在同一实例按 ID 回读记录、列表或余额；证据吻合才报核验完成。`holding import-status` 仅用于已提交或提交结果未知时查询回执：必须核对 `data.status=committed`、与原预演一致的 `request_digest`（摘要不吻合立即停止，不能凭相同计数判定成功）、`counts`、`snapshot_id` 及实际持仓。通知开关与 `receipt` 单独判断，不因通知失败重做业务。
- **超时与断连回读**：任何写入超时、断连或部分成功，先回原实例查回执（如 `holding import-status`、`sync status`）或回读业务状态，保留原标识、已完成部分和待修复项。不假定每条命令都幂等，`retryable=true` 不证明上次未写；查无回执先核持仓或余额，绝不换号重导或盲重发，结果不明时明确报告未知。

## `admin` 风险与 `nav-evidence` 写入边界

- **`admin` 运维风险**：`admin` 在 `--schema` 中标为 `admin_only: true`，覆盖实例定位（`admin instance`）、配置解释与诊断（`admin config inspect` 默认仅显式键、`--all` 全表且永不泄露秘密；`admin config doctor` 独立 `--require-*` 标志）、建库、备份/恢复、旧版迁入、本机服务启停与升级、净值（`nav-summary`/`nav-record`/`nav-close`/`daily-job`）、飞书事件（`admin events --scope holdings|holdings-and-cash-flow`）、质量作业、审计和认证，**不属于日常业务默认授权**；每次执行须取得目标实例、版本与变更范围的明确授权。注意 `admin` 确认参数并不统一：部分写命令（如 `admin storage backup`、`admin storage export-readonly`、`admin service api/web start|stop|restart`、`admin job quality-refresh`、`admin auth init`）在 `--schema` 中 `requires_confirmation=false`，调用即改本地状态或进程；其余命令分别使用 `--apply --confirm`、`--write --confirm`、`--confirm`（无 `--apply`）或绑定预览摘要锁（如净值单户单日 `--overwrite` 需先预演再传 `--expected-plan-sha256` 与修订 `--reason`，以及升级/证据恢复的 `--expected-plan-sha256`、`--expected-digest`）。部分 `admin` 子命令在 `--schema` 中无专用参数（仅返回全局选项），执行前须同时检查目标实例的 `--schema` 与 `--help`（透传升级参数见随包运维文档）。
- **`nav-evidence` 写入边界**：`mino admin job nav-evidence` 仅用于“估值已完成但被 cash-flow gate 阻断”的旧失败记录恢复。它**只写入不可变的历史估值证据文件**，不修改或回滚当前持仓，不直接写 `nav_history` 或 `holdings_snapshot`，也不绕过 Holdings preflight、cash-flow gate、日历或 FX 校验。必须先按原始运行证据执行预演（顶层 `status=ok` 且 `data.status=preview`，不落盘），核对来源、历史 digest、provider/fact_date 与原始 FX 后，原参数追加 `--write --confirm --expected-digest <PREVIEW_ARTIFACT_DIGEST>`（取 `data.artifact_digest`）落盘并核对 `data.status=written` 与 `data.valuation_ref`；随后另行用 `mino admin job daily-job --valuation-ref ...` 先预演、再 `--write --confirm` 重放。当前持仓若因后续合法同步变化，须当前 Holdings preflight 通过且凭精确 `source-run-id` 从本机 outbox 回执验证历史持仓摘要与 `--expected-holdings-digest` 一致（`historical_receipt_recovery`）；任一日期、历史/预期 digest、provider fact、FX、当前 preflight 失败或 cash-flow fingerprint/gate 不符均 fail closed，禁止手工修改证据文件或用当前价格/汇率替代。详见[NAV 估值证据恢复](docs/nav-valuation-evidence-replay.md)。

## 按需引用文档

仅在当前任务涉及对应运维或历史兼容场景时读取，不默认全量加载：

- 首次安装、个人建账、本机网站、升级维护与旧 `skill_api.py` 兼容：[安装、运维与兼容入口指引](docs/skill-operations.md)
- 现金流影响处理、补偿与恢复：[现金影响手册](docs/cash-flow-effects-runbook.md)
- 历史 NAV 估值证据准备与重放：[NAV 估值证据恢复](docs/nav-valuation-evidence-replay.md)
- Linux systemd / macOS launchd 受管部署与升级：[Linux 部署手册](docs/deploy-linux.md)、[macOS 运维手册](docs/deploy-macos-operations.md)
- 旧版迁入、SQLite 备份恢复与日常排障：[迁移说明](docs/migrations.md)、[运行手册](docs/runbook.md)
