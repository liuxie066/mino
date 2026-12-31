# Runbook

This runbook is for local or Linux-instance operations. Production writes should
go through `./mino` or the local service, not ad hoc Python calls.

## NAV receipt layout

Successful accounts show NAV/assets, returns, and allocation on separate lines.
Allocation lists stocks, funds, signed net option value, and cash including pending
assets. Only the receipt groups pending assets with cash: this is not available
cash and does not change NAV, stored holdings, or valuation/API fields. Ratios use
unrounded values; independently rounded percentages can differ slightly from 100%. Missing option/pending fields in older reports mean no such
asset; explicit unknown values remain unavailable. A nonpositive/missing denominator
leaves derived ratios unavailable. Normal price summaries appear under Prices;
price problems and other warnings remain under Warnings. Failure actions and
holdings audit digests are retained.

## Preflight

```bash
./mino admin config inspect --json
./mino admin config doctor --json
./mino admin job nav-duplicates --json
python scripts/migrate_schema.py check-live
```

If full Futu holdings sync is enabled:

```bash
./mino admin config doctor --require-futu --json
./mino admin audit futu sync --account demo --json
```

`mino admin audit futu sync` is dry-run by default and supports `--scope all`
(default: securities, `CNY-CASH`, `CNY-MMF`, and `CNY-FUTU-PENDING`) or
`--scope cash-mmf` (`CNY-CASH`, `CNY-MMF`, and `CNY-FUTU-PENDING` only; never
syncs securities in preview or write, and runs directly locally rather than via
HTTP `/api/v1/futu/holdings/sync`). It projects Futu `cn_cash/us_cash/hk_cash`
into the account's `CNY-CASH` holding with evidenced FX and synchronizes the
separate MMF holding, plus stock/ETF and long/short option positions under
`--scope all`. Run `--scope all --write --confirm` independently before
`daily-job` so the account is reconciled even when NAV skips an existing date.
Only `--scope all` produces the full `holdings_digest` capture required by
formal NAV (`nav-close` / `daily-job` / `morning-resume`); a `--scope cash-mmf --write --confirm`
write replaces `futu_sync_receipts/<account>/latest.json` without
`holdings_digest` (`position_snapshot_included=false`), so formal NAV requires
a subsequent `--scope all --write --confirm` run. Asynchronous `mino sync submit` / `mino sync run`
supports `--scope all` only and explicitly rejects `--scope cash-mmf`.

A real write sends a success/failure receipt from the configured Feishu
app (`receipt.bot="mino"`). Dry-runs do not send. Check `receipt.status` in JSON output;
notification failure does not replace the holdings sync result. Required
configuration: `feishu.agent.app_id`, `feishu.agent.open_id`, and the
`mino-feishu-agent-app-secret` systemd credential. This same Agent identity owns
all Base reads/writes. The Listener identity is limited to holdings/cash-flow
event ingress and is never used for receipts. Legacy `feishu.bitable.*`,
`feishu.conversation.*`, `feishu.receipt.*`, and `OM_FEISHU_BOT_*` names are
migration evidence only; production secure mode rejects plaintext Secret
fallback.
Run `systemctl start mino-feishu-preflight.service` before enabling jobs. This
`Type=oneshot` preflight runs two JSON checks on `storage.backend: feishu`
(`admin config doctor --require-secure-feishu --json` and `admin audit events status --json`)
and one JSON check on `storage.backend: sqlite` (`admin config doctor [--require-secure-feishu] --json`).
Controlled Linux upgrades via `mino admin service upgrade` validate the matching
backend worker set (`mino-api.service` only on SQLite with `mino-holdings-event-listener.service`
disabled/inactive and never started; both services on Feishu; optional `mino-web.service`
managed only when already active), enforce the strict per-backend preflight JSON
count (1 for SQLite, 2 for Feishu), keep `0600` `mino.env` untouched, and keep
`O_RDONLY|O_NOFOLLOW` non-blocking locks with rollback on failure. See
`docs/deploy-linux.md`.

