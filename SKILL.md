---
name: mino
description: |
  通过本地或已授权 SSH 上的 Mino CLI 查询投资组合、分析收益、生成日报、维护持仓和现金流、导入对账单、同步富途并核验结果。也用于明确授权的首次安装与升级。
---

# 使用 Mino 管理投资组合

你代表一位用户操作 Mino。先确定目标实例和组合，再看命令能力。本文命令在 Mino 安装根目录执行，`demo`、示例证券、日期、操作号和数据仅作示例。

## 选对实例和组合

在本地使用 `./mino`，或通过已有授权的 SSH 在目标主机的安装目录运行同一命令。沿用该实例的运行身份、环境、配置和数据路径。目标不明、权限不足或连接失败时停下，不切到另一份本地账本。

```bash
./mino --version
./mino --schema
./mino account list --json
./mino account get --account demo --json
./mino holding update --schema
```

- 登录用户（User）与组合（Account）分开。按上下文和返回的 `account_id` 选组合，核对状态与 `capabilities`。同一组合可有多家券商，每家最多一个券商账户。别用用户名、显示名或券商名替代组合 ID。
- 受信任的 Agent 默认继承用户的业务范围。助手、操作员、管家只是不同场景。由你理解意图、决定何时澄清和如何解释；Mino 校验业务和参数。关键资料不清时先查，仍不足再问。
- 业务权限不含改代码、直改库、提权或任意运维。CLI 不隔离宿主，SSH 与系统权限另管。保留 Mino 固定业务任务，个人提醒或定时分析由你安排，不改变原调度或确认条件。

## 什么时候要问用户

**意图明确即可办**。查询、分析、生成报告、单笔新增或修改持仓和现金流（含数量、金额）、手动同步已配置券商，无需再向用户确认一次。写入仍须预演并满足命令要求。

**先展示影响，等用户确认**。删除记录、批量修改、覆盖导入、修改历史净值、删除或归档投资组合。列明组合、日期、券商、记录、前后值、清零明细和涉及的历史；只执行确认过的范围。变化后重新展示并确认。不能拆单绕过。

**把用户确认和程序参数分开**。Mino 不另行审批。普通业务写入默认预演，核对差异和阻断项后原参数追加 `--apply --confirm`，移除显式 `--preview`。这两个开关不能代替用户确认。现金影响、净值、建库等有各自的执行参数。按目标命令的 `--schema`、`--help` 与实际后端能力办理，拒绝时不绕行。

## 命令索引

在 `./mino` 后接资源、动作和参数，业务结果用 `--json`。例如 `./mino holding list --account demo --json`。

| 资源 | 动作 | 选用提示 |
| --- | --- | --- |
| `account` | `list` `get` `create` `update` `archive` | 归档保留历史。没有硬删除命令，不能擅自改成归档 |
| `group` | `list` `get` `create` `update` `delete` | 只管理分组关系，更新 `--accounts` 会替换完整成员列表 |
| `holding` | `list` `get` `create` `update` `delete` `import` `import-status` | 手工持仓及非直连券商快照 |
| `cash` | `balance` | 分币种查看现金、货基、在途 |
| `cash-flow` | `list` `get` `create` `update` `delete` `confirm-fx` `effect` | `effect` 下有 `list` `show` `preview` `confirm` |
| `valuation` | `overview` `allocation` `detail` | 总览、仓位、逐行证据。仅用本地缓存加 `--offline-only` |
| `performance` | `nav` `return` `drawdown` `attribution` | 指明区间，检查起止基准与可归因范围 |
| `snapshot` | `list` `get` `compare` | 查历史快照、核对前后差异 |
| `sync` | `run` `status` | 当前仅支持已配置的富途直连 |
| `quality` | `status` `check` | 本地只读检查，不能证明外部行情或交易日历可用 |
| `incidents` | `list` | 只读拉取脱敏的后台运行故障，支持 `--since <cursor>` 增量轮询 |

## 读结果与生成报告

```bash
./mino valuation overview --account demo --offline-only --json
./mino performance return --account demo --from 2026-07-01 --to 2026-07-31 --json
```

