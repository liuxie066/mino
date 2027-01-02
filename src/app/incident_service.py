"""Strictly read-only runtime incident aggregator over existing Mino state stores."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable, Iterator, Mapping, Optional

from src import config
from src.app.nav_history_receipt_service import _BLOCKING_STATUSES as NAV_BLOCKING_STATUSES
from src.app.operation_state._base import OperationStateBase
from src.app.business_calendar_service import CALENDAR_FAILURE_REASONS
from src.app.quality.nav_freshness import (
    load_offline_nav_calendar,
    reevaluate_artifact_nav_dataset,
)
from src.domain.incidents import (
    DEFAULT_INCIDENTS_LIMIT,
    DEFAULT_INSTANCE_ID,
    IncidentCandidate,
    aggregate_and_slice_incidents,
    compute_incident_fingerprint,
    contains_non_finite_float,
    isolate_account_scope_key,
    normalize_timestamp_to_utc,
    sanitize_account,
    sanitize_app_version,
    sanitize_error_reason,
    sanitize_instance_id,
    sanitize_reason_code,
    sanitize_request_id,
    sanitize_scan_scope,
    utc_day_start,
)
from src.domain.quality_artifact import read_quality_artifact
from src.version import get_app_version


_LISTENER_FAULT_THRESHOLD = timedelta(seconds=180)
_LEASE_EXPIRED_THRESHOLD = timedelta(minutes=5)
_APPLYING_STUCK_THRESHOLD = timedelta(minutes=5)
_COMPENSATION_RUNNING_STUCK_THRESHOLD = timedelta(minutes=10)
_REFRESH_RUNNING_STUCK_THRESHOLD = timedelta(minutes=15)
_SCAN_RUNNING_STUCK_THRESHOLD = timedelta(minutes=15)

_NORMAL_NAV_STATUSES = frozenset({
    "ok",
    "completed",
    "recorded",
    "written",
    "skipped_existing_nav",
    "skipped_non_business_day",
    "skipped_no_accounts",
    "skipped_account_disabled",
})

_SYNC_FAILURE_REASON_CODES = frozenset({
    "PM_SYNC_WINDOW_FAILED",
    "PM_OPEND_EVIDENCE_INCOMPLETE",
    "FUTU_SYNC_INCOMPLETE",
    "FUTU_SNAPSHOT_INCOMPLETE",
})

_FRESHNESS_FAILURE_REASON_CODES = frozenset({
    "SYNC_RECEIPT_STALE",
    "SYNC_RECEIPT_CLOCK_SKEW",
    "SYNC_RECEIPT_MISSING_OR_INVALID_TIME",
    "NAV_EVIDENCE_STALE",
    "NAV_EVIDENCE_CLOCK_SKEW",
    "NAV_CALENDAR_CONFIG_INVALID",
})

_NAV_VALUATION_DATASET_IDS = frozenset({"pm.prices", "pm.fx", "pm.nav"})

_FUTURE_CLOCK_SKEW_TOLERANCE = timedelta(minutes=5)

_NAV_EVIDENCE_DATE_RE = re.compile(r"^pm-nav-.+-(\d{4}-\d{2}-\d{2})$")
_NON_STABLE_EVIDENCE_KINDS = frozenset({"nav-details", "nav-duplicate-audit", "account-mapping"})


def _readback_quality_status(account: Optional[str]) -> str:
    safe_acc = sanitize_account(account)
    if safe_acc:
        return f"mino quality status --account {safe_acc} --json"
    return "mino quality status --all --json"


_SAFE_NAV_UPSTREAM_CATEGORIES = frozenset({
    "option_calendar_unavailable",
    "option_close_unavailable",
    "option_market_session_not_closed",
    "option_fx_stale",
    "trading_calendar_unavailable",
})
_SAFE_NAV_MARKETS = frozenset({"CN", "HK", "US"})


def _nav_item_error_reason(
    item: Mapping[str, Any],
    raw_reason: Any,
) -> Optional[str]:
    """Preserve allowlisted upstream option/calendar root cause ahead of downstream missing-price text."""
    coerced = _coerce_raw_error_reason(raw_reason, container=item)
    if contains_non_finite_float(item):
        return None
    failure = item.get("failure")
    if not isinstance(failure, Mapping):
        return coerced
    first_cat = failure.get("first_error_category")
    final_cat = failure.get("final_error_category")
    if (
        not isinstance(first_cat, str)
        or first_cat not in _SAFE_NAV_UPSTREAM_CATEGORIES
        or final_cat != "missing_snapshot_price"
    ):
        return coerced
    if isinstance(coerced, str) and coerced.startswith(first_cat):
        return coerced
    parts = [first_cat]
    first_market = failure.get("first_error_market")
    if isinstance(first_market, str) and first_market in _SAFE_NAV_MARKETS:
        parts.append(f"market={first_market}")
    first_reason = failure.get("first_error_reason")
    if isinstance(first_reason, str) and first_reason in CALENDAR_FAILURE_REASONS:
        parts.append(f"reason={first_reason}")
    missing_count = failure.get("missing_price_count")
    if isinstance(missing_count, int) and not isinstance(missing_count, bool) and missing_count > 0:
        parts.append(f"missing_prices={missing_count}")
    prefix = " ".join(parts)
    if coerced:
        return f"{prefix}; downstream: {coerced}"
    return prefix


def _coerce_raw_error_reason(value: Any, *, container: Any = None) -> Optional[str]:
    """Sanitize structured JSON dict/list errors directly instead of stringifying them first.

    If the enclosing parsed JSON container contains non-finite floats (NaN/Infinity/-Infinity),
    suppress ``error_reason`` (fail closed) while preserving the incident fault detection signal.
    """
    if container is not None and contains_non_finite_float(container):
        return None
    if value in (None, ""):
        return None
    if isinstance(value, (Mapping, list)):
        return sanitize_error_reason(value)
    return str(value)


def _readback_nav_duplicates(account: Optional[str]) -> str:
    safe_acc = sanitize_account(account)
    if safe_acc:
        return f"mino admin job nav-duplicates --account {safe_acc} --json"
    return "mino admin job nav-duplicates --json"


def _readback_holding_cases(account: Optional[str]) -> str:
    safe_acc = sanitize_account(account)
    if safe_acc:
        return f"mino admin audit holdings cases --account {safe_acc} --json"
    return "mino admin audit holdings cases --json"


def _readback_cash_flow_effects(account: Optional[str], *, use_admin_audit: bool = False) -> str:
    safe_acc = sanitize_account(account)
    if use_admin_audit:
        if safe_acc:
            return f"mino admin audit cash-flow effects list --account {safe_acc} --json"
        return "mino admin audit cash-flow effects list --all --json"
    if safe_acc:
        return f"mino cash-flow effect list --account {safe_acc} --json"
    return "mino admin audit cash-flow effects list --all --json"


def _readback_sync_status(account: Optional[str], request_id: Optional[str]) -> str:
    safe_acc = sanitize_account(account)
    safe_req = sanitize_request_id(request_id)
    if safe_acc and safe_req:
        return f"mino sync status --account {safe_acc} --request-id {safe_req} --json"
    return _readback_quality_status(safe_acc)


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}


def _file_mtime_utc(path: Path, fallback_now_utc: datetime) -> datetime:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    except OSError:
        return utc_day_start(fallback_now_utc)


def _resolve_relative_path(raw_value: Any, *, base_dir: Path, default_name: str) -> Path:
    if raw_value in (None, ""):
        return base_dir / default_name
    path = Path(str(raw_value)).expanduser()
    return path if path.is_absolute() else (base_dir / path)


@contextmanager
def _open_sqlite_readonly(path: Path) -> Iterator[Optional[sqlite3.Connection]]:
    """Open SQLite strictly read-only with WAL fallback and guaranteed close in finally."""
    if not path.is_file():
        yield None
        return
    resolved = path.resolve()
    uri_base = resolved.as_uri()
    conn: Optional[sqlite3.Connection] = None
    try:
        try:
            conn = sqlite3.connect(f"{uri_base}?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        except sqlite3.OperationalError:
            if conn is not None:
                conn.close()
                conn = None
            wal = Path(f"{resolved}-wal")
            shm = Path(f"{resolved}-shm")
            if wal.exists() or shm.exists():
                raise
            conn = sqlite3.connect(f"{uri_base}?mode=ro&immutable=1", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        yield conn
    finally:
        if conn is not None:
            conn.close()


class IncidentService:
    """Read-only collector and incremental cursor facade for Mino runtime incidents.

    Lifecycle ``resolved`` emission boundaries (strictly read-only over existing state):
    - Supports ``resolved`` transitions (returned when ``include_resolved=True``):
      ``futu_refresh_inbox`` (completed with ``success=true`` and ``attempt_count >= 2``),
      ``nav_receipt_outbox`` (failed then succeeded for the same ``(scope_key, nav_date)``),
      ``operation_receipt_outbox`` (``futu_listener_fault`` paired with ``-recovered`` row
      when Feishu notifications are enabled and the fault alert was sent),
      ``holding_event_inbox`` / ``cash_flow_event_inbox`` (processed with ``attempt_count >= 2``),
      ``cash_flow_scan_runs`` (failed then completed/succeeded for the same scope),
      ``compensation_tasks.jsonl`` (unresolved task transitioned to ``resolved``).
    - Point-in-time active-only sources (no recovery history persisted on disk):
      ``futu_sync_receipts/<acc>/latest.json``, ``quality/status.v1.json``,
      ``holding_reconciliation_cases``, ``holding_change_monitor``,
      ``cash_flow_effects`` rows, and ``futu_deal_listener`` when notifications are
      disabled or an unsent alert row was withdrawn.
    """

    def __init__(
        self,
        *,
        data_dir: Optional[str | Path] = None,
        instance_id: Optional[str] = None,
        app_version: Optional[str] = None,
        now_utc_factory: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._explicit_data_dir = Path(data_dir).expanduser() if data_dir is not None else None
        self._explicit_instance_id = instance_id
        self._explicit_app_version = app_version
        self.now_utc_factory = now_utc_factory or (lambda: datetime.now(UTC))

    def _resolve_app_version(self) -> str:
        if self._explicit_app_version is not None:
            return sanitize_app_version(self._explicit_app_version)
        return sanitize_app_version(get_app_version())

    def _data_dir(self) -> Path:
        if self._explicit_data_dir is not None:
            return self._explicit_data_dir
        return config.peek_data_dir()

    def _operation_state_db_path(self, data_dir: Path) -> Path:
        return OperationStateBase.resolve_db_path_read_only(data_dir=data_dir)

    def _cash_flow_effects_db_path(self, data_dir: Path) -> Path:
        configured = config.get("cash_flow.effects.db_path")
        return _resolve_relative_path(configured, base_dir=data_dir, default_name="cash_flow_effects.sqlite3")

    def _portfolio_db_path(self, data_dir: Path) -> Path:
        configured = config.get("storage.sqlite.path")
        if configured not in (None, ""):
            # Match config.get_sqlite_db_path(): relative storage.sqlite.path resolves against project root.
            return config.get_sqlite_db_path()
        return data_dir / "portfolio.sqlite3"

    def _has_divergent_runtime_override(self, data_dir: Path) -> bool:
        """Detect custom per-store or divergent env overrides that a bare `mino ...` command cannot inherit."""
        for env_key in (
            "MINO_OPERATION_STATE_DB_PATH",
            "PM_OPERATION_STATE_DB_PATH",
            "MINO_CASH_FLOW_EFFECTS_DB_PATH",
            "PM_CASH_FLOW_EFFECTS_DB_PATH",
            "MINO_SQLITE_DB_PATH",
            "PM_SQLITE_DB_PATH",
        ):
            if os.environ.get(env_key):
                return True
        env_data_dir = os.environ.get("MINO_DATA_DIR") or os.environ.get("PM_DATA_DIR")
        if env_data_dir:
            env_path = Path(str(env_data_dir)).expanduser()
            if not env_path.is_absolute():
                env_path = config._PROJECT_ROOT / env_path
            file_dir, found = config._get_from_file("data.dir", None)
            if found and file_dir not in (None, ""):
                baseline_path = Path(str(file_dir)).expanduser()
                if not baseline_path.is_absolute():
                    baseline_path = config._PROJECT_ROOT / baseline_path
            elif os.environ.get(config.DEFAULT_DATA_DIR_ENV):
                baseline_path = Path(os.environ[config.DEFAULT_DATA_DIR_ENV]).expanduser()
                if not baseline_path.is_absolute():
                    baseline_path = config._PROJECT_ROOT / baseline_path
            else:
                baseline_path = config.default_data_dir()
            try:
                if env_path.resolve() != baseline_path.resolve():
                    return True
            except OSError:
                if env_path != baseline_path:
                    return True
        return False

    def _resolve_instance_id(self, quality_artifact: Optional[Mapping[str, Any]]) -> str:
        # Priority 1: explicit constructor argument
        explicit = sanitize_instance_id(self._explicit_instance_id)
        if explicit:
            return explicit
        # Priority 2: explicitly configured quality.instance_id (non-default source)
        cfg_val, cfg_source = config.get_with_source("quality.instance_id", None)
        if cfg_source != "default":
            safe_cfg = sanitize_instance_id(cfg_val)
            if safe_cfg:
                return safe_cfg
        # Priority 3: quality/status.v1.json producer.instance_id
        if isinstance(quality_artifact, Mapping):
            producer = quality_artifact.get("producer")
            if isinstance(producer, Mapping):
                safe_prod = sanitize_instance_id(producer.get("instance_id"))
                if safe_prod:
                    return safe_prod
        # Priority 4: canonical fallback
        return DEFAULT_INSTANCE_ID

    def _record_unreadable(
        self,
        *,
        source_name: str,
        path: Path,
        now_utc: datetime,
        candidates: list[IncidentCandidate],
        warnings: list[dict[str, str]],
    ) -> None:
        warnings.append({
            "code": "STORAGE_STATE_UNREADABLE",
            "source": source_name,
            "message": f"Local {source_name} state file is unreadable.",
        })
        ts = _file_mtime_utc(path, now_utc)
        candidates.append(
            IncidentCandidate(
                category="storage_read",
                error_code="STORAGE_STATE_UNREADABLE",
                scope_key=source_name,
                severity="high",
                occurred_at_utc=ts,
                first_seen_at_utc=ts,
                source=f"storage.{source_name}",
                account=None,
                summary=f"Local {source_name} state file is unreadable or corrupt.",
                suggested_readback_cmd="mino admin config doctor --json",
                error_reason=f"local {source_name} state file is unreadable or corrupt",
            )
        )

    def list_incidents(
        self,
        *,
        since: Optional[str] = None,
        limit: int = DEFAULT_INCIDENTS_LIMIT,
        include_resolved: bool = False,
    ) -> dict[str, Any]:
        """Collect, deduplicate, filter, and return redacted runtime incidents (strictly read-only)."""
        now_utc = self.now_utc_factory()
        now_utc = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)

        data_dir = self._data_dir()
        candidates: list[IncidentCandidate] = []
        warnings: list[dict[str, str]] = []
        if self._has_divergent_runtime_override(data_dir):
            warnings.append({
                "code": "READBACK_REQUIRES_SAME_INSTANCE_ENV",
                "source": "incidents",
                "message": (
                    "Custom runtime storage or database path override is active; run "
                    "suggested_readback_cmd with the same instance environment variables "
                    "or --config/--data-dir/--db-path flags to query the same state store."
                ),
            })

        # 1. Read futu_sync_receipts first so we know which accounts have failed sync receipts for dedup.
        failed_sync_accounts: dict[str, tuple[str, datetime]] = {}
        self._collect_futu_sync_receipts(
            data_dir / "futu_sync_receipts",
            now_utc=now_utc,
            candidates=candidates,
            warnings=warnings,
            failed_sync_accounts=failed_sync_accounts,
        )

        # 2. Read quality/status.v1.json (pure read-only, anti-15m-drift anchored).
        quality_artifact = self._collect_quality_artifact(
            data_dir / "quality" / "status.v1.json",
            portfolio_db_path=self._portfolio_db_path(data_dir),
            now_utc=now_utc,
            candidates=candidates,
            warnings=warnings,
            failed_sync_accounts=failed_sync_accounts,
        )

        # 3. Read mino_operation_state.sqlite3 (strictly read-only, zero create).
        op_db_path = self._operation_state_db_path(data_dir)
        self._collect_operation_state(
            op_db_path,
            now_utc=now_utc,
            candidates=candidates,
            warnings=warnings,
        )

        # 4. Read cash_flow_effects.sqlite3 (strictly read-only, respects cash_flow.effects.db_path).
        effects_db_path = self._cash_flow_effects_db_path(data_dir)
        self._collect_cash_flow_effects(
            effects_db_path,
            now_utc=now_utc,
            candidates=candidates,
            warnings=warnings,
        )

        # 5. Read compensation_tasks.jsonl (pure read-only, zero process_lock).
        self._collect_compensation_tasks(
            data_dir / "compensation_tasks.jsonl",
            now_utc=now_utc,
            candidates=candidates,
            warnings=warnings,
        )

        instance = self._resolve_instance_id(quality_artifact)
        app_version = self._resolve_app_version()
        payload = aggregate_and_slice_incidents(
            candidates,
            instance=instance,
            app_version=app_version,
            since_cursor=since,
            limit=limit,
            include_resolved=bool(include_resolved),
        )
        payload["warnings"] = warnings
        return payload

    # ---------- Source 1: futu_sync_receipts/<acc>/latest.json ----------

    def _collect_futu_sync_receipts(
        self,
        receipts_root: Path,
        *,
        now_utc: datetime,
        candidates: list[IncidentCandidate],
        warnings: list[dict[str, str]],
        failed_sync_accounts: dict[str, tuple[str, datetime]],
    ) -> None:
        if not receipts_root.is_dir():
            return
        try:
            children = sorted(receipts_root.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for child in children:
            if not child.is_dir():
                continue
            latest_path = child / "latest.json"
            if not latest_path.is_file():
                continue
            safe_acc = sanitize_account(child.name)
            try:
                receipt = json.loads(latest_path.read_text(encoding="utf-8"))
                if not isinstance(receipt, dict):
                    raise ValueError("receipt root must be an object")
            except Exception:
                self._record_unreadable(
                    source_name=f"futu_sync_receipt_{safe_acc or 'unknown'}",
                    path=latest_path,
                    now_utc=now_utc,
                    candidates=candidates,
                    warnings=warnings,
                )
                continue

            partial_write = bool(receipt.get("partial_write_possible"))
            reconciliation = receipt.get("reconciliation") if isinstance(receipt.get("reconciliation"), Mapping) else {}
            recon_status = str(reconciliation.get("status") or "").strip().lower()
            is_failed = (
                receipt.get("success") is False
                or partial_write
                or recon_status in {"untrusted", "failed"}
            )
            if not is_failed:
                continue

            meta = receipt.get("source_metadata") if isinstance(receipt.get("source_metadata"), Mapping) else {}
            max_allowed_ts = now_utc + _FUTURE_CLOCK_SKEW_TOLERANCE

            def _non_future(val: Any) -> Optional[datetime]:
                parsed = normalize_timestamp_to_utc(val)
                if parsed is not None and parsed <= max_allowed_ts:
                    return parsed
                return None

            ts = (
                _non_future(meta.get("observed_at_utc"))
                or _non_future(receipt.get("completed_at_utc"))
                or _non_future(receipt.get("recorded_at_utc"))
                or min(_file_mtime_utc(latest_path, now_utc), now_utc)
            )
            error_code = "FUTU_SYNC_PARTIAL_WRITE" if partial_write else "FUTU_SYNC_FAILED"
            severity = "critical" if partial_write else "high"
            scope = safe_acc or "unknown"
            failed_sync_accounts[scope] = (error_code, ts)
            label = f"account {safe_acc}" if safe_acc else "an account"
            summary = (
                f"Futu sync reported possible partial write for {label}."
                if partial_write
                else f"Latest Futu sync failed or failed reconciliation for {label}."
            )
            raw_reason = (
                receipt.get("error")
                or reconciliation.get("reason")
                or reconciliation.get("error")
                or receipt.get("message")
                or reconciliation.get("message")
            )
            candidates.append(
                IncidentCandidate(
                    category="futu_sync",
                    error_code=error_code,
                    scope_key=scope,
                    severity=severity,
                    occurred_at_utc=ts,
                    first_seen_at_utc=ts,
                    source="futu_sync_receipts.latest",
                    account=safe_acc,
                    summary=summary,
                    suggested_readback_cmd=_readback_quality_status(safe_acc),
                    error_reason=_coerce_raw_error_reason(raw_reason, container=receipt),
                )
            )

    # ---------- Source 2: quality/status.v1.json ----------

    def _query_nav_history_duplicate_timestamp(
        self,
        portfolio_db_path: Path,
        account: Optional[str],
    ) -> Optional[datetime]:
        if not account or not portfolio_db_path.is_file():
            return None
        try:
            with _open_sqlite_readonly(portfolio_db_path) as conn:
                if conn is None or not _table_exists(conn, "nav_history"):
                    return None
                row = conn.execute(
                    """
                    SELECT MAX(updated_at_utc) AS max_ts
                    FROM nav_history
                    WHERE account = ?
                      AND (account, date) IN (
                          SELECT account, date
                          FROM nav_history
                          WHERE account = ?
                          GROUP BY account, date
                          HAVING COUNT(*) > 1
                      )
                    """,
                    (account, account),
                ).fetchone()
                if row and row["max_ts"]:
                    return normalize_timestamp_to_utc(row["max_ts"])
        except Exception:
            return None
        return None

    def _collect_quality_artifact(
        self,
        artifact_path: Path,
        *,
        portfolio_db_path: Path,
        now_utc: datetime,
        candidates: list[IncidentCandidate],
        warnings: list[dict[str, str]],
        failed_sync_accounts: Mapping[str, tuple[str, datetime]],
    ) -> Optional[dict[str, Any]]:
        if not artifact_path.is_file():
            return None
        try:
            payload = read_quality_artifact(artifact_path)
            if not isinstance(payload, dict):
                raise ValueError("quality artifact must be a JSON object")
        except Exception:
            self._record_unreadable(
                source_name="quality_artifact",
                path=artifact_path,
                now_utc=now_utc,
                candidates=candidates,
                warnings=warnings,
            )
            return None

        max_allowed_ts = now_utc + _FUTURE_CLOCK_SKEW_TOLERANCE
        artifact_obs_raw = str(payload.get("observed_at_utc") or "").strip()
        raw_artifact_obs_dt = normalize_timestamp_to_utc(artifact_obs_raw)
        artifact_obs_dt = raw_artifact_obs_dt or _file_mtime_utc(artifact_path, now_utc)
        artifact_day_anchor = utc_day_start(min(artifact_obs_dt, now_utc))

        runtime = payload.get("runtime") if isinstance(payload.get("runtime"), Mapping) else {}
        checks = runtime.get("checks") if isinstance(runtime.get("checks"), list) else []
        datasets = payload.get("datasets") if isinstance(payload.get("datasets"), list) else []
        payload_has_non_finite = contains_non_finite_float(payload)

        def _non_future_ts(value: Any) -> Optional[datetime]:
            parsed = normalize_timestamp_to_utc(value)
            if parsed is not None and parsed <= max_allowed_ts:
                return parsed
            return None

        # Build per-account expected_by_utc lookup (RT-PM-002.expected + pm.futu_snapshot.freshness).
        expected_by_account: dict[str, datetime] = {}
        for check in checks:
            if not isinstance(check, Mapping):
                continue
            scope = check.get("scope") if isinstance(check.get("scope"), Mapping) else {}
            acc = sanitize_account(scope.get("account"))
            expected = check.get("expected") if isinstance(check.get("expected"), Mapping) else {}
            exp_dt = _non_future_ts(expected.get("expected_by_utc"))
            if acc and exp_dt is not None:
                expected_by_account.setdefault(acc, exp_dt)
        for ds in datasets:
            if not isinstance(ds, Mapping):
                continue
            if str(ds.get("dataset_id") or "").strip() in _NAV_VALUATION_DATASET_IDS:
                continue
            scope = ds.get("scope") if isinstance(ds.get("scope"), Mapping) else {}
            acc = sanitize_account(scope.get("account"))
            freshness = ds.get("freshness") if isinstance(ds.get("freshness"), Mapping) else {}
            exp_dt = _non_future_ts(freshness.get("expected_by_utc"))
            if acc and exp_dt is not None:
                expected_by_account.setdefault(acc, exp_dt)

        def _stable_receipt_evidence_ts(evidence_refs: Any) -> Optional[datetime]:
            if not isinstance(evidence_refs, list):
                return None
            for ref in evidence_refs:
                if not isinstance(ref, Mapping):
                    continue
                kind = str(ref.get("kind") or "").strip()
                if kind in _NON_STABLE_EVIDENCE_KINDS:
                    continue
                if kind == "futu-sync-receipt":
                    raw_ts = str(ref.get("observed_at_utc") or "").strip()
                    ts_dt = normalize_timestamp_to_utc(raw_ts)
                    if ts_dt is not None and ts_dt != artifact_obs_dt and ts_dt <= max_allowed_ts:
                        return ts_dt
            return None

        # A. Runtime checks (status == "fail")
        for check in checks:
            if not isinstance(check, Mapping):
                continue
            if str(check.get("status") or "").strip().lower() != "fail":
                continue
            scope = check.get("scope") if isinstance(check.get("scope"), Mapping) else {}
            safe_acc = sanitize_account(scope.get("account"))
            scope_key = safe_acc or "global"
            reason_code = sanitize_reason_code(check.get("reason_code"), fallback="QUALITY_CHECK_FAILED")
            expected = check.get("expected") if isinstance(check.get("expected"), Mapping) else {}
            check_exp = _non_future_ts(expected.get("expected_by_utc"))

            sync_info = failed_sync_accounts.get(scope_key)
            if reason_code in _FRESHNESS_FAILURE_REASON_CODES:
                ts = (
                    check_exp
                    or (expected_by_account.get(safe_acc) if safe_acc else None)
                    or artifact_day_anchor
                )
            else:
                ts = (
                    _stable_receipt_evidence_ts(check.get("evidence_refs"))
                    or (sync_info[1] if (reason_code in _SYNC_FAILURE_REASON_CODES and sync_info is not None) else None)
                    or check_exp
                    or (expected_by_account.get(safe_acc) if safe_acc else None)
                    or artifact_day_anchor
                )

            merge_sync = reason_code in _SYNC_FAILURE_REASON_CODES and sync_info is not None
            if merge_sync:
                error_code = sync_info[0]
                category = "futu_sync"
                severity = "critical" if error_code == "FUTU_SYNC_PARTIAL_WRITE" else "high"
                fp_override = compute_incident_fingerprint(
                    "futu_sync",
                    error_code,
                    isolate_account_scope_key(scope_key, safe_acc),
                    case_sensitive_scope=safe_acc is not None,
                )
                label = f"account {safe_acc}" if safe_acc else "an account"
                summary = (
                    f"Futu sync reported possible partial write for {label}."
                    if error_code == "FUTU_SYNC_PARTIAL_WRITE"
                    else f"Latest Futu sync failed or failed reconciliation for {label}."
                )
            else:
                error_code = reason_code
                category = "quality_runtime"
                severity = "high"
                fp_override = None
                label = f"account {safe_acc}" if safe_acc else "global scope"
                summary = f"Quality runtime check failed for {label} ({error_code})."

            raw_check_reason = check.get("message") or reason_code
            candidates.append(
                IncidentCandidate(
                    category=category,
                    error_code=error_code,
                    scope_key=scope_key,
                    severity=severity,
                    occurred_at_utc=ts,
                    first_seen_at_utc=ts,
                    source="quality.runtime_checks",
                    account=safe_acc,
                    summary=summary,
                    suggested_readback_cmd=_readback_quality_status(safe_acc),
                    fingerprint_override=fp_override,
                    error_reason=None if payload_has_non_finite else _coerce_raw_error_reason(raw_check_reason),
                )
            )

        # B. Datasets (status in {"untrusted", "unavailable"}) — never read incidents[].status
        # Pure-local static-calendar re-evaluation of pm.nav datasets so legacy artifacts
        # cannot emit false NAV_EVIDENCE_STALE, hide stale single-market misses, or bypass
        # out-of-coverage NAV_CALENDAR_CONFIG_INVALID before the first post-upgrade refresh.
        offline_nav_cal = load_offline_nav_calendar()
        artifact_obs_raw = payload.get("observed_at_utc") or payload.get("generated_at")
        siblings_by_account: dict[str, list[Mapping[str, Any]]] = {}
        for ds_item in datasets:
            if not isinstance(ds_item, Mapping):
                continue
            ds_scope = ds_item.get("scope") if isinstance(ds_item.get("scope"), Mapping) else {}
            ds_acc = str(ds_scope.get("account") or "").strip()
            siblings_by_account.setdefault(ds_acc, []).append(ds_item)

        effective_datasets: list[Any] = []
        for ds_item in datasets:
            if isinstance(ds_item, Mapping) and str(ds_item.get("dataset_id") or "").strip() == "pm.nav":
                ds_scope = ds_item.get("scope") if isinstance(ds_item.get("scope"), Mapping) else {}
                ds_acc = str(ds_scope.get("account") or "").strip()
                sibs = [
                    other
                    for other in siblings_by_account.get(ds_acc, ())
                    if other is not ds_item
                ]
                reeval = reevaluate_artifact_nav_dataset(
                    ds_item,
                    artifact_observed_at=artifact_obs_raw,
                    sibling_datasets=sibs,
                    calendar=offline_nav_cal,
                )
                effective_datasets.append(reeval.dataset)
            else:
                effective_datasets.append(ds_item)

        for ds in effective_datasets:
            if not isinstance(ds, Mapping):
                continue
            ds_status = str(ds.get("status") or "").strip().lower()
            if ds_status not in {"untrusted", "unavailable"}:
                continue
            ds_id = str(ds.get("dataset_id") or "").strip()
            scope = ds.get("scope") if isinstance(ds.get("scope"), Mapping) else {}
            safe_acc = sanitize_account(scope.get("account"))
            scope_key = safe_acc or "global"
            reason_list = ds.get("reason_codes") if isinstance(ds.get("reason_codes"), list) else []
            raw_reason = reason_list[0] if reason_list else None
            reason_code = sanitize_reason_code(raw_reason, fallback="QUALITY_DATASET_UNHEALTHY")

            blocked = set(str(c) for c in (ds.get("blocked_consumers") or ()))
            if blocked and blocked.issubset({"cost_report", "pnl_report"}):
                severity = "medium"
            else:
                severity = "high"

            freshness = ds.get("freshness") if isinstance(ds.get("freshness"), Mapping) else {}
            ds_exp = _non_future_ts(freshness.get("expected_by_utc"))
            as_of_dt = normalize_timestamp_to_utc(ds.get("as_of_utc"))
            receipt_ev_ts = _stable_receipt_evidence_ts(ds.get("evidence_refs"))

            sync_info = failed_sync_accounts.get(scope_key)
            if ds_id == "pm.nav_history":
                ts = (
                    self._query_nav_history_duplicate_timestamp(portfolio_db_path, safe_acc)
                    or artifact_day_anchor
                )
            elif ds_id in _NAV_VALUATION_DATASET_IDS:
                freshness_status = str(freshness.get("status") or "").strip().lower()
                if reason_code in _FRESHNESS_FAILURE_REASON_CODES or (
                    freshness_status == "stale" and ds_exp is not None
                ):
                    ts = ds_exp or artifact_day_anchor
                else:
                    nav_date_anchor: Optional[datetime] = None
                    for ref in (ds.get("evidence_refs") or ()):
                        if isinstance(ref, Mapping):
                            match = _NAV_EVIDENCE_DATE_RE.fullmatch(str(ref.get("evidence_id") or "").strip())
                            if match:
                                nav_date_anchor = normalize_timestamp_to_utc(f"{match.group(1)}T00:00:00Z")
                                break
                    if as_of_dt is not None and as_of_dt != artifact_obs_dt and as_of_dt <= max_allowed_ts:
                        ts = as_of_dt
                    elif nav_date_anchor is not None:
                        ts = nav_date_anchor
                    elif ds_exp is not None:
                        ts = ds_exp
                    else:
                        ts = artifact_day_anchor
            elif reason_code in _FRESHNESS_FAILURE_REASON_CODES:
                ts = (
                    ds_exp
                    or (expected_by_account.get(safe_acc) if safe_acc else None)
                    or artifact_day_anchor
                )
            else:
                # Sync / snapshot / mapping / replica datasets
                ts = (
                    receipt_ev_ts
                    or (sync_info[1] if (reason_code in _SYNC_FAILURE_REASON_CODES and sync_info is not None) else None)
                    or ds_exp
                    or (expected_by_account.get(safe_acc) if safe_acc else None)
                    or artifact_day_anchor
                )

            merge_sync = reason_code in _SYNC_FAILURE_REASON_CODES and sync_info is not None
            if merge_sync:
                error_code = sync_info[0]
                category = "futu_sync"
                severity = "critical" if error_code == "FUTU_SYNC_PARTIAL_WRITE" else severity
                fp_override = compute_incident_fingerprint(
                    "futu_sync",
                    error_code,
                    isolate_account_scope_key(scope_key, safe_acc),
                    case_sensitive_scope=safe_acc is not None,
                )
                label = f"account {safe_acc}" if safe_acc else "an account"
                summary = (
                    f"Futu sync reported possible partial write for {label}."
                    if error_code == "FUTU_SYNC_PARTIAL_WRITE"
                    else f"Latest Futu sync failed or failed reconciliation for {label}."
                )
                readback = _readback_quality_status(safe_acc)
            else:
                error_code = reason_code
                category = "quality"
                fp_override = None
                label = f"account {safe_acc}" if safe_acc else "global scope"
                summary = f"Data quality gate unhealthy for {label} ({error_code})."
                readback = (
                    _readback_nav_duplicates(safe_acc)
                    if ds_id == "pm.nav_history" and config.get_storage_backend() == "sqlite"
                    else _readback_quality_status(safe_acc)
                )

            ds_checks = ds.get("checks") if isinstance(ds.get("checks"), list) else []
            first_ds_msg = (
                ds_checks[0].get("message")
                if ds_checks and isinstance(ds_checks[0], Mapping)
                else None
            )
            raw_ds_reason = first_ds_msg or reason_code
            candidates.append(
                IncidentCandidate(
                    category=category,
                    error_code=error_code,
                    scope_key=scope_key,
                    severity=severity,
                    occurred_at_utc=ts,
                    first_seen_at_utc=ts,
                    source="quality.datasets",
                    account=safe_acc,
                    summary=summary,
                    suggested_readback_cmd=readback,
                    fingerprint_override=fp_override,
                    error_reason=None if payload_has_non_finite else _coerce_raw_error_reason(raw_ds_reason),
                )
            )
        return payload

    # ---------- Source 3: mino_operation_state.sqlite3 ----------

    def _collect_operation_state(
        self,
        db_path: Path,
        *,
        now_utc: datetime,
        candidates: list[IncidentCandidate],
        warnings: list[dict[str, str]],
    ) -> None:
        if not db_path.is_file():
            legacy_db = db_path.parent / "pm_operation_state.sqlite3"
            if db_path.name == "mino_operation_state.sqlite3" and legacy_db.is_file():
                warnings.append({
                    "code": "LEGACY_MIGRATION_REQUIRED",
                    "source": "operation_state",
                    "message": "Legacy operation state database detected without migrated Mino database.",
                })
            return

        try:
            with _open_sqlite_readonly(db_path) as conn:
                if conn is None:
                    return
                healthy_listener_accounts = self._collect_futu_deal_listener(
                    conn, now_utc=now_utc, candidates=candidates
                )
                self._collect_operation_receipt_outbox(
                    conn,
                    now_utc=now_utc,
                    candidates=candidates,
                    healthy_listener_accounts=healthy_listener_accounts,
                )
                self._collect_futu_refresh_inbox(conn, now_utc=now_utc, candidates=candidates)
                self._collect_nav_receipt_outbox(conn, now_utc=now_utc, candidates=candidates)
                self._collect_event_inbox(
                    conn,
                    table="holding_event_inbox",
                    inbox_kind="holding_event",
                    failed_code="HOLDING_EVENT_FAILED",
                    claim_expired_code="HOLDING_EVENT_CLAIM_EXPIRED",
                    now_utc=now_utc,
                    candidates=candidates,
                )
                self._collect_event_inbox(
                    conn,
                    table="cash_flow_event_inbox",
                    inbox_kind="cash_flow_event",
                    failed_code="CASH_FLOW_EVENT_FAILED",
                    claim_expired_code="CASH_FLOW_EVENT_CLAIM_EXPIRED",
                    now_utc=now_utc,
                    candidates=candidates,
                )
                self._collect_holding_cases(conn, now_utc=now_utc, candidates=candidates)
                self._collect_holding_monitor(conn, now_utc=now_utc, candidates=candidates)
        except Exception:
            self._record_unreadable(
                source_name="operation_state",
                path=db_path,
                now_utc=now_utc,
                candidates=candidates,
                warnings=warnings,
            )

    def _collect_futu_deal_listener(
        self,
        conn: sqlite3.Connection,
        *,
        now_utc: datetime,
        candidates: list[IncidentCandidate],
    ) -> set[str]:
        healthy_accounts: set[str] = set()
        if not _table_exists(conn, "futu_deal_listener"):
            return healthy_accounts

        has_op_outbox = _table_exists(conn, "operation_receipt_outbox")
        rows = conn.execute("SELECT account, state_json FROM futu_deal_listener").fetchall()
        for row in rows:
            raw_acc = str(row["account"] or "").strip()
            safe_acc = sanitize_account(raw_acc)
            try:
                state = json.loads(row["state_json"]) if row["state_json"] else {}
            except Exception:
                continue
            if not isinstance(state, dict):
                continue

            connected = state.get("connected") is True
            verified = state.get("verified") is True
            fault_since_raw = state.get("fault_since")
            if connected and verified and not fault_since_raw:
                if raw_acc:
                    healthy_accounts.add(raw_acc)
                if safe_acc:
                    healthy_accounts.add(safe_acc)
                continue

            if not fault_since_raw or (connected and verified):
                continue

            fault_since_utc = normalize_timestamp_to_utc(fault_since_raw)
            if fault_since_utc is None:
                continue

            alert_key = str(state.get("alert_key") or "").strip()
            alert_in_outbox = False
            if alert_key and has_op_outbox:
                found = conn.execute(
                    "SELECT 1 FROM operation_receipt_outbox WHERE receipt_key = ? LIMIT 1",
                    (alert_key,),
                ).fetchone()
                alert_in_outbox = found is not None

            threshold_ts = fault_since_utc + _LISTENER_FAULT_THRESHOLD
            if now_utc < threshold_ts and not alert_in_outbox:
                # Transient reconnect jitter (< 180s) — exclude
                continue

            occurred_at = threshold_ts
            latest_result = state.get("latest_result")
            if isinstance(latest_result, Mapping):
                latest_status = str(latest_result.get("status") or "").strip().lower()
                # Never use latest_result.at when status == 'verified' (prevents timestamp regression)
                if latest_status != "verified":
                    latest_at = normalize_timestamp_to_utc(latest_result.get("at"))
                    if latest_at is not None and latest_at > occurred_at:
                        occurred_at = latest_at

            scope_key = safe_acc or "unknown"
            label = f"account {safe_acc}" if safe_acc else "an account"
            raw_listener_err = state.get("last_error")
            if not raw_listener_err and isinstance(latest_result, Mapping):
                raw_listener_err = latest_result.get("error") or latest_result.get("reason")
            candidates.append(
                IncidentCandidate(
                    category="futu_listener",
                    error_code="FUTU_LISTENER_FAULT",
                    scope_key=scope_key,
                    severity="high",
                    occurred_at_utc=occurred_at,
                    first_seen_at_utc=fault_since_utc,
                    source="operation_state.futu_deal_listener",
                    account=safe_acc,
                    summary=f"Futu deal listener sustained fault for {label} (active >= 180s).",
                    suggested_readback_cmd=_readback_quality_status(safe_acc),
                    error_reason=_coerce_raw_error_reason(raw_listener_err, container=state),
                )
            )
        return healthy_accounts

    def _collect_operation_receipt_outbox(
        self,
        conn: sqlite3.Connection,
        *,
        now_utc: datetime,
        candidates: list[IncidentCandidate],
        healthy_listener_accounts: set[str],
    ) -> None:
        if not _table_exists(conn, "operation_receipt_outbox"):
            return
        cols = _table_columns(conn, "operation_receipt_outbox")
        send_col = "send_started_at" if "send_started_at" in cols else "updated_at"
        err_col = "last_error" if "last_error" in cols else "NULL AS last_error"
        rows = conn.execute(
            f"""
            SELECT receipt_key, receipt_type, payload_json, status, attempt_count,
                   {send_col} AS send_started_at, {err_col}, created_at, updated_at
            FROM operation_receipt_outbox
            """
        ).fetchall()

        recovered_ts_by_key: dict[str, datetime] = {}
        for r in rows:
            if str(r["receipt_type"] or "") == "futu_listener_recovered":
                rec_ts = (
                    normalize_timestamp_to_utc(r["created_at"])
                    or normalize_timestamp_to_utc(r["updated_at"])
                    or utc_day_start(now_utc)
                )
                recovered_ts_by_key[str(r["receipt_key"])] = rec_ts

        for row in rows:
            receipt_key = str(row["receipt_key"] or "")
            receipt_type = str(row["receipt_type"] or "")
            status = str(row["status"] or "").strip().lower()
            attempts = max(0, int(row["attempt_count"] or 0))
            created_utc = normalize_timestamp_to_utc(row["created_at"]) or utc_day_start(now_utc)
            updated_utc = normalize_timestamp_to_utc(row["updated_at"]) or created_utc
            row_last_error = str(row["last_error"]) if row["last_error"] not in (None, "") else None

            # A. Listener fault outbox cross-checked with futu_deal_listener health & -recovered row
            if receipt_type == "futu_listener_fault":
                raw_acc = ""
                payload_err: Optional[str] = None
                try:
                    payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
                    if isinstance(payload, Mapping):
                        raw_acc = str(payload.get("account") or "").strip()
                        raw_pe = payload.get("error") or payload.get("reason")
                        payload_err = _coerce_raw_error_reason(raw_pe, container=payload)
                except Exception:
                    raw_acc = ""
                safe_acc = sanitize_account(raw_acc)
                scope_key = safe_acc or "unknown"
                label = f"account {safe_acc}" if safe_acc else "an account"
                recovered_key = f"{receipt_key}-recovered"
                if recovered_key in recovered_ts_by_key:
                    candidates.append(
                        IncidentCandidate(
                            category="futu_listener",
                            error_code="FUTU_LISTENER_FAULT",
                            scope_key=scope_key,
                            severity="high",
                            occurred_at_utc=recovered_ts_by_key[recovered_key],
                            first_seen_at_utc=created_utc,
                            source="operation_state.operation_receipt_outbox",
                            account=safe_acc,
                            summary=f"Futu deal listener recovered for {label}.",
                            suggested_readback_cmd=_readback_quality_status(safe_acc),
                            state="resolved",
                        )
                    )
                elif (raw_acc and raw_acc in healthy_listener_accounts) or (
                    safe_acc and safe_acc in healthy_listener_accounts
                ):
                    pass  # Confirmed recovered in futu_deal_listener; suppress ghost alert
                else:
                    candidates.append(
                        IncidentCandidate(
                            category="futu_listener",
                            error_code="FUTU_LISTENER_FAULT",
                            scope_key=scope_key,
                            severity="high",
                            occurred_at_utc=created_utc,
                            first_seen_at_utc=created_utc,
                            source="operation_state.operation_receipt_outbox",
                            account=safe_acc,
                            summary=f"Futu deal listener sustained fault for {label} (active >= 180s).",
                            suggested_readback_cmd=_readback_quality_status(safe_acc),
                            error_reason=payload_err,
                        )
                    )

            # B. Delivery failure / unknown / expired sending (using send_started_at per _operation_receipt_mixin)
            if status == "unknown":
                candidates.append(
                    IncidentCandidate(
                        category="receipt_outbox",
                        error_code="RECEIPT_DELIVERY_UNKNOWN",
                        scope_key="operation_receipt_outbox",
                        severity="medium",
                        occurred_at_utc=updated_utc,
                        first_seen_at_utc=created_utc,
                        source="operation_state.operation_receipt_outbox",
                        account=None,
                        summary="Operation receipt delivery outcome is unknown and requires inspection.",
                        suggested_readback_cmd="mino admin config doctor --json",
                        error_reason=row_last_error,
                    )
                )
            elif status == "sending":
                lease_start = normalize_timestamp_to_utc(row["send_started_at"]) or updated_utc
                expired_at = lease_start + _LEASE_EXPIRED_THRESHOLD
                if now_utc >= expired_at:
                    candidates.append(
                        IncidentCandidate(
                            category="receipt_outbox",
                            error_code="RECEIPT_DELIVERY_UNKNOWN",
                            scope_key="operation_receipt_outbox",
                            severity="medium",
                            occurred_at_utc=expired_at,
                            first_seen_at_utc=lease_start,
                            source="operation_state.operation_receipt_outbox",
                            account=None,
                            summary="Operation receipt sending lease expired (> 5m); delivery outcome unknown.",
                            suggested_readback_cmd="mino admin config doctor --json",
                            error_reason=row_last_error or "sending lease expired (> 5m)",
                        )
                    )
            elif status == "failed" and attempts >= 2:
                candidates.append(
                    IncidentCandidate(
                        category="receipt_outbox",
                        error_code="RECEIPT_DELIVERY_FAILED",
                        scope_key="operation_receipt_outbox",
                        severity="medium",
                        occurred_at_utc=updated_utc,
                        first_seen_at_utc=created_utc,
                        source="operation_state.operation_receipt_outbox",
                        account=None,
                        summary="Operation receipt delivery failed repeatedly after retries.",
                        suggested_readback_cmd="mino admin config doctor --json",
                        error_reason=row_last_error,
                    )
                )

    def _collect_futu_refresh_inbox(
        self,
        conn: sqlite3.Connection,
        *,
        now_utc: datetime,
        candidates: list[IncidentCandidate],
    ) -> None:
        if not _table_exists(conn, "futu_refresh_inbox"):
            return
        cols = _table_columns(conn, "futu_refresh_inbox")
        err_col = "last_error" if "last_error" in cols else "NULL AS last_error"
        rows = conn.execute(
            f"""
            SELECT account, request_id, state, attempt_count, result_json,
                   {err_col}, created_at, updated_at
            FROM futu_refresh_inbox
            """
        ).fetchall()
        for row in rows:
            safe_acc = sanitize_account(row["account"])
            safe_req = sanitize_request_id(row["request_id"])
            state = str(row["state"] or "").strip().lower()
            attempts = max(0, int(row["attempt_count"] or 0))
            created_utc = normalize_timestamp_to_utc(row["created_at"]) or utc_day_start(now_utc)
            updated_utc = normalize_timestamp_to_utc(row["updated_at"]) or created_utc

            result_obj: Mapping[str, Any] = {}
            if row["result_json"]:
                try:
                    decoded = json.loads(row["result_json"])
                    if isinstance(decoded, Mapping):
                        result_obj = decoded
                except Exception:
                    result_obj = {}

            if row["last_error"] not in (None, ""):
                error_reason = _coerce_raw_error_reason(row["last_error"])
            else:
                error_reason = _coerce_raw_error_reason(result_obj.get("error"), container=result_obj)

            scope_key = safe_acc or "unknown"
            label = f"account {safe_acc}" if safe_acc else "an account"
            readback = _readback_sync_status(safe_acc, safe_req)

            if state == "completed":
                if result_obj.get("success") is False and str(result_obj.get("status") or "").lower() != "skipped":
                    candidates.append(
                        IncidentCandidate(
                            category="futu_refresh",
                            error_code="FUTU_REFRESH_FAILING",
                            scope_key=scope_key,
                            severity="high",
                            occurred_at_utc=updated_utc,
                            first_seen_at_utc=created_utc,
                            source="operation_state.futu_refresh_inbox",
                            account=safe_acc,
                            summary=f"Background Futu holdings refresh ended unsuccessfully for {label}.",
                            suggested_readback_cmd=readback,
                            error_reason=error_reason,
                        )
                    )
                elif result_obj.get("success") is True and attempts >= 2:
                    candidates.append(
                        IncidentCandidate(
                            category="futu_refresh",
                            error_code="FUTU_REFRESH_FAILING",
                            scope_key=scope_key,
                            severity="high",
                            occurred_at_utc=updated_utc,
                            first_seen_at_utc=created_utc,
                            source="operation_state.futu_refresh_inbox",
                            account=safe_acc,
                            summary=f"Background Futu holdings refresh recovered for {label}.",
                            suggested_readback_cmd=readback,
                            state="resolved",
                        )
                    )
                continue

            if state in {"pending", "running"} and attempts >= 2:
                severity = "critical" if attempts >= 4 else "high"
                candidates.append(
                    IncidentCandidate(
                        category="futu_refresh",
                        error_code="FUTU_REFRESH_FAILING",
                        scope_key=scope_key,
                        severity=severity,
                        occurred_at_utc=updated_utc,
                        first_seen_at_utc=created_utc,
                        source="operation_state.futu_refresh_inbox",
                        account=safe_acc,
                        summary=f"Background Futu holdings refresh is failing repeatedly for {label}.",
                        suggested_readback_cmd=readback,
                        error_reason=error_reason,
                    )
                )
            elif state == "running" and attempts <= 1:
                stuck_at = updated_utc + _REFRESH_RUNNING_STUCK_THRESHOLD
                if now_utc >= stuck_at:
                    candidates.append(
                        IncidentCandidate(
                            category="futu_refresh",
                            error_code="FUTU_REFRESH_RUNNING_STUCK",
                            scope_key=scope_key,
                            severity="high",
                            occurred_at_utc=stuck_at,
                            first_seen_at_utc=updated_utc,
                            source="operation_state.futu_refresh_inbox",
                            account=safe_acc,
                            summary=f"Background Futu holdings refresh is stuck in running state (> 15m) for {label}.",
                            suggested_readback_cmd=readback,
                            error_reason=error_reason or "running state exceeded 15m threshold",
                        )
                    )

    def _collect_nav_receipt_outbox(
        self,
        conn: sqlite3.Connection,
        *,
        now_utc: datetime,
        candidates: list[IncidentCandidate],
    ) -> None:
        if not _table_exists(conn, "nav_receipt_outbox"):
            return
        cols = _table_columns(conn, "nav_receipt_outbox")
        claimed_col = "claimed_at" if "claimed_at" in cols else "updated_at"
        err_col = "last_error" if "last_error" in cols else "NULL AS last_error"
        rows = conn.execute(
            f"""
            SELECT receipt_key, payload_json, status, attempt_count,
                   {claimed_col} AS claimed_at, {err_col}, created_at, updated_at
            FROM nav_receipt_outbox
            ORDER BY created_at ASC, receipt_key ASC
            """
        ).fetchall()

        # Track latest real daily-nav-job outcome per typed (scope_tuple, nav_date) and fault code so
        # explicit account 'global' never collides with global NAV and code switches close cleanly.
        latest_job_by_scope_date: dict[tuple[tuple[str, ...], str], dict[str, dict[str, Any]]] = {}

        for row in rows:
            status = str(row["status"] or "").strip().lower()
            attempts = max(0, int(row["attempt_count"] or 0))
            created_utc = normalize_timestamp_to_utc(row["created_at"]) or utc_day_start(now_utc)
            updated_utc = normalize_timestamp_to_utc(row["updated_at"]) or created_utc
            row_last_error = str(row["last_error"]) if row["last_error"] not in (None, "") else None

            # A. Receipt delivery faults (claimed_at lease per _nav_receipt_mixin)
            if status == "unknown":
                candidates.append(
                    IncidentCandidate(
                        category="receipt_outbox",
                        error_code="RECEIPT_DELIVERY_UNKNOWN",
                        scope_key="nav_receipt_outbox",
                        severity="medium",
                        occurred_at_utc=updated_utc,
                        first_seen_at_utc=created_utc,
                        source="operation_state.nav_receipt_outbox",
                        account=None,
                        summary="NAV receipt delivery outcome is unknown and requires manual inspection.",
                        suggested_readback_cmd="mino admin config doctor --json",
                        error_reason=row_last_error,
                    )
                )
            elif status == "sending":
                lease_start = normalize_timestamp_to_utc(row["claimed_at"]) or updated_utc
                expired_at = lease_start + _LEASE_EXPIRED_THRESHOLD
                if now_utc >= expired_at:
                    candidates.append(
                        IncidentCandidate(
                            category="receipt_outbox",
                            error_code="RECEIPT_DELIVERY_UNKNOWN",
                            scope_key="nav_receipt_outbox",
                            severity="medium",
                            occurred_at_utc=expired_at,
                            first_seen_at_utc=lease_start,
                            source="operation_state.nav_receipt_outbox",
                            account=None,
                            summary="NAV receipt sending lease expired (> 5m); delivery outcome unknown.",
                            suggested_readback_cmd="mino admin config doctor --json",
                            error_reason=row_last_error or "sending lease expired (> 5m)",
                        )
                    )
            elif status == "failed" and attempts >= 2:
                candidates.append(
                    IncidentCandidate(
                        category="receipt_outbox",
                        error_code="RECEIPT_DELIVERY_FAILED",
                        scope_key="nav_receipt_outbox",
                        severity="medium",
                        occurred_at_utc=updated_utc,
                        first_seen_at_utc=created_utc,
                        source="operation_state.nav_receipt_outbox",
                        account=None,
                        summary="NAV receipt delivery failed repeatedly after retries.",
                        suggested_readback_cmd="mino admin config doctor --json",
                        error_reason=row_last_error,
                    )
                )

            # B. Daily NAV job execution outcome (real writes only; never emit balances/NAV values!)
            try:
                payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
            except Exception:
                continue
            if not isinstance(payload, Mapping) or bool(payload.get("dry_run", False)):
                continue
            payload_has_non_finite = contains_non_finite_float(payload)

            nav_date = str(payload.get("date") or "").strip()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", nav_date):
                failure_obj = payload.get("failure")
                candidate_nav_date = str(
                    payload.get("candidate_date")
                    or (
                        failure_obj.get("candidate_date")
                        if isinstance(failure_obj, Mapping)
                        else ""
                    )
                    or ""
                ).strip()
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate_nav_date):
                    nav_date = candidate_nav_date
                else:
                    raw_err_text = str(payload.get("error") or "")
                    cal_date_match = re.search(
                        r"trading calendar unavailable for (\d{4}-\d{2}-\d{2})\b",
                        raw_err_text,
                    )
                    nav_date = (
                        cal_date_match.group(1)
                        if cal_date_match
                        else created_utc.strftime("%Y-%m-%d")
                    )

            items = payload.get("items") if isinstance(payload.get("items"), list) else []
            item_failures = 0
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                safe_acc = sanitize_account(item.get("account"))
                scope_tuple: tuple[str, ...] = ("account", safe_acc) if safe_acc else ("global",)
                key = (scope_tuple, nav_date)
                bucket = latest_job_by_scope_date.setdefault(key, {})
                item_status = str(item.get("status") or "").strip().lower()
                item_failed = item.get("success") is False or item_status in NAV_BLOCKING_STATUSES
                has_explicit_success = (
                    not item_failed
                    and item.get("error") in (None, "")
                    and (
                        item_status in _NORMAL_NAV_STATUSES
                        or item.get("success") is True
                        or (payload.get("success") is True and not item_status)
                    )
                )
                if has_explicit_success:
                    # Close all currently active fault codes for this (scope, date); freeze resolved_ts
                    # on previously closed codes so subsequent ok runs never re-emit them.
                    for code_state in bucket.values():
                        if code_state.get("failed"):
                            code_state["failed"] = False
                            code_state["resolved_ts"] = created_utc
                            code_state["ts"] = created_utc
                    continue
                if item_failed:
                    item_failures += 1
                    is_hard_fail = item_status in {"failed", "recovery_required"} or (
                        item_status not in NAV_BLOCKING_STATUSES and item.get("success") is False
                    )
                    error_code = "DAILY_NAV_JOB_FAILED" if is_hard_fail else "DAILY_NAV_JOB_BLOCKED"
                    severity = "critical" if item_status == "recovery_required" else "high"
                    raw_item_reason = (
                        item.get("error")
                        or item.get("reason")
                        or item.get("message")
                        or item_status
                    )
                    # When transitioning to a different fault code (e.g. BLOCKED -> FAILED), close any
                    # previously active code in the same (scope, date) bucket at `created_utc` so each
                    # fingerprint keeps its own independent first_seen and explicit resolved transition.
                    for other_code, other_state in bucket.items():
                        if other_code != error_code and other_state.get("failed"):
                            other_state["failed"] = False
                            other_state["resolved_ts"] = created_utc
                            other_state["ts"] = created_utc
                    prev_code = bucket.get(error_code)
                    episode_first = (
                        prev_code.get("first_fail_ts")
                        if (prev_code and prev_code.get("failed"))
                        else created_utc
                    )
                    bucket[error_code] = {
                        "failed": True,
                        "account": safe_acc,
                        "severity": severity,
                        "error_reason": (
                            None
                            if payload_has_non_finite
                            else _nav_item_error_reason(item, raw_item_reason)
                        ),
                        "first_fail_ts": episode_first,
                        "resolved_ts": None,
                        "ts": created_utc,
                    }
                # Incomplete receipts lacking both failure indicators and explicit success evidence
                # must NOT clear a previously recorded failure or emit a false recovery.

            # Top-level job crash (items: [] or no failing item recorded while payload.success is False)
            top_status = str(payload.get("status") or "").strip().lower()
            global_key: tuple[tuple[str, ...], str] = (("global",), nav_date)
            global_bucket = latest_job_by_scope_date.setdefault(global_key, {})
            if payload.get("success") is True and (
                top_status in _NORMAL_NAV_STATUSES or top_status.startswith("skipped_")
            ):
                for code_state in global_bucket.values():
                    if code_state.get("failed"):
                        code_state["failed"] = False
                        code_state["resolved_ts"] = created_utc
                        code_state["ts"] = created_utc
            elif payload.get("success") is False and item_failures == 0:
                raw_top_reason = payload.get("error") or payload.get("message") or top_status
                global_error_code = "DAILY_NAV_JOB_FAILED"
                for other_code, other_state in global_bucket.items():
                    if other_code != global_error_code and other_state.get("failed"):
                        other_state["failed"] = False
                        other_state["resolved_ts"] = created_utc
                        other_state["ts"] = created_utc
                prev_global = global_bucket.get(global_error_code)
                episode_first_global = (
                    prev_global.get("first_fail_ts")
                    if (prev_global and prev_global.get("failed"))
                    else created_utc
                )
                global_bucket[global_error_code] = {
                    "failed": True,
                    "account": None,
                    "severity": "critical",
                    "error_reason": (
                        None
                        if payload_has_non_finite
                        else _coerce_raw_error_reason(raw_top_reason, container=payload)
                    ),
                    "first_fail_ts": episode_first_global,
                    "resolved_ts": None,
                    "ts": created_utc,
                }

        for (scope_tuple, nav_date), bucket in latest_job_by_scope_date.items():
            scope_key = scope_tuple[1] if scope_tuple[0] == "account" else "global"
            for error_code, outcome in bucket.items():
                safe_acc = outcome.get("account")
                ts = outcome["ts"]
                first_ts = outcome.get("first_fail_ts") or ts
                label = f"account {safe_acc}" if safe_acc else "all scheduled accounts"
                if not outcome.get("failed"):
                    if outcome.get("resolved_ts") is not None:
                        candidates.append(
                            IncidentCandidate(
                                category="daily_nav_job",
                                error_code=error_code,
                                scope_key=f"{scope_key}:{nav_date}",
                                severity=str(outcome.get("severity") or "high"),
                                occurred_at_utc=outcome["resolved_ts"],
                                first_seen_at_utc=first_ts,
                                source="operation_state.nav_receipt_outbox",
                                account=safe_acc,
                                summary=f"Daily NAV job recovered for {label} on {nav_date}.",
                                suggested_readback_cmd=_readback_quality_status(safe_acc),
                                state="resolved",
                            )
                        )
                    continue
                severity = str(outcome["severity"])
                summary = (
                    f"Daily NAV job failed for {label} on {nav_date}."
                    if error_code == "DAILY_NAV_JOB_FAILED"
                    else f"Daily NAV job was blocked for {label} on {nav_date}."
                )
                candidates.append(
                    IncidentCandidate(
                        category="daily_nav_job",
                        error_code=error_code,
                        scope_key=f"{scope_key}:{nav_date}",
                        severity=severity,
                        occurred_at_utc=ts,
                        first_seen_at_utc=first_ts,
                        source="operation_state.nav_receipt_outbox",
                        account=safe_acc,
                        summary=summary,
                        suggested_readback_cmd=_readback_quality_status(safe_acc),
                        error_reason=outcome.get("error_reason"),
                    )
                )

    def _collect_event_inbox(
        self,
        conn: sqlite3.Connection,
        *,
        table: str,
        inbox_kind: str,
        failed_code: str,
        claim_expired_code: str,
        now_utc: datetime,
        candidates: list[IncidentCandidate],
    ) -> None:
        if not _table_exists(conn, table):
            return
        cols = _table_columns(conn, table)
        err_col = "last_error" if "last_error" in cols else "NULL AS last_error"
        rows = conn.execute(
            f"""
            SELECT state, attempt_count, claimed_at, outcome_json, {err_col}, received_at, updated_at
            FROM {table}
            """
        ).fetchall()
        for row in rows:
            state = str(row["state"] or "").strip().lower()
            attempts = max(0, int(row["attempt_count"] or 0))
            received_utc = normalize_timestamp_to_utc(row["received_at"]) or utc_day_start(now_utc)
            updated_utc = normalize_timestamp_to_utc(row["updated_at"]) or received_utc
            row_last_error = str(row["last_error"]) if row["last_error"] not in (None, "") else None

            if state == "failed_retryable" and attempts >= 2:
                candidates.append(
                    IncidentCandidate(
                        category="event_inbox",
                        error_code=failed_code,
                        scope_key=inbox_kind,
                        severity="high",
                        occurred_at_utc=updated_utc,
                        first_seen_at_utc=received_utc,
                        source=f"operation_state.{table}",
                        account=None,
                        summary=f"Background {inbox_kind} processing failed repeatedly after retries.",
                        suggested_readback_cmd="mino admin audit events status --json",
                        error_reason=row_last_error,
                    )
                )
            elif state == "claimed":
                claimed_utc = normalize_timestamp_to_utc(row["claimed_at"]) or updated_utc
                expired_at = claimed_utc + _LEASE_EXPIRED_THRESHOLD
                if now_utc >= expired_at:
                    candidates.append(
                        IncidentCandidate(
                            category="event_inbox",
                            error_code=claim_expired_code,
                            scope_key=inbox_kind,
                            severity="high",
                            occurred_at_utc=expired_at,
                            first_seen_at_utc=claimed_utc,
                            source=f"operation_state.{table}",
                            account=None,
                            summary=f"Background {inbox_kind} claim lease expired (> 5m) without settlement.",
                            suggested_readback_cmd="mino admin audit events status --json",
                            error_reason=row_last_error or "claim lease expired (> 5m)",
                        )
                    )
            elif state == "processed":
                outcome = None
                if row["outcome_json"]:
                    try:
                        outcome = json.loads(row["outcome_json"])
                    except Exception:
                        outcome = None
                is_attention = (
                    table == "cash_flow_event_inbox"
                    and isinstance(outcome, Mapping)
                    and str(outcome.get("status") or "").strip().lower() == "attention_required"
                )
                if is_attention and isinstance(outcome, Mapping):
                    if row_last_error not in (None, ""):
                        out_error_reason = _coerce_raw_error_reason(row_last_error)
                    else:
                        out_error_reason = _coerce_raw_error_reason(
                            outcome.get("error") or outcome.get("reason"),
                            container=outcome,
                        )
                    candidates.append(
                        IncidentCandidate(
                            category="event_inbox",
                            error_code=failed_code,
                            scope_key=inbox_kind,
                            severity="high",
                            occurred_at_utc=updated_utc,
                            first_seen_at_utc=received_utc,
                            source=f"operation_state.{table}",
                            account=None,
                            summary="Background cash_flow_event exhausted retries and requires attention.",
                            suggested_readback_cmd="mino admin audit events status --json",
                            error_reason=out_error_reason,
                        )
                    )
                elif attempts >= 2:
                    candidates.append(
                        IncidentCandidate(
                            category="event_inbox",
                            error_code=failed_code,
                            scope_key=inbox_kind,
                            severity="high",
                            occurred_at_utc=updated_utc,
                            first_seen_at_utc=received_utc,
                            source=f"operation_state.{table}",
                            account=None,
                            summary=f"Background {inbox_kind} processing recovered after retries.",
                            suggested_readback_cmd="mino admin audit events status --json",
                            state="resolved",
                        )
                    )

    def _collect_holding_cases(
        self,
        conn: sqlite3.Connection,
        *,
        now_utc: datetime,
        candidates: list[IncidentCandidate],
    ) -> None:
        if not _table_exists(conn, "holding_reconciliation_cases"):
            return
        cols = _table_columns(conn, "holding_reconciliation_cases")
        err_col = "last_error" if "last_error" in cols else "NULL AS last_error"
        rows = conn.execute(
            f"""
            SELECT account, state, {err_col}, created_at, updated_at
            FROM holding_reconciliation_cases
            WHERE state IN ('failed_retryable', 'apply_outcome_unknown', 'applying')
            """
        ).fetchall()
        for row in rows:
            safe_acc = sanitize_account(row["account"])
            scope_key = safe_acc or "global"
            label = f"account {safe_acc}" if safe_acc else "global scope"
            state = str(row["state"] or "").strip().lower()
            created_utc = normalize_timestamp_to_utc(row["created_at"]) or utc_day_start(now_utc)
            updated_utc = normalize_timestamp_to_utc(row["updated_at"]) or created_utc
            row_last_error = str(row["last_error"]) if row["last_error"] not in (None, "") else None

            if state == "applying":
                stuck_at = updated_utc + _APPLYING_STUCK_THRESHOLD
                if now_utc < stuck_at:
                    continue
                error_code = "HOLDING_CASE_APPLYING_STUCK"
                occurred_at = stuck_at
                first_seen = updated_utc
                summary = f"Holding reconciliation case apply is stuck (> 5m) for {label}."
                reason = row_last_error or "applying state exceeded 5m threshold"
            elif state == "apply_outcome_unknown":
                error_code = "HOLDING_CASE_OUTCOME_UNKNOWN"
                occurred_at = updated_utc
                first_seen = created_utc
                summary = f"Holding reconciliation case apply outcome is unknown for {label}."
                reason = row_last_error
            else:
                error_code = "HOLDING_CASE_APPLY_FAILED"
                occurred_at = updated_utc
                first_seen = created_utc
                summary = f"Holding reconciliation case apply failed for {label}."
                reason = row_last_error

            candidates.append(
                IncidentCandidate(
                    category="holding_case",
                    error_code=error_code,
                    scope_key=scope_key,
                    severity="high",
                    occurred_at_utc=occurred_at,
                    first_seen_at_utc=first_seen,
                    source="operation_state.holding_reconciliation_cases",
                    account=safe_acc,
                    summary=summary,
                    suggested_readback_cmd=_readback_holding_cases(safe_acc),
                    error_reason=reason,
                )
            )

    def _collect_holding_monitor(
        self,
        conn: sqlite3.Connection,
        *,
        now_utc: datetime,
        candidates: list[IncidentCandidate],
    ) -> None:
        if not _table_exists(conn, "holding_change_monitor"):
            return
        rows = conn.execute(
            """
            SELECT enabled, failure_count, background_attempt_at, background_error
            FROM holding_change_monitor
            WHERE enabled = 1 AND background_error IS NOT NULL AND failure_count >= 2
            """
        ).fetchall()
        for row in rows:
            attempt_utc = normalize_timestamp_to_utc(row["background_attempt_at"]) or utc_day_start(now_utc)
            bg_err = str(row["background_error"]) if row["background_error"] not in (None, "") else None
            candidates.append(
                IncidentCandidate(
                    category="holding_monitor",
                    error_code="HOLDING_MONITOR_BACKGROUND_FAILED",
                    scope_key="background",
                    severity="medium",
                    occurred_at_utc=attempt_utc,
                    first_seen_at_utc=attempt_utc,
                    source="operation_state.holding_change_monitor",
                    account=None,
                    summary="Background non-Futu holdings change monitor failed repeatedly.",
                    suggested_readback_cmd="mino admin audit holdings changes status --json",
                    error_reason=bg_err,
                )
            )

    # ---------- Source 4: cash_flow_effects.sqlite3 ----------

    def _collect_cash_flow_effects(
        self,
        db_path: Path,
        *,
        now_utc: datetime,
        candidates: list[IncidentCandidate],
        warnings: list[dict[str, str]],
    ) -> None:
        if not db_path.is_file():
            return
        try:
            with _open_sqlite_readonly(db_path) as conn:
                if conn is None:
                    return
                if _table_exists(conn, "cash_flow_effects"):
                    eff_cols = _table_columns(conn, "cash_flow_effects")
                    eff_err_col = "last_error" if "last_error" in eff_cols else "NULL AS last_error"
                    eff_kind_col = "effect_kind" if "effect_kind" in eff_cols else "'cash_flow' AS effect_kind"
                    rows = conn.execute(
                        f"""
                        SELECT account, state, {eff_kind_col}, {eff_err_col}, created_at, updated_at
                        FROM cash_flow_effects
                        WHERE state IN ('compensation_pending', 'applying')
                        """
                    ).fetchall()
                    # If any row in a (scope_key, state) group has effect_kind != 'cash_flow'
                    # (e.g. broker_cash_reconciliation or mixed kinds), use admin audit readback
                    # so non-cash_flow rows are always visible offline.
                    non_cash_flow_groups: set[tuple[str, str]] = set()
                    for row in rows:
                        safe_acc = sanitize_account(row["account"])
                        scope_key = safe_acc or "global"
                        state = str(row["state"] or "").strip().lower()
                        effect_kind = str(row["effect_kind"] or "cash_flow").strip().lower()
                        if effect_kind != "cash_flow":
                            non_cash_flow_groups.add((scope_key, state))

                    for row in rows:
                        safe_acc = sanitize_account(row["account"])
                        scope_key = safe_acc or "global"
                        label = f"account {safe_acc}" if safe_acc else "global scope"
                        state = str(row["state"] or "").strip().lower()
                        use_admin_audit = (scope_key, state) in non_cash_flow_groups
                        created_utc = normalize_timestamp_to_utc(row["created_at"]) or utc_day_start(now_utc)
                        updated_utc = normalize_timestamp_to_utc(row["updated_at"]) or created_utc
                        eff_err = str(row["last_error"]) if row["last_error"] not in (None, "") else None

                        if state == "applying":
                            stuck_at = updated_utc + _APPLYING_STUCK_THRESHOLD
                            if now_utc < stuck_at:
                                continue
                            candidates.append(
                                IncidentCandidate(
                                    category="cash_flow_effect",
                                    error_code="CASH_FLOW_EFFECT_APPLYING_STUCK",
                                    scope_key=scope_key,
                                    severity="high",
                                    occurred_at_utc=stuck_at,
                                    first_seen_at_utc=updated_utc,
                                    source="cash_flow_effects.effects",
                                    account=safe_acc,
                                    summary=f"Cash-flow holding effect apply is stuck (> 5m) for {label}.",
                                    suggested_readback_cmd=_readback_cash_flow_effects(
                                        safe_acc, use_admin_audit=use_admin_audit
                                    ),
                                    error_reason=eff_err or "applying state exceeded 5m threshold",
                                )
                            )
                        else:
                            candidates.append(
                                IncidentCandidate(
                                    category="cash_flow_effect",
                                    error_code="CASH_FLOW_EFFECT_COMPENSATION_PENDING",
                                    scope_key=scope_key,
                                    severity="critical",
                                    occurred_at_utc=updated_utc,
                                    first_seen_at_utc=created_utc,
                                    source="cash_flow_effects.effects",
                                    account=safe_acc,
                                    summary=f"Cash-flow holding effect requires compensation resolution for {label}.",
                                    suggested_readback_cmd=_readback_cash_flow_effects(
                                        safe_acc, use_admin_audit=use_admin_audit
                                    ),
                                    error_reason=eff_err,
                                )
                            )

                if _table_exists(conn, "cash_flow_scan_runs"):
                    scan_cols = _table_columns(conn, "cash_flow_scan_runs")
                    scan_err_col = "error" if "error" in scan_cols else "NULL AS error"
                    scan_rows = conn.execute(
                        f"""
                        SELECT scan_run_id, scope, started_at, completed_at, status, {scan_err_col}
                        FROM cash_flow_scan_runs
                        ORDER BY started_at ASC, scan_run_id ASC
                        """
                    ).fetchall()
                    # Fold chronologically per canonical scope so 'account:alice' and 'alice' fold
                    # together, while unrecognized/malformed scopes stay isolated by raw value.
                    # Track terminal_status ('none'/'failed'/'resolved'/'ok') independently from
                    # 'running' so an intermediate running row never erases a prior failure before
                    # a subsequent completed row triggers recovery.
                    scan_state_by_scope: dict[tuple[str, str], dict[str, Any]] = {}
                    for row in scan_rows:
                        raw_scope = str(row["scope"] or "").strip()
                        canonical_scope = sanitize_scan_scope(raw_scope)
                        fold_key = (
                            ("canonical", canonical_scope)
                            if canonical_scope != "scoped"
                            else ("raw", raw_scope)
                        )
                        status = str(row["status"] or "").strip().lower()
                        started_utc = normalize_timestamp_to_utc(row["started_at"]) or utc_day_start(now_utc)
                        completed_utc = normalize_timestamp_to_utc(row["completed_at"])
                        scan_err = str(row["error"]) if row["error"] not in (None, "") else None
                        prev = scan_state_by_scope.get(fold_key)
                        prev_terminal = str(prev["terminal_status"]) if prev else "none"

                        if status == "failed":
                            episode_first = prev["first_fail_ts"] if (prev and prev_terminal == "failed") else started_utc
                            scan_state_by_scope[fold_key] = {
                                "latest_status": "failed",
                                "terminal_status": "failed",
                                "safe_scope": canonical_scope,
                                "occurred_utc": completed_utc or started_utc,
                                "first_fail_ts": episode_first,
                                "resolved_ts": None,
                                "error": scan_err,
                                "running_started_utc": None,
                                "running_error": None,
                            }
                        elif status in {"completed", "succeeded"}:
                            if prev and prev_terminal == "failed":
                                scan_state_by_scope[fold_key] = {
                                    "latest_status": "completed",
                                    "terminal_status": "resolved",
                                    "safe_scope": canonical_scope,
                                    "occurred_utc": completed_utc or started_utc,
                                    "first_fail_ts": prev["first_fail_ts"],
                                    "resolved_ts": completed_utc or started_utc,
                                    "error": None,
                                    "running_started_utc": None,
                                    "running_error": None,
                                }
                            elif prev and prev_terminal == "resolved":
                                # Preserve first recovery timestamp; clear any transient running state.
                                prev["latest_status"] = "completed"
                                prev["running_started_utc"] = None
                                prev["running_error"] = None
                            else:
                                scan_state_by_scope[fold_key] = {
                                    "latest_status": "completed",
                                    "terminal_status": "ok",
                                    "safe_scope": canonical_scope,
                                    "occurred_utc": completed_utc or started_utc,
                                    "first_fail_ts": started_utc,
                                    "resolved_ts": None,
                                    "error": None,
                                    "running_started_utc": None,
                                    "running_error": None,
                                }
                        elif status == "running":
                            if prev is None:
                                scan_state_by_scope[fold_key] = {
                                    "latest_status": "running",
                                    "terminal_status": "none",
                                    "safe_scope": canonical_scope,
                                    "occurred_utc": started_utc,
                                    "first_fail_ts": started_utc,
                                    "resolved_ts": None,
                                    "error": None,
                                    "running_started_utc": started_utc,
                                    "running_error": scan_err,
                                }
                            else:
                                prev["latest_status"] = "running"
                                prev["running_started_utc"] = started_utc
                                prev["running_error"] = scan_err

                    for info in scan_state_by_scope.values():
                        latest_status = str(info["latest_status"])
                        terminal_status = str(info["terminal_status"])
                        scan_err = info["error"]

                        # Never interpolate unvalidated scope into summary, account, or readback cmd
                        safe_scope = str(info["safe_scope"])
                        if safe_scope == "all":
                            safe_acc = None
                            scope_label = "all"
                            scope_key = "all"
                        elif safe_scope.startswith("account:"):
                            safe_acc = safe_scope[len("account:"):]
                            scope_label = f"account {safe_acc}"
                            scope_key = safe_acc
                        else:
                            safe_acc = None
                            scope_label = "scoped"
                            scope_key = "scoped"
                        fp_scope_key = isolate_account_scope_key(scope_key, safe_acc)
                        scan_readback = _readback_cash_flow_effects(safe_acc, use_admin_audit=True)
                        # Preserve exact case for validated account scopes (lowercase accounts and 'all'
                        # remain bit-for-bit identical to legacy fingerprints, while 'alice' vs 'Alice'
                        # and 'all' vs 'account:all' stay distinct).
                        scan_failed_fp = compute_incident_fingerprint(
                            "cash_flow_scan",
                            "CASH_FLOW_SCAN_FAILED",
                            fp_scope_key,
                            case_sensitive_scope=safe_acc is not None,
                        )
                        scan_stuck_fp = compute_incident_fingerprint(
                            "cash_flow_scan",
                            "CASH_FLOW_SCAN_STUCK",
                            fp_scope_key,
                            case_sensitive_scope=safe_acc is not None,
                        )

                        if terminal_status == "failed":
                            candidates.append(
                                IncidentCandidate(
                                    category="cash_flow_scan",
                                    error_code="CASH_FLOW_SCAN_FAILED",
                                    scope_key=scope_key,
                                    severity="high",
                                    occurred_at_utc=info["occurred_utc"],
                                    first_seen_at_utc=info["first_fail_ts"],
                                    source="cash_flow_effects.scan_runs",
                                    account=safe_acc,
                                    summary=f"Latest cash-flow effects scan failed ({scope_label}).",
                                    suggested_readback_cmd=scan_readback,
                                    fingerprint_override=scan_failed_fp,
                                    error_reason=scan_err,
                                )
                            )
                        elif (
                            terminal_status == "resolved"
                            and info["resolved_ts"] is not None
                        ):
                            candidates.append(
                                IncidentCandidate(
                                    category="cash_flow_scan",
                                    error_code="CASH_FLOW_SCAN_FAILED",
                                    scope_key=scope_key,
                                    severity="high",
                                    occurred_at_utc=info["resolved_ts"],
                                    first_seen_at_utc=info["first_fail_ts"],
                                    source="cash_flow_effects.scan_runs",
                                    account=safe_acc,
                                    summary=f"Cash-flow effects scan recovered ({scope_label}).",
                                    suggested_readback_cmd=scan_readback,
                                    fingerprint_override=scan_failed_fp,
                                    state="resolved",
                                )
                            )

                        if latest_status == "running" and info["running_started_utc"] is not None:
                            running_started = info["running_started_utc"]
                            stuck_at = running_started + _SCAN_RUNNING_STUCK_THRESHOLD
                            if now_utc >= stuck_at:
                                candidates.append(
                                    IncidentCandidate(
                                        category="cash_flow_scan",
                                        error_code="CASH_FLOW_SCAN_STUCK",
                                        scope_key=scope_key,
                                        severity="high",
                                        occurred_at_utc=stuck_at,
                                        first_seen_at_utc=running_started,
                                        source="cash_flow_effects.scan_runs",
                                        account=safe_acc,
                                        summary=f"Latest cash-flow effects scan is stuck in running state (> 15m, {scope_label}).",
                                        suggested_readback_cmd=scan_readback,
                                        fingerprint_override=scan_stuck_fp,
                                        error_reason=info["running_error"] or "running state exceeded 15m threshold",
                                    )
                                )

                if _table_exists(conn, "cash_flow_effect_receipts"):
                    rcpt_cols = _table_columns(conn, "cash_flow_effect_receipts")
                    rcpt_err_col = "last_error" if "last_error" in rcpt_cols else "NULL AS last_error"
                    rcpt_rows = conn.execute(
                        f"""
                        SELECT status, attempt_count, {rcpt_err_col}, created_at, updated_at
                        FROM cash_flow_effect_receipts
                        """
                    ).fetchall()
                    for row in rcpt_rows:
                        status = str(row["status"] or "").strip().lower()
                        attempts = max(0, int(row["attempt_count"] or 0))
                        created_utc = normalize_timestamp_to_utc(row["created_at"]) or utc_day_start(now_utc)
                        updated_utc = normalize_timestamp_to_utc(row["updated_at"]) or created_utc
                        rcpt_err = str(row["last_error"]) if row["last_error"] not in (None, "") else None

                        if status in {"unknown", "invalid"}:
                            candidates.append(
                                IncidentCandidate(
                                    category="receipt_outbox",
                                    error_code="CASH_FLOW_RECEIPT_DELIVERY_UNKNOWN",
                                    scope_key="cash_flow_effect_receipts",
                                    severity="medium",
                                    occurred_at_utc=updated_utc,
                                    first_seen_at_utc=created_utc,
                                    source="cash_flow_effects.receipts",
                                    account=None,
                                    summary="Cash-flow effect receipt delivery outcome is unknown or invalid.",
                                    suggested_readback_cmd="mino admin config doctor --json",
                                    error_reason=rcpt_err,
                                )
                            )
                        elif status == "sending":
                            expired_at = updated_utc + _LEASE_EXPIRED_THRESHOLD
                            if now_utc >= expired_at:
                                candidates.append(
                                    IncidentCandidate(
                                        category="receipt_outbox",
                                        error_code="CASH_FLOW_RECEIPT_DELIVERY_UNKNOWN",
                                        scope_key="cash_flow_effect_receipts",
                                        severity="medium",
                                        occurred_at_utc=expired_at,
                                        first_seen_at_utc=updated_utc,
                                        source="cash_flow_effects.receipts",
                                        account=None,
                                        summary="Cash-flow effect receipt sending lease expired (> 5m).",
                                        suggested_readback_cmd="mino admin config doctor --json",
                                        error_reason=rcpt_err or "sending lease expired (> 5m)",
                                    )
                                )
                        elif status == "failed" and attempts >= 2:
                            candidates.append(
                                IncidentCandidate(
                                    category="receipt_outbox",
                                    error_code="CASH_FLOW_RECEIPT_DELIVERY_FAILED",
                                    scope_key="cash_flow_effect_receipts",
                                    severity="medium",
                                    occurred_at_utc=updated_utc,
                                    first_seen_at_utc=created_utc,
                                    source="cash_flow_effects.receipts",
                                    account=None,
                                    summary="Cash-flow effect receipt delivery failed repeatedly after retries.",
                                    suggested_readback_cmd="mino admin config doctor --json",
                                    error_reason=rcpt_err,
                                )
                            )
        except Exception:
            self._record_unreadable(
                source_name="cash_flow_effects",
                path=db_path,
                now_utc=now_utc,
                candidates=candidates,
                warnings=warnings,
            )

    # ---------- Source 5: compensation_tasks.jsonl (pure read-only, zero lock files) ----------

    def _collect_compensation_tasks(
        self,
        log_path: Path,
        *,
        now_utc: datetime,
        candidates: list[IncidentCandidate],
        warnings: list[dict[str, str]],
    ) -> None:
        if not log_path.is_file():
            return
        try:
            lines = log_path.read_text(encoding="utf-8").splitlines()
        except Exception:
            self._record_unreadable(
                source_name="compensation_tasks",
                path=log_path,
                now_utc=now_utc,
                candidates=candidates,
                warnings=warnings,
            )
            return

        folded: dict[str, dict[str, Any]] = {}
        for line in lines:
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or not event.get("task_id"):
                continue
            task_id = str(event["task_id"])
            raw_err = event.get("error") or event.get("last_error") or event.get("reason")
            current = folded.get(task_id)
            if current is None:
                initial_status = str(event.get("status", "pending") or "pending").strip().lower()
                current = {
                    "task_id": task_id,
                    "account": event.get("account"),
                    "status": initial_status,
                    "was_unresolved": initial_status in {"pending", "failed", "running"},
                    "error": _coerce_raw_error_reason(raw_err, container=event),
                    "created_at": event.get("created_at"),
                    "updated_at": event.get("updated_at") or event.get("created_at"),
                }
                folded[task_id] = current
            else:
                if "status" in event:
                    new_status = str(event["status"] or "").strip().lower()
                    current["status"] = new_status
                    if new_status in {"pending", "failed", "running"}:
                        current["was_unresolved"] = True
                if raw_err not in (None, ""):
                    current["error"] = _coerce_raw_error_reason(raw_err, container=event)
                if "updated_at" in event:
                    current["updated_at"] = event["updated_at"]

        # Aggregate unfinished tasks per typed account scope so global tasks never collide with
        # an explicit account named 'global'.
        unfinished_scopes: set[tuple[str, ...]] = set()
        for task in folded.values():
            st = str(task.get("status") or "").strip().lower()
            if st in {"pending", "failed", "running"}:
                acc = sanitize_account(task.get("account"))
                unfinished_scopes.add(("account", acc) if acc else ("global",))

        for task in folded.values():
            status = str(task.get("status") or "").strip().lower()
            safe_acc = sanitize_account(task.get("account"))
            scope_key = safe_acc or "global"
            scope_tuple: tuple[str, ...] = ("account", safe_acc) if safe_acc else ("global",)
            label = f"account {safe_acc}" if safe_acc else "global scope"
            created_utc = normalize_timestamp_to_utc(task.get("created_at")) or _file_mtime_utc(log_path, now_utc)
            updated_utc = normalize_timestamp_to_utc(task.get("updated_at")) or created_utc

            if status == "prepared":
                continue
            if status == "resolved":
                if task.get("was_unresolved") and scope_tuple not in unfinished_scopes:
                    candidates.append(
                        IncidentCandidate(
                            category="compensation",
                            error_code="COMPENSATION_TASK_UNRESOLVED",
                            scope_key=scope_key,
                            severity="critical",
                            occurred_at_utc=updated_utc,
                            first_seen_at_utc=created_utc,
                            source="compensation_tasks.jsonl",
                            account=safe_acc,
                            summary=f"Partial-write compensation task resolved for {label}.",
                            suggested_readback_cmd="mino admin audit compensation list --include-resolved --json",
                            state="resolved",
                        )
                    )
                continue

            if status == "running":
                stuck_at = updated_utc + _COMPENSATION_RUNNING_STUCK_THRESHOLD
                if now_utc < stuck_at:
                    continue
                occurred_at = stuck_at
                first_seen = updated_utc
                summary = f"Compensation task is stuck in running state (> 10m) for {label}."
                reason = task.get("error") or "running state exceeded 10m threshold"
            elif status in {"pending", "failed"}:
                occurred_at = updated_utc
                first_seen = created_utc
                summary = f"Unresolved partial-write compensation task pending recovery for {label}."
                reason = task.get("error")
            else:
                continue

            candidates.append(
                IncidentCandidate(
                    category="compensation",
                    error_code="COMPENSATION_TASK_UNRESOLVED",
                    scope_key=scope_key,
                    severity="critical",
                    occurred_at_utc=occurred_at,
                    first_seen_at_utc=first_seen,
                    source="compensation_tasks.jsonl",
                    account=safe_acc,
                    summary=summary,
                    suggested_readback_cmd="mino admin audit compensation list --json",
                    error_reason=reason,
                )
            )
