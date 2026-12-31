# Cash Flow Holding Effects Runbook

This workflow is single-host and fail-closed. Feishu `cash_flow` and
`holdings` remain the business facts; SQLite owns only effect versions,
confirmations, fingerprints, compensation references, scans, and receipt
delivery. The existing durable compensation log owns compensation task state.

## Activate

1. Stop and disable every old process that can write Futu CASH or invoke legacy
   `deposit/withdraw/add_cash/sub_cash`.
2. Configure one persistent `data.dir`, `cash_flow.effects.db_path`, immutable
   `cash_flow.effects.cutover_date`, `futu.profiles`, and the existing
   canonical `feishu.agent.app_id` / `feishu.agent.open_id` receipt values.
3. Preview and apply the Feishu schema migration:

   ```bash
   python scripts/migrate_schema.py cash-flow-effects
   python scripts/migrate_schema.py cash-flow-effects --apply --confirm
   python scripts/migrate_schema.py check-live --strict
   ```

4. In the normal Feishu operator view, show
   `flow_date/account/broker/amount/currency/remark` and hide generated fields.
5. Initialize exactly once:

   ```bash
   mino admin audit cash-flow effects init --cutover-date YYYY-MM-DD --confirm
   ```

6. Reconcile generated CNY/FX fields separately. Historical manual FX evidence
   must be one exact record, one exact `flow_date`, and a traceable source:

   ```bash
   mino admin audit cash-flow reconcile --account ACCOUNT
   mino admin audit cash-flow reconcile --apply --confirm
   mino admin audit cash-flow reconcile --record-id RECORD_ID \
     --exchange-rate RATE --rate-date YYYY-MM-DD --rate-source SOURCE \
     --apply --confirm
   ```

   In a future controlled activation, the combined event listener removes
   this remembered step for deterministic CNY rows. Before enabling it, run the
   read-only target preflight, then separately confirm the Base subscription:

   ```bash
   mino admin audit events status --json
   mino admin audit events subscribe --confirm --json
   ```

   Subscription is Base-file-level; the listener still routes and validates the
   exact configured `holdings` and `cash_flow` table IDs locally. A target
   collision is a stop condition. Do not infer subscription or connection
   health from the local status command.

7. Scan and process every current effect one by one:

   ```bash
   mino admin audit cash-flow review --json
   mino admin audit cash-flow effects list --all --json
   mino admin audit cash-flow effects preview --account ACCOUNT --effect-id ID \
     --external-action apply_delta --json
   mino admin audit cash-flow effects confirm \
     --account ACCOUNT --effect-id ID --preview-hash HASH \
     --external-action apply_delta --confirm
   mino admin audit cash-flow effects record-only --effect-id ID --confirm
   mino admin audit cash-flow effects audit --account ACCOUNT --json
   ```

   Note: `effects list` requires `--account` or `--all`; `effects preview` and
   `effects confirm` require `--account` (verified against effect ownership),
   explicit `--external-action` for manual cash-flow effects, and a
   same-entry `preview_hash` (bound to `entry_surface` and `--historical-apply`).

8. Only after strict schema check and all account audits pass, enable the NAV,
   Futu, and 15-minute Cash Flow timers.

## Normal Operations

The operator manually enters only external deposits and withdrawals in Feishu.
`broker` is mandatory. Internal transfers and FX conversions are not events in
this workflow.

When `mino-holdings-event-listener.service` is explicitly enabled, its
single long connection covers both configured tables. A `cash_flow` add/edit
event is only a durable trigger: the worker fresh-reads that exact record. It
silently completes valid CNY system fields, and may complete a foreign row only
when the existing local FX confirmation still matches its source hash, date,
rate, and CNY amount. Invalid input or missing/stale FX evidence creates a
durable attention receipt; no rate is guessed.

Generated-field completion does not confirm or apply a Cash Flow holding
effect. Every CASH holding mutation remains under the separate exact effect
preview/confirmation workflow below. The manual exact-record reconcile command
remains the recovery path named in attention receipts.

The 15-minute timer, manual review, and NAV preflight all perform complete
Feishu scans. The scan command attempts discovery/runtime receipt delivery on
both success and failure; `mino-receipt-dispatch.timer` independently retries
pending or failed cash-effect receipts every five minutes. Review displays
results locally, and NAV uses its existing summary receipt.

