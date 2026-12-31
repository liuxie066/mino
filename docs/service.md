# Service API

The local HTTP service is the primary programmatic boundary. It delegates all
product behavior to `src/service/application.py`.

`skill_api.py` is not a service dependency; it is a compatibility adapter for
older Python/Skill callers.

## Run

Personal loopback background services (no system service registration; survives closing the launching terminal; manual start after host reboot):

```bash
./mino admin config doctor --json
./mino admin service api start --json
./mino admin service api status --json
./mino admin service web start --json      # requires initialized auth (`./mino admin auth init`) and readable SQLite ledger
./mino admin service web status --json
./mino admin service web stop --json
./mino admin service api stop --json
curl http://127.0.0.1:8765/health
```

`scripts/service.py {start,status,stop,restart}` delegates to the same shared controller (`src/maintenance/local_services.py`) for the local loopback API. Logs reside under `~/.mino/logs/` (`MINO_LOGS_DIR`), Web state and auth under `~/.mino/web/` (`MINO_WEB_STATE_DIR` / `web.state_dir`), and PID metadata is scoped per instance fingerprint without polluting `data/`. Personal `api start` rejects any non-loopback endpoint (including `service.lynx_api.enabled` binding a private IP); use managed `scripts/serve.py` / `scripts/install_linux.py` for dual-socket Lynx deployments.

Default URLs: API `http://127.0.0.1:8765`, Web `http://127.0.0.1:8767/login`. Delivery states follow Protocol 03: report `待本人设密` before `mino admin auth init`, `待登录确认` until local browser login is confirmed, `远程访问和浏览器登录未验证` for cloud Linux host-only verification, and `写入尚未实测` when no holding has been saved.

## Local holdings change observation