Failed Futu sync receipts preserve completed cash writeback and mark subsequent
stages that never started as `not_run` (未执行). An unknown cash mode or missing
writeback result is shown as unconfirmed. A completed MMF stage remains confirmed
if the later pending-asset stage fails. Pending-asset checks distinguish unavailable
readback, invalid holding structure and amount mismatch.

Feishu business errors include the HTTP status, `code`, `msg` and available
`log_id` in the error text, including HTTP 400 responses. Record these alongside
the sync run ID when investigating a failed request. GET HTTP 400/code `1254607`
is retried as described below; other HTTP 400 errors are not automatically
retried. The partial-write warning remains conservative because a read can fail
before or after a write; use the receipt's account-specific dry-run command to
inspect current state before another confirmed write.

### Feishu tenant-token transport retries

Token acquisition retries Requests timeout/connection failures at most twice
(three attempts total), waiting 0.5 then 1 second. SSL certificate and proxy
errors, HTTP errors, invalid JSON and credential/business rejections fail without
retry. Exhaustion still fails the operation; it does not mark a cash-flow scan
successful. The existing token lock serializes refresh and successful tokens are
cached, so business throttling retries normally reuse the recovered token. No
business request is sent when token acquisition exhausts its attempts.

With the default 5-second connect and 30-second read timeout, the nominal
three-attempt socket budget plus waits is 106.5 seconds (91.5 seconds for three
read-timeout-only attempts). This is not a hard wall-clock bound: DNS, multiple
resolved addresses, trickling responses and waiting for the token lock without
a deadline remain outside that estimate. Deadline calls share one remaining
budget across locks, attempts and backoff; an unaffordable wait or expired budget
stops retry, and a late token is not cached. Separate calls or expired tokens can
start another acquisition; no whole-scan duration guarantee is introduced.

### Feishu read throttling

GET requests retry HTTP 200/business code `1254290` (`TooManyRequest`) and
HTTP 400/code `1254607` (`Data not ready, please try again later`) up to three
times after the initial attempt. HTTP 429 retains its existing bounded retry
policy. Other business errors are not retried; this policy does not add
business-error retries to writes, batch mutations or messages.
The retry repeats only the current request/page, never the whole Futu sync.
This includes the fresh MMF readback after a successful update: only the read
is repeated, and the sync still fails if that read cannot be confirmed.

Backoff starts at 1, 2 and 4 seconds. A valid `Retry-After` (seconds or HTTP
date) or `x-ogw-ratelimit-reset` (seconds) can extend the wait. If both hints
exist, use the longer wait. Invalid hints are ignored. A wait exceeding 60
seconds stops automatic retry instead of shortening the server's requested
delay. Reads with a deadline refuse waits that do not fit the remaining budget
and recheck the budget before sending again. Exhaustion preserves the final
Feishu error and log ID. These retries improve recovery, not upstream capacity.

Each request attempt through `FeishuClient._request` emits an INFO log named
`feishu_request` with JSON fields: `started_at_epoch`, `elapsed_ms`, `pid`,
`client`, `method`, `endpoint`, hashed app/base/table identities, `attempt`,
`http_status`, `code`, `log_id`, `server_wait_seconds`, `retry_delay_seconds`
and `outcome`. A failed attempt also records its exception type. `retry` means
another attempt is planned; only a subsequent log proves it was sent. Authentication
failures before sending, token acquisition and retries inside the HTTP adapter
are outside this count. Logs omit raw URLs/query values, tokens, request and
response bodies, exception text, account names and holding values.