Cash-effect scans and baseline initialization read a complete raw holdings scope
and validate CASH rows strictly. A known noncash holding missing its name does
not block the cash scan; unknown type/code, cash identity/type/currency conflicts,
invalid amounts and duplicate cash identities still block. This narrow read does
not populate full holdings caches. NAV retains full holdings validation.

Runtime receipts show the original occurrence time in Beijing time. At delivery,
the latest scan of the same scope determines current recovery state; an old error
sent after recovery is labelled historical and includes recovery time/scan.
A later failure also prevents an old recovery receipt from claiming current health.
Legacy receipts use their original outbox creation time when occurrence metadata
is absent. Receipt sends are serialized per database on the same host. Each
send is recorded before calling Feishu. If the send is interrupted or its
result cannot be confirmed, the dispatcher reports an unknown outcome and
does not resend automatically.

Futu position refresh synchronizes the aggregate CNY account cash and separate
MMF holding. Before the first writeback, inventory and resolve pending
Futu cash compensation or partially-applied targets while the old runtime is active. Re-preview unfinished
Futu deposit/withdrawal effects after the first verified cash sync.

When confirming a Futu cash-flow event, independently match its account,
direction, currency and amount to the broker's booked transfer. Supply the
broker reference and its timezone-aware posting time to both preview and
confirmation. The proof requires a verified sync whose balance read started
after the posting. Confirmation records the flow for share accounting.

```bash
mino admin audit cash-flow effects preview --account ACCOUNT --effect-id ID \
  --futu-entry-ref REFERENCE --futu-posted-at '2026-11-17T13:00:00+08:00' --json
mino admin audit cash-flow effects confirm --account ACCOUNT --effect-id ID --preview-hash HASH \
  --futu-entry-ref REFERENCE --futu-posted-at '2026-11-17T13:00:00+08:00' --confirm
```

For a non-Futu cash-flow effect, declare whether the current manual CASH
holding already includes the event:

```bash
mino admin audit cash-flow effects preview --account ACCOUNT --effect-id ID \
  --external-action apply_delta --json
mino admin audit cash-flow effects confirm --account ACCOUNT --effect-id ID --preview-hash HASH \
  --external-action apply_delta --confirm

mino admin audit cash-flow effects preview --account ACCOUNT --effect-id ID \
  --external-action already_reflected --json
mino admin audit cash-flow effects confirm --account ACCOUNT --effect-id ID --preview-hash HASH \
  --external-action already_reflected --confirm
```

Use `apply_delta` when the fresh holding does not contain the deposit or
withdrawal. Use `already_reflected` when it does; the holding then remains
unchanged while the cash-flow version is still recorded as applied. The same
choice is mandatory for an explicit historical apply.

A direct non-Futu CASH edit is the broker-authoritative manual balance. The
scanner records it as a terminal audit baseline and does not block NAV. The
legacy actions below remain only for old unresolved external-change effects:

```bash
mino admin audit cash-flow effects preview --account ACCOUNT --effect-id ID \
  --external-action accept_current --json
mino admin audit cash-flow effects confirm --account ACCOUNT --effect-id ID --preview-hash HASH \
  --external-action accept_current --confirm

mino admin audit cash-flow effects preview --account ACCOUNT --effect-id ID \
  --external-action restore --json
mino admin audit cash-flow effects confirm --account ACCOUNT --effect-id ID --preview-hash HASH \
  --external-action restore --confirm
```

Trigger a Futu account sync to repair drift in broker-managed cash. The verified
readback resolves the cash holding observation; use the posting confirmation flow
for separately registered deposits or withdrawals.

## Compensation

An incomplete write remains `compensation_pending` and blocks NAV. Every retry
requires a new explicit confirmation:

```bash
mino admin audit cash-flow effects retry --effect-id ID --confirm
```

The generic compensation command can also repair an eligible manual cash
target. The next effect audit verifies the readback. Resolve legacy Futu cash
compensation before the runtime cutover.

If the Feishu fact changes while compensation is pending, finish the recorded
absolute targets first. The service then creates a new correction effect; it
must be previewed and confirmed separately. A scan never supersedes unresolved
compensation or treats its partial target as a direct Feishu holding edit.

## Backup and Recovery

Never copy an active `.sqlite3` file directly because WAL state may be omitted.
Use the SQLite online backup command:

```bash
mino admin audit cash-flow effects backup \
  --output /var/backups/portfolio-management/cash-flow-effects-YYYYMMDD.sqlite3 \
  --confirm
```

