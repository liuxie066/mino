"""Immutable normalized-valuation evidence for guarded NAV replay."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from types import SimpleNamespace
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import quote, unquote

from src import config
from src.domain.snapshot_contracts import (
    NormalizedValuationSnapshot,
    digest_payload,
)
from src.process_lock import host_quiesce_shared, resolve_quiesce_data_dir


EVIDENCE_VERSION = "pm.nav_valuation_evidence.v1"
REFERENCE_PREFIX = "nav-valuation-evidence:v1"
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_PRIOR_FUND_NAV_DAYS = 15


def _validate_allow_prior_fund_nav_days(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"allow_prior_fund_nav_days must be an integer between 0 and {MAX_PRIOR_FUND_NAV_DAYS}"
        )
    if value < 0 or value > MAX_PRIOR_FUND_NAV_DAYS:
        raise ValueError(
            f"allow_prior_fund_nav_days must be between 0 and {MAX_PRIOR_FUND_NAV_DAYS}"
        )
    return value


def _date_text(value: Any) -> str:
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.isoformat()
    return date.fromisoformat(str(value)[:10]).isoformat()


# ``holdings_provenance.source_fetch_time`` is the wall-clock moment the
# holdings were read from Feishu. It changes on every run and is not part of
# the *content* (the holdings themselves are fingerprinted by
# ``raw_record_digest`` / ``normalized_holdings_digest``). If it stayed in the
# evidence payload, the preview->write CAS digest would never match because
# each invocation re-fetches holdings at a different timestamp. We normalize it
# away so the evidence artifact digest is deterministic across runs.
_EVIDENCE_PROVENANCE_EXCLUDED_KEYS = frozenset({"source_fetch_time"})


def _evidence_valuation_payload(
    normalized_valuation: NormalizedValuationSnapshot,
) -> dict[str, Any]:
    """Return the canonical valuation payload with volatile provenance metadata
    removed so the evidence digest is content-deterministic."""
    payload = normalized_valuation.canonical_payload()
    provenance = dict(payload.get("holdings_provenance") or {})
    removed = {
        key: provenance.pop(key)
        for key in _EVIDENCE_PROVENANCE_EXCLUDED_KEYS
        if key in provenance
    }
    if removed:
        payload = dict(payload)
        payload["holdings_provenance"] = provenance
    return payload


class NavValuationEvidenceStore:
    """Save and load digest-addressed evidence beneath the runtime data root."""

    def __init__(self, root: Optional[Path] = None) -> None:
        self.root = root or (config.get_data_dir() / "nav_valuation_evidence")

    @staticmethod
    def _reference(*, account: str, nav_date: str, digest: str) -> str:
        return f"{REFERENCE_PREFIX}:{quote(account, safe='')}:{nav_date}:{digest}"

    @staticmethod
    def _parse_reference(reference: str) -> tuple[str, str, str]:
        parts = str(reference or "").split(":")
        if len(parts) != 5 or ":".join(parts[:2]) != REFERENCE_PREFIX:
            raise ValueError("invalid NAV valuation evidence reference")
        encoded_account, nav_date, digest = parts[2:]
        account = unquote(encoded_account)
        if (
            not account
            or quote(account, safe="") != encoded_account
            or account in {".", ".."}
            or "/" in account
            or "\\" in account
        ):
            raise ValueError("invalid NAV valuation evidence account")
        _date_text(nav_date)
        if not _DIGEST_RE.fullmatch(digest):
            raise ValueError("invalid NAV valuation evidence digest")
        return account, nav_date, digest

    def _path(self, *, account: str, nav_date: str, digest: str) -> Path:
        return self.root / account / nav_date / f"{digest}.json"

    def prepare(
        self,
        *,
        account: str,
        nav_date: Any,
        source_run_id: str,
        snapshot_time: str,
        holdings_digest: str,
        cash_flow_financial_fingerprint: str,
        source_effect_store_revision: str,
        normalized_valuation: NormalizedValuationSnapshot,
        preparation: str,
        captured_at: Optional[str] = None,
        source_receipt_key: Optional[str] = None,
        target_period_evidence: Optional[Mapping[str, Any]] = None,
        cash_flow_fx_confirmation_fingerprint: Optional[str] = None,
    ) -> dict[str, Any]:
        account = str(account or "").strip()
        nav_date_text = _date_text(nav_date)
        source_run_id = str(source_run_id or "").strip()
        snapshot_time = str(snapshot_time or "").strip()
        holdings_digest = str(holdings_digest or "").strip()
        cash_flow_financial_fingerprint = str(
            cash_flow_financial_fingerprint or ""
        ).strip()
        source_effect_store_revision = str(
            source_effect_store_revision or ""
        ).strip()
        preparation = str(preparation or "").strip()
        source_receipt_key = str(source_receipt_key or "").strip() or None
        if not account or not source_run_id or not snapshot_time:
            raise ValueError("NAV valuation evidence scope is incomplete")
        if not _DIGEST_RE.fullmatch(holdings_digest):
            raise ValueError("NAV valuation evidence holdings digest is invalid")
        if not _DIGEST_RE.fullmatch(cash_flow_financial_fingerprint):
            raise ValueError("NAV valuation evidence cash-flow fingerprint is invalid")
        if not source_effect_store_revision:
            raise ValueError("NAV valuation evidence effect revision is required")
        if not isinstance(normalized_valuation, NormalizedValuationSnapshot):
            raise TypeError("NAV valuation evidence requires normalized valuation")
        normalized_valuation.assert_official_eligible(
            expected_source="valuation_service"
        )
        if normalized_valuation.account != account:
            raise ValueError("NAV valuation evidence account mismatch")
        valuation_payload = _evidence_valuation_payload(normalized_valuation)
        valuation_holdings_digest = str(
            (valuation_payload.get("holdings_provenance") or {}).get(
                "normalized_holdings_digest"
            )
            or ""
        )
        if valuation_holdings_digest != holdings_digest:
            raise ValueError("NAV valuation evidence holdings digest mismatch")
        datetime.fromisoformat(snapshot_time.replace("Z", "+00:00"))
        historical_receipt = preparation == "historical_receipt_recovery"
        expected_source_receipt_key = None
        source_suffix = f":{account}"
        if historical_receipt:
            if not source_run_id.endswith(source_suffix):
                raise ValueError("historical receipt source run scope mismatch")
            expected_source_receipt_key = (
                f"nav:{source_run_id[:-len(source_suffix)]}"
            )
            if source_receipt_key != expected_source_receipt_key:
                raise ValueError("historical receipt key mismatch")
        elif source_receipt_key is not None:
            raise ValueError("source receipt key is not allowed for this preparation")

        body = {
            "schema_version": EVIDENCE_VERSION,
            "account": account,
            "nav_date": nav_date_text,
            "source_run_id": source_run_id,
            "snapshot_time": snapshot_time,
            "captured_at": captured_at or snapshot_time,
            "holdings_digest": holdings_digest,
            "cash_flow_financial_fingerprint": cash_flow_financial_fingerprint,
            "source_effect_store_revision": source_effect_store_revision,
            "valuation_digest": digest_payload(valuation_payload),
            "valuation": valuation_payload,
            "preparation": preparation,
        }
        if not body["preparation"]:
            raise ValueError("NAV valuation evidence preparation is required")
        if cash_flow_fx_confirmation_fingerprint is not None:
            fx_fp = str(cash_flow_fx_confirmation_fingerprint or "").strip()
            if not _DIGEST_RE.fullmatch(fx_fp):
                raise ValueError("NAV valuation evidence FX confirmation fingerprint is invalid")
            body["cash_flow_fx_confirmation_fingerprint"] = fx_fp
        if source_receipt_key is not None:
            body["source_receipt_key"] = source_receipt_key
        if target_period_evidence is not None:
            body["target_period_evidence"] = dict(target_period_evidence)
        artifact_digest = digest_payload(body)
        artifact = {**body, "artifact_digest": artifact_digest}
        return {
            "valuation_ref": self._reference(
                account=account,
                nav_date=nav_date_text,
                digest=artifact_digest,
            ),
            "artifact_digest": artifact_digest,
            "artifact": artifact,
        }

    def save(self, prepared: Mapping[str, Any]) -> dict[str, Any]:
        artifact = dict(prepared.get("artifact") or {})
        reference = str(prepared.get("valuation_ref") or "")
        account, nav_date, digest = self._parse_reference(reference)
        self._validate_artifact(
            artifact,
            expected_account=account,
            expected_nav_date=nav_date,
            expected_digest=digest,
        )
        path = self._path(account=account, nav_date=nav_date, digest=digest)
        encoded = json.dumps(
            artifact,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        with host_quiesce_shared(data_dir=resolve_quiesce_data_dir(self.root.parent)):
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                existing = path.read_bytes()
                if existing != encoded:
                    raise FileExistsError("NAV valuation evidence digest collision")
            else:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                directory = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        return {
            "valuation_ref": reference,
            "artifact_digest": digest,
            "path": str(path),
        }

    def load(
        self,
        reference: str,
        *,
        expected_account: Optional[str] = None,
        expected_nav_date: Optional[Any] = None,
    ) -> dict[str, Any]:
        account, nav_date, digest = self._parse_reference(reference)
        if expected_account is not None and account != str(expected_account):
            raise ValueError("NAV valuation evidence account scope mismatch")
        if expected_nav_date is not None and nav_date != _date_text(expected_nav_date):
            raise ValueError("NAV valuation evidence date scope mismatch")
        path = self._path(account=account, nav_date=nav_date, digest=digest)
        artifact = json.loads(path.read_text(encoding="utf-8"))
        normalized = self._validate_artifact(
            artifact,
            expected_account=account,
            expected_nav_date=nav_date,
            expected_digest=digest,
        )
        return {
            "valuation_ref": reference,
            "artifact_digest": digest,
            "artifact": artifact,
            "normalized_valuation": normalized,
        }

    @staticmethod
    def _validate_artifact(
        artifact: Mapping[str, Any],
        *,
        expected_account: str,
        expected_nav_date: str,
        expected_digest: str,
    ) -> NormalizedValuationSnapshot:
        if artifact.get("schema_version") != EVIDENCE_VERSION:
            raise ValueError("unsupported NAV valuation evidence version")
        if artifact.get("account") != expected_account:
            raise ValueError("NAV valuation evidence account mismatch")
        if artifact.get("nav_date") != expected_nav_date:
            raise ValueError("NAV valuation evidence date mismatch")
        for field in (
            "source_run_id",
            "snapshot_time",
            "captured_at",
            "source_effect_store_revision",
        ):
            if not str(artifact.get(field) or "").strip():
                raise ValueError(f"NAV valuation evidence {field} is required")
        datetime.fromisoformat(
            str(artifact["snapshot_time"]).replace("Z", "+00:00")
        )
        datetime.fromisoformat(
            str(artifact["captured_at"]).replace("Z", "+00:00")
        )
        preparation = artifact.get("preparation")
        if preparation not in {
            "cash_flow_gate_failure",
            "futu_scheduled_capture",
            "historical_recovery",
            "historical_receipt_recovery",
            "historical_gap_recovery",
            "daily_pending_prior_gap",
        }:
            raise ValueError("NAV valuation evidence preparation is invalid")
        source_receipt_key = str(artifact.get("source_receipt_key") or "").strip()
        if preparation == "historical_receipt_recovery":
            source_run_id = str(artifact.get("source_run_id") or "")
            source_suffix = f":{expected_account}"
            if not source_run_id.endswith(source_suffix):
                raise ValueError("NAV valuation evidence source run scope mismatch")
            if source_receipt_key != f"nav:{source_run_id[:-len(source_suffix)]}":
                raise ValueError("NAV valuation evidence source receipt mismatch")
        elif source_receipt_key:
            raise ValueError("NAV valuation evidence source receipt is not allowed")
        holdings_digest = str(artifact.get("holdings_digest") or "")
        if not _DIGEST_RE.fullmatch(holdings_digest):
            raise ValueError("NAV valuation evidence holdings digest is invalid")
        if not _DIGEST_RE.fullmatch(
            str(artifact.get("cash_flow_financial_fingerprint") or "")
        ):
            raise ValueError("NAV valuation evidence cash-flow fingerprint is invalid")
        body = {key: value for key, value in artifact.items() if key != "artifact_digest"}
        actual_digest = digest_payload(body)
        if artifact.get("artifact_digest") != actual_digest:
            raise ValueError("NAV valuation evidence artifact digest mismatch")
        if actual_digest != expected_digest:
            raise ValueError("NAV valuation evidence reference digest mismatch")
        normalized = NormalizedValuationSnapshot._from_evidence_payload(
            artifact.get("valuation") or {},
            expected_digest=str(artifact.get("valuation_digest") or ""),
        )
        if normalized.account != expected_account:
            raise ValueError("NAV valuation evidence valuation account mismatch")
        valuation_holdings_digest = str(
            (normalized.canonical_payload().get("holdings_provenance") or {}).get(
                "normalized_holdings_digest"
            )
            or ""
        )
        if valuation_holdings_digest != holdings_digest:
            raise ValueError("NAV valuation evidence holdings digest mismatch")
        if preparation == "futu_scheduled_capture":
            capture = (normalized.canonical_payload().get("holdings_provenance") or {}).get("futu_capture") or {}
            if (
                capture.get("status") != "verified" or capture.get("account") != expected_account
                or not capture.get("snapshot_id") or not capture.get("fx")
            ):
                raise ValueError("invalid Futu scheduled NAV capture")
        if preparation == "historical_receipt_recovery":
            holdings_provenance = dict(
                normalized.canonical_payload().get("holdings_provenance") or {}
            )
            if (
                holdings_provenance.get("source_mode") != "nav_receipt_outbox"
                or not _DIGEST_RE.fullmatch(
                    str(holdings_provenance.get("raw_record_digest") or "")
                )
                or int(holdings_provenance.get("record_count") or 0) <= 0
            ):
                raise ValueError(
                    "NAV valuation evidence historical holdings provenance is invalid"
                )
        return normalized


def verify_replay_cash_flow_evidence_freshness(
    artifact: Mapping[str, Any],
    cash_flow_dataset: Any,
) -> tuple[bool, Optional[str], Optional[str]]:
    """Shared freshness check verifying BOTH financial and FX confirmation fingerprints.

    Returns ``(ok, error_code, error_message)``.
    """
    expected_fin = artifact.get("cash_flow_financial_fingerprint")
    if cash_flow_dataset.financial_fingerprint != expected_fin:
        return (
            False,
            "archived_evidence_cash_flow_drifted",
            "NAV valuation replay cash-flow fingerprint mismatch",
        )
    expected_fx = artifact.get("cash_flow_fx_confirmation_fingerprint")
    if expected_fx is None:
        tpe = artifact.get("target_period_evidence")
        if isinstance(tpe, Mapping):
            expected_fx = tpe.get("fx_confirmation_fingerprint")
    if expected_fx is not None:
        actual_fx = getattr(cash_flow_dataset, "fx_confirmation_fingerprint", None)
        if actual_fx != expected_fx:
            return (
                False,
                "archived_evidence_fx_confirmation_drifted",
                "NAV valuation replay cash-flow FX confirmation fingerprint mismatch",
            )
    return True, None, None


def _rows(payload: Any) -> list[dict[str, Any]]:
    if hasattr(payload, "to_dict"):
        return [dict(row) for row in payload.to_dict(orient="records")]
    if isinstance(payload, list):
        return [dict(row) for row in payload]
    raise RuntimeError("historical price provider returned unsupported rows")


def _fetch_opend_daily_closes(
    symbols: Sequence[str],
    nav_date: date,
    *,
    require_exact_code: bool = False,
) -> dict[str, dict[str, Any]]:
    try:
        import futu as futu_sdk
    except ImportError:
        try:
            import moomoo as futu_sdk
        except ImportError as exc:
            raise RuntimeError("Futu OpenAPI SDK is required for historical prices") from exc

    ctx = futu_sdk.OpenQuoteContext(
        host=config.get("futu.opend.host", "127.0.0.1"),
        port=int(config.get_int("futu.opend.port", 11111) or 11111),
    )
    result: dict[str, dict[str, Any]] = {}
    try:
        for symbol in symbols:
            response = ctx.request_history_kline(
                code=symbol,
                start=nav_date.isoformat(),
                end=nav_date.isoformat(),
                ktype=futu_sdk.KLType.K_DAY,
                autype=futu_sdk.AuType.NONE,
                max_count=1,
            )
            ret, data = response[:2]
            if ret != getattr(futu_sdk, "RET_OK", 0):
                raise RuntimeError(f"OpenD historical close failed for {symbol}: {data}")
            matches = [
                row
                for row in _rows(data)
                if str(row.get("time_key") or "")[:10] == nav_date.isoformat()
                and (
                    (str(row.get("code") or "") == symbol)
                    if require_exact_code
                    else (not str(row.get("code") or "").strip() or str(row.get("code") or "") == symbol)
                )
            ]
            if len(matches) != 1:
                raise ValueError(
                    f"OpenD returned no unique exact-date close for {symbol}"
                )
            entry: dict[str, Any] = {
                "fact_date": nav_date.isoformat(),
                "price": matches[0].get("close"),
            }
            if require_exact_code:
                entry["code"] = str(matches[0].get("code") or "")
                entry["adjustment_basis"] = "unadjusted"
            result[symbol] = entry
    finally:
        ctx.close()
    return result


def evaluate_option_market_session(
    market: str, nav_date: date | None, *, calendar: Any,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate the latest eligible close using one local clock observation."""
    from datetime import time, timedelta
    from zoneinfo import ZoneInfo

    zone_name = {"US": "America/New_York", "HK": "Asia/Hong_Kong"}[market]
    zone = ZoneInfo(zone_name)
    local_now = now_utc.astimezone(zone) if now_utc is not None else datetime.now(zone)
    cutoff = time(16, 15) if market == "US" else time(16, 30)
    target = nav_date or local_now.date()
    eligible_date = target
    if nav_date is None and local_now.time() <= cutoff:
        eligible_date -= timedelta(days=1)
    result = {
        "market": market, "timezone": zone_name, "close_cutoff": cutoff.isoformat(),
        "local_now": local_now.isoformat(), "target_date": target.isoformat(),
        "session_date": None, "market_open": None, "closed": False,
        "eligible": False, "reason": "no_recent_option_market_session",
    }
    explain_market = getattr(calendar, "explain_market", None)
    for offset in range(31):
        candidate = eligible_date - timedelta(days=offset)
        if callable(explain_market):
            market_info = explain_market(candidate, market)
            if market_info["reason"] == "weekend":
                continue
            state = market_info.get("market_open")
            result.update(session_date=candidate.isoformat(), market_open=state)
            if state is None:
                result["reason"] = "option_market_calendar_unavailable"
                upstream_error = market_info.get("upstream_error")
                if not upstream_error:
                    last_error_fn = getattr(calendar, "last_market_error", None)
                    upstream_error = last_error_fn(market) if callable(last_error_fn) else None
                if upstream_error:
                    result["upstream_error"] = upstream_error
                return result
            if state:
                closed = local_now > datetime.combine(candidate, cutoff, zone)
                result.update(closed=closed, eligible=closed,
                              reason="closed" if closed else "option_market_session_not_closed")
                return result
            continue
        try:
            explanation = calendar.explain(candidate)
        except RuntimeError as exc:
            if "trading calendar unavailable" not in str(exc):
                raise
            result.update(
                session_date=candidate.isoformat(),
                market_open=None,
                reason="option_market_calendar_unavailable",
            )
            last_error_fn = getattr(calendar, "last_market_error", None)
            upstream_error = last_error_fn(market) if callable(last_error_fn) else None
            if upstream_error:
                result["upstream_error"] = upstream_error
            return result
        if explanation["reason"] == "weekend":
            continue
        state = explanation.get("markets", {}).get(market)
        result.update(session_date=candidate.isoformat(), market_open=state)
        if state is None:
            result["reason"] = "option_market_calendar_unavailable"
            upstream_error = (explanation.get("market_errors") or {}).get(market)
            if not upstream_error:
                last_error_fn = getattr(calendar, "last_market_error", None)
                upstream_error = last_error_fn(market) if callable(last_error_fn) else None
            if upstream_error:
                result["upstream_error"] = upstream_error
            return result
        if state:
            closed = local_now > datetime.combine(candidate, cutoff, zone)
            result.update(closed=closed, eligible=closed,
                          reason="closed" if closed else "option_market_session_not_closed")
            return result
    result["session_date"] = None
    return result


