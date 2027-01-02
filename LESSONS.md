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

### 读写双侧交易日历必须共用单一权威口径并严格超界 fail-closed

- **触发条件**：新增或修改离线质量门禁、CLI 状态检查、`SyncStatusService`、业绩缺口统计、`IncidentService` 产物读取，或引入/退役节假日配置键时。
- **错误原因**：2027-01-02 08:25 CST 生产误报 `NAV_EVIDENCE_STALE`：写侧 `DailyNavJobService` 按三市场交易日历正确跳过全三市元旦休市 `2027-01-01`，但读侧 `load_offline_nav_calendar()` / `build_offline_calendar()` / `PerformanceQueryService` 仍读取已退役手工配置 `nav.holidays` / `calendar.holidays`（停留在 2026-10-07 且混入单市场假期），导致跨年误报与单市场假期漏报。R1 复核进一步检出：仅靠 `previous_business_day` 抛错会被先跳过周末的逻辑绕过（`2028-01-03`/`2028-01-01` 窗口日与 `2023-12-29` `latest_nav_date` 越界漏检）、升级后首刷前旧 `quality/status.v1.json` 产物未被本地重判、`performance return/attribution` 被实际锚点覆盖请求截止日、`SyncStatusService` 默认仍走 `futu_opend` 以及 `9999-12-31` 日期步进溢出。
- **下次检查方式**：所有离线读侧（含 `load_offline_nav_calendar`、`build_offline_calendar`、`PerformanceQueryService`、`SyncStatusService` 默认路径）统一使用仓内权威静态 CN/HK/US 交易所日历（零 OpenD/网络），禁止重新引入手工 `holidays` 配置分支；静态日历覆盖核验（`2024-01-01..2027-12-31`）必须同时覆盖窗口日、回溯各日（含周末）、参与判断的 `latest_nav_date` 与业绩请求起止边界，并对 `date.max` 防溢出；读取历史 `quality/status.v1.json` 产物时必须经 `reevaluate_artifact_nav_dataset` 纯本地重判 `pm.nav`（保其他阻断、纠偏误报/漏报、拦截越界、缺证据不标 `calendar_verified=True`）。运行 `python3 -m pytest tests/test_offline_static_calendar_plan_a.py tests/test_pm_quality.py tests/test_mino_cli_domains.py -q`。
- **证据**：[静态三市场日历](src/domain/nav/exchange_calendar.py)、
  [离线新鲜度与产物重判](src/app/quality/nav_freshness.py)、
  [方案 A 与 R1 反例回归测试](tests/test_offline_static_calendar_plan_a.py)。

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

### SQLite 纯手工账户不得默认触发 OpenD 日历连接且测试门禁须硬阻断

- **触发条件**：在无 `futu.profiles` 且未显式配置 `nav.calendar_source` 的 SQLite
  部署或隔离测试中调用 `PortfolioService.daily_nav_job` / `nav_gap_recovery_service`。
- **错误原因**：`daily_nav_job` 曾无条件调用 `BusinessCalendarService.from_config()`，
  进而经 `OpenQuoteContext` 尝试连接本机 `127.0.0.1:11111`；业务层捕获连接异常并转成
  失败结果时，测试表面仍可能通过，但宿主/隔离 HOME 会留下真实 `ConnectFail` 日志。
- **下次检查方式**：无 `futu.profiles` 的 SQLite 默认路径使用静态官方交易日历；
  测试框架通过 `tests/_opend_socket_guard.py`、`tests/_sitecustomize/sitecustomize.py`
  与 `tests/conftest.py` 在主进程和子进程双层阻断 `socket.connect`/`connect_ex`/`create_connection`
  访问 `11111` 端口与任意非回环外网，即使异常被捕获也会在测试结束独立断言零尝试。
  运行 `python3 -m pytest tests/test_opend_socket_guard.py tests/test_nav_coverage_audit_and_ledger.py -q`。
- **证据**：[服务日历路由](src/service/application.py)、
  [测试级 Socket 守卫](tests/_opend_socket_guard.py)、
  [守卫回归](tests/test_opend_socket_guard.py)、
  [无飞书账本与零连接回归](tests/test_nav_coverage_audit_and_ledger.py)。

### 历史净值恢复与 Web 只读契约须对齐跨层字段和派生快照兼容性

- **触发条件**：改动历史净值补算的下游重算路径、Loopback HTTP 路由参数注解、或
  Web 概览/历史抽屉 DOM 结构与摘要键名时。
