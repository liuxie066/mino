"""OperationStateStore mixin for NAV run ledger, recovery intents, policies, and coverage cache."""
from __future__ import annotations

from datetime import date, datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Mapping, Optional


NAV_COVERAGE_SCHEMA_VERSION = "2"

_STRICT_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def validate_strict_iso_date(value: Any, *, field_name: str = "coverage_start_date") -> str:
    """Strictly validate a YYYY-MM-DD calendar date string with zero trailing junk."""
    if not isinstance(value, str) or not _STRICT_ISO_DATE_RE.fullmatch(value):
        raise ValueError(f"{field_name} must be a strict YYYY-MM-DD string, got {value!r}")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} is not a valid calendar date: {value!r}") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{field_name} is not a canonical YYYY-MM-DD date: {value!r}")
    return value

NAV_COVERAGE_TABLES = (
    "nav_run_ledger",
    "nav_recovery_intents",
    "nav_account_recovery_policy",
    "nav_schedule_state",
    "nav_coverage_snapshots",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def initialize_nav_coverage_schema(conn: sqlite3.Connection) -> None:
    """Create additive NAV coverage/recovery tables inside ``mino_operation_state.sqlite3``."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS nav_run_ledger (
            ledger_id           INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id              TEXT NOT NULL,
            account             TEXT NOT NULL,
            nav_date            TEXT NOT NULL,
            trigger_source      TEXT NOT NULL DEFAULT 'manual',
            status              TEXT NOT NULL,
            error_code          TEXT,
            error_message       TEXT,
            valuation_ref       TEXT,
            upstream_gap_date   TEXT,
            recorded_at_utc     TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_nav_run_ledger_account_date
            ON nav_run_ledger(account, nav_date, ledger_id DESC);

        CREATE TABLE IF NOT EXISTS nav_recovery_intents (
            intent_id               TEXT PRIMARY KEY NOT NULL,
            account                 TEXT NOT NULL,
            gap_date                TEXT NOT NULL,
            state                   TEXT NOT NULL CHECK(state IN (
                'planned', 'applying', 'completed',
                'aborted_target_not_committed', 'conflict_blocked', 'failed'
            )),
            plan_digest             TEXT NOT NULL,
            valuation_ref           TEXT NOT NULL,
            target_nav_digest       TEXT NOT NULL,
            target_snapshot_digest  TEXT NOT NULL,
            plan_json               TEXT NOT NULL,
            error_code              TEXT,
            error_message           TEXT,
            created_at_utc          TEXT NOT NULL,
            updated_at_utc          TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_nav_recovery_intents_account_state
            ON nav_recovery_intents(account, state, gap_date);

        CREATE TABLE IF NOT EXISTS nav_account_recovery_policy (
            account                 TEXT PRIMARY KEY NOT NULL,
            auto_recovery_enabled   INTEGER NOT NULL DEFAULT 0 CHECK(auto_recovery_enabled IN (0, 1)),
            explicit_override       INTEGER NOT NULL DEFAULT 0 CHECK(explicit_override IN (0, 1)),
            updated_at_utc          TEXT NOT NULL,
            updated_by              TEXT NOT NULL,
            reason                  TEXT,
            coverage_start_date     TEXT
        );

        CREATE TABLE IF NOT EXISTS nav_schedule_state (
            singleton_id            INTEGER PRIMARY KEY CHECK(singleton_id = 1),
            status                  TEXT NOT NULL DEFAULT 'unconfigured',
            user_disabled           INTEGER NOT NULL DEFAULT 0 CHECK(user_disabled IN (0, 1)),
            user_disabled_at_utc    TEXT,
            backend                 TEXT,
            unit_id                 TEXT,
            last_error              TEXT,
            last_verified_at_utc    TEXT,
            details_json            TEXT
        );

        CREATE TABLE IF NOT EXISTS nav_coverage_snapshots (
            account                 TEXT PRIMARY KEY NOT NULL,
            as_of_date              TEXT NOT NULL,
            nav_write_seq           TEXT,
            ledger_latest_id        INTEGER NOT NULL DEFAULT 0,
            open_intent_count       INTEGER NOT NULL DEFAULT 0,
            latest_final_date       TEXT,
            overall_status          TEXT NOT NULL,
            payload_json            TEXT NOT NULL,
            updated_at_utc          TEXT NOT NULL
        );
        """
    )
    policy_columns = {
        str(row[1])
        for row in conn.execute("PRAGMA table_info(nav_account_recovery_policy)").fetchall()
    }
    if "coverage_start_date" not in policy_columns:
        conn.execute(
            "ALTER TABLE nav_account_recovery_policy ADD COLUMN coverage_start_date TEXT"
        )
    conn.execute(
        """
        INSERT INTO operation_meta(key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        ("nav_coverage_schema_version", NAV_COVERAGE_SCHEMA_VERSION),
    )


def _readonly_connect(db_path: Path) -> Optional[sqlite3.Connection]:
    if not db_path.exists():
        return None
    uri = f"file:{db_path.resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _read_recovery_policy_row(
    conn: sqlite3.Connection,
    account: str,
) -> Optional[dict[str, Any]]:
    """Read nav_account_recovery_policy safely across v0 (table absent), v1 (no coverage_start_date), and v2 DBs."""
    if not _table_exists(conn, "nav_account_recovery_policy"):
        return None
    policy_cols = {
        str(r[1])
        for r in conn.execute(
            "PRAGMA table_info(nav_account_recovery_policy)"
        ).fetchall()
    }
    has_cov_start = "coverage_start_date" in policy_cols
    select_sql = (
        """
        SELECT account, auto_recovery_enabled, explicit_override,
               updated_at_utc, updated_by, reason, coverage_start_date
        FROM nav_account_recovery_policy
        WHERE account = ?
        """
        if has_cov_start
        else """
        SELECT account, auto_recovery_enabled, explicit_override,
               updated_at_utc, updated_by, reason
        FROM nav_account_recovery_policy
        WHERE account = ?
        """
    )
    row = conn.execute(select_sql, (str(account),)).fetchone()
    if row is None:
        return None
    return {
        "account": str(row["account"]),
        "auto_recovery_enabled": bool(row["auto_recovery_enabled"]),
        "explicit_override": bool(row["explicit_override"]),
        "coverage_start_date": row["coverage_start_date"] if has_cov_start else None,
        "updated_at_utc": row["updated_at_utc"],
        "updated_by": row["updated_by"],
        "reason": row["reason"],
    }


def read_nav_coverage_state_readonly(
    db_path: Path,
    account: str,
) -> dict[str, Any]:
    """Read ledger, open intents, recovery policy, schedule state, and cached snapshot without writing."""
    result: dict[str, Any] = {
        "available": False,
        "ledger_entries": [],
        "ledger_latest_id": 0,
        "open_intents": [],
        "recovery_policy": None,
        "schedule_state": None,
        "cached_snapshot": None,
    }
    conn = _readonly_connect(db_path)
    if conn is None:
        return result
    try:
        result["available"] = True
        if _table_exists(conn, "nav_run_ledger"):
            rows = conn.execute(
                """
                SELECT ledger_id, run_id, account, nav_date, trigger_source, status,
                       error_code, error_message, valuation_ref, upstream_gap_date, recorded_at_utc
                FROM nav_run_ledger
                WHERE account = ?
                ORDER BY ledger_id DESC
                LIMIT 500
                """,
                (account,),
            ).fetchall()
            result["ledger_entries"] = [dict(r) for r in rows]
            if rows:
                result["ledger_latest_id"] = int(rows[0]["ledger_id"])

        if _table_exists(conn, "nav_recovery_intents"):
            rows = conn.execute(
                """
                SELECT intent_id, account, gap_date, state, plan_digest, valuation_ref,
                       target_nav_digest, target_snapshot_digest, plan_json,
                       error_code, error_message, created_at_utc, updated_at_utc
                FROM nav_recovery_intents
                WHERE account = ?
                  AND state IN ('planned', 'applying', 'conflict_blocked', 'failed')
                ORDER BY gap_date ASC, created_at_utc ASC
                """,
                (account,),
            ).fetchall()
            intents = []
            for r in rows:
                item = dict(r)
                try:
                    item["plan"] = json.loads(item.pop("plan_json") or "{}")
                except (ValueError, TypeError):
                    item["plan"] = {}
                intents.append(item)
            result["open_intents"] = intents

        result["recovery_policy"] = _read_recovery_policy_row(conn, account)

        if _table_exists(conn, "nav_schedule_state"):
            row = conn.execute(
                """
                SELECT status, user_disabled, user_disabled_at_utc, backend,
                       unit_id, last_error, last_verified_at_utc, details_json
                FROM nav_schedule_state
                WHERE singleton_id = 1
                """
            ).fetchone()
            if row is not None:
                details = {}
                try:
                    details = json.loads(row["details_json"] or "{}")
                except (ValueError, TypeError):
                    details = {}
                result["schedule_state"] = {
                    "status": row["status"],
                    "user_disabled": bool(row["user_disabled"]),
                    "user_disabled_at_utc": row["user_disabled_at_utc"],
                    "backend": row["backend"],
                    "unit_id": row["unit_id"],
                    "last_error": row["last_error"],
                    "last_verified_at_utc": row["last_verified_at_utc"],
                    "details": details if isinstance(details, dict) else {},
                }

        if _table_exists(conn, "nav_coverage_snapshots"):
            row = conn.execute(
                """
                SELECT account, as_of_date, nav_write_seq, ledger_latest_id,
                       open_intent_count, latest_final_date, overall_status,
                       payload_json, updated_at_utc
                FROM nav_coverage_snapshots
                WHERE account = ?
                """,
                (account,),
            ).fetchone()
            if row is not None:
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except (ValueError, TypeError):
                    payload = None
                if isinstance(payload, dict):
                    result["cached_snapshot"] = {
                        "account": str(row["account"]),
                        "as_of_date": str(row["as_of_date"]),
                        "nav_write_seq": row["nav_write_seq"],
                        "ledger_latest_id": int(row["ledger_latest_id"] or 0),
                        "open_intent_count": int(row["open_intent_count"] or 0),
                        "latest_final_date": row["latest_final_date"],
                        "overall_status": str(row["overall_status"]),
                        "payload": payload,
                        "updated_at_utc": row["updated_at_utc"],
                    }
    finally:
        conn.close()
    return result


class NavCoverageMixin:
    """Durable local state for NAV run ledger, recovery intents, policy, schedule, and snapshots."""

    def record_nav_run_ledger_entry(
        self,
        *,
        run_id: str,
        account: str,
        nav_date: str,
        trigger_source: str,
        status: str,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
        valuation_ref: Optional[str] = None,
        upstream_gap_date: Optional[str] = None,
        recorded_at_utc: Optional[str] = None,
    ) -> int:
        ts = recorded_at_utc or _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO nav_run_ledger (
                    run_id, account, nav_date, trigger_source, status,
                    error_code, error_message, valuation_ref, upstream_gap_date, recorded_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(run_id),
                    str(account),
                    str(nav_date),
                    str(trigger_source),
                    str(status),
                    error_code,
                    error_message,
                    valuation_ref,
                    upstream_gap_date,
                    ts,
                ),
            )
            return int(cur.lastrowid)

    def find_latest_pending_valuation_ref(
        self,
        account: str,
        nav_date: str,
    ) -> Optional[str]:
        """Directly look up the newest archived pending valuation_ref for (account, nav_date) with no 200-row cap."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT valuation_ref
                FROM nav_run_ledger
                WHERE account = ?
                  AND nav_date = ?
                  AND valuation_ref IS NOT NULL
                  AND status IN ('blocked_by_prior_gap', 'captured_pending_prior_gap')
                ORDER BY ledger_id DESC
                LIMIT 1
                """,
                (str(account), str(nav_date)[:10]),
            ).fetchone()
            if row is not None and row[0]:
                return str(row[0])
            return None

    def list_nav_run_ledger(
        self,
        account: str,
        *,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ledger_id, run_id, account, nav_date, trigger_source, status,
                       error_code, error_message, valuation_ref, upstream_gap_date, recorded_at_utc
                FROM nav_run_ledger
                WHERE account = ?
                ORDER BY ledger_id DESC
                LIMIT ?
                """,
                (str(account), max(1, int(limit))),
            ).fetchall()
            return [dict(r) for r in rows]

    def create_nav_recovery_intent(
        self,
        *,
        intent_id: str,
        account: str,
        gap_date: str,
        plan_digest: str,
        valuation_ref: str,
        target_nav_digest: str,
        target_snapshot_digest: str,
        plan: Mapping[str, Any],
        state: str = "planned",
    ) -> dict[str, Any]:
        ts = _utc_now()
        plan_json = json.dumps(dict(plan), ensure_ascii=False, sort_keys=True, default=str)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO nav_recovery_intents (
                    intent_id, account, gap_date, state, plan_digest, valuation_ref,
                    target_nav_digest, target_snapshot_digest, plan_json,
                    error_code, error_message, created_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)
                """,
                (
                    str(intent_id),
                    str(account),
                    str(gap_date),
                    str(state),
                    str(plan_digest),
                    str(valuation_ref),
                    str(target_nav_digest),
                    str(target_snapshot_digest),
                    plan_json,
                    ts,
                    ts,
                ),
            )
        return {
            "intent_id": str(intent_id),
            "account": str(account),
            "gap_date": str(gap_date),
            "state": str(state),
            "plan_digest": str(plan_digest),
            "created_at_utc": ts,
            "updated_at_utc": ts,
        }

    def update_nav_recovery_intent(
        self,
        intent_id: str,
        *,
        state: str,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
        plan: Optional[Mapping[str, Any]] = None,
    ) -> None:
        ts = _utc_now()
        with self._connect() as conn:
            if plan is not None:
                plan_json = json.dumps(dict(plan), ensure_ascii=False, sort_keys=True, default=str)
                conn.execute(
                    """
                    UPDATE nav_recovery_intents
                    SET state = ?, error_code = ?, error_message = ?,
                        plan_json = ?, updated_at_utc = ?
                    WHERE intent_id = ?
                    """,
                    (str(state), error_code, error_message, plan_json, ts, str(intent_id)),
                )
            else:
                conn.execute(
                    """
                    UPDATE nav_recovery_intents
                    SET state = ?, error_code = ?, error_message = ?, updated_at_utc = ?
                    WHERE intent_id = ?
                    """,
                    (str(state), error_code, error_message, ts, str(intent_id)),
                )

    def get_nav_recovery_intent(self, intent_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT intent_id, account, gap_date, state, plan_digest, valuation_ref,
                       target_nav_digest, target_snapshot_digest, plan_json,
                       error_code, error_message, created_at_utc, updated_at_utc
                FROM nav_recovery_intents
                WHERE intent_id = ?
                """,
                (str(intent_id),),
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            item["plan"] = json.loads(item.pop("plan_json") or "{}")
            return item

    def list_open_nav_recovery_intents(
        self,
        account: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if account is None:
                rows = conn.execute(
                    """
                    SELECT intent_id, account, gap_date, state, plan_digest, valuation_ref,
                           target_nav_digest, target_snapshot_digest, plan_json,
                           error_code, error_message, created_at_utc, updated_at_utc
                    FROM nav_recovery_intents
                    WHERE state IN ('planned', 'applying', 'conflict_blocked', 'failed')
                    ORDER BY account ASC, gap_date ASC, created_at_utc ASC
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT intent_id, account, gap_date, state, plan_digest, valuation_ref,
                           target_nav_digest, target_snapshot_digest, plan_json,
                           error_code, error_message, created_at_utc, updated_at_utc
                    FROM nav_recovery_intents
                    WHERE account = ?
                      AND state IN ('planned', 'applying', 'conflict_blocked', 'failed')
                    ORDER BY gap_date ASC, created_at_utc ASC
                    """,
                    (str(account),),
                ).fetchall()
            out = []
            for r in rows:
                item = dict(r)
                item["plan"] = json.loads(item.pop("plan_json") or "{}")
                out.append(item)
            return out

    def get_account_recovery_policy(self, account: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            return _read_recovery_policy_row(conn, str(account))

    def set_account_recovery_policy(
        self,
        account: str,
        *,
        enabled: bool,
        actor: str = "mino_cli",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        ts = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO nav_account_recovery_policy (
                    account, auto_recovery_enabled, explicit_override,
                    updated_at_utc, updated_by, reason
                ) VALUES (?, ?, 1, ?, ?, ?)
                ON CONFLICT(account) DO UPDATE SET
                    auto_recovery_enabled = excluded.auto_recovery_enabled,
                    explicit_override = 1,
                    updated_at_utc = excluded.updated_at_utc,
                    updated_by = excluded.updated_by,
                    reason = excluded.reason
                """,
                (str(account), 1 if enabled else 0, ts, str(actor), reason),
            )
            row = conn.execute(
                """
                SELECT coverage_start_date
                FROM nav_account_recovery_policy
                WHERE account = ?
                """,
                (str(account),),
            ).fetchone()
        return {
            "account": str(account),
            "auto_recovery_enabled": bool(enabled),
            "explicit_override": True,
            "coverage_start_date": row["coverage_start_date"] if row is not None else None,
            "updated_at_utc": ts,
            "updated_by": str(actor),
            "reason": reason,
        }

    def get_account_coverage_start_date(self, account: str) -> Optional[str]:
        policy = self.get_account_recovery_policy(account)
        if policy is None:
            return None
        return policy.get("coverage_start_date")

    def set_account_coverage_start_date(
        self,
        account: str,
        coverage_start_date: Optional[str],
        *,
        actor: str = "mino_cli",
        reason: Optional[str] = None,
    ) -> dict[str, Any]:
        normalized_date: Optional[str] = None
        if coverage_start_date is not None:
            normalized_date = validate_strict_iso_date(
                coverage_start_date, field_name="coverage_start_date"
            )
        ts = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO nav_account_recovery_policy (
                    account, auto_recovery_enabled, explicit_override,
                    updated_at_utc, updated_by, reason, coverage_start_date
                ) VALUES (?, 0, 0, ?, ?, ?, ?)
                ON CONFLICT(account) DO UPDATE SET
                    coverage_start_date = excluded.coverage_start_date,
                    updated_at_utc = excluded.updated_at_utc,
                    updated_by = excluded.updated_by,
                    reason = excluded.reason
                """,
                (str(account), ts, str(actor), reason, normalized_date),
            )
            conn.execute(
                "DELETE FROM nav_coverage_snapshots WHERE account = ?",
                (str(account),),
            )
            row = conn.execute(
                """
                SELECT account, auto_recovery_enabled, explicit_override,
                       updated_at_utc, updated_by, reason, coverage_start_date
                FROM nav_account_recovery_policy
                WHERE account = ?
                """,
                (str(account),),
            ).fetchone()
        return {
            "account": str(row["account"]),
            "auto_recovery_enabled": bool(row["auto_recovery_enabled"]),
            "explicit_override": bool(row["explicit_override"]),
            "coverage_start_date": row["coverage_start_date"],
            "updated_at_utc": row["updated_at_utc"],
            "updated_by": row["updated_by"],
            "reason": row["reason"],
        }

    def is_account_auto_recovery_enabled(
        self,
        account: str,
        *,
        config_default: Optional[bool] = None,
    ) -> bool:
        """Local explicit_override is strictly authoritative over config.yaml across restarts."""
        policy = self.get_account_recovery_policy(account)
        if policy is not None and policy.get("explicit_override"):
            return bool(policy["auto_recovery_enabled"])
        if config_default is not None:
            return bool(config_default)
        from src import config

        raw = config.get("nav.auto_recovery.accounts") or {}
        if isinstance(raw, Mapping):
            entry = raw.get(account)
            if isinstance(entry, Mapping):
                return entry.get("enabled") is True
            if isinstance(entry, bool):
                return entry is True
        return False

    def get_nav_schedule_state(self) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT status, user_disabled, user_disabled_at_utc, backend,
                       unit_id, last_error, last_verified_at_utc, details_json
                FROM nav_schedule_state
                WHERE singleton_id = 1
                """
            ).fetchone()
            if row is None:
                return None
            details = {}
            try:
                details = json.loads(row["details_json"] or "{}")
            except (ValueError, TypeError):
                details = {}
            return {
                "status": row["status"],
                "user_disabled": bool(row["user_disabled"]),
                "user_disabled_at_utc": row["user_disabled_at_utc"],
                "backend": row["backend"],
                "unit_id": row["unit_id"],
                "last_error": row["last_error"],
                "last_verified_at_utc": row["last_verified_at_utc"],
                "details": details if isinstance(details, dict) else {},
            }

    def upsert_nav_schedule_state(
        self,
        *,
        status: str,
        user_disabled: bool,
        backend: Optional[str] = None,
        unit_id: Optional[str] = None,
        last_error: Optional[str] = None,
        user_disabled_at_utc: Optional[str] = None,
        details: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        ts = _utc_now()
        existing = self.get_nav_schedule_state()
        disabled_ts = user_disabled_at_utc
        if user_disabled and not disabled_ts:
            disabled_ts = (existing or {}).get("user_disabled_at_utc") or ts
        elif not user_disabled:
            disabled_ts = None
        details_json = json.dumps(dict(details or {}), ensure_ascii=False, sort_keys=True, default=str)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO nav_schedule_state (
                    singleton_id, status, user_disabled, user_disabled_at_utc,
                    backend, unit_id, last_error, last_verified_at_utc, details_json
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(singleton_id) DO UPDATE SET
                    status = excluded.status,
                    user_disabled = excluded.user_disabled,
                    user_disabled_at_utc = excluded.user_disabled_at_utc,
                    backend = excluded.backend,
                    unit_id = excluded.unit_id,
                    last_error = excluded.last_error,
                    last_verified_at_utc = excluded.last_verified_at_utc,
                    details_json = excluded.details_json
                """,
                (
                    str(status),
                    1 if user_disabled else 0,
                    disabled_ts,
                    backend,
                    unit_id,
                    last_error,
                    ts,
                    details_json,
                ),
            )
        return self.get_nav_schedule_state() or {}

    def get_nav_coverage_snapshot(self, account: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT account, as_of_date, nav_write_seq, ledger_latest_id,
                       open_intent_count, latest_final_date, overall_status,
                       payload_json, updated_at_utc
                FROM nav_coverage_snapshots
                WHERE account = ?
                """,
                (str(account),),
            ).fetchone()
            if row is None:
                return None
            return {
                "account": str(row["account"]),
                "as_of_date": str(row["as_of_date"]),
                "nav_write_seq": row["nav_write_seq"],
                "ledger_latest_id": int(row["ledger_latest_id"] or 0),
                "open_intent_count": int(row["open_intent_count"] or 0),
                "latest_final_date": row["latest_final_date"],
                "overall_status": str(row["overall_status"]),
                "payload": json.loads(row["payload_json"] or "{}"),
                "updated_at_utc": row["updated_at_utc"],
            }

    def save_nav_coverage_snapshot(
        self,
        *,
        account: str,
        as_of_date: str,
        nav_write_seq: Optional[str],
        ledger_latest_id: int,
        open_intent_count: int,
        latest_final_date: Optional[str],
        overall_status: str,
        payload: Mapping[str, Any],
    ) -> None:
        ts = _utc_now()
        payload_json = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, default=str)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO nav_coverage_snapshots (
                    account, as_of_date, nav_write_seq, ledger_latest_id,
                    open_intent_count, latest_final_date, overall_status,
                    payload_json, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account) DO UPDATE SET
                    as_of_date = excluded.as_of_date,
                    nav_write_seq = excluded.nav_write_seq,
                    ledger_latest_id = excluded.ledger_latest_id,
                    open_intent_count = excluded.open_intent_count,
                    latest_final_date = excluded.latest_final_date,
                    overall_status = excluded.overall_status,
                    payload_json = excluded.payload_json,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (
                    str(account),
                    str(as_of_date),
                    nav_write_seq,
                    int(ledger_latest_id),
                    int(open_intent_count),
                    latest_final_date,
                    str(overall_status),
                    payload_json,
                    ts,
                ),
            )