def fetch_option_closes(
    holdings: Sequence[Any],
    nav_date: date | None,
    rates: Mapping[str, Any],
    *, calendar: Any = None, now_utc: datetime | None = None, close_fetcher: Any = None,
) -> dict[str, dict[str, Any]]:
    """Return exact-contract closing marks for the latest eligible market sessions."""
    from collections import defaultdict
    from src.app.business_calendar_service import BusinessCalendarService
    from src.domain.snapshot_contracts import finite_decimal
    from src.pricing.payload import positive_finite_decimal

    calendar = calendar or BusinessCalendarService.from_config()
    close_fetcher = close_fetcher or _fetch_opend_daily_closes
    sessions: dict[str, date] = {}
    symbols_by_date = defaultdict(dict)
    for holding in holdings:
        market, separator, _ = holding.asset_id.partition(".")
        expected_currency = {"US": "USD", "HK": "HKD"}.get(market)
        if not separator or expected_currency is None or holding.currency != expected_currency:
            raise ValueError(f"invalid option code or currency: {holding.asset_id}")
        if market not in sessions:
            session = evaluate_option_market_session(market, nav_date, calendar=calendar, now_utc=now_utc)
            if not session["eligible"]:
                candidate = session["session_date"]
                if session["reason"] == "option_market_calendar_unavailable":
                    upstream_error = session.get("upstream_error")
                    suffix = f" ({upstream_error})" if upstream_error else ""
                    raise ValueError(
                        f"option market calendar unavailable: {market} {candidate}{suffix}"
                    )
                if session["reason"] == "option_market_session_not_closed":
                    raise ValueError(f"option market session has not closed: {market} {candidate}")
                raise ValueError(f"no recent option market session: {market}")
            sessions[market] = date.fromisoformat(session["session_date"])
        symbols_by_date[sessions[market]][holding.asset_id] = expected_currency

    quotes = {}
    for fact_date, symbols in symbols_by_date.items():
        rows = close_fetcher(sorted(symbols), fact_date, require_exact_code=True)
        for symbol, currency in symbols.items():
            price = finite_decimal(rows[symbol]["price"], field="option close")
            if price < 0:
                raise ValueError(f"negative option close: {symbol}")
            fx = positive_finite_decimal(rates[f"{currency}CNY"], f"{currency}CNY")
            quotes[symbol] = {
                "code": symbol,
                "price": str(price),
                "cny_price": str(price * fx),
                "exchange_rate": float(fx),
                "currency": currency,
                "fact_date": fact_date.isoformat(),
                "source": "futu_opend_option_close",
                "fetched_at": datetime.now(timezone.utc).isoformat(),
            }
    return quotes


