# Linux Deployment

目标：在 Linux 实例内安装 Mino（`liuxie066/mino`，CLI `mino`），并每天通过 systemd timer 自动执行多账户日净值记录。

## 从旧版 `portfolio-management` 迁入 Mino

1. **先停禁全部旧服务（防止并发双服务写同一数据）**：`sudo systemctl disable --now portfolio-*.service portfolio-*.timer`，并移出旧 unit 文件；存在未停禁旧单元时，`install_linux.py --apply` 与 `mino admin migrate-legacy --apply --confirm` 均会以 `LEGACY_SERVICE_ACTIVE` fail-closed 阻断。
2. **只读预览迁移**：`mino admin migrate-legacy --source-config /etc/portfolio-management/config.yaml --source-data-dir /var/lib/portfolio-management/.data --source-web-state-dir /var/lib/portfolio-management-web --target-config /etc/mino/config.yaml --target-data-dir /var/lib/mino/data --target-web-state-dir /var/lib/mino/web --preview --json`（零写入，输出各库表计数、登录用户、路径改写与需人工重命名的 `mino-*` 加密凭据清单）。
3. **原子执行迁移**：确认无 blocker 后加 `--apply --confirm` 执行 `sqlite3.Connection.backup()` 原子复制、校验 `PRAGMA quick_check`/表计数/SHA-256 并写入 `.mino-legacy-migration-receipt.json`；源目录全部文件保持只读无损，重复执行幂等返回 `idempotent_replay: true`。
4. **安全回退**：若未在目标库写入新业务数据，可运行 `mino admin migrate-legacy --target-data-dir /var/lib/mino/data --rollback --confirm --json` 清理目标目录（若迁移后已写入新数据，回退以 `ROLLBACK_TARGET_MODIFIED` 拒绝误删）。

## 升级范围与验收记录

代码发布、纯版本升级、启用新权限和业务数据修复分别绑定授权范围。若升级不依赖新权限，尚未批准的可选权限不应阻断已批准的纯升级；若迁移或配置副作用不可分离，应说明具体依赖并停在该步骤。检查版本、配置状态或结果不可判定时，不假设安全，也不换入口绕过访问拒绝。

等待评审或 CI 时可以准备已授权的只读影响分析和备份方案；实际执行前重新核对目标提交、活动任务、工作区修改、磁盘和必要的最少配置状态。安装计划可能准备 checkout 或依赖，不能仅凭名称认定其没有写入。

沿用本次交付记录保存各阶段的 UTC 起止时间、来源、目标 SHA、run/attempt、状态及原因；缺失时间写 `unknown`，未执行写 `not_run`。分别记录备份、安装、重启和独立验收，重叠阶段不能相加作为总耗时。安装成功不等于服务验收完成，代码回滚也不等于撤销已发生的数据写入或消息。

涉及持仓工作流或仓储边界的开发，应在接受实现前验证真实适配器与模拟外部客户端的调用范围，并保留独立 QA。禁止调用的计数应在抛错之前记录，防止上层捕获异常掩盖越界调用；纯文档改动不因此新增业务测试。

## 目录约定

```text
/opt/mino/current
/etc/mino/config.yaml
/etc/mino/mino.env
/var/lib/mino/data
/var/lib/mino/reports
```

`config.yaml` 是非秘密业务配置的主文件。环境变量只用于覆盖非秘密配置或承载
systemd 路径；两个 Feishu App Secret 只通过 systemd encrypted credentials
进入各自服务。

## 安装与系统部署（职责分离）

- **纯程序安装（macOS / Linux 共用）**：`scripts/install.sh` 仅安装官方正式 Release（校验非草稿、非预发布与 `SHA256SUMS`）、创建 `.venv`、安装 `requirements.txt` 并验收 `pip check`、`./mino --version` 与 `./mino --schema`，不写配置、不建库、不注册 systemd/launchd。
- **版本升级准备（在线或离线共享 wheel）**：`scripts/prepare_release.sh --ref vX.Y.Z --dir /opt/mino/releases/X.Y.Z [--wheel-dir <wheels>]`（与 `scripts/install.sh` 共用程序准备函数）。
- **Linux 受管 systemd 部署**：使用独立的 `scripts/install_linux.py`（通过已准备好的虚拟环境 `./.venv/bin/python scripts/install_linux.py` 调用）。

示例：先用 `scripts/install.sh`（或 `scripts/prepare_release.sh`）准备程序目录：

```bash
# 全新安装正式版程序到指定目录（个人默认 ~/.mino/current；受管 Linux 可指定 /opt/mino/releases/X.Y.Z）
bash scripts/install.sh --dir /opt/mino/current [--ref vX.Y.Z] [--pip-index-url https://mirrors.aliyun.com/pypi/simple/]
```

再进入已准备好的程序目录，由独立 Linux 部署入口审计计划并按授权写入 systemd/env/launcher：

```bash
cd /opt/mino/current
# 先审计计划，不写系统文件
./.venv/bin/python scripts/install_linux.py --json

# 仅在下文 canonical 角色映射和两份 encrypted credentials 都已验证后执行
sudo ./.venv/bin/python scripts/install_linux.py --apply
```

旧一体化参数（如 `scripts/install.sh --apply`、`--enable-*`、`--prepare-offline`、`--source`）已一次性退役，传给 `scripts/install.sh` 会直接退出码 2 并指向上述对应入口。开发或维护已有 Git 源码部署时，请手工 `git clone` 并创建 `.venv`，再使用 `./.venv/bin/python scripts/install_linux.py` 渲染受管资产。

安装脚本会验证但不生成、不覆盖
`/etc/mino/config.yaml`。验证通过后生成：

