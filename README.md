# Mino

面向个人与多账户投资组合管理的本地 CLI + 本地 HTTP 服务产品（仓库目标：`liuxie066/mino`，唯一对外命令 `mino`），支持 **本地 WAL SQLite 主库（`storage.backend: sqlite`，推荐）** 与 **飞书多维表（`storage.backend: feishu`）** 两种存储后端。核心能力涵盖账户与账户组、持仓管理与对账单批量导入（预览/确认/幂等回执）、现金与出入金管理、实时与历史估值、区间收益与回撤、快照对比、直连同步、质量状态以及独立归集的 `mino admin` 运维工具。

当前产品形态是 **唯一 `mino` CLI（`./mino` → `scripts/mino.py` → `src/cli/`）+ 本地 HTTP 服务**（同机 loopback `/api/v1/*` 供 OM 消费，可选私网 `/api/lynx/v1/*` 供 Lynx 通过 Bearer Token + CIDR 鉴权读写）。外部契约（`X-PM-API-Version: portfolio.api.v1`、`X-PM-Lynx-API-Version: portfolio.lynx.v1`、`producer.service == "portfolio-management"`）保持零漂移兼容；`skill_api.py` 只作为历史 Python/Skill 兼容 adapter，不再承接新业务。

## 核心能力与命令树

11 个面向日常投资与 AI/Agent 调用的业务资源（支持 `--format table|json|csv`、`--json`、`--schema` 自描述、精确十进制字符串；写操作默认预览，通常使用 `--apply --confirm`，以目标命令帮助为准）：

- `mino account {list,get,create,update,archive}`：账户与能力管理
- `mino group {list,get,create,update,delete}`：账户组管理
- `mino holding {list,get,create,update,delete,import,import-status}`：持仓查询、维护、对账单批量导入（预览哈希 + 幂等操作号 + 回执查询）
- `mino cash balance`：现金/货币基金/在途分项余额查询
- `mino cash-flow {list,get,create,update,delete,confirm-fx,effect}`：出入金与汇率确认、现金影响预览确认
- `mino valuation {overview,allocation,detail}`：总览（多户/组严禁合并单位净值）、仓位分布、逐行估值证据
- `mino performance {nav,return,drawdown,attribution}`：日/月净值曲线、任意区间收益与回撤、证据不足时显式标记不可归因
- `mino snapshot {list,get,compare}`：历史估值快照检索与前后差异对比
- `mino sync {submit,run,status}`：已配置直连券商同步预览、受理与状态查询（`submit` 为主入口，`run` 兼容保留；`--broker` 在唯一显式富途映射下可省）
- `mino quality {status,check,refresh}`：纯本地只读质量状态与自检（零外连）及完整配置集合原子刷新
- `mino incidents list`：纯只读、脱敏的后台运行故障增量拉取接口（支持 `--since <cursor>` 游标分页与去重指纹）

独立运维命令组（`admin_only: true`）：

- `mino admin {instance,ls,config,storage,backup,restore,migration,migrate-legacy,service,job,events,audit,nav-recovery,schedule,auth}`

## 入口

- Agent 操作指引：[SKILL.md](SKILL.md)
- 唯一 CLI：`./mino` → `scripts/mino.py`（`src/cli/`）
- 本地服务：`scripts/service.py` / `src/service/http.py`
- 服务应用边界：`src/service/application.py`
- 日净值任务：`./mino admin job daily-job`
- 日报 HTML：`scripts/publish_daily_report.py`
- 架构图：`docs/architecture.md`、`docs/dependency-graph.md`
- Linux 部署：`docs/deploy-linux.md`
- Linux 已准备版本的激活与历史自动维护：`./mino admin service upgrade --help`；默认预览，确认升级并通过验收后自动维护旧版本，保留当前及实际前序；完整步骤见 Linux 部署文档。
- 旧安装安全迁入：`./mino admin migrate-legacy --preview --json`（支持 `--apply --confirm` 原子迁移、`--rollback --confirm` 哈希核验回退、并发旧服务 `LEGACY_SERVICE_ACTIVE` 阻断及运行时防空库 `LEGACY_MIGRATION_REQUIRED` 保护）。
- Schema：`docs/schema.md`、`docs/migrations.md`

## 非富途持仓变动回执

`mino admin audit holdings changes` 观察飞书表内的非富途股票和非 MMF 基金数量／身份变化，
不查询券商或改写持仓。后台默认关闭，先在 `holdings.change_monitor.accounts`
显式填写账户，再预览并静默建立基线：

```bash
./mino admin audit holdings changes init --json
./mino admin audit holdings changes init --apply --confirm --json
./mino admin audit holdings changes scan --json
./mino admin audit holdings changes scan --apply --confirm --json
./mino admin audit holdings changes status --json
```

