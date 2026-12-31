# Mino 安装、运维与兼容入口指引

本文件是根 [SKILL.md](../SKILL.md) 的按需引用文档，仅在用户明确授权目标主机与安装、迁移、本机网站、升级维护范围，或维护历史 Python 调用方时读取。所有操作均须在目标实例通过 `./mino --version`、`--schema` 与 `--help` 核对当前版本真实参数，不假设跨版本一致。

## 首次安装、建账与本机网站

只有用户明确授权目标主机和安装范围后，才按目标组合以下独立模块（只装程序执行 1；CLI 管组合执行 1→2→3→4；打开本机网站执行 1→2→3→4→5）。先检查是否有旧安装、配置、数据或迁移标记，已在运行或正在切库时不得冷初始化。

个人默认目录分区为 `~/.mino/`：`current/`（程序与 `.venv`）、`config.yaml`（业务配置）、`data/`（账本与业务数据）、`web/`（登录认证与网站状态，严禁放入 `data/`）、`logs/`（运行日志）。已有部署沿用原路径，不自动迁移。

1. **准备程序（macOS / Linux 共用 `scripts/install.sh`）**。用户提前准备 Python 3.12+ 及 venv 支持。`scripts/install.sh` 仅安装官方正式 Release（校验非草稿、非预发布与 `SHA256SUMS`）到 `~/.mino/current`（或 `--dir`），完成 `.venv`、`pip check`、`./mino --version` 与 `./mino --schema` 后即结束。遇已有或残缺目录立即停止，不自动修复、覆盖或删除；失败保留现场。不写配置、不建库、不注册系统服务。

   ```bash
   bash scripts/install.sh --dir ~/.mino/current --json
   ```

   受管系统部署使用独立入口：[Linux systemd 手册](deploy-linux.md)（`scripts/install_linux.py`）或 [macOS launchd 手册](deploy-macos-operations.md)（`scripts/install_macos.py`）。

2. **建立配置与冻结起算日**。默认新建组合「我的投资组合」、人民币（CNY）、手工维护（`futu.profiles: {}`），现金流起算日使用计划中冻结的北京时间日期（跨午夜不重算）。先预览，核对目标路径、已有库/残缺库/迁移标记状态后再确认，永不覆盖已有文件：

   ```bash
   ./mino admin config init --account main --cutover-date 2026-07-01 --manual-only --json
   ./mino admin config init --account main --cutover-date 2026-07-01 --manual-only --apply --confirm --json
   ./mino admin config doctor --json
   ```

   （无额外参数执行 `./mino admin config init --json` 会预览原样复制 `config.example.yaml` 模板。）

3. **建库**。仅在空数据目录、没有旧库、遗留账务队列或证据，且参数与配置起算日完全一致时，先预览再确认建库（**无 `--apply`**）。已有完整库跳过建库，禁止重设起算日；部分库或不可读数据必须停止：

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

**已有数据另走迁移**。旧版 `portfolio-management` 先按授权停禁旧服务和定时器，备份并用 `./mino admin migrate-legacy --preview --json` 核对源、目标和阻断项。获迁移授权后将 `--preview` 换为 `--apply --confirm`，核对回执。飞书转 SQLite 或已有 SQLite 的恢复按[迁移说明](migrations.md)和[运行手册](runbook.md)办理，不能用新装覆盖。

## 升级与维护

- **不自动升级**。另取目标实例、已发布版本和变更范围的明确授权。先核对当前版本、路径、后端和部署方式，保全配置、凭据引用和回退版本；SQLite 必须用一致恢复集热备并核验清单及恢复可用性（`maintenance` 需停写维护窗，`online` 需已开启在线静默且服务在线；单库导出不能替代一致恢复集）：

  ```bash
  ./mino --version
  ./mino admin instance --json
  ./mino admin ls --json
  ./mino admin config doctor --json
  ./mino admin storage backup --mode consistent-recovery --out /tmp/mino-backup-demo --quiesce-mode maintenance --json
  ```

- **按部署方式执行**。版本准备统一使用独立入口 `bash scripts/prepare_release.sh --ref vX.Y.Z --dir /opt/mino/releases/X.Y.Z`（可选 `--wheel-dir <wheels>`；与 `scripts/install.sh` 共用程序准备与校验逻辑，绝不触碰配置、账本或系统服务）。仅对符合[Linux 升级条件](deploy-linux.md)的稳定链接与受管常驻服务实例（Feishu 为 API + Listener 双服务，SQLite 为 API 单服务且 Listener 停用/未运行；升级前 active 的可选 Web 随同切换），先预览升级计划并核对前序版本、重启、定时器及清理范围，有超范围副作用即停止；确认后以原参数追加 `--apply --confirm --expected-plan-sha256` 并传入本次 `plan_sha256`，漂移后重做预览：

  ```bash
  ./mino admin service upgrade --current-link /opt/mino/current --release-dir /opt/mino/releases/0.2.51 --config-dir /etc/mino --runtime-dir /var/lib/mino --json
  ./mino admin service upgrade --current-link /opt/mino/current --release-dir /opt/mino/releases/0.2.51 --config-dir /etc/mino --runtime-dir /var/lib/mino --apply --confirm --expected-plan-sha256 PLAN_SHA256 --json
  ```

  其他布局按对应部署手册处理（[Linux 部署手册](deploy-linux.md)、[macOS 运维手册](deploy-macos-operations.md)）。

- **验收与回退**。核对升级回执、实际运行版本、配置检查、对应预检、服务健康、只读业务结果和原调度状态。中断先查回执。按部署流程核验回退条件和恢复结果，代码回退不会撤销业务写入或已发消息。补偿未通过时保留现场，报告缺口，不宣称已恢复。

- **净值与历史证据维护**。只读核对用 `admin job nav-summary`，正式结算用 `admin job nav-close`（或兼容入口 `daily-job`），手工补录/修订用 `admin job nav-record`；历史修订先用 `--overwrite` 预演展示原值、拟变更值及 `plan_sha256` 并确认。实际写入用 `--write --confirm`，已有同日记录默认不覆盖；显式覆盖限明确单户单日，必须保留原范围并追加 `--expected-plan-sha256` 与非空 `--reason`。不得绕过日历、估值证据及未解决现金影响的阻断；完整富途同步独立于 `admin job nav-close` / `daily-job`。旧失败记录准备历史估值证据严格遵循 [NAV 估值证据恢复](nav-valuation-evidence-replay.md) 与根 `SKILL.md` 中的 `nav-evidence` 写入边界：

  ```bash
  ./mino admin job nav-summary --account demo --json
  ./mino admin job nav-record --account demo --nav-date 2026-07-31 --json
  ./mino admin job nav-record --account demo --nav-date 2026-07-31 --write --confirm --json
  ./mino admin job nav-close --account demo --nav-date 2026-07-31 --json
  ```

## 旧 Python 调用方

`skill_api.py` 和 `PortfolioSkill` 仅保留兼容用途。已有调用可用 `get_price`、`get_holdings`、`get_cash`、`get_nav`、`full_report` 查询，显式用 `account=` 传组合。`record_nav`、`daily_nav_job` 和 `sync_futu_holdings` 默认预演，实际写入要求 `dry_run=False, confirm=True`。`sync_futu_cash_mmf` 是仅现金和货基的旧入口，默认 `dry_run=True`，没有同样的 `confirm` 参数。日常使用 CLI，不在兼容层加业务逻辑或借旧入口绕过保护。