- **错误原因**：（1）`src/service/http.py` 在 `from __future__ import annotations` 下误用未导入的 `Dict[str, Any]`，触发 FastAPI 运行期 `ForwardRef` 校验失败；（2）`WebRepository` 返回 `show_alert`/`status` 而前端初次渲染误读 `has_anomaly`/`overall_status` 且漏接 `switchAccount` 路径；（3）将 `#history-gap-banner` 顶层改为 `<div>` 破坏了既有排版审计对 `#history-gap-banner > span` `text-wrap: balance` 的断言；（4）多日恢复须先落 write-ahead intent 并对目标及各下游窗口复核现金流与 FX 确认指纹，防止仅存意图被误认为已提交或静默吞掉现金流变化。
- **下次检查方式**：新增内部 HTTP 路由必须有真实 `TestClient` 往返测试，新增前端状态必须经真实无头 Chrome 覆盖首次加载、抽屉跳转、切账和既有 `test_typography_and_spacing_audit_chrome`；多日恢复回归覆盖写前中断、非原子崩溃、现金流/FX 指纹漂移。运行 `python3 -m pytest tests/test_nav_gap_recovery_engine.py tests/test_nav_coverage_web_e2e.py tests/test_web_workspace_ui.py::test_typography_and_spacing_audit_chrome -q`。
- **证据**：[恢复引擎](src/app/nav_gap_recovery_service.py)、
  [恢复回归](tests/test_nav_gap_recovery_engine.py)、
  [Web 端到端回归](tests/test_nav_coverage_web_e2e.py)、
  [前端实现](src/web/static/site.js)。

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

### 审计/维护只读查询不得静默吞错或依赖不存在的连接/字段名

- **触发条件**：新增 SQLite 审计查询、维护预览或只读接口，直接引用存储连接方法或表列，并包一层宽泛 `except Exception` 返回空值。
- **错误原因**：`#197` 初稿中 `extract_latest_non_futu_mutation_utc` 与 `patch_nav_maintenance_fields(dry_run=True)` 调用了不存在的 `readonly_connection`（实际为 `read_connection`）及 `holding_audit_log` 中不存在的 `broker` 列，宽泛异常吞错导致周一删仓仍被放行用实时持仓代填上周五；飞书维护补丁读失败返 `None` 也弱化了基线保护。
- **下次检查方式**：新增存储查询必须对照 `src/storage/sqlite/connection.py` 与 `src/storage/sqlite/schema.py` 核实真实接口与列名，失败路径走 fail-closed（抛出明确错误阻断正式写入），并用真实 SQLite 增改删与故障注入回归测试（如 [test_nav_remediation_counterexamples.py](tests/test_nav_remediation_counterexamples.py)）验证。
- **证据**：`#197` 独立深审 [code-review-20261229-184300.md](docs/reviews/code-review-20261229-184300.md) 发现 02、14 及其反例回归测试。

### 非官方单源豁免与顶层包装合并会架空历史报价双源共识

- **触发条件**：接入历史不复权收盘价来源、期权收盘价或 Agent 联网补证原始行绑定，涉及“复用已有源”或“通用 JSON/CSV 解析”时。
- **错误原因**：`#197` 初稿在 `HistoricalQuoteResolver` 对非官方 `futu_opend` 开了单源成功豁免、未校验返回 `code`/币种/未复权，期权收盘未检查 `opend_provider.enabled`；同时 `quote_evidence.py` 把文档顶层标量合并进列表行且未对来源 host 与原始行独立去重，同一行改写顶层包装即可冒充两个独立上游。
- **下次检查方式**：所有非交易所官方原始收盘（含复用 OpenD 与期权）必须经同一 `evaluate_quote_consensus` 裁定双独立上游一致；原始行绑定禁止合并顶层包装标量、强制校验格式/URL/目标市场并按来源 host 去重；用单源、错码、币种不明、同数据换包装、禁用 OpenD 期权反例测试验证。
- **证据**：`#197` 独立深审发现 05、16 与 [test_nav_exchange_calendar_and_quote_evidence.py](tests/test_nav_exchange_calendar_and_quote_evidence.py)。

### 应用工厂、只读探查与布尔确认必须经真实入口端到端核验