首次初始化不发送历史持仓；真实 scan 会持久结算变化并尝试发送 Agent 回执。
持续运行需另行启用 `holdings.change_monitor.enabled` 及已有 listener，默认 2 秒合并、
60 秒核对、120 秒无后台成功观测标 stale。单次成功不代表后台运行或消息已送达。
完整操作、重复身份 gap、删除确认和回滚边界见
[监听操作手册](docs/holdings-event-listener-runbook.md#non-futu-holdings-change-monitor)。

## 快速开始

以下步骤仅适用于全新个人安装。先核对实际目标路径及 `MINO_CONFIG_FILE`、`MINO_DATA_DIR`
等环境覆盖，确认没有既有配置、旧账本或待迁移数据。已有实例不要重新初始化或改填模板，
应按下方迁移说明及对应迁移/恢复手册处理。

### 1. 安装正式版程序（macOS / Linux）

```bash
bash scripts/install.sh
# 默认安装到 ~/.mino/current（仅安装正式 Release 运行包并校验 CLI，不写入配置或数据）
```

> 如需在本地源码仓库开发，可另行创建仓库内 `.venv` 并安装 `requirements.txt`（详见 `AGENTS.md`）。

### 2. 独立初始化个人配置与 SQLite 三库

先以参数化预览冻结组合名、起算日（默认冻结当日北京时间）与 `~/.mino/` 分区路径，确认后再应用：

```bash
~/.mino/current/mino admin config init --account main --cutover-date 2026-07-01 --manual-only --json
# 核对预演输出的 config_file、data_dir、cutover_date 与 next_step 后确认写入：
~/.mino/current/mino admin config init --account main --cutover-date 2026-07-01 --manual-only --apply --confirm --json
```

> 如需复制完整空白模板手工编辑，仍可使用无参 `./mino admin config init --json` / `--apply --confirm --json`。

随后检查配置并预览、确认初始化 SQLite 三库：

```bash
~/.mino/current/mino admin config doctor --json
~/.mino/current/mino admin storage init --backend sqlite --cutover-date 2026-07-01 --json
# 确认配置日期与参数一致、三库目标为空后建库（此命令不用 --apply）
~/.mino/current/mino admin storage init --backend sqlite --cutover-date 2026-07-01 --confirm --json
```

建库后先查 `./mino account list --json`，按实际需要预演创建首个组合，再确认并回读。
完整步骤见 [安装、运维与兼容入口指引](docs/skill-operations.md) 与 [Agent 操作指引](SKILL.md)。

默认配置路径为 `~/.mino/config.yaml`（可通过 `MINO_CONFIG_FILE` 覆盖），默认数据目录为 `~/.mino/data`（可通过 `MINO_DATA_DIR` 覆盖）。从旧版 `portfolio-management` 升级时，先停用全部旧 `portfolio-*.service/.timer` 单元，再运行：

```bash
./mino admin migrate-legacy --preview --json
./mino admin migrate-legacy --apply --confirm --json
```

如使用飞书后端或通知，编辑 `config.yaml` 配置非密钥路由：

```yaml
feishu:
  agent:
    app_id: ""       # 原 Agent 机器人：全部 Base 读写和消息/回执
    open_id: ""      # 回执接收人
  listener:
    app_id: ""       # 仅 holdings/cash-flow 事件订阅和长连接入口
  app_token: ""
  tables:
    holdings: ""
    nav_history: ""
    cash_flow: ""
    holdings_snapshot: ""
```

两个 App Secret 都不写入 YAML。Linux 生产环境分别通过 systemd encrypted
credential `mino-feishu-agent-app-secret` 和
`mino-feishu-listener-app-secret` 注入。完整配置、迁移和轮换步骤见
`docs/deploy-linux.md`。如果表配置写成 `app_token/table_id`，可以不单独配置
`feishu.app_token`。真实密钥、运行缓存和报告产物不要提交到仓库。

检查配置：

```bash
./mino admin instance --json             # 离线实例版本、主机、路径、后端、库路径与默认账户
./mino admin ls --json                   # 配置、账户映射与环境摘要（兼容入口）；不连接外部服务
./mino admin config init --account main --manual-only --json  # 个人参数化配置预览（无参时预览复制 config.example.yaml）
./mino admin config init --account main --cutover-date 2026-07-01 --manual-only --apply --confirm --json  # 仅首次创建；不会覆盖已有配置
./mino admin config inspect --json       # 默认仅显示显式配置项；--all 查看全部支持键；--key K1,K2 精确查询
./mino admin config doctor --json
```

`mino --schema` 输出完整自描述命令树。`mino admin config init` 只创建非密钥模板，使用权限
`0600`；填写实际账户和非密钥配置后，再运行 `mino admin config doctor`。Agent/Listener
Secret 仍按部署环境的 systemd credential 或 macOS Keychain 流程交付，不能放进
命令参数或 YAML。`mino admin config inspect` 只显示 Futu 映射中的账户名，不输出
broker `acc_id`。

## 日常命令

只读查询与对账单导入：

```bash
./mino account list --json
./mino holding list --account demo --json
./mino holding import --account demo --broker 盈透 --snapshot-as-of 2026-08-15 --operation-id op-001 --file holdings.csv --json
./mino holding import-status --account demo --operation-id op-001 --json
./mino cash balance --account demo --json
./mino valuation overview --account demo --json
./mino valuation allocation --account demo --group-by asset_type --json
./mino performance nav --account demo --period ytd --json
./mino snapshot list --account demo --json
./mino quality status --json
./mino incidents list --json
# 首次配置显式 Futu 账户映射；输出包含敏感 acc_id，不得记录或提交
./mino admin audit futu accounts --market US --json
```

质量 producer 由受控定时任务执行 `mino admin job quality-refresh --json`，原子发布最近一次
`investment.quality_status.v1` artifact。HTTP `GET /quality/status` 只读取该
artifact，不会触发 OpenD 刷新、飞书写入或重新计算；它使用独立
`MINO_QUALITY_READ_TOKEN`。`/health=ok` 只表示进程可用，不表示持仓、现金或 NAV
可信。Linux 安装器可显式启用独立的 `mino-quality-refresh.timer`，默认每
15 分钟刷新一次；它和 holdings/NAV 写入 timer 相互独立。

`mino admin audit futu accounts` 只调用 OpenD 账户列表，不读取余额/持仓、不发飞书、不写
业务数据；空、不完整或重复账户列表会 fail closed。操作者核实 REAL 账户并完成
账户映射后，仍须先运行 `mino admin config doctor` 和同步 dry-run。

日净值记录（运维命令组）：

```bash
# 正式结算与手工净值记录（单日覆盖须单户单日，先 --overwrite 预览并传 --expected-plan-sha256 与修订 --reason）
./mino admin job nav-summary --account demo --json
./mino admin job nav-record --account demo --write --confirm --json
./mino admin job nav-close --account demo --write --confirm --json
./mino admin job daily --account demo --write --confirm --json

# dry-run，默认取运行日前最近业务日
./mino admin job daily-job --json

# 多账户真实写入
./mino admin job daily-job --accounts acct-a,acct-b --write --confirm --json

# 先核对并同步富途现金、货币基金和证券持仓（默认 --scope all；仅现金/货基/在途可加 --scope cash-mmf），再估值并写 NAV
./mino admin audit futu sync --account demo --write --confirm --json
./mino admin audit futu sync --account demo --scope cash-mmf --json
./mino admin job daily-job --account demo --write --confirm --json

# 手工指定 NAV 日期
./mino admin job daily-job --accounts acct-a,acct-b --nav-date 2026-05-22 --write --confirm --json
```

由 OM 或手动请求触发的持久后台富途刷新在成功写入并核验可信的股票/ETF 数量变化后，通过同一 Agent
发送简短回执；无变化、仅成本或 MMF 更新保持静默。回执复用 PM 的标题、类型、
状态和“持仓变化”字段；去重、重试及恢复边界见 [Runbook](docs/runbook.md)。

[富途独立成交监听](docs/futu-deal-listener.md) 默认关闭（`futu.listener.mode: "off"`），
现有部署继续由 OM 触发成交刷新。观察模式只记录脱敏统计。完成单一来源交接后，
监听按账户合并成交信号并全量核对持仓和现金。正常成交静默，持续异常和已告警后的
恢复才发送提醒。单独关闭某个账户的监听不影响手动或定时同步。

货基互转可用 `mino admin audit futu mmf-record` 录入 App 凭证。选择对应账户最近一次
已验证的富途同步快照，填写凭证 ID、申请日期、方向、原币金额、来源侧已扣金额和
目标侧已入账金额。默认预览，确认后用 `--confirm` 写入本地对账记录。
余额快照更新后，用新快照以及同一个凭证 ID 确认最新扣款、到账状态。

`mino admin audit futu mmf-reconcile` 按清算日读取 OpenD 基金申购、赎回流水。
预览查看候选流水，再用 `--flow-id` 明确选择归属于该凭证的记录并加上
`--confirm`。已核销金额同时受已入账金额约束。外部出入金仍通过
Cash Flow 管理。

账户级在途资产与逐笔货基互转属于两类不同数据：OpenD 的账户级 `pending_asset`
并非仅用于诊断，而是在 `mino admin audit futu sync --write --confirm` 成功后自动同步为独立持仓
`CNY-FUTU-PENDING`（富途在途资产，`asset_type=other`、归类另类资产；不计入现金或
货基小计，但计入总资产、估值持仓、日报和正式 NAV 的 `pending_asset_value_cny`，
历史兼容 `stock_value` 列继续表示含在途在内的全部非现金资产且不重复加总，详见
[`docs/valuation.md`](docs/valuation.md#futu-pending-assets)）。它代表账户级在途汇总，
不等同于单笔赎回或可用现金。旧的共享文件逐笔货基互转调整（`CNY-MMF-TRANSIT`）已不再
注入持仓估值或正式 NAV，也不会叠加在 `CNY-FUTU-PENDING` 之上。`mino cash balance`
只读查询时会区分账户级 `CNY-FUTU-PENDING` 与本地已确认的逐笔货基互转在途
（按账户、券商及币种汇总的已确认货基互转在途 `mmf_transit` /
`mmf_transit_totals_by_currency` 可通过 `--json` 查看）；
当账户已存在非零 `CNY-FUTU-PENDING` 时，不会把逐笔货基互转重复累加进 `pending`。

如需将手工确认的逐笔货基互转证据共享给其他消费方（如同机 OM），可将
`FUTU_MMF_FUNDING_DIR` 配置为相同的绝对路径；PM/Mino 为唯一写入方。确认凭证或入账
状态后，使用 `mino admin audit futu mmf-publish --account <账户>` 预览，加 `--confirm`
原子发布到 `<目录>/<账户>.json` 并读回核对；录入新凭证时会先将旧文件标记为 `unverified`。
其他消费方读取该文件时若缺失或快照不匹配会判定待核实，但 Mino 自身持仓估值与正式 NAV
以 `CNY-FUTU-PENDING` 为准，不再叠加或受该共享文件阻断。需基于已核验的早间同步快照续跑
NAV 时，可使用 `scripts/mino_scheduled_job.sh morning-resume`，它直接执行 `daily-job`
并保留正式 NAV 的快照门禁。

`mino admin audit futu sync` 真实写入完成后会通过配置的飞书应用（`receipt.bot="mino"`）发送成功或失败回执；
dry-run 不发消息。回执、Agent 对话和全部 Base 读写都使用
`feishu.agent.app_id`、Agent systemd credential 和
`feishu.agent.open_id`。Listener 应用只接收 holdings/cash-flow 变更事件，
不拥有 Base 业务读写或消息发送权限。旧 `feishu.bitable.*` /
`feishu.conversation.*` / `feishu.receipt.*` / `OM_FEISHU_BOT_*` 只用于迁移识别，生产 secure
mode 不接受明文 Secret。通知失败会记录在返回值的 `receipt` 字段，不会覆盖
已经完成的 holdings 同步结果。富途分币种现金 `cn_cash/us_cash/hk_cash` 用带来源的 FX
折算后写回富途名下的 `CNY-CASH`，货币基金用 `fund_assets` 更新独立的 `CNY-MMF`，
账户级在途资产 `pending_asset`（CNH 口径按 1:1 记为 CNY）更新独立的
`CNY-FUTU-PENDING`（`asset_type=other`）。三条记录分别回读核验，并检查同一快照下的
券商分解恒等式 `cash + fund_assets + market_val + pending_asset ≈ total_assets`
（容差 RMB 0.03），按各自口径计入总资产与 NAV。富途外部出入金和净值份额仍由 Cash Flow 流程
核验。

`nav.accounts` 是每日结算及业务影子对账的共享账户范围，**必须显式配置为非空账户列表**（不再隐式假设旧默认账户，未配置时 fail closed 且不扩大到全部账户）。`futu.profiles` 仅控制需要同步的富途账户范围，与 `nav.accounts` 分离配置；纯手工账户可仅配置 `nav.accounts` 而保留 `futu.profiles: {}`。
历史非结算账户仍保留持仓、交易、现金流和历史 NAV 查询及独立历史维护入口，不参与每日结算。
显式传入范围外账户会在结算、同步或通知前拒绝；`include_disabled_accounts` 不绕过此范围。
省略账户时，daily-job 仅从当前持仓中发现 `nav.accounts` 范围内账户；结果的 `configured_accounts` 和
`complete_account_scope` 区分完整范围与单户结果。自定义部署应显式设置自己的 `nav.accounts`，
单户调用只能选择其中账户。

`daily-job` 是单账户和多账户的统一入口。未显式传 `--nav-date` 时，它会取运行日前最近业务日。只有带受支持 `details.finality`、明确 `status=final` 且日期匹配的同日记录才会幂等返回 `skipped_existing_nav`；旧记录、手工记录或 finality 不匹配会阻断为 `existing_nav_not_final`，不会因“行已存在”而误判完成。真实执行完成后会通过同一配置的飞书应用发送一条多账户 NAV 汇总回执；dry-run 不发送，通知失败不会覆盖 NAV 写入结果。

如果 daily-job 在估值完成后被 cash-flow gate 阻断，可在处理 blocker 后使用其
`valuation_ref` 重放；旧失败记录需先按两步 digest 确认生成历史证据。完整流程见
`docs/nav-valuation-evidence-replay.md`。

Cash Flow 主要入口是飞书多维表手工录入。系统只接受带 broker 的外部
`DEPOSIT/WITHDRAW`，scanner 只发现、不写 holding：

```bash
./mino cash-flow effect list --account demo --json
./mino cash-flow effect preview \
  --account demo \
  --effect-id EFFECT_ID \
  --action apply_delta --json
./mino cash-flow effect confirm \
  --account demo \
  --effect-id EFFECT_ID \
  --preview-hash PREVIEW_HASH \
  --action apply_delta \
  --confirm --json
```

非 Futu 出入金预览必须选择 `apply_delta`（当前 CASH 尚未计入）或
`already_reflected`（人工余额已经计入）。非 Futu 买卖、费用和结算导致的
Holdings 变化仍由人工维护，scanner 将当前值视为权威 baseline；Futu
仍以 OpenD 绝对现金观测为准。

发现回执区分 Cash Flow 与 Holdings 现金变动；已自动接受的现金基线显示
“已处理，无需操作”，真实待处理项仍提示 review。Holdings 事件监听可为明确
标记为境内基金（六位代码）或港股的非富途记录补齐空名称，仅接受市场与代码
匹配的腾讯名称证据。已有名称保留，证据缺失、歧义或查询失败转人工修复；普通
NAV/校验读取不触发补全。币种按有来源的离线代码目录校验；已审核的 HDK → HKD
拼写规则只提供待确认建议，必须显式确认当前 case 才能写回，不会随名称自动补全
一起修改。无效币种不能通过保留当前值解除 NAV 阻断。激活与验证见
[`docs/holdings-event-listener-runbook.md`](docs/holdings-event-listener-runbook.md)。

另有默认关闭的 Agent 单记录补名接口：先预览、再显式确认，仅允许已授权记录的
非富途港股空名称补全，不开放币种或任意字段改写，也不自动发送通知。启用、
鉴权和结果状态边界见 [Agent 单记录入口](docs/agent-holding-name-interface.md)。

确认 hash 绑定当前 Feishu fact、fresh holding 和全部目标；任一变化都要求重新
预览确认。正式 NAV 同时要求 generated FX fields 与 holding effects 完成。
完整操作和激活步骤见 `docs/cash-flow-effects-runbook.md`。
仅 `updated_at` 变化且原完成证据齐全时，新审计版本保留完成状态，不重复影响现金。
旧 pending 的恢复是单独的账户级精确计划维护操作，默认只读，不随扫描自动执行。

生产 installer 生成五组独立 timer：周一至周六 `08:10 Asia/Shanghai` 先核对
已配置富途账户现金、货币基金和证券持仓，再单次执行
`mino admin job daily-job`；周一至周五 `17:10` 重复富途核对但不
写 NAV；Cash Flow scanner 每 15 分钟运行一次；NAV 回执 dispatcher 每 5
分钟重试本地 outbox；独立的 `mino-sqlite-backup.timer` 默认每日 `03:30`
通过 `scripts/mino_scheduled_job.sh sqlite-backup` 生成一致恢复集热备
（需显式启用 `--enable-sqlite-backup-timer`）。完整 Futu 同步位于外层调度脚本，不属于 `daily-job`。

写入保护：

- 默认 `dry_run=true`
- 本节 NAV/同步命令真实写入使用 `--write --confirm`；业务资源通常使用
  `--apply --confirm`；建库使用 `--confirm`，不用 `--apply`。现金影响确认须以
  `--preview-hash` 绑定本次预览并带 `--confirm`，不用 `--apply`。具体参数以各命令帮助为准
- 默认不覆盖同日已有 NAV
- NAV 日期为非交易日时默认跳过，可用 `--force-non-business-day` 明确覆盖

## 本地服务

```bash
python scripts/service.py start
python scripts/service.py status
curl http://127.0.0.1:8765/health
curl 'http://127.0.0.1:8765/api/v1/accounts/overview?accounts=acct-a,acct-b'
curl -X POST http://127.0.0.1:8765/api/v1/analysis/valuation-evidence \
  -H 'Content-Type: application/json' \
  -d '{"accounts":["demo"],"supplemental_codes":["NVDA"]}'
```

`./mino` 提供本地直连业务与运维能力。个人本机后台运行可直接独立启停 API 与 Web：

```bash
./mino admin service api start --json
./mino admin service api status --json
./mino admin service web start --json      # 需先由本人在本机私密终端执行 ./mino admin auth init
./mino admin service web status --json
./mino admin service web stop --json
./mino admin service api stop --json
```

两者在关闭启动终端后继续运行，主机重启后手动启动，默认不注册系统服务；运行日志默认位于 `~/.mino/logs/`，网站认证与状态默认位于 `~/.mino/web/`。`python scripts/service.py {start,status,stop,restart}` 复用同一后台控制器管理本机 API。Linux 受管 systemd 部署通过独立入口 `sudo ./.venv/bin/python scripts/install_linux.py --apply --enable-api-service` 显式启用 `mino-api.service`；安装器只生成 loopback unit，不会自动启用。

HTTP 服务默认只绑定 `127.0.0.1` / `localhost` / `::1`。单进程 `scripts/serve.py` 强制禁用代理头改写（`proxy_headers=False`），`/api/v1/*`（含 `/api/v1/agent/*`）、`/health`、`/quality/status`、`/nav/record`、`/daily-nav-job`、`/report/*` 与 `/internal/*` 均严格限定 loopback（非 loopback 固定返回 `403 LOOPBACK_ONLY_ROUTE`）。启用 `service.lynx_api.enabled: true` 并配置非通配私网/Tailscale `service.lynx_api.bind_host` 后，同一进程额外绑定第二个私网套接字，仅暴露 `/api/lynx/v1/*`，并强制校验 `service.lynx_api.allowed_cidrs` 与 Bearer Token（经 systemd encrypted credential `mino-lynx-api-token` 或 macOS Keychain 交付）。
`/api/v1/analysis/valuation-evidence` 虽使用 POST 承载有界查询体，但不写持仓、NAV 或其他 portfolio 事实；它为同机 options-monitor 返回多账户非期权持仓、补充标的报价和显式 FX 证据。所有账户共享一个绝对 `price_timeout` deadline 和同一批去重行情/FX 快照；截止时返回 `success=true/status=partial` 及已完成证据，不会继续启动后续行情请求。
`holdings_scope=non_futu` 只返回非富途 Holdings 估值，并附完整原始 broker 清单供 OM 预检；报价与汇率可读取本地缓存或请求数据源，但不清理过期报价，也不写缓存或持仓索引。默认 `all` 保持原有调用口径和行情缓存刷新行为。

## 日报与发布

正式日报数据和 HTML 入口只有：

```bash
python scripts/publish_daily_report.py --account demo
# 如确实要随日报写 NAV：
python scripts/publish_daily_report.py --account demo --write-nav --confirm
```

它会优先调用服务端 `daily_report_bundle`，用同一个估值快照完成 NAV 预览、日报 payload 和 HTML 数据组装；默认仍会写 HTML 静态产物，但不会写 `nav_history`。只有显式传 `--write-nav --confirm` 才持久化 NAV，且仍默认拒绝覆盖同日记录。`scripts/generate_daily_report_html.py` 只是 renderer，不负责拉数据。

旧的日报公网域名已经失效。当前发布只保证生成本地静态产物：

- `reports/investment-daily-YYYY-MM-DD.html`
- `reports/latest.html`
- `<publish_root>/investment-daily-YYYY-MM-DD/index.html`

输出中的 `public_url` 固定为 `null`，`public_url_status=disabled`。

日报是可离线分享的单文件 HTML，展示账户、NAV 日期、快照时间和本次记录状态，
区分预览与已记录。估值提示在资产摘要之前，金额统一标注 CNY，未知值显示为
“—”；手机端保留持仓数量和券商信息，支持深色模式与打印。

## Linux 定时运行

生产部署建议把代码、配置和运行数据分开：

```text
/opt/mino/current
/etc/mino/config.yaml
/etc/mino/mino.env
/var/lib/mino/data
/var/lib/mino/reports
```

用户程序安装使用跨平台（macOS / Linux）的 `scripts/install.sh`，默认下载最新正式 Release 的 `mino-X.Y.Z.tar.gz` 与 `SHA256SUMS`（校验非草稿、非预发布状态与摘要），安装到 `~/.mino/current`（可通过 `--dir` 指定），创建 `.venv`、安装依赖、执行 `pip check`、`./mino --version` 与 `./mino --schema` 后即结束。它**只安装程序**，不写配置、不建库、不启服、不注册系统服务；遇已有或残缺目录即停。

运行包保留配置模板、运行时 schema、操作文档与安装/升级准备/受管部署脚本，不包含测试、开发/评审记录或软件发布工具。GitHub 自动生成的源码归档使用同一白名单；开发请使用完整 Git checkout。

Linux 受管 systemd 部署与版本升级准备各使用独立入口：

- Linux 受管部署：`scripts/install_linux.py`（在已准备好的应用目录使用 `./.venv/bin/python scripts/install_linux.py`）
- macOS 受管 LaunchAgent 部署：`scripts/install_macos.py`
- 版本升级准备（在线或离线共享 wheel）：`scripts/prepare_release.sh --ref vX.Y.Z --dir /opt/mino/releases/X.Y.Z [--wheel-dir <wheels>]`
- 受控 Linux 版本激活与回滚：`./mino admin service upgrade`

`--apply` 前必须先停禁旧 `portfolio-*` 单元并配置 encrypted credentials；安装器只检查名称和文件元数据，不接收或生成 Secret。以下命令在已准备好的应用目录（默认 `/opt/mino/current`）执行：

```bash
cd /opt/mino/current
sudo ./.venv/bin/python scripts/install_linux.py --apply
sudo systemctl start mino-feishu-preflight.service
sudo systemctl status mino-nav-daily.timer mino-futu-evening.timer \
  mino-cash-flow-scan.timer
```

首次运行不会自动启用 timer；确认配置后再显式启用：

```bash
cd /opt/mino/current
sudo ./.venv/bin/python scripts/install_linux.py --apply --enable-timer

# 如需供同机 options-monitor Copilot 读取，再独立启用 loopback API
sudo ./.venv/bin/python scripts/install_linux.py --apply --enable-api-service

# 独立启用每 15 分钟质量 artifact 刷新
sudo ./.venv/bin/python scripts/install_linux.py --apply --enable-quality-timer
```

完整步骤见 `docs/deploy-linux.md`。安装器使用版本化的
`scripts/mino_scheduled_job.sh` 编排独立 `mino admin audit futu sync` 和
`mino admin job daily-job`。正式富途账户 NAV 使用保存的早间同步证据，期权按对应市场
收盘价估值。

## 配置优先级

配置统一由 `src/config.py` 读取：

1. 命令行参数
2. 环境变量（规范 `MINO_*`；旧 `PM_*`/`PORTFOLIO_*` 仅在对应 `MINO_*` 未设时识别，同时设置且值不一致时 fail-closed 报错）
3. `config.yaml`（默认 `~/.mino/config.yaml`）
4. 默认值

常用环境变量：

- `MINO_CONFIG_FILE`
- `MINO_SERVICE_URL`
- `MINO_DATA_DIR`（默认 `~/.mino/data`）
- `MINO_WEB_STATE_DIR`（个人默认 `~/.mino/web`；Linux 受管部署默认 `/var/lib/mino/web`）
- `MINO_LOGS_DIR`（默认 `~/.mino/logs`）
- `MINO_STORAGE_BACKEND`（对应 `storage.backend`，支持 `sqlite` / `feishu`，纯空白值会显式报错）
- `MINO_SQLITE_DB_PATH`（对应 `storage.sqlite.path`，未设置时默认 `<data.dir>/portfolio.sqlite3`）
- `MINO_FEISHU_NOTIFICATIONS_ENABLED`（对应 `notifications.feishu.enabled`，`feishu` 后端默认 `true`，`sqlite` 后端默认 `false`；关闭后跳过飞书通知发送，但不移除 `feishu` 存储后端所需凭据；非法布尔值会显式报错并拒绝发送）
- `MINO_LYNX_API_ENABLED` / `MINO_LYNX_API_BIND_HOST` / `MINO_LYNX_API_BIND_PORT` / `MINO_LYNX_API_ALLOWED_CIDRS`（启用 `service.lynx_api.enabled` 时要求非通配的私网/Tailscale/loopback IP 与 1–65535 合法端口；Bearer Token 须通过 systemd encrypted credential `mino-lynx-api-token` 及可选 `mino-lynx-api-read-token` / 轮换备选凭据或 macOS Keychain 注入，不写入 YAML，也不保留空串/空列表占位键）
- `MINO_BACKUP_ONLINE_QUIESCE_ENABLED`（对应 `service.backup_quiesce.enabled`，开启后允许 `mino admin storage backup --quiesce-mode online` 经 loopback `/internal/backup-quiesce/*` 协调在线一致热备）
- `MINO_BACKUP_DIR` / `MINO_BACKUP_QUIESCE_MODE` / `MINO_BACKUP_TIMEOUT`（`scripts/mino_scheduled_job.sh sqlite-backup` 输出根目录、静默模式 `online|maintenance` 与锁超时秒数）
- `MINO_REPORTS_DIR`
- `FUTU_OPEND_HOST` / `FUTU_OPEND_PORT`（NAV 交易日历查询）
- `FEISHU_AGENT_APP_ID`
- `FEISHU_AGENT_OPEN_ID`
- `FEISHU_LISTENER_APP_ID`
- `FEISHU_APP_TOKEN`

> **SQLite 主库与一致恢复集运维边界**：`storage.backend: sqlite` 以本地 WAL SQLite（`portfolio.sqlite3`）作为业务真源，单事务原子写入 `nav_history` 与 `holdings_snapshot`，且**普通启动与 `create_storage()` 不会静默建库**（缺库或结构漂移会显式报错拒绝；检测到未迁移旧库时以 `LEGACY_MIGRATION_REQUIRED` 阻断）。
>
> - **冷启动建账**：先在配置中设定一致的 `cash_flow.effects.cutover_date`，再在无遗留账务队列/证据的空目录执行 `./mino admin storage init --backend sqlite --cutover-date YYYY-MM-DD --confirm`，一次性创建权限 `0600` 的三库（`portfolio.sqlite3`、`cash_flow_effects.sqlite3`、`mino_operation_state.sqlite3`，`write_seq=0`）。
> - **只读导出**：`./mino admin storage export-readonly --out <file>.sqlite3 --json` 仅产出只读分析或新环境冷导入快照与 `.sha256`，禁止直接替换已有运行目录续写。
> - **一致恢复集热备**：`./mino admin storage backup --mode consistent-recovery --out <empty_dir> --quiesce-mode <maintenance|online> --timeout 30 --json` 持有 `${MINO_DATA_DIR}/locks/host-quiesce.lock` `LOCK_EX` 同步采集三库、证据目录、补偿日志及外置 `FUTU_MMF_FUNDING_DIR` 清单并写 `manifest.json`；`maintenance` 模式用于停服务维护窗与迁移切库，`online` 模式通过 loopback `/internal/backup-quiesce/*` 协调短窗静默（需显式开启 `service.backup_quiesce.enabled: true`，未开启时显式以 `ONLINE_QUIESCE_NOT_ENABLED` 拒绝）。
> - **空目录恢复验收**：`./mino admin storage restore --from <dir> --target-data-dir <empty_dir> [--expected-manifest-sha256 <sha>] --json` 默认 `--verify-only`，加 `--apply --confirm` 恢复到空目录并清除旧 `quality/status.v1.json`，恢复后须执行 `./mino admin job quality-refresh --json`。
> - **旧安装安全迁入**：`./mino admin migrate-legacy --preview --json` → `--apply --confirm --json` → `--rollback --confirm --json`（绝不删改源文件，检测并发旧服务阻断）。
> - **飞书专用入口**：飞书多维表专用入口（事件监听、持仓变更监控、多维表架构迁移）在 `sqlite` 模式下显式以 `FEISHU_BACKEND_REQUIRED` 拒绝。

## 代码边界

```text
src/
├── cli/                  # 唯一产品 CLI（11 个投资业务资源 + admin 运维命令组 + --schema 自描述）
├── service/              # HTTP (OM V1 + Lynx V1)、鉴权/隔离与 PortfolioService 应用边界
├── app/                  # 账户、合并账簿、现金、手工持仓、估值、NAV、绩效/快照查询、日报 payload 等编排服务
├── domain/               # NAV 公式、区间指标、快照对比、80 位 Decimal 组聚合、券商策略、收益/风险等纯计算
├── pricing/              # 行情服务、provider、缓存策略、汇率
├── storage/              # 存储协议与工厂（PortfolioStorageProtocol / create_storage）及 sqlite/ 主库引擎
├── feishu/               # Feishu 表级 repository 和薄 mixin
├── maintenance/          # legacy_migration、nav_history repair/backfill、SQLite 迁移、service_units、release_upgrade
├── portfolio.py          # 兼容 facade，委托 app/domain
├── price_fetcher.py      # 兼容 facade，委托 pricing
└── feishu_storage.py     # FeishuStorage 门面（实现 PortfolioStorageProtocol）
```

新业务优先进入 `src/service/application.py` 和 `src/app/*`；纯计算进入 `src/domain/*`；行情源进入 `src/pricing/providers/*`。不要把新业务继续塞进 `skill_api.py`、`PortfolioManager` 或 `PriceFetcher`。

## 验证

```bash
python3 -m pytest tests -q
python3 -m scripts.export_om_openapi --check
python3 -m scripts.export_lynx_openapi --check
git diff --check
python3 -X pycache_prefix=/tmp/pm_pycache -m compileall src skill_api.py scripts/mino.py scripts/publish_daily_report.py
```

## 文档

- 开发流程：[AGENTS.md](AGENTS.md)；产品约束：[docs/product.md](docs/product.md)；开发经验：[LESSONS.md](LESSONS.md)
- `docs/INDEX.md`：项目地图
- `docs/runbook.md`：日常运维和排障
- `docs/service.md`：HTTP/service API
- `docs/deploy-linux.md`：Linux 安装和 systemd timer
- `docs/schema.md`：飞书多维表字段
- `docs/dependency-graph.md`：依赖方向图

## License

MIT
