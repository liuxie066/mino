"""Round-4 independent review counterexample & positive-path regression tests for #197.

Reproduces and verifies all 6 findings (01-06) from
``docs/reviews/code-review-20261229-224732.md`` after fast-forward alignment to
``1b7af44416b71fb5a337a7257c5cee7a37961e45``. Every test verifies BOTH rejection /
failure counterexamples AND compliant positive paths through real modules & boundaries.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import plistlib
from types import SimpleNamespace
from typing import Any

import pytest

from src.app.business_calendar_service import BusinessCalendarService
from src.app.historical_nav_evidence_builder import (
    HistoricalHoldingsEvidenceStore,
    HistoricalNavEvidenceBuilder,
)
from src.app.operation_state import OperationStateStore
from src.domain.nav.coverage import (
    evaluate_account_nav_coverage,
    summarize_nav_coverage_for_overview,
)
from src.domain.nav.quote_evidence import (
    RawSourceEvidence,
    evaluate_quote_consensus,
)
from src.maintenance.schedule_manager import (
    LINUX_NAV_SERVICE_UNIT,
    LINUX_NAV_TIMER_UNIT,
    MACOS_NAV_MORNING_LABEL,
    CommandOutput,
    LaunchdBackend,
    ScheduleManager,
    SystemdSystemReadOnlyBackend,
    SystemdUserBackend,
    _parse_systemd_on_calendar,
)
from src.models import AssetType, Holding
from src.pricing.historical.eastmoney_fund import EastmoneyHistoricalFundProvider
from src.pricing.historical.resolver import HistoricalQuoteResolver
from src.web.repository import WebRepository
from tests.test_nav_coverage_web_e2e import (
    _find_free_port,
    _make_web_settings,
    _setup_web_and_api_env,
)
from tests.test_nav_remediation_round2_counterexamples import (
    _FakeAgentSupplement,
    _bj_utc,
    _save_holdings_ev,
    _seed_nav_day,
    _setup_env,
)


# ==============================================================================
# R4 Finding 01 [严重]: Same-account same-code stock + OTC fund combined resolution & valuation
# ==============================================================================

def test_r4_f01_same_code_stock_and_otc_fund_combined_resolution_and_valuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    d0 = date(2026, 3, 19)
    d1 = date(2026, 3, 20)
    as_of_iso = "2026-03-21T08:00:00Z"

    h_stock = Holding(
        asset_id="000001",
        asset_name="平安银行",
        asset_type=AssetType.A_STOCK,
        account="acct_combo",
        broker="券商A",
        quantity=100.0,
        currency="CNY",
    )
    h_fund = Holding(
        asset_id="000001",
        asset_name="华夏成长混合",
        asset_type=AssetType.OTC_FUND,
        account="acct_combo",
        broker="券商B",
        quantity=1000.0,
        currency="CNY",
    )

    stock_official = RawSourceEvidence(
        source_url="https://www.szse.cn/api/market/000001",
        fetched_at=as_of_iso,
        format_kind="exchange_official_json",
        raw_payload=json.dumps({
            "exchange": "SZSE",
            "symbol": "SZ.000001",
            "market": "CN",
            "trade_date": d1.isoformat(),
            "close": "11.50",
            "currency": "CNY",
            "adjustment_basis": "unadjusted",
        }),
        claimed_official=True,
    )
    fund_wind = RawSourceEvidence(
        source_url="https://api.wind.com.cn/funds/000001",
        fetched_at=as_of_iso,
        format_kind="fund_nav_json",
        raw_payload=json.dumps({
            "symbol": "000001",
            "market": "CN",
            "trade_date": d1.isoformat(),
            "unit_nav": "1.2345",
            "currency": "CNY",
            "adjustment_basis": "unadjusted",
            "instrument_type": "otc_fund",
            "origin_vendor": "wind",
        }),
    )

    resolver = HistoricalQuoteResolver(
        tencent_provider=SimpleNamespace(
            fetch_unadjusted_close=lambda **_kw: SimpleNamespace(status="disabled", reason="mock", binding=None)
        ),
        fund_provider=EastmoneyHistoricalFundProvider(
            loader=lambda code, dd: {"fact_date": dd.isoformat(), "price": "1.2345"}
        ),
        agent_supplement_service=_FakeAgentSupplement({
            ("000001", "CN", d1.isoformat()): [stock_official, fund_wind],
        }),
    )

    # Single-instrument paths continue to work cleanly
    res_stock_only = resolver.resolve([h_stock], nav_date=d1, valuation_as_of=as_of_iso)
    assert res_stock_only.success is True
    assert Decimal(str(res_stock_only.prices["000001"]["price"])) == Decimal("11.50")

    res_fund_only = resolver.resolve([h_fund], nav_date=d1, valuation_as_of=as_of_iso)
    assert res_fund_only.success is True
    assert Decimal(str(res_fund_only.prices["000001"]["price"])) == Decimal("1.2345")

    # Combined same-account same-code in BOTH orders ([stock, fund] and [fund, stock]):
    # fund NAV MUST NOT overwrite stock close, and full ValuationService MUST price each accurately!
    for idx, ordered_holdings in enumerate(([h_stock, h_fund], [h_fund, h_stock])):
        res_combo = resolver.resolve(ordered_holdings, nav_date=d1, valuation_as_of=as_of_iso)
        assert res_combo.success is True
        # Colliding plain key MUST NOT exist ambiguously; distinct typed keys carry each instrument's exact price
        assert "000001" not in res_combo.prices
        assert Decimal(str(res_combo.prices["exchange_security:000001"]["price"])) == Decimal("11.50")
        assert res_combo.prices["exchange_security:000001"]["source"] == "historical_www.szse.cn"
        assert Decimal(str(res_combo.prices["otc_fund:000001"]["price"])) == Decimal("1.2345")
        assert res_combo.prices["otc_fund:000001"]["source"] == "historical_verified_fund_nav"

        # End-to-end HistoricalNavEvidenceBuilder -> ValuationService check
        env = _setup_env(tmp_path / f"order_{idx}", monkeypatch, ["acct_combo"])
        _seed_nav_day(
            env,
            account="acct_combo",
            nav_date=d0,
            holdings=ordered_holdings,
            prices={
                "exchange_security:000001": {
                    "code": "000001", "price": "11.00", "cny_price": "11.00",
                    "currency": "CNY", "source": "seed_stock", "instrument_type": "exchange_security",
                },
                "otc_fund:000001": {
                    "code": "000001", "price": "1.2000", "cny_price": "1.2000",
                    "currency": "CNY", "source": "seed_fund", "instrument_type": "otc_fund",
                },
            },
        )
        h_store = HistoricalHoldingsEvidenceStore()
        _save_holdings_ev(h_store, {
            "schema_version": "mino.historical_holdings_evidence.v1",
            "mode": "dated_full_snapshot",
            "account": "acct_combo",
            "as_of": d1.isoformat(),
            "covered_brokers": ["券商A", "券商B"],
            "holdings": [
                {
                    "broker": h.broker,
                    "asset_id": h.asset_id,
                    "asset_name": h.asset_name,
                    "asset_type": h.asset_type.value,
                    "currency": h.currency,
                    "quantity": str(int(h.quantity)),
                }
                for h in ordered_holdings
            ],
            "source": "broker_statement",
            "evidence_ref": f"ev-combo-{idx}",
            "attested_at": "2026-03-21T08:05:00+08:00",
        })
        builder = HistoricalNavEvidenceBuilder(
            storage=env["storage"],
            portfolio=env["portfolio"],
            quote_resolver=resolver,
            holdings_evidence_store=h_store,
            operation_state_store=env["op_store"],
        )
        built = builder.build(
            account="acct_combo",
            nav_date=d1,
            run_id=f"r4-f01-{idx}",
            calendar=env["calendar"],
            now_utc=_bj_utc(2026, 3, 21, 8, 30),
        )
        assert built.success is True
        # 100 * 11.50 = 1150.00 + 1000 * 1.2345 = 1234.50 => 2384.50 CNY
        assert built.normalized_valuation.total_value == Decimal("2384.50")
        rows_by_broker = {r.broker: r for r in built.normalized_valuation.rows}
        assert rows_by_broker["券商A"].price == Decimal("11.50")
        assert rows_by_broker["券商A"].market_value_cny == Decimal("1150.00")
        assert rows_by_broker["券商B"].price == Decimal("1.2345")
        assert rows_by_broker["券商B"].market_value_cny == Decimal("1234.50")

    # Defense-in-depth: ValuationService MUST NOT apply an otc_fund plain entry to an A_STOCK holding
    env_def = _setup_env(tmp_path / "defense", monkeypatch, ["acct_combo"])
    norm_bad = env_def["portfolio"].valuation_service.calculate_normalized_valuation(
        account="acct_combo",
        fetch_prices=False,
        holdings=[h_stock],
        price_snapshot={
            "000001": {
                "code": "000001", "price": "1.2345", "cny_price": "1.2345",
                "currency": "CNY", "market_type": "fund", "instrument_type": "otc_fund",
                "source": "historical_verified_fund_nav",
            }
        },
        holdings_provenance={"source": "test", "normalized_holdings_digest": "0" * 64},
        option_nav_date=d1,
        calendar=env_def["calendar"],
    )
    assert norm_bad.rows[0].price is None
    assert norm_bad.total_value == Decimal("0")


# ==============================================================================
# R4 Finding 02 [严重]: Dotless exchange prefix (SH000001) & explicit exchange conflict matrix
# ==============================================================================

def test_r4_f02_dotless_exchange_prefix_and_explicit_exchange_conflict_matrix():
    d = date(2026, 3, 20)

    def _dual(symbol: str, *, market: str = "CN", currency: str = "CNY", kind: str = "exchange_security", **extra: Any):
        cands = []
        for host, vendor in (("api.wind.com.cn", "wind"), ("api.factset.com", "factset")):
            row = {
                "symbol": symbol,
                "market": market,
                "trade_date": d.isoformat(),
                "currency": currency,
                "adjustment_basis": "unadjusted",
                "origin_vendor": vendor,
                **extra,
            }
            cands.append(
                RawSourceEvidence(
                    source_url=f"https://{host}/api/q",
                    fetched_at="2026-03-21T08:00:00Z",
                    format_kind="vendor_json",
                    raw_payload=json.dumps(row),
                )
            )
        return cands

    # 1. Dotless wrong-exchange prefix SH000001 for SZ.000001 -> REJECTED!
    res_dotless_sh = evaluate_quote_consensus(
        _dual("SH000001", close="3400.00"),
        target_symbol="SZ.000001",
        target_market="CN",
        target_date=d,
        expected_currency="CNY",
        instrument_type="exchange_security",
    )
    assert res_dotless_sh.status == "invalid_candidates"
    assert all(r["reason"] == "exchange_mismatch" for r in res_dotless_sh.rejected_candidates)

    # 2. Dotted wrong-exchange prefix SH.000001 for SZ.000001 -> REJECTED!
    res_dotted_sh = evaluate_quote_consensus(
        _dual("SH.000001", close="3400.00"),
        target_symbol="SZ.000001",
        target_market="CN",
        target_date=d,
        expected_currency="CNY",
        instrument_type="exchange_security",
    )
    assert res_dotted_sh.status == "invalid_candidates"
    assert all(r["reason"] == "exchange_mismatch" for r in res_dotted_sh.rejected_candidates)

    # 3. Dotless wrong-exchange prefix SZ600519 for SH.600519 -> REJECTED!
    res_dotless_sz = evaluate_quote_consensus(
        _dual("SZ600519", close="1500.00"),
        target_symbol="SH.600519",
        target_market="CN",
        target_date=d,
        expected_currency="CNY",
        instrument_type="exchange_security",
    )
    assert res_dotless_sz.status == "invalid_candidates"
    assert all(r["reason"] == "exchange_mismatch" for r in res_dotless_sz.rejected_candidates)

    # 4. Conflicting symbol prefix vs explicit exchange field -> REJECTED!
    res_conflict_ex1 = evaluate_quote_consensus(
        _dual("SZ.000001", close="11.50", exchange="SSE"),
        target_symbol="SZ.000001",
        target_market="CN",
        target_date=d,
        expected_currency="CNY",
        instrument_type="exchange_security",
    )
    assert res_conflict_ex1.status == "invalid_candidates"
    assert all(r["reason"] == "exchange_mismatch" for r in res_conflict_ex1.rejected_candidates)

    res_conflict_ex2 = evaluate_quote_consensus(
        _dual("SH000001", close="11.50", exchange="SZSE"),
        target_symbol="SZ.000001",
        target_market="CN",
        target_date=d,
        expected_currency="CNY",
        instrument_type="exchange_security",
    )
    assert res_conflict_ex2.status == "invalid_candidates"
    assert all(r["reason"] == "exchange_mismatch" for r in res_conflict_ex2.rejected_candidates)

    # 5. Dotless exchange prefix SH000001/SZ000001 submitted for otc_fund -> REJECTED!
    res_fund_dotless = evaluate_quote_consensus(
        _dual("SH000001", unit_nav="1.2345", instrument_type="otc_fund"),
        target_symbol="000001",
        target_market="CN",
        target_date=d,
        expected_currency="CNY",
        instrument_type="otc_fund",
    )
    assert res_fund_dotless.status == "invalid_candidates"
    assert all(r["reason"] == "instrument_type_mismatch" for r in res_fund_dotless.rejected_candidates)

    # 6. Positive: matching SZ.000001, matching dotless SZ000001, and US ticker SHOP (SH + letters, not digits!) -> ACCEPTED!
    res_ok_dotted = evaluate_quote_consensus(
        _dual("SZ.000001", close="11.50"),
        target_symbol="SZ.000001",
        target_market="CN",
        target_date=d,
        expected_currency="CNY",
        instrument_type="exchange_security",
    )
    assert res_ok_dotted.status == "accepted" and res_ok_dotted.accepted_price == Decimal("11.5")

    res_ok_dotless = evaluate_quote_consensus(
        _dual("SZ000001", close="11.50"),
        target_symbol="SZ.000001",
        target_market="CN",
        target_date=d,
        expected_currency="CNY",
        instrument_type="exchange_security",
    )
    assert res_ok_dotless.status == "accepted" and res_ok_dotless.accepted_price == Decimal("11.5")

    res_ok_shop = evaluate_quote_consensus(
        _dual("SHOP", market="US", currency="USD", close="95.00"),
        target_symbol="SHOP",
        target_market="US",
        target_date=d,
        expected_currency="USD",
        instrument_type="exchange_security",
    )
    assert res_ok_shop.status == "accepted" and res_ok_shop.accepted_price == Decimal("95")


# ==============================================================================
# R4 Finding 03 [严重]: OTC fund fund_nav binding reads fund_nav (never close) & rejects multi-NAV conflict
# ==============================================================================

def test_r4_f03_otc_fund_nav_binding_reads_fund_nav_not_close_and_rejects_multi_nav_conflict():
    d = date(2026, 3, 20)

    def _fund_dual(**row_fields: Any):
        cands = []
        for host, vendor in (("api.wind.com.cn", "wind"), ("api.factset.com", "factset")):
            row = {
                "symbol": "000001",
                "market": "CN",
                "trade_date": d.isoformat(),
                "currency": "CNY",
                "adjustment_basis": "unadjusted",
                "origin_vendor": vendor,
                **row_fields,
            }
            cands.append(
                RawSourceEvidence(
                    source_url=f"https://{host}/funds/000001",
                    fetched_at="2026-03-21T08:00:00Z",
                    format_kind="vendor_json",
                    raw_payload=json.dumps(row),
                )
            )
        return cands

    # 1. Counterexample: fund_nav=1.2345 alongside close=11.50 -> MUST read 1.2345, NEVER 11.50!
    res_coexist = evaluate_quote_consensus(
        _fund_dual(fund_nav="1.2345", close="11.50"),
        target_symbol="000001",
        target_market="CN",
        target_date=d,
        expected_currency="CNY",
        tick_dp=4,
        instrument_type="otc_fund",
    )
    assert res_coexist.status == "accepted"
    assert res_coexist.accepted_price == Decimal("1.2345")

    # 2. Positive: fund_nav ONLY (no close field at all) -> ACCEPTED at 1.2345!
    res_only = evaluate_quote_consensus(
        _fund_dual(fund_nav="1.2345"),
        target_symbol="000001",
        target_market="CN",
        target_date=d,
        expected_currency="CNY",
        tick_dp=4,
        instrument_type="otc_fund",
    )
    assert res_only.status == "accepted"
    assert res_only.accepted_price == Decimal("1.2345")

    # 3. Counterexample: conflicting multiple NAV fields in same row (unit_nav vs fund_nav) -> REJECTED!
    res_multi_conflict = evaluate_quote_consensus(
        _fund_dual(unit_nav="1.2345", fund_nav="1.2399"),
        target_symbol="000001",
        target_market="CN",
        target_date=d,
        expected_currency="CNY",
        tick_dp=4,
        instrument_type="otc_fund",
    )
    assert res_multi_conflict.status == "invalid_candidates"
    assert all(r["reason"] == "conflicting_fund_nav_fields" for r in res_multi_conflict.rejected_candidates)

    # 4. Positive: multiple agreeing NAV fields (unit_nav == fund_nav == 1.2345) -> ACCEPTED!
    res_multi_agree = evaluate_quote_consensus(
        _fund_dual(unit_nav="1.2345", fund_nav="1.23450"),
        target_symbol="000001",
        target_market="CN",
        target_date=d,
        expected_currency="CNY",
        tick_dp=4,
        instrument_type="otc_fund",
    )
    assert res_multi_agree.status == "accepted"
    assert res_multi_agree.accepted_price == Decimal("1.2345")


# ==============================================================================
# R4 Finding 04 [高]: Linux system probe accepts real install_linux.py templates & EnvironmentFile
# ==============================================================================

def test_r4_f04_linux_system_probe_verifies_real_install_linux_template_and_env_file(
    tmp_path: Path,
):
    from scripts.install_linux import (
        DEFAULT_MORNING_ON_CALENDAR,
        SERVICE_NAME,
        InstallPaths,
        render_env_file,
        render_service_unit,
        render_timer_unit,
    )

    def _active_sys(argv):
        if "is-enabled" in argv:
            return CommandOutput(0, stdout="enabled\n")
        if "is-active" in argv:
            return CommandOutput(0, stdout="active\n")
        return CommandOutput(0)

    # Generate REAL managed systemd units & env file via scripts/install_linux.py!
    for idx, req_feishu in enumerate((False, True)):
        root = tmp_path / f"managed_{idx}"
        app_dir = root / "opt/mino/current"
        cfg_file = root / "etc/mino/config.yaml"
        env_file = root / "etc/mino/mino.env"
        data_dir = root / "var/lib/mino/data"
        reports_dir = root / "var/lib/mino/reports"
        sd_dir = root / "etc/systemd/system"
        for p in (app_dir, cfg_file.parent, data_dir, reports_dir, sd_dir):
            p.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text("storage:\n  backend: sqlite\n", encoding="utf-8")

        paths = InstallPaths(
            app_dir=app_dir,
            config_dir=cfg_file.parent,
            config_file=cfg_file,
            env_file=env_file,
            data_dir=data_dir,
            reports_dir=reports_dir,
            systemd_dir=sd_dir,
            python_bin=app_dir / ".venv/bin/python",
            launcher_path=root / "usr/local/bin/mino",
            web_state_dir=root / "var/lib/mino/web_state",
        )
        env_file.write_text(render_env_file(paths), encoding="utf-8")
        (sd_dir / LINUX_NAV_SERVICE_UNIT).write_text(
            render_service_unit(paths, run_user="mino", mode="morning", require_feishu_agent=req_feishu),
            encoding="utf-8",
        )
        (sd_dir / LINUX_NAV_TIMER_UNIT).write_text(
            render_timer_unit(
                on_calendar=DEFAULT_MORNING_ON_CALENDAR,
                service_name=SERVICE_NAME,
                description="Run Mino morning Futu sync and NAV job",
            ),
            encoding="utf-8",
        )

        be = SystemdSystemReadOnlyBackend(
            systemd_dir=sd_dir,
            command_runner=_active_sys,
            host="linux",
            expected_app_dir=app_dir,
            expected_config_file=cfg_file,
            expected_data_dir=data_dir,
        )
        probe_ok = be.probe()
        assert probe_ok.state == "enabled_healthy", probe_ok
        assert probe_ok.enabled is True
        assert probe_ok.rule_verified is True

        # Case B: EnvironmentFile overrides MINO_DATA_DIR to a DIFFERENT directory -> registered_broken!
        env_file.write_text(
            render_env_file(paths).replace(
                f"MINO_DATA_DIR={data_dir}",
                f"MINO_DATA_DIR={root / 'var/lib/mino/other-data'}",
            ),
            encoding="utf-8",
        )
        probe_override_bad = be.probe()
        assert probe_override_bad.state == "registered_broken", probe_override_bad
        assert probe_override_bad.enabled is False

        # Case C: EnvironmentFile is missing/unreadable -> cannot verify override -> state == "unknown" (NOT broken, NOT healthy)!
        env_file.unlink()
        probe_unreadable_env = be.probe()
        assert probe_unreadable_env.state == "unknown", probe_unreadable_env
        assert probe_unreadable_env.enabled is False
        assert probe_unreadable_env.error is not None

        # Case D: Restore matching env_file, but point expected_config_file elsewhere -> explicit mismatch -> registered_broken!
        env_file.write_text(render_env_file(paths), encoding="utf-8")
        be_wrong_cfg = SystemdSystemReadOnlyBackend(
            systemd_dir=sd_dir,
            command_runner=_active_sys,
            host="linux",
            expected_app_dir=app_dir,
            expected_config_file=root / "etc/mino/other-config.yaml",
            expected_data_dir=data_dir,
        )
        probe_wrong_cfg = be_wrong_cfg.probe()
        assert probe_wrong_cfg.state == "registered_broken", probe_wrong_cfg
        assert probe_wrong_cfg.enabled is False


# ==============================================================================
# R4 Finding 05 [中]: Mixed-time macOS plist & non-zero seconds Linux OnCalendar -> rule_verified=False, next_run=None
# ==============================================================================

def test_r4_f05_mixed_time_plist_and_nonzero_seconds_oncalendar_mark_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1. macOS plist with mixed times (Mon 08:25, Tue 09:15) -> rule_verified=False & next_run_at_bj=None!
    la_dir = tmp_path / "la"
    la_dir.mkdir()
    plist_file = la_dir / f"{MACOS_NAV_MORNING_LABEL}.plist"
    plist_file.write_bytes(plistlib.dumps({
        "Label": MACOS_NAV_MORNING_LABEL,
        "ProgramArguments": ["/app/scripts/mino_scheduled_job.sh", "morning"],
        "StartCalendarInterval": [
            {"Weekday": 1, "Hour": 8, "Minute": 25},
            {"Weekday": 2, "Hour": 9, "Minute": 15},
        ],
    }))

    def _mac_loaded(argv):
        if argv[1] == "print-disabled":
            return CommandOutput(0, stdout="{}\n")
        if argv[1] == "print":
            return CommandOutput(0, stdout=f"state = waiting\npath = {plist_file}\n")
        return CommandOutput(0)

    op_store = OperationStateStore(tmp_path / "op_r4_05.sqlite3")
    be_mac = LaunchdBackend(
        launch_agents_dir=la_dir,
        command_runner=_mac_loaded,
        uid=501,
        host="mac",
    )
    mgr_mac = ScheduleManager(
        backend=be_mac,
        operation_state_store=op_store,
        now_utc_factory=lambda: _bj_utc(2026, 3, 27, 9, 0),
    )
    st_mixed = mgr_mac.get_status(persist_state=True)
    assert st_mixed["enabled"] is True
    assert st_mixed["state"] == "enabled_healthy"
    assert st_mixed["rule_verified"] is False
    assert st_mixed["next_run_at_bj"] is None

    # Positive macOS: uniform multi-weekday Mon..Fri 08:25 -> rule_verified=True & next Monday 08:25!
    plist_file.write_bytes(plistlib.dumps({
        "Label": MACOS_NAV_MORNING_LABEL,
        "ProgramArguments": ["/app/scripts/mino_scheduled_job.sh", "morning"],
        "StartCalendarInterval": [
            {"Weekday": wd, "Hour": 8, "Minute": 25} for wd in (1, 2, 3, 4, 5)
        ],
    }))
    st_uniform = mgr_mac.get_status(persist_state=True)
    assert st_uniform["enabled"] is True
    assert st_uniform["rule_verified"] is True
    assert st_uniform["next_run_at_bj"] == "2026-03-30T08:25:00+08:00"

    # 2. Linux OnCalendar with non-zero seconds (08:25:45) -> rule_verified=False & next_run_at_bj=None!
    _, _, _, _, ok_sec = _parse_systemd_on_calendar("Mon..Fri *-*-* 08:25:45 Asia/Shanghai")
    assert ok_sec is False

    sd_dir = tmp_path / "sd"
    sd_dir.mkdir()
    (sd_dir / LINUX_NAV_SERVICE_UNIT).write_text(
        "[Service]\nExecStart=/app/scripts/mino_scheduled_job.sh morning\n",
        encoding="utf-8",
    )
    (sd_dir / LINUX_NAV_TIMER_UNIT).write_text(
        "[Timer]\nOnCalendar=Mon..Fri *-*-* 08:25:45 Asia/Shanghai\n",
        encoding="utf-8",
    )

    def _lin_active(argv):
        if "is-enabled" in argv:
            return CommandOutput(0, stdout="enabled\n")
        if "is-active" in argv:
            return CommandOutput(0, stdout="active\n")
        return CommandOutput(0)

    be_lin = SystemdUserBackend(systemd_dir=sd_dir, command_runner=_lin_active, host="linux")
    mgr_lin = ScheduleManager(
        backend=be_lin,
        operation_state_store=op_store,
        now_utc_factory=lambda: _bj_utc(2026, 3, 27, 8, 25, 20),
    )
    st_sec = mgr_lin.get_status(persist_state=True)
    assert st_sec["enabled"] is True
    assert st_sec["rule_verified"] is False
    assert st_sec["next_run_at_bj"] is None

    # Positive Linux: zero seconds (08:25:00) -> rule_verified=True & exact next_run!
    _, _, _, _, ok_zero = _parse_systemd_on_calendar("Mon..Fri *-*-* 08:25:00 Asia/Shanghai")
    assert ok_zero is True


# ==============================================================================
# R4 Finding 06 [中]: unknown schedule status with last_error surfaces in healthy overview & history drawer
# ==============================================================================

def test_r4_f06_unknown_schedule_with_last_error_surfaces_in_healthy_overview_and_history_drawer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from src.domain.nav_finality_contract import FINALITY_VERSION

    def _fin(day_s: str, st: str = "final") -> dict[str, Any]:
        return {
            "finality": {
                "version": FINALITY_VERSION,
                "status": st,
                "nav_date": day_s,
                "writer": "init-nav" if st == "initial" else "daily-nav-job",
                "write_reason": "nav_initialization" if st == "initial" else "canonical_daily_nav_job",
                "valuation_as_of": f"{day_s}T16:00:00+08:00",
                "run_id": f"seed:{day_s}",
            },
            "snapshot_persisted": True,
            "snapshot_status": "complete",
        }

    # 1. Pure domain summary check: healthy account + unknown schedule with last_error -> schedule_warning=True & show_alert=True!
    cov_unknown = evaluate_account_nav_coverage(
        account="acct_healthy",
        nav_rows=[
            {"date": "2026-03-19", "nav": 1.0, "details": _fin("2026-03-19", "initial")},
            {"date": "2026-03-20", "nav": 1.0, "details": _fin("2026-03-20", "final")},
            {"date": "2026-03-23", "nav": 1.0, "details": _fin("2026-03-23", "final")},
        ],
        run_date=date(2026, 3, 24),
        now_utc=_bj_utc(2026, 3, 24, 8, 0),
        calendar=BusinessCalendarService.from_static_exchange_calendar(),
        schedule_state={
            "status": "unknown",
            "last_error": "system timer active but companion service unreadable; instance ownership unknown",
        },
    )
    assert cov_unknown["overall_status"] == "healthy"
    assert cov_unknown["issues"] == []
    summary_unknown = summarize_nav_coverage_for_overview(cov_unknown)
    assert summary_unknown["schedule_warning"] is True
    assert summary_unknown["show_alert"] is True
    assert summary_unknown["headline"]

    # Control: healthy account + enabled_healthy schedule -> NO alert!
    cov_ok = evaluate_account_nav_coverage(
        account="acct_healthy",
        nav_rows=[
            {"date": "2026-03-19", "nav": 1.0, "details": _fin("2026-03-19", "initial")},
            {"date": "2026-03-20", "nav": 1.0, "details": _fin("2026-03-20", "final")},
            {"date": "2026-03-23", "nav": 1.0, "details": _fin("2026-03-23", "final")},
        ],
        run_date=date(2026, 3, 24),
        now_utc=_bj_utc(2026, 3, 24, 8, 0),
        calendar=BusinessCalendarService.from_static_exchange_calendar(),
        schedule_state={
            "status": "enabled_healthy",
            "last_error": None,
        },
    )
    summary_ok = summarize_nav_coverage_for_overview(cov_ok)
    assert summary_ok["schedule_warning"] is False
    assert summary_ok["show_alert"] is False

    # 2. End-to-end WebRepository + real Chrome overview alert & history drawer check on healthy account!
    env = _setup_web_and_api_env(tmp_path / "web_r4_06", monkeypatch)
    env["op_store"].upsert_nav_schedule_state(
        status="unknown",
        user_disabled=False,
        backend="systemd_system_readonly",
        unit_id=LINUX_NAV_TIMER_UNIT,
        last_error="system timer active but EnvironmentFile unreadable; instance ownership unknown",
        details={"rule_verified": False, "next_run_at_bj": None},
    )
    port = _find_free_port()
    settings = _make_web_settings(env, port=port)
    repo = WebRepository(
        settings,
        now_utc_factory=lambda: datetime(2026, 3, 24, 0, 0, tzinfo=timezone.utc),
        run_date_factory=lambda: date(2026, 3, 24),
    )
    ov = repo.read("overview", "acct_healthy")
    assert ov["nav_coverage_summary"]["schedule_warning"] is True
    assert ov["nav_coverage_summary"]["show_alert"] is True

    # Real Chrome verification of overview alert bar & history drawer structured anomaly banner
    from tests.test_web_login_ui import CHROME_BINARY
    from src.web.app import create_app
    import subprocess
    import threading
    import time
    import urllib.request
    import uvicorn
    import websockets

    if not CHROME_BINARY.exists():
        pytest.skip("Chrome not available")

    app = create_app(settings, env["auth"], repository=repo)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    base_url = f"http://127.0.0.1:{port}"
    cdp_port = _find_free_port()
    chrome_profile = tmp_path / "chrome_r4_06"
    chrome_profile.mkdir(parents=True, exist_ok=True)
    chrome_proc = subprocess.Popen(
        [
            str(CHROME_BINARY),
            "--headless=new",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--use-mock-keychain",
            "--password-store=basic",
            "--no-proxy-server",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-sync",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1, EXCLUDE [::1]",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={chrome_profile}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(f"{base_url}/login", timeout=1)
                break
            except Exception:
                time.sleep(0.1)

        ws_url = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1.0) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                page_target = next((tg for tg in targets if tg.get("type") == "page" and tg.get("webSocketDebuggerUrl")), None)
                if page_target:
                    ws_url = page_target["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.1)
        assert ws_url is not None, "Chrome CDP failed to start"

        async def _drive():
            msg_id = 0
            async with websockets.connect(ws_url, max_size=8 * 1024 * 1024) as ws:
                async def send_cmd(method: str, params: dict | None = None):
                    nonlocal msg_id
                    msg_id += 1
                    cid = msg_id
                    await ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
                    while True:
                        msg = json.loads(await ws.recv())
                        if msg.get("id") == cid:
                            if "error" in msg:
                                raise RuntimeError(f"CDP {method} error: {msg['error']}")
                            return msg.get("result", {})

                async def eval_js(expr: str):
                    res = await send_cmd("Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True})
                    if "exceptionDetails" in res:
                        raise AssertionError(f"JS exception: {res['exceptionDetails']}")
                    return res.get("result", {}).get("value")

                async def wait_until(expr: str, timeout: float = 8.0):
                    end = time.monotonic() + timeout
                    while time.monotonic() < end:
                        v = await eval_js(expr)
                        if v:
                            return v
                        await asyncio.sleep(0.08)
                    raise AssertionError(f"Timed out waiting for: {expr}")

                await send_cmd("Page.enable")
                await send_cmd("Runtime.enable")
                await send_cmd("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
                await send_cmd("Page.navigate", {"url": f"{base_url}/login"})
                await wait_until("document.readyState === 'complete' && !!document.getElementById('login-form')")
                await eval_js(
                    "(() => { document.getElementById('username').value = 'user'; "
                    "document.getElementById('password').value = 'initial-pw-123'; "
                    "document.getElementById('login-form').requestSubmit(); })()"
                )
                await wait_until("window.location.pathname === '/' && !!document.getElementById('investment-account')")
                # Switch to acct_healthy (0 missing NAV days, schedule_state=unknown with last_error)
                await eval_js(
                    "(() => { const sel = document.getElementById('investment-account'); "
                    "sel.value = 'acct_healthy'; sel.dispatchEvent(new Event('change', { bubbles: true })); })()"
                )
                alert_text = await wait_until(
                    "(() => { const el = document.getElementById('overview-nav-coverage-alert'); "
                    "return (el && !el.hidden) ? document.getElementById('overview-nav-coverage-text').textContent.trim() : ''; })()"
                )
                assert "定时任务" in alert_text or "调度" in alert_text, alert_text

                # Click overview alert -> opens history drawer with structured anomaly banner!
                await eval_js("document.getElementById('overview-go-history').click()")
                banner_text = await wait_until(
                    "(() => { const d = document.getElementById('history-dialog'); "
                    "const b = document.getElementById('history-gap-banner'); "
                    "return (d && d.open && b && !b.hidden && b.classList.contains('is-structured')) ? b.textContent.trim() : ''; })()"
                )
                assert "unknown" in banner_text or "未知" in banner_text or "暂无法确认" in banner_text, banner_text

                # Restore schedule to enabled_healthy -> healthy account MUST hide alert!
                env["op_store"].upsert_nav_schedule_state(
                    status="enabled_healthy",
                    user_disabled=False,
                    backend="launchd",
                    unit_id=MACOS_NAV_MORNING_LABEL,
                    last_error=None,
                    details={
                        "next_run_at_bj": "2026-03-24T08:10:00+08:00",
                        "hour": 8,
                        "minute": 10,
                        "iso_weekdays": [1, 2, 3, 4, 5, 6],
                        "rule_verified": True,
                        "timezone": "Asia/Shanghai",
                    },
                )
                await eval_js(
                    "(() => { document.getElementById('history-close').click(); "
                    "const sel = document.getElementById('investment-account'); "
                    "sel.value = 'acct_gap'; sel.dispatchEvent(new Event('change', { bubbles: true })); })()"
                )
                await wait_until("document.getElementById('investment-account').value === 'acct_gap'")
                await eval_js(
                    "(() => { const sel = document.getElementById('investment-account'); "
                    "sel.value = 'acct_healthy'; sel.dispatchEvent(new Event('change', { bubbles: true })); })()"
                )
                await wait_until("document.getElementById('overview-nav-coverage-alert').hidden === true")

        asyncio.run(_drive())
    finally:
        chrome_proc.terminate()
        try:
            chrome_proc.wait(timeout=5)
        except Exception:
            chrome_proc.kill()
        server.should_exit = True
        t.join(timeout=5)