- **触发条件**：在服务工厂装配调度/建账钩子、新增只读状态 API 或解析 JSON/YAML 写入确认与授权开关时。
- **错误原因**：`#197` 初稿仅用直注 Mock 测 `ScheduleManager`，漏测 `PortfolioService.schedule_manager()` 未接 macOS/Linux 渲染器及 Lynx 建账绕过钩子；`GET /api/v1/schedule/status` 复用可写 `OperationStateStore` 在空目录建库；`bool(payload.get("confirm"))` 把字符串 `"false"` 当真值放行写入。
- **下次检查方式**：工厂与所有真实入口（CLI、FastAPI、Lynx）必须用隔离目录和假命令执行器端到端测试；只读 GET 校验空目录/旧库字节零变更；所有写入确认和配置开关只接受严格布尔值并共享同一有效策略投影。
- **证据**：`#197` 独立深审发现 01、09、13、19、20 与 [test_nav_remediation_counterexamples.py](tests/test_nav_remediation_counterexamples.py)。

### 禁止用宽泛捕获或宽松替身掩盖真实接口签名、主键列与多缺口边界

- **触发条件**：编写跨层调用（如 `PortfolioReadService.build_snapshot`、`FeishuClient.list_records`、SQLite `nav_schedule_state` 只读查询）或为隔离测试编写本地桩对象时。
- **错误原因**：`#197` 二轮独立深审检出多处“真实签名错配被宽松桩/宽泛异常掩盖”问题：（1）`DailyNavJobService` 对 `build_snapshot` 捕获 `TypeError` 并回退为不传 `valuation_fx`/`holdings_provenance`，导致富途采证汇率与来源从未真正传入估值快照；（2）`NavHistoryRepository._read_existing_details_for_record` 误传 `(self.app_token, self.table_id)` 且将非 list 返回降级放行，而 `FeishuClient.list_records` 真实签名以表名 `'nav_history'` 为首参；（3）`_ReadOnlyNavScheduleStateReader` 查 `WHERE id = 1` 而建表主键为 `singleton_id = 1`，`SyncStatusService` 引用不存在属性 `self.operation_state_db_path`，均被外层 `except` 静默吞成 `None`；（4）多缺口（D1、D2 均缺，D3 已存在）恢复 D1 时未检测 D1 与 D3 间仍有未补交易日 D2，提前改写 D3。
- **下次检查方式**：禁止对真实内部协作者吞掉 `TypeError`/`sqlite3.OperationalError`/`AttributeError`；外部边界替身必须严格对齐真实方法签名与载荷结构（如 `FutuBalanceSyncService` 的 `cash_write.fx.rates` 与 `FeishuClient.list_records('nav_history', ...)`）；跨进程只读查询须用真实建表后库端到端读取验证，运行 [test_nav_remediation_round2_counterexamples.py](tests/test_nav_remediation_round2_counterexamples.py)。
- **证据**：`#197` 二轮独立深审 [code-review-20261229-201109.md](docs/reviews/code-review-20261229-201109.md) 发现 03、05、06、11、13 与 [test_nav_remediation_round2_counterexamples.py](tests/test_nav_remediation_round2_counterexamples.py)。

### 整段边界、按资产/品种/真实出处校验与同口径摘要比对

- **触发条件**：实现多日链式回算、局部余额更新、多品种报价共识、跨生产者/消费者摘要比对或调度单元路径/时间规则解析时。
- **错误原因**：`#197` 三轮独立深审检出多类“只检查首尾或外层弱匹配”的边界漏洞：（1）下游重算仅看首个下游日相邻缺口，遇到 `D1(缺)→D2(有)→D3(缺)→D4(有)` 时跨过未补的 D3 改写 D4；（2）按券商全量清空余额资产导致只覆盖单币种的 `dated_balance_snapshots` 误清同券商货基/美元现金；（3）场外基金与同号 A 股未在共识与检索层强绑定品种与交易所，且未注册转抄域名仅凭正文自报 `origin_vendor` 即可凑两票；（4）预检归档存 `valuation` 归一化摘要，恢复端却用 6 字段业务投影比对导致真实归档永远报冲突；（5）调度探针用字符串包含核对路径（`/data` 误匹配 `/data-old`），Web 过期时间缺失真实规则时退回默认周一至周六 08:10，预览外部时钟未与真实收盘外发时钟隔离。
- **下次检查方式**：链式重算必须沿整段逐相邻日识别缺口与非正式断点；局部余额证明精确到 `(broker, asset_id, asset_type, currency)` 且禁止清空未证明项；品种、交易所与已验证 HTTPS 发布域名及行内出处同时校验；跨层摘要校验必须复用同一投影函数，并在真实生产者产出上端到端互验；调度路径按精确键值/token 核对、触发规则无法核验时显式标未知；运行 [test_nav_remediation_round3_counterexamples.py](tests/test_nav_remediation_round3_counterexamples.py)。
- **证据**：`#197` 三轮独立深审 [code-review-20261229-221044.md](docs/reviews/code-review-20261229-221044.md) 发现 01–09 与 [test_nav_remediation_round3_counterexamples.py](tests/test_nav_remediation_round3_counterexamples.py)。