- `/etc/mino/mino.env`
- `/usr/local/bin/mino`
- `/etc/systemd/system/mino-nav-daily.service`
- `/etc/systemd/system/mino-nav-daily.timer`
- `/etc/systemd/system/mino-futu-evening.service`
- `/etc/systemd/system/mino-futu-evening.timer`
- `/etc/systemd/system/mino-cash-flow-scan.service`
- `/etc/systemd/system/mino-cash-flow-scan.timer`
- `/etc/systemd/system/mino-api.service`
- `/etc/systemd/system/mino-quality-refresh.service`
- `/etc/systemd/system/mino-quality-refresh.timer`
- `/etc/systemd/system/mino-receipt-dispatch.service`
- `/etc/systemd/system/mino-receipt-dispatch.timer`
- `/etc/systemd/system/mino-sqlite-backup.service`
- `/etc/systemd/system/mino-sqlite-backup.timer`（默认禁用）
- `/etc/systemd/system/mino-holdings-event-listener.service`
- `/etc/systemd/system/mino-feishu-preflight.service`（默认禁用）

`--overwrite-config` 是禁用的安全参数；安装器不拥有生产业务配置的
覆盖权。首次安装先手工复制 `config.example.yaml` 到目标路径，填写并
审核非秘密字段，再运行 `--apply`。

## 配置

编辑：

```bash
sudoedit /etc/mino/config.yaml
sudo chmod 600 /etc/mino/config.yaml
```

定时日净值任务至少需要：

- `feishu.agent.app_id`
- `feishu.agent.open_id`
- `feishu.listener.app_id`
- `feishu.tables.holdings`
- `feishu.tables.nav_history`
- `feishu.tables.cash_flow`
- `feishu.tables.holdings_snapshot`

若表配置只写 `tbl...`，还需要 `feishu.app_token`；也可以直接写成 `app_token/table_id`。

## 两个 Feishu 应用与密钥

只配置两个应用身份，不配置第三个 event-only 应用：

| 角色 | 非秘密配置 | systemd credential | 需要的能力 |
|---|---|---|---|
| Agent（原 Agent 机器人） | `feishu.agent.app_id`、`feishu.agent.open_id` | `mino-feishu-agent-app-secret` | 所有 Base 记录读取/写入；开启机器人能力；精确授予以应用身份发送消息 `im:message:send_as_bot`；目标 Base 访问权限 |
| Listener | `feishu.listener.app_id` | `mino-feishu-listener-app-secret` | 仅云文档事件订阅与 `drive.file.bitable_record_changed_v1` 长连接入口；不承担 Base 业务读写或消息发送 |

