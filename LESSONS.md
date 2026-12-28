# 开发经验

只记录真实发生、具有复用价值且有证据的问题，不记录任务流水账。
返工时先考虑测试或自动检查；已有检查能覆盖的，链接它而不再造一套规则。
历史验收结果只证明当时状态，不代表当前测试已通过或生产问题已关闭。

## 条目格式

条目按**业务认知**、**架构设计**、**工程实现**、**交付运维**四类组织，每条使用稳定主题，并填写：

- **触发条件**：什么任务、输入或运行状态下应检查。
- **错误原因**：已证实的机制；未证实的猜测不能写作根因。
- **下次检查方式**：具体检查位置、回归用例或命令；无自动检查时说明限制。
- **证据**：仓库内的问题/修复记录与对应测试或实现链接。

## 业务认知

### 依赖读取失败不等于业务来源变更

- **触发条件**：现金流 source hash / correction 生成路径加入 NAV、日历等外部证据读取。
- **错误原因**：把门禁读取放在来源格式校验的异常捕获内，瞬时 NAV 故障会落到 raw
  source 分支，产生不同 hash，错误 supersede 未变的现金流并把扫描记成完成。
- **下次检查方式**：来源规范化和依赖门禁分别处理；来源未变但依赖失败时，验证
  scan 失败、preview 报错、没有新 correction 和 CASH 写入。运行
  `tests/test_cash_flow_effect_service.py::test_nav_outage_does_not_supersede_unchanged_cash_flow_or_complete_scan`。
- **证据**：[现金流回归](tests/test_cash_flow_effect_service.py)。

## 架构设计

### 写入成功与回读成功需要分别确认

- **触发条件**：富途同步在 MMF 等阶段收到飞书 `1254607`，回执提示可能部分写入。
- **错误原因**：2026-11-26 账户同步的 PUT 成功，随后 GET 返回 HTTP 400 /
  code 1254607，旧策略未重试该读取，导致在途阶段未执行。随后对账确认 MMF 已匹配；
  上游数据未就绪的具体原因尚未确定。
- **下次检查方式**：按 log_id 核对失败请求方法及前序写入，再 dry-run；仅对已知
  临时读取错误有限退避，不重放写入或整轮同步。测试覆盖分页、耗尽、deadline、
  等待提示及成功 PUT 后仅重试 GET。