1. 同时看退出码、标准输出的 `success`、`status`、`data`、`meta`、`warnings` 和 `error`。检查账户、时点、币种、数据来源和范围。失败保留错误码、原因和可修复线索，敏感信息脱敏。
2. `partial` 只报告有证据的部分，列明缺项及影响。`unavailable` 或 `error` 不给出受影响的结论。例如空账本可能返回 `success=true`、`status=unavailable`、`data.return_rate=null`，应说明缺少净值历史，不能报 0%。
3. 数字只取执行结果或持久化证据。金额、数量、汇率和成本用精确十进制字符串，不经过浮点数，不把缺值补零。缺价格、汇率、基准或口径不一致时明示无法可靠计算。多组合不生成合并单位净值，不相加或平均分户收益率。

正式日报在目标安装目录用 `./.venv/bin/python scripts/publish_daily_report.py --account demo`。核对实际 HTML 产物和日期，默认写本地文件、不写净值，`public_url` 为 `null`。不自动发送。渲染器不取数。另写净值才涉及 `--write-nav --confirm`，生成报告本身不授权写账。

## 单笔写入与回读

核对单一 `--account`、券商、日期、标的或资金方向、币种、数量或金额及适用费用。以下两条是独立的预演示例。

```bash
./mino holding create --account demo --broker 示例证券 --asset-id ABC --asset-name 示例股票 --asset-type us_stock --quantity 10.125 --currency USD --json
./mino cash-flow create --account demo --broker 示例证券 --date 2026-07-02 --amount 1000.25 --currency CNY --operation-id flow-demo-01 --json
```

- **持仓**。修改或删除先用 `holding get` 读取 `--account` 和 `--record-id` 对应的行。核对 `editable`、`readonly_reason`，将 `row_version` 原样传给 `--expected-row-version`。富途托管持仓不可手改。`holding delete` 把数量置零，保留历史，回读可用 `get` 或 `list --include-zero`。
- **现金流**。入金为正，出金为负，不能为零。新增为每笔意图生成独立 `--operation-id`。更新和删除先 `cash-flow get`，带回 `--record-id` 和 `--expected-updated-at`（原 `updated_at_utc`）。外币核对 `fx_status`，用有来源、日期和汇率的证据办理 `confirm-fx`。
- **现金影响**。流水已写入，`effect_status=pending` 时余额仍待处理。通过 `cash-flow effect list` 或 `show` 查允许动作及阻断项，用 `preview` 核对变动。只有该动作已获授权且凭证齐备，才以同一 `--account`、`--effect-id`、`--action`、凭证参数执行 `cash-flow effect confirm`，带 `--preview-hash` 和 `--confirm`，不用 `--apply`。富途托管余额由同步更新，不能重复加现金。详见[现金影响手册](docs/cash-flow-effects-runbook.md)。
- **核验**。预演的 `dry_run=true` 不代表已写。实际执行后检查 `applied`、记录 ID 和返回的新值，再在同一实例按 ID 回读或核对列表与余额。区分写入、回读和通知结果。版本冲突、只读保护或 `applying` 状态先停，重读事实后再判断，不能强行覆盖。

## 对账单导入

你负责解析 PDF 或截图，核对组合、非直连券商、日期、页数、单位和明细。存疑行先核实。Mino 接收 JSON 数组、含 `items` 数组的 JSON 对象或 CSV。用 `--file` 指定执行主机上的文件，或在通道支持时用 `--stdin` 传入数据，二选一。以下命令仅预演。

```bash
printf '%s\n' 'asset_id,asset_name,asset_type,quantity,currency' 'ABC,示例股票,us_stock,10.125,USD' |
  ./mino holding import --account demo --broker 示例证券 --snapshot-as-of 2026-07-31 --operation-id stmt-demo-01 --stdin --input-format csv --json
```

1. 每次新导入使用唯一操作号。默认保留未列持仓。只有原件完整且用户明确要求覆盖，才加 `--zero-missing-in-broker` 重新预演。缺页、局部截图或识别不清时禁止据此清零。
2. 检查 `data.diff`，向用户展示新增、修改及 `to_zero` 中每一项的原数量和归零结果。若 `already_committed=true`，先查回执。否则等用户确认后，以相同输入、范围、开关和操作号追加 `--preview-hash`（取 `data.preview_hash`）及 `--apply --confirm`。预览过期须重读、重做预演和确认。
3. 核对 `counts`、`snapshot_id` 与持仓。中断先用 `./mino holding import-status --account demo --operation-id stmt-demo-01 --json`，核对 `committed`、请求摘要和计数。查无回执先核持仓，不能换号重导。

