"""Slice 1 tests: official CN/HK/US calendar, market close gate, historical quotes & Agent supplement."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
import sys
from zoneinfo import ZoneInfo

import pytest

from src.app.agent_quote_supplement_service import (
    AgentQuoteSupplementService,
    AgentSupplementConfig,
    build_minimal_outbound_payload,
    build_sanitized_subprocess_env,
)
from src.app.business_calendar_service import (
    BusinessCalendarService,
    TradingCalendarUnavailableError,
)
from src.domain.nav.exchange_calendar import (
    COVERAGE_END,
    COVERAGE_START,
    StaticExchangeCalendarProvider,
    evaluate_account_markets_closed,
    is_market_session_closed,
    prefetch_calendar_newest_first,
)
from src.domain.nav.quote_evidence import (
    RawSourceEvidence,
    evaluate_quote_consensus,
)
from src.models import AssetType, Holding
from src.pricing.historical import (
    HistoricalQuoteResolver,
    OpenDHistoricalQuoteProvider,
    TencentFqKlineHistoricalProvider,
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ========== Module A: Static official calendar & market close gate ==========


def test_static_exchange_calendar_2026_cn_trading_days_and_special_dates():
    cal = BusinessCalendarService.from_static_exchange_calendar()

    # 2026 CN SSE/SZSE verified notice: exactly 242 trading days
    cn_open_2026 = sum(
        1
        for ordinal in range(date(2026, 1, 1).toordinal(), date(2026, 12, 31).toordinal() + 1)
        if cal.explain_market(date.fromordinal(ordinal), "CN")["market_open"] is True
    )
    assert cn_open_2026 == 242

    # 2024-09-06 HK pre-SWT typhoon closure (CN/US open -> overall business day True, HK False)
    hk_typhoon = cal.explain(date(2024, 9, 6))
    assert hk_typhoon["business_day"] is True
    assert hk_typhoon["markets"] == {"CN": True, "HK": False, "US": True}
    assert cal.is_verified is True
    assert cal.calendar_source == "static_exchange_calendar"

    # 2025-01-09 US National Day of Mourning (CN/HK open, US closed)
    us_mourning = cal.explain(date(2025, 1, 9))
    assert us_mourning["markets"]["US"] is False
    assert us_mourning["business_day"] is True

    # 2026-12-24 HK & US half-days count as open
    eve = cal.explain(date(2026, 12, 24))
    assert eve["markets"] == {"CN": True, "HK": True, "US": True}

    # 2026-12-25 CN open, HK/US Christmas closed -> any-open eligible
    xmas = cal.explain(date(2026, 12, 25))
    assert xmas["markets"] == {"CN": True, "HK": False, "US": False}
    assert xmas["business_day"] is True

    # 2026-01-01 all three closed
    ny = cal.explain(date(2026, 1, 1))
    assert ny["business_day"] is False
    assert ny["reason"] == "all_markets_closed"


def test_static_exchange_calendar_out_of_coverage_fails_closed():
    cal = BusinessCalendarService.from_static_exchange_calendar()
    assert COVERAGE_END == date(2027, 12, 31)
    assert StaticExchangeCalendarProvider().is_in_coverage(COVERAGE_START)
    assert StaticExchangeCalendarProvider().is_in_coverage(COVERAGE_END)

    # 2027-01-01 all three markets closed; 2027-01-04 (Monday) all three open
    ny2027 = cal.explain(date(2027, 1, 1))
    assert ny2027["business_day"] is False
    assert ny2027["reason"] == "all_markets_closed"
    mon2027 = cal.explain(date(2027, 1, 4))
    assert mon2027["business_day"] is True
    assert mon2027["markets"] == {"CN": True, "HK": True, "US": True}

    # 2028-01-03 (Monday beyond 2027 coverage bound) must NEVER be guessed
    with pytest.raises(TradingCalendarUnavailableError) as exc_info:
        cal.explain(date(2028, 1, 3))
    assert exc_info.value.candidate_date == date(2028, 1, 3)
    assert exc_info.value.market_errors == {
        "CN": "calendar_out_of_coverage",
        "HK": "calendar_out_of_coverage",
        "US": "calendar_out_of_coverage",
    }


def test_market_session_close_gate_blocks_unclosed_us_at_beijing_0100_and_allows_morning():
    cal = BusinessCalendarService.from_static_exchange_calendar()
    bj = ZoneInfo("Asia/Shanghai")

    # Monday 2026-12-28 US session is OPEN at Beijing Tuesday 2026-12-29 01:00 (Monday 12:00 EST)
    tue_0100_bj = datetime(2026, 12, 29, 1, 0, tzinfo=bj)
    check_open = evaluate_account_markets_closed(
        date(2026, 12, 28),
        tue_0100_bj.astimezone(timezone.utc),
        markets=("US",),
        calendar=cal,
    )
    assert check_open["all_closed"] is False
    assert check_open["reason"] == "not_due_market_open"
    assert check_open["open_markets"] == ["US"]

    # Beijing Tuesday 2026-12-29 08:10 (Monday 19:10 EST) -> US session has closed
    tue_0810_bj = datetime(2026, 12, 29, 8, 10, tzinfo=bj)
    check_closed = evaluate_account_markets_closed(
        date(2026, 12, 28),
        tue_0810_bj.astimezone(timezone.utc),
        markets=("CN", "HK", "US"),
        calendar=cal,
    )
    assert check_closed["all_closed"] is True
    assert check_closed["reason"] == "all_markets_closed"

    # Cross-weekend: Saturday 2026-12-26 08:10 BJ targeting Friday 2026-12-25 (US/HK holiday, CN closed 15:05)
    sat_0810_bj = datetime(2026, 12, 26, 8, 10, tzinfo=bj)
    check_wknd = evaluate_account_markets_closed(
        date(2026, 12, 25),
        sat_0810_bj.astimezone(timezone.utc),
        markets=("CN", "HK", "US"),
        calendar=cal,
    )
    assert check_wknd["all_closed"] is True

    # Half-day 2026-12-24 US closes 13:00 ET (+15m buffer = 13:15 ET = 02:15 BJ Dec 25)
    dec25_0300_bj = datetime(2026, 12, 25, 3, 0, tzinfo=bj)
    half_check = is_market_session_closed("US", date(2026, 12, 24), dec25_0300_bj.astimezone(timezone.utc), calendar=cal)
    assert half_check["closed"] is True


def test_prefetch_calendar_newest_first_minimizes_window_calls():
    window_calls: list[tuple[date, date]] = []
    provider = StaticExchangeCalendarProvider()

    def tracking_window(start: date, end: date, *, markets=None):
        window_calls.append((start, end))
        return provider.query_window(start, end, markets=markets)

    cal = BusinessCalendarService(
        market_days_window=tracking_window,
        calendar_source="static_exchange_calendar",
    )
    prefetch_calendar_newest_first(cal, date(2026, 11, 2), date(2026, 12, 28))
    # First fetched window must anchor at newest date 2026-12-28
    assert window_calls[0][1] == date(2026, 12, 28)
    calls_after_prefetch = len(window_calls)
    # Subsequent ascending iteration across the entire range hits cache (0 extra window calls)
    cur = date(2026, 11, 2)
    while cur <= date(2026, 12, 28):
        cal.explain(cur)
        cur = date.fromordinal(cur.toordinal() + 1)
    assert len(window_calls) == calls_after_prefetch


# ========== Module B: Tencent fqkline offline, priority, raw-row binding & Agent bridge ==========


def test_tencent_fqkline_default_blocks_live_network_and_synthetic_handles_empty_and_currency():
    # Default: unlicensed live disabled, zero network calls
    default_provider = TencentFqKlineHistoricalProvider()
    res = default_provider.fetch_unadjusted_close(
        symbol="600519.SH",
        market="CN",
        trade_date=date(2026, 12, 28),
        expected_currency="CNY",
    )
    assert res.status == "source_live_disabled_unlicensed"
    assert res.binding is None

    # Synthetic empty day=[] -> missing_quote_data (NEVER inferred as holiday/suspension)
    empty_provider = TencentFqKlineHistoricalProvider(
        transport=lambda _url, _params: {"code": 0, "data": {"usVTI": {"day": []}}}
    )
    empty_res = empty_provider.fetch_unadjusted_close(
        symbol="VTI",
        market="US",
        trade_date=date(2026, 12, 28),
        expected_currency="USD",
    )
    assert empty_res.status == "missing_quote_data"

    # Synthetic qfqday-only without unadjusted day -> missing_quote_data
    adj_only = TencentFqKlineHistoricalProvider(
        transport=lambda _url, _params: {
            "code": 0,
            "data": {"sh600519": {"qfqday": [["2026-12-28", "1500", "1520", "1530", "1490", "1000"]]}},
        }
    )
    assert (
        adj_only.fetch_unadjusted_close(
            symbol="600519.SH", market="CN", trade_date=date(2026, 12, 28), expected_currency="CNY"
        ).status
        == "missing_quote_data"
    )

    # HK 8xxxx dual-counter RMB symbol cannot default to HKD
    hk_dual = TencentFqKlineHistoricalProvider(
        transport=lambda _url, _params: {
            "code": 0,
            "data": {"hk80700": {"day": [["2026-12-28", "350", "355", "360", "348", "100"]]}},
        }
    )
    assert (
        hk_dual.fetch_unadjusted_close(
            symbol="80700", market="HK", trade_date=date(2026, 12, 28), expected_currency="HKD"
        ).status
        == "currency_mismatch"
    )


def test_historical_quote_priority_fqkline_before_opend_and_cny_without_fx():
    call_order: list[str] = []

    def fake_fqkline(_url, params):
        call_order.append("tencent_fqkline")
        return {
            "code": 0,
            "data": {
                "sh600519": {
                    "day": [["2026-12-28", "1500.00", "1520.00", "1530.00", "1490.00", "1000"]]
                }
            },
        }

    def fake_opend(symbols, nav_date):
        call_order.append("futu_opend")
        return {
            "SH.600519": {
                "code": "SH.600519",
                "fact_date": nav_date.isoformat(),
                "price": "1520.00",
                "currency": "CNY",
                "adjustment_basis": "unadjusted",
            }
        }

    holding_cn = Holding(
        asset_id="600519.SH",
        asset_name="贵州茅台",
        asset_type=AssetType.A_STOCK,
        account="demo",
        broker="招商证券",
        quantity=10,
        currency="CNY",
    )

    # 1. Both synthetic fqkline & OpenD available -> fqkline called FIRST, 2-source consensus accepted, pure CNY needs NO FX
    resolver = HistoricalQuoteResolver(
        tencent_provider=TencentFqKlineHistoricalProvider(transport=fake_fqkline),
        opend_provider=OpenDHistoricalQuoteProvider(loader=fake_opend, enabled=True),
        fx_service=None,  # No FX service at all — pure CNY must succeed!
    )
    res = resolver.resolve([holding_cn], nav_date=date(2026, 12, 28))
    assert res.success is True
    assert call_order == ["tencent_fqkline", "futu_opend"]
    assert Decimal(str(res.prices["600519.SH"]["price"])) == Decimal("1520.00")
    assert res.missing_fx == []

    # 2. Finding 05: Default unlicensed fqkline + single non-official OpenD MUST fail closed
    #    (non-official OpenD alone is NEVER exempt from 2-independent-source consensus!)
    call_order.clear()
    resolver_unlicensed = HistoricalQuoteResolver(
        tencent_provider=TencentFqKlineHistoricalProvider(live_network_authorized=False),
        opend_provider=OpenDHistoricalQuoteProvider(loader=fake_opend, enabled=True),
        fx_service=None,
    )
    res2 = resolver_unlicensed.resolve([holding_cn], nav_date=date(2026, 12, 28))
    assert res2.success is False
    assert call_order == ["futu_opend"]
    assert any(t["stage"] == "tencent_fqkline" and t["status"] == "source_live_disabled_unlicensed" for t in res2.provider_trace)
    assert res2.missing_quotes[0]["reason"] == "requires_verified_official_or_two_independent_sources"

    # 3. Existing verified evidence reused FIRST (neither fqkline nor OpenD called)
    call_order.clear()
    res3 = resolver.resolve(
        [holding_cn],
        nav_date=date(2026, 12, 28),
        existing_verified_prices={"600519.SH": res.prices["600519.SH"]},
    )
    assert res3.success is True
    assert call_order == []


def test_quote_consensus_raw_row_binding_official_dedup_and_one_tick_conflict():
    target_date = date(2026, 12, 28)

    # (a) Genuine exchange domain URL, but raw_payload does NOT contain AAPL 2026-12-28 -> REJECTED
    missing_row_payload = json.dumps({
        "exchange": "NASDAQ",
        "rows": [{"symbol": "MSFT", "market": "US", "trade_date": "2026-12-28", "close": "420.00", "currency": "USD", "adjustment_basis": "unadjusted"}],
    })
    res_bad_official = evaluate_quote_consensus(
        [
            RawSourceEvidence(
                source_url="https://www.nasdaq.com/market-activity/stocks/aapl/historical",
                fetched_at="2026-12-29T01:00:00Z",
                format_kind="exchange_official_json",
                raw_payload=missing_row_payload,
                claimed_symbol="AAPL",
                claimed_market="US",
                claimed_trade_date="2026-12-28",
                claimed_close="200.00",
                claimed_currency="USD",
                claimed_adjustment_basis="unadjusted",
                claimed_official=True,
            )
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_bad_official.status == "invalid_candidates"
    assert res_bad_official.rejected_candidates[0]["reason"] == "raw_evidence_binding_failed"

    # (b) Genuine exchange domain & verifiable official raw CSV row -> single-source ACCEPTED
    official_csv = "exchange,symbol,market,trade_date,close,currency,adjustment_basis\nNASDAQ,AAPL,US,2026-12-28,200.00,USD,unadjusted\n"
    res_official_ok = evaluate_quote_consensus(
        [
            RawSourceEvidence(
                source_url="https://www.nasdaq.com/api/quote/AAPL/historical",
                fetched_at="2026-12-29T01:00:00Z",
                format_kind="exchange_official_csv",
                raw_payload=official_csv,
                raw_payload_sha256=_sha256(official_csv),
                claimed_official=True,
            )
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_official_ok.status == "accepted"
    assert res_official_ok.accepted_price == Decimal("200.00")
    assert res_official_ok.reason == "verified_exchange_official_single_source"

    # (c) Fake media site claiming official -> unverified_official_claim
    fake_media_payload = json.dumps({
        "exchange": "NASDAQ",
        "symbol": "AAPL", "market": "US", "trade_date": "2026-12-28",
        "close": "200.00", "currency": "USD", "adjustment_basis": "unadjusted",
    })
    res_fake_off = evaluate_quote_consensus(
        [
            RawSourceEvidence(
                source_url="https://finance-news.example.com/aapl",
                fetched_at="2026-12-29T01:00:00Z",
                format_kind="exchange_official_json",
                raw_payload=fake_media_payload,
                claimed_official=True,
            )
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_fake_off.status == "invalid_candidates"
    assert res_fake_off.rejected_candidates[0]["reason"] == "unverified_official_claim"

    # (d) Two candidates with DIFFERENT vendor names reusing the SAME underlying upstream_record_id -> deduplicated to 1 -> REJECTED
    shared_row_a = json.dumps({
        "symbol": "AAPL", "market": "US", "trade_date": "2026-12-28",
        "close": "200.00", "currency": "USD", "adjustment_basis": "unadjusted",
        "origin_vendor": "Refinitiv", "upstream_record_id": "feed-20261228-aapl-001",
    })
    shared_row_b = json.dumps({
        "symbol": "AAPL", "market": "US", "trade_date": "2026-12-28",
        "close": "200.00", "currency": "USD", "adjustment_basis": "unadjusted",
        "origin_vendor": "FactSet", "upstream_record_id": "feed-20261228-aapl-001",
    })
    res_same_raw = evaluate_quote_consensus(
        [
            RawSourceEvidence(source_url="https://api.lseg.com/q", fetched_at="2026-12-29T01:00:00Z", format_kind="vendor_json", raw_payload=shared_row_a),
            RawSourceEvidence(source_url="https://api.factset.com/q", fetched_at="2026-12-29T01:00:05Z", format_kind="vendor_json", raw_payload=shared_row_b),
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_same_raw.status == "insufficient_independent_sources"
    assert any(r["reason"] == "duplicate_origin_or_raw_payload" for r in res_same_raw.rejected_candidates)

    # (e) Two genuinely independent raw rows with DIFFERENT origins reporting the EXACT SAME price 200.00 -> ACCEPTED
    indep_a = json.dumps({
        "symbol": "AAPL", "market": "US", "trade_date": "2026-12-28",
        "close": "200.00", "currency": "USD", "adjustment_basis": "unadjusted",
        "origin_vendor": "Refinitiv",
    })
    indep_b = "symbol,market,trade_date,close,currency,adjustment_basis,origin_vendor\nAAPL,US,2026-12-28,200.00,USD,unadjusted,ICE_DATA\n"
    res_two_ok = evaluate_quote_consensus(
        [
            RawSourceEvidence(source_url="https://api.lseg.com/q", fetched_at="2026-12-29T01:00:00Z", format_kind="vendor_json", raw_payload=indep_a),
            RawSourceEvidence(source_url="https://api.theice.com/q", fetched_at="2026-12-29T01:00:05Z", format_kind="vendor_csv", raw_payload=indep_b),
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_two_ok.status == "accepted"
    assert res_two_ok.accepted_price == Decimal("200.00")
    assert len(res_two_ok.accepted_votes) == 2

    # (f) 1-tick conflict: 200.00 vs 200.01 -> quote_source_conflict
    conflict_b = "symbol,market,trade_date,close,currency,adjustment_basis,origin_vendor\nAAPL,US,2026-12-28,200.01,USD,unadjusted,ICE_DATA\n"
    res_conflict = evaluate_quote_consensus(
        [
            RawSourceEvidence(source_url="https://api.lseg.com/q", fetched_at="2026-12-29T01:00:00Z", format_kind="vendor_json", raw_payload=indep_a),
            RawSourceEvidence(source_url="https://api.theice.com/q", fetched_at="2026-12-29T01:00:05Z", format_kind="vendor_csv", raw_payload=conflict_b),
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_conflict.status == "quote_source_conflict"
    assert len(res_conflict.conflict_details) == 2

    # (g) Missing/unknown origin_vendor -> unverifiable_origin_attribution
    no_origin = json.dumps({
        "symbol": "AAPL", "market": "US", "trade_date": "2026-12-28",
        "close": "200.00", "currency": "USD", "adjustment_basis": "unadjusted",
    })
    res_no_origin = evaluate_quote_consensus(
        [RawSourceEvidence(source_url="https://api.lseg.com/q", fetched_at="2026-12-29T01:00:00Z", format_kind="vendor_json", raw_payload=no_origin)],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_no_origin.status == "invalid_candidates"
    assert res_no_origin.rejected_candidates[0]["reason"] == "unverifiable_origin_attribution"


def test_agent_quote_supplement_command_bridge_payload_whitelist_and_env_stripping(tmp_path, monkeypatch):
    # Disabled by default
    disabled_res = AgentQuoteSupplementService(settings=AgentSupplementConfig(enabled=False)).supplement(
        [{"symbol": "AAPL", "market": "US", "trade_date": "2026-12-28"}]
    )
    assert disabled_res.status == "agent_supplement_disabled"

    # Enabled without runner -> agent_supplement_unconfigured
    unconf_res = AgentQuoteSupplementService(settings=AgentSupplementConfig(enabled=True, mode="")).supplement(
        [{"symbol": "AAPL", "market": "US", "trade_date": "2026-12-28"}]
    )
    assert unconf_res.status == "agent_supplement_unconfigured"

    # Inject sensitive env vars and verify child process sees ZERO of them and ONLY 3-field payload
    monkeypatch.setenv("MINO_ACCOUNT", "secret-acct")
    monkeypatch.setenv("FEISHU_APP_SECRET", "super-secret")
    monkeypatch.setenv("FINNHUB_API_KEY", "fh-secret")
    monkeypatch.setenv("FUTU_TOKEN", "futu-secret")

    safe_env = build_sanitized_subprocess_env()
    for forbidden in ("MINO_ACCOUNT", "FEISHU_APP_SECRET", "FINNHUB_API_KEY", "FUTU_TOKEN"):
        assert forbidden not in safe_env

    # Write a real local runner script in tmp_path
    capture_file = tmp_path / "captured.json"
    runner = tmp_path / "fake_agent_runner.py"
    runner.write_text(
        f"""import json, os, sys