def _fetch_eastmoney_fund_nav(
    code: str,
    nav_date: date,
    *,
    allow_prior_fund_nav_days: int = 0,
) -> dict[str, Any]:
    import requests

    lookback = _validate_allow_prior_fund_nav_days(allow_prior_fund_nav_days)
    min_date = nav_date - timedelta(days=lookback)
    response = requests.get(
        "https://api.fund.eastmoney.com/f10/lsjz",
        params={
            "fundCode": code,
            "pageIndex": 1,
            "pageSize": 100,
            "startDate": "",
            "endDate": nav_date.isoformat(),
        },
        headers={
            "Referer": f"https://fundf10.eastmoney.com/jjjz_{code}.html",
            "User-Agent": "portfolio-management historical NAV evidence",
        },
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    rows = ((payload.get("Data") or {}).get("LSJZList") or [])
    eligible: list[tuple[date, dict[str, Any]]] = []
    for row in rows:
        raw_date = str(row.get("FSRQ") or "").strip()[:10]
        raw_price = str(row.get("DWJZ") or "").strip()
        if not raw_date or not raw_price:
            continue
        try:
            row_date = date.fromisoformat(raw_date)
        except ValueError:
            continue
        if min_date <= row_date <= nav_date:
            eligible.append((row_date, row))
    if not eligible:
        if lookback == 0:
            raise ValueError(f"Eastmoney has no exact fund NAV on {nav_date}: {code}")
        raise ValueError(
            f"Eastmoney has no fund NAV in [{min_date}, {nav_date}]: {code}"
        )
    eligible.sort(key=lambda item: item[0], reverse=True)
    row_date, row = eligible[0]
    return {"fact_date": row_date.isoformat(), "price": row["DWJZ"]}


def _opend_symbol(holding: Any) -> tuple[str, str]:
    from src.domain.nav.exchange_calendar import resolve_exchange_security_target

    _, symbol, currency = resolve_exchange_security_target(
        getattr(holding, "asset_id", None),
        getattr(holding, "asset_type", None),
        getattr(holding, "currency", None),
    )
    return symbol, currency


def _callable_accepts_kwarg(fn: Callable[..., Any], kwarg: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg:
            return True
    return False


def build_historical_price_snapshot(
    holdings: Sequence[Any],
    *,
    nav_date: date,
    valuation_as_of: str,
    usdcny: Any,
    hkdcny: Any,
    opend_loader: Optional[
        Callable[[Sequence[str], date], Mapping[str, Mapping[str, Any]]]
    ] = None,
    fund_loader: Optional[Callable[..., Mapping[str, Any]]] = None,
    allow_prior_fund_nav_days: int = 0,
    existing_option_prices: Optional[Mapping[str, Mapping[str, Any]]] = None,
    option_close_fetcher: Optional[
        Callable[..., Mapping[str, Mapping[str, Any]]]
    ] = None,
    calendar: Any = None,
    option_close_now_utc: Optional[datetime] = None,
) -> dict[str, dict[str, Any]]:
    """Build one fail-closed, deterministic historical price snapshot."""

    from src.domain.snapshot_contracts import finite_decimal
    from src.models import AssetType
    from src.asset_utils import normalize_code
    from src.pricing.classifier import is_etf
    from src.pricing.fixed import (
        get_cash_price_with_rates,
        get_crypto_value_price_with_rates,
        get_mmf_price_with_rates,
        get_pending_asset_price,
    )
    from src.pricing.payload import normalize_price_payload, positive_finite_decimal

    lookback = _validate_allow_prior_fund_nav_days(allow_prior_fund_nav_days)
    datetime.fromisoformat(str(valuation_as_of).replace("Z", "+00:00"))
    usdcny_dec = positive_finite_decimal(usdcny, "USDCNY")
    hkdcny_dec = positive_finite_decimal(hkdcny, "HKDCNY")
    rate_decimals = {
        "USDCNY": usdcny_dec,
        "HKDCNY": hkdcny_dec,
    }
    rates = {
        "USDCNY": float(usdcny_dec),
        "HKDCNY": float(hkdcny_dec),
    }
    prices: dict[str, dict[str, Any]] = {}
    exchange_jobs: dict[str, tuple[str, str]] = {}
    fund_codes: set[str] = set()
    option_holdings: list[Any] = []
    fund_types = {AssetType.FUND, AssetType.OTC_FUND, AssetType.CN_FUND}

    for holding in holdings:
        if Decimal(str(holding.quantity)) == 0:
            continue
        code = str(holding.asset_id or "").strip()
        normalized_code = normalize_code(code)
        from src.models import FUTU_PENDING_ASSET_ID

        if code == FUTU_PENDING_ASSET_ID:
            payload = get_pending_asset_price(code)
        elif holding.asset_type == AssetType.CASH:
            payload = get_cash_price_with_rates(code, rates)
        elif holding.asset_type == AssetType.MMF:
            payload = get_mmf_price_with_rates(code, rates)
        elif holding.asset_type == AssetType.CRYPTO:
            payload = get_crypto_value_price_with_rates(code, rates)
        elif holding.asset_type == AssetType.OPTION:
            market, sep, _ = code.partition(".")
            expected_currency = {"US": "USD", "HK": "HKD"}.get(market)
            if (
                not sep
                or expected_currency is None
                or str(holding.currency or "").upper() != expected_currency
            ):
                raise ValueError(f"invalid option code or currency: {code}")
            if existing_option_prices is not None and code in existing_option_prices:
                ev = existing_option_prices[code]
                if not isinstance(ev, Mapping):
                    raise ValueError(f"invalid existing option price payload: {code}")
                ev_code = str(ev.get("code") or "").strip()
                if ev_code and ev_code != code:
                    raise ValueError(
                        f"existing option price code mismatch for {code}: {ev_code}"
                    )
                if str(ev.get("source") or "").strip() != "futu_opend_option_close":
                    raise ValueError(
                        f"existing option price source must be futu_opend_option_close: {code}"
                    )
                if str(ev.get("fact_date") or "").strip() != nav_date.isoformat():
                    raise ValueError(
                        f"existing option price fact_date mismatch for {code}"
                    )
                if str(ev.get("currency") or "").strip().upper() != expected_currency:
                    raise ValueError(
                        f"existing option price currency mismatch for {code}"
                    )
                opt_price = finite_decimal(ev.get("price"), field=f"{code} option close")
                if opt_price < 0:
                    raise ValueError(f"negative option close: {code}")
                fx = rate_decimals[f"{expected_currency}CNY"]
                prices[code] = {
                    "code": code,
                    "price": str(opt_price),
                    "cny_price": str(opt_price * fx),
                    "exchange_rate": float(fx),
                    "currency": expected_currency,
                    "market_type": "option",
                    "fact_date": nav_date.isoformat(),
                    "source": "futu_opend_option_close",
                    "provider": "futu_opend",
                    "retrieved_at": valuation_as_of,
                    "fetched_at": valuation_as_of,
                }
            else:
                option_holdings.append(holding)
            continue
        elif holding.asset_type in {
            AssetType.A_STOCK,
            AssetType.HK_STOCK,
            AssetType.US_STOCK,
            AssetType.EXCHANGE_FUND,
        } or is_etf(normalized_code):
            symbol, currency = _opend_symbol(holding)
            if str(holding.currency or "").upper() != currency:
                raise ValueError(f"historical price currency mismatch for {code}")
            exchange_jobs[code] = (symbol, currency)
            continue
        elif holding.asset_type in fund_types:
            if str(holding.currency or "").upper() != "CNY":
                raise ValueError(f"historical fund currency mismatch for {code}")
            fund_codes.add(code)
            continue
        else:
            raise ValueError(f"unsupported historical price asset: {code}")
        if str(holding.currency or "").upper() != payload["currency"]:
            raise ValueError(f"historical price currency mismatch for {code}")
        payload.update(
            {
                "provider": "fixed",
                "fact_date": nav_date.isoformat(),
                "retrieved_at": valuation_as_of,
                "fetched_at": valuation_as_of,
            }
        )
        prices[code] = normalize_price_payload(payload)

    load_opend = opend_loader or _fetch_opend_daily_closes
    close_rows = load_opend(
        tuple(sorted({symbol for symbol, _ in exchange_jobs.values()})),
        nav_date,
    ) if exchange_jobs else {}
    for code, (symbol, currency) in exchange_jobs.items():
        row = dict(close_rows.get(symbol) or {})
        if str(row.get("fact_date") or "") != nav_date.isoformat():
            raise ValueError(f"OpenD close fact date mismatch for {symbol}")
        price = positive_finite_decimal(row.get("price"), f"{symbol} close")
        exchange_rate = Decimal("1") if currency == "CNY" else rate_decimals[
            f"{currency}CNY"
        ]
        prices[code] = normalize_price_payload(
            {
                "code": code,
                "price": price,
                "currency": currency,
                "exchange_rate": exchange_rate,
                "cny_price": price * exchange_rate,
                "market_type": "historical_exchange",
                "source": "futu_opend_history",
                "provider": "futu_opend",
                "fact_date": nav_date.isoformat(),
                "retrieved_at": valuation_as_of,
                "fetched_at": valuation_as_of,
            }
        )

    if option_holdings:
        opt_quotes = fetch_option_closes(
            option_holdings,
            nav_date,
            rate_decimals,
            calendar=calendar,
            now_utc=option_close_now_utc,
            close_fetcher=option_close_fetcher,
        )
        for holding in option_holdings:
            code = str(holding.asset_id or "").strip()
            raw_opt = opt_quotes.get(code)
            if not isinstance(raw_opt, Mapping):
                raise ValueError(f"missing historical option close for {code}")
            expected_currency = str(holding.currency or "").upper()
            if str(raw_opt.get("currency") or "").strip().upper() != expected_currency:
                raise ValueError(f"option close currency mismatch for {code}")
            opt_fact_date = date.fromisoformat(str(raw_opt.get("fact_date") or "").strip())
            if opt_fact_date > nav_date:
                raise ValueError(f"option close fact_date is after target date: {code}")
            opt_price = finite_decimal(raw_opt.get("price"), field=f"{code} option close")
            if opt_price < 0:
                raise ValueError(f"negative option close: {code}")
            fx = rate_decimals[f"{expected_currency}CNY"]
            prices[code] = {
                "code": code,
                "price": str(opt_price),
                "cny_price": str(opt_price * fx),
                "exchange_rate": float(fx),
                "currency": expected_currency,
                "market_type": "option",
                "fact_date": opt_fact_date.isoformat(),
                "source": "futu_opend_option_close",
                "provider": "futu_opend",
                "retrieved_at": valuation_as_of,
                "fetched_at": valuation_as_of,
            }

    load_fund = fund_loader or _fetch_eastmoney_fund_nav
    min_fund_date = nav_date - timedelta(days=lookback)
    for code in sorted(fund_codes):
        if fund_loader is None or _callable_accepts_kwarg(
            load_fund, "allow_prior_fund_nav_days"
        ):
            row = dict(
                load_fund(code, nav_date, allow_prior_fund_nav_days=lookback) or {}
            )
        else:
            row = dict(load_fund(code, nav_date) or {})
        fact_date = date.fromisoformat(str(row.get("fact_date") or ""))
        if fact_date > nav_date:
            raise ValueError(f"Eastmoney fund NAV is after target date: {code}")
        if fact_date < min_fund_date:
            raise ValueError(
                f"Eastmoney fund NAV {fact_date} is older than lookback window "
                f"[{min_fund_date}, {nav_date}]: {code}"
            )
        price = positive_finite_decimal(row.get("price"), f"{code} fund NAV")
        prices[code] = normalize_price_payload(
            {
                "code": code,
                "price": price,
                "currency": "CNY",
                "exchange_rate": 1,
                "cny_price": price,
                "market_type": "fund",
                "source": "eastmoney_history",
                "provider": "eastmoney",
                "fact_date": fact_date.isoformat(),
                "retrieved_at": valuation_as_of,
                "fetched_at": valuation_as_of,
            }
        )
    return prices


class HistoricalNavValuationEvidenceService:
    """Prepare the one legacy valuation artifact through current gates."""

    def __init__(
        self,
        *,
        storage: Any,
        portfolio: Any,
        holdings_preflight: Any = None,
        evidence_store: Optional[NavValuationEvidenceStore] = None,
        receipt_store: Any = None,
        operation_state_store: Any = None,
        holdings_evidence_store: Any = None,
        price_snapshot_builder: Callable[..., dict[str, dict[str, Any]]] = (
            build_historical_price_snapshot
        ),
    ) -> None:
        self.storage = storage
        self.portfolio = portfolio
        self.holdings_preflight = holdings_preflight
        self.evidence_store = evidence_store or NavValuationEvidenceStore()
        self.receipt_store = receipt_store
        self.operation_state_store = operation_state_store
        self.holdings_evidence_store = holdings_evidence_store
        self.price_snapshot_builder = price_snapshot_builder

    def _load_receipt_holdings(
        self,
        *,
        account: str,
        nav_date: date,
        source_run_id: str,
        expected_holdings_digest: str,
        read_only: bool = False,
        receipt_store_override: Any = None,
    ) -> tuple[Any, str]:
        from src.app.holdings_nav_preflight_service import (
            ValidatedHoldingsSnapshot,
        )
        from src.app.operation_state import OperationStateStore

        suffix = f":{account}"
        if not source_run_id.endswith(suffix) or len(source_run_id) == len(suffix):
            raise ValueError("historical receipt source run scope mismatch")
        parent_run_id = source_run_id[: -len(suffix)]
        receipt_key = f"nav:{parent_run_id}"
        receipt_store = (
            receipt_store_override
            or self.receipt_store
            or OperationStateStore(read_only=read_only)
        )
        receipt = receipt_store.get_nav_receipt(receipt_key)
        if not receipt:
            raise ValueError("historical NAV receipt not found")
        payload = dict(receipt.get("payload") or {})
        if (
            payload.get("run_id") != parent_run_id
            or str(payload.get("date") or "")[:10] != nav_date.isoformat()
            or payload.get("dry_run") is not False
            or payload.get("confirm") is not True
            or payload.get("success") is not False
            or payload.get("status") not in {"failed", "partial"}
        ):
            raise ValueError("historical NAV receipt scope mismatch")
        matches = [
            dict(item)
            for item in list(payload.get("items") or [])
            if isinstance(item, Mapping) and item.get("run_id") == source_run_id
        ]
        if len(matches) != 1:
            raise ValueError("historical NAV receipt account item is not unique")
        item = matches[0]
        if (
            item.get("account") != account
            or str(item.get("date") or "")[:10] != nav_date.isoformat()
            or item.get("dry_run") is not False
            or item.get("confirm") is not True
            or item.get("success") is not False
            or item.get("status") != "failed"
        ):
            raise ValueError("historical NAV receipt account scope mismatch")
        holdings_preflight = dict(item.get("holdings_preflight") or {})
        snapshot = ValidatedHoldingsSnapshot.from_public_validation(
            account=account,
            validation=dict(holdings_preflight.get("validation") or {}),
            provenance=dict(holdings_preflight.get("holdings_snapshot") or {}),
            expected_normalized_holdings_digest=expected_holdings_digest,
        )
        return snapshot, receipt_key

    @staticmethod
    def _extract_verified_source_fx_rates(
        source_artifact: Mapping[str, Any],
        source_normalized: NormalizedValuationSnapshot,
    ) -> dict[str, Decimal]:
        """Collect and cross-verify every archived FX source per currency pair."""
        from src.pricing.payload import positive_finite_decimal

        sources: list[tuple[str, Mapping[str, Any]]] = []
        tpe = source_artifact.get("target_period_evidence")
        if isinstance(tpe, Mapping):
            futu_fx = tpe.get("futu_fx_rates")
            if isinstance(futu_fx, Mapping):
                sources.append(("target_period_evidence.futu_fx_rates", futu_fx))
            futu_cap = tpe.get("futu_capture")
            if isinstance(futu_cap, Mapping):
                fx = futu_cap.get("fx")
                if isinstance(fx, Mapping) and isinstance(fx.get("rates"), Mapping):
                    sources.append(("target_period_evidence.futu_capture.fx.rates", fx["rates"]))
        prov = source_normalized.canonical_payload().get("holdings_provenance")
        if isinstance(prov, Mapping):
            futu_cap = prov.get("futu_capture")
            if isinstance(futu_cap, Mapping):
                fx = futu_cap.get("fx")
                if isinstance(fx, Mapping) and isinstance(fx.get("rates"), Mapping):
                    sources.append(("holdings_provenance.futu_capture.fx.rates", fx["rates"]))

        verified: dict[str, Decimal] = {}
        for pair in ("USDCNY", "HKDCNY"):
            seen: list[tuple[str, Decimal]] = []
            for source_name, mapping in sources:
                if pair not in mapping:
                    continue
                val = positive_finite_decimal(mapping[pair], f"{source_name}.{pair}")
                seen.append((source_name, val))
            if not seen:
                continue
            first_name, first_val = seen[0]
            for other_name, other_val in seen[1:]:
                if other_val != first_val:
                    raise ValueError(
                        f"conflicting archived {pair} rates in source_valuation_ref: "
                        f"{first_name}={first_val} vs {other_name}={other_val}"
                    )
            verified[pair] = first_val
        return verified

    @staticmethod
    def _copy_sqlite_readonly(src_db: Path, dst_dir: Path) -> Optional[Path]:
        """Pure byte-level read-only copy of a SQLite DB (+ WAL if present).

        Never calls sqlite3.connect() on the original file, preventing WAL
        checkpoints, -shm mutations, or lock-file creation in the live data dir.
        """
        if not src_db.exists():
            return None
        dst_db = dst_dir / src_db.name
        shutil.copy2(src_db, dst_db)
        wal = Path(f"{src_db}-wal")
        if wal.exists():
            shutil.copy2(wal, Path(f"{dst_db}-wal"))
        return dst_db

    @contextmanager
    def _isolated_preview_context(self, *, write: bool):
        """For preview (write=False), clone any disk-backed SQLite DBs into a
        disposable temp dir using pure read-only byte copies so the live data
        directory experiences ZERO file, WAL, SHM, or lock mutations."""
        if write:
            yield (
                self.storage,
                self.portfolio,
                self.operation_state_store,
                self.receipt_store,
            )
            return

        from src.app.cash_flow_effect_service import CashFlowEffectService
        from src.app.cash_flow_effect_store import CashFlowEffectStore
        from src.app.operation_state import OperationStateStore
        from src.portfolio import PortfolioManager
        from src.storage.sqlite.storage import SqliteStorage

        with tempfile.TemporaryDirectory(prefix="mino-nav-ev-preview-") as tmp_dir:
            tmp_dir_path = Path(tmp_dir)
            active_storage = self.storage
            active_portfolio = self.portfolio
            active_op_store = self.operation_state_store
            active_receipt_store = self.receipt_store

            # 1. Isolate primary portfolio.sqlite3 if backed by SqliteStorage
            #    or deferred (self.storage is None on sqlite backend preview)
            #    so live portfolio.sqlite3 / -wal / -shm are never opened.
            if self.storage is None:
                src_portfolio_db = config.get_sqlite_db_path()
                copied_portfolio_db = self._copy_sqlite_readonly(
                    src_portfolio_db, tmp_dir_path
                )
                if copied_portfolio_db is None:
                    raise RuntimeError(
                        "SQLite primary database is not initialized: "
                        f"{src_portfolio_db}; run `mino admin storage init --backend sqlite "
                        "--cutover-date YYYY-MM-DD --confirm`"
                    )
                active_storage = SqliteStorage(
                    copied_portfolio_db,
                    data_dir=tmp_dir_path,
                )
                active_portfolio = PortfolioManager(
                    storage=active_storage,
                    price_fetcher=None,
                )
            else:
                storage_db_path = getattr(self.storage, "db_path", None)
                if isinstance(self.storage, SqliteStorage) and storage_db_path is not None:
                    copied_portfolio_db = self._copy_sqlite_readonly(
                        Path(storage_db_path), tmp_dir_path
                    )
                    if copied_portfolio_db is not None:
                        active_storage = SqliteStorage(
                            copied_portfolio_db,
                            data_dir=tmp_dir_path,
                        )
                        if isinstance(self.portfolio, PortfolioManager):
                            active_portfolio = PortfolioManager(
                                storage=active_storage,
                                price_fetcher=self.portfolio.price_fetcher,
                            )

            # 2. Isolate mino_operation_state.sqlite3 when disk-backed (injected OR default)
            src_op_path: Optional[Path] = None
            op_is_disk_backed = False
            if self.operation_state_store is not None:
                cand_p = getattr(self.operation_state_store, "db_path", None)
                if cand_p is not None:
                    src_op_path = Path(cand_p)
                    op_is_disk_backed = True
            elif self.receipt_store is not None:
                cand_p = getattr(self.receipt_store, "db_path", None)
                if cand_p is not None:
                    src_op_path = Path(cand_p)
                    op_is_disk_backed = True
            else:
                src_op_path = OperationStateStore.resolve_db_path_read_only()
                op_is_disk_backed = True

            if op_is_disk_backed and src_op_path is not None:
                copied_op_db = self._copy_sqlite_readonly(src_op_path, tmp_dir_path)
                if copied_op_db is not None:
                    # Open inside disposable tmp_dir so uncheckpointed WAL rows are readable
                    # while live data_dir remains 100% untouched.
                    tmp_op_store = OperationStateStore(copied_op_db)
                    active_op_store = tmp_op_store
                    if self.receipt_store is None or getattr(
                        self.receipt_store, "db_path", None
                    ) is not None:
                        active_receipt_store = tmp_op_store
                else:
                    active_op_store = None

            # 3. Isolate cash_flow_effects.sqlite3 when using real PortfolioManager
            if isinstance(active_portfolio, PortfolioManager):
                active_portfolio.cash_flow_summary_service.data_dir = tmp_dir_path
                if active_op_store is not None:
                    active_portfolio.cash_flow_summary_service.operation_state_store = (
                        active_op_store
                    )
                    active_portfolio.nav_record_service._operation_state_store = (
                        active_op_store
                    )
                src_eff_path = CashFlowEffectStore.resolve_db_path()
                cutover = config.get("cash_flow.effects.cutover_date")
                copied_eff_db = self._copy_sqlite_readonly(src_eff_path, tmp_dir_path)
                if copied_eff_db is not None or cutover not in (None, ""):
                    tmp_eff_db = copied_eff_db or (tmp_dir_path / src_eff_path.name)
                    tmp_eff_store = CashFlowEffectStore(tmp_eff_db)
                    tmp_eff_store.assert_cutover(cutover)
                    active_portfolio.nav_record_service._cash_flow_effect_service = (
                        CashFlowEffectService(
                            storage=active_storage,
                            store=tmp_eff_store,
                        )
                    )

            yield (
                active_storage,
                active_portfolio,
                active_op_store,
                active_receipt_store,
            )

    @staticmethod
    def _build_cash_flow_dataset_scoped(
        portfolio: Any,
        *,
        account: str,
        nav_date: date,
        run_id: str,
        read_only: bool,
    ) -> Any:
        kwargs: dict[str, Any] = {
            "account": account,
            "nav_date": nav_date,
            "run_id": run_id,
        }
        if read_only and _callable_accepts_kwarg(
            portfolio.build_cash_flow_dataset, "read_only"
        ):
            kwargs["read_only"] = True
        return portfolio.build_cash_flow_dataset(**kwargs)

    @staticmethod
    def _snapshot_holdings_on_date(
        storage: Any, account: str, as_of: date
    ) -> Optional[list[Any]]:
        """Convert persisted HoldingSnapshot rows to Holding objects using the
        exact same inference contract as HistoricalNavEvidenceBuilder."""
        from src.app.historical_nav_evidence_builder import HistoricalNavEvidenceBuilder
        from src.models import Holding

        reader = getattr(storage, "list_holding_snapshots_fresh", None) or getattr(
            storage, "get_holding_snapshots", None
        )
        snaps = (reader(account=account, as_of=as_of.isoformat()) if callable(reader) else []) or []
        if not snaps:
            return None
        get_holdings = getattr(storage, "get_holdings", None)
        current = (get_holdings(account=account, include_empty=True) if callable(get_holdings) else []) or []
        known_by_key = {(str(h.broker), str(h.asset_id)): h.asset_type for h in current}
        known_by_id = {str(h.asset_id): h.asset_type for h in current}
        out: list[Holding] = []
        for s in snaps:
            qty = getattr(s, "exact_quantity", None)
            if qty is None:
                qty = Decimal(str(s.quantity))
            inferred_type = HistoricalNavEvidenceBuilder._infer_snapshot_asset_type(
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

    def _verify_source_valuation_holdings_binding(
        self,
        *,
        storage: Any,
        operation_state_store: Any,
        receipt_store: Any,
        account: str,
        target_date: date,
        source_valuation_ref: str,
        source_artifact: Mapping[str, Any],
        source_normalized: NormalizedValuationSnapshot,
        source_holdings_provenance: Mapping[str, Any],
        reconstructed_holdings: Sequence[Any],
        resolved_source_run_id: str,
        resolved_holdings_digest: str,
    ) -> None:
        """Enforce 4-layer trusted holdings binding for source_valuation_ref repair."""
        from src.app.historical_holdings_evidence_store import (
            HistoricalHoldingsEvidenceStore,
        )
        from src.app.historical_nav_evidence_builder import HistoricalNavEvidenceBuilder
        from src.app.holdings_nav_preflight_service import HoldingsNavPreflightService
        from src.app.operation_state import OperationStateStore
        from src.domain.nav.holdings_evidence import (
            HoldingsEvidenceError,
            _canonical_holdings_digest,
            reconstruct_holdings_from_evidence,
        )
        from src.domain.snapshot_contracts import normalize_quantity

        # Layer 1a: Structural record count consistency
        raw_rec_count = source_holdings_provenance.get("record_count")
        if raw_rec_count is None or isinstance(raw_rec_count, bool):
            raise ValueError(
                "source_valuation_ref holdings_provenance.record_count is required"
            )
        try:
            expected_record_count = int(raw_rec_count)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "source_valuation_ref holdings_provenance.record_count is invalid"
            ) from exc
        actual_record_count = len(source_normalized.rows) + int(
            source_normalized.excluded_zero_count
        )
        if actual_record_count != expected_record_count:
            raise ValueError(
                "source_valuation_ref holdings row count mismatch: "
                f"rows+excluded_zero={actual_record_count} != record_count={expected_record_count}"
            )

        # Layer 1b: Futu capture cash/MMF balance consistency (scoped to capture broker!)
        source_tpe = source_artifact.get("target_period_evidence")
        futu_captures: list[Mapping[str, Any]] = []
        if isinstance(source_tpe, Mapping) and isinstance(
            source_tpe.get("futu_capture"), Mapping
        ):
            futu_captures.append(source_tpe["futu_capture"])
        if isinstance(source_holdings_provenance.get("futu_capture"), Mapping):
            futu_captures.append(source_holdings_provenance["futu_capture"])
        for futu_cap in futu_captures:
            futu_broker = str(futu_cap.get("broker") or "富途").strip()
            futu_asset_id = str(futu_cap.get("asset_id") or "CNY-CASH").strip()
            if futu_cap.get("target") is not None:
                expected_cash_qty = normalize_quantity(
                    futu_cap["target"], field="futu_capture.target"
                )
                matched_cash = [
                    r
                    for r in source_normalized.rows
                    if r.broker == futu_broker and r.asset_id == futu_asset_id
                ]
                if len(matched_cash) > 1:
                    raise ValueError(
                        f"duplicate {futu_broker}/{futu_asset_id} row in source_valuation_ref"
                    )
                actual_cash_qty = (
                    matched_cash[0].quantity if matched_cash else Decimal("0")
                )
                if actual_cash_qty != expected_cash_qty:
                    raise ValueError(
                        "source_valuation_ref Futu cash row does not match futu_capture.target: "
                        f"{actual_cash_qty} != {expected_cash_qty}"
                    )
            if futu_cap.get("fund_assets") is not None:
                expected_mmf_qty = normalize_quantity(
                    futu_cap["fund_assets"], field="futu_capture.fund_assets"
                )
                matched_mmf = [
                    r
                    for r in source_normalized.rows
                    if r.broker == futu_broker and r.asset_id == "CNY-MMF"
                ]
                if len(matched_mmf) > 1:
                    raise ValueError(
                        f"duplicate {futu_broker}/CNY-MMF row in source_valuation_ref"
                    )
                if matched_mmf:
                    if matched_mmf[0].quantity != expected_mmf_qty:
                        raise ValueError(
                            "source_valuation_ref Futu MMF row does not match futu_capture.fund_assets: "
                            f"{matched_mmf[0].quantity} != {expected_mmf_qty}"
                        )
                elif expected_mmf_qty != 0:
                    raise ValueError(
                        "source_valuation_ref missing Futu CNY-MMF row declared in futu_capture.fund_assets"
                    )

        # Layer 2: Explicit business_holdings_digest check when present
        source_business_digest = _canonical_holdings_digest(reconstructed_holdings)
        if isinstance(source_tpe, Mapping) and "business_holdings_digest" in source_tpe:
            expected_biz_digest = str(
                source_tpe.get("business_holdings_digest") or ""
            ).strip()
            if not _DIGEST_RE.fullmatch(expected_biz_digest):
                raise ValueError(
                    "source_valuation_ref business_holdings_digest is invalid"
                )
            if source_business_digest != expected_biz_digest:
                raise ValueError(
                    "source_valuation_ref business_holdings_digest mismatch"
                )

        # Layer 3: Live read-only holdings preflight cross-check
        live_digest_matched = False
        if self.holdings_preflight is not None:
            preflight = self.holdings_preflight
        else:
            preflight_kwargs: dict[str, Any] = {"storage": storage}
            if isinstance(operation_state_store, OperationStateStore):
                from src.app.holdings_workflow_service import HoldingsWorkflowService

                preflight_kwargs["workflow"] = HoldingsWorkflowService(
                    storage=storage,
                    store=operation_state_store,
                )
            preflight = HoldingsNavPreflightService(**preflight_kwargs)
        preflight_result = preflight.prepare_account(
            account=account,
            dry_run=True,
            confirm=False,
            trigger={
                "mode": "historical_nav_valuation_evidence_source_ref",
                "account": account,
                "nav_date": target_date.isoformat(),
                "source_run_id": resolved_source_run_id,
            },
        )
        if preflight_result.get("success"):
            live_validated = preflight_result["validated_snapshot"]
            if live_validated.normalized_holdings_digest == resolved_holdings_digest:
                live_non_zero = [
                    h
                    for h in live_validated.to_valuation_holdings()
                    if Decimal(str(getattr(h, "_exact_quantity", h.quantity))) != 0
                ]
                live_business_digest = _canonical_holdings_digest(live_non_zero)
                if source_business_digest != live_business_digest:
                    raise ValueError(
                        "source_valuation_ref holdings rows conflict with live holdings sharing identical holdings_digest"
                    )
                live_digest_matched = True

        # Layer 4: Historical holdings evidence conflict check + trusted ledger/evidence binding
        he_store = self.holdings_evidence_store or HistoricalHoldingsEvidenceStore()
        he_candidates = he_store.find_candidates_for_date(account, target_date)
        holdings_evidence_matched = False
        if he_candidates:
            candidate_digests: set[str] = set()
            source_brokers = sorted({str(r.broker) for r in source_normalized.rows if r.broker})
            for cand in he_candidates:
                try:
                    base_h = None
                    cp_h = None
                    ext_d: list[dict[str, Any]] = []
                    if cand.get("mode") == "window_change_declaration":
                        bd = date.fromisoformat(str(cand["base_snapshot_date"]))
                        ed = date.fromisoformat(str(cand["end_date"]))
                        base_h = self._snapshot_holdings_on_date(storage, account, bd)
                        if base_h is None:
                            continue
                        cp_h = self._snapshot_holdings_on_date(storage, account, ed)
                        ext_d = HistoricalNavEvidenceBuilder._confirmed_external_cash_deltas(
                            SimpleNamespace(storage=storage),
                            account,
                            base_date=bd,
                            end_date=ed,
                            base_holdings=base_h,
                        )
                    req_brokers = sorted(
                        set(source_brokers)
                        | {str(h.broker) for h in (base_h or ()) if getattr(h, "broker", None)}
                        | {str(h.broker) for h in (cp_h or ()) if getattr(h, "broker", None)}
                    )
                    rec = reconstruct_holdings_from_evidence(
                        cand,
                        account=account,
                        target_date=target_date,
                        required_brokers=req_brokers,
                        base_snapshot_holdings=base_h,
                        confirmed_external_cash_deltas=ext_d,
                        post_window_checkpoint_holdings=cp_h,
                    )
                    candidate_digests.add(_canonical_holdings_digest(rec.holdings))
                except HoldingsEvidenceError:
                    continue
            if len(candidate_digests) > 1 or any(
                d != source_business_digest for d in candidate_digests
            ):
                raise ValueError(
                    "source_valuation_ref holdings conflict with submitted historical holdings evidence"
                )
            if source_business_digest in candidate_digests:
                holdings_evidence_matched = True

        if not live_digest_matched and not holdings_evidence_matched:
            op_store = operation_state_store
            if op_store is None and callable(
                getattr(receipt_store, "list_nav_run_ledger", None)
            ):
                op_store = receipt_store
            if op_store is None:
                try:
                    op_store = OperationStateStore(read_only=True)
                except FileNotFoundError:
                    op_store = None
            ledger_bound = False
            if op_store is not None and callable(
                getattr(op_store, "list_nav_run_ledger", None)
            ):
                target_day = target_date.isoformat()
                allowed_run_ids = {
                    resolved_source_run_id,
                    f"{resolved_source_run_id}:phase1",
                }
                for entry in op_store.list_nav_run_ledger(account, limit=2000):
                    if entry.get("nav_date") != target_day:
                        continue
                    if entry.get("valuation_ref") != source_valuation_ref:
                        continue
                    status = str(entry.get("status") or "").strip()
                    if status not in {
                        "captured_pending_prior_gap",
                        "blocked_by_prior_gap",
                    }:
                        continue
                    entry_run_id = str(entry.get("run_id") or "").strip()
                    if status == "captured_pending_prior_gap" and entry_run_id:
                        if entry_run_id not in allowed_run_ids:
                            continue
                    ledger_bound = True
                    break
            if not ledger_bound:
                raise ValueError(
                    "source_valuation_ref is not bound to live holdings, nav_run_ledger, "
                    "or verified historical holdings evidence"
                )

    @staticmethod
    def _reconstruct_holdings_from_normalized(
        source_normalized: NormalizedValuationSnapshot,
    ) -> list[Any]:
        holdings: list[Any] = []
        for row in source_normalized.rows:
            if row.quantity == 0:
                continue
            h_obj = row.to_holding(weight=None)
            object.__setattr__(h_obj, "_exact_quantity", row.quantity)
            if row.avg_cost is not None:
                object.__setattr__(h_obj, "_exact_avg_cost", row.avg_cost)
            holdings.append(h_obj)
        return holdings

    def _build_price_snapshot(
        self,
        holdings: Sequence[Any],
        *,
        nav_date: date,
        valuation_as_of: str,
        usdcny: Any,
        hkdcny: Any,
        allow_prior_fund_nav_days: int = 0,
        existing_option_prices: Optional[Mapping[str, Mapping[str, Any]]] = None,
    ) -> dict[str, dict[str, Any]]:
        kwargs: dict[str, Any] = {
            "nav_date": nav_date,
            "valuation_as_of": valuation_as_of,
            "usdcny": usdcny,
            "hkdcny": hkdcny,
        }
        if _callable_accepts_kwarg(
            self.price_snapshot_builder, "allow_prior_fund_nav_days"
        ):
            kwargs["allow_prior_fund_nav_days"] = allow_prior_fund_nav_days
        if existing_option_prices and _callable_accepts_kwarg(
            self.price_snapshot_builder, "existing_option_prices"
        ):
            kwargs["existing_option_prices"] = existing_option_prices
        return self.price_snapshot_builder(holdings, **kwargs)

    def prepare(
        self,
        *,
        account: str,
        nav_date: Any,
        source_run_id: Optional[str] = None,
        expected_holdings_digest: Optional[str] = None,
        expected_cash_flow_fingerprint: Optional[str] = None,
        source_effect_store_revision: Optional[str] = None,
        valuation_as_of: Optional[str] = None,
        usdcny: Any = None,
        hkdcny: Any = None,
        source_valuation_ref: Optional[str] = None,
        allow_prior_fund_nav_days: int = 0,
        write: bool = False,
        confirm: bool = False,
        expected_digest: Optional[str] = None,
    ) -> dict[str, Any]:
        from src.app.holdings_nav_preflight_service import HoldingsNavPreflightService
        from src.pricing.payload import positive_finite_decimal

        lookback = _validate_allow_prior_fund_nav_days(allow_prior_fund_nav_days)
        account = str(account or "").strip()
        source_valuation_ref = str(source_valuation_ref or "").strip() or None
        expected_digest = str(expected_digest or "").strip() or None
        target_date = date.fromisoformat(str(nav_date)[:10])
        if not account:
            raise ValueError("historical evidence scope is incomplete")
        if write and (
            not confirm
            or expected_digest is None
            or not _DIGEST_RE.fullmatch(expected_digest)
        ):
            raise ValueError(
                "historical evidence write requires confirm and expected digest"
            )

        source_run_id_str = ""
        expected_holdings_digest_str = ""
        expected_cash_flow_fingerprint_str = ""
        source_effect_store_revision_str = ""
        valuation_as_of_str = ""
        if source_valuation_ref is None:
            source_run_id_str = str(source_run_id or "").strip()
            expected_holdings_digest_str = str(expected_holdings_digest or "").strip()
            expected_cash_flow_fingerprint_str = str(
                expected_cash_flow_fingerprint or ""
            ).strip()
            source_effect_store_revision_str = str(
                source_effect_store_revision or ""
            ).strip()
            valuation_as_of_str = str(valuation_as_of or "").strip()
            if not source_run_id_str or not source_effect_store_revision_str:
                raise ValueError("historical evidence scope is incomplete")
            if not _DIGEST_RE.fullmatch(expected_holdings_digest_str):
                raise ValueError("historical evidence holdings digest is invalid")
            if not _DIGEST_RE.fullmatch(expected_cash_flow_fingerprint_str):
                raise ValueError("historical evidence cash-flow fingerprint is invalid")
            datetime.fromisoformat(valuation_as_of_str.replace("Z", "+00:00"))
            positive_finite_decimal(usdcny, "USDCNY")
            positive_finite_decimal(hkdcny, "HKDCNY")

        preparation_run_id = (
            f"nav-valuation-evidence-prepare:{account}:{target_date.isoformat()}"
        )

        with self._isolated_preview_context(write=write) as (
            active_storage,
            active_portfolio,
            active_op_store,
            active_receipt_store,
        ):
            if source_valuation_ref is not None:
                return self._prepare_from_source_valuation_ref(
                    storage=active_storage,
                    portfolio=active_portfolio,
                    operation_state_store=active_op_store,
                    receipt_store=active_receipt_store,
                    account=account,
                    target_date=target_date,
                    preparation_run_id=preparation_run_id,
                    source_valuation_ref=source_valuation_ref,
                    source_run_id=source_run_id,
                    expected_holdings_digest=expected_holdings_digest,
                    expected_cash_flow_fingerprint=expected_cash_flow_fingerprint,
                    source_effect_store_revision=source_effect_store_revision,
                    valuation_as_of=valuation_as_of,
                    usdcny=usdcny,
                    hkdcny=hkdcny,
                    lookback=lookback,
                    write=write,
                    expected_digest=expected_digest,
                )

            if self.holdings_preflight is not None:
                preflight = self.holdings_preflight
            else:
                from src.app.operation_state import OperationStateStore as _OpStore

                preflight_kwargs: dict[str, Any] = {"storage": active_storage}
                if isinstance(active_op_store, _OpStore):
                    from src.app.holdings_workflow_service import HoldingsWorkflowService

                    preflight_kwargs["workflow"] = HoldingsWorkflowService(
                        storage=active_storage,
                        store=active_op_store,
                    )
                preflight = HoldingsNavPreflightService(**preflight_kwargs)
            preflight_result = preflight.prepare_account(
                account=account,
                dry_run=True,
                confirm=False,
                trigger={
                    "mode": "historical_nav_valuation_evidence",
                    "account": account,
                    "nav_date": target_date.isoformat(),
                    "source_run_id": source_run_id_str,
                },
            )
            if not preflight_result.get("success"):
                raise ValueError(
                    preflight_result.get("error") or "holdings preflight failed"
                )
            validated = preflight_result["validated_snapshot"]
            preparation = "historical_recovery"
            source_receipt_key = None
            if validated.normalized_holdings_digest != expected_holdings_digest_str:
                validated, source_receipt_key = self._load_receipt_holdings(
                    account=account,
                    nav_date=target_date,
                    source_run_id=source_run_id_str,
                    expected_holdings_digest=expected_holdings_digest_str,
                    read_only=not write,
                    receipt_store_override=active_receipt_store,
                )
                preparation = "historical_receipt_recovery"

            dataset = self._build_cash_flow_dataset_scoped(
                active_portfolio,
                account=account,
                nav_date=target_date,
                run_id=preparation_run_id,
                read_only=not write,
            )
            dataset.assert_official_scope(
                account=account,
                nav_date=target_date,
                run_id=preparation_run_id,
                start_year=config.get_start_year(),
            )
            if dataset.financial_fingerprint != expected_cash_flow_fingerprint_str:
                raise ValueError("historical evidence cash-flow fingerprint mismatch")

            holdings = validated.to_valuation_holdings()
            price_snapshot = self._build_price_snapshot(
                holdings,
                nav_date=target_date,
                valuation_as_of=valuation_as_of_str,
                usdcny=usdcny,
                hkdcny=hkdcny,
                allow_prior_fund_nav_days=lookback,
            )
            normalized = active_portfolio.calculate_normalized_valuation(
                account=account,
                fetch_prices=False,
                holdings=holdings,
                price_snapshot=price_snapshot,
                price_warnings=[],
                holdings_provenance=validated.provenance(),
            )
            unpriced = sorted(
                {
                    f"{row.asset_name}({row.asset_id})"
                    if row.asset_name
                    else str(row.asset_id)
                    for row in (getattr(normalized, "rows", ()) or ())
                    if not row.is_priced
                }
            )
            if unpriced:
                raise ValueError(
                    f"historical valuation still has unpriced holdings: {', '.join(unpriced)}"
                )
            normalized.target_digest(as_of=target_date.isoformat())

            prepared = self.evidence_store.prepare(
                account=account,
                nav_date=target_date,
                source_run_id=source_run_id_str,
                snapshot_time=valuation_as_of_str,
                holdings_digest=expected_holdings_digest_str,
                cash_flow_financial_fingerprint=expected_cash_flow_fingerprint_str,
                source_effect_store_revision=source_effect_store_revision_str,
                normalized_valuation=normalized,
                preparation=preparation,
                source_receipt_key=source_receipt_key,
            )
            fund_fact_dates = {
                code: str(p.get("fact_date") or "")
                for code, p in sorted(price_snapshot.items())
                if isinstance(p, Mapping) and p.get("market_type") == "fund"
            }
            result = {
                "success": True,
                "status": "preview",
                "write": False,
                "account": account,
                "nav_date": target_date.isoformat(),
                "current_effect_store_revision": dataset.effect_store_revision,
                "holdings_source": (
                    "nav_receipt_outbox" if source_receipt_key else "current_preflight"
                ),
                "source_receipt_key": source_receipt_key,
                "allow_prior_fund_nav_days": lookback,
                "holding_count": len(normalized.rows),
                "total_value_cny": float(normalized.total_value),
                "nav": float(normalized.nav) if normalized.nav is not None else None,
                "fund_fact_dates": fund_fact_dates,
                **prepared,
            }
            if not write:
                return result
            if prepared["artifact_digest"] != expected_digest:
                raise ValueError("historical evidence expected digest mismatch")
            saved = self.evidence_store.save(prepared)
            return {**result, **saved, "status": "written", "write": True}

    def _prepare_from_source_valuation_ref(
        self,
        *,
        storage: Any,
        portfolio: Any,
        operation_state_store: Any,
        receipt_store: Any,
        account: str,
        target_date: date,
        preparation_run_id: str,
        source_valuation_ref: str,
        source_run_id: Optional[str],
        expected_holdings_digest: Optional[str],
        expected_cash_flow_fingerprint: Optional[str],
        source_effect_store_revision: Optional[str],
        valuation_as_of: Optional[str],
        usdcny: Any,
        hkdcny: Any,
        lookback: int,
        write: bool,
        expected_digest: Optional[str],
    ) -> dict[str, Any]:
        from src.domain.snapshot_contracts import finite_decimal
        from src.models import AssetType
        from src.pricing.payload import positive_finite_decimal

        loaded_source = self.evidence_store.load(
            source_valuation_ref,
            expected_account=account,
            expected_nav_date=target_date,
        )
        source_artifact = loaded_source["artifact"]
        source_normalized = loaded_source["normalized_valuation"]
        if source_artifact.get("preparation") != "daily_pending_prior_gap":
            raise ValueError(
                "source_valuation_ref must have preparation=daily_pending_prior_gap"
            )

        src_run_id = str(source_artifact["source_run_id"]).strip()
        req_run_id = str(source_run_id or "").strip()
        if req_run_id and req_run_id != src_run_id:
            raise ValueError("source_run_id does not match source_valuation_ref")
        resolved_source_run_id = src_run_id

        src_holdings_digest = str(source_artifact["holdings_digest"]).strip()
        req_holdings_digest = str(expected_holdings_digest or "").strip()
        if req_holdings_digest and req_holdings_digest != src_holdings_digest:
            raise ValueError(
                "expected_holdings_digest does not match source_valuation_ref"
            )
        resolved_holdings_digest = src_holdings_digest

        src_cf_fp = str(source_artifact["cash_flow_financial_fingerprint"]).strip()
        req_cf_fp = str(expected_cash_flow_fingerprint or "").strip()
        if req_cf_fp and req_cf_fp != src_cf_fp:
            raise ValueError(
                "expected_cash_flow_fingerprint does not match source_valuation_ref"
            )
        resolved_cf_fp = src_cf_fp

        src_eff_rev = str(source_artifact["source_effect_store_revision"]).strip()
        req_eff_rev = str(source_effect_store_revision or "").strip()
        if req_eff_rev and req_eff_rev != src_eff_rev:
            raise ValueError(
                "source_effect_store_revision does not match source_valuation_ref"
            )
        resolved_eff_rev = src_eff_rev

        src_snapshot_time = str(source_artifact["snapshot_time"]).strip()
        req_as_of = str(valuation_as_of or "").strip()
        if req_as_of and req_as_of != src_snapshot_time:
            raise ValueError(
                "valuation_as_of does not match source_valuation_ref"
            )
        resolved_as_of = src_snapshot_time
        datetime.fromisoformat(resolved_as_of.replace("Z", "+00:00"))

        # R1-5: Each required FX pair MUST exist in at least one archived FX source;
        # explicit --usdcny/--hkdcny may ONLY cross-check equality and NEVER backfill missing pairs.
        source_fx = self._extract_verified_source_fx_rates(
            source_artifact, source_normalized
        )
        resolved_fx: dict[str, Decimal] = {}
        for pair, raw_override in (("USDCNY", usdcny), ("HKDCNY", hkdcny)):
            src_dec = source_fx.get(pair)
            if src_dec is None:
                raise ValueError(
                    f"source_valuation_ref is missing archived {pair} rate across all FX sources"
                )
            override_str = (
                str(raw_override).strip() if raw_override is not None else ""
            )
            if override_str:
                override_dec = positive_finite_decimal(override_str, pair)
                if override_dec != src_dec:
                    raise ValueError(
                        f"{pair} does not match source_valuation_ref archived FX rates"
                    )
            resolved_fx[pair] = src_dec

        # R1-6: source_valuation_ref MUST carry a verifiable FX confirmation fingerprint
        source_tpe_check = source_artifact.get("target_period_evidence")
        top_fx_fp = source_artifact.get("cash_flow_fx_confirmation_fingerprint")
        tpe_fx_fp = (
            source_tpe_check.get("fx_confirmation_fingerprint")
            if isinstance(source_tpe_check, Mapping)
            else None
        )
        if top_fx_fp is None and tpe_fx_fp is None:
            raise ValueError(
                "source_valuation_ref is missing verifiable cash_flow_fx_confirmation_fingerprint"
            )
        norm_top_fx_fp = None
        if top_fx_fp is not None:
            norm_top_fx_fp = str(top_fx_fp).strip()
            if not _DIGEST_RE.fullmatch(norm_top_fx_fp):
                raise ValueError(
                    "source_valuation_ref cash_flow_fx_confirmation_fingerprint is invalid"
                )
        norm_tpe_fx_fp = None
        if tpe_fx_fp is not None:
            norm_tpe_fx_fp = str(tpe_fx_fp).strip()
            if not _DIGEST_RE.fullmatch(norm_tpe_fx_fp):
                raise ValueError(
                    "source_valuation_ref target_period_evidence.fx_confirmation_fingerprint is invalid"
                )
        if (
            norm_top_fx_fp is not None
            and norm_tpe_fx_fp is not None
            and norm_top_fx_fp != norm_tpe_fx_fp
        ):
            raise ValueError(
                "source_valuation_ref top-level and target_period_evidence fx_confirmation_fingerprint mismatch"
            )
        expected_source_fx_fp = norm_top_fx_fp or norm_tpe_fx_fp

        dataset = self._build_cash_flow_dataset_scoped(
            portfolio,
            account=account,
            nav_date=target_date,
            run_id=preparation_run_id,
            read_only=not write,
        )
        dataset.assert_official_scope(
            account=account,
            nav_date=target_date,
            run_id=preparation_run_id,
            start_year=config.get_start_year(),
        )
        fresh_ok, fresh_code, fresh_err = verify_replay_cash_flow_evidence_freshness(
            source_artifact,
            dataset,
        )
        if not fresh_ok:
            raise ValueError(
                fresh_err
                or fresh_code
                or "historical evidence cash-flow fingerprint mismatch"
            )
        actual_dataset_fx_fp = getattr(dataset, "fx_confirmation_fingerprint", None)
        if actual_dataset_fx_fp != expected_source_fx_fp:
            raise ValueError(
                "NAV valuation replay cash-flow FX confirmation fingerprint mismatch"
            )

        holdings = self._reconstruct_holdings_from_normalized(source_normalized)
        source_payload = source_normalized.canonical_payload()
        source_holdings_provenance = dict(
            source_payload.get("holdings_provenance") or {}
        )
        if (
            str(source_holdings_provenance.get("normalized_holdings_digest") or "")
            != resolved_holdings_digest
        ):
            raise ValueError("source_valuation_ref holdings provenance mismatch")

        # R1-7: Enforce 4-layer trusted holdings binding
        self._verify_source_valuation_holdings_binding(
            storage=storage,
            operation_state_store=operation_state_store,
            receipt_store=receipt_store,
            account=account,
            target_date=target_date,
            source_valuation_ref=source_valuation_ref,
            source_artifact=source_artifact,
            source_normalized=source_normalized,
            source_holdings_provenance=source_holdings_provenance,
            reconstructed_holdings=holdings,
            resolved_source_run_id=resolved_source_run_id,
            resolved_holdings_digest=resolved_holdings_digest,
        )

        # R1-8: Strictly validate present option price_evidence entries (no silent filtering!)
        source_price_evidence = source_payload.get("price_evidence") or {}
        source_rows_by_asset: dict[str, list[Any]] = {}
        for srow in source_normalized.rows:
            source_rows_by_asset.setdefault(str(srow.asset_id).strip(), []).append(srow)
        existing_option_prices: dict[str, dict[str, Any]] = {}
        for holding in holdings:
            if holding.asset_type != AssetType.OPTION:
                continue
            code = str(holding.asset_id or "").strip()
            if not isinstance(source_price_evidence, Mapping) or code not in source_price_evidence:
                continue
            ev = source_price_evidence[code]
            if not isinstance(ev, Mapping):
                raise ValueError(f"invalid option price_evidence payload: {code}")
            ev_code = str(ev.get("code") or "").strip()
            if ev_code and ev_code != code:
                raise ValueError(
                    f"option price_evidence code mismatch for {code}: {ev_code}"
                )
            if str(ev.get("source") or "").strip() != "futu_opend_option_close":
                raise ValueError(
                    f"option price_evidence source must be futu_opend_option_close: {code}"
                )
            if str(ev.get("fact_date") or "").strip() != target_date.isoformat():
                raise ValueError(
                    f"option price_evidence fact_date mismatch for {code}"
                )
            expected_ccy = str(holding.currency or "").strip().upper()
            if str(ev.get("currency") or "").strip().upper() != expected_ccy:
                raise ValueError(
                    f"option price_evidence currency mismatch for {code}"
                )
            opt_price = finite_decimal(ev.get("price"), field=f"{code} option close")
            if opt_price < 0:
                raise ValueError(f"negative option close: {code}")
            for srow in source_rows_by_asset.get(code, ()):
                if srow.is_priced and srow.price != opt_price:
                    raise ValueError(
                        f"option price_evidence conflicts with source valuation row price "
                        f"for {code}: {opt_price} != {srow.price}"
                    )
            existing_option_prices[code] = dict(ev)

        price_snapshot = self._build_price_snapshot(
            holdings,
            nav_date=target_date,
            valuation_as_of=resolved_as_of,
            usdcny=resolved_fx["USDCNY"],
            hkdcny=resolved_fx["HKDCNY"],
            allow_prior_fund_nav_days=lookback,
            existing_option_prices=existing_option_prices,
        )
        normalized = portfolio.calculate_normalized_valuation(
            account=account,
            fetch_prices=False,
            holdings=holdings,
            price_snapshot=price_snapshot,
            price_warnings=[],
            holdings_provenance=source_holdings_provenance,
        )
        unpriced = sorted(
            {
                f"{row.asset_name}({row.asset_id})"
                if row.asset_name
                else str(row.asset_id)
                for row in (getattr(normalized, "rows", ()) or ())
                if not row.is_priced
            }
        )
        if unpriced:
            raise ValueError(
                f"historical valuation still has unpriced holdings: {', '.join(unpriced)}"
            )
        normalized.target_digest(as_of=target_date.isoformat())

        source_tpe = source_artifact.get("target_period_evidence")
        target_period_ev = (
            dict(source_tpe) if isinstance(source_tpe, Mapping) else {}
        )
        target_period_ev.update(
            {
                "repaired_from_valuation_ref": source_valuation_ref,
                "repaired_from_artifact_digest": loaded_source["artifact_digest"],
                "allow_prior_fund_nav_days": lookback,
                "fx_confirmation_fingerprint": getattr(
                    dataset, "fx_confirmation_fingerprint", None
                ),
                "fx_rates": {
                    "USDCNY": str(resolved_fx["USDCNY"]),
                    "HKDCNY": str(resolved_fx["HKDCNY"]),
                },
                "price_sources": {
                    code: {
                        "source": str(p.get("source") or ""),
                        "provider": str(p.get("provider") or ""),
                        "fact_date": str(p.get("fact_date") or ""),
                    }
                    for code, p in sorted(price_snapshot.items())
                    if isinstance(p, Mapping)
                },
            }
        )
        prepared = self.evidence_store.prepare(
            account=account,
            nav_date=target_date,
            source_run_id=resolved_source_run_id,
            snapshot_time=resolved_as_of,
            holdings_digest=resolved_holdings_digest,
            cash_flow_financial_fingerprint=resolved_cf_fp,
            cash_flow_fx_confirmation_fingerprint=getattr(
                dataset, "fx_confirmation_fingerprint", None
            ),
            source_effect_store_revision=resolved_eff_rev,
            normalized_valuation=normalized,
            preparation="historical_gap_recovery",
            target_period_evidence=target_period_ev,
        )
        fund_fact_dates = {
            code: str(p.get("fact_date") or "")
            for code, p in sorted(price_snapshot.items())
            if isinstance(p, Mapping) and p.get("market_type") == "fund"
        }
        result = {
            "success": True,
            "status": "preview",
            "write": False,
            "account": account,
            "nav_date": target_date.isoformat(),
            "current_effect_store_revision": dataset.effect_store_revision,
            "holdings_source": "source_valuation_ref",
            "source_valuation_ref": source_valuation_ref,
            "source_receipt_key": None,
            "allow_prior_fund_nav_days": lookback,
            "holding_count": len(normalized.rows),
            "total_value_cny": float(normalized.total_value),
            "nav": float(normalized.nav) if normalized.nav is not None else None,
            "fund_fact_dates": fund_fact_dates,
            **prepared,
        }
        if not write:
            return result
        if prepared["artifact_digest"] != expected_digest:
            raise ValueError("historical evidence expected digest mismatch")
        saved = self.evidence_store.save(prepared)
        return {**result, **saved, "status": "written", "write": True}