- **证据**：[回归测试](tests/test_feishu_throttling.py)、
  [运行手册](docs/runbook.md#feishu-read-throttling)。

### 批量持仓事件按账户复用富途快照

- **触发条件**：改动飞书持仓事件处理、批量核对或富途证据读取时。
- **错误原因**：事件内每条富途持仓都重新拉取账户快照，重复刷新资金查询。单条限频
  可触发整批重试，再次消耗同一额度。
- **下次检查方式**：用包含 21 条同账户记录及另一账户记录的事件，断言每次尝试
  分账户最多观测一次，并在重试时重新观测。
- **证据**：[监听器运行手册](docs/holdings-event-listener-runbook.md)、
  [事件回归测试](tests/test_holding_event_inbox_service.py)。

### 交易日历按操作隔离批量回溯并保留上游主因

- **触发条件**：改动多账户日净值、期权盘后回溯、现金流历史扫描或涉及 OpenD `Qot_RequestTradeDate` 的日历查询与失败归因时（区别于持仓事件按账户复用富途资金快照）。
- **错误原因**：逐日轮询 CN/HK/US、跨账户或子阶段重复查日历、单市场期权回溯顺带拉取无关市场，以及升序历史扫描打穿向后窗口，易触达 OpenD 30 次/30 秒限流；若跨作业或并发操作共享缓存、把未知/异常当作休市或缓存失败态，会污染状态或阻断恢复。此外 `ctx.close()` 异常、异常处理二次查日历及下游 `missing_snapshot_price` 会掩盖上游限流/连接主因或导致 Incident 日期归桶错位。
- **下次检查方式**：在操作边界经 `new_operation_scope()` / `fork_operation_calendar()` 隔离实例，用 `[day - 35d, day]` 批量窗口且仅缓存经严格校验的已确认布尔值（含开市 `True` 与休市 `False`；未知 `None`、越界、畸形与限流态绝不当作休市且永不缓存）；同操作内对 `opend_rate_limited` 抑制重复请求，单市场回溯走 `explain_market()`，升序扫描先倒序预热。上游故障映射到固定词表 `CALENDAR_FAILURE_REASONS`，`ctx.close()` 异常不覆盖主因，NAV/Incident 归因原子配对并前置保留上游 `(category, market, reason)`，已解析日期后的异常不再重查日历、未解析时携带 `candidate_date`。核验 `tests/test_daily_nav_services.py`（批量窗口、限流抑制、关闭异常、操作隔离与长假回溯用例）、`tests/test_nav_option_session_injection.py::test_option_calendar_rate_limit_surfaces_upstream_root_cause_over_missing_snapshot_price`、`tests/test_cash_flow_effect_service.py::test_commit_scan_ascending_historical_apply_flows_prefetches_newest_first`、`tests/test_incidents.py::test_daily_nav_job_failed_incident_surfaces_upstream_option_calendar_root_cause_and_sanitizes` 与 `test_auto_nav_calendar_failure_buckets_on_candidate_date_and_resolves_on_success`。
- **证据**：[交易日历契约](docs/nav-trading-calendar.md)、
  [日历服务](src/app/business_calendar_service.py)、
  [日净值归因](src/app/account_nav_recorder_service.py)、
  [日净值日历回归](tests/test_daily_nav_services.py)、
  [期权主因回归](tests/test_nav_option_session_injection.py)、
  [扫描预热与隔离回归](tests/test_cash_flow_effect_service.py)、
  [事件归因回归](tests/test_incidents.py)。

### 权威元数据必须穿过缓存和兼容回退

- **触发条件**：修改 NAV 索引、进程重启恢复、飞书字段兼容重试或单笔/批量写入。
- **错误原因**：本地索引曾丢弃 `details.finality`，重启后把有效 final 记录误判为
  `existing_nav_not_final`；另一处 `FieldNameNotFound` 回退曾删除 `details` 后重试，
  造成写入表面成功、飞书未保存权威 finality，而缓存声称完成。
- **下次检查方式**：运行 `python -m pytest tests/test_nav_bulk_upsert_minimal.py -q`；
  保留远端 → 索引 → 重启往返测试，以及单笔/批量 create/update 的拒绝降级测试。
  核实缺失必需元数据时无成功缓存发布；无 finality 的历史兼容路径仍按原约定工作。
- **证据**：[回归测试](tests/test_nav_bulk_upsert_minimal.py)、[存储实现](src/feishu/repositories/nav_history_repository.py)。

## 工程实现

### 跨账户异步回读须以代际号拦截迟到响应

- **触发条件**：Web 现金流写入返回 `202 pending_reconcile` 或 `409` 受保护后触发异步回读，且用户发生跨账户切换（`A → B → A`）。
- **错误原因**：切出账户时 `switchAccount` 已递增 `state.generation` 并收口 `transientRefresh`/`pendingHandoff`/`reading`；切回原账户后 `owner === state.account` 与 `opToken` 重新成立，`settleCashWriteMutation` 与 `handleProtectedEffectConflict` 若未在 `await` 后立即按 `generation` 丢弃旧响应，迟到回读会解锁新一轮在途 recheck 或覆盖已核实的 `需人工复核` 状态。
- **下次检查方式**：所有写后与受保护冲突异步回读在 `await` 后第一时间校验 `state.generation`，不匹配即直接返回、不再回写 `cashNotes`。核验 `tests/test_web_v18_cash_and_settings.py::test_v18_aba_late_202_and_409_reads_preserve_recheck_inflight_and_result_chrome`。
- **证据**：[前端回执实现](src/web/static/site.js)、
  [跨账户 ABA 回读回归](tests/test_web_v18_cash_and_settings.py)。

### HTTP 成功状态不代表飞书业务请求成功

- **触发条件**：修改飞书客户端重试、持仓分页读取或同步失败诊断时。
- **错误原因**：2026-11-25 的账户同步收到 HTTP 200 / code 1254290；旧客户端
  仅对 HTTP 429 退避，业务限流立即中断同步。具体触发额度尚未确定。
- **下次检查方式**：覆盖 GET 业务限流恢复、重试耗尽、分页不重放、deadline 和
  服务端等待提示；保证不把新重试扩展到写入或其它业务错误，日志不包含业务载荷。
- **证据**：[回归测试](tests/test_feishu_throttling.py)、
  [运行手册](docs/runbook.md#feishu-read-throttling)。

### SQLite 事务上下文不等于关闭连接

- **触发条件**：常驻监听或反复轮询通过共享 OperationStateStore 创建 SQLite 连接，
  包括没有待处理事件和异常退出的分支。
- **错误原因**：将连接的事务上下文当作连接生命周期管理；提交/回滚后没有保证关闭，
  可累积文件描述符。共享连接入口已改为在 `finally` 显式关闭，并保留事务语义。
- **下次检查方式**：检查共享连接入口及调用者；修改生命周期时运行
  `python -m pytest tests/test_operation_state_store.py -q`，保留正常/异常路径关闭、
  commit/rollback 和空队列反复 claim 的断言。
- **证据**：[连接实现](src/app/operation_state/_base.py)、[回归测试](tests/test_operation_state_store.py)。

### 数值规范化不能依赖 Decimal 运算精度

- **触发条件**：将原始持仓 quantity／avg_cost 转成基线、比较值或 case digest；尤其是
  完整读表包含范围外数据，或原始数字超过默认 28 位精度时。
- **错误原因**：用 `quantize`／`normalize` 做字符串规范化，前者对 `1e30` 抛异常，
  后者会舍入长小数；投影在范围过滤前调用时，一条排除行也能阻断整轮扫描。
- **下次检查方式**：以不改变数值的格式转换生成 canonical 值；运行
  `python3 -m pytest tests/test_holding_change_monitor.py tests/test_holding_change_monitor_boundaries.py -q`，
  保留不同 Decimal precision、大数／长小数、范围外 quantity／cost 及长小数变更断言。
- **证据**：[共享数值规则](src/domain/holding_values.py)、
  [观测回归](tests/test_holding_change_monitor.py)、
  [精度与 canonical payload 回归](tests/test_holding_change_monitor_boundaries.py)。

## 交付运维

### 完成声明不能强于验证证据

- **触发条件**：部分检查通过，但全库检查存在失败或本任务尚无生产验收时准备收口。
- **错误原因**：监听器修复曾在全库 Ruff 仍报继承问题时标记满足全部检查，顶层完成
  声明与详细结果矛盾；改动文件 lint 通过不能推导为全库 lint 通过。
- **下次检查方式**：逐项对照验收条件、命令退出状态和改动范围；继承基线需给出证据，
  明确失败、未运行和剩余阻塞，不绕过门禁，也不越界修无关文件。该项仍需收口时人工核对。
- **证据**：历史监听器评审发现 DR-FD-01 及其修复复核。其中历史 Ruff 数量不代表当前基线。

### Git 忽略规则不定义用户发布范围

- **触发条件**：发布源码归档、构建用户运行包或调整安装器获取代码的路径。
- **错误原因**：v0.2.13 仅创建 GitHub Release，自动归档包含已跟踪的测试、开发流程和
  评审记录；安装器使用完整 `git clone`，即使归档过滤也不能缩小该安装路径的范围。
  `.gitignore` 不排除已跟踪文件，也不控制 `git archive`。
- **下次检查方式**：使用 `.gitattributes` 的运行文件白名单构建实际归档，运行
  `python -m pytest tests/test_release_package.py -q`，同时检查归档内容、必要资源、
  默认安装路径和校验失败分支；完整源码安装须显式选择，不能作为下载失败的回退。
- **证据**：v0.2.13 发布归档排查、
  [归档白名单](.gitattributes)、[归档与离线安装回归](tests/test_release_package.py)。