Recovery is forward-only:

1. Stop all four timers and the PM API.
2. Preserve the failed database and its `-wal`/`-shm` companions.
3. Restore a verified online-backup artifact to the exact configured
   `cash_flow.effects.db_path` while no PM process is running.
4. Confirm file ownership and mode `0600`.
5. Run `effects audit`, a complete `effects scan`, strict schema check, and a
   synthetic NAV blocker test.
6. Re-enable timers only after every account passes.

Deleting the database, changing the cutover date, re-baselining through `init`,
restoring a Futu direct-CASH writer, or bypassing the NAV gate are prohibited.

Discovery receipts identify Cash Flow facts, Holdings cash observations, or both.
Automatically accepted non-Futu cash baselines are shown as processed, with the
observed balance change; they do not request manual processing. Unresolved
effects still require review even when they fall beyond the ten displayed rows.
Older queued receipts without source/count metadata show an informational
status and an inspection command, rather than asserting that processing is pending.

## Audit timestamp recovery

Normal scans keep a visible source version when only `updated_at` changes, but
inherit a proven `applied`/`record_only` outcome. Original confirmation time,
operator, preview targets and completion anchor remain inspectable; an
`audit_timestamp_inherited` event records the parent and source hash. This is
not a new financial application or human confirmation. All other canonical
fields and processing mode must match. Missing completion evidence or any
compensation reference fails closed. A remark or financial change still needs
review, and holdings/finality gates remain independent.

This rule does **not** automatically repair a pending version created by an
older release. The separate maintenance command below plans recovery for one
explicit account using fresh, complete source reads and a read-only SQLite
connection. It does not scan or append workflow events during planning.

```bash
./mino admin audit cash-flow effects audit-timestamp \
  --account ACCOUNT --plan-file /private/path/audit-plan.json --json
```

The new file is created with mode `0600` and never overwritten; stdout contains
only counts/digest/path. Review its candidates and skipped reasons privately.
Only a pending version without prior workflow evidence whose immediate
predecessor has a matching original completion proof is eligible. A timestamp
changing from absent to integer is insufficient on its own. Former
`record_only` versions remain record-only; former `applied` versions retain the
same financial anchor without replaying it. Do not bulk-confirm rejected rows.

Only after separate authorization to change that account's workflow state:

```bash
./mino admin audit cash-flow effects audit-timestamp \
  --account ACCOUNT --plan-file /private/path/audit-plan.json \
  --apply --confirm --backup /private/path/before-audit.sqlite3 --json
```

Use this on the host owning the configured effects database. This command has
no HTTP endpoint or service fallback. It validates database identity, cutover,
complete source digest, exact candidate states and parent proof under existing
scanner/account locks. After an online backup to a fresh destination, all
eligible entries are revalidated and updated in one SQLite transaction. Stale
or mixed plans fail without partial state changes; replay of a fully completed,
still-current plan is a no-op. Plans bind the whole account source read, so even
an unrelated source change requires a new reviewed plan.
Replay checks the originally recovered candidates and source; it never recovers
formerly skipped or newly pending entries. Those require a new plan. A malformed
raw cash-flow row rejects planning for the whole account rather than omitting it.

Neither mode writes cash flows, holdings, NAV, fingerprints or message outbox.
Apply writes only local completion lineage/events; it does not initiate an
external financial action. No schema, hash-contract, configuration or dependency
migration is required. Source reads and SQLite are not one external transaction:
a later Feishu edit must still be discovered by the normal fresh scan/NAV gate.
Historical compensation is deliberately excluded, even if it appears resolved.

Keep the saved plan, backup and events private. Previous workflow fields are
retained in the inheritance event. Any rollback requires a separate review of
subsequent activity; do not restore a whole old database over later business
writes. This software change and its synthetic tests are **not authorization or
proof of recovery for the 46 previously observed production records**.

### Mino SQLite 待补汇率与旧状态库

`mino admin audit cash-flow effects scan` 在 SQLite 后端先对指定账户补齐待补历史汇率，
再执行一次效果扫描；不指定账户时仅处理活跃账户。暂时缺价保留待补，未迁移旧库或
路径配置错误则在扫描和业务写入前中断。Web 只读页面保持降级可读；写入前须先用
`mino admin migrate-legacy --apply --confirm` 迁入旧状态库。
