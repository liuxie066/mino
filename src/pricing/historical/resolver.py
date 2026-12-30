"""Historical quote resolver enforcing Rule 1 priority, on-demand FX, and multi-source adjudication.

Priority order for equities/exchange ETFs:
1. Reuse existing verified evidence for ``(symbol, trade_date)``.
2. Tencent ``fqkline`` historical adapter FIRST (offline synthetic or explicitly
   authorized only; unlicensed default skips live calls without altering priority).
3. Reuse existing OpenD historical kline/option provider when available.
4. Eastmoney historical fund NAV for open-end funds + on-demand historical FX
   for actual non-CNY currencies only (never realtime/24h cache fallback).
5. Independent Agent web-evidence supplement when target markets are closed and
   either quote is missing or only 1 non-official candidate exists — merged with
   primary candidates through ``evaluate_quote_consensus``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Mapping, Optional, Sequence

from src.asset_utils import normalize_code
from src.domain.nav.quote_evidence import (
    RawSourceEvidence,
    TrustedAdapterBinding,
    evaluate_quote_consensus,
    normalize_quote_symbol,
)
from src.models import AssetType, FUTU_PENDING_ASSET_ID
from src.pricing.classifier import is_etf
from src.pricing.fixed import (
    get_cash_price_with_rates,
    get_crypto_value_price_with_rates,
    get_mmf_price_with_rates,
    get_pending_asset_price,
)
from src.pricing.payload import normalize_price_payload

from .eastmoney_fund import EastmoneyHistoricalFundProvider
from .opend_provider import OpenDHistoricalQuoteProvider
from .tencent_fqkline import TencentFqKlineHistoricalProvider


def _exchange_target_for_holding(holding: Any) -> tuple[str, str, str]:
    """Return ``(market, opend_symbol, expected_currency)`` for an exchange equity/ETF."""
    code = normalize_code(str(holding.asset_id or ""))
    asset_type = holding.asset_type
    if asset_type == AssetType.HK_STOCK and code.isdigit() and len(code) == 5:
        return "HK", f"HK.{code}", str(holding.currency or "HKD").upper()
    if asset_type == AssetType.US_STOCK and code:
        return "US", f"US.{code}", str(holding.currency or "USD").upper()
    if asset_type in {AssetType.A_STOCK, AssetType.EXCHANGE_FUND} or is_etf(code):
        if not (code.isdigit() and len(code) == 6):
            raise ValueError(f"invalid mainland exchange code: {holding.asset_id}")
        prefix = "SH" if code.startswith(("5", "6")) else "SZ"
        return "CN", f"{prefix}.{code}", str(holding.currency or "CNY").upper()
    raise ValueError(f"unsupported historical exchange asset: {holding.asset_id}")


@dataclass(frozen=True)
class HistoricalQuoteResolution:
    success: bool
    prices: dict[str, dict[str, Any]] = field(default_factory=dict)
    fx_rates: dict[str, Decimal] = field(default_factory=dict)
    fx_evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    missing_quotes: list[dict[str, Any]] = field(default_factory=list)
    missing_fx: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    provider_trace: list[dict[str, Any]] = field(default_factory=list)
    agent_supplement_status: Optional[str] = None
    agent_supplement_guidance: Optional[str] = None


class HistoricalQuoteResolver:
    """Resolve historical prices & on-demand FX fail-closed with full provenance."""

    def __init__(
        self,
        *,
        tencent_provider: Optional[TencentFqKlineHistoricalProvider] = None,
        opend_provider: Optional[OpenDHistoricalQuoteProvider] = None,
        fund_provider: Optional[EastmoneyHistoricalFundProvider] = None,
        fx_service: Any = None,
        agent_supplement_service: Any = None,
        option_close_fetcher: Any = None,
    ) -> None:
        self.tencent_provider = tencent_provider or TencentFqKlineHistoricalProvider(
            live_network_authorized=False,
        )
        self.opend_provider = opend_provider
        self.fund_provider = fund_provider or EastmoneyHistoricalFundProvider()
        self.fx_service = fx_service
        self.agent_supplement_service = agent_supplement_service
        self.option_close_fetcher = option_close_fetcher

    def _resolve_required_fx(
        self,
        currencies: set[str],
        *,
        nav_date: date,
        explicit_fx_rates: Optional[Mapping[str, Any]] = None,
    ) -> tuple[dict[str, Decimal], dict[str, dict[str, Any]], list[dict[str, Any]]]:
        fx_rates: dict[str, Decimal] = {}
        fx_evidence: dict[str, dict[str, Any]] = {}
        missing_fx: list[dict[str, Any]] = []

        needed = sorted(c for c in currencies if c and c != "CNY")
        for ccy in needed:
            pair = f"{ccy}CNY"
            if explicit_fx_rates and explicit_fx_rates.get(pair) is not None:
                rate = Decimal(str(explicit_fx_rates[pair]))
                if rate.is_finite() and rate > 0:
                    fx_rates[pair] = rate
                    fx_evidence[pair] = {
                        "currency": ccy,
                        "rate": str(rate),
                        "fx_source": "explicit_verified_evidence",
                        "fx_quote_date": nav_date.isoformat(),
                    }
                    continue
            if self.fx_service is None:
                missing_fx.append({
                    "currency": ccy,
                    "pair": pair,
                    "date": nav_date.isoformat(),
                    "reason": "fx_service_unavailable",
                })
                continue
            try:
                ev = self.fx_service.fetch_historical_rate_with_evidence(ccy, nav_date)
                rate = Decimal(str(ev["rate"]))
                if not rate.is_finite() or rate <= 0:
                    raise ValueError("non-positive historical fx rate")
                fx_rates[pair] = rate
                fx_evidence[pair] = dict(ev)
            except Exception as exc:
                missing_fx.append({
                    "currency": ccy,
                    "pair": pair,
                    "date": nav_date.isoformat(),
                    "reason": getattr(exc, "reason", None) or type(exc).__name__,
                })
        return fx_rates, fx_evidence, missing_fx

    def resolve(
        self,
        holdings: Sequence[Any],
        *,
        nav_date: date,
        valuation_as_of: Optional[str] = None,
        existing_verified_prices: Optional[Mapping[str, Mapping[str, Any]]] = None,
        explicit_fx_rates: Optional[Mapping[str, Any]] = None,
        allow_agent_supplement: bool = True,
        calendar: Any = None,
        now_utc: Optional[datetime] = None,
    ) -> HistoricalQuoteResolution:
        as_of = valuation_as_of or datetime.now(timezone.utc).isoformat()
        active_holdings = [h for h in holdings if Decimal(str(h.quantity)) != 0]

        # 1. Determine actual non-CNY currencies needed by held assets (pure CNY needs NO USD/HKD FX!).
        needed_currencies = {
            str(h.currency or "CNY").strip().upper()
            for h in active_holdings
        }
        fx_rates, fx_evidence, missing_fx = self._resolve_required_fx(
            needed_currencies,
            nav_date=nav_date,
            explicit_fx_rates=explicit_fx_rates,
        )
        rates_float = {k: float(v) for k, v in fx_rates.items()}

        prices: dict[str, dict[str, Any]] = {}
        missing_quotes: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        provider_trace: list[dict[str, Any]] = []

        exchange_items: list[tuple[Any, str, str, str]] = []  # (holding, market, opend_sym, currency)
        fund_holdings: list[Any] = []
        option_holdings: list[Any] = []
        fund_types = {AssetType.FUND, AssetType.OTC_FUND, AssetType.CN_FUND}

        # Detect cross-instrument code collisions within the same account (e.g. A_STOCK 000001 + OTC_FUND 000001).
        # When distinct instrument categories share a code, store prices under unambiguous typed keys
        # (`exchange_security:<code>`, `otc_fund:<code>`, `option:<code>`) so neither overwrites the other.
        buckets_by_key: dict[str, set[str]] = {}
        for holding in active_holdings:
            code = str(holding.asset_id or "").strip()
            if not code:
                continue
            if code == FUTU_PENDING_ASSET_ID or holding.asset_type in {
                AssetType.CASH,
                AssetType.MMF,
                AssetType.CRYPTO,
            }:
                bucket = "fixed"
            elif holding.asset_type == AssetType.OPTION:
                bucket = "option"
            elif holding.asset_type in {
                AssetType.A_STOCK,
                AssetType.HK_STOCK,
                AssetType.US_STOCK,
                AssetType.EXCHANGE_FUND,
            } or is_etf(normalize_code(code)):
                bucket = "exchange_security"
            elif holding.asset_type in fund_types:
                bucket = "otc_fund"
            else:
                bucket = "other"
            for k in (code, code.upper(), normalize_code(code.upper())):
                buckets_by_key.setdefault(k, set()).add(bucket)

        colliding_keys = {k for k, bs in buckets_by_key.items() if len(bs) > 1}

        def _price_key(code: str, instrument_type: str) -> str:
            if (
                code in colliding_keys
                or code.upper() in colliding_keys
                or normalize_code(code.upper()) in colliding_keys
            ):
                return f"{instrument_type}:{code}"
            return code

        # 2. Classify holdings and resolve fixed/cash/MMF/pending + reuse existing verified prices.
        for holding in active_holdings:
            code = str(holding.asset_id or "").strip()
            ccy = str(holding.currency or "CNY").strip().upper()
            if holding.asset_type == AssetType.OPTION:
                inst_kind = "option"
            elif holding.asset_type in {
                AssetType.A_STOCK,
                AssetType.HK_STOCK,
                AssetType.US_STOCK,
                AssetType.EXCHANGE_FUND,
            } or is_etf(normalize_code(code)):
                inst_kind = "exchange_security"
            elif holding.asset_type in fund_types:
                inst_kind = "otc_fund"
            else:
                inst_kind = "fixed"

            typed_ev_key = f"{inst_kind}:{code}"
            reused_existing: Optional[dict[str, Any]] = None
            if existing_verified_prices:
                if typed_ev_key in existing_verified_prices:
                    reused_existing = dict(existing_verified_prices[typed_ev_key])
                elif code in existing_verified_prices and _price_key(code, inst_kind) == code:
                    cand_ex = dict(existing_verified_prices[code])
                    cand_inst = str(cand_ex.get("instrument_type") or "").strip().lower()
                    if not cand_inst or cand_inst == inst_kind:
                        reused_existing = cand_ex
            if reused_existing is not None:
                if (
                    str(reused_existing.get("fact_date") or "")[:10] == nav_date.isoformat()
                    and str(reused_existing.get("currency") or "").upper() == ccy
                ):
                    if inst_kind in {"exchange_security", "otc_fund", "option"}:
                        reused_existing.setdefault("instrument_type", inst_kind)
                    prices[_price_key(code, inst_kind)] = normalize_price_payload(reused_existing)
                    provider_trace.append({"code": code, "stage": "existing_verified_evidence", "status": "reused"})
                    continue

            if code == FUTU_PENDING_ASSET_ID:
                payload = get_pending_asset_price(code)
            elif holding.asset_type == AssetType.CASH:
                if ccy != "CNY" and f"{ccy}CNY" not in rates_float:
                    continue
                payload = get_cash_price_with_rates(code, rates_float)
            elif holding.asset_type == AssetType.MMF:
                if ccy != "CNY" and f"{ccy}CNY" not in rates_float:
                    continue
                payload = get_mmf_price_with_rates(code, rates_float)
            elif holding.asset_type == AssetType.CRYPTO:
                if ccy != "CNY" and f"{ccy}CNY" not in rates_float:
                    continue
                payload = get_crypto_value_price_with_rates(code, rates_float)
            elif holding.asset_type == AssetType.OPTION:
                option_holdings.append(holding)
                continue
            elif holding.asset_type in {
                AssetType.A_STOCK,
                AssetType.HK_STOCK,
                AssetType.US_STOCK,
                AssetType.EXCHANGE_FUND,
            } or is_etf(normalize_code(code)):
                market, opend_sym, expected_ccy = _exchange_target_for_holding(holding)
                exchange_items.append((holding, market, opend_sym, expected_ccy))
                continue
            elif holding.asset_type in fund_types:
                if ccy != "CNY":
                    missing_quotes.append({
                        "code": code,
                        "market": "CN",
                        "trade_date": nav_date.isoformat(),
                        "reason": "fund_currency_mismatch",
                    })
                    continue
                fund_holdings.append(holding)
                continue
            else:
                missing_quotes.append({
                    "code": code,
                    "market": "UNKNOWN",
                    "trade_date": nav_date.isoformat(),
                    "reason": "unsupported_historical_asset_type",
                })
                continue

            payload.update({
                "provider": "fixed",
                "fact_date": nav_date.isoformat(),
                "retrieved_at": as_of,
                "fetched_at": as_of,
            })
            prices[code] = normalize_price_payload(payload)

        # 3. Resolve exchange equities/ETFs: Tencent fqkline FIRST -> OpenD reuse -> Agent supplement.
        candidates_by_code: dict[str, list[TrustedAdapterBinding | RawSourceEvidence]] = {}
        exchange_meta: dict[str, tuple[str, str, str]] = {}  # code -> (market, opend_sym, currency)
        need_opend: list[tuple[str, str, str]] = []  # (code, opend_sym, currency)

        for holding, market, opend_sym, ccy in exchange_items:
            code = str(holding.asset_id or "").strip()
            exchange_meta[code] = (market, opend_sym, ccy)
            candidates_by_code[code] = []

            # Step 3a: Tencent fqkline FIRST
            fq_res = self.tencent_provider.fetch_unadjusted_close(
                symbol=code,
                market=market,
                trade_date=nav_date,
                expected_currency=ccy,
            )
            provider_trace.append({
                "code": code,
                "stage": "tencent_fqkline",
                "status": fq_res.status,
                "reason": fq_res.reason,
            })
            if fq_res.status == "ok" and fq_res.binding is not None:
                candidates_by_code[code].append(fq_res.binding)
            else:
                need_opend.append((code, opend_sym, ccy))

        # Step 3b: OpenD reuse for symbols not yet satisfied (or to corroborate single non-official fqkline)
        # Note: if fqkline succeeded AND opend is available, we only query opend for missing symbols first;
        # if a symbol still lacks consensus (e.g. single non-official fqkline needs 2nd independent source),
        # OpenD is also reusable as a 2nd independent source before Agent supplement!
        if self.opend_provider is not None and self.opend_provider.enabled and exchange_items:
            opend_targets = [
                (code, opend_sym, ccy)
                for code, (market, opend_sym, ccy) in exchange_meta.items()
                if len(candidates_by_code[code]) < 2
            ]
            if opend_targets:
                expected_ccy_map = {sym: ccy for _, sym, ccy in opend_targets}
                try:
                    opend_bindings = self.opend_provider.fetch_unadjusted_closes(
                        [sym for _, sym, _ in opend_targets],
                        trade_date=nav_date,
                        expected_currencies=expected_ccy_map,
                    )
                except Exception as exc:
                    opend_bindings = {}
                    provider_trace.append({
                        "stage": "futu_opend",
                        "status": "error",
                        "reason": type(exc).__name__,
                    })
                for code, opend_sym, _ in opend_targets:
                    binding = opend_bindings.get(opend_sym)
                    if binding is not None:
                        candidates_by_code[code].append(binding)
                        provider_trace.append({
                            "code": code,
                            "stage": "futu_opend",
                            "status": "ok",
                        })
                    else:
                        provider_trace.append({
                            "code": code,
                            "stage": "futu_opend",
                            "status": "missing_quote_data",
                        })

        # Step 3c: Check which symbols still need Agent supplement (missing OR single non-official source)
        # Note: trusted single-source OpenD is accepted as primary broker/historical provider when
        # OpenD is explicitly configured for the deployment (matching existing Mino baseline),
        # whereas external/third-party web sources strictly require verified official single source
        # OR >= 2 independent verified sources.
        supplement_requests: list[dict[str, str]] = []
        supplement_key_to_code: dict[tuple[str, str, str], str] = {}
        pre_adjudicated: dict[str, dict[str, Any]] = {}

        for code, (market, opend_sym, ccy) in exchange_meta.items():
            cands = candidates_by_code[code]
            consensus = evaluate_quote_consensus(
                cands,
                target_symbol=opend_sym,
                target_market=market,
                target_date=nav_date,
                expected_currency=ccy,
                instrument_type="exchange_security",
            )
            if consensus.status == "quote_source_conflict":
                conflicts.append({
                    "code": code,
                    "market": market,
                    "trade_date": nav_date.isoformat(),
                    **consensus.to_dict(),
                })
                continue
            if consensus.status == "accepted":
                pre_adjudicated[code] = {
                    "price": consensus.accepted_price,
                    "currency": ccy,
                    "provider": consensus.accepted_votes[0].source_name,
                    "sources": [v.to_provenance() for v in consensus.accepted_votes],
                    "consensus_reason": consensus.reason,
                }
                continue
            # Finding 05: Non-official sources (including OpenD and fqkline) NEVER bypass
            # 2-source consensus on their own; always route to independent supplement when allowed
            # and adjudicate via evaluate_quote_consensus.
            norm_sym = normalize_quote_symbol(code, market)
            req_item = {
                "symbol": norm_sym,
                "market": market,
                "trade_date": nav_date.isoformat(),
            }
            supplement_requests.append(req_item)
            supplement_key_to_code[(norm_sym, market, nav_date.isoformat())] = code

        # Step 3d: Trigger independent Agent supplement if allowed & needed
        agent_status: Optional[str] = None
        agent_guidance: Optional[str] = None
        if supplement_requests and allow_agent_supplement and self.agent_supplement_service is not None:
            sup_res = self.agent_supplement_service.supplement(supplement_requests)
            agent_status = sup_res.status
            agent_guidance = sup_res.guidance or None
            provider_trace.append({
                "stage": "agent_supplement",
                "status": sup_res.status,
                "reason": sup_res.reason,
                "item_count": len(supplement_requests),
            })
            if sup_res.status == "ok":
                for key, raw_cands in sup_res.candidates_by_key.items():
                    mapped_code = supplement_key_to_code.get(key)
                    if mapped_code is None:
                        # Try normalized symbol lookup
                        sym, mkt, day_str = key
                        norm_k = (normalize_quote_symbol(sym, mkt), mkt, day_str)
                        mapped_code = supplement_key_to_code.get(norm_k)
                    if mapped_code is not None:
                        candidates_by_code[mapped_code].extend(raw_cands)

        # Step 3e: Final consensus adjudication for all remaining exchange items
        for code, (market, opend_sym, ccy) in exchange_meta.items():
            if code in pre_adjudicated or any(c["code"] == code for c in conflicts):
                continue
            cands = candidates_by_code[code]
            consensus = evaluate_quote_consensus(
                cands,
                target_symbol=opend_sym,
                target_market=market,
                target_date=nav_date,
                expected_currency=ccy,
                instrument_type="exchange_security",
            )
            if consensus.status == "accepted" and consensus.accepted_price is not None:
                pre_adjudicated[code] = {
                    "price": consensus.accepted_price,
                    "currency": ccy,
                    "provider": consensus.accepted_votes[0].source_name,
                    "sources": [v.to_provenance() for v in consensus.accepted_votes],
                    "consensus_reason": consensus.reason,
                }
            elif consensus.status == "quote_source_conflict":
                conflicts.append({
                    "code": code,
                    "market": market,
                    "trade_date": nav_date.isoformat(),
                    **consensus.to_dict(),
                })
            else:
                reason = consensus.reason or "missing_historical_price"
                if agent_status in {"agent_supplement_unconfigured", "runner_failed", "invalid_response"}:
                    reason = agent_status
                missing_quotes.append({
                    "code": code,
                    "market": market,
                    "trade_date": nav_date.isoformat(),
                    "currency": ccy,
                    "reason": reason,
                    "consensus": consensus.to_dict(),
                    **({"guidance": agent_guidance} if agent_guidance else {}),
                })

        # Project adjudicated exchange quotes into normalized price payloads
        for code, info in pre_adjudicated.items():
            ccy = info["currency"]
            if ccy != "CNY" and f"{ccy}CNY" not in fx_rates:
                continue
            rate = Decimal("1") if ccy == "CNY" else fx_rates[f"{ccy}CNY"]
            price_dec = Decimal(str(info["price"]))
            prices[_price_key(code, "exchange_security")] = normalize_price_payload({
                "code": code,
                "price": price_dec,
                "currency": ccy,
                "exchange_rate": rate,
                "cny_price": price_dec * rate,
                "market_type": "historical_exchange",
                "instrument_type": "exchange_security",
                "source": f"historical_{info['provider']}",
                "provider": info["provider"],
                "fact_date": nav_date.isoformat(),
                "retrieved_at": as_of,
                "fetched_at": as_of,
                "sources": info["sources"],
                "consensus_reason": info["consensus_reason"],
            })

        # 4. Resolve open-end funds strictly via exact-date multi-source / official consensus
        #    (never accept prior-day D-1 NAV or single non-official Eastmoney without a 2nd independent/official source).
        if fund_holdings:
            fund_candidates: dict[str, list[TrustedAdapterBinding | RawSourceEvidence]] = {}
            fund_sup_items: list[dict[str, str]] = []
            fund_sup_key_to_code: dict[tuple[str, str, str], str] = {}
            for holding in fund_holdings:
                code = str(holding.asset_id or "").strip()
                norm_sym = normalize_quote_symbol(code, "CN")
                cands: list[TrustedAdapterBinding | RawSourceEvidence] = []
                binding, fact_date, err = self.fund_provider.fetch_fund_nav(code=code, nav_date=nav_date)
                if binding is not None and fact_date == nav_date:
                    cands.append(binding)
                elif err:
                    provider_trace.append({
                        "stage": "eastmoney_fund",
                        "code": code,
                        "status": "unavailable",
                        "reason": err,
                    })
                fund_candidates[code] = cands
                fund_sup_items.append({"symbol": norm_sym, "market": "CN", "trade_date": nav_date.isoformat()})
                fund_sup_key_to_code[(norm_sym, "CN", nav_date.isoformat())] = code

            if fund_sup_items and allow_agent_supplement and self.agent_supplement_service is not None:
                fund_sup = self.agent_supplement_service.supplement(fund_sup_items)
                if agent_status is None:
                    agent_status = fund_sup.status
                if agent_guidance is None and fund_sup.guidance:
                    agent_guidance = fund_sup.guidance
                if fund_sup.status == "ok":
                    for key, raw_cands in fund_sup.candidates_by_key.items():
                        mapped = fund_sup_key_to_code.get(key)
                        if mapped is None:
                            sym, mkt, day_str = key
                            mapped = fund_sup_key_to_code.get((normalize_quote_symbol(sym, mkt), mkt, day_str))
                        if mapped is not None:
                            fund_candidates[mapped].extend(raw_cands)

            for holding in fund_holdings:
                code = str(holding.asset_id or "").strip()
                consensus = evaluate_quote_consensus(
                    fund_candidates[code],
                    target_symbol=code,
                    target_market="CN",
                    target_date=nav_date,
                    expected_currency="CNY",
                    tick_dp=4,
                    instrument_type="otc_fund",
                )
                if consensus.status == "accepted" and consensus.accepted_price is not None:
                    prices[_price_key(code, "otc_fund")] = {
                        "code": code,
                        "price": str(consensus.accepted_price),
                        "currency": "CNY",
                        "exchange_rate": 1.0,
                        "cny_price": str(consensus.accepted_price),
                        "market_type": "fund",
                        "instrument_type": "otc_fund",
                        "source": "historical_verified_fund_nav",
                        "provider": consensus.accepted_votes[0].source_name,
                        "fact_date": nav_date.isoformat(),
                        "retrieved_at": as_of,
                        "fetched_at": as_of,
                        "sources": [v.to_provenance() for v in consensus.accepted_votes],
                        "consensus_reason": consensus.reason,
                    }
                elif consensus.status == "quote_source_conflict":
                    conflicts.append({
                        "code": code,
                        "market": "CN",
                        "trade_date": nav_date.isoformat(),
                        **consensus.to_dict(),
                    })
                else:
                    missing_quotes.append({
                        "code": code,
                        "market": "CN",
                        "trade_date": nav_date.isoformat(),
                        "currency": "CNY",
                        "reason": consensus.reason or "insufficient_independent_sources",
                        "consensus": consensus.to_dict(),
                        **({"guidance": agent_guidance} if agent_guidance else {}),
                    })

        # 5. Resolve options strictly via consensus (never invoke live OpenD when disabled/uninjected,
        #    and never accept a single non-official OpenD option close without a 2nd independent/official source).
        if option_holdings:
            option_ccys = {str(h.currency or "").upper() for h in option_holdings}
            if all(c == "CNY" or f"{c}CNY" in rates_float for c in option_ccys):
                opend_options_allowed = (
                    self.option_close_fetcher is not None
                    or (self.opend_provider is not None and self.opend_provider.enabled)
                )
                opt_candidates: dict[str, list[TrustedAdapterBinding | RawSourceEvidence]] = {
                    str(h.asset_id): [] for h in option_holdings
                }
                if opend_options_allowed:
                    from src.app.nav_valuation_evidence_service import fetch_option_closes
                    import hashlib
                    import json

                    try:
                        opt_quotes = fetch_option_closes(
                            option_holdings,
                            nav_date,
                            rates_float,
                            calendar=calendar,
                            now_utc=now_utc,
                            close_fetcher=self.option_close_fetcher,
                        )
                        for h in option_holdings:
                            code = str(h.asset_id)
                            q = opt_quotes.get(code)
                            if not isinstance(q, Mapping):
                                continue
                            mkt = code.partition(".")[0].upper()
                            ccy = str(h.currency or "").upper()
                            raw_fact_date = str(q.get("fact_date") or "").strip()[:10]
                            try:
                                opt_fact_date = date.fromisoformat(raw_fact_date)
                            except ValueError:
                                provider_trace.append({
                                    "stage": "futu_opend_option",
                                    "code": code,
                                    "status": "invalid_fact_date",
                                    "fact_date": raw_fact_date,
                                })
                                continue
                            try:
                                price_dec = Decimal(str(q.get("price")).strip())
                            except Exception:
                                continue
                            if not price_dec.is_finite() or price_dec <= 0:
                                continue
                            digest_blob = json.dumps(
                                {"adapter": "futu_opend_option", "code": code, "quote": dict(q)},
                                ensure_ascii=False,
                                sort_keys=True,
                                separators=(",", ":"),
                                default=str,
                            )
                            opt_candidates[code].append(
                                TrustedAdapterBinding(
                                    adapter_id="futu_opend",
                                    symbol=normalize_quote_symbol(code, mkt),
                                    market=mkt,
                                    trade_date=opt_fact_date,
                                    close_price=price_dec,
                                    currency=ccy,
                                    adjustment_basis="unadjusted",
                                    origin_vendor="futu_opend",
                                    raw_row_digest=hashlib.sha256(digest_blob.encode("utf-8")).hexdigest(),
                                    retrieved_at=as_of,
                                    is_official_primary=False,
                                    evidence_ref=f"futu_opend_option:{code}:{opt_fact_date.isoformat()}",
                                    instrument_type="option",
                                )
                            )
                    except Exception as exc:
                        provider_trace.append({
                            "stage": "futu_opend_option",
                            "status": "error",
                            "reason": str(exc),
                        })
                else:
                    provider_trace.append({
                        "stage": "futu_opend_option",
                        "status": "disabled_no_opend_provider",
                    })

                opt_sup_items = []
                opt_sup_key_to_code: dict[tuple[str, str, str], str] = {}
                for h in option_holdings:
                    code = str(h.asset_id)
                    mkt = code.partition(".")[0].upper()
                    norm_sym = normalize_quote_symbol(code, mkt)
                    opt_sup_items.append({"symbol": norm_sym, "market": mkt, "trade_date": nav_date.isoformat()})
                    opt_sup_key_to_code[(norm_sym, mkt, nav_date.isoformat())] = code
                if opt_sup_items and allow_agent_supplement and self.agent_supplement_service is not None:
                    opt_sup = self.agent_supplement_service.supplement(opt_sup_items)
                    if agent_status is None:
                        agent_status = opt_sup.status
                    if agent_guidance is None and opt_sup.guidance:
                        agent_guidance = opt_sup.guidance
                    if opt_sup.status == "ok":
                        for key, raw_cands in opt_sup.candidates_by_key.items():
                            mapped = opt_sup_key_to_code.get(key)
                            if mapped is None:
                                sym, mkt, day_str = key
                                mapped = opt_sup_key_to_code.get((normalize_quote_symbol(sym, mkt), mkt, day_str))
                            if mapped is not None:
                                opt_candidates[mapped].extend(raw_cands)

                for h in option_holdings:
                    code = str(h.asset_id)
                    mkt = code.partition(".")[0].upper()
                    ccy = str(h.currency or "").upper()
                    consensus = evaluate_quote_consensus(
                        opt_candidates[code],
                        target_symbol=code,
                        target_market=mkt,
                        target_date=nav_date,
                        expected_currency=ccy,
                        instrument_type="option",
                    )
                    if consensus.status == "accepted" and consensus.accepted_price is not None:
                        rate = Decimal("1") if ccy == "CNY" else fx_rates[f"{ccy}CNY"]
                        prices[_price_key(code, "option")] = {
                            "code": code,
                            "price": str(consensus.accepted_price),
                            "currency": ccy,
                            "exchange_rate": float(rate),
                            "cny_price": str(consensus.accepted_price * rate),
                            "market_type": "option",
                            "instrument_type": "option",
                            "source": "historical_verified_option_close",
                            "provider": consensus.accepted_votes[0].source_name,
                            "fact_date": nav_date.isoformat(),
                            "retrieved_at": as_of,
                            "fetched_at": as_of,
                            "sources": [v.to_provenance() for v in consensus.accepted_votes],
                            "consensus_reason": consensus.reason,
                        }
                    elif consensus.status == "quote_source_conflict":
                        conflicts.append({
                            "code": code,
                            "market": mkt,
                            "trade_date": nav_date.isoformat(),
                            **consensus.to_dict(),
                        })
                    else:
                        missing_quotes.append({
                            "code": code,
                            "market": mkt,
                            "trade_date": nav_date.isoformat(),
                            "currency": ccy,
                            "reason": consensus.reason or "option_close_unavailable",
                            "consensus": consensus.to_dict(),
                        })

        ok = not missing_quotes and not missing_fx and not conflicts
        return HistoricalQuoteResolution(
            success=ok,
            prices=prices,
            fx_rates=fx_rates,
            fx_evidence=fx_evidence,
            missing_quotes=missing_quotes,
            missing_fx=missing_fx,
            conflicts=conflicts,
            provider_trace=provider_trace,
            agent_supplement_status=agent_status,
            agent_supplement_guidance=agent_guidance,
        )