`mino admin audit holdings changes init/scan/status` are local workflow commands and add no
public HTTP/OM contract. Observation uses a strict fresh Agent read, a shared
target lock and OperationStateStore for baselines/cases/receipts. Both listener
entrypoints can run its opt-in worker; HTTP API startup does not enable it.
Manual scans do not settle background generations or update background health.
See the [operation contract](holdings-event-listener-runbook.md#non-futu-holdings-change-monitor).

## Capital bridge facts

The read-only capital facts endpoint exposes deterministic MTD/YTD inputs for
same-host consumers such as options-monitor:

```bash
curl 'http://127.0.0.1:8765/api/v1/analysis/capital-facts?account=demo&period=mtd&as_of_month=2026-06'
curl 'http://127.0.0.1:8765/api/v1/analysis/capital-facts?account=demo&period=ytd&as_of_month=2026-06'
```

`as_of_month` is required. MTD uses the last NAV in the previous calendar month
as its strict opening anchor; YTD uses the last NAV in the previous calendar
year. External cash flow is summed only through the actual ending NAV date.
Missing strict anchors are returned as `status=unavailable`, not silently
replaced by the first NAV inside the requested period.
Each capital-facts request reads canonical NAV history afresh for that account,
so a long-lived service observes writes from another process. Source read errors
are surfaced rather than serving the previously cached NAV as current evidence.
This adds source I/O; it does not change the calendar anchors or amount formulas.

Full-report `top_holdings` retains missing market values as `null`, including
merged rows with any unpriced component. Their weights are also `null`; weights
require a positive total. A known zero amount remains zero. The existing flexible
row schema is unchanged; consumers must preserve nullable valuation evidence
rather than display it as a known zero.

The primary listener (`127.0.0.1:8765`) is unauthenticated and loopback-only.
`scripts/serve.py` enforces `proxy_headers=False` and `forwarded_allow_ips=[]`,
so `X-Forwarded-For`, `X-Real-IP`, `Forwarded`, and `FORWARDED_ALLOW_IPS` can
never spoof client IPs. Every non-Lynx route (`/api/v1/*` including
`/api/v1/agent/*`, `/health`, `/quality/status`, `/nav/record`,
`/daily-nav-job`, `/report/*`, and `/internal/*`) unconditionally rejects
non-loopback sockets or non-loopback TCP peers with `403 LOOPBACK_ONLY_ROUTE`,
regardless of legacy `--allow-remote` / `PORTFOLIO_SERVICE_ALLOW_REMOTE`.

To expose `/api/lynx/v1/*` over a private encrypted network (such as Tailscale
WireGuard), enable `service.lynx_api.enabled: true` and set a private/Tailscale
`service.lynx_api.bind_host` (and optional `service.lynx_api.bind_port`, default
`8766`). `scripts/serve.py` binds both the loopback socket and the private Lynx
socket inside the same Uvicorn process (`uvicorn.Server.serve(sockets=[...])`)
so there is only one `lifespan` and one `FutuRefreshWorker`.


For a long-running Linux loopback service, render and explicitly enable the
systemd unit via the dedicated Linux deployment entrypoint:

```bash
cd /opt/mino/current
sudo ./.venv/bin/python scripts/install_linux.py --apply --enable-api-service
systemctl status mino-api.service
```

The generated unit runs `scripts/serve.py --host 127.0.0.1 --port 8765`, restarts
on failure, and is independent from the NAV/Futu timers. It never adds
`--allow-remote`; this is the supported boundary for a same-host
options-monitor Copilot reader. When enabling the optional Lynx API on Linux,
pass `--enable-lynx-api` to `scripts/install_linux.py` (or configure
`service.lynx_api.enabled: true` in `config.yaml`) so the unit loads encrypted
credential `mino-lynx-api-token` (plus optional rotation/read credentials).

Config keys:

- `service.host` / `MINO_SERVICE_HOST`
- `service.port` / `MINO_SERVICE_PORT`
- `service.url` / `MINO_SERVICE_URL`
- `service.backup_quiesce.enabled` / `MINO_BACKUP_ONLINE_QUIESCE_ENABLED`
- `service.lynx_api.enabled` / `MINO_LYNX_API_ENABLED`
- `service.lynx_api.bind_host` / `MINO_LYNX_API_BIND_HOST`
- `service.lynx_api.bind_port` / `MINO_LYNX_API_BIND_PORT`
- `service.lynx_api.allowed_cidrs` / `MINO_LYNX_API_ALLOWED_CIDRS` (default: `127.0.0.1/32`, `::1/128`, `100.64.0.0/10`)

## Lynx API (`/api/lynx/v1/*`)

The Lynx contract is versioned separately from OM V1:

- OpenAPI artifact: `contracts/lynx-api/v1.openapi.json` (verified by
  `python -m scripts.export_lynx_openapi --check`).
- OM V1 contract (`contracts/om-api/v1.openapi.json`, verified by
  `python -m scripts.export_om_openapi --check`) covers the 11 active
  `/api/v1/*` routes with zero Lynx-specific fields.
- Response headers: `X-PM-Lynx-API-Version: portfolio.lynx.v1` and
  `Cache-Control: no-store`.
- Authentication: CIDR allowlist check (`403 REMOTE_CIDR_DENIED`) followed by
  constant-time (`hmac.compare_digest`) Bearer token validation via systemd
  encrypted credentials (`mino-lynx-api-token`, optional
  `mino-lynx-api-secondary-token`, `mino-lynx-api-read-token`,
  `mino-lynx-api-read-secondary-token`) or macOS Keychain.

Route categories and side-effect boundaries:

1. **Read-only routes (`read` scope, zero writes across all 3 DBs and JSONL)**:
   - `GET /api/lynx/v1/health`
   - `GET /api/lynx/v1/accounts`
   - `GET /api/lynx/v1/accounts/{account_id}/overview`
   - `GET /api/lynx/v1/accounts/{account_id}/nav`
   - `GET /api/lynx/v1/accounts/{account_id}/distribution`
   - `GET /api/lynx/v1/accounts/{account_id}/holdings`
   - `GET /api/lynx/v1/accounts/{account_id}/holdings/batch-snapshot/operations/{client_operation_id}`
     (account-scoped read-only lookup of a committed batch-snapshot receipt;
     archived accounts remain auditable; cross-account or missing IDs always
     return `404 BATCH_SNAPSHOT_OPERATION_NOT_FOUND` with zero cross-account
     disclosure; unmigrated v1/v2 databases fail closed with
     `503 SCHEMA_MIGRATION_REQUIRED`)
   - `GET /api/lynx/v1/groups`
   - `GET /api/lynx/v1/groups/{group_id}/overview`
   - `POST /api/lynx/v1/groups/adhoc/overview` (`read` scope, read-only ad-hoc
     80-digit `Decimal` aggregation; always returns `composite_nav_supported: false`)
   - `GET /api/lynx/v1/cash-flows`
   - `GET /api/lynx/v1/cash-flows/effects`
   - `GET /api/lynx/v1/status/sync-and-gaps`
2. **Standard financial fact writes (`write` scope; default `dry_run=true, confirm=false`; zero writes unless `dry_run=false` and `confirm=true`)**:
   - `POST /api/lynx/v1/accounts/{account_id}/holdings`
   - `PATCH /api/lynx/v1/holdings/{record_id}`
   - `POST /api/lynx/v1/accounts/{account_id}/holdings/batch-snapshot` (accepts
     optional URL-safe `client_operation_id` up to 128 chars; `dry_run=true`
     returns canonical `request_digest` and `already_committed` status with zero
     writes and rejects conflicting parameters with
     `409 BATCH_SNAPSHOT_OPERATION_CONFLICT`; `dry_run=false, confirm=true`
     checks `(account_id, client_operation_id)` idempotency inside
     `BEGIN IMMEDIATE` before `archived`, `futu_sync`, `preview_hash` stale, or
     `applying` checks so retries with matching `request_digest` and
     `preview_hash` replay the stored receipt with `idempotent_replay: true` and
     zero duplicate writes, while mismatched retries fail with
     `409 BATCH_SNAPSHOT_OPERATION_CONFLICT` and unmigrated v1/v2 databases fail
     closed with `503 SCHEMA_MIGRATION_REQUIRED`)
   - `POST /api/lynx/v1/cash-flows` (managed Futu accounts accept canonical
     `"富途"` to enter the posting-voucher flow; non-canonical Futu aliases
     fail with `422 NON_CANONICAL_FUTU_BROKER`)
   - `POST /api/lynx/v1/cash-flows/{record_id}/fx-confirm`
   - `POST /api/lynx/v1/cash-flows/effects/{effect_id}/recover` (SQLite
     receipt-protocol `cash_flow` `applying` recovery only; `dry_run=true` is
     strictly read-only across all three branches)
   - `POST /api/lynx/v1/accounts/{account_id}/futu-sync`
3. **Bounded workflow transitions (`write` scope)**:
   - `POST /api/lynx/v1/cash-flows/{record_id}/discover` (writes workflow scan
     state in `cash_flow_effects.sqlite3` only)
   - `POST /api/lynx/v1/cash-flows/effects/{effect_id}/preview` (checks state
     first; writes preview state and issues `preview_hash` in
     `cash_flow_effects.sqlite3` only)
   - `POST /api/lynx/v1/cash-flows/effects/{effect_id}/confirm` (requires
     `confirm=true` + `preview_hash` + required `futu_posting`/`external_action`)
4. **Non-financial metadata routes (`write` scope; writes `accounts`/`account_groups`/`account_group_members`/`holding_audit_log` only)**:
   - `POST /api/lynx/v1/accounts`, `PATCH /api/lynx/v1/accounts/{account_id}`
     (archiving requires `confirm=true`)
   - `POST /api/lynx/v1/groups`, `PATCH /api/lynx/v1/groups/{group_id}`,
     `DELETE /api/lynx/v1/groups/{group_id}` (requires `confirm=true`; deletes
     group mapping only)

## Online Backup Quiesce Barrier (`/internal/backup-quiesce/*`)

Loopback-only internal coordination endpoints used by
`mino admin storage backup --mode consistent-recovery --quiesce-mode online` when
`service.backup_quiesce.enabled: true`:

- `GET /internal/backup-quiesce/status`
- `POST /internal/backup-quiesce/acquire` (bounded TTL lease; pauses new
  `FutuRefreshWorker` claims and rejects new HTTP writes with
  `503 SERVICE_BACKUP_QUIESCING`)
- `POST /internal/backup-quiesce/release`

While the online quiesce lease is active, `backup_consistent_recovery` acquires
`${MINO_DATA_DIR}/locks/host-quiesce.lock` `LOCK_EX` across all writers before
taking same-point SQLite online backups and evidence copies.

## Read Endpoints

- `GET /health`
- `GET /incidents?since=<cursor>&limit=100&include_resolved=false` (loopback-only, `Cache-Control: no-store`, strictly read-only & redacted incremental background fault feed under `mino.incidents.v1`; zero writes and excluded from OM/Lynx OpenAPI contracts; each incident carries SemVer-validated `app_version`, recursively redacted `error_reason` (`null` when unavailable/fully redacted), lifecycle `state` (`"active"` | `"resolved"`), stable `fingerprint`, and canonical `mino ...` `suggested_readback_cmd`; Linux launcher & systemd units export `MINO_DEFAULT_DATA_DIR` with precedence `MINO_DATA_DIR` > YAML `data.dir` > `MINO_DEFAULT_DATA_DIR` > `~/.mino/data`, so default launcher paths never trigger `feishu`→`sqlite` backend switching; `include_resolved` defaults to `false` so baseline pagination stays strictly active-only without mixing historical resolved items; `resolved` transitions are emitted only for sources that persist recovery history (`futu_refresh_inbox`, `nav_receipt_outbox`, `operation_receipt_outbox` `-recovered` rows when notifications are enabled, `holding_event_inbox`/`cash_flow_event_inbox`, `cash_flow_scan_runs`, `compensation_tasks.jsonl`), while point-in-time snapshot sources (`futu_sync_receipts`, `quality/status.v1.json`, `holding_reconciliation_cases`, `holding_change_monitor`, `cash_flow_effects`, and unnotified `futu_deal_listener`) are active-only; `v1` `(ts, fp)` cursor advances strictly on `(occurred_at, fingerprint) > (cursor_ts, cursor_fp)` — retries/root-cause/version changes re-emit only when `occurred_at` strictly advances, not on same-microsecond in-place mutations — and consumers deduplicate idempotently on `(fingerprint, state, app_version, error_reason)`; `nav_receipt_outbox` records `daily-nav-job` outcomes only when Feishu notifications are enabled)
- `GET /api/v1/accounts?include_default=true`
- `GET /api/v1/accounts/overview?accounts=alice,bob&price_timeout=30`
- `GET /api/v1/holdings?account=alice&include_cash=true&include_price=false`
- `GET /api/v1/cash?account=alice`
- `GET /api/v1/nav?account=alice&days=30`
- `GET /api/v1/distribution?account=alice`
- `GET /api/v1/distribution?accounts=acct-a,acct-b&group_cash=true` merges rows with the same asset code and collapses cash/MMF into one `现金及等价物` row; `group_cash=true` implies asset-level distribution.
- `GET /api/v1/report/full?account=alice&price_timeout=30`
- `GET /report/{daily|monthly|yearly}?account=alice&price_timeout=30`
- `POST /api/v1/analysis/valuation-evidence` is a bounded query body for one multi-account valuation snapshot. It accepts `accounts`, optional `supplemental_codes`, `price_timeout`, and `holdings_scope`; returns holdings plus native/CNY quote and explicit FX provenance as `portfolio.valuation_evidence.v1`.

The valuation-evidence endpoint uses POST only to avoid an unbounded query
string when many supplemental underlyings are requested. It does not write
holdings, NAV, or other portfolio facts, shares successful quotes within the
request, and keeps missing or stale quotes explicit as `partial`. All requested
accounts share one absolute monotonic `price_timeout` deadline across account
discovery, holdings reads, authentication, rate limiting, pagination, quotes and
FX, with one deduplicated quote/FX snapshot. Deadline-bound Feishu reads disable
transport retries; 429 backoffs run only when they fit in the remaining budget.
Connect/read timeouts share that budget, including token refresh and lock waits.
This is cooperative timeout control, not a hard cancellation guarantee for DNS
or a continuously trickling response body.

When the deadline is reached, PM stops starting further remote work and
returns completed holdings and quotes with `success=true`, `status=partial`, and
per-account status/warnings identifying the failed stage. Late or incomplete
holdings pages are discarded and never replace complete caches. A network
timeout before the deadline is a source failure, not proof that the total
deadline elapsed. In `all` scope, failed account discovery returns
`PM_SERVICE_UNAVAILABLE`; incomplete discovery cannot prove an account unknown.
Only complete discovery can reject missing accounts as `INPUT_ERROR`.
Calls without a deadline retain their existing retry behavior.
The default `all` scope keeps normal pricing
cache refresh behavior. `non_futu` includes only non-Futu Holdings, rejects
supplemental codes, reads account-scoped Feishu rows, and does not write or
clean local quote, FX, or holdings-index caches:

```bash
curl -X POST http://127.0.0.1:8765/api/v1/analysis/valuation-evidence \
  -H 'Content-Type: application/json' \
  -d '{"accounts":["acct-a","acct-b"],"holdings_scope":"non_futu","price_timeout":30}'
```

## Write Endpoints

- `POST /api/v1/futu/holdings/sync`
- `POST /nav/record`
- `POST /report/daily-bundle`
- `POST /daily-nav-job`

Writes are dry-run by default. A real write requires `dry_run=false` and
`confirm=true`. If a write POST loses its response, the result is reported as unknown and the
CLI does not automatically replay it through the direct backend. Inspect state before retrying;
use `--no-service` only when intentionally bypassing the service.

The HTTP lifespan runs one serial `FutuRefreshWorker` under a process lock bound
to the operation DB directory to drain durable Futu refresh tasks admitted by
`FutuDealListener` and `mino sync run` (`manual_cli`). Pending and interrupted
running requests recover automatically on restart, run fresh full syncs through
`refresh_futu_holdings`, retry failures with bounded 1/5/15/60-minute backoff,
and stop cleanly on shutdown without releasing ownership mid-sync. The retired
OM HTTP refresh-request endpoints (`refresh-requests` and
`durable-refresh-requests`) have been removed.

## Futu Holdings Sync

Request:

```json
{
  "account": "demo",
  "dry_run": true,
  "confirm": false,
  "allow_empty_stock_snapshot": false
}
```

This independently observes authoritative per-currency CASH, synchronizes MMF,
and synchronizes Futu LONG STOCK/ETF quantity and `average_cost`. CASH is never
written or value-reconciled here: `cn_cash/us_cash/hk_cash` remain source
evidence, while PM stores one CNY-denominated aggregate `CNY-CASH` holding.
Futu observations do not create per-currency holdings or CASH Effects. The
adapter never uses Futu's deprecated aggregate `cash`, `diluted_cost`, or
deprecated `cost_price`. Real MMF/stock writes require
`dry_run=false` and `confirm=true`. An empty eligible stock snapshot is blocked
while existing Futu stocks are non-zero; the override also requires
`confirm=true`.

Manual real writes send a Feishu receipt through the
configured Feishu app (`receipt.bot="mino"`) and add a `receipt` object to the response. Dry-runs
return `receipt.status=skipped`. Delivery failure is reported as
`receipt.status=failed` without changing the holdings sync `success` value.
The canonical receipt identity is `feishu.agent.app_id` plus
`feishu.agent.open_id`; Linux services receive its App Secret only from the
`mino-feishu-agent-app-secret` systemd credential. The same Agent identity owns
all Base reads/writes. `feishu.listener.*` is reserved for holdings/cash-flow
subscription and long-connection ingress and never supplies receipt or Base
worker authority. Old `feishu.bitable.*`, `feishu.conversation.*`,
`feishu.receipt.*`, and `OM_FEISHU_BOT_*` inputs are migration evidence only;
the installer reports key names and imports no values.

Every full holdings sync is serialized per account from the Futu snapshot read
through sync-evidence persistence. Receipt delivery happens after that lock is
released.

Run this endpoint or `mino admin audit futu sync` before `daily-nav-job`. Keeping the commands independent ensures holdings still refresh when NAV recording skips an existing date. Production ordering is owned by `scripts/mino_scheduled_job.sh`, not by `DailyNavJobService`.

## NAV Record

Request:

```json
{
  "account": "alice",
  "nav_date": "2026-05-22",
  "price_timeout": 30,
  "dry_run": true,
  "confirm": false,
  "overwrite_existing": false,
  "use_bulk_persist": false,
  "run_id": "optional-operator-run-id"
}
```

Use this for a single account NAV write. `overwrite_existing` defaults to `false` across HTTP, client, application, skill compatibility, portfolio, storage, and CLI layers; set it to `true` only for a deliberate correction. For scheduled production work prefer `daily-nav-job`. A real multi-account job first persists one Feishu receipt in the local outbox, attempts immediate delivery, and reports whether it was sent, queued for retry, or unknown. Dry-run returns `receipt.status=skipped`. Unknown delivery is held for inspection and is excluded from automatic dispatch.

## Daily NAV Job

Request:

```json
{
  "accounts": ["alice", "bob"],
  "nav_date": "auto",
  "run_date": "2026-05-25",
  "price_timeout": 30,
  "dry_run": true,
  "confirm": false,
  "overwrite_existing": false,
  "sync_futu_cash_mmf": false,
  "sync_futu_dry_run": null,
  "force_non_business_day": false,
  "run_id": "optional-operator-run-id"
}
```

Behavior:

1. Resolve `nav_date`. `auto` means the most recent CN/HK/US trading day before
   `run_date`.
2. Query Futu OpenD's CN, HK, and US trading calendars. Any open market makes
   the NAV date eligible; skip only when all three are closed, unless
   `force_non_business_day=true`. An unavailable calendar blocks the job.
3. Resolve accounts from the request or current holdings.
4. Block duplicate `nav_history` account/date records.
5. For one existing row, return `recovery_required` when snapshot recovery is unresolved; return `skipped_existing_nav` only for a supported, explicit finality contract matching the NAV date; otherwise block with `existing_nav_not_final`.
6. Block pending generated-field reconciliation in manual `cash_flow` rows.
7. Run a fresh Cash Flow effect scan and block unresolved holding effects plus
   any historical broker reconciliation effects for every affected account;
   Futu sync no longer creates new broker reconciliation effects.
8. Build one priced snapshot per account and write NAV. When the legacy
   `sync_futu_cash_mmf=true` flag is used in `daily-nav-job` (where
   `sync_futu_dry_run` defaults to `null` and `holdings_preflight` is active):
   dry-run runs `sync_cash_and_mmf(dry_run=True)` (cash, MMF, and pending_asset
   preview only); formal write (`dry_run=false, confirm=true`) rejects explicit
   `sync_futu_dry_run=true`, and when writing (`sync_futu_dry_run` omitted or
   `false`) runs **full** `sync_portfolio` (securities, cash, MMF, and
   pending_asset) for accounts configured in `futu.profiles`, or attempts
   `sync_cash_and_mmf(dry_run=False)` otherwise (failing closed on real OpenD
   without a profile). For standalone Futu sync, use
   `mino admin audit futu sync --account <id> --scope all|cash-mmf` (async `mino sync submit` /
   `mino sync run` supports `--scope all` only).
9. Explicit overwrite (`overwrite_existing=true`) is restricted to one explicit
   account and one explicit `nav_date`; writes require `expected_plan_sha256`
   from the overwrite preview plus a non-empty `reason` when revising an
   existing historical row. Local `POST /nav/record`, `POST /report/daily-bundle`,
   and `POST /daily-nav-job` accept optional `reason`, `expected_plan_sha256`
   (and `allow_named_nav_disabled` on `/daily-nav-job`) without changing route paths.

Top-level response includes:

- `success`
- `status`
- `date`
- `run_id`
- `calendar`
- `accounts`
- `items`
- `summary`
- `receipt` (consolidated Feishu receipt for real jobs; delivery failure does not change top-level `success`)

## Daily Report Bundle

Request:

```json
{
  "account": "alice",
  "nav_date": "2026-05-22",
  "price_timeout": 30,
  "dry_run": true,
  "confirm": false,
  "overwrite_existing": true,
  "sync_futu_cash_mmf": false,
  "sync_futu_dry_run": null,
  "use_bulk_persist": false,
  "run_id": "optional-operator-run-id"
}
```

The bundle is one service call instead of a client-side chain of
`/nav/record`, `/report/daily`, and `/api/v1/nav`. It must reuse one priced snapshot
for NAV recording, report payload, and recent NAV output.
The HTTP bundle omits the internal `snapshot.normalized_valuation` object,
which carries an in-process write capability. The direct Python service retains
that object; the HTTP response keeps the serializable valuation, holdings, NAV
and report fields consumed by the CLI and HTML publisher.

Internal boundaries:

- `FutuBalanceSyncService`: Futu per-currency CASH observation plus MMF and
  stock/ETF quantity + average-cost sync; CASH is not compared with the PM
  aggregate holding.
- `CashFlowEffectService`: discovery, preview hashing, explicit multi-target
  CASH confirmation, direct-edit detection, compensation, and NAV gate.
- `AccountNavRecorderService`: priced snapshot and NAV write. When the legacy
  `sync_futu_cash_mmf=true` flag is enabled, the actual Futu call depends on
  the resolved `sync_futu_dry_run` flag and caller path:
  - In `daily-nav-job` (`holdings_preflight` enabled, `sync_futu_dry_run`
    defaults to `null`), dry-run previews via `sync_cash_and_mmf(dry_run=True)`;
    formal write (`dry_run=false, confirm=true`) rejects `sync_futu_dry_run=true`
    and otherwise runs full `sync_portfolio` for accounts in `futu.profiles`
    (or attempts `sync_cash_and_mmf(dry_run=False)` when unprofiled, which
    still fails closed on real OpenD without a configured profile).
  - In raw `daily_report_bundle` (no `holdings_preflight`; omitted
    `sync_futu_dry_run` defaults to `null`), `dry_run=false, confirm=true`
    with `sync_futu_dry_run=true` previews via `sync_cash_and_mmf(dry_run=True)`,
    while `sync_futu_dry_run=false` or `null` runs full `sync_portfolio` for
    accounts in `futu.profiles` (or attempts `sync_cash_and_mmf(dry_run=False)`
    when unprofiled).
  - In `scripts/publish_daily_report.py`, when neither `--sync-futu-dry-run`
    nor `--sync-futu-write` is passed, `sync_futu_dry_run` reads
    `report.sync_futu_dry_run` / `MINO_SYNC_FUTU_DRY_RUN` (defaulting to
    `true`); explicit `--sync-futu-dry-run` forces preview via
    `sync_cash_and_mmf(dry_run=True)`, whereas `--write-nav --confirm` with
    `sync_futu_dry_run` resolved to `false` (via `--sync-futu-write` or
    config/env) runs full `sync_portfolio` for accounts in `futu.profiles`
    (or attempts `sync_cash_and_mmf(dry_run=False)` when unprofiled).
- `DailyReportPayloadService`: report/distribution/recent-NAV payload from the
  existing snapshot and NAV fact.
- `DailyAccountNavService`: response-shape orchestrator for the two services.

`daily_report_bundle` is also dry-run by default and requires `dry_run=false`
plus `confirm=true` for real NAV writes. Its overwrite default is `false`. The HTML
publisher remains artifact-writing by default while sending `dry_run=true`,
`confirm=false`; only `--write-nav --confirm` enables NAV persistence.

## Service Facade Map

- `PortfolioService.list_accounts()` -> `AccountService.list_accounts()`
- `PortfolioService.multi_account_overview()` -> `AccountService.multi_account_overview()`
- `PortfolioService.record_nav()` -> `AccountNavRecorderService.record()`
- `PortfolioService.init_nav_history()` -> `NavInitializationService.init_nav_history()`
- `PortfolioService.get_nav()` -> direct `nav_history` read + shared NAV payload formatting
- `PortfolioService.get_holdings()` -> `PortfolioReadService.get_holdings()`
- `PortfolioService.get_cash()` -> `CashService.get_cash()`
- `PortfolioService.get_distribution()` -> `PortfolioReadService.get_distribution()`
- `PortfolioService.full_report()` -> `ReportQueryService.full_report()`
- `PortfolioService.generate_report()` -> `ReportGenerationService.generate_report()`
- `PortfolioService.daily_report_bundle()` -> `DailyAccountNavService.run()`
- `PortfolioService.daily_nav_job()` -> `DailyNavJobService.run()`
- `PortfolioService.list_incidents()` -> `IncidentService.list_incidents()`

The read-only daily report and the daily NAV bundle use the same daily report
projection. Each supplies its own NAV and valuation facts. The bundle keeps its
existing return breakdown and run ID.

The Python compatibility method `repair_nav_history_metrics` previews audit
candidates. Historical corrections must use `scripts/nav_history_repair.py`,
which verifies the repair plan, checks the current record and reads back each
update. The compatibility method rejects `dry_run=False` and points callers to
the maintenance CLI.

Daily NAV receipt dispatch keeps expired sends with uncertain delivery in
`unknown` for manual reconciliation. A claim that expired before sending can
be retried. Python compatibility callers of `daily_nav_job` continue to run the
same task without dispatching a receipt.

## NAV Mutation Serialization

All public `nav_history` mutation methods use one same-host repository lock: single
and bulk full-row writes, derived/details patches, and delete. For a single write,
the remote existence check and create/update decision remain inside the same lock.
This prevents same-host TOCTOU duplicate creates; cross-host uniqueness still
requires an infrastructure-level constraint.

## Client Rules

- `scripts/mino.py` should prefer the local service and fall back to
  `PortfolioService` directly.
- `scripts/publish_daily_report.py` should prefer
  `PortfolioServiceClient.daily_report_bundle()` and fall back to the
  application service only for local recovery.
- New product behavior should enter `PortfolioService` and then be exposed by
  HTTP/CLI. Do not add service behavior to `skill_api.py`.

### Daily NAV business scope

`nav.accounts` must be explicitly configured as a non-empty account list (legacy
implicit defaults are no longer assumed) and applies to CLI, HTTP `/daily-nav-job`,
direct service jobs and valuation replay. `futu.profiles` is configured separately
for broker-synced accounts; manual-only accounts may configure `nav.accounts` with
`futu.profiles: {}`. An explicit out-of-scope selection returns
`NAV_ACCOUNT_SCOPE_REJECTED` at the receipt-facing service boundary (the internal
job raises `ValueError`) before synchronization, writes or notifications. The
`include_disabled_accounts` flag only affects registered disabled accounts within
this business scope. Ordinary account/history read APIs remain unfiltered.

## Mino read-only workspace

Mino runs separately through `scripts/serve_web.py` and uses its existing session,
network admission and CSP boundaries. It exposes no business write or refresh
operation. Investment accounts must be explicitly configured in
`web.visible_accounts`; the default remains empty. Non-visible accounts return
`404 ACCOUNT_NOT_FOUND` without disclosing whether they exist.

The authenticated read endpoints are `/api/accounts` and
`/api/accounts/{account}/{overview,nav-history,snapshots,holdings,cash-flows,quality}`.
`nav-history` accepts `range=1m|3m|ytd|1y|all|custom` and
`include_full_table=true|false`; its table always covers all recorded history.
`custom` requires single ISO `start_date` and `end_date` (inclusive, start ≤ end);
other ranges reject these dates. Invalid or repeated parameters return 400.
Custom ranges use the latest valid NAV before the start as the return baseline
(or the first selected valid NAV when none exists), keep Decimal precision and
never fall back on an empty selection. The response includes both requested dates;
empty custom selections have no anchor. The overview applies a draft only after a
successful response, displays its dates, and retains the last valid chart on errors.
Date inputs use the native 0001–9999 calendar bounds. Pending history responses
preserve a newer date draft and its validation message; initialization also leaves
existing drafts open. Reopening or editing clears
obsolete validation messages. If an early user request fails before any history has
loaded, the overview loads default `ytd` once while preserving the draft.
Metric changes keep the interval; account changes and page reload reset to `ytd`.
`holdings` accepts an optional ISO `as_of` date. `cash-flows` accepts an optional
four-digit `year` and `flow_type=DEPOSIT|WITHDRAW|PENDING`; available years are
computed before filtering, and totals describe the filtered results.

All business SQLite connections use URI `mode=ro`, `query_only`, a five-second
busy timeout and close after each request. Main database failures produce a
redacted `503 PORTFOLIO_DB_UNAVAILABLE`. Amounts and rates are decimal strings,
computed with 80-digit precision; unavailable values remain JSON null with
structured reasons. Composite NAV is unsupported. Historical metadata missing
from current holdings is explicitly marked as inferred; it is not reconstructed.

The account list, overview and holdings include the recorded online/manual
sync timestamps in UTC and Beijing time. `sync_status.futu_refresh` optionally
reads `MINO_OPERATION_STATE_DB_PATH` (default
`${MINO_DATA_DIR}/mino_operation_state.sqlite3`). Pending/running entries produce
`syncing` (including the first running attempt), unresolved failures/retries
produce `error`, and completed failures are ignored. A pending attempt after a
previous claim is a retry; a running attempt is a retry only after the first
attempt, unless a recorded error or failed result explicitly proves failure. Error summaries use fixed customer-facing text, never source error
strings. Missing/unreadable queue databases yield `unavailable` without blocking
portfolio reads. Missing/invalid attempt counters cannot break business reads.
Known legacy valuation/source timestamps and refresh-queue timestamps without
an offset are interpreted as Beijing time; `*_utc` columns require an offset.
Invalid valuation references fall through to the next valid timestamp. This
status cannot trigger synchronization.

Quality reads share the pure `src/domain/quality_artifact.py` reader with the PM
producer. Legacy exact-cost proofs degrade in memory only; per-account quality
counts, incidents and runtime state are filtered and recomputed. Missing or
invalid quality artifacts do not block the workspace.

The workspace provides overview, historical holdings and cash flows. History
opens in a right drawer; mobile holdings retain a horizontally scrollable table.
Working-day gaps remain explicitly unverified because the database contains no
holiday-calendar proof. During a SQLite cutover window the Web process must be
stopped along with all other live database readers.

### Mino Web cash-flow writes

Mino keeps every business GET on short-lived SQLite `mode=ro` connections, even while
8765 is unavailable or backup quiesce is active. `web.api_base_url` (environment:
`MINO_WEB_API_BASE_URL`, default `http://127.0.0.1:8765`) must specify a numeric
loopback HTTP address with an explicit port different from the Web port. The
stdlib transport ignores environment proxies, never follows redirects and uses
3-second connect / 15-second socket timeouts.

Authenticated `POST /api/accounts/{account}/cash-flows`, `PATCH` / `DELETE` on
`/{record_id}`, and `POST /effects/{effect_id}/preview` / `confirm` forward only to
loopback `/internal/web/v2/accounts/{account_id}/cash-flows` routes with a required
ASCII `X-Mino-Ledger-Fingerprint` header binding primary `database_id` and all three
canonical SQLite DB paths (no fallback to legacy `/internal/web/v1`). These internal
routes are excluded from OpenAPI and retain loopback admission and backup-quiesce
protection. Web applies peer, Host, session, Origin/JSON/64-KiB/CSRF and account
visibility checks before forwarding; account mismatches are 404. Decimal values
must be strings. Create requires `client_request_id`; edit/delete require the
last read `expected_updated_at_utc`; delete and effect confirmation require
literal `confirm: true`. Actor is `mino_web:<sanitized username>`.

Edits and deletions use host-quiesce → account → cash-flow-record locks and one
main-DB transaction for the ledger, audit and write sequence. Foreign edits
append FX evidence for the new fingerprint. After unlocking, scanning creates
a new effect; it does not recalculate NAV or silently change cash holdings.
`202 pending_scan` means the ledger was saved but discovery needs the next scan.
The cash-flow GET includes `known_brokers`, row versions/modification flags and
account-wide `pending_effects`, including physically deleted records. The UI
retains these deletion checks after refresh, previews cash impact and requires
explicit confirmation (manual `apply_delta` / `already_reflected`, historical
record-only, or Futu posting evidence). Scheduled and inflight effects cannot be
confirmed. Cash preview failures keep the form open. Manual holdings are outside
this phase.


Cash-effect preview/confirmation rejects archived accounts, including legacy callers;
cross-account IDs still return 404 before account-state checks. The read-only ledger
projects `requires_external_action`, `requires_futu_posting` and `operation_legs`
from the same pure history/operation rules as the writer. Mixed Futu/manual
corrections require both inputs; the dialog displays both legs and refreshes the
overview/holdings snapshot-update notices after confirmation. Business failures
use controlled codes for stale previews, negative cash and missing preceding final
NAV rather than backend-unavailable errors. Imported cash-flow edits preserve a
nonempty source (missing sources become `manual`) consistently in storage and FX
fingerprints. Unchanged FX evidence is reused; changed evidence is re-signed with
full operator context. Successfully deleting a never-discovered row requires no
delete effect. Linux installation validates `MINO_WEB_API_BASE_URL` from its target
environment file; a YAML null value uses the default, while an explicitly empty
environment override fails closed.

### Mino 手工持仓维护

`GET /api/accounts/{account}/manual-holdings` 直接只读 SQLite 返回实时主表（不含估值字段），
不依赖写入服务，仅接受可选 `include_zero=false|true`，默认隐藏数量为零的持仓。
持仓页实时视图合并实时主表与最新封存快照：仅人民币计价的现金与货币基金
（`normalized_category` 为 `cash` / `mmf` 且 `currency=CNY`、`quantity!=0`）
在快照后新增或余额变动时，直接按实时余额展示人民币市值（单价 `1.00 CNY`、不标「待估值」），
占比在未定稿前显示 `—` 并悬停说明按 T+1 定稿总资产计算，未变动项保持快照权重；
`CASH+MMF` 合并行按有效成员汇总，缺权重不误算；变动外币现金/货基、股票、基金、期权、
在途资产、清零行及指定 `as_of` 历史快照视图保持原有 T+1 语义。
返回账户状态、手工/同步时间、非富途券商联想，以及每行的版本、来源与只读原因。
富途数据源、全部富途券商别名、富途在途资产及归档账户均不可手工维护。

同路径 `POST` 新增、`PATCH /{record_id}` 编辑、`DELETE /{record_id}` 删除，
沿用会话、Origin、CSRF、JSON 与体积门禁、账户白名单及三库 `X-Mino-Ledger-Fingerprint` 校验，转发至隐藏的
`/internal/web/v2/accounts/{account}/holdings` 单写者路由（不回退旧 `v1`），不改变公开 OpenAPI。
数值仅接受有限十进制字符串；编辑禁止更换代码，编辑和删除必须提交正整数
`expected_row_version`，删除另需 `confirm: true`。跨账户记录统一视为不存在。
正常清仓可编辑数量为 `"0"`；误录可物理删除，事务内留完整 `manual_delete`
审计并更新账户手工时间及写序号，不改历史持仓快照或历史净值。
维护成功会刷新实时持仓、总览和快照后的变动提示；写服务不可用时读取仍正常，
表单保留输入并显示中文错误。非富途现金修改后，下一次扫描需确认新的现金基线。

持仓维护的券商可编辑性直接复用共享券商策略；未知或占位券商显示「券商待核实 · 只读」。
删除既有误录行不校验其与其他券商名称的拼写冲突，仍执行富途、账户与现金处理中保护。
股票、基金、货基、债券、其他及加密资产数量不得为负；现金保留现有负余额规则，
期权保留负整数卖方持仓。资产区域下拉限定为中国资产、美国资产、港股资产、现金、另类资产，
或未设置；历史旧区域值编辑其他字段时保留，可主动选择有效值替换。

V8 Web writes also expose `POST /api/accounts/{account}/cash-flows/{record_id}/delete-preview`
and `POST /api/accounts/{account}/cash-flows/reconcile-fx`, forwarded to the matching
internal routes. The shared delete confirmation dialog ignores stale `close` events
when already reopened and isolates obsolete preview responses across rapid reopen or
record switches. The six-field cash-flow form resolves historical FX automatically;
a missing quote keeps the original currency and null rate/CNY amount, blocks only
the affected account's official NAV, and preserves quote date/source evidence when
backfilled. SQLite `mino admin audit cash-flow effects scan` retries pending FX
for the selected account before its single effects scan.

Web read-only views retain degraded availability when a legacy operation database
has not been migrated; migrate first with `mino admin migrate-legacy --apply --confirm`.
CLI/API writes fail closed rather than silently creating a separate operation database.

## 本机富途成交监听

既有独占刷新 worker 可显式启用观察或 active 模式，默认 off 保留旧部署。
配置、单源交接、持久恢复、静默和通知语义见[成交监听](futu-deal-listener.md)。
只读状态挂在 Mino Web sync_status，不改变 OM、Lynx 或质量契约。

## 净值覆盖核对、历史补算与调度接口（Loopback-Only）

以下本地回环接口与 CLI 入口均排除在 OM V1 和 Lynx V1 公开 OpenAPI 契约之外
（`include_in_schema=False`），不改变任何公开契约：

- `GET /api/v1/nav/coverage`：只读核对单账户或多账户历史净值覆盖状态（含最近成功日、缺日明细、原因、建议、受影响后续日期、显式覆盖生效起点 `coverage_start_date` 与生效前历史统计 `pre_coverage_history_count`、自动补算授权与调度状态），无飞书依赖，不触发写入。
- `GET /api/v1/nav/recovery-policy`：只读查看单账户自动补算授权与显式 `coverage_start_date`（空目录/旧库零写入）。
- `POST /api/v1/nav/coverage-start`：预览或设置/清除单账户 `coverage_start_date`（默认 `dry_run=true`，正式写入须 `dry_run=false, confirm=true`，严格校验 `YYYY-MM-DD` 且不晚于北京时间当日，写入时原子失效 `nav_coverage_snapshots` 缓存）。
- `GET /api/v1/schedule/status`：只读探查当前宿主调度状态（7 态：`enabled_healthy`、`legacy_disabled_present`、`user_disabled`、`unconfigured`、`registered_broken`、`legacy_conflict`、`unknown`）、时区、下次预计执行时间与离线限制说明。在 Linux 系统级受管部署中，若 `/etc/mino/mino.env` 为 `root:root 0600` 导致 `PermissionError`，`SystemdSystemReadOnlyBackend` 不提权、不放宽权限、不读取受保护内容，仅经只读 `systemctl cat mino-nav-daily.service` / `systemctl cat mino-api.service` / `systemctl show mino-api.service` 核验两单元含 drop-in 的静态归一化 `EnvironmentFile` 列表、已知安装器 `ExecStart`/环境继承形式、应用目录（支持 `current` 软链并拒断链）、内联配置无矛盾，并在三项期望路径齐全前提下证明当前调用进程确为该活跃受管 API 实例且与期望配置/数据同源后才判定 `enabled_healthy`；明确 NAV 或内联冲突优先 `registered_broken`，其余无法证明同源情形均报 `unknown`。
- `POST /api/v1/nav/holdings-evidence`：提交历史持仓证据（`dated_full_snapshot` 或 `window_change_declaration`）；默认 `dry_run=true`，正式写入须 `dry_run=false, confirm=true`。
- `POST /api/v1/nav/recover`：按序执行历史缺日补算；默认 `dry_run=true`，正式写入须 `dry_run=false, confirm=true`。
- 对应 CLI：`mino admin job nav-coverage`、`mino admin job nav-holdings-evidence submit|list|inspect`、`mino admin job nav-recover`、`mino admin nav-recovery status|enable|disable|set-coverage-start`、`mino admin schedule status|enable|disable`。
- Mino Web 只读查询在 `GET /api/accounts/{account}/overview` 暴露轻摘要 `nav_coverage_summary`（健康时 `show_alert=false`，界面零占位），在 `GET /api/accounts/{account}/nav-history` 暴露完整 `nav_coverage`（点击总览轻提示直达历史净值抽屉缺口摘要）；读取全程使用离线静态官方交易日历与实时策略/调度覆盖，零写库、零飞书、零 OpenD。
