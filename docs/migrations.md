# Schema Checks & Migrations

`docs/schema.md` is the schema authority. Most Feishu table and field changes
remain manual. The Cash Flow effects migration has one narrowly scoped,
explicitly confirmed helper for its four new fields.

Inspect documented expectations:

```bash
python scripts/migrate_schema.py
python scripts/migrate_schema.py expectations
```

Compare the documented schema with live Feishu fields:

```bash
python scripts/migrate_schema.py check-live
python scripts/migrate_schema.py check-live --strict
```

`check-live` reads every page returned by the Feishu fields API. Strict mode
requires every documented core required field to have a compatible type;
optional type drift and extra fields are reported without blocking.

The type mapping follows the official Feishu Bitable fields API schema used by
the list-fields response: `1=text`, `2=number`, `3=single select`,
`4=multi select`, and `5=date`. A documented `datetime` alternative requires
type `5` with `ui_type=DateTime`; JSON payloads documented as `text/json` use
type `1`. Unknown type IDs fail required strict checks instead of being inferred.

Cash Flow effects fields can be previewed and then created:

```bash
python scripts/migrate_schema.py cash-flow-effects
python scripts/migrate_schema.py cash-flow-effects --apply --confirm
python scripts/migrate_schema.py check-live --strict
```

The helper creates only a missing `broker` field. It never creates
`exchange_rate_date`, `exchange_rate_source`, or
`exchange_rate_evidence_type`; the strict schema check reports those names as
forbidden if they appear in Feishu. Operator-view layout remains a manual
Feishu configuration step.

When `storage.backend: sqlite` is active, `scripts/migrate_schema.py` fails
closed with `FEISHU_BACKEND_REQUIRED`. SQLite schema versions are managed in
`portfolio.sqlite3`'s `schema_migrations` table via
`src/storage/sqlite/migrations.py`.

## Legacy `portfolio-management` -> Mino Installation Migration

Existing SQLite installations (old paths `~/.portfolio-management` / `/var/lib/portfolio-management/.data`, `pm_operation_state.sqlite3`, `auth/auth.sqlite3`, and legacy `config.yaml`) migrate into Mino via:

```bash
# 1. Read-only preview (zero writes)
./mino admin migrate-legacy --preview --json

# 2. Stop/disable any legacy portfolio-*.service/.timer or com.liuxie.portfolio-management.* launchd jobs, then apply:
./mino admin migrate-legacy --apply --confirm --json

# 3. Roll back unmodified target files if needed (refuses with ROLLBACK_TARGET_MODIFIED after new writes):
./mino admin migrate-legacy --rollback --confirm --json
```

Runtime empty-DB guard: pointing Mino at an unmigrated directory or empty target while legacy data is detected fails closed with `LEGACY_MIGRATION_REQUIRED` instead of opening an empty database. Source files are never modified or deleted by `migrate-legacy`.

## SQLite Storage Initialization, Backup & Recovery

Initialize a fresh local SQLite store (primary DB plus workflow/state DBs):

```bash
./mino admin storage init --backend sqlite --cutover-date YYYY-MM-DD --confirm --json
```

Create and verify a host-quiesced consistent recovery bundle (`manifest.json` covers `portfolio.sqlite3`, `cash_flow_effects.sqlite3`, and `mino_operation_state.sqlite3`):

```bash
# Backup (online mode requires service.backup_quiesce.enabled: true / MINO_BACKUP_ONLINE_QUIESCE_ENABLED=true)
./mino admin storage backup --mode consistent-recovery --out /path/to/backup-bundle --json

# Verify only
./mino admin storage restore \
  --from /path/to/backup-bundle \
  --target-data-dir /path/to/verify-dir \
  --expected-manifest-sha256 <MANIFEST_SHA256> \
  --verify-only --json

# Restore into an empty target directory
./mino admin storage restore \
  --from /path/to/backup-bundle \
  --target-data-dir /path/to/empty-data-dir \
  --expected-manifest-sha256 <MANIFEST_SHA256> \
  --apply --confirm --json
```

### Mino SQLite 待补汇率与旧状态库

`mino admin audit cash-flow effects scan` 在 SQLite 后端先对指定账户补齐待补历史汇率，
再执行一次效果扫描；不指定账户时仅处理活跃账户。暂时缺价保留待补，未迁移旧库或
路径配置错误则在扫描和业务写入前中断。Web 只读页面保持降级可读；写入前须先用
`mino admin migrate-legacy --apply --confirm` 迁入旧状态库。