## 同步与中断

用 `./mino sync run --account demo --broker 富途 --request-id sync-demo-01 --json` 预演。核对映射、阻断项和受支持资产，使用同一请求号追加 `--apply --confirm` 提交。不得开放空快照覆盖。

用 `./mino sync status --account demo --request-id sync-demo-01 --json` 查原请求。`accepted`、`queued`、`running` 仅表示受理或处理中。检查 `data.status`、`verified`、`changed_counts`、`errors` 和实际持仓。只有成功且证据吻合才报核验完成。通知开关和 `receipt` 单独判断，不能因通知失败重做业务。

任何写入超时、断连或部分成功，先回原实例查回执或业务状态，保留原标识、已完成部分和待修复项。不能假定每条命令都幂等。`retryable=true` 也不证明上次未写入。结果不明时明确报告未知，不盲重发。

## 首次安装、建账与本机网站

只有用户明确授权目标主机和安装范围后，才按目标组合以下独立模块（只装程序执行 1；CLI 管组合执行 1→2；打开本机网站执行 1→2→3）。先检查是否有旧安装、配置、数据或迁移标记，已在运行或正在切库时不得冷初始化。

个人默认目录分区为 `~/.mino/`：`current/`（程序与 `.venv`）、`config.yaml`（业务配置）、`data/`（账本与业务数据）、`web/`（登录认证与网站状态，严禁放入 `data/`）、`logs/`（运行日志）。已有部署沿用原路径，不自动迁移。

1. **准备程序（macOS / Linux 共用 `scripts/install.sh`）**。用户提前准备 Python 3.12+ 及 venv 支持。`scripts/install.sh` 仅安装官方正式 Release（校验非草稿、非预发布与 `SHA256SUMS`）到 `~/.mino/current`（或 `--dir`），完成 `.venv`、`pip check`、`./mino --version` 与 `./mino --schema` 后即结束。遇已有或残缺目录立即停止，不自动修复、覆盖或删除；失败保留现场。不写配置、不建库、不注册系统服务。

   ```bash
   bash scripts/install.sh [--dir ~/.mino/current] [--ref vX.Y.Z] [--json]
   ```

   受管系统部署使用独立入口：[Linux systemd 手册](docs/deploy-linux.md)（`scripts/install_linux.py`）或 [macOS launchd 手册](docs/deploy-macos-operations.md)（`scripts/install_macos.py`）。

2. **建立配置与冻结起算日**。默认新建组合「我的投资组合」、人民币（CNY）、手工维护（`futu.profiles: {}`），现金流起算日使用计划中冻结的北京时间日期（跨午夜不重算）。先预览，核对目标路径、已有库/残缺库/迁移标记状态后再确认，永不覆盖已有文件：

   ```bash
   ./mino admin config init --account main --cutover-date 2026-07-01 --manual-only --json
   ./mino admin config init --account main --cutover-date 2026-07-01 --manual-only --apply --confirm --json
   ./mino admin config doctor --json
   ```

   （无额外参数执行 `./mino admin config init` 会原样复制 `config.example.yaml` 模板。）

3. **建库**。仅在空数据目录、没有旧库、遗留账务队列或证据，且参数与配置起算日完全一致时，先预览再确认建库（无 `--apply`）。已有完整库跳过建库，禁止重设起算日；部分库/不可读数据必须停止。

   ```bash
   ./mino admin storage init --backend sqlite --cutover-date 2026-07-01 --json
   ./mino admin storage init --backend sqlite --cutover-date 2026-07-01 --confirm --json
   ```

   核对 `confirmed=true`、`portfolio_write_seq=0` 和三库 `portfolio.sqlite3`、`cash_flow_effects.sqlite3`、`mino_operation_state.sqlite3`。

4. **建组合并回读**。先查 `./mino account list --json`，已有目标组合时只读核验并返回，不重置。确需新建时预演、确认并用 `account get` 与空持仓查询回读：

   ```bash
   ./mino account create --account main --display-name 我的投资组合 --base-currency CNY --sync-mode manual --json
   ./mino account create --account main --display-name 我的投资组合 --base-currency CNY --sync-mode manual --apply --confirm --json
   ./mino account get --account main --json
   ./mino holding list --account main --json
   ```