### 同码异种证券键隔离、单源字段提取与真实安装模板验证

- **触发条件**：按资产代码映射历史价格、编写字段校验与取值逻辑、或为部署探针编写测试夹具时。
- **错误原因**：`#197` 四轮独立复审检出四类隐蔽边界缺陷：（1）同账户同码 A 股（`000001`）与场外基金（`000001`）均写入 `prices["000001"]`，基金后写静默覆盖股票收盘价；（2）`normalize_quote_symbol` 剥离无点前缀 `SH000001`，但交易所提取只认带点 `SH.`，导致跨所行漏过；（3）`has_fund_nav_field` 包含 `fund_nav`，取值链路却遗漏 `fund_nav` 回退读到 `close`；（4）Linux 系统级探针仅在测试中用用户级单元布局验证，未用 `scripts/install_linux.py` 真实模板（`MINO_DEFAULT_DATA_DIR` + `EnvironmentFile`）实测，导致真实受管服务误报 `registered_broken`；异时多条 plist 与非零秒 `OnCalendar` 未置 `rule_verified=False`，且新增 `unknown` 状态漏入健康账户调度告警判定。
- **下次检查方式**：跨品种共享代码时以带品种前缀的类型化键贯穿取价与估值（并在估值端拒绝跨品种明文价格）；前缀提取与归一化、字段校验与取值必须共用同一定义；部署探针必须直接调用安装器真实渲染函数生成隔离夹具，区分明确不符（`registered_broken`）与不可核验（`unknown`），并保证调度异常状态清单在总览与历史抽屉同源；运行 [test_nav_remediation_round4_counterexamples.py](tests/test_nav_remediation_round4_counterexamples.py)。
- **证据**：`#197` 四轮独立复审 [code-review-20261229-224732.md](docs/reviews/code-review-20261229-224732.md) 发现 01–06 与 [test_nav_remediation_round4_counterexamples.py](tests/test_nav_remediation_round4_counterexamples.py)。

### 非 root 受管服务不得直接读取 root:root 0600 EnvironmentFile 来证明同源

- **触发条件**：在 Linux systemd 系统级只读探针（`SystemdSystemReadOnlyBackend`）核验 `mino-nav-daily.service` 实例归属，或为安装器受管单元编写权限夹具时。
- **错误原因**：v0.2.53 在 ECS 实测中，安装器将 `/etc/mino/mino.env` 写入为 `root:root 0600`，而 `mino-api.service` 与 `mino-nav-daily.service` 以 `User=liuxie` 运行（由 systemd 以 root 注入环境变量）；探针直接读取 `mino.env` 触发 `PermissionError`，导致线上健康实例误报 `unknown` 并回滚至 v0.2.52。既有测试使用同用户可读临时文件，未覆盖真实的权限拒绝路径。
- **下次检查方式**：保持 `0600` 且不提权、不读受保护内容；仅 `SystemdSystemReadOnlyBackend` 在 `EnvironmentFile` 报 `PermissionError` 时，经既有只读 runner 执行 `systemctl cat mino-nav-daily.service`、`systemctl cat mino-api.service` 与 `systemctl show mino-api.service`，核验两单元含 drop-in 的静态归一化 `EnvironmentFile` 列表（顺序、可选 `-`、数量、路径，拒 `%`/通配符）、已知安装器 `ExecStart`/环境继承形式与 `app_dir`（支持 `current` 软链、拒断链）、独立核对 NAV 内联配置/数据无矛盾，且在三项期望路径齐全前提下证明当前调用进程确为该活跃受管 `mino-api.service` 并与期望配置/数据同源（防外部进程冒用）；明确 NAV 或内联冲突仍优先报 `registered_broken`，且不改变全可读或 `systemd --user` 行为。测试须用安装器真实渲染单元与确认触发 `PermissionError` 的无权限 `mino.env` 夹具（兼顾 root CI），运行 `python3 -m pytest tests/test_nav_schedule_197_envfile_permission.py -q`。
- **证据**：v0.2.53 ECS 实测回滚 v0.2.52（`#197`）、[调度探针实现](src/maintenance/schedule_manager.py)、[无权限 EnvironmentFile 回归](tests/test_nav_schedule_197_envfile_permission.py)。

