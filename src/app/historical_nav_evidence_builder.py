"""Target-mode gate and 5-pillar historical NAV valuation evidence builder."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from src import config
from src.app.business_calendar_service import BusinessCalendarService
from src.app.historical_holdings_evidence_store import HistoricalHoldingsEvidenceStore
from src.app.nav_valuation_evidence_service import (
    NavValuationEvidenceStore,
    verify_replay_cash_flow_evidence_freshness,
)
from src.domain.nav.exchange_calendar import (
    CalendarUnavailableError,
    evaluate_account_markets_closed,
    market_session_close_utc,
    markets_for_holdings,
)
from src.domain.nav.holdings_evidence import (
    HoldingsEvidenceError,
    _canonical_holdings_digest,
    reconstruct_holdings_from_evidence,
)
from src.domain.nav_finality_contract import finality_validation_reason
from src.models import AssetType, Holding
from src.pricing.historical.resolver import HistoricalQuoteResolver


BEIJING_TZ = ZoneInfo("Asia/Shanghai")


class NonFutuMutationAuditError(RuntimeError):
    """Raised when authoritative non-Futu mutation history cannot be read fail-closed."""


def _ensure_utc(dt: Optional[Any]) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if isinstance(dt, str):
        parsed = _parse_iso_to_utc(dt)
        if parsed is None:
            raise ValueError(f"invalid ISO timestamp: {dt!r}")
        return parsed
    if dt.tzinfo is None:
        return dt.replace(tzinfo=BEIJING_TZ).astimezone(timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_iso_to_utc(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _ensure_utc(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _ensure_utc(parsed)


def _latest_market_close_utc(nav_date: date, markets: Sequence[str]) -> datetime:
    candidates = [market_session_close_utc(m, nav_date) for m in (markets or ("CN", "HK", "US"))]
    return max(candidates)


def classify_nav_target_mode(
    *,
    nav_date: date,
    run_now_utc: Optional[datetime],
    account: str,
    account_holdings: Sequence[Any],
    calendar: Any,
    account_meta: Optional[Mapping[str, Any]] = None,
    latest_non_futu_mutation_bj: Any = None,
    non_futu_mutation_audit_error: Optional[str] = None,
    is_explicit_date: bool = False,
    futu_profiles: Optional[Mapping[str, Any]] = None,
    futu_sync_failed: bool = False,
    futu_capture_checker: Optional[Callable[[], Mapping[str, Any]]] = None,
    manual_window_start_bj: str = "06:00",
    manual_window_end_bj: str = "09:00",
) -> dict[str, Any]:
    """Classify whether ``(account, nav_date)`` may use routine current capture, requires historical evidence,
    or is not yet due because one or more held exchange markets are still open.

    This gate applies uniformly across scheduled runs, manual ``daily-job``, and ``nav-recover``.
    """
    now_utc = _ensure_utc(run_now_utc)
    now_bj = now_utc.astimezone(BEIJING_TZ)
    held_markets = markets_for_holdings(account_holdings)

    # Step 1: Market actual session close gate FIRST across ALL entrypoints.
    close_check = evaluate_account_markets_closed(
        nav_date,
        now_utc,
        calendar=calendar,
        markets=held_markets,
    )
    if close_check["all_closed"] is None:
        return {
            "mode": "calendar_unknown",
            "eligible_routine": False,
            "eligible_historical": False,
            "reason": "calendar_unknown",
            "held_markets": list(held_markets),
            "market_close_check": close_check,
        }
    if close_check["all_closed"] is False:
        return {
            "mode": "not_due_market_open",
            "eligible_routine": False,
            "eligible_historical": False,
            "reason": "not_due_market_open",
            "open_markets": list(close_check.get("open_markets") or ()),
            "held_markets": list(held_markets),
            "market_close_check": close_check,
        }

    # Step 2: Explicit past date or date older than latest business day -> historical evidence required.
    default_target = calendar.default_nav_date(run_date=now_bj.date())
    if is_explicit_date and nav_date != default_target:
        return {
            "mode": "historical_evidence_required",
            "eligible_routine": False,
            "eligible_historical": True,
            "reason": "explicit_historical_date",
            "default_nav_date": default_target.isoformat(),
            "held_markets": list(held_markets),
            "market_close_check": close_check,
        }
    if nav_date != default_target:
        return {
            "mode": "historical_evidence_required",
            "eligible_routine": False,
            "eligible_historical": True,
            "reason": "not_latest_business_day",
            "default_nav_date": default_target.isoformat(),
            "held_markets": list(held_markets),
            "market_close_check": close_check,
        }

    # Step 3: Per-asset composed Futu + non-Futu routine capture checks.
    profiles = (
        dict(futu_profiles)
        if futu_profiles is not None
        else dict(config.get("futu.profiles") or {})
    )
    has_futu_assets = any(
        str(getattr(h, "broker", "") or "").strip() == "富途"
        and Decimal(str(getattr(h, "quantity", 0) or 0)) != 0
        for h in account_holdings
    )
    has_non_futu_assets = any(
        str(getattr(h, "broker", "") or "").strip() not in ("", "富途")
        and Decimal(str(getattr(h, "quantity", 0) or 0)) != 0
        for h in account_holdings
    )
    is_futu_profile = account in profiles
    requires_futu_gate = is_futu_profile or has_futu_assets

    acct_type = str(
        (account_meta or {}).get("sync_mode")
        or (account_meta or {}).get("account_type")
        or ""
    ).strip().lower()
    requires_non_futu_gate = (
        acct_type in {"manual", "hybrid"}
        or has_non_futu_assets
        or (not requires_futu_gate)
        or (latest_non_futu_mutation_bj is not None)
    )

    hm_bj = now_bj.strftime("%H:%M")

    # 3a. Futu portion
    futu_evidence = None
    if requires_futu_gate:
        if futu_sync_failed:
            return {
                "mode": "historical_evidence_required",
                "eligible_routine": False,
                "eligible_historical": True,
                "reason": "futu_sync_failed_no_stale_capture",
                "held_markets": list(held_markets),
                "market_close_check": close_check,
            }
        if callable(futu_capture_checker):
            try:
                futu_evidence = futu_capture_checker()
            except Exception as exc:
                return {
                    "mode": "historical_evidence_required",
                    "eligible_routine": False,
                    "eligible_historical": True,
                    "reason": "futu_capture_unavailable",
                    "detail": str(exc),
                    "held_markets": list(held_markets),
                    "market_close_check": close_check,
                }
        else:
            if not ("08:10" <= hm_bj < "09:00"):
                return {
                    "mode": "historical_evidence_required",
                    "eligible_routine": False,
                    "eligible_historical": True,
                    "reason": "outside_futu_routine_window",
                    "now_bj": now_bj.isoformat(),
                    "held_markets": list(held_markets),
                    "market_close_check": close_check,
                }

    # 3b. Non-Futu / manual portion (applies to BOTH manual AND hybrid accounts!)
    if requires_non_futu_gate:
        if non_futu_mutation_audit_error:
            return {
                "mode": "historical_evidence_required",
                "eligible_routine": False,
                "eligible_historical": True,
                "reason": "non_futu_mutation_audit_unavailable",
                "detail": str(non_futu_mutation_audit_error),
                "held_markets": list(held_markets),
                "market_close_check": close_check,
            }
        if not (manual_window_start_bj <= hm_bj <= manual_window_end_bj):
            return {
                "mode": "historical_evidence_required",
                "eligible_routine": False,
                "eligible_historical": True,
                "reason": "outside_manual_routine_window",
                "now_bj": now_bj.isoformat(),
                "window_bj": f"{manual_window_start_bj}-{manual_window_end_bj}",
                "held_markets": list(held_markets),
                "market_close_check": close_check,
            }

        non_futu_holdings = [
            h
            for h in account_holdings
            if str(getattr(h, "broker", "") or "").strip() != "富途"
        ]
        non_futu_markets = markets_for_holdings(non_futu_holdings) if non_futu_holdings else held_markets
        target_close_utc = _latest_market_close_utc(nav_date, non_futu_markets)

        mutation_timestamps: list[datetime] = []
        explicit_mut = _parse_iso_to_utc(latest_non_futu_mutation_bj)
        if explicit_mut is not None:
            mutation_timestamps.append(explicit_mut)
        if isinstance(account_meta, Mapping) and account_meta.get("manual_snapshot_at_utc"):
            snap_ts = _parse_iso_to_utc(account_meta.get("manual_snapshot_at_utc"))
            if snap_ts is not None:
                mutation_timestamps.append(snap_ts)
        for h in non_futu_holdings:
            val = getattr(h, "updated_at_utc", None)
            ts = _parse_iso_to_utc(val)
            if ts is not None:
                mutation_timestamps.append(ts)

        for ts in mutation_timestamps:
            ts_bj = ts.astimezone(BEIJING_TZ)
            # If a non-Futu holding was mutated after target_date's market close (e.g., Monday
            # morning edit while targeting Friday, or post-close mutation belonging to a newer day),
            # refuse routine current capture so newer positions never contaminate nav_date.
            if ts > target_close_utc and ts_bj.date() > nav_date:
                return {
                    "mode": "historical_evidence_required",
                    "eligible_routine": False,
                    "eligible_historical": True,
                    "reason": "non_futu_post_close_mutation",
                    "mutation_at_bj": ts_bj.isoformat(),
                    "target_close_bj": target_close_utc.astimezone(BEIJING_TZ).isoformat(),
                    "held_markets": list(held_markets),
                    "market_close_check": close_check,
                }

    return {
        "mode": "routine_current_capture",
        "eligible_routine": True,
        "eligible_historical": True,
        "reason": "routine_window_verified",
        "held_markets": list(held_markets),
        "market_close_check": close_check,
        **({"futu_evidence": futu_evidence} if futu_evidence is not None else {}),
    }


def _audit_payload_is_non_futu(raw_json: Optional[str]) -> bool:
    """Return True if a holding_audit_log JSON snapshot refers to a non-Futu holding (fail-closed on bad JSON)."""
    if raw_json in (None, ""):
        return False
    import json

    try:
        parsed = json.loads(str(raw_json))
    except (ValueError, TypeError):
        return True
    if not isinstance(parsed, Mapping):
        return True
    broker = str(parsed.get("broker") or "").strip()
    data_source = str(parsed.get("data_source") or "").strip().lower()
    if broker == "富途" or data_source == "futu_sync":
        return False
    return True


def extract_latest_non_futu_mutation_utc(storage: Any, account: str) -> Optional[datetime]:
    """Inspect SQLite ``holding_audit_log``, ``holdings``, and ``accounts`` for latest non-Futu mutation.

    Uses the real ``connection_manager.read_connection()`` API and FAILS CLOSED
    (raises ``NonFutuMutationAuditError``) if an active SQLite storage cannot be read.
    """
    timestamps: list[datetime] = []
    conn_mgr = getattr(storage, "connection_manager", None) or getattr(storage, "_conn_manager", None)
    read_ctx = getattr(conn_mgr, "read_connection", None) if conn_mgr is not None else None
    if conn_mgr is not None and callable(read_ctx):
        try:
            with read_ctx() as conn:
                tables = {
                    str(r[0])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "holding_audit_log" in tables:
                    audit_rows = conn.execute(
                        """
                        SELECT entity_type, before_json, after_json, created_at_utc
                        FROM holding_audit_log
                        WHERE account = ? AND entity_type = 'holding'
                        ORDER BY audit_id DESC
                        """,
                        (account,),
                    ).fetchall()
                    for row in audit_rows:
                        before_raw = row[1]
                        after_raw = row[2]
                        created_raw = row[3]
                        if _audit_payload_is_non_futu(before_raw) or _audit_payload_is_non_futu(after_raw):
                            parsed = _parse_iso_to_utc(created_raw)
                            if parsed is not None:
                                timestamps.append(parsed)
                if "holdings" in tables:
                    holding_cols = {
                        str(r[1])
                        for r in conn.execute("PRAGMA table_info(holdings)").fetchall()
                    }
                    if "updated_at_utc" in holding_cols:
                        row2 = conn.execute(
                            """
                            SELECT MAX(updated_at_utc)
                            FROM holdings
                            WHERE account = ? AND COALESCE(broker, '') != '富途'
                            """,
                            (account,),
                        ).fetchone()
                        if row2 is not None and row2[0]:
                            parsed = _parse_iso_to_utc(row2[0])
                            if parsed is not None:
                                timestamps.append(parsed)
                if "accounts" in tables:
                    acct_cols = {
                        str(r[1])
                        for r in conn.execute("PRAGMA table_info(accounts)").fetchall()
                    }
                    if "manual_snapshot_at_utc" in acct_cols:
                        row3 = conn.execute(
                            "SELECT manual_snapshot_at_utc FROM accounts WHERE account_id = ?",
                            (account,),
                        ).fetchone()
                        if row3 is not None and row3[0]:
                            parsed = _parse_iso_to_utc(row3[0])
                            if parsed is not None:
                                timestamps.append(parsed)
        except Exception as exc:
            raise NonFutuMutationAuditError(
                f"failed to audit non-Futu holding mutations for {account}: {exc}"
            ) from exc
    return max(timestamps) if timestamps else None


@dataclass(frozen=True)
class HistoricalEvidenceBuildResult:
    success: bool
    account: str
    nav_date: str
    status: str
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    normalized_valuation: Any = None
    cash_flow_dataset: Any = None
    prepared_evidence: Optional[dict[str, Any]] = None
    reconstructed_holdings: Optional[tuple[Holding, ...]] = None
    holdings_provenance: Optional[dict[str, Any]] = None
    quote_resolution: Any = None
    reused_valuation_ref: Optional[str] = None
    details: Optional[dict[str, Any]] = None


class HistoricalNavEvidenceBuilder:
    """Assemble and validate all 5 pillars for one historical NAV date without writing business tables."""

    def __init__(
        self,
        *,
        storage: Any,
        portfolio: Any,
        quote_resolver: HistoricalQuoteResolver,
        holdings_evidence_store: Optional[HistoricalHoldingsEvidenceStore] = None,
        valuation_evidence_store: Optional[NavValuationEvidenceStore] = None,
        operation_state_store: Any = None,
    ) -> None:
        self.storage = storage
        self.portfolio = portfolio
        self.quote_resolver = quote_resolver
        self.holdings_evidence_store = holdings_evidence_store or HistoricalHoldingsEvidenceStore()
        self.valuation_evidence_store = valuation_evidence_store or NavValuationEvidenceStore()
        self.operation_state_store = operation_state_store

    def _required_brokers(
        self,
        account: str,
        *,
        base_holdings: Optional[Sequence[Holding]] = None,
        checkpoint_holdings: Optional[Sequence[Holding]] = None,
    ) -> set[str]:
        brokers: set[str] = set()
        for seq in (
            self.storage.get_holdings(account=account, include_empty=False) or (),
            base_holdings or (),
            checkpoint_holdings or (),
        ):
            for h in seq:
                b = str(getattr(h, "broker", "") or "").strip()
                if b:
                    brokers.add(b)
        return brokers

    @staticmethod
    def _infer_snapshot_asset_type(
        snap: Any,
        *,
        known_types_by_key: Mapping[tuple[str, str], AssetType],
        known_types_by_id: Mapping[str, AssetType],
    ) -> AssetType:
        explicit = getattr(snap, "asset_type", None)
        if explicit is not None:
            return explicit if isinstance(explicit, AssetType) else AssetType(str(explicit))
        key = (str(snap.broker), str(snap.asset_id))
        if key in known_types_by_key:
            return known_types_by_key[key]
        aid = str(snap.asset_id).strip()
        if aid in known_types_by_id:
            return known_types_by_id[aid]
        if getattr(snap, "contract_multiplier", None):
            return AssetType.OPTION
        upper = aid.upper()
        if upper.endswith("-CASH"):
            return AssetType.CASH
        if upper.endswith("-MMF"):
            return AssetType.MMF
        ccy = str(getattr(snap, "currency", "CNY") or "CNY").upper()
        if ccy == "HKD" and aid.isdigit() and len(aid) == 5:
            return AssetType.HK_STOCK
        if ccy == "USD":
            return AssetType.US_STOCK
        if ccy == "CNY" and aid.isdigit() and len(aid) == 6:
            from src.pricing.classifier import is_etf

            if is_etf(aid):
                return AssetType.EXCHANGE_FUND
            if str(getattr(snap, "source", "") or "").lower().startswith("eastmoney"):
                return AssetType.OTC_FUND
            return AssetType.A_STOCK
        return AssetType.OTHER

    def _snapshot_holdings_on_date(self, account: str, as_of: date) -> Optional[list[Holding]]:
        reader = getattr(self.storage, "list_holding_snapshots_fresh", None) or getattr(
            self.storage, "get_holding_snapshots", None
        )
        snaps = (reader(account=account, as_of=as_of.isoformat()) if callable(reader) else []) or []
        if not snaps:
            return None
        current = self.storage.get_holdings(account=account, include_empty=True) or []
        known_by_key = {(str(h.broker), str(h.asset_id)): h.asset_type for h in current}
        known_by_id = {str(h.asset_id): h.asset_type for h in current}
        out: list[Holding] = []
        for s in snaps:
            qty = getattr(s, "exact_quantity", None)
            if qty is None:
                qty = Decimal(str(s.quantity))
            inferred_type = self._infer_snapshot_asset_type(
                s,
                known_types_by_key=known_by_key,
                known_types_by_id=known_by_id,
            )
            h = Holding(
                asset_id=str(s.asset_id),
                asset_name=str(s.asset_name or s.asset_id),
                asset_type=inferred_type,
                account=account,
                broker=str(s.broker),
                quantity=float(qty),
                currency=str(s.currency).upper(),
                avg_cost=getattr(s, "avg_cost", None),
                contract_multiplier=getattr(s, "contract_multiplier", None),
            )
            object.__setattr__(h, "_exact_quantity", Decimal(str(qty)))
            object.__setattr__(h, "quantity_exact", str(qty))
            out.append(h)
        return out

    def _confirmed_external_cash_deltas(
        self,
        account: str,
        *,
        base_date: date,
        end_date: date,
        base_holdings: Sequence[Holding],
    ) -> list[dict[str, Any]]:
        """Collect confirmed external cash flow deltas in ``(base_date, end_date]`` without double counting."""
        get_cf = getattr(self.storage, "get_cash_flows", None)
        if not callable(get_cf):
            return []
        flows = get_cf(account=account, start_date=base_date, end_date=end_date) or []

        # Index unique cash holding per currency from base_holdings for fallback target resolution
        cash_by_ccy: dict[str, list[Holding]] = {}
        for h in base_holdings:
            if h.asset_type in {AssetType.CASH, AssetType.MMF}:
                cash_by_ccy.setdefault(str(h.currency).upper(), []).append(h)

        deltas: list[dict[str, Any]] = []
        for cf in flows:
            cf_date = cf.flow_date if isinstance(cf.flow_date, date) else date.fromisoformat(str(cf.flow_date)[:10])
            if not (base_date < cf_date <= end_date):
                continue
            status = str(getattr(cf, "status", "CONFIRMED") or "CONFIRMED").upper()
            if status in {"CANCELLED", "VOID", "DELETED", "REJECTED"}:
                continue
            flow_type = getattr(cf, "flow_type", None)
            flow_type_val = flow_type.value if hasattr(flow_type, "value") else str(flow_type or "")
            raw_amt = Decimal(str(getattr(cf, "amount", 0)))
            if flow_type_val.upper() == "DEPOSIT":
                signed_delta = abs(raw_amt)
            elif flow_type_val.upper() == "WITHDRAW":
                signed_delta = -abs(raw_amt)
            else:
                continue
            if signed_delta == 0:
                continue

            ccy = str(getattr(cf, "currency", "CNY") or "CNY").upper()
            details = dict(getattr(cf, "details", None) or {})
            broker = str(
                getattr(cf, "broker", None)
                or details.get("target_broker")
                or details.get("broker")
                or ""
            ).strip()
            asset_id = str(details.get("target_asset_id") or details.get("balance_asset_id") or "").strip()
            asset_name = str(details.get("target_asset_name") or "").strip()
            asset_type = str(details.get("target_asset_type") or AssetType.CASH.value).strip()

            if not broker or not asset_id:
                candidates = cash_by_ccy.get(ccy) or []
                if broker:
                    candidates = [c for c in candidates if c.broker == broker]
                cash_only = [c for c in candidates if c.asset_type == AssetType.CASH]
                pool = cash_only if cash_only else candidates
                if len(pool) == 1:
                    broker = pool[0].broker
                    asset_id = pool[0].asset_id
                    asset_name = pool[0].asset_name
                    asset_type = pool[0].asset_type.value
                elif len(pool) > 1:
                    raise HoldingsEvidenceError(
                        "ambiguous_external_cash_flow_target",
                        f"multiple {ccy} cash accounts exist for external cash flow on {cf_date.isoformat()}; specify target_broker/target_asset_id",
                    )
                else:
                    raise HoldingsEvidenceError(
                        "missing_external_cash_flow_target",
                        f"no {ccy} cash holding found for external cash flow on {cf_date.isoformat()}",
                    )

            deltas.append({
                "flow_date": cf_date.isoformat(),
                "broker": broker,
                "asset_id": asset_id,
                "asset_name": asset_name or asset_id,
                "asset_type": asset_type,
                "currency": ccy,
                "delta": str(signed_delta),
                "cash_flow_record_id": getattr(cf, "record_id", None),
            })
        return deltas

    def _find_archived_pending_valuation_ref(self, account: str, nav_date: date) -> Optional[str]:
        if self.operation_state_store is None:
            return None
        day_str = nav_date.isoformat()
        finder = getattr(self.operation_state_store, "find_latest_pending_valuation_ref", None)
        if callable(finder):
            return finder(account, day_str)
        entries = self.operation_state_store.list_nav_run_ledger(account, limit=2000)
        for entry in entries:
            if entry.get("nav_date") != day_str:
                continue
            ref = entry.get("valuation_ref")
            if ref and entry.get("status") in {"blocked_by_prior_gap", "captured_pending_prior_gap"}:
                return str(ref)
        return None

    def _check_valid_prior_lifecycle_nav(self, account: str, nav_date: date) -> tuple[bool, Optional[str]]:
        """Verify latest prior row exists in the same open lifecycle segment and is formal (final/initial)."""
        navs = self.storage.get_nav_history(account, days=99999) or []
        prior = [n for n in navs if n.date < nav_date]
        if not prior:
            return False, "missing_prior_nav"
        prior.sort(key=lambda n: n.date)
        latest_date = prior[-1].date
        same_day = [n for n in prior if n.date == latest_date]
        if len(same_day) > 1:
            return False, "non_final_prior_nav"
        latest_prior = same_day[0]
        details = dict(getattr(latest_prior, "details", None) or {})
        fin = details.get("finality") if isinstance(details.get("finality"), Mapping) else {}
        fin_status = str(fin.get("status") or "").strip().lower()
        if fin_status == "closed":
            return False, "missing_prior_nav"
        if fin_status == "initial":
            return True, None
        reason = finality_validation_reason(fin, target_date=latest_date, expected_status="final")
        if reason is None:
            snap_status = details.get("snapshot_status")
            if details.get("snapshot_persisted") is False or (
                snap_status is not None and snap_status != "complete"
            ):
                return False, "non_final_prior_nav"
            return True, None
        if len(prior) == 1 and not fin_status:
            return True, None
        return False, "non_final_prior_nav"

    def build(
        self,
        *,
        account: str,
        nav_date: date,
        run_id: str,
        calendar: BusinessCalendarService,
        now_utc: Optional[datetime] = None,
        outbound_now_utc: Optional[datetime] = None,
        existing_verified_prices: Optional[Mapping[str, Mapping[str, Any]]] = None,
        explicit_fx_rates: Optional[Mapping[str, Any]] = None,
        allow_agent_supplement: bool = True,
        require_prior_nav: bool = True,
    ) -> HistoricalEvidenceBuildResult:
        """Build verified historical valuation evidence for ``(account, nav_date)`` fail-closed."""
        effective_now = _ensure_utc(now_utc)
        # Finding 18: Reuse caller's operation-scoped calendar directly (do NOT wipe cache by re-forking!)
        op_calendar = calendar
        day_str = nav_date.isoformat()

        # Pre-check 0: Verify target date is actually a confirmed trading day (at least 1 of CN/HK/US open).
        try:
            cal_info = op_calendar.explain(nav_date)
        except (CalendarUnavailableError, Exception) as exc:
            if isinstance(exc, CalendarUnavailableError) or isinstance(getattr(exc, "market_errors", None), Mapping):
                return HistoricalEvidenceBuildResult(
                    success=False,
                    account=account,
                    nav_date=day_str,
                    status="calendar_unknown",
                    error_code="calendar_unknown",
                    error_message=f"{day_str} 交易所日历未核实，停止历史补算",
                    details={"error": str(exc)},
                )
            raise
        if not bool(getattr(op_calendar, "is_verified", True)):
            return HistoricalEvidenceBuildResult(
                success=False,
                account=account,
                nav_date=day_str,
                status="calendar_unknown",
                error_code="calendar_unknown",
                error_message=f"{day_str} 交易所日历未核实，停止历史补算",
            )
        if not bool(cal_info.get("business_day")):
            return HistoricalEvidenceBuildResult(
                success=False,
                account=account,
                nav_date=day_str,
                status="closed_market_day",
                error_code="closed_market_day",
                error_message=f"{day_str} CN/HK/US 全市场休市，不具备历史净值补算资格",
                details={"calendar": cal_info},
            )

        # Pre-check 1: Market close check on known account holdings FIRST (blocks live-session dates
        # BEFORE any quote or Agent supplement query!).
        current_holdings = self.storage.get_holdings(account=account, include_empty=False) or []
        prelim_markets = markets_for_holdings(current_holdings)
        close_check = evaluate_account_markets_closed(
            nav_date,
            effective_now,
            calendar=op_calendar,
            markets=prelim_markets,
        )
        if close_check["all_closed"] is None:
            return HistoricalEvidenceBuildResult(
                success=False,
                account=account,
                nav_date=day_str,
                status="calendar_unknown",
                error_code="calendar_unknown",
                error_message=f"{day_str} 交易所日历未核实，停止历史补算",
                details={"market_close_check": close_check},
            )
        if close_check["all_closed"] is False:
            return HistoricalEvidenceBuildResult(
                success=False,
                account=account,
                nav_date=day_str,
                status="not_due_market_open",
                error_code="not_due_market_open",
                error_message=f"{day_str} 涉及市场尚未收盘（{','.join(close_check.get('open_markets') or ())}），禁止定稿或补证",
                details={"market_close_check": close_check},
            )

        # Pillar 1: Prior lifecycle NAV must exist and be formal (final/initial)
        if require_prior_nav:
            prior_ok, prior_err = self._check_valid_prior_lifecycle_nav(account, nav_date)
            if not prior_ok:
                return HistoricalEvidenceBuildResult(
                    success=False,
                    account=account,
                    nav_date=day_str,
                    status=prior_err or "missing_prior_nav",
                    error_code=prior_err or "missing_prior_nav",
                    error_message=(
                        f"{day_str} 前序净值记录非正式定稿，阻断后续补算"
                        if prior_err == "non_final_prior_nav"
                        else f"{day_str} 缺少同生命周期前序有效净值"
                    ),
                )

        # Check for already-archived daily_pending_prior_gap valuation_ref first!
        archived_ref = self._find_archived_pending_valuation_ref(account, nav_date)
        skipped_archived_info: Optional[dict[str, Any]] = None
        archived_artifact_for_checks: Optional[Mapping[str, Any]] = None
        archived_business_digest_for_checks: Optional[str] = None
        archived_ref_for_checks: Optional[str] = None
        if archived_ref:
            try:
                loaded = self.valuation_evidence_store.load(
                    archived_ref,
                    expected_account=account,
                    expected_nav_date=nav_date,
                )
            except Exception as exc:
                return HistoricalEvidenceBuildResult(
                    success=False,
                    account=account,
                    nav_date=day_str,
                    status="archived_evidence_invalid",
                    error_code="archived_evidence_invalid",
                    error_message=f"{day_str} 已封存估值证据损坏或校验失败，拒绝静默忽略或重建: {exc}",
                    details={"valuation_ref": archived_ref},
                )
            archived_artifact = loaded["artifact"]
            archived_norm = loaded["normalized_valuation"]
            archived_business_holdings: list[Holding] = []
            for row in getattr(archived_norm, "rows", ()) or ():
                qty_dec = Decimal(str(row.quantity))
                if qty_dec == 0:
                    continue
                atype = row.asset_type if isinstance(row.asset_type, AssetType) else AssetType(str(row.asset_type))
                h_obj = Holding(
                    asset_id=str(row.asset_id),
                    asset_name=str(row.asset_name or row.asset_id),
                    asset_type=atype,
                    account=account,
                    broker=str(row.broker),
                    quantity=float(qty_dec),
                    currency=str(row.currency).upper(),
                    contract_multiplier=row.contract_multiplier,
                )
                object.__setattr__(h_obj, "_exact_quantity", qty_dec)
                object.__setattr__(h_obj, "quantity_exact", str(qty_dec))
                archived_business_holdings.append(h_obj)
            archived_business_digest = _canonical_holdings_digest(archived_business_holdings)

            unpriced_archived = [
                row
                for row in (getattr(archived_norm, "rows", ()) or ())
                if not row.is_priced
            ]
            if unpriced_archived:
                if archived_artifact.get("preparation") != "daily_pending_prior_gap":
                    return HistoricalEvidenceBuildResult(
                        success=False,
                        account=account,
                        nav_date=day_str,
                        status="archived_evidence_invalid",
                        error_code="archived_evidence_invalid",
                        error_message=(
                            f"{day_str} 已封存估值证据存在未定价持仓，无法作为有效证据复用"
                        ),
                        details={
                            "valuation_ref": archived_ref,
                            "missing_assets": sorted(
                                {str(r.asset_id) for r in unpriced_archived}
                            ),
                        },
                    )
                skipped_archived_info = {
                    "skipped_incomplete_valuation_ref": archived_ref,
                    "skipped_reason": "archived_evidence_incomplete_prices",
                    "missing_assets": sorted(
                        {str(r.asset_id) for r in unpriced_archived}
                    ),
                }
                archived_artifact_for_checks = archived_artifact
                archived_business_digest_for_checks = archived_business_digest
                archived_ref_for_checks = archived_ref
            else:
                try:
                    archived_norm.target_digest(as_of=day_str)
                except Exception as exc:
                    return HistoricalEvidenceBuildResult(
                        success=False,
                        account=account,
                        nav_date=day_str,
                        status="archived_evidence_invalid",
                        error_code="archived_evidence_invalid",
                        error_message=f"{day_str} 已封存估值证据快照校验失败，拒绝静默忽略或重建: {exc}",
                        details={"valuation_ref": archived_ref},
                    )
                dataset = self.portfolio.build_cash_flow_dataset(
                    account=account,
                    nav_date=nav_date,
                    run_id=run_id,
                    calendar=op_calendar,
                )
                if not dataset.complete:
                    return HistoricalEvidenceBuildResult(
                        success=False,
                        account=account,
                        nav_date=day_str,
                        status="cash_flow_dataset_blocked",
                        error_code="cash_flow_dataset_blocked",
                        error_message=f"{day_str} 现金流数据集存在未完成或阻断项",
                    )
                fresh_ok, fresh_code, fresh_msg = verify_replay_cash_flow_evidence_freshness(
                    archived_artifact,
                    dataset,
                )
                if not fresh_ok:
                    return HistoricalEvidenceBuildResult(
                        success=False,
                        account=account,
                        nav_date=day_str,
                        status=fresh_code or "archived_evidence_cash_flow_drifted",
                        error_code=fresh_code or "archived_evidence_cash_flow_drifted",
                        error_message=fresh_msg or f"{day_str} 已封存估值证据的现金流或汇率确认指纹已变化，拒绝复用",
                    )
                # Cross-check archived valuation's canonical business holdings projection against
                # any submitted holdings evidence for nav_date (same 6-field business digest on both sides!).
                submitted_candidates = self.holdings_evidence_store.find_candidates_for_date(account, nav_date)
                if submitted_candidates:
                    candidate_digests: set[str] = set()
                    for cand in submitted_candidates:
                        try:
                            base_h = None
                            cp_h = None
                            ext_d: list[dict[str, Any]] = []
                            if cand["mode"] == "window_change_declaration":
                                bd = date.fromisoformat(cand["base_snapshot_date"])
                                ed = date.fromisoformat(cand["end_date"])
                                base_h = self._snapshot_holdings_on_date(account, bd)
                                if base_h is None:
                                    continue
                                cp_h = self._snapshot_holdings_on_date(account, ed)
                                ext_d = self._confirmed_external_cash_deltas(
                                    account,
                                    base_date=bd,
                                    end_date=ed,
                                    base_holdings=base_h,
                                )
                            req_b = self._required_brokers(account, base_holdings=base_h, checkpoint_holdings=cp_h)
                            rec = reconstruct_holdings_from_evidence(
                                cand,
                                account=account,
                                target_date=nav_date,
                                required_brokers=req_b,
                                base_snapshot_holdings=base_h,
                                confirmed_external_cash_deltas=ext_d,
                                post_window_checkpoint_holdings=cp_h,
                            )
                            candidate_digests.add(_canonical_holdings_digest(rec.holdings))
                        except HoldingsEvidenceError:
                            continue
                    if len(candidate_digests) > 1 or (
                        candidate_digests
                        and any(d != archived_business_digest for d in candidate_digests)
                    ):
                        return HistoricalEvidenceBuildResult(
                            success=False,
                            account=account,
                            nav_date=day_str,
                            status="holdings_evidence_conflict",
                            error_code="holdings_evidence_conflict",
                            error_message=(
                                f"{day_str} 已封存估值证据持仓摘要与新提交历史持仓证据冲突，拒绝静默复用"
                            ),
                            details={
                                "valuation_ref": archived_ref,
                                "archived_holdings_digest": archived_business_digest,
                                "submitted_holdings_digests": sorted(candidate_digests),
                            },
                        )
                return HistoricalEvidenceBuildResult(
                    success=True,
                    account=account,
                    nav_date=day_str,
                    status="reused_archived_evidence",
                    normalized_valuation=archived_norm,
                    cash_flow_dataset=dataset,
                    prepared_evidence={
                        "valuation_ref": archived_ref,
                        "artifact_digest": loaded["artifact_digest"],
                        "artifact": archived_artifact,
                    },
                    reused_valuation_ref=archived_ref,
                )

        # Pillar 2: Full-account historical holdings via HistoricalHoldingsEvidenceStore
        candidates = self.holdings_evidence_store.find_candidates_for_date(account, nav_date)
        if not candidates:
            return HistoricalEvidenceBuildResult(
                success=False,
                account=account,
                nav_date=day_str,
                status="missing_holdings_evidence",
                error_code="missing_holdings_evidence",
                error_message=(
                    (
                        f"{day_str} 已封存的晨间估值证据存在未定价持仓已跳过复用，"
                        f"且缺少已核验的历史持仓证据；请使用 `mino admin job nav-evidence "
                        f"--account {account} --nav-date {day_str} --source-valuation-ref ...` "
                        f"补齐收盘价，或通过 `mino admin job nav-holdings-evidence submit --account {account}` 提交历史持仓证据"
                    )
                    if skipped_archived_info is not None
                    else (
                        f"{day_str} 缺少已核验的历史持仓证据（禁止用当前持仓、前日净值或同步摘要代填）；"
                        f"请通过 `mino admin job nav-holdings-evidence submit --account {account}` 提交对应窗口或快照"
                    )
                ),
                details=skipped_archived_info,
            )

        # Finding 06: Evaluate ALL eligible evidence candidates and BLOCK if two valid bundles disagree!
        valid_reconstructions: list[tuple[dict[str, Any], Any, str]] = []
        last_error: Optional[HoldingsEvidenceError] = None
        for candidate in candidates:
            try:
                base_holdings = None
                checkpoint_holdings = None
                external_deltas: list[dict[str, Any]] = []
                if candidate["mode"] == "window_change_declaration":
                    base_d = date.fromisoformat(candidate["base_snapshot_date"])
                    end_d = date.fromisoformat(candidate["end_date"])
                    base_holdings = self._snapshot_holdings_on_date(account, base_d)
                    if base_holdings is None:
                        raise HoldingsEvidenceError(
                            "missing_base_snapshot",
                            f"confirmed baseline holdings_snapshot missing for {base_d.isoformat()}",
                        )
                    checkpoint_holdings = self._snapshot_holdings_on_date(account, end_d)
                    external_deltas = self._confirmed_external_cash_deltas(
                        account,
                        base_date=base_d,
                        end_date=end_d,
                        base_holdings=base_holdings,
                    )
                req_brokers = self._required_brokers(
                    account,
                    base_holdings=base_holdings,
                    checkpoint_holdings=checkpoint_holdings,
                )
                rec = reconstruct_holdings_from_evidence(
                    candidate,
                    account=account,
                    target_date=nav_date,
                    required_brokers=req_brokers,
                    base_snapshot_holdings=base_holdings,
                    confirmed_external_cash_deltas=external_deltas,
                    post_window_checkpoint_holdings=checkpoint_holdings,
                )
                digest = _canonical_holdings_digest(rec.holdings)
                valid_reconstructions.append((candidate, rec, digest))
            except HoldingsEvidenceError as exc:
                last_error = exc
                continue

        if not valid_reconstructions:
            code = last_error.code if last_error is not None else "missing_holdings_evidence"
            msg = str(last_error) if last_error is not None else f"{day_str} 历史持仓证据未通过校验"
            return HistoricalEvidenceBuildResult(
                success=False,
                account=account,
                nav_date=day_str,
                status=code,
                error_code=code,
                error_message=msg,
                details=last_error.details if last_error is not None else None,
            )

        distinct_digests = {dig for _, _, dig in valid_reconstructions}
        if len(distinct_digests) > 1:
            return HistoricalEvidenceBuildResult(
                success=False,
                account=account,
                nav_date=day_str,
                status="holdings_evidence_conflict",
                error_code="holdings_evidence_conflict",
                error_message=(
                    f"{day_str} 存在多份有效历史持仓证据且重建结果冲突，已停止计算；"
                    "请核实并清理冲突的历史持仓证明后再重试"
                ),
                details={
                    "conflicting_evidence_refs": [
                        str(cand.get("evidence_ref") or cand.get("evidence_id") or "")
                        for cand, _, _ in valid_reconstructions
                    ],
                    "distinct_holdings_digests": sorted(distinct_digests),
                },
            )
        reconstructed = valid_reconstructions[0][1]
        reconstructed_digest = valid_reconstructions[0][2]

        # R1-1: Even when an incomplete daily_pending_prior_gap archive was skipped for
        # price reuse, its sealed business holdings MUST still agree with submitted evidence!
        if (
            archived_business_digest_for_checks is not None
            and reconstructed_digest != archived_business_digest_for_checks
        ):
            return HistoricalEvidenceBuildResult(
                success=False,
                account=account,
                nav_date=day_str,
                status="holdings_evidence_conflict",
                error_code="holdings_evidence_conflict",
                error_message=(
                    f"{day_str} 已封存估值证据持仓摘要与新提交历史持仓证据冲突，拒绝静默覆盖重建"
                ),
                details={
                    "valuation_ref": archived_ref_for_checks,
                    "archived_holdings_digest": archived_business_digest_for_checks,
                    "submitted_holdings_digests": [reconstructed_digest],
                },
            )

        # Re-check market close on actual reconstructed holdings markets BEFORE any quote/Agent call!
        reconstructed_markets = markets_for_holdings(reconstructed.holdings)
        reconstructed_close = evaluate_account_markets_closed(
            nav_date,
            effective_now,
            calendar=op_calendar,
            markets=reconstructed_markets,
        )
        if reconstructed_close["all_closed"] is None:
            return HistoricalEvidenceBuildResult(
                success=False,
                account=account,
                nav_date=day_str,
                status="calendar_unknown",
                error_code="calendar_unknown",
                error_message=f"{day_str} 交易所日历未核实",
                details={"market_close_check": reconstructed_close},
            )
        if reconstructed_close["all_closed"] is False:
            return HistoricalEvidenceBuildResult(
                success=False,
                account=account,
                nav_date=day_str,
                status="not_due_market_open",
                error_code="not_due_market_open",
                error_message=f"{day_str} 持仓涉及市场尚未收盘（{','.join(reconstructed_close.get('open_markets') or ())}）",
                details={"market_close_check": reconstructed_close},
            )

        # Pillar 3: Fresh CashFlowDatasetSnapshot
        dataset = self.portfolio.build_cash_flow_dataset(
            account=account,
            nav_date=nav_date,
            run_id=run_id,
            calendar=op_calendar,
        )
        if not dataset.complete:
            return HistoricalEvidenceBuildResult(
                success=False,
                account=account,
                nav_date=day_str,
                status="cash_flow_dataset_blocked",
                error_code="cash_flow_dataset_blocked",
                error_message=f"{day_str} 现金流数据存在待确认汇率或未完成条目",
            )
        # R1-2: Even when an incomplete daily_pending_prior_gap archive was skipped for
        # price reuse, verify BOTH financial and FX confirmation fingerprints have not drifted!
        if archived_artifact_for_checks is not None:
            fresh_ok, fresh_code, fresh_msg = verify_replay_cash_flow_evidence_freshness(
                archived_artifact_for_checks,
                dataset,
            )
            if not fresh_ok:
                return HistoricalEvidenceBuildResult(
                    success=False,
                    account=account,
                    nav_date=day_str,
                    status=fresh_code or "archived_evidence_cash_flow_drifted",
                    error_code=fresh_code or "archived_evidence_cash_flow_drifted",
                    error_message=(
                        fresh_msg
                        or f"{day_str} 已封存估值证据的现金流或汇率确认指纹已变化，拒绝重建"
                    ),
                    details={"valuation_ref": archived_ref_for_checks},
                )

        # Pillars 4 & 5: Historical unadjusted quotes + on-demand historical FX (+ independent Agent supplement)
        # Outbound Agent dispatch MUST ALWAYS verify market close against REAL server clock (`outbound_now_utc`),
        # so dry_run preview clock overrides can NEVER trigger outbound Agent calls before real market close!
        effective_allow_agent = bool(allow_agent_supplement)
        if effective_allow_agent and outbound_now_utc is not None:
            real_close = evaluate_account_markets_closed(
                nav_date,
                _ensure_utc(outbound_now_utc),
                calendar=op_calendar,
                markets=reconstructed_markets,
            )
            if real_close["all_closed"] is not True:
                effective_allow_agent = False

        quote_res = self.quote_resolver.resolve(
            reconstructed.holdings,
            nav_date=nav_date,
            valuation_as_of=effective_now.isoformat(),
            existing_verified_prices=existing_verified_prices,
            explicit_fx_rates=explicit_fx_rates,
            allow_agent_supplement=effective_allow_agent,
            calendar=op_calendar,
            now_utc=effective_now,
        )
        if not quote_res.success:
            if quote_res.conflicts:
                code = "quote_source_conflict"
                msg = f"{day_str} 历史行情多源冲突，已停止计算"
            elif quote_res.missing_fx:
                code = "missing_historical_fx"
                msg = f"{day_str} 缺少所需币种的历史汇率"
            elif quote_res.agent_supplement_status == "agent_supplement_unconfigured":
                code = "agent_supplement_unconfigured"
                msg = quote_res.agent_supplement_guidance or f"{day_str} 缺少历史收盘价且 Agent 补证未配置执行器"
            else:
                code = "missing_historical_quotes"
                msg = f"{day_str} 缺少合格历史收盘价证据"
            return HistoricalEvidenceBuildResult(
                success=False,
                account=account,
                nav_date=day_str,
                status=code,
                error_code=code,
                error_message=msg,
                quote_resolution=quote_res,
                details={
                    "missing_quotes": quote_res.missing_quotes,
                    "missing_fx": quote_res.missing_fx,
                    "conflicts": quote_res.conflicts,
                    "provider_trace": quote_res.provider_trace,
                    "agent_supplement_status": quote_res.agent_supplement_status,
                    "agent_supplement_guidance": quote_res.agent_supplement_guidance,
                },
            )

        # Build canonical NormalizedValuationSnapshot via ValuationService
        provenance = {
            **reconstructed.provenance,
            "historical_quote_trace": quote_res.provider_trace,
            "historical_fx_evidence": quote_res.fx_evidence,
        }
        normalized = self.portfolio.valuation_service.calculate_normalized_valuation(
            account=account,
            fetch_prices=False,
            holdings=reconstructed.holdings,
            price_snapshot=quote_res.prices,
            holdings_provenance=provenance,
            valuation_fx={k: str(v) for k, v in quote_res.fx_rates.items()} if quote_res.fx_rates else None,
            option_nav_date=nav_date,
            calendar=op_calendar,
        )
        normalized.assert_official_eligible(expected_source="valuation_service")

        snapshot_time = effective_now.isoformat()
        prepared = self.valuation_evidence_store.prepare(
            account=account,
            nav_date=nav_date,
            source_run_id=run_id,
            snapshot_time=snapshot_time,
            holdings_digest=reconstructed.holdings_digest,
            cash_flow_financial_fingerprint=dataset.financial_fingerprint,
            source_effect_store_revision=dataset.effect_store_revision,
            normalized_valuation=normalized,
            preparation="historical_gap_recovery",
            captured_at=snapshot_time,
            target_period_evidence={
                "source_mode": reconstructed.source_mode,
                "holdings_evidence_digest": reconstructed.evidence_digest,
                "fx_confirmation_fingerprint": dataset.fx_confirmation_fingerprint,
                "historical_fx_evidence": quote_res.fx_evidence,
                "quote_provider_trace": quote_res.provider_trace,
            },
        )
        return HistoricalEvidenceBuildResult(
            success=True,
            account=account,
            nav_date=day_str,
            status="evidence_ready",
            normalized_valuation=normalized,
            cash_flow_dataset=dataset,
            prepared_evidence=prepared,
            reconstructed_holdings=reconstructed.holdings,
            holdings_provenance=provenance,
            quote_resolution=quote_res,
        )
