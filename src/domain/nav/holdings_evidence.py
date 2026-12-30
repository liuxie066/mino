"""Pure domain validation and reconstruction for local historical holdings evidence.

Supports two strictly distinct modes under ``mino.historical_holdings_evidence.v1``:
1. ``dated_full_snapshot``: standalone full-account snapshot for an exact ``as_of``
   date (positions + cash/MMF/pending balances across all brokers; does NOT
   require a prior baseline snapshot).
2. ``window_change_declaration``: depends on a persisted confirmed baseline
   ``holdings_snapshot(account, base_snapshot_date)`` and declares either
   zero non-cash position changes or complete dated position changes with
   mandatory funding settlement proof (including fees), strictly separated
   from confirmed external deposits/withdrawals.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
from typing import Any, Mapping, Optional, Sequence

from src.models import AssetType, Holding


HISTORICAL_HOLDINGS_EVIDENCE_VERSION = "mino.historical_holdings_evidence.v1"
ALLOWED_MODES = frozenset({"dated_full_snapshot", "window_change_declaration"})
ALLOWED_CORPORATE_ACTION_TYPES = frozenset({
    "stock_split",
    "reverse_split",
    "bonus_shares",
    "stock_dividend",
    "spin_off",
})
FORBIDDEN_EXTERNAL_EVENT_KINDS = frozenset({
    "deposit",
    "withdraw",
    "external_deposit",
    "external_withdraw",
    "cash_flow",
    "external_cash_flow",
})


class HoldingsEvidenceError(ValueError):
    """Fail-closed domain error with structured reason code."""

    def __init__(self, code: str, message: str, *, details: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})


def _parse_iso_date(value: Any, *, field: str) -> date:
    raw = str(value or "").strip()
    if len(raw) != 10:
        raise HoldingsEvidenceError("invalid_evidence_date", f"{field} must be YYYY-MM-DD: {value!r}")
    try:
        parsed = date.fromisoformat(raw)
    except ValueError as exc:
        raise HoldingsEvidenceError("invalid_evidence_date", f"{field} is invalid: {value!r}") from exc
    if parsed.isoformat() != raw:
        raise HoldingsEvidenceError("invalid_evidence_date", f"{field} must be canonical YYYY-MM-DD")
    return parsed


def _parse_decimal(value: Any, *, field: str) -> Decimal:
    if value is None or isinstance(value, bool):
        raise HoldingsEvidenceError("invalid_decimal", f"{field} must be a finite decimal")
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise HoldingsEvidenceError("invalid_decimal", f"{field} is not a valid decimal: {value!r}") from exc
    if not dec.is_finite():
        raise HoldingsEvidenceError("invalid_decimal", f"{field} must be finite")
    return dec


def _parse_asset_type(raw: Any) -> AssetType:
    text = str(raw or "").strip().lower()
    for member in AssetType:
        if member.value == text:
            return member
    raise HoldingsEvidenceError("invalid_asset_type", f"unsupported asset_type: {raw!r}")


def _normalize_brokers(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)) or not raw:
        raise HoldingsEvidenceError("missing_covered_brokers", "covered_brokers must be a non-empty list")
    out = sorted({str(b or "").strip() for b in raw if str(b or "").strip()})
    if not out:
        raise HoldingsEvidenceError("missing_covered_brokers", "covered_brokers must contain non-empty broker names")
    return out


def _validate_holding_item(item: Mapping[str, Any], *, covered_brokers: set[str], idx: int) -> dict[str, Any]:
    if not isinstance(item, Mapping):
        raise HoldingsEvidenceError("invalid_holding_row", f"holdings[{idx}] must be an object")
    broker = str(item.get("broker") or "").strip()
    if not broker or broker not in covered_brokers:
        raise HoldingsEvidenceError(
            "broker_not_in_covered_brokers",
            f"holdings[{idx}].broker={broker!r} is not listed in covered_brokers",
        )
    asset_id = str(item.get("asset_id") or "").strip()
    asset_name = str(item.get("asset_name") or "").strip()
    currency = str(item.get("currency") or "").strip().upper()
    if not asset_id or not asset_name or not (3 <= len(currency) <= 5):
        raise HoldingsEvidenceError("invalid_holding_row", f"holdings[{idx}] missing asset_id/asset_name/currency")
    asset_type = _parse_asset_type(item.get("asset_type"))
    qty = _parse_decimal(item.get("quantity"), field=f"holdings[{idx}].quantity")
    if asset_type not in {AssetType.CASH, AssetType.OPTION, AssetType.OTHER} and qty < 0:
        raise HoldingsEvidenceError("invalid_holding_quantity", f"holdings[{idx}] non-cash quantity cannot be negative")
    avg_cost = None
    if item.get("avg_cost") not in (None, ""):
        avg_cost = str(_parse_decimal(item.get("avg_cost"), field=f"holdings[{idx}].avg_cost"))
    multiplier = item.get("contract_multiplier")
    if asset_type == AssetType.OPTION:
        if isinstance(multiplier, bool) or not isinstance(multiplier, int) or multiplier <= 0:
            raise HoldingsEvidenceError("invalid_option_multiplier", f"holdings[{idx}] option requires positive integer contract_multiplier")
    elif multiplier is not None:
        if isinstance(multiplier, bool) or not isinstance(multiplier, int) or multiplier <= 0:
            raise HoldingsEvidenceError("invalid_option_multiplier", f"holdings[{idx}] contract_multiplier must be positive integer")
    return {
        "broker": broker,
        "asset_id": asset_id,
        "asset_name": asset_name,
        "asset_type": asset_type.value,
        "quantity": str(qty),
        "currency": currency,
        **({"avg_cost": avg_cost} if avg_cost is not None else {}),
        **({"contract_multiplier": multiplier} if multiplier is not None else {}),
        **({"asset_class": str(item["asset_class"]).strip()} if item.get("asset_class") else {}),
    }


def _validate_change_event(
    event: Mapping[str, Any],
    *,
    idx: int,
    base_date: date,
    end_date: date,
    covered_brokers: set[str],
    dated_balance_brokers: Mapping[str, set[str]],
) -> dict[str, Any]:
    if not isinstance(event, Mapping):
        raise HoldingsEvidenceError("invalid_change_event", f"events[{idx}] must be an object")

    event_kind = str(event.get("event_type") or event.get("settlement_kind") or "").strip().lower()
    if event_kind in FORBIDDEN_EXTERNAL_EVENT_KINDS or event.get("cash_flow_record_id"):
        raise HoldingsEvidenceError(
            "duplicate_external_cash_flow_in_declaration",
            f"events[{idx}] cannot declare external deposits/withdrawals; external cash flows belong in cash_flow table",
        )

    eff_date = _parse_iso_date(event.get("effective_date"), field=f"events[{idx}].effective_date")
    if not (base_date < eff_date <= end_date):
        raise HoldingsEvidenceError(
            "event_date_outside_window",
            f"events[{idx}].effective_date={eff_date.isoformat()} outside ({base_date.isoformat()}, {end_date.isoformat()}]",
        )

    broker = str(event.get("broker") or "").strip()
    if not broker or broker not in covered_brokers:
        raise HoldingsEvidenceError(
            "broker_not_in_covered_brokers",
            f"events[{idx}].broker={broker!r} not in covered_brokers",
        )

    asset_id = str(event.get("asset_id") or "").strip()
    asset_name = str(event.get("asset_name") or "").strip()
    currency = str(event.get("currency") or "").strip().upper()
    if not asset_id or not asset_name or not (3 <= len(currency) <= 5):
        raise HoldingsEvidenceError("invalid_change_event", f"events[{idx}] missing asset_id/asset_name/currency")
    asset_type = _parse_asset_type(event.get("asset_type"))
    qty_delta = _parse_decimal(event.get("quantity_delta"), field=f"events[{idx}].quantity_delta")
    if qty_delta == 0:
        raise HoldingsEvidenceError("invalid_change_event", f"events[{idx}].quantity_delta cannot be zero")

    source = str(event.get("source") or "").strip()
    evidence_ref = str(event.get("evidence_ref") or "").strip()
    if not source or not evidence_ref:
        raise HoldingsEvidenceError("missing_event_provenance", f"events[{idx}] requires source and evidence_ref")

    # Mandatory funding settlement proof for every non-cash position change!
    funding = event.get("funding_settlement")
    normalized_funding: Optional[dict[str, Any]] = None
    if asset_type not in {AssetType.CASH, AssetType.MMF}:
        if not isinstance(funding, Mapping):
            raise HoldingsEvidenceError(
                "missing_trade_funding_settlement",
                f"events[{idx}] ({asset_id}) requires explicit funding_settlement proof (trade_settlement, zero_cash_corporate_action, or covered_by_dated_balance_snapshot)",
            )
        funding_kind = str(funding.get("funding_kind") or "").strip().lower()
        if funding_kind == "trade_settlement":
            raw_legs = funding.get("cash_legs")
            if not isinstance(raw_legs, list) or not raw_legs:
                raise HoldingsEvidenceError(
                    "missing_trade_funding_settlement",
                    f"events[{idx}] trade_settlement requires non-empty cash_legs",
                )
            clean_legs: list[dict[str, Any]] = []
            net_sum = Decimal("0")
            for leg_idx, leg in enumerate(raw_legs):
                if not isinstance(leg, Mapping):
                    raise HoldingsEvidenceError("invalid_cash_leg", f"events[{idx}].cash_legs[{leg_idx}] must be an object")
                leg_kind = str(leg.get("settlement_kind") or "trade_settlement").strip().lower()
                if leg_kind in FORBIDDEN_EXTERNAL_EVENT_KINDS or leg.get("cash_flow_record_id"):
                    raise HoldingsEvidenceError(
                        "duplicate_external_cash_flow_in_declaration",
                        f"events[{idx}].cash_legs[{leg_idx}] cannot duplicate external cash flows",
                    )
                leg_broker = str(leg.get("broker") or "").strip()
                leg_asset = str(leg.get("balance_asset_id") or "").strip()
                leg_ccy = str(leg.get("currency") or "").strip().upper()
                leg_type = _parse_asset_type(leg.get("balance_asset_type") or "cash")
                if leg_type not in {AssetType.CASH, AssetType.MMF, AssetType.OTHER}:
                    raise HoldingsEvidenceError("invalid_cash_leg", f"cash_legs[{leg_idx}] must target cash/mmf/pending balance")
                if not leg_broker or leg_broker not in covered_brokers or not leg_asset or not (3 <= len(leg_ccy) <= 5):
                    raise HoldingsEvidenceError("invalid_cash_leg", f"events[{idx}].cash_legs[{leg_idx}] invalid broker/balance_asset_id/currency")
                net_delta = _parse_decimal(
                    leg.get("net_balance_delta"),
                    field=f"events[{idx}].cash_legs[{leg_idx}].net_balance_delta",
                )
                if net_delta == 0:
                    raise HoldingsEvidenceError("invalid_cash_leg", f"events[{idx}].cash_legs[{leg_idx}].net_balance_delta cannot be zero")
                fee = _parse_decimal(
                    leg.get("fee_amount", "0"),
                    field=f"events[{idx}].cash_legs[{leg_idx}].fee_amount",
                )
                if fee < 0:
                    raise HoldingsEvidenceError("invalid_cash_leg", f"events[{idx}].cash_legs[{leg_idx}].fee_amount cannot be negative")
                net_sum += net_delta
                clean_legs.append({
                    "broker": leg_broker,
                    "balance_asset_id": leg_asset,
                    "balance_asset_name": str(leg.get("balance_asset_name") or leg_asset).strip(),
                    "balance_asset_type": leg_type.value,
                    "currency": leg_ccy,
                    "net_balance_delta": str(net_delta),
                    "fee_amount": str(fee),
                    "settlement_kind": "trade_settlement",
                })
            # Direction sanity check: buying shares must decrease cash/funding balance; selling must increase it.
            if qty_delta > 0 and net_sum >= 0:
                raise HoldingsEvidenceError(
                    "invalid_trade_funding_direction",
                    f"events[{idx}] BUY quantity_delta={qty_delta} requires negative net_balance_delta (got {net_sum})",
                )
            if qty_delta < 0 and net_sum <= 0:
                raise HoldingsEvidenceError(
                    "invalid_trade_funding_direction",
                    f"events[{idx}] SELL quantity_delta={qty_delta} requires positive net_balance_delta (got {net_sum})",
                )
            normalized_funding = {
                "funding_kind": "trade_settlement",
                "cash_legs": clean_legs,
            }
        elif funding_kind == "zero_cash_corporate_action":
            ca_type = str(funding.get("corporate_action_type") or "").strip().lower()
            ca_ref = str(funding.get("evidence_ref") or "").strip()
            if ca_type not in ALLOWED_CORPORATE_ACTION_TYPES or not ca_ref:
                raise HoldingsEvidenceError(
                    "invalid_corporate_action_proof",
                    f"events[{idx}] zero_cash_corporate_action requires valid corporate_action_type and evidence_ref",
                )
            normalized_funding = {
                "funding_kind": "zero_cash_corporate_action",
                "corporate_action_type": ca_type,
                "evidence_ref": ca_ref,
            }
        elif funding_kind == "covered_by_dated_balance_snapshot":
            day_brokers = dated_balance_brokers.get(eff_date.isoformat())
            if day_brokers is None:
                raise HoldingsEvidenceError(
                    "missing_dated_balance_snapshot",
                    f"events[{idx}] claims covered_by_dated_balance_snapshot but no balance snapshot exists for {eff_date.isoformat()}",
                )
            if broker not in day_brokers:
                raise HoldingsEvidenceError(
                    "incomplete_dated_balance_snapshot",
                    f"events[{idx}] (broker={broker!r}) claims covered_by_dated_balance_snapshot on {eff_date.isoformat()}, "
                    f"but dated_balance_snapshots[{eff_date.isoformat()!r}] does not include broker {broker!r} "
                    "(provide an explicit quantity='0' cash/balance row if the broker ended with zero cash)",
                )
            normalized_funding = {
                "funding_kind": "covered_by_dated_balance_snapshot",
                "balance_snapshot_date": eff_date.isoformat(),
            }
        else:
            raise HoldingsEvidenceError(
                "missing_trade_funding_settlement",
                f"events[{idx}] unsupported funding_kind: {funding_kind!r}",
            )

    out: dict[str, Any] = {
        "effective_date": eff_date.isoformat(),
        "broker": broker,
        "asset_id": asset_id,
        "asset_name": asset_name,
        "asset_type": asset_type.value,
        "currency": currency,
        "quantity_delta": str(qty_delta),
        "source": source,
        "evidence_ref": evidence_ref,
    }
    if normalized_funding is not None:
        out["funding_settlement"] = normalized_funding
    if event.get("contract_multiplier") is not None:
        out["contract_multiplier"] = int(event["contract_multiplier"])
    if event.get("asset_class"):
        out["asset_class"] = str(event["asset_class"]).strip()
    return out


def validate_historical_holdings_evidence_payload(
    payload: Mapping[str, Any],
    *,
    expected_account: Optional[str] = None,
) -> dict[str, Any]:
    """Validate and canonicalize a ``mino.historical_holdings_evidence.v1`` submission."""
    if not isinstance(payload, Mapping):
        raise HoldingsEvidenceError("invalid_payload", "historical holdings evidence must be a JSON object")
    if payload.get("schema_version") != HISTORICAL_HOLDINGS_EVIDENCE_VERSION:
        raise HoldingsEvidenceError(
            "unsupported_schema_version",
            f"expected schema_version={HISTORICAL_HOLDINGS_EVIDENCE_VERSION!r}",
        )
    mode = str(payload.get("mode") or "").strip()
    if mode not in ALLOWED_MODES:
        raise HoldingsEvidenceError("invalid_mode", f"mode must be one of {sorted(ALLOWED_MODES)}")

    account = str(payload.get("account") or "").strip()
    if not account:
        raise HoldingsEvidenceError("missing_account", "account is required")
    if expected_account is not None and account != str(expected_account):
        raise HoldingsEvidenceError("account_scope_mismatch", f"account {account!r} != expected {expected_account!r}")

    covered_brokers = _normalize_brokers(payload.get("covered_brokers"))
    covered_set = set(covered_brokers)
    source = str(payload.get("source") or "").strip()
    evidence_ref = str(payload.get("evidence_ref") or "").strip()
    attested_at = str(payload.get("attested_at") or "").strip()
    if not source or not evidence_ref or not attested_at:
        raise HoldingsEvidenceError("missing_provenance", "source, evidence_ref, and attested_at are required")
    try:
        datetime.fromisoformat(attested_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HoldingsEvidenceError("invalid_attested_at", f"attested_at must be ISO-8601: {attested_at!r}") from exc

    if mode == "dated_full_snapshot":
        as_of = _parse_iso_date(payload.get("as_of"), field="as_of")
        raw_holdings = payload.get("holdings")
        if not isinstance(raw_holdings, list):
            raise HoldingsEvidenceError("invalid_holdings", "dated_full_snapshot requires a holdings list")
        clean_holdings = [
            _validate_holding_item(item, covered_brokers=covered_set, idx=i)
            for i, item in enumerate(raw_holdings)
        ]
        # Reject duplicate (broker, asset_id) keys inside one snapshot
        seen_keys: set[tuple[str, str]] = set()
        for row in clean_holdings:
            key = (row["broker"], row["asset_id"])
            if key in seen_keys:
                raise HoldingsEvidenceError("duplicate_holding_key", f"duplicate holding key: {key}")
            seen_keys.add(key)
        canonical = {
            "schema_version": HISTORICAL_HOLDINGS_EVIDENCE_VERSION,
            "mode": "dated_full_snapshot",
            "account": account,
            "as_of": as_of.isoformat(),
            "covered_brokers": covered_brokers,
            "holdings": sorted(clean_holdings, key=lambda r: (r["broker"], r["asset_id"])),
            "source": source,
            "evidence_ref": evidence_ref,
            "attested_at": attested_at,
        }
    else:
        base_date = _parse_iso_date(payload.get("base_snapshot_date"), field="base_snapshot_date")
        end_date = _parse_iso_date(payload.get("end_date"), field="end_date")
        if end_date <= base_date:
            raise HoldingsEvidenceError(
                "invalid_window",
                f"end_date={end_date.isoformat()} must be strictly after base_snapshot_date={base_date.isoformat()}",
            )
        no_pos_changes = payload.get("no_position_changes")
        if not isinstance(no_pos_changes, bool):
            raise HoldingsEvidenceError("invalid_no_position_changes", "no_position_changes must be boolean")

        # Validate optional dated_balance_snapshots (used for covered_by_dated_balance_snapshot)
        raw_bal_snaps = payload.get("dated_balance_snapshots") or {}
        clean_bal_snaps: dict[str, list[dict[str, Any]]] = {}
        dated_balance_brokers: dict[str, set[str]] = {}
        if raw_bal_snaps:
            if not isinstance(raw_bal_snaps, Mapping):
                raise HoldingsEvidenceError("invalid_dated_balance_snapshots", "dated_balance_snapshots must be a mapping")
            for day_key, rows in raw_bal_snaps.items():
                d_val = _parse_iso_date(day_key, field="dated_balance_snapshots key")
                if not (base_date < d_val <= end_date):
                    raise HoldingsEvidenceError("invalid_dated_balance_snapshots", f"balance snapshot date {day_key} outside window")
                if not isinstance(rows, list):
                    raise HoldingsEvidenceError("invalid_dated_balance_snapshots", f"balance snapshot for {day_key} must be a list")
                if not rows:
                    raise HoldingsEvidenceError(
                        "empty_dated_balance_snapshot",
                        f"dated_balance_snapshots[{day_key!r}] cannot be empty; provide explicit rows (using quantity='0' for zero balances)",
                    )
                validated_rows = [_validate_holding_item(r, covered_brokers=covered_set, idx=i) for i, r in enumerate(rows)]
                seen_bal_keys: set[tuple[str, str]] = set()
                for r in validated_rows:
                    if r["asset_type"] not in {AssetType.CASH.value, AssetType.MMF.value, AssetType.OTHER.value}:
                        raise HoldingsEvidenceError("invalid_dated_balance_snapshots", "balance snapshot rows must be cash/mmf/other")
                    bkey = (r["broker"], r["asset_id"])
                    if bkey in seen_bal_keys:
                        raise HoldingsEvidenceError(
                            "duplicate_dated_balance_snapshot_entry",
                            f"duplicate balance snapshot entry {bkey} on {day_key}",
                        )
                    seen_bal_keys.add(bkey)
                clean_bal_snaps[d_val.isoformat()] = sorted(validated_rows, key=lambda r: (r["broker"], r["asset_id"]))
                dated_balance_brokers[d_val.isoformat()] = {r["broker"] for r in validated_rows}

        raw_events = payload.get("events")
        if raw_events is None:
            raw_events = []
        if not isinstance(raw_events, list):
            raise HoldingsEvidenceError("invalid_events", "events must be a list")
        if no_pos_changes and raw_events:
            raise HoldingsEvidenceError("conflicting_declaration", "no_position_changes=true cannot include events")
        if not no_pos_changes and not raw_events:
            raise HoldingsEvidenceError("missing_change_events", "no_position_changes=false requires non-empty events")

        clean_events = [
            _validate_change_event(
                ev,
                idx=i,
                base_date=base_date,
                end_date=end_date,
                covered_brokers=covered_set,
                dated_balance_brokers=dated_balance_brokers,
            )
            for i, ev in enumerate(raw_events)
        ]
        canonical = {
            "schema_version": HISTORICAL_HOLDINGS_EVIDENCE_VERSION,
            "mode": "window_change_declaration",
            "account": account,
            "base_snapshot_date": base_date.isoformat(),
            "end_date": end_date.isoformat(),
            "covered_brokers": covered_brokers,
            "no_position_changes": no_pos_changes,
            "events": sorted(clean_events, key=lambda e: (e["effective_date"], e["broker"], e["asset_id"])),
            **({"dated_balance_snapshots": clean_bal_snaps} if clean_bal_snaps else {}),
            "source": source,
            "evidence_ref": evidence_ref,
            "attested_at": attested_at,
        }

    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return {**canonical, "artifact_digest": digest}


@dataclass(frozen=True)
class ReconstructedHoldingsResult:
    holdings: tuple[Holding, ...]
    holdings_digest: str
    source_mode: str
    evidence_digest: str
    provenance: dict[str, Any]


def _holding_from_dict(account: str, row: Mapping[str, Any]) -> Holding:
    asset_type = _parse_asset_type(row["asset_type"])
    qty = _parse_decimal(row["quantity"], field="quantity")
    avg_cost = (
        float(_parse_decimal(row["avg_cost"], field="avg_cost"))
        if row.get("avg_cost") not in (None, "")
        else None
    )
    h = Holding(
        asset_id=str(row["asset_id"]),
        asset_name=str(row["asset_name"]),
        asset_type=asset_type,
        account=account,
        broker=str(row["broker"]),
        quantity=float(qty),
        currency=str(row["currency"]).upper(),
        avg_cost=avg_cost,
        contract_multiplier=row.get("contract_multiplier"),
    )
    object.__setattr__(h, "quantity_exact", str(qty))
    object.__setattr__(h, "_exact_quantity", qty)
    if avg_cost is not None:
        object.__setattr__(h, "_exact_avg_cost", _parse_decimal(row["avg_cost"], field="avg_cost"))
    return h


def _canonical_holdings_digest(holdings: Sequence[Holding]) -> str:
    rows = []
    for h in holdings:
        qty_str = getattr(h, "quantity_exact", None) or str(Decimal(str(h.quantity)))
        qty_dec = Decimal(qty_str)
        if qty_dec == 0:
            continue
        rows.append([
            h.broker,
            h.asset_id,
            h.asset_type.value,
            str(qty_dec.normalize()),
            str(h.currency).upper(),
            h.contract_multiplier,
        ])
    encoded = json.dumps(sorted(rows), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def reconstruct_holdings_from_evidence(
    artifact: Mapping[str, Any],
    *,
    account: str,
    target_date: date,
    required_brokers: set[str],
    base_snapshot_holdings: Optional[Sequence[Holding]] = None,
    confirmed_external_cash_deltas: Sequence[Mapping[str, Any]] = (),
    post_window_checkpoint_holdings: Optional[Sequence[Holding]] = None,
) -> ReconstructedHoldingsResult:
    """Reconstruct and cross-verify exact full-account holdings for ``target_date``."""
    validated = validate_historical_holdings_evidence_payload(artifact, expected_account=account)
    covered = set(validated["covered_brokers"])
    missing_brokers = sorted(b for b in required_brokers if b and b not in covered)
    if missing_brokers:
        raise HoldingsEvidenceError(
            "incomplete_broker_coverage",
            f"holdings evidence does not cover required broker(s): {missing_brokers}",
            details={"missing_brokers": missing_brokers, "covered_brokers": sorted(covered)},
        )

    mode = validated["mode"]
    if mode == "dated_full_snapshot":
        if validated["as_of"] != target_date.isoformat():
            raise HoldingsEvidenceError(
                "incomplete_window_coverage",
                f"dated_full_snapshot as_of={validated['as_of']} != target_date={target_date.isoformat()}",
            )
        reconstructed = tuple(
            _holding_from_dict(account, row)
            for row in validated["holdings"]
            if _parse_decimal(row["quantity"], field="quantity") != 0
        )
        digest = _canonical_holdings_digest(reconstructed)
        return ReconstructedHoldingsResult(
            holdings=reconstructed,
            holdings_digest=digest,
            source_mode="historical_dated_full_snapshot",
            evidence_digest=validated["artifact_digest"],
            provenance={
                "source_mode": "historical_dated_full_snapshot",
                "evidence_digest": validated["artifact_digest"],
                "as_of": validated["as_of"],
                "covered_brokers": validated["covered_brokers"],
                "source": validated["source"],
                "evidence_ref": validated["evidence_ref"],
                "normalized_holdings_digest": digest,
                "record_count": len(reconstructed),
            },
        )

    # window_change_declaration: requires confirmed baseline snapshot
    base_date = date.fromisoformat(validated["base_snapshot_date"])
    end_date = date.fromisoformat(validated["end_date"])
    if not (base_date < target_date <= end_date):
        raise HoldingsEvidenceError(
            "incomplete_window_coverage",
            f"window ({base_date.isoformat()}, {end_date.isoformat()}] does not cover {target_date.isoformat()}",
        )
    if base_snapshot_holdings is None:
        raise HoldingsEvidenceError(
            "missing_base_snapshot",
            f"confirmed baseline holdings_snapshot missing for {base_date.isoformat()}",
        )

    def _replay_up_to(cutoff_date: date) -> dict[tuple[str, str], dict[str, Any]]:
        state: dict[tuple[str, str], dict[str, Any]] = {}
        for h in base_snapshot_holdings:
            qty_str = getattr(h, "quantity_exact", None) or str(Decimal(str(h.quantity)))
            qty = _parse_decimal(qty_str, field="base_quantity")
            key = (str(h.broker), str(h.asset_id))
            state[key] = {
                "broker": str(h.broker),
                "asset_id": str(h.asset_id),
                "asset_name": str(h.asset_name),
                "asset_type": h.asset_type.value,
                "currency": str(h.currency).upper(),
                "quantity": qty,
                "avg_cost": h.avg_cost,
                "contract_multiplier": h.contract_multiplier,
            }

        events_by_date: dict[date, list[dict[str, Any]]] = {}
        for ev in validated.get("events") or ():
            ev_date = date.fromisoformat(ev["effective_date"])
            if base_date < ev_date <= cutoff_date:
                events_by_date.setdefault(ev_date, []).append(ev)

        cfs_by_date: dict[date, list[Mapping[str, Any]]] = {}
        for cf in confirmed_external_cash_deltas:
            cf_date = _parse_iso_date(cf["flow_date"], field="confirmed_cash_flow_date")
            if base_date < cf_date <= cutoff_date:
                cfs_by_date.setdefault(cf_date, []).append(cf)

        bal_snaps = validated.get("dated_balance_snapshots") or {}
        bal_snap_dates = {
            date.fromisoformat(d_str)
            for d_str in bal_snaps
            if base_date < date.fromisoformat(d_str) <= cutoff_date
        }
        active_dates = sorted(set(events_by_date) | set(cfs_by_date) | bal_snap_dates)

        # Replay strictly chronologically so dated_balance_snapshots carry forward to subsequent days!
        for cur_date in active_dates:
            for ev in events_by_date.get(cur_date, ()):
                key = (ev["broker"], ev["asset_id"])
                delta = _parse_decimal(ev["quantity_delta"], field="quantity_delta")
                if key in state:
                    if (
                        state[key]["asset_type"] != ev["asset_type"]
                        or state[key]["currency"] != ev["currency"]
                    ):
                        raise HoldingsEvidenceError(
                            "holdings_event_target_mismatch",
                            f"event target {key} asset_type/currency mismatches existing holding",
                        )
                    state[key]["quantity"] = state[key]["quantity"] + delta
                else:
                    state[key] = {
                        "broker": ev["broker"],
                        "asset_id": ev["asset_id"],
                        "asset_name": ev["asset_name"],
                        "asset_type": ev["asset_type"],
                        "currency": ev["currency"],
                        "quantity": delta,
                        "avg_cost": None,
                        "contract_multiplier": ev.get("contract_multiplier"),
                    }
                # Apply mandatory funding settlement cash legs (net_balance_delta already includes fees)
                funding = ev.get("funding_settlement") or {}
                if funding.get("funding_kind") == "trade_settlement":
                    for leg in funding.get("cash_legs") or ():
                        leg_key = (leg["broker"], leg["balance_asset_id"])
                        leg_delta = _parse_decimal(leg["net_balance_delta"], field="net_balance_delta")
                        if leg_key in state:
                            if (
                                state[leg_key]["asset_type"] != leg["balance_asset_type"]
                                or state[leg_key]["currency"] != leg["currency"]
                            ):
                                raise HoldingsEvidenceError(
                                    "invalid_funding_settlement_target",
                                    f"funding cash leg {leg_key} asset_type/currency mismatches existing holding "
                                    f"({state[leg_key]['asset_type']}/{state[leg_key]['currency']} vs "
                                    f"{leg['balance_asset_type']}/{leg['currency']})",
                                )
                            state[leg_key]["quantity"] = state[leg_key]["quantity"] + leg_delta
                        else:
                            state[leg_key] = {
                                "broker": leg["broker"],
                                "asset_id": leg["balance_asset_id"],
                                "asset_name": leg["balance_asset_name"],
                                "asset_type": leg["balance_asset_type"],
                                "currency": leg["currency"],
                                "quantity": leg_delta,
                                "avg_cost": None,
                                "contract_multiplier": None,
                            }

            for cf in cfs_by_date.get(cur_date, ()):
                cf_key = (str(cf["broker"]), str(cf["asset_id"]))
                cf_delta = _parse_decimal(cf["delta"], field="confirmed_cash_delta")
                cf_ccy = str(cf["currency"]).upper()
                cf_atype = str(cf.get("asset_type") or AssetType.CASH.value)
                if cf_key in state:
                    if state[cf_key]["currency"] != cf_ccy or state[cf_key]["asset_type"] not in {
                        AssetType.CASH.value,
                        AssetType.MMF.value,
                        AssetType.OTHER.value,
                    }:
                        raise HoldingsEvidenceError(
                            "invalid_external_cash_target",
                            f"external cash delta target {cf_key} mismatches existing holding type/currency",
                        )
                    state[cf_key]["quantity"] = state[cf_key]["quantity"] + cf_delta
                else:
                    state[cf_key] = {
                        "broker": str(cf["broker"]),
                        "asset_id": str(cf["asset_id"]),
                        "asset_name": str(cf.get("asset_name") or cf["asset_id"]),
                        "asset_type": cf_atype,
                        "currency": cf_ccy,
                        "quantity": cf_delta,
                        "avg_cost": None,
                        "contract_multiplier": None,
                    }

            if cur_date in bal_snap_dates:
                day_rows = bal_snaps[cur_date.isoformat()]
                attested_brokers = {brow["broker"] for brow in day_rows}
                submitted_by_key = {(brow["broker"], brow["asset_id"]): brow for brow in day_rows}
                balance_types = {AssetType.CASH.value, AssetType.MMF.value, AssetType.OTHER.value}

                # Never silently wipe unproven balance items of the SAME broker (e.g. MMF or foreign cash):
                # every existing non-zero cash/MMF/OTHER key belonging to an attested broker MUST be
                # explicitly accounted for in dated_balance_snapshots[cur_date] (with quantity='0' if zeroed).
                missing_balance_keys = sorted(
                    k
                    for k, row in state.items()
                    if row["broker"] in attested_brokers
                    and row["asset_type"] in balance_types
                    and row["quantity"] != 0
                    and k not in submitted_by_key
                )
                if missing_balance_keys:
                    missing_desc = ", ".join(
                        f"{b}:{aid} ({state[(b, aid)]['asset_type']}/{state[(b, aid)]['currency']})"
                        for b, aid in missing_balance_keys
                    )
                    raise HoldingsEvidenceError(
                        "incomplete_dated_balance_snapshot_assets",
                        f"dated_balance_snapshots[{cur_date.isoformat()!r}] omits existing balance asset(s) "
                        f"for attested broker(s): {missing_desc} "
                        "(explicitly include every balance asset/currency, using quantity='0' if zeroed)",
                    )

                for bkey, brow in submitted_by_key.items():
                    if bkey in state:
                        existing_row = state[bkey]
                        if (
                            existing_row["asset_type"] != brow["asset_type"]
                            or existing_row["currency"] != brow["currency"]
                        ):
                            raise HoldingsEvidenceError(
                                "dated_balance_snapshot_asset_mismatch",
                                f"dated_balance_snapshots[{cur_date.isoformat()!r}] {bkey} mismatches existing "
                                f"asset_type/currency ({existing_row['asset_type']}/{existing_row['currency']} "
                                f"vs {brow['asset_type']}/{brow['currency']})",
                            )
                    state[bkey] = {
                        "broker": brow["broker"],
                        "asset_id": brow["asset_id"],
                        "asset_name": brow["asset_name"],
                        "asset_type": brow["asset_type"],
                        "currency": brow["currency"],
                        "quantity": _parse_decimal(brow["quantity"], field="balance_quantity"),
                        "avg_cost": None,
                        "contract_multiplier": None,
                    }
        return state

    # Cross-reconcile against post-window confirmed checkpoint at end_date when available
    if post_window_checkpoint_holdings is not None:
        end_state = _replay_up_to(end_date)
        replayed_end = [
            _holding_from_dict(account, {**row, "quantity": str(row["quantity"])})
            for row in end_state.values()
            if row["quantity"] != 0
        ]
        if _canonical_holdings_digest(replayed_end) != _canonical_holdings_digest(post_window_checkpoint_holdings):
            raise HoldingsEvidenceError(
                "holdings_evidence_reconciliation_mismatch",
                f"replayed holdings at {end_date.isoformat()} disagree with confirmed checkpoint snapshot",
            )

    target_state = _replay_up_to(target_date)
    reconstructed = tuple(
        _holding_from_dict(account, {**row, "quantity": str(row["quantity"])})
        for row in sorted(target_state.values(), key=lambda r: (r["broker"], r["asset_id"]))
        if row["quantity"] != 0
    )
    digest = _canonical_holdings_digest(reconstructed)
    return ReconstructedHoldingsResult(
        holdings=reconstructed,
        holdings_digest=digest,
        source_mode="historical_window_change_declaration",
        evidence_digest=validated["artifact_digest"],
        provenance={
            "source_mode": "historical_window_change_declaration",
            "evidence_digest": validated["artifact_digest"],
            "base_snapshot_date": validated["base_snapshot_date"],
            "end_date": validated["end_date"],
            "covered_brokers": validated["covered_brokers"],
            "no_position_changes": validated["no_position_changes"],
            "event_count": len(validated.get("events") or ()),
            "source": validated["source"],
            "evidence_ref": validated["evidence_ref"],
            "normalized_holdings_digest": digest,
            "record_count": len(reconstructed),
        },
    )
