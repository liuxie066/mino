# PM Quality Producer 操作契约

PM 拥有正股持仓、证券账户 cash、基金账户 MMF、NAV 和 OpenD 对账事实。
Quality Hub 只读取 PM 发布的脱敏状态，不读取 PM 数据库，也不替 PM 修复业务数据。

## 本地只读检查

```bash
./.venv/bin/python scripts/mino.py quality status --all --json
./.venv/bin/python scripts/mino.py admin config doctor --require-quality --json
```

- **SQLite 本地主存储路径**：`quality status` / `quality check` 直接只读查询本地 SQLite 与仓内静态 CN/HK/US 交易所日历（`2024-01-01..2027-12-31`，不依赖已发布 artifact，不触发刷新，不连接 OpenD）计算期望净值日与滞后，并在存在同窗口本地 artifact 时合并其只读证据。
- **非 SQLite（如 Feishu）与 HTTP reader（`GET /quality/status`）**：只读取最近一次原子发布的本地 `quality/status.v1.json` artifact，不连接 OpenD、不触发来源读取或线上刷新；本地 CLI / `IncidentService` 读取 artifact 时会对 `pm.nav` 按当前静态三市场日历做纯本地重判（升级后首刷前即可纠偏旧产物误报/漏报并拦截越界）。

## 权威刷新

```bash
./.venv/bin/python scripts/mino.py admin job quality-refresh --json
```

刷新会读取配置账户对应的 OpenD 证据并发布新的
`investment.quality_status.v1` artifact。它不得修改持仓、cash、MMF、NAV
或 Feishu 业务记录。

每次 producer 刷新会通过 `get_latest_nav(..., fresh=True)` 重新读取账户的最新 NAV 事实与估值证据（无自然日截断、不以进程缓存冒充最新事实），并按周一至周六 `08:10 Asia/Shanghai`（+15 分钟宽限至 `08:25`）与仓内权威静态 CN/HK/US 交易所日历（`2024-01-01..2027-12-31`，零 OpenD/网络；对窗口日、回溯各日含周末及参与判断的 `latest_nav_date` 均执行覆盖边界核验，任一越界 fail-closed 输出 `NAV_CALENDAR_CONFIG_INVALID`；已退役的 `nav.holidays` / `calendar.holidays` 不再参与判定）离线判定 NAV 新鲜度：来源失败输出不可用，超期漏跑时仅将 `pm.nav` 标为 `untrusted`（`NAV_EVIDENCE_STALE`）而不冤枉已落库的有效历史 `pm.prices`/`pm.fx`。带有明确未完成持仓快照标记的 NAV 不能发布为 trusted；需先完成已有快照恢复。重复 NAV 审计仍独立执行；SQLite 下 `quality status`/`check` 直接只读查询本地库与静态日历，非 SQLite 下 `quality status`/`check` 与 HTTP reader 仍只读取已发布产物（CLI 读侧附加纯本地静态日历重判），均不触发上述来源读取。

## 生产边界

- `quality.onboarded=false` 时保持未接入，不得伪装为 healthy。
- 启用 `mino-quality-refresh.timer`、修改 token、账户映射或生产服务均需独立授权。
- `GET /quality/status` 使用独立 bearer token，只监听 loopback。
- 缺失、过期、账号映射不唯一或 OpenD 不可用时必须输出
  `partial/unavailable/critical` 证据，不得用缓存值伪装新鲜事实。
- 正式 NAV 写入继续由 PM 本地质量门禁决定，不依赖 Hub 可用性。