### CLI 投影字段与服务时钟透传必须以真实持久化存储和注入时钟端到端验证

- **触发条件**：在 `src/cli/` 新增/整合业务输出投影、或通过 `PortfolioService` 工厂方法装配下游只读质量/状态服务时。
- **错误原因**：整合 Mino CLI 28 项时检出两类跨层脱节：（1）`src/cli/commands/cash_flow.py` 从 `CashFlowEffectStore` 记录读取 `source.get("amount")`，而持久化层实际写入键名为 `signed_amount`（`source.signed_amount` 与顶层 `signed_amount`），导致真实 SQLite 效果预览的 `delta` / `source_amount` 静默返回 `None`；（2）`PortfolioService.sync_status_service()` 构造 `SyncStatusService` 时未透传 `self._now_utc_factory`，导致 `#204` 的 08:10 窗口在注入时钟场景下退回系统实时时间。
- **下次检查方式**：CLI 格式化层读取持久化对象字段前核对实际 repository/store 写入结构并用真实 SQLite 持久化记录端到端断言；`PortfolioService` 工厂装配带时间窗口判定的下游服务时必须显式透传 `now_utc_factory`；运行 [test_cli_optimization_22.py](tests/test_cli_optimization_22.py) 与 [test_cli_28_cross_regressions.py](tests/test_cli_28_cross_regressions.py)。
- **证据**：Mino CLI 28 项整合实测修复（[cash_flow.py](src/cli/commands/cash_flow.py)、[application.py](src/service/application.py)）、[test_cli_optimization_22.py](tests/test_cli_optimization_22.py) 与 [test_cli_28_cross_regressions.py](tests/test_cli_28_cross_regressions.py)。

### 飞书事件错误采用固定白名单摘要并全量封闭旁路，且不向无前检入口透传官方回放参数

- **触发条件**：在飞书事件订阅/监听链路（CLI、适配器、后台线程）输出错误或日志，或在普通应用入口扩展历史回放参数时。
- **错误原因**：R2–R4 复核检出：（1）对上游自由异常文本做正则清洗与占位还原存在结构化/片段/嵌套字段绕过风险，且 `lark-oapi`/`Lark` logger、CLI `--debug` traceback/异常链、以及三个后台事件线程的 `print(..., file=sys.stderr)` 均为高危旁路；（2）向不持有官方 `HoldingsNavPreflightService` 契约的 `PortfolioService.record_nav`/`daily_report_bundle` 透传 `valuation_ref` 会与官方 `DailyNavJobService`/`nav-close --valuation-ref` 形成双入口分叉。
- **下次检查方式**：飞书事件链路禁止透传上游异常原文与 `response.msg`，统一输出分阶段固定安全原因、固定错误码与安全异常类名，仅对明确响应字段 `code`（严格 `int` 非 `bool` 非嵌套）与 `log_id`（严格标量字符集、拒令牌形态及已知密钥 `>=4` 位切片）做白名单保留，存疑即省略；全程隔离接管 `lark-oapi`/`Lark` logger、封堵 `--debug` traceback 与三个后台线程原文输出；历史估值回放参数仅保留在官方 `DailyNavJobService`/`nav-close --valuation-ref`；运行 [test_cli_28_r1_counterexamples.py](tests/test_cli_28_r1_counterexamples.py)。
- **证据**：Mino CLI 28 项 R4/R5 收口修复（[feishu_events_ops.py](src/app/feishu_events_ops.py)、[bitable_event_adapter.py](src/feishu/bitable_event_adapter.py)、[holdings_event_adapter.py](src/feishu/holdings_event_adapter.py)、[admin_ops.py](src/cli/admin_ops.py)、[admin.py](src/cli/commands/admin.py)、[main.py](src/cli/main.py)）与 [test_cli_28_r1_counterexamples.py](tests/test_cli_28_r1_counterexamples.py)。