For a failed scheduled sync, inspect a bounded time window across the daily
job, API and listener, e.g. (replace times with the incident's local times):

```bash
journalctl -u mino-nav-daily.service -u mino-api.service \
  -u mino-holdings-event-listener.service \
  --since '2026-11-25 08:09:30' --until '2026-11-25 08:11:00' --no-pager
```

Match the failure's `log_id`, then group request timestamps by endpoint and
app/base/table hashes across PIDs to investigate overlapping requests. Local
60 ms pacing applies to one client instance; it does not guarantee a global
20 QPS allowance or prove which upstream quota was hit. Other applications
and devices are not covered by these PM logs. Preserve the sync run ID and
Feishu log ID for upstream investigation when aggregate evidence is insufficient.

Cash synchronization reuses the fresh base already read for the prepared cash
evidence, avoiding one duplicate account-wide read. The repository still checks
that base immediately before a mutation and proves the write by fresh readback;
cash evidence readback and final reconciliation remain intact. The diagnostic
logs can guide further read reduction or shared pacing; neither should remove
those safeguards. Do not rerun a complete confirmed sync merely because a read
was throttled: inspect the receipt and use its dry-run command first.

### Background refresh receipts

Durable background Futu refreshes enqueue a compact receipt only for successful,
trusted stock, ETF or option quantity changes, including new/zeroed positions:
the shared PM receipt shell with type “富途持仓同步”, status “✅ 成功” and a
single “持仓变化｜EXAMPLE：数量 50→51” field (synthetic example).
Cost/MMF-only and unchanged refreshes remain silent. The existing operation receipt dispatcher sends through the same
Agent destination. `(account, request_id)` is the deduplication identity; completed
requests and old stored results are never scanned for historical notifications.
The frozen outbox payload retains the sync run, source snapshot and observation
time. A later timer reports its own fresh diff, not the earlier change again.

Notification failure does not rerun holdings sync: known pre-send failures retry
through the existing receipt timer; ambiguous sends remain `unknown` for explicit
operator resolution. Live settlement retries retain the original change result.
Process death or shutdown while settlement storage is unavailable can still lose
an uncommitted change receipt after external holdings writes; restart uses fresh
state rather than inventing a historical notification. Exactly-once external
delivery is not guaranteed.

## Read-Only Checks

```bash
./mino account list --json
./mino holding list --account demo --json
./mino cash balance --account demo --json
./mino performance nav --account demo --json
./mino valuation allocation --account demo --group-by asset_type --json
./mino admin job report daily --preview --account demo --json
```

`mino admin job report` is preview-only. Formal daily report generation uses
`scripts/publish_daily_report.py`.

## Manual NAV Writes

Manual `mino admin job nav-record` and `mino admin job daily` writes refuse same-day replacement by
default. Use `--overwrite` only for a deliberate operator correction:

```bash
./mino admin job nav-record --account demo --write --confirm --json
./mino admin job daily --account demo --write --confirm --json
./mino admin job nav-record --account demo --write --confirm --overwrite --json
```

## Daily NAV Job

Dry-run:

```bash
./mino admin job daily-job --json
./mino admin job daily-job --accounts acct-a,acct-b --json
```

Write:

```bash
./mino admin job daily-job --accounts acct-a,acct-b --write --confirm --json
./mino admin audit futu sync --account acct-a --write --confirm --json
./mino admin job daily-job --account acct-a --write --confirm --json
```

Manual date:

```bash
./mino admin job daily-job --accounts acct-a,acct-b --nav-date 2026-05-22 --write --confirm --json
```

Rules:

- If `--nav-date` is omitted, the job records the most recent CN/HK/US trading day
  before the run date.
- A NAV date is skipped only when all three Futu OpenD market calendars are
  closed. Calendar query failures block the job; timer dates are independent.
- Duplicate `nav_history` account/date records block writes.
- Pending generated fields in manual `cash_flow` rows block writes.
- An existing row is skipped only when `details.finality` is supported, explicitly final, and matches the NAV date. Legacy, manual, malformed, or date-mismatched rows block with `existing_nav_not_final`; snapshot recovery state returns `recovery_required`.
- Real writes require `--write --confirm`.

## Daily Report

```bash
# Default: NAV dry-run, but HTML artifacts are still written.
python scripts/publish_daily_report.py --account demo
python scripts/publish_daily_report.py --account demo --run-id manual-YYYYMMDD

# Explicit NAV persistence; same-day overwrite remains disabled.
python scripts/publish_daily_report.py --account demo --write-nav --confirm
```

Service controls:

```bash
python scripts/publish_daily_report.py --require-service
python scripts/publish_daily_report.py --no-service
```

The old public daily-report domain is invalid. Validate local artifacts instead:

```bash
ls reports/investment-daily-*.html
ls ../prototypes/investment-daily-*/index.html
```

Expected publish output has `public_url=null` and
`public_url_status=disabled`.

## Local Service

```bash
python scripts/service.py start
python scripts/service.py status
curl http://127.0.0.1:8765/health
```

Use `--require-service` on CLI commands when you want service outage to fail
instead of falling back:

```bash
./mino admin job daily-job --require-service --json
```

## Compensation Recovery

List unresolved partial writes before retrying anything:

```bash
./mino admin audit compensation list --json
./mino admin audit compensation list --include-resolved --json
```

Inspect `task_id`, `status`, `supported`, `target_count`, `error_type`, and `target_outcomes`. A `state_conflict` means the current holding or NAV details match neither the recorded before state nor the intended target; investigate the live state instead of forcing an overwrite.

Retry one supported task explicitly:

```bash
./mino admin audit compensation retry --task-id repair_... --confirm --json
```

Retries use target-level compare-and-set semantics and can resume `PENDING`, `FAILED`, or orphaned `RUNNING` tasks. Do not manually replay legacy delta payloads (`supported=false`); repair those from the authoritative ledger and current holdings with a separately reviewed procedure.

## NAV History Patch Recovery

Always preview a patch before applying it:

```bash
python scripts/nav_history_repair.py patch \
  --account demo \
  --patch-file audit/nav_patch.json \
  --dry-run
```

`--validate-scope changed` validates every changed date and its first chronological successor. Apply fails before the first Feishu write if any target date is missing, duplicated, lacks a record ID, or violates validation.

```bash
python scripts/nav_history_repair.py patch \
  --account demo \
  --patch-file audit/nav_patch.json \
  --apply
```

Apply writes an append-only journal under `${MINO_DATA_DIR}/nav_repair/`. Inspect the returned `status`, `applied`, `failed`, `pending`, and `journal_path`; do not treat a non-zero exit as a full rollback. For `partial`, run the exact returned `resume_command` after fixing the underlying error, or use `rollback_command` to restore recorded original target fields in reverse order. Resume rejects a changed patch plan digest, and both resume and rollback fail closed when the current live row matches neither the recorded original nor target state.

## Cash Flow Reconcile & `applying` Recovery

Manual `cash_flow` rows may omit generated fields, but daily NAV writes will
block until generated fields are reconciled.

```bash
./mino admin audit cash-flow reconcile --account demo --json
./mino admin audit cash-flow reconcile --account demo --apply --confirm --json
```

### SQLite Backend: Deterministic Receipt Recovery (`applying`)

On `storage.backend: sqlite`, balance-mutating `cash_flow` effects write
`effect_apply_receipts` inside the same SQLite transaction as CASH holding
updates. If a confirm crashes mid-flight and leaves `state=applying`:

```bash
# Dry-run default: strictly read-only across all three resolution branches
./mino admin audit cash-flow effects recover --effect-id <EFFECT_ID> --json

# Apply deterministic transition (finalize_applied / reset_stale_repreview / compensation_required)
./mino admin audit cash-flow effects recover --effect-id <EFFECT_ID> --apply --confirm --json
```

Non-`cash_flow` effects and legacy Feishu `applying` records without SQLite
preconditions are rejected with `LEGACY_OR_UNSUPPORTED_EFFECT_RECOVERY`.

### Legacy Feishu Backend: Audited Resolution Before Migration

Before migrating from Feishu to SQLite, resolve any legacy Feishu `applying`
effect on the Feishu backend using per-target live readback + digest binding:

```bash
./mino admin audit cash-flow effects resolve-legacy-applying \
  --effect-id <EFFECT_ID> \
  --decision <mark_applied|mark_stale|mark_compensation_pending> \
  --reason "<audit reason>" \
  --dry-run --json

./mino admin audit cash-flow effects resolve-legacy-applying \
  --effect-id <EFFECT_ID> \
  --decision <mark_applied|mark_stale|mark_compensation_pending> \
  --observed-snapshot-digest <SHA256> \
  --reason "<audit reason>" \
  --confirm --json
```

## SQLite Storage Backup, Export & Empty-Directory Restore

Interactive `./mino` invocations do **not** inherit systemd `EnvironmentFile=` or
macOS LaunchAgent variables. Before running any storage command below in a fresh
shell, explicitly export the target deployment's non-secret config, data, and
reports paths:

```bash
export MINO_CONFIG_FILE="/etc/mino/config.yaml"   # or "$HOME/.mino/config.yaml" on macOS
export MINO_DATA_DIR="/var/lib/mino/data"               # or "$HOME/.mino/data" on macOS
export MINO_REPORTS_DIR="/var/lib/mino/reports"          # or "$HOME/.mino/reports" on macOS
```

Keep the three storage operations strictly separate:

1. **Cold-start empty initialization**:

```bash
./mino admin storage init --backend sqlite --cutover-date YYYY-MM-DD --confirm --json
./mino admin config doctor --json
```

2. **Read-only business DB export** (read-only analysis or new-host cold import
   only; **never** overwrite a live runtime directory with it):

```bash
./mino admin storage export-readonly --out /tmp/portfolio-readonly.sqlite3 --json
```

3. **Consistent recovery set backup** (the **only** supported artifact for
   disaster recovery or cloud-to-Mac continuation):

```bash
# Maintenance window (services & timers stopped):
./mino admin storage backup --mode consistent-recovery \
  --out "${MINO_DATA_DIR}/backups/consistent-recovery-<ts>" \
  --quiesce-mode maintenance --timeout 30 --json

# Online mode (requires service.backup_quiesce.enabled=true & running local API):
./mino admin storage backup --mode consistent-recovery \
  --out "${MINO_DATA_DIR}/backups/consistent-recovery-<ts>" \
  --quiesce-mode online --timeout 30 --json
```

4. **Empty-directory verification and restore** (always verify first; fails
   closed on non-empty target, manifest/file tamper, DB integrity/FK errors,
   `applying` rows, or external `FUTU_MMF_FUNDING_DIR` mismatch):

```bash
./mino admin storage restore \
  --from <recovery_dir> \
  --target-data-dir "${MINO_DATA_DIR}" \
  --expected-manifest-sha256 <MANIFEST_SHA256> \
  --verify-only --json

./mino admin storage restore \
  --from <recovery_dir> \
  --target-data-dir "${MINO_DATA_DIR}" \
  --expected-manifest-sha256 <MANIFEST_SHA256> \
  --apply --confirm --json

# Confirm MINO_CONFIG_FILE and MINO_DATA_DIR point at the restored directory,
# then regenerate quality/status.v1.json before enabling consumers:
./mino admin config doctor --json
./mino admin job quality-refresh --json
```

5. **T1 incident recovery policy**: once cutover enters T1 (writes opened on
   SQLite), there is **no automatic write-back to Feishu**. For application
   bugs, keep the three live SQLite databases intact and roll back to a
   schema-compatible Release tag (or apply a forward hotfix). For storage
   corruption, restore the latest verified `consistent-recovery` set into an
   empty directory and explicitly reconcile subsequent deltas. See `docs/migrations.md`.

## Close Account NAV Point

Use only for explicit close/clear-account states:

```python
close_nav(date_str="YYYY-MM-DD", total_value=0, dry_run=True)
close_nav(date_str="YYYY-MM-DD", total_value=0, dry_run=False, confirm=True)
```

Rules:

- `shares=0` is intentional only through this explicit action.
- `nav=1.0`.
- `details.status="CLOSED"`.
- It does not fetch prices or build valuation.

## Common Failures

### Config Doctor Fails

Check `MINO_CONFIG_FILE`, then inspect the resolved values:

```bash
echo "$MINO_CONFIG_FILE"
./mino admin config inspect --json
```

Required scheduled-job tables are holdings, nav_history, cash_flow, and
holdings_snapshot.

### Date Looks Wrong

Business dates use Beijing date semantics. `daily-job` auto-date means previous
business day before the run date, not calendar yesterday.

The installer creates a Monday-Saturday 08:10 Beijing morning timer that synchronizes all accounts configured in `futu.profiles` (if any) before running one multi-account NAV job on `nav.accounts`, plus a Monday-Friday 17:10 Futu-only timer. Saturday morning records Friday NAV; the evening timer never calls `daily-job`.

### Prices Missing

```bash
python scripts/diagnose_pricing.py --account demo --json
```

Check realtime/cache/stale/missing counts and provider errors. US quotes use
Finnhub/Sina US paths; A/H quotes use Tencent paths.

### Feishu Field Missing

```bash
python scripts/migrate_schema.py check-live
```

Compare with `docs/schema.md`. Schema changes must also update the schema
documentation and checks.

### Duplicate NAV Rows

```bash
./mino admin job nav-duplicates --json
```

Repair duplicates before running the daily job.

## NAV Coverage, Gap Recovery & Schedule Operations

### Check coverage & schedule status (read-only, no Feishu required)

```bash
./mino admin job nav-coverage --account demo --json
./mino admin schedule status --json
./mino admin nav-recovery status --account demo --json
```

In Linux system-unit deployments where `/etc/mino/mino.env` is `root:root 0600`,
keep `0600` intact: querying through the running managed `mino-api.service`
verifies `mino-nav-daily.service` co-sourcing read-only via `systemctl cat
mino-nav-daily.service`, `systemctl cat mino-api.service`, and `systemctl show
mino-api.service` (returning `enabled_healthy` only when all expected paths are
supplied and the calling process is proven to be that active API instance with
identical static normalized `EnvironmentFile` declarations including drop-ins,
known installer `ExecStart`/env inheritance forms, matching app dir, and matching
config/data), whereas external direct invocations (for example `--no-service`)
cannot prove co-sourcing and conservatively return `unknown`.

### Manage single-task daily NAV schedule

First account creation automatically enables the daily NAV single-task schedule
unless the user previously disabled it (`user_disabled=true`). To manage explicitly:

```bash
./mino admin schedule enable --json
./mino admin schedule disable --json
```

### Manage per-account auto-recovery authorization & coverage start date

```bash
./mino admin nav-recovery enable --account demo --json
./mino admin nav-recovery disable --account demo --json

# Preview and set an explicit daily NAV coverage start date for legacy accounts
# (dry-run by default; requires --apply --confirm to persist; --clear restores full history)
./mino admin nav-recovery set-coverage-start --account demo --date 2026-12-29 --json
./mino admin nav-recovery set-coverage-start --account demo --date 2026-12-29 --apply --confirm --json
./mino admin nav-recovery set-coverage-start --account demo --clear --apply --confirm --json
```

Setting `coverage_start_date` restricts daily coverage auditing and prior-gap
blocking on the active lifecycle segment to dates `>= max(active_segment.start_date, coverage_start_date)`
without mutating or disguising pre-coverage historical records, immediately
invalidates cached coverage snapshots, and never hides unresolved
`pending_recovery_intent` items (even if earlier than `coverage_start_date`).
Once prior gaps are cleared, an archived morning `valuation_ref` can be replayed
safely even intraday (>09:00 BJ) via:

```bash
./mino admin job nav-close --account demo --nav-date 2026-12-30 --valuation-ref <REF> --json
./mino admin job nav-close --account demo --nav-date 2026-12-30 --valuation-ref <REF> --write --confirm --json
```

### Submit historical holdings evidence & recover missing NAV days

Always preview with dry-run before writing (`--apply --confirm` for holdings evidence submit, `--write --confirm` for gap recovery):

```bash
./mino admin job nav-holdings-evidence submit --account demo --file evidence.json --json
./mino admin job nav-holdings-evidence submit --account demo --file evidence.json --apply --confirm --json

./mino admin job nav-recover --account demo --json
./mino admin job nav-recover --account demo --write --confirm --json
```

If an earlier recovery was interrupted mid-flight (`pending_recovery_intent`),
inspect `mino admin job nav-coverage --account demo --json` to view the open
intent ID and affected downstream dates, resolve any cash-flow/FX drift or
duplicate conflict, and re-run `mino admin job nav-recover --account demo --write --confirm --json`
to reconcile deterministically.

## Validation After Code Changes

```bash
python3 -m pytest tests -q
python3 -m scripts.export_om_openapi --check
python3 -m scripts.export_lynx_openapi --check
git diff --check
python3 -X pycache_prefix=/tmp/pm_pycache -m compileall src skill_api.py scripts/mino.py scripts/publish_daily_report.py
```

## Futu native-float cost quantization boundary

Futu position synchronization applies one stateless source-boundary rule before
diffing. Only when all of the following hold does it quantize `average_cost`
once with `ROUND_HALF_UP` to `Decimal("0.00000001")` (8 decimal places, canonical
trailing-zero-stripped text):

- official `futu-openapi` snapshot for the mapped `"富途"` broker;
- eligible synced security type (`STOCK`, `ETF`, `DRVT`, `OPTION`) with a
  finite nonzero position quantity;
- original `average_cost` is strictly a native Python `float` (`type(raw) is
  float`, excluding `bool`, `int`, `Decimal`, and `str`), finite, nonnegative
  (`0 <= raw < 10^9`), and has effective decimal scale `> 8`.

Values that already have scale `<= 8` pass through untouched with zero decision
records. Zero positions still clear `avg_cost` to `NULL` with zero decision
records. Quantization executes inside an isolated module-level Decimal context
(`prec=80`, `ROUND_HALF_UP`, non-error traps such as `Inexact`/`Rounded`
disabled) with static `Decimal("0.00000001")`, independent of caller Decimal
context settings.

Because binary64 quantization maps each raw observation deterministically to its
nearest 8dp `ROUND_HALF_UP` bucket:

- for any positive decimal value with `<= 8` decimal places in `[1e-8, 2^22)`
  (`≈ 4.19×10^6`, where `1.5 ULP < 5e-9` and guardrails hold, covering all
  regular equity/ETF/option prices), a `±1 ULP` binary64 perturbation is
  guaranteed to round back to the exact same 8dp value; `0.0` itself passes
  through untouched (scale `<= 8`), whereas `math.nextafter(0.0, +inf)`
  (`< 5e-9`) and `math.nextafter(0.0, -inf)` (negative) are strictly rejected
  fail-closed;
- for arbitrary inputs that pass the collapse-to-zero and `[0, 10^9)` range
  guards and whose `±1 ULP` jitter remains within the same 8dp rounding bucket,
  repeated syncs are deterministically idempotent (`unchanged`);
- at very large magnitudes where `1.5 ULP >= 5e-9` (e.g., `20000000.01` upward
  by 1 ULP) or across an exact `...5e-9` midpoint (e.g., `1.234567895` downward
  by 1 ULP), quantization still deterministically yields the corresponding 8dp
  bucket without maintaining legacy baseline-adoption state.

Strict fail-closed guards reject quantization (leaving the exact raw value to
fail numeric domain validation on both real writes and SQLite `dry_run=True`
previews):

- positive values that would collapse to `0` at 8dp (`0 < raw < 5e-9`) are never
  silently rounded to `0`;
- values `>= 10^9` or carrying to `>= 10^9` after quantization;
- negative values (including `math.nextafter(0.0, -math.inf)`), `NaN`/`Inf`,
  over-scale non-`float` inputs (`Decimal`/`str` with scale `> 8`), and
  non-`futu-openapi` sources.

Original source observations and their `payload_sha256` remain bound to the raw
Futu observation. Only the chosen target is used by diffing, writes,
reconciliation, final proof, and later holdings snapshots. Quantization is never
repeated during readback. The local sync receipt (`futu_sync_receipts/<acc>/latest.json`,
mode `0600`) records `cost_basis_decisions` (`observed_cost`, `adopted_cost`,
`reason`, `scale`, `rounding`); public CLI, HTTP, Lynx, and Feishu receipt
outputs expose only the sanitized count (`cost_basis_exception_count`), never
the original over-scale cost digits — including in failure `error`, `positions`,
and `pm.cost_basis` reconciliation `differences` payloads (out-of-domain raw
cost values are redacted while valid `<= 8dp` costs remain intact). Dry-run
performs no holdings database writes and writes no sync receipts while running
`validate_price_or_cost` on all SQLite target costs; SQLite real writes also
validate `unchanged` targets before starting `upsert_holdings_bulk` so mixed
batches and single-row failures reject identically without leaving
`partial_write_possible=true` or marking `pm.cost_basis=trusted`. No tolerance
or rounding is added to readback, quantity, multiplier, or SQLite's
`MAX_PRICE_OR_COST_SCALE = 8` limit.

SQLite bulk holdings writes verify the written/mutated target batch on the same
connection before commit, including independent expected record IDs, identity,
exact quantity/cost (including NULL) and multiplier. A later row's trigger cannot
change an earlier written target unnoticed; untouched `unchanged` managed rows
are verified in the post-write and final fresh readback proofs. A failure
confirmed to have rolled back reports `positions_transaction_rolled_back=true`,
and stops later asset writes; this is a holdings-transaction claim, not a claim
that receipt files were unwritten.
Commit outcome errors, failures after commit, and Feishu fresh-readback failures
remain potentially partial. Receipt persistence failure after financial writes
also keeps the warning. All official final sync proofs check stock/ETF and option
costs against the chosen targets, including unchanged and cleared holdings.

New successful Futu receipts use `pm.futu_holdings_digest.v3`, binding canonical
exact costs as well as the existing quantity/identity fields, under unchanged
`quality-policy-v2-exact-cost`. Formal new NAV capture requires explicit v3 plus
the existing same-batch, time and asset gates. Historical restore verification
retains explicit v2, unversioned exact-quantity v2 and float-exact unversioned
v1 semantics; these do not prove costs. Unknown versions are rejected. This
boundary rule does not authorize a sync, production upgrade, migration or NAV
write.

Final position proof uses an independent exact target for every managed diff,
including unchanged existing zero rows absent from a complete source market.
Only a source-zero target that originally had no row may remain absent. The
proof collects all differing fields across the batch before rejecting the
corresponding quantity/cost datasets; compatibility float displays do not
short-circuit this check. Incomplete markets retain their original scope guards.

Nonnegative costs are required by the source-boundary quantization rule and
SQLite's bounded cost domain (`0 <= avg_cost < 10^9`, scale `<= 8`). Outside
that rule, original source validation remains: finite negative option costs
follow the exact path (rejected by SQLite's nonnegative cost domain on both
`dry_run` and write), zero positions clear cost to `NULL`, and original
invalid/nonfinite-source and nonzero-stock cost checks remain unchanged.