5. **本机网站启用（独立可选）**。仅监听安装主机的回环地址，核对账本与 `web.visible_accounts`（发现既有配置不匹配先说明差异，未经授权不改动）。先只读检查认证状态，未设密时由本人在本机私密终端设密（不重置已有账号，认证库异常立即停止）：

   ```bash
   ./mino admin auth status --json
   # 仅本人私密终端交互设密（不在聊天中收密码）：
   ./mino admin auth init
   ```

   认证就绪后按需独立启动或复查本机后台 API 与 Web（关闭启动终端后继续运行，主机重启后手动启动，默认不注册系统服务；端口被其他实例占用时不停止或替换；Web 写路径经 `/internal/web/v2` 与三库指纹强绑定，跨库自动拒写，API 未启动时提示保存能力未就绪而只读不受影响）：

   ```bash
   ./mino admin service api start --json
   ./mino admin service web start --check-account main --json
   ./mino admin service api status --json
   ./mino admin service web status --check-account main --json
   ```

   交付时诚实区分状态：未设密报「待本人设密」；本地已启动但本人未登录报「待登录确认」；云端 Linux 主机侧回环核验通过后注明「远程访问和浏览器登录未验证」；未实际保存过持仓时注明「写入尚未实测」。

**已有数据另走迁移**。旧版 `portfolio-management` 先按授权停禁旧服务和定时器，备份并用 `./mino admin migrate-legacy --preview --json` 核对源、目标和阻断项。获迁移授权后将 `--preview` 换为 `--apply --confirm`，核对回执。飞书转 SQLite 或已有 SQLite 的恢复按[迁移说明](docs/migrations.md)和[运行手册](docs/runbook.md)办理，不能用新装覆盖。

## 升级与维护

- **不自动升级**。另取目标实例、已发布版本和变更范围的明确授权。用 `./mino --version`、`./mino admin ls --json` 和配置检查核对当前版本、路径、后端和部署方式。先保全配置、凭据引用和回退版本。SQLite 用 `admin storage backup --mode consistent-recovery` 指定 `--out` 空目录和 `--quiesce-mode`，核验清单及恢复可用性。`maintenance` 需停写维护窗，`online` 需已开启在线静默且服务在线。单库导出不能替代一致恢复集。
- **按部署方式执行**。版本准备统一使用独立入口 `bash scripts/prepare_release.sh --ref vX.Y.Z --dir <未使用绝对目录> [--wheel-dir <wheels>]`（与 `scripts/install.sh` 共用程序准备与校验逻辑，绝不触碰配置、账本或系统服务）。仅对符合[Linux 升级条件](docs/deploy-linux.md)的稳定链接和双常驻服务实例，再用 `./mino admin service upgrade` 指定 `--current-link`、`--release-dir`、`--config-dir`、`--runtime-dir` 和 `--json` 预览。检查前序版本、重启、定时器及清理范围。有超范围副作用就停止。用原参数追加 `--apply --confirm --expected-plan-sha256` 并传入本次 `plan_sha256`，漂移后重做预览。其他布局按对应部署手册处理。
- **验收与回退**。核对升级回执、实际运行版本、配置检查、对应预检、服务健康、只读业务结果和原调度状态。中断先查回执。按部署流程核验回退条件和恢复结果，代码回退不会撤销业务写入或已发消息。补偿未通过时保留现场，报告缺口，不宣称已恢复。
- **净值维护**。只在获准的维护范围内使用 `admin job nav-record`，指定 `--account` 和 `--nav-date` 预演。历史修订先展示原值、拟变更值及依据并确认。实际写入用 `--write --confirm`，已有同日记录默认不覆盖，明确修订且流程允许才用 `--overwrite`。不得绕过日历、估值证据及未解决现金影响的阻断。完整富途同步独立于 `admin job daily-job`。

## 旧 Python 调用方

`skill_api.py` 和 `PortfolioSkill` 仅保留兼容用途。已有调用可用 `get_price`、`get_holdings`、`get_cash`、`get_nav`、`full_report` 查询，显式用 `account=` 传组合。`record_nav`、`daily_nav_job` 和 `sync_futu_holdings` 默认预演，实际写入要求 `dry_run=False, confirm=True`。`sync_futu_cash_mmf` 是仅现金和货基的旧入口，默认 `dry_run=True`，没有同样的 `confirm` 参数。日常使用 CLI，不在兼容层加业务逻辑或借旧入口绕过保护。