req = json.loads(sys.stdin.read())
with open({str(capture_file)!r}, "w", encoding="utf-8") as fh:
    json.dump({{"request": req, "env_keys": sorted(os.environ.keys())}}, fh)
raw_csv = "exchange,symbol,market,trade_date,close,currency,adjustment_basis\\nNASDAQ,AAPL,US,2026-12-28,200.00,USD,unadjusted\\n"
print(json.dumps({{
    "candidates": [{{
        "symbol": "AAPL",
        "market": "US",
        "trade_date": "2026-12-28",
        "source_url": "https://www.nasdaq.com/api/quote/AAPL/historical",
        "fetched_at": "2026-12-29T01:00:00Z",
        "format_kind": "exchange_official_csv",
        "raw_payload": raw_csv,
        "claimed_official": True,
    }}]
}}))
""",
        encoding="utf-8",
    )

    bridge = AgentQuoteSupplementService(
        settings=AgentSupplementConfig(
            enabled=True,
            mode="command",
            command=(sys.executable, str(runner)),
        )
    )
    payload_check = build_minimal_outbound_payload(
        [{"symbol": "AAPL", "market": "US", "trade_date": "2026-12-28", "account": "LEAK", "quantity": "999"}]
    )
    assert payload_check == {
        "schema_version": "mino.quote_supplement_request.v1",
        "items": [{"symbol": "AAPL", "market": "US", "trade_date": "2026-12-28"}],
    }

    sup = bridge.supplement([{"symbol": "AAPL", "market": "US", "trade_date": "2026-12-28", "account": "LEAK"}])
    assert sup.status == "ok"
    captured = json.loads(capture_file.read_text(encoding="utf-8"))
    assert captured["request"] == payload_check
    for forbidden in ("MINO_ACCOUNT", "FEISHU_APP_SECRET", "FINNHUB_API_KEY", "FUTU_TOKEN"):
        assert forbidden not in captured["env_keys"]

    # Feed returned candidates into HistoricalQuoteResolver -> accepted via official single source
    holding_us = Holding(
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        account="demo",
        broker="IBKR",
        quantity=5,
        currency="USD",
    )
    resolver = HistoricalQuoteResolver(
        tencent_provider=TencentFqKlineHistoricalProvider(live_network_authorized=False),
        opend_provider=None,
        agent_supplement_service=bridge,
    )
    resolved = resolver.resolve(
        [holding_us],
        nav_date=date(2026, 12, 28),
        explicit_fx_rates={"USDCNY": "7.10"},
    )
    assert resolved.success is True
    assert Decimal(str(resolved.prices["AAPL"]["price"])) == Decimal("200.00")
    assert resolved.prices["AAPL"]["sources"][0]["verified_exchange_official"] is True


def test_finding05_opend_wrong_code_ambiguous_currency_and_conflict():
    """Finding 05 counterexamples: wrong code relabeling, missing code, HK RMB ambiguous currency, and 2nd-source conflict."""
    nav_date = date(2026, 12, 28)

    # 1. OpenD row missing code or carrying wrong code (SH.600000 for SH.600519) -> REJECTED
    bad_code_provider = OpenDHistoricalQuoteProvider(
        loader=lambda syms, day, **kw: {
            "SH.600519": {"code": "SH.600000", "fact_date": day.isoformat(), "price": "1520.00", "currency": "CNY"},
            "SH.600036": {"fact_date": day.isoformat(), "price": "35.00", "currency": "CNY"},  # missing code!
        },
        enabled=True,
    )
    assert bad_code_provider.fetch_unadjusted_closes(["SH.600519", "SH.600036"], trade_date=nav_date) == {}

    # 2. HK 8xxxx dual-counter RMB stock without explicit currency -> REJECTED (never defaults to HKD!)
    ambiguous_hk = OpenDHistoricalQuoteProvider(
        loader=lambda syms, day, **kw: {
            "HK.80700": {"code": "HK.80700", "fact_date": day.isoformat(), "price": "350.00"},
        },
        enabled=True,
    )
    assert ambiguous_hk.fetch_unadjusted_closes(
        ["HK.80700"], trade_date=nav_date, expected_currencies={"HK.80700": "CNY"}
    ) == {}
    assert ambiguous_hk.fetch_unadjusted_closes(
        ["HK.80700"], trade_date=nav_date, expected_currencies={"HK.80700": "HKD"}
    ) == {}

    # 3. Adjusted basis explicitly reported -> REJECTED
    adj_provider = OpenDHistoricalQuoteProvider(
        loader=lambda syms, day, **kw: {
            "SH.600519": {
                "code": "SH.600519",
                "fact_date": day.isoformat(),
                "price": "1520.00",
                "currency": "CNY",
                "adjustment_basis": "qfq",
            },
        },
        enabled=True,
    )
    assert adj_provider.fetch_unadjusted_closes(["SH.600519"], trade_date=nav_date) == {}

    # 4. OpenD vs 2nd independent source conflict -> quote_source_conflict stops valuation
    holding_cn = Holding(
        asset_id="600519.SH",
        asset_name="贵州茅台",
        asset_type=AssetType.A_STOCK,
        account="demo",
        broker="招商证券",
        quantity=10,
        currency="CNY",
    )
    conflict_resolver = HistoricalQuoteResolver(
        tencent_provider=TencentFqKlineHistoricalProvider(
            transport=lambda _u, _p: {
                "code": 0,
                "data": {"sh600519": {"day": [["2026-12-28", "1500.00", "1520.01", "1530.00", "1490.00", "1000"]]}},
            }
        ),
        opend_provider=OpenDHistoricalQuoteProvider(
            loader=lambda syms, day, **kw: {
                "SH.600519": {"code": "SH.600519", "fact_date": day.isoformat(), "price": "1520.00", "currency": "CNY"}
            },
            enabled=True,
        ),
    )
    res_conflict = conflict_resolver.resolve([holding_cn], nav_date=nav_date)
    assert res_conflict.success is False
    assert len(res_conflict.conflicts) == 1
    assert res_conflict.conflicts[0]["status"] == "quote_source_conflict"


def test_finding16_repackaged_wrapper_missing_market_official_binding_and_option_isolation():
    """Finding 16 counterexamples: same row repackaged with forged wrapper origin_vendor, missing market,
    invalid URL, mismatched official format/HTTP scheme, and option holding with disabled OpenD."""
    target_date = date(2026, 12, 28)

    # 1. Same row wrapped in two containers changing only top-level origin_vendor on same URL -> REJECTED
    inner_row = {
        "symbol": "AAPL",
        "market": "US",
        "trade_date": "2026-12-28",
        "close": "200.00",
        "currency": "USD",
        "adjustment_basis": "unadjusted",
    }
    wrap1 = json.dumps({"origin_vendor": "reuters", "rows": [inner_row]})
    wrap2 = json.dumps({"origin_vendor": "bloomberg", "rows": [inner_row]})
    res_wrap = evaluate_quote_consensus(
        [
            RawSourceEvidence(
                source_url="https://api.reuters.com/quotes",
                fetched_at="2026-12-29T01:00:00Z",
                format_kind="vendor_json",
                raw_payload=wrap1,
            ),
            RawSourceEvidence(
                source_url="https://api.reuters.com/quotes",
                fetched_at="2026-12-29T01:00:01Z",
                format_kind="vendor_json",
                raw_payload=wrap2,
            ),
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_wrap.status == "invalid_candidates"
    assert all(r["reason"] == "unverifiable_origin_attribution" for r in res_wrap.rejected_candidates)

    # 2. Even with row-level origin_vendor changed, same source host NEVER counts as 2 independent sources
    row_a = json.dumps({**inner_row, "origin_vendor": "reuters"})
    row_b = json.dumps({**inner_row, "origin_vendor": "bloomberg"})
    res_same_host = evaluate_quote_consensus(
        [
            RawSourceEvidence(
                source_url="https://api.reuters.com/v1/a",
                fetched_at="2026-12-29T01:00:00Z",
                format_kind="vendor_json",
                raw_payload=row_a,
            ),
            RawSourceEvidence(
                source_url="https://api.reuters.com/v1/b",
                fetched_at="2026-12-29T01:00:01Z",
                format_kind="vendor_json",
                raw_payload=row_b,
            ),
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_same_host.status == "insufficient_independent_sources"

    # 3. Missing market field in raw row -> REJECTED
    no_market = json.dumps({
        "symbol": "AAPL",
        "trade_date": "2026-12-28",
        "close": "200.00",
        "currency": "USD",
        "adjustment_basis": "unadjusted",
        "origin_vendor": "reuters",
    })
    res_no_mkt = evaluate_quote_consensus(
        [
            RawSourceEvidence(
                source_url="https://api.reuters.com/aapl",
                fetched_at="2026-12-29T01:00:00Z",
                format_kind="vendor_json",
                raw_payload=no_market,
            )
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_no_mkt.status == "invalid_candidates"

    # 4. Invalid URL for non-official source & plain HTTP / JSON-as-CSV official claim -> REJECTED
    res_bad_url = evaluate_quote_consensus(
        [
            RawSourceEvidence(
                source_url="not-a-valid-url",
                fetched_at="2026-12-29T01:00:00Z",
                format_kind="vendor_json",
                raw_payload=row_a,
            ),
            RawSourceEvidence(
                source_url="http://www.nasdaq.com/api/quote/AAPL",  # plain http rejected for official
                fetched_at="2026-12-29T01:00:00Z",
                format_kind="exchange_official_json",
                raw_payload=json.dumps({"exchange": "NASDAQ", **inner_row}),
                claimed_official=True,
            ),
            RawSourceEvidence(
                source_url="https://www.nasdaq.com/api/quote/AAPL",
                fetched_at="2026-12-29T01:00:00Z",
                format_kind="exchange_official_csv",  # claims CSV but supplies JSON!
                raw_payload=json.dumps({"exchange": "NASDAQ", **inner_row}),
                claimed_official=True,
            ),
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_bad_url.status == "invalid_candidates"

    # 5. Option holding when OpenD is disabled (and no option_close_fetcher) -> ZERO OpenD attempts, fails closed
    opt_holding = Holding(
        asset_id="US.AAPL261231C200000",
        asset_name="AAPL Call",
        asset_type=AssetType.OPTION,
        account="demo",
        broker="手动",
        quantity=1,
        currency="USD",
        contract_multiplier=100,
    )
    opt_resolver = HistoricalQuoteResolver(
        tencent_provider=TencentFqKlineHistoricalProvider(live_network_authorized=False),
        opend_provider=OpenDHistoricalQuoteProvider(enabled=False),
        option_close_fetcher=None,
    )
    res_opt = opt_resolver.resolve(
        [opt_holding],
        nav_date=target_date,
        explicit_fx_rates={"USDCNY": "7.10"},
    )
    assert res_opt.success is False
    assert len(res_opt.missing_quotes) == 1
    assert any(t["stage"] == "futu_opend_option" and t["status"] == "disabled_no_opend_provider" for t in res_opt.provider_trace)