Agent 是业务权限主体；Listener 只是事件入口。Listener 进程收到事件后，
后续 fresh read、校验、计算和 Base 写入仍使用 Agent 身份。飞书官方接口权限依据见
[多维表格 API 概述](https://open.feishu.cn/document/server-docs/docs/bitable-v1/bitable-overview?lang=zh-CN)、
[订阅云文档事件](https://open.feishu.cn/document/server-docs/docs/drive-v1/event/subscribe?lang=zh-CN)
和[发送消息](https://open.feishu.cn/document/server-docs/im-v1/message/create?lang=zh-CN)。

systemd 按业务需要最小授权：

| Unit | Agent | Listener | Lynx API |
|---|---:|---:|---:|
| morning/evening Futu + NAV | 是（`feishu` 或开启通知） | 否 | 否 |
| cash-flow scan | 是（`feishu` 或开启通知） | 否 | 否 |
| loopback / Lynx HTTP API | 是（`feishu` 或开启通知） | 否 | 仅 `--enable-lynx-api` / `service.lynx_api.enabled: true` |
| quality refresh | 是（`feishu` 或开启通知） | 否 | 否 |
| receipt dispatcher | 是（`feishu` 或开启通知） | 否 | 否 |
| sqlite consistent backup | 否 | 否 | 否 |
| holdings/cash-flow event listener | 是（仅 `feishu`） | 是（仅 `feishu`） | 否 |
| Feishu secure preflight | 是（`feishu` 或开启通知） | 是（仅 `feishu`） | 仅启用 Lynx 时 |
| 一次性 event subscribe | 否 | 是（仅 `feishu`） | 否 |

先通过组织认可的安全终端流程把两份 Secret 加密到 systemd credential store。
下面的示例使用隐藏输入；Secret 不进入命令行参数、shell history、YAML 或 env：

```bash
sudo install -d -m 0700 /etc/credstore.encrypted
systemd-ask-password "Agent App Secret" | \
  sudo systemd-creds encrypt --name=mino-feishu-agent-app-secret - \
  /etc/credstore.encrypted/mino-feishu-agent-app-secret
systemd-ask-password "Listener App Secret" | \
  sudo systemd-creds encrypt --name=mino-feishu-listener-app-secret - \
  /etc/credstore.encrypted/mino-feishu-listener-app-secret

# canonical 非秘密映射与两份 encrypted credentials 就绪后才写部署资产
cd /opt/mino/current
sudo ./.venv/bin/python scripts/install_linux.py --apply
```

任何曾出现在聊天、日志或明文配置中的 Secret 都必须先在飞书后台轮换，不能把已
披露值直接迁入 credential store。安装器不会接收、创建、加密、解密、复制或打印
Secret；apply 只按名称和 regular-file 元数据检查两份文件，并在任何目标文件写入前
使用临时 unit 执行 `systemd-analyze verify`。dry-run 只报告能力要求，不声称已验证。
所有 credential-bearing `ExecStart` 还会在加载共享 `EnvironmentFile` 后重新固定
secure mode 和 `/run/credentials/<exact-unit>.service`，防止旧 env 中的同名变量覆盖
systemd credential 边界。

## 预检

生产服务必须通过生成的 oneshot 运行预检，使 systemd 注入两份 credentials：

```bash
sudo systemctl start mino-feishu-preflight.service
systemctl status mino-feishu-preflight.service --no-pager
journalctl -u mino-feishu-preflight.service -n 100 --no-pager
```

这个 service 为 `Type=oneshot`：在 `storage.backend: feishu` 模式下按顺序执行
`mino admin config doctor --require-secure-feishu --json` 和本地
`mino admin audit events status --json`（2 条命令）；在 `storage.backend: sqlite` 模式下仅执行
1 条 `mino admin config doctor [--require-secure-feishu] --json`（不执行 `audit events status`，是否携带 `--require-secure-feishu` 与 Agent 凭据取决于 `notifications.feishu.enabled`）。
该预检不请求飞书、不订阅、不连接 listener、不发送消息，也不写
业务数据。成功只证明配置解析、对应 credential 注入、SDK 与本地状态通过，不证明远端权限、订阅或连接健康。
任何 `./.venv/bin/python scripts/install_linux.py --apply --enable-*` 组合都会在
`daemon-reload` 之后、任何 `enable --now` 之前强制运行该 preflight；
失败时不启用任何消费者。不带 `--enable-*` 的 apply 只生成资产，
由操作者按上述命令单独预检。

开发环境不使用 secure systemd unit 时，可另外执行只读检查：

```bash
mino admin config inspect --json
mino admin config doctor --json
mino admin job nav-duplicates --json
mino admin job daily-job --json --no-service
```

如果需要完整 Futu holdings 同步，再检查：

```bash
mino admin config doctor --require-futu --json
mino admin config doctor --require-futu --require-quality --json
```

首次配置 `futu.profiles.<account>.acc_id` 前，在 OpenD 所在主机只读发现账户：

```bash
mino admin audit futu accounts --market US --json
```

该命令只读取 OpenD 账户列表，不读取余额/持仓、不发飞书、不写业务数据。输出的
`acc_id` 是敏感配置标识，不得进入日志、文档或 Git；空、不完整或重复列表会
fail closed。由操作者将已核实的 REAL 账户映射到 `config.yaml` 中自己的 `futu.profiles.<account>`（如 `acct-a`/`acct-b`），并显式配置 `nav.accounts`，随后再执行
`config doctor` 和同步 dry-run。

质量 producer 还要求 `quality.accounts`、各账户显式唯一的
`futu.profiles.<account>`（包含 `host`、`port`、`acc_id`、REAL 环境和市场），
以及独立 `quality.read_token`。正式接入 Hub
时才将 `quality.onboarded` 改为 `true`；该状态一旦启用，正式 NAV 写入会直接在
PM 本地 fail closed，不依赖 Hub 在线。

## 启用同机只读 API 边界

当 `options-monitor` Copilot 与本项目运行在同一台主机时，可独立启用 HTTP API：

```bash
cd /opt/mino/current
sudo ./.venv/bin/python scripts/install_linux.py --apply --enable-api-service
systemctl status mino-api.service
curl http://127.0.0.1:8765/health
curl -H "Authorization: Bearer $MINO_QUALITY_READ_TOKEN" \
  http://127.0.0.1:8765/quality/status
```

安装器始终生成 unit，但只有显式传入 `--enable-api-service` 才会执行 `systemctl enable --now`。unit 固定运行 `scripts/serve.py --host 127.0.0.1 --port 8765`，不使用 `--allow-remote`，也不依赖两个 timer。普通业务接口仍只依赖 loopback 边界；质量接口额外要求独立只读 token。禁止把 `/api/v1/*`、`/health` 或 `/quality/status` 暴露到非 loopback 网络。

### 可选：启用私网 Lynx API 与加密凭据

需要让 Lynx 前端通过 Tailscale/私网加密链路访问 `/api/lynx/v1/*` 时：

1. 先用 `systemd-ask-password` + `systemd-creds encrypt` 准备加密 Bearer Token（严禁将明文 Token 写入 `config.yaml`、env 或命令行参数）：

```bash
sudo install -d -m 0700 /etc/credstore.encrypted
systemd-ask-password "Lynx API Write Token" | \
  sudo systemd-creds encrypt --name=mino-lynx-api-token - \
  /etc/credstore.encrypted/mino-lynx-api-token

# 可选：轮换备选写 Token 与只读 Token
# mino-lynx-api-secondary-token / mino-lynx-api-read-token / mino-lynx-api-read-secondary-token
```

2. 在 `/etc/mino/config.yaml` 中启用非秘密配置（严禁写入任何 `token` / `secondary_token` / `read_token` / `read_secondary_token` / `tokens` / `read_tokens` 键，含空串或空列表占位；目标 `EnvironmentFile` 中同样禁止 `PM_LYNX_API_*TOKEN*` 键，否则安装器会在写入前拒绝）：

```yaml
service:
  backup_quiesce:
    enabled: true
  lynx_api:
    enabled: true
    bind_host: "100.x.y.z"   # Tailscale / 私网 IP，禁止 0.0.0.0 或公网地址
    bind_port: 8766
    allowed_cidrs:
      - 127.0.0.1/32
      - ::1/128
      - 100.64.0.0/10
```

3. 在应用目录 `/opt/mino/current` 下使用 `sudo ./.venv/bin/python scripts/install_linux.py --apply --enable-lynx-api`（若部署使用非默认目录或运行用户，按需附加原 `--app-dir`、`--config-file`、`--data-dir`、`--reports-dir`、`--run-user` 等参数；可按需加 `--include-lynx-secondary-token`、`--include-lynx-read-token`、`--include-lynx-read-secondary-token`）重新渲染 `mino-api.service`，使 unit 注入 `LoadCredentialEncrypted=mino-lynx-api-token`。`scripts/serve.py` 以单进程双监听模式（`proxy_headers=False`）运行，非 loopback 请求任何非 `/api/lynx/v1/*` 路由均固定返回 `403 LOOPBACK_ONLY_ROUTE`。

## 启用 SQLite 一致恢复集定时热备

`storage.backend: sqlite` 下，安装器会生成独立的 `mino-sqlite-backup.service` 与 `mino-sqlite-backup.timer`（默认禁用，不注入任何飞书或 Lynx 密钥）：

- 默认触发：`*-*-* 03:30:00 Asia/Shanghai`（可用 `--sqlite-backup-on-calendar` 覆盖）。
- 执行命令：`/usr/bin/flock -n /var/lock/mino-sqlite-backup.lock <app_dir>/scripts/mino_scheduled_job.sh sqlite-backup`，默认传 `MINO_BACKUP_QUIESCE_MODE=online` 与 `MINO_BACKUP_TIMEOUT=30`，每次在 `${MINO_BACKUP_DIR:-${MINO_DATA_DIR}/backups}/consistent-recovery-<UTC时间戳>-<PID>` 生成新的三库一致恢复集与 `manifest.json`。
- 在线热备要求先启用 `service.backup_quiesce.enabled: true`（或在 `/etc/mino/mino.env` 设置 `MINO_BACKUP_ONLINE_QUIESCE_ENABLED=true`）并确保 `mino-api.service` 在线，否则 fail closed（`ONLINE_QUIESCE_NOT_ENABLED` / `ONLINE_QUIESCE_UNAVAILABLE`），绝不产出跨时点混合副本。当有效模式为 `online` 且在线静默未开启时，`install_linux.py --apply --enable-sqlite-backup-timer` 会在写盘前直接拒绝（仅渲染不启用 timer 或显式 `--sqlite-backup-quiesce-mode maintenance` / `MINO_BACKUP_QUIESCE_MODE=maintenance` 仍允许）。后续重跑安装器若未显式传入 `--sqlite-backup-*` 覆盖参数，会自动保留既有已安装备份单元中的静默模式、超时与 `OnCalendar` 设置。

```bash
# 在应用目录（默认 /opt/mino/current）下使用项目虚拟环境执行；
# 确认已启用 service.backup_quiesce.enabled: true（或 MINO_BACKUP_ONLINE_QUIESCE_ENABLED=true），
# 若部署使用非默认目录或运行用户，按需附加原 --app-dir/--config-file/--data-dir/--reports-dir/--run-user 参数
cd /opt/mino/current
sudo ./.venv/bin/python scripts/install_linux.py --apply --enable-sqlite-backup-timer
systemctl list-timers mino-sqlite-backup.timer

# 触发首次在线热备并验证 manifest.json
sudo systemctl start mino-sqlite-backup.service
systemctl status mino-sqlite-backup.service --no-pager
```

当 `storage.backend: sqlite` 时，`mino-holdings-event-listener.service` 必须保持停用且禁止启用（`--enable-holdings-event-listener` 会被安装器拒绝）。若同时关闭 `notifications.feishu.enabled: false`，运行单元不要求飞书凭据；若保留 `notifications.feishu.enabled: true`，仅需 Agent 凭据 `mino-feishu-agent-app-secret`，无需 Listener 凭据。完整迁移切库与 T0/T1 边界见 `docs/migrations.md`。

## 启用质量 artifact 刷新

质量检查独立于 holdings/NAV 写入任务，默认每 15 分钟读取现有控制证据并原子
发布 artifact：

```bash
cd /opt/mino/current
sudo ./.venv/bin/python scripts/install_linux.py --apply --enable-quality-timer
systemctl status mino-quality-refresh.timer
systemctl list-timers mino-quality-refresh.timer
```

`mino-quality-refresh.service` 执行 `mino admin job quality-refresh --json`，不会主动
触发 OpenD 同步或飞书业务写入。安装器始终生成 service/timer，但只有显式传入
`--enable-quality-timer` 才会启用；可通过
`--quality-refresh-interval=<systemd duration>` 覆盖默认的 `15min`。

## 启用定时任务

安装器生成四组北京时间 timer：

- `mino-nav-daily.timer`：周一至周六 `08:10`，先按 `futu.profiles` 同步已配置富途账户 holdings（纯手工账户则跳过同步），再按 `nav.accounts` 记录多账户 NAV。
- `mino-futu-evening.timer`：周一至周五 `17:10`，只按 `futu.profiles` 同步已配置富途账户 holdings（纯手工账户则零写入跳过；若两者均未配置则 fail closed）。
- `mino-cash-flow-scan.timer`：每 15 分钟完整读取 Feishu cash flow 和
  CASH holdings，只发现 effect、更新 SQLite 并发送回执。
- `mino-receipt-dispatch.timer`：每 5 分钟分别重试 NAV、操作和 Cash Flow effect 回执 outbox；某个分支失败不影响其它分支尝试。未激活 Cash Flow effect 数据库时跳过该分支，不会自动初始化。

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now mino-nav-daily.timer mino-futu-evening.timer mino-cash-flow-scan.timer mino-receipt-dispatch.timer
systemctl list-timers mino-nav-daily.timer mino-futu-evening.timer mino-cash-flow-scan.timer mino-receipt-dispatch.timer
```

周六早间同步用于捕获周五晚间美股成交，然后记录周五 NAV。周一早间通常会因周五 NAV 已存在而幂等跳过，也能在周六任务失败时提供一次补偿机会。四个 timer 都使用 `Persistent=true`。

手动触发属于真实 holdings/NAV 写入操作。确认后可分别执行：

```bash
sudo systemctl start mino-nav-daily.service
sudo systemctl start mino-futu-evening.service
sudo systemctl start mino-cash-flow-scan.service
sudo systemctl start mino-receipt-dispatch.service
sudo journalctl -u mino-nav-daily.service -u mino-futu-evening.service -u mino-cash-flow-scan.service -u mino-receipt-dispatch.service -n 200 --no-pager
```

定时任务由版本化的 `scripts/mino_scheduled_job.sh` 编排。运行前会通过只读命令
`mino admin config scheduled-scope --shell-kv` 分别解析 `nav.accounts` 与
`futu.profiles`（两者严格分离，未配置 `nav.accounts` 时早间任务在任何同步或写入前
fail closed）：

- 早间模式依次对 `futu.profiles` 中每个已配置账户执行完整 Futu 同步（若未配置
  `futu.profiles` 则跳过同步），再单次执行：

```bash
mino admin job daily-job --accounts <NAV_ACCOUNTS> --write --confirm --json --no-service
```

- 晚间模式只对 `futu.profiles` 中每个已配置账户执行 `mino admin audit futu sync`，
  绝不触发 `daily-job`；若为纯手工账户（配置了 `nav.accounts` 且 `futu.profiles` 为空），
  零写入跳过并退出 0；若两者均未配置则 fail closed 退出非零。

所有已配置的 Futu 账户都会被尝试；任一同步失败时，
早间模式会阻断 NAV，避免使用过期 holdings 估值。各富途账户统一通过
`config.yaml` 的同名 `futu.profiles.<account>` 显式路由，不再读取单独的旧 env 文件。
富途分币种现金使用带来源的汇率折算，按账户写回 `CNY-CASH`。货币基金
`CNY-MMF`、股票、ETF 和期权仍分别作为持仓核对。启用该版本前，核对飞书
Holdings 与 Holdings Snapshot 的合约乘数字段和 Holdings 的 `option` 选项。
按 Cash Flow 操作手册检查富途旧预览及未结补偿，再启用 PM，最后启用 OM 的期权触发。
Cash Flow 激活、备份和恢复见 `docs/cash-flow-effects-runbook.md`。

完整 Futu 同步和回执需要 Agent 应用的非秘密身份：

```yaml
feishu:
  agent:
    app_id: "cli_..."
    open_id: "ou_..."
  listener:
    app_id: "cli_..."
```

`FEISHU_AGENT_APP_ID`、`FEISHU_AGENT_OPEN_ID` 和
`FEISHU_LISTENER_APP_ID` 可覆盖对应非秘密值。安装器只扫描旧
`FEISHU_BITABLE_*`、`FEISHU_CONVERSATION_*`、`FEISHU_RECEIPT_*` 和
`OM_FEISHU_BOT_*` 的 key 名作为迁移证据；它不读取、推断、复制或提升
其中的值。旧 `feishu.bitable.*`、`feishu.conversation.*` 和
`feishu.receipt.*` 同样不会自动映射；必须由操作者核对应用身份后显式填入
canonical Agent/Listener 字段。
已存在的目标 EnvironmentFile 始终原样保留；安装器只在文件不存在时
生成不含 Feishu Secret 的默认文件（默认权限 `0600`，由 systemd 以 root 注入运行环境，
无需也不得对运行用户放宽权限）。当非 root 的 `mino-api.service` 通过只读探针
检查 `mino-nav-daily.timer` 归属并遇到 `EnvironmentFile` `PermissionError` 时，
探针不提权、不读受保护内容，仅经只读 `systemctl cat mino-nav-daily.service`、
`systemctl cat mino-api.service` 与 `systemctl show mino-api.service` 核对
两单元含 drop-in 的静态归一化 `EnvironmentFile` 声明列表、已知安装器 `ExecStart`/环境继承形式、
应用目录（支持 `current` 软链并拒断链）与内联配置/数据一致性，并在三项期望路径齐全前提下
证明当前调用进程就是该活跃受管 API 实例且与期望配置/数据同源；
若外部进程（如交互终端 `--no-service`）或异常单元无法证明同源则保守返回 `unknown`，
明确 NAV 单元或内联配置冲突优先返回 `registered_broken`。若已有目标 EnvironmentFile 中设置了
`MINO_CONFIG_FILE`，其解析后的路径必须与 `--config-file` 一致，否则安装器
在计划与应用阶段均会在写盘前拒绝，防止校验与运行时实际加载的 YAML 发生分叉。
Canonical 非秘密 env 值可参与角色映射校验；它们与 YAML 同时存在时必须一致。

生产 secure mode 不会回退到任何明文 Secret。Futu 真实写入成功或失败都会分别
发送回执；多账户 NAV 任务会再发送一条汇总回执。dry-run 不发送。

### 迁移、轮换和回滚边界

按以下状态逐步推进，每一步都要独立确认，不能因前一步成功自动执行后一步：

```text
旧角色配置或明文 shadow 仍在
  -> 仅准备 credential-capable checkout/venv（不 apply system assets）
  -> 人工核对并写入 canonical Agent/Listener 非秘密映射
  -> 轮换已暴露的 Agent Secret，并配置两份新 encrypted credentials
  -> apply credential-capable env/units
  -> secure preflight 通过
  -> 按授权切换非 listener 消费者
  -> 单独完成 Base subscription
  -> 单独启用 listener
  -> controlled canary 通过
  -> 单独授权后清理明文 shadow
```

- 这是显式迁移停止点：新 credential 文件、`feishu.agent.app_id`、
  `feishu.agent.open_id` 或 `feishu.listener.app_id` 任一缺失时，
  `--apply` 在写入 env/unit 之前失败。旧角色名不能替代明确映射。
- 安装不会自动启用 timer、API 或 listener；订阅也不会启用 listener。
- `config inspect`/doctor 报告 `plaintext_shadow_detected` 时，credential 仍优先，
  canary 不会因旧值不同而失败；不要在验证前删除旧行。
- canary 通过后，使用 `sudoedit` 从目标 env/config 和 options-monitor 源中逐项移除
  shadow key。删除属于单独的破坏性操作；安装器绝不代做。清理后再次运行 secure
  preflight。
- 本次 Agent Secret 曾出现在明文配置/对话证据中，所以上线前必须在飞书后台
  轮换；不得把已暴露值改名后继续使用。Listener Secret 只在有单独暴露证据时
  必须轮换，但仍要迁移到新的 credential 名。
- 轮换时先用新 role `--name` 生成 encrypted 文件，经 preflight 验证后再按明确
  授权重启消费者。不要把明文 Secret 放进命令参数或临时文件。
- 明文清理前可回滚到上一套 credential-capable unit；清理后不得回滚到只支持明文
  的版本。此时应恢复已备份的 encrypted credential 或再次轮换，而不是重建明文。
- install、release、remote upgrade、subscription、service activation、canary 和
  plaintext cleanup 是互相独立的授权边界。

## Holdings 与 Cash Flow 变更事件入口

安装器会生成 `mino-holdings-event-listener.service`，但默认不启用。
为了兼容已有安装，unit 名保持不变，但其 `ExecStart` 运行
`mino admin audit events listen --confirm --json`，用一个长连接处理配置的
`holdings` 和 `cash_flow` 表。完整的飞书侧配置、精确 Base
文件订阅、table 路由、canary 和回滚步骤见
`docs/holdings-event-listener-runbook.md`。不得仅因 unit 已生成就启用服务。

核心保护：

- 通过 Futu OpenD 查询 CN、HK、US 交易日；仅三者都休市时跳过 NAV 日期，查询不可用时阻止写入。旧的 `calendar.holidays` 配置不再参与 NAV 判断。
- 未显式传 `--nav-date` 时，默认记录运行日前最近一个 CN/HK/US 任一市场交易的日期。
- 写入前阻断 `nav_history` 同账户同日期重复。
- 写入前阻断待补齐的 `cash_flow` 人工录入行。
- 默认不覆盖已有同日 NAV。

## 隔离实例边界

如果部署到受限 SSH 隔离实例，先进入实例并阅读实例内 `~/AGENTS.md`。只在当前实例内操作；不要请求或使用宿主机 Docker/Incus socket、宿主机账号或宿主机 root 权限。长期运行任务使用 systemd timer，不依赖临时 shell。

## 运行包范围

`.gitattributes` 采用默认排除、逐项保留的白名单，控制 GitHub 自动源码归档和
用户运行包。`scripts/build_release_package.py` 对已提交的 HEAD 执行 `git archive`，
生成 `dist/mino-X.Y.Z.tar.gz` 与 `dist/SHA256SUMS`；未提交改动不进入
发布包。测试、开发流程/评审记录、历史决策、CI 和发布脚本不在用户包内。

必须保留 `VERSION`、`config.example.yaml`、运行入口与调度脚本（含
`src/storage/sqlite/*`、`src/service/{auth,lynx_http}.py`）、质量刷新读取的
`contracts/quality-monitoring/quality_status.v1.schema.json`，以及 `check-live` 仍检查
存在性的 `docs/schema.md`；开发/导出工具（含 `scripts/export_om_openapi.py` 与
`scripts/export_lynx_openapi.py`）排除在运行包之外。变更资源路径时同步调整白名单和归档/离线安装回归测试。

## 产品 Release 的同提交检查契约

`vX.Y.Z` tag 发布先原生调用 `quality-contract.yml`，在同一 `github.sha` 上执行
`python -m scripts.export_om_openapi --check`、`python -m scripts.export_lynx_openapi --check`
与既有契约检查和发布边界测试；只有成功才进入 publisher。它是项目发布契约，不代表动态读取或替代 GitHub 管理员保护规则，也不等同全量业务回归。`pm-api-v*` 契约验证流程保持独立。

publisher 核对 checkout HEAD、VERSION 和远端 tag 剥离后的 commit；创建或公开草稿前再次核对 tag。已有公开 Release 只有身份匹配才能复用。读取错误不会当作 Release 不存在；Release 按 tag 查询的 HTTP 404 后，还需使用既有写权限身份分页查询草稿（最多 10 页，每页 100 条）；仅完整列表确认没有同名 Release 才进入创建分支，重复匹配、列表错误或超出上限均拒绝。创建保留 `gh release create --verify-tag --generate-notes --fail-on-no-commits`，显式指定相同 SHA，并在同次 CLI 调用中上传运行包和校验文件；草稿继续使用 `gh release edit --draft=false`。复用已有公开版本或公开草稿前，必须核对两个附件的名称、大小与 GitHub SHA-256 digest；缺失或不符时停止，人工核实，不自动覆盖附件。发布后读回也校验附件。

同 tag 工作流串行且不自动取消。helper 最多调用一次变更 CLI，失败或超时后读回 Release 和 tag，无法证明已公开且身份匹配时报告结果未知，需人工核实后再决定重跑；不自动删除、重打 tag 或回滚公开内容。CLI 内部请求并非一次远端写入保证，外部强制移动 tag 也不受此串行约束。真实发布仍需单独授权；本轮验证只使用合成 API/CLI，未执行真实发布。

## 正式激活与历史版本自动维护

已有稳定代码链接、独立配置/runtime、完整 systemd 资产的 Linux 实例，可使用
`mino admin service upgrade` 激活已准备的正式版本。它不下载软件、不重新生成服务或配置，
也不替代首次部署。先沿用下一节 `scripts/prepare_release.sh --wheel-dir` 准备新目录；安装器
验证发布包 SHA256SUMS、源文件和依赖后生成 `.mino-prepared-release.json`。
只准备不切换、不重启、不清理；旧安装缺回执时不能伪造回执跳过准备。

```bash
./mino admin service upgrade \
  --current-link /opt/mino/current \
  --release-dir /opt/mino/releases/0.2.28 \
  --config-dir /etc/mino \
  --runtime-dir /var/lib/mino \
  --json
```

版本号仅作示例，不代表已经发布或获准升级。默认预览无写入，返回
`plan_sha256`，绑定实际前序、目标准备回执、配置摘要、服务/timer状态及清理集合。
取得指定主机/版本的升级授权后，用相同参数追加
`--apply --confirm --expected-plan-sha256 <预览摘要>`。确认在升级锁内重新读取，
漂移即拒绝，必须重新预览。调用者须已有 systemctl、journalctl、作业锁、代码链接
及 runtime 写入权限；入口不会自动提权。当前仅支持 Linux/systemd，并按目标实例有效存储后端（`config.yaml` 与 `0600` `mino.env` 解析，与运行中进程环境一致，冲突即 fail-closed）区分必选常驻服务与预检命令数：
- `storage.backend: feishu`：要求 `mino-api.service` 与 `mino-holdings-event-listener.service` 两个常驻服务均正在运行、使用该稳定链接并绑定指定 `config-dir/config.yaml`、`runtime-dir/data`（或 `runtime-dir/.data`）和 `runtime-dir/reports`。
- `storage.backend: sqlite`：仅要求 `mino-api.service` 正在运行并绑定该稳定链接与配置/runtime，同时要求 `mino-holdings-event-listener.service` 处于停用且未运行状态（`disabled/inactive`、`static`、`masked` 或未安装）；若该 listener 异常运行、处于过渡/失败态或被 `enabled`，预览与激活均会阻断，且正常升级与回滚全过程绝不启动或拉起该 listener。
配置和 runtime 的真实路径须在整个
releases 根之外；其它布局应先单独核定，不能仅换参数操作另一套实例。
常驻服务入口以实际进程的 Python 和脚本参数核对；Feishu 模式下安装器生成的 Listener `mino`
launcher 也受支持，无须为升级改写 systemd 单元。无法读取或不匹配时仍拒绝切换。
`mino.env` 保持原有 `0600` 权限且不被改写，既有作业锁继续以 `O_RDONLY|O_NOFOLLOW` 非阻塞获取。

升级暂停原本 active 的固定 PM timers（以及已安装且 active 的可选
`mino-sqlite-backup.timer`），复用 scheduled、quality、receipts 三把
已安装作业锁，并在可选备份锁 `/var/lock/mino-sqlite-backup.lock`
存在时一并获取互斥锁；锁忙或 oneshot（含已安装的可选备份作业）仍运行则终止切换。
旧实例未安装可选备份单元或尚未生成可选备份锁时不会阻塞升级，也不会将缺失作业锁
重建成 root 私有文件。保持原本 inactive/disabled/masked 的 timer，不自动启用停用的服务。
切换后复用 `Type=oneshot` 的 `mino-feishu-preflight.service`，以 `journalctl` 中本次唯一新 invocation 及关联 `JOB_RESULT=done` 核验完成（`systemctl show` 保留 `InvocationID` 时交叉核对，oneshot 结束后已回收为空时仍以唯一新 journal 成功输出及关联 `done` 验收；错误、冲突或歧义不得被无归属 `done` 掩盖），并要求每个命令 PID 恰好输出一份完整顶层成功 JSON（`storage.backend: sqlite` 严格 1 条、`storage.backend: feishu` 严格 2 条，兼容普通文本 warning，但混合失败、重复、截断 JSON 或非合法顶层 `"success": true` 均阻断并回滚），
再在同一 10 秒启动观察窗口内轮询对应必选常驻服务（及升级前 active 的可选 `mino-web.service`）的实际进程身份、目录和 loopback health；每次重试重新核对进程，不凭旧健康结果放行。持续不匹配或超时仍失败。失败时恢复实际前序并重做
验收；代码回退不撤销业务写入或外部消息。补偿无法验收时保留触发暂停，记录恢复
缺口并等待人工核定，不能宣称调度已安全恢复。正常成功或已验收的补偿才恢复原 timer。

正常激活及 timer 恢复成功后，默认自动维护历史版本，无需额外清理开关：

- 保留当前版和升级前实际运行的版本；更高的待激活版本也保留。
- 只处理同一 releases 根下、有完整安装身份回执且内容未变的标准旧版本。
  缺回执、分支/手工 rollback、额外文件或空状态目录均保留。
- 保护配置、保留环境依赖及当前进程引用的目录；引用观察失败/权限未知时保留候选。
  不跟随 release symlink，不清共享环境、生产数据库、报表或升级证据。
- 升级失败、未验收补偿或 timer 恢复失败均不清理。本入口必须执行受控重启，
  不提供跳过重启后清理。清理失败不回滚健康升级，单独记录 `post_upgrade_cleanup`。

回执为指定 runtime 下独占的 `release-upgrade-<ID>.json`，保存预览、实际前序、
验收、恢复及清理路径。删除前逐项持久化 `deleting_path`；失联/中断后先读回回执和
源对象，不自动重放。新升级锁只约束采用本入口的升级；旧逐次 `activate.py`
不遵守它，禁止并发执行。首次采用须使用包含本入口的新控制器；发布代码本身不会
让旧控制器自动改用新流程。现有历史手工目录仍需单独核定和批准清理。

## 使用共享 wheel 准备新版本

在部署主机上，以部署用户备齐目标版本的 requirements.txt 以及部署所需的
额外 SDK。OM 和 PM 可以使用同一个 wheel 目录。PM 单独按自己的依赖清单选包。
备包完成后，用已验证的 wheel 目录准备一个新的版本目录：

```bash
bash scripts/prepare_release.sh --ref "$PM_TAG" --dir "$PM_RELEASE_DIR" \
  --wheel-dir "$WHEEL_DIR"
```

> **首次采用提示（宿主机当前运行旧版本尚未包含 `scripts/prepare_release.sh`）**：
> 先从目标正式版 `vX.Y.Z` 的已校验 Release 运行包（或已切到 `vX.Y.Z` 的本地只读仓库目录）获取同版本的 `scripts/prepare_release.sh` 与同目录 `scripts/install.sh`，再执行上述命令准备 `/opt/mino/releases/X.Y.Z`；不要继续向旧版 `scripts/install.sh` 传递已退役的 `--prepare-offline` 参数。

上述变量分别是明确的发布标签、尚未使用的绝对版本目录和本地 wheel 目录。
已启用额外 SDK 时，加上 `--extra-requirements "$PM_EXTRA_REQUIREMENTS"`，
使用部署方维护的本地依赖清单。脚本从发布源下载并校验 PM 源码包，再禁用
pip 索引，仅用本地二进制 wheel 安装并执行 `pip check`。成功后停在准备阶段。
缺包时当前服务入口保留，下一次用未使用的版本目录重试。

切换前，用目标版本的最终目录和解释器，在隔离配置、数据、报告目录和测试端口
检查 API。盘点线上 API、launcher、定时任务和写入数据的监听器。首次迁移时，
保留并备份旧服务定义及 launcher，准备一个先指向现有应用目录的稳定链接。
暂停相关触发并等写任务退出后，由现有 `scripts/install_linux.py` 将这些入口
统一绑定该稳定链接及其 `.venv/bin/python`，配置和数据路径沿用既有路径。
核对旧版本经该链接能正常工作，再原子更新链接指向准备好的目标版本，
重新启动相关长进程，验证 API、实际解释器和任务入口后恢复原触发状态。

健康检查失败时，停止新版长进程并恢复此前的链接。首次迁移还应恢复旧单元
和 launcher，再读回当前路径、版本、API 和原任务状态。每次在切换预览中确认
服务操作权限和恢复命令。

### Scheduled NAV scope

The shared `scripts/mino_scheduled_job.sh` reads `nav.accounts` and `futu.profiles`
independently via read-only `mino admin config scheduled-scope --shell-kv`.
`nav.accounts` must be explicitly configured (legacy implicit defaults are no longer
assumed); when omitted or empty, morning and morning-resume fail closed before any
sync or write. Normal morning syncs every account configured in `futu.profiles`
(skipping sync for manual-only setups where `futu.profiles` is empty) and blocks
`daily-job` if any Futu sync fails; `morning-resume` runs `daily-job` directly on
`nav.accounts`; `evening` syncs only `futu.profiles` (skipping cleanly on manual-only
setups, and failing closed when both `nav.accounts` and `futu.profiles` are empty).
Existing installations that explicitly configure their own `nav.accounts` and
`futu.profiles` remain fully compatible. This code change does not modify installed
schedules or activate a new release; those require a separately authorized upgrade.

## 可选只读 Web 服务

`mino-web.service` 默认只生成 unit，不启用。先在 `config.yaml` 配置嵌套
`web:`（配置规则见 `src/web/config.py`），例如：

```yaml
web:
  listen_host: 127.0.0.1
  port: 8767
  allowed_cidrs: [127.0.0.1/32, '::1/128']
  state_dir: /var/lib/mino/web
  visible_accounts: [acct-a, acct-b]
  default_account: acct-a
```

在已发布版本的安装目录，配置 `web:` 后先由 root 准备状态目录，再以服务用户
和相同配置/环境及显式 `--state-dir` 初始化认证，最后显式启用。三步顺序不可省略：

```bash
cd /opt/mino/current
sudo ./.venv/bin/python scripts/install_linux.py --apply
sudo -u "${PM_RUN_USER}" mino admin auth init --state-dir /var/lib/mino/web
sudo ./.venv/bin/python scripts/install_linux.py --apply --enable-web-service
```

若使用自定义安装目录、配置路径或仅在环境文件配置 `MINO_WEB_STATE_DIR`/`PM_WEB_STATE_DIR`，三步须保持相同的 `--app-dir`、`--web-state-dir`、`--state-dir` 与 `MINO_CONFIG_FILE`/环境文件绑定（`install_linux.py` 在受管 unit、launcher 与预检中默认绑定 `MINO_DEFAULT_WEB_STATE_DIR=/var/lib/mino/web`，老版本未重渲染的受管 unit/launcher 亦可经 `MINO_DEFAULT_DATA_DIR` 保持原 `/var/lib/mino/web` 不漂移）；例行 `--apply` 会严格校验并保留这些设置。

安装器按需准备 `web.state_dir`（服务用户属主、`0700`），不生成密码。
启用前要求 `auth/` 为 `0700`、`auth/auth.sqlite3` 为 `0600` 常规单链文件，
两者均属于服务用户；状态目录、认证目录和认证库均不得为 symlink。
单独启用 Web 不运行飞书凭据预检，也不向 Web 配置 `LoadCredentialEncrypted`。
Web 内存软/硬限制为 `MemoryHigh=96M`、`MemoryMax=160M`。
`ProtectHome` 按代码读取路径和状态/三库 WAL-shm 目录动态设定；
`ReadWritePaths` 只开放这些目录，业务库通过 SQLite `mode=ro` 和 `query_only=ON` 保持只读。

受控 `release_upgrade` 会将升级前 active 的 Web 与必选服务一起停服、切换、启动及验收，
失败时一同回滚；未安装或 inactive 的 Web 不会被自动启动。
