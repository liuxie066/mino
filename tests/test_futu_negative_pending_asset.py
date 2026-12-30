"""Regression tests for signed (including negative) Futu pending_asset (Issue #181)."""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
import hashlib
import math
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from src import config
from src.app.account_service import report_value_breakdown
from src.app.daily_nav_job_service import DailyNavJobService
from src.app.futu_balance_sync_service import (
    FutuBalanceSyncService,
    FutuOpenApiBalanceProvider,
    FutuPortfolioSnapshot,
    FutuPositionSnapshot,
)
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.futu_sync_receipt_service import FutuSyncReceiptService
from src.app.futu_sync_reconciler import FutuSyncReconciler
from src.app.manual_holding_service import ManualHoldingError, ManualHoldingService
from src.app.nav_history_receipt_service import NavHistoryReceiptService
from src.app.portfolio_read_service import PortfolioReadService
from src.app.reporting_service import ReportingService
from src.app.valuation_service import ValuationService
from src.domain.nav_calculator import NavCalculator
from src.domain.report.holdings_projection import merge_top_holdings, report_holdings_fields
from src.domain.snapshot_contracts import (
    NormalizedValuationRow,
    NormalizedValuationSnapshot,
)
from src.feishu.repositories.holdings_repository import HoldingsRepository
from src.models import (
    AssetClass,
    AssetType,
    FUTU_PENDING_ASSET_ID,
    Holding,
    Industry,
)
from src.portfolio import PortfolioManager
from src.pricing.fixed import fixed_quote_factory, get_pending_asset_price
from src.service.lynx_http import (
    _lossless_futu_sync_payload,
    _snapshot_sqlite_futu_decimal_rows,
)
from src.storage.sqlite.storage import SqliteStorage
from src.web.repository import WebRepository
from tests.test_web_security import _make_settings


REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEDULED_SCRIPT = (REPO_ROOT / "scripts" / "mino_scheduled_job.sh").resolve()


def _fx_loader():
    return {"USDCNY": 7.0, "HKDCNY": 1.0}, {
        "observed_at_utc": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "sources": {"USDCNY": "test", "HKDCNY": "test"},
        "is_stale": False,
    }


def _acc_fingerprint(acc_id: int) -> str:
    return f"sha256:{hashlib.sha256(str(acc_id).encode()).hexdigest()}"


def _make_portfolio_snapshot(
    *,
    acc_id: int = 1001,
    cash_cny: float = 100.0,
    mmf: float = 120.0,
    market_val: float = 800.0,
    pending_asset: float = -20.0,
    pending_currency: str = "CNH",
    total_assets: float | None = None,
    positions: tuple[FutuPositionSnapshot, ...] | None = None,
    snapshot_id: str = "futu-snap-181",
) -> FutuPortfolioSnapshot:
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    if positions is None:
        positions = (
            FutuPositionSnapshot(
                asset_id="00700",
                asset_name="腾讯控股",
                security_type="STOCK",
                quantity=8.0,
                average_cost=100.0,
                currency="HKD",
                market="HK",
                position_side="LONG",
                raw_code="HK.00700",
                currency_explicit=True,
            ),
        )
    if total_assets is None:
        total_assets = round(cash_cny + mmf + market_val + pending_asset, 4)
    return FutuPortfolioSnapshot(
        cash_by_currency={"CNY": cash_cny, "USD": 0.0, "HKD": 0.0},
        mmf=mmf,
        positions=positions,
        complete_option_markets=frozenset({"HK", "US"}),
        source="futu-openapi",
        account_id=acc_id,
        profile_fingerprint=f"sha256:profile-{acc_id}",
        cash_source_fields=dict(FutuOpenApiBalanceProvider.CASH_COLUMNS),
        cash_present_by_currency={"CNY": True, "USD": True, "HKD": True},
        mmf_source_field="fund_assets",
        mmf_present=True,
        source_snapshot_id=snapshot_id,
        observed_at_utc=now,
        cash_read_started_at=now,
        account_fingerprint=_acc_fingerprint(acc_id),
        trd_env="REAL",
        trd_market="HK",
        refresh_cache=True,
        account_verified=True,
        pagination_complete=True,
        pending_asset=pending_asset,
        pending_asset_currency=pending_currency,
        account_assets={
            "currency": pending_currency,
            "cash": cash_cny,
            "fund_assets": mmf,
            "market_val": market_val,
            "pending_asset": pending_asset,
            "total_assets": total_assets,
        },
    )


def _init_sqlite(tmp_path: Path) -> SqliteStorage:
    storage = SqliteStorage(tmp_path / "portfolio.sqlite3", allow_uninitialized=True)
    storage.initialize()
    return storage


# ========== 1. Provider & Validation Guards ==========


def test_provider_parses_signed_pending_asset_and_preserves_error_guards(monkeypatch):
    provider = FutuOpenApiBalanceProvider(acc_id=1001)

    # Issue #181 synthetic CNH summary: cash 100, securities 800, fund 120, pending -20, total 1000
    row_neg = {
        "currency": "CNH",
        "cash": "100",
        "market_val": "800",
        "fund_assets": "120",
        "pending_asset": "-20",
        "total_assets": "1000",
        "cn_cash": "100",
        "us_cash": "0",
        "hk_cash": "0",
    }
    assert provider._pending_asset_from_row(row_neg) == (-20.0, "CNH")
    assert provider._pending_asset_from_row({**row_neg, "pending_asset": "0"}) == (0.0, "CNH")
    assert provider._pending_asset_from_row({**row_neg, "pending_asset": "-0.00"}) == (0.0, "CNH")
    assert not math.copysign(1.0, provider._pending_asset_from_row({**row_neg, "pending_asset": "-0.00"})[0]) < 0
    assert provider._pending_asset_from_row({**row_neg, "pending_asset": "35.5"}) == (35.5, "CNH")

    # End-to-end fetch_balances with synthetic negative row
    monkeypatch.setattr(provider, "_import_sdk", lambda: object())
    monkeypatch.setattr(provider, "_open_trade_context", lambda sdk: object())
    monkeypatch.setattr(provider, "_verify_account_authority", lambda sdk, ctx: None)
    monkeypatch.setattr(provider, "_close", lambda ctx: None)
    monkeypatch.setattr(provider, "_fetch_accinfo_row", lambda sdk, ctx: dict(row_neg))

    snapshot = provider.fetch_balances()
    assert snapshot.pending_asset == -20.0
    assert snapshot.pending_asset_currency == "CNH"
    assert snapshot.account_assets["pending_asset"] == -20.0
    assert snapshot.account_assets["total_assets"] == 1000.0
    assert FutuBalanceSyncService._public_source_metadata(snapshot)["pending_asset"] == {
        "amount": -20.0,
        "currency": "CNH",
        "scope": "account_aggregate",
    }

    # Missing pending_asset still rejected
    for missing in (None, "", "N/A"):
        with pytest.raises(RuntimeError, match="missing"):
            provider._pending_asset_from_row({**row_neg, "pending_asset": missing})
    row_omitted = {k: v for k, v in row_neg.items() if k != "pending_asset"}
    with pytest.raises(RuntimeError, match="missing"):
        provider._pending_asset_from_row(row_omitted)

    # Non-finite / non-numeric still rejected
    for bad in (float("nan"), float("inf"), float("-inf"), "NaN", "inf", "-inf", "abc"):
        with pytest.raises(RuntimeError, match="invalid"):
            provider._pending_asset_from_row({**row_neg, "pending_asset": bad})

    # Wrong currency still rejected
    for bad_ccy in ("USD", "HKD", ""):
        with pytest.raises(RuntimeError, match="CNH/CNY"):
            provider._pending_asset_from_row({**row_neg, "currency": bad_ccy})


def test_authoritative_position_guard_still_rejects_negative_stock_and_cost():
    bad_stock = _make_portfolio_snapshot(
        pending_asset=-20.0,
        positions=(
            FutuPositionSnapshot(
                asset_id="00700",
                asset_name="腾讯控股",
                security_type="STOCK",
                quantity=-10.0,
                average_cost=100.0,
                currency="HKD",
                market="HK",
                position_side="LONG",
                raw_code="HK.00700",
                currency_explicit=True,
            ),
        ),
    )
    with pytest.raises(ValueError, match="short stock/ETF position"):
        FutuBalanceSyncService._validate_authoritative_positions(bad_stock)

    bad_cost = _make_portfolio_snapshot(
        pending_asset=-20.0,
        positions=(
            FutuPositionSnapshot(
                asset_id="00700",
                asset_name="腾讯控股",
                security_type="STOCK",
                quantity=10.0,
                average_cost=-5.0,
                currency="HKD",
                market="HK",
                position_side="LONG",
                raw_code="HK.00700",
                currency_explicit=True,
            ),
        ),
    )
    with pytest.raises(ValueError, match="average_cost_negative"):
        FutuBalanceSyncService._validate_authoritative_positions(bad_cost)


# ========== 2. Signed Lifecycle, Transitions, Repeat Sync & Reconciliation ==========


def test_signed_pending_sync_transitions_repeat_idempotency_and_lynx_lossless(tmp_path):
    storage = _init_sqlite(tmp_path)
    evidence_store = FutuSyncEvidenceStore(tmp_path / "receipts")

    current_snapshot = {"value": _make_portfolio_snapshot(pending_asset=50.0, snapshot_id="snap-pos")}
    provider = SimpleNamespace(fetch_portfolio=lambda: current_snapshot["value"])
    service = FutuBalanceSyncService(
        storage,
        provider,
        evidence_store=evidence_store,
        reconciler=FutuSyncReconciler(storage, wait=lambda _: None),
        fx_loader=_fx_loader,
    )

    # 1. Positive (+50)
    res_pos = service.sync_portfolio(account="acct_a", dry_run=False, confirm=True)
    assert res_pos["success"] is True
    assert storage.get_holding_fresh(FUTU_PENDING_ASSET_ID, "acct_a", "富途").quantity == 50.0
    assert res_pos["reconciliation"]["datasets"]["pm.pending_asset"]["status"] == "trusted"
    assert res_pos["reconciliation"]["datasets"]["pm.total_assets"]["status"] == "trusted"

    # 2. Switch positive -> negative (-20, issue #181 synthetic totals: 100 + 120 + 800 - 20 = 1000)
    before_rows = _snapshot_sqlite_futu_decimal_rows(storage, "acct_a")
    current_snapshot["value"] = _make_portfolio_snapshot(pending_asset=-20.0, snapshot_id="snap-neg-1")
    res_neg = service.sync_portfolio(account="acct_a", dry_run=False, confirm=True)
    assert res_neg["success"] is True
    assert res_neg["stages"]["pending_asset"]["status"] == "succeeded"
    assert res_neg["reconciliation"]["datasets"]["pm.pending_asset"]["status"] == "trusted"
    total_verdict = res_neg["reconciliation"]["datasets"]["pm.total_assets"]
    assert total_verdict["status"] == "trusted"
    assert total_verdict["calculated"] == "1000.0"
    assert total_verdict["reported"] == "1000.0"
    assert total_verdict["difference"] == "0.0"

    pending_holding = storage.get_holding_fresh(FUTU_PENDING_ASSET_ID, "acct_a", "富途")
    assert pending_holding is not None
    assert pending_holding.quantity == -20.0
    assert pending_holding.exact_quantity == Decimal("-20")
    assert pending_holding.asset_type == AssetType.OTHER
    assert pending_holding.currency == "CNY"
    assert pending_holding.asset_class == AssetClass.ALTERNATIVE

    # Verify Lynx lossless projection preserves signed -20 and delta -70
    after_rows = _snapshot_sqlite_futu_decimal_rows(storage, "acct_a")
    lynx_payload = _lossless_futu_sync_payload(
        res_neg, before_rows=before_rows, after_rows=after_rows,
    )
    assert lynx_payload["source_metadata"]["pending_asset"]["amount"] == "-20"
    assert lynx_payload["source_metadata"]["account_assets"]["pending_asset"] == "-20"
    lynx_pending_item = next(
        item for item in lynx_payload["cash_mmf"]["items"]
        if item["asset_id"] == FUTU_PENDING_ASSET_ID
    )
    assert lynx_pending_item["current"] == "50"
    assert lynx_pending_item["target"] == "-20"
    assert lynx_pending_item["delta"] == "-70"

    # Receipt formatting preserves sign without crashing
    receipt_msg = FutuSyncReceiptService.build_message(res_neg)
    assert "¥-20.00" in receipt_msg

    # 3. Repeated sync with identical -20 is idempotent (no holding write, single row, row_version unchanged)
    pending_row_before = next(
        r for r in storage.holdings.list_holding_decimal_rows(account="acct_a", broker="富途")
        if r["asset_id"] == FUTU_PENDING_ASSET_ID
    )
    replace_calls: list[str] = []
    orig_replace_holding = storage.replace_holding

    def _spy_replace_holding(target):
        replace_calls.append(target.identity.asset_id)
        return orig_replace_holding(target)

    storage.replace_holding = _spy_replace_holding
    try:
        current_snapshot["value"] = _make_portfolio_snapshot(pending_asset=-20.0, snapshot_id="snap-neg-2")
        res_repeat = service.sync_portfolio(account="acct_a", dry_run=False, confirm=True)
    finally:
        storage.replace_holding = orig_replace_holding

    assert res_repeat["success"] is True
    repeat_item = next(
        item for item in res_repeat["cash_mmf"]["items"]
        if item["asset_id"] == FUTU_PENDING_ASSET_ID
    )
    assert repeat_item["updated"] is False
    assert repeat_item["delta"] == 0.0
    assert repeat_item["target"] == -20.0
    assert FUTU_PENDING_ASSET_ID not in replace_calls
    pending_rows = [
        h for h in storage.get_holdings_fresh(account="acct_a", include_empty=True)
        if h.asset_id == FUTU_PENDING_ASSET_ID
    ]
    assert len(pending_rows) == 1
    assert pending_rows[0].quantity == -20.0
    pending_row_after = next(
        r for r in storage.holdings.list_holding_decimal_rows(account="acct_a", broker="富途")
        if r["asset_id"] == FUTU_PENDING_ASSET_ID
    )
    assert pending_row_after["row_version"] == pending_row_before["row_version"]

    # 4. Switch negative -> zero (0)
    current_snapshot["value"] = _make_portfolio_snapshot(pending_asset=0.0, snapshot_id="snap-zero")
    res_zero = service.sync_portfolio(account="acct_a", dry_run=False, confirm=True)
    assert res_zero["success"] is True
    assert storage.get_holding_fresh(FUTU_PENDING_ASSET_ID, "acct_a", "富途").quantity == 0.0

    # 5. Switch zero -> positive (+15) -> tiny negative (-0.001 quantizes cleanly to +0.0, not -0.0)
    current_snapshot["value"] = _make_portfolio_snapshot(pending_asset=15.0, snapshot_id="snap-pos-2")
    assert service.sync_portfolio(account="acct_a", dry_run=False, confirm=True)["success"] is True
    assert storage.get_holding_fresh(FUTU_PENDING_ASSET_ID, "acct_a", "富途").quantity == 15.0

    current_snapshot["value"] = _make_portfolio_snapshot(pending_asset=-0.001, snapshot_id="snap-neg-tiny")
    res_tiny = service.sync_portfolio(account="acct_a", dry_run=False, confirm=True)
    assert res_tiny["success"] is True
    tiny_qty = storage.get_holding_fresh(FUTU_PENDING_ASSET_ID, "acct_a", "富途").quantity
    assert tiny_qty == 0.0
    assert not math.copysign(1.0, tiny_qty) < 0


def test_negative_pending_total_assets_mismatch_fails_closed(tmp_path):
    storage = _init_sqlite(tmp_path)
    evidence_store = FutuSyncEvidenceStore(tmp_path / "receipts")

    # Broker reports 1020 (omitting -20) or 1040 (adding abs(-20)): both MUST fail reconciliation
    for bad_total in (1020.0, 1040.0):
        snap = _make_portfolio_snapshot(pending_asset=-20.0, total_assets=bad_total)
        service = FutuBalanceSyncService(
            storage,
            SimpleNamespace(fetch_portfolio=lambda s=snap: s),
            evidence_store=evidence_store,
            reconciler=FutuSyncReconciler(storage, wait=lambda _: None),
            fx_loader=_fx_loader,
        )
        res = service.sync_portfolio(account="acct_a", dry_run=False, confirm=True)
        assert res["success"] is False
        assert res["reconciliation"]["datasets"]["pm.total_assets"]["status"] == "untrusted"
        assert res["reconciliation"]["datasets"]["pm.total_assets"]["reason_code"] == "FUTU_TOTAL_ASSETS_MISMATCH"


# ========== 3. Storage Readback (SQLite & Feishu) + Unrelated Asset Protection ==========


def test_sqlite_and_feishu_readback_preserve_negative_pending_and_filter_unrelated_negatives(tmp_path):
    # SQLite backend
    storage = _init_sqlite(tmp_path)
    for holding in (
        Holding(
            asset_id=FUTU_PENDING_ASSET_ID, asset_name="富途在途资产", asset_type=AssetType.OTHER,
            account="acct_a", broker="富途", quantity=Decimal("-20"), currency="CNY",
            asset_class=AssetClass.ALTERNATIVE, industry=Industry.OTHER,
        ),
        Holding(
            asset_id="OTHER-NEG", asset_name="异常其他资产", asset_type=AssetType.OTHER,
            account="acct_a", broker="富途", quantity=Decimal("-5"), currency="CNY",
            asset_class=AssetClass.ALTERNATIVE, industry=Industry.OTHER,
        ),
        Holding(
            asset_id="000001", asset_name="异常负股", asset_type=AssetType.A_STOCK,
            account="acct_a", broker="富途", quantity=Decimal("-10"), currency="CNY",
            asset_class=AssetClass.CN_ASSET, industry=Industry.OTHER,
        ),
        Holding(
            asset_id=FUTU_PENDING_ASSET_ID, asset_name="错误币种在途", asset_type=AssetType.OTHER,
            account="acct_a", broker="其他券商", quantity=Decimal("-15"), currency="USD",
            asset_class=AssetClass.ALTERNATIVE, industry=Industry.OTHER,
        ),
    ):
        storage.upsert_holding(holding)

    for rows in (
        storage.get_holdings(account="acct_a", include_empty=False),
        storage.get_holdings_fresh(account="acct_a", include_empty=False),
    ):
        assert [(h.asset_id, h.broker, h.quantity) for h in rows] == [
            (FUTU_PENDING_ASSET_ID, "富途", -20.0),
        ]

    # ManualHoldingService still rejects manual CNY-FUTU-PENDING and negative non-cash/non-option
    manual_svc = ManualHoldingService(storage=storage)
    with pytest.raises(ManualHoldingError):
        manual_svc.create_holding(
            account_id="acct_a",
            broker="中金财富",
            asset_id=FUTU_PENDING_ASSET_ID,
            asset_name="在途",
            asset_type="other",
            quantity="-20",
            currency="CNY",
            dry_run=True,
            confirm=False,
        )
    with pytest.raises(ManualHoldingError):
        manual_svc.create_holding(
            account_id="acct_a",
            broker="中金财富",
            asset_id="OTHER-MANUAL",
            asset_name="其他",
            asset_type="other",
            quantity="-20",
            currency="CNY",
            dry_run=True,
            confirm=False,
        )

    # Feishu backend readback filter parity
    raw_feishu_records = [
        {
            "record_id": "rec_pend_ok",
            "fields": {
                "asset_id": FUTU_PENDING_ASSET_ID, "asset_name": "富途在途资产",
                "asset_type": "other", "account": "acct_a", "broker": "富途",
                "quantity": -20.0, "currency": "CNY",
            },
        },
        {
            "record_id": "rec_other_bad",
            "fields": {
                "asset_id": "OTHER-NEG", "asset_name": "异常其他",
                "asset_type": "other", "account": "acct_a", "broker": "富途",
                "quantity": -5.0, "currency": "CNY",
            },
        },
        {
            "record_id": "rec_pend_usd",
            "fields": {
                "asset_id": FUTU_PENDING_ASSET_ID, "asset_name": "错误币种在途",
                "asset_type": "other", "account": "acct_a", "broker": "其他券商",
                "quantity": -15.0, "currency": "USD",
            },
        },
    ]

    class _FakeFeishuStorage:
        def __init__(self):
            self._holding_fields_cache = {}
            self._holding_id_cache = {}
            self._holdings_index_loaded_all = False
            self._holdings_index_loaded_accounts = set()
            self._holdings_index_cache = {}
            self._holdings_index_loaded = False
            self._local_holdings_index_cache = SimpleNamespace(
                load_all=lambda: {},
                save_all=lambda data: None,
                upsert=lambda *a, **k: None,
                delete=lambda *a, **k: None,
                flush=lambda: None,
            )
            self.client = SimpleNamespace(
                list_records=lambda table, **kw: list(raw_feishu_records),
            )

        def _escape_filter_value(self, value):
            return str(value)

        def _from_feishu_fields(self, fields, table, **kw):
            return dict(fields)

        def _dict_to_holding(self, fields):
            return Holding(**fields)

        def _publish_holding_account_slice(self, account, holdings):
            self._holdings_index_loaded_accounts.add(account)
            for h in holdings:
                self._holding_fields_cache[h.record_id] = h.model_dump()

        def _publish_all_holding_slices(self, holdings):
            self._holdings_index_loaded_all = True
            for h in holdings:
                self._holding_fields_cache[h.record_id] = h.model_dump()

    feishu_repo = HoldingsRepository(_FakeFeishuStorage())
    fresh_rows = feishu_repo.get_holdings_fresh(account="acct_a", include_empty=False)
    cached_rows = feishu_repo.get_holdings(account="acct_a", include_empty=False)
    assert [(h.asset_id, h.broker, h.quantity) for h in fresh_rows] == [
        (FUTU_PENDING_ASSET_ID, "富途", -20.0),
    ]
    assert [(h.asset_id, h.broker, h.quantity) for h in cached_rows] == [
        (FUTU_PENDING_ASSET_ID, "富途", -20.0),
    ]


# ========== 4. Pricing, Valuation, Snapshot, NAV Invariants, Reports & Web ==========


def test_negative_pending_end_to_end_valuation_nav_reports_and_web(tmp_path):
    # Fixed pricing contract
    factory_name, factory_fn = fixed_quote_factory(FUTU_PENDING_ASSET_ID)
    assert factory_name == "futu_pending"
    assert factory_fn is get_pending_asset_price
    quote = factory_fn(FUTU_PENDING_ASSET_ID)
    assert quote["code"] == FUTU_PENDING_ASSET_ID
    assert quote["price"] == 1.0 and quote["cny_price"] == 1.0 and quote["currency"] == "CNY"

    storage = _init_sqlite(tmp_path)
    # Issue #181 synthetic composition: cash=100, stock=800, fund=120, pending=-20 => total=1000
    for h in (
        Holding(
            asset_id="CNY-CASH", asset_name="人民币现金", asset_type=AssetType.CASH,
            account="acct_a", broker="富途", quantity=Decimal("100"), currency="CNY",
            asset_class=AssetClass.CASH, industry=Industry.CASH,
        ),
        Holding(
            asset_id="00700", asset_name="腾讯控股", asset_type=AssetType.HK_STOCK,
            account="acct_a", broker="富途", quantity=Decimal("8"), avg_cost=Decimal("100"),
            currency="HKD", asset_class=AssetClass.HK_ASSET, industry=Industry.TECH,
        ),
        Holding(
            asset_id="110011", asset_name="易方达基金", asset_type=AssetType.OTC_FUND,
            account="acct_a", broker="富途", quantity=Decimal("120"), avg_cost=Decimal("1"),
            currency="CNY", asset_class=AssetClass.CN_ASSET, industry=Industry.OTHER,
        ),
        Holding(
            asset_id=FUTU_PENDING_ASSET_ID, asset_name="富途在途资产", asset_type=AssetType.OTHER,
            account="acct_a", broker="富途", quantity=Decimal("-20"), currency="CNY",
            asset_class=AssetClass.ALTERNATIVE, industry=Industry.OTHER,
        ),
    ):
        storage.upsert_holding(h)

    price_snapshot = {
        "CNY-CASH": {"code": "CNY-CASH", "price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"},
        "00700": {"code": "00700", "price": 100.0, "cny_price": 100.0, "currency": "HKD", "exchange_rate": 1.0, "source": "test"},
        "110011": {"code": "110011", "price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "test"},
        FUTU_PENDING_ASSET_ID: quote,
    }
    val_svc = ValuationService(manager=None, storage=storage, price_fetcher=None)
    # Deliberately omit holdings= so ValuationService reads through storage.get_holdings(include_empty=False)!
    norm = val_svc.calculate_normalized_valuation(
        account="acct_a",
        fetch_prices=False,
        price_snapshot=price_snapshot,
        total_shares=Decimal("1000"),
    )
    assert norm.cash_value == Decimal("100.00")
    assert norm.equity_value == Decimal("800.00")
    assert norm.fund_value == Decimal("120.00")
    assert norm.pending_asset_value == Decimal("-20.00")
    assert norm.non_cash_value == Decimal("900.00")
    assert norm.total_value == Decimal("1000.00")

    valuation = norm.to_portfolio_valuation()
    norm.assert_compatible(valuation)
    assert valuation.total_value_cny == 1000.0
    assert valuation.cash_value_cny == 100.0
    assert valuation.stock_value_cny == 800.0
    assert valuation.fund_value_cny == 120.0
    assert valuation.pending_asset_value_cny == -20.0

    # Compatibility round-trip preserves negative pending exactly once
    replay = NormalizedValuationSnapshot.from_compatibility_projection(valuation)
    assert replay.total_value == Decimal("1000.00")
    assert replay.pending_asset_value == Decimal("-20.00")
    assert replay.cash_value == Decimal("100.00")
    assert replay.equity_value == Decimal("800.00")

    # HoldingSnapshot round-trip preserves negative quantity and market_value_cny
    snap_rows = norm.to_snapshot_rows(as_of="2026-12-25")
    pending_snap = next(r for r in snap_rows if r.asset_id == FUTU_PENDING_ASSET_ID)
    assert pending_snap.quantity == -20.0
    assert pending_snap.market_value_cny == -20.0
    assert pending_snap.price == 1.0 and pending_snap.cny_price == 1.0

    # NAV projection, record, and invariants
    proj = NavCalculator.project_valuation(valuation, normalized_valuation=norm)
    assert proj.total_value == Decimal("1000.00")
    assert proj.cash_value == Decimal("100.00")
    assert proj.non_cash_value == Decimal("900.00")
    assert proj.pending_asset_value == Decimal("-20.00")

    nav_rec = NavCalculator.build_nav_record(
        today=date(2026, 12, 25), account="acct_a", valuation=valuation,
        stock_value=proj.non_cash_value, cash_value=proj.cash_value, total_value=proj.total_value,
        stock_ratio=proj.stock_weight, cash_ratio=proj.cash_weight,
        daily_cash_flow=0, monthly_cash_flow=0, yearly_cash_flow=0, yearly_data={},
        cumulative_cash_flow=0, start_year=2026, shares=proj.total_value, shares_change=0, nav=Decimal("1"),
        month_nav_change=None, year_nav_change=None, cumulative_nav_change=0,
        daily_appreciation=None, month_appreciation=None, year_appreciation=None,
        cumulative_appreciation=0, initial_value=None, first_year_data=None,
    )
    assert nav_rec.details["pending_asset_value_cny"] == -20.0
    assert nav_rec.details["pending_asset_value_cny_exact"] == "-20.00"
    NavCalculator.assert_nav_invariants(nav_record=nav_rec)

    # Reports, holdings projection, distribution, and receipts
    portfolio_stub = SimpleNamespace(
        calculate_valuation=lambda account, **kw: val_svc.calculate_valuation(
            account, fetch_prices=False, price_snapshot=price_snapshot, total_shares=Decimal("1000"),
        ),
    )
    reporting = ReportingService(portfolio_stub, storage)
    read_svc = PortfolioReadService(
        account="acct_a", storage=storage, portfolio=portfolio_stub, reporting_service=reporting,
    )
    snap_payload = read_svc.build_snapshot_from_normalized(
        normalized_valuation=norm, snapshot_time="2026-12-25T08:15:00",
    )

    # Asset distribution
    asset_dist = reporting.get_asset_distribution("acct_a")
    assert asset_dist["现金"] == pytest.approx(0.10)
    assert asset_dist["股票"] == pytest.approx(0.80)
    assert asset_dist["基金"] == pytest.approx(0.12)
    assert asset_dist["富途在途资产"] == pytest.approx(-0.02)

    # Position breakdown (both valuation path and fallback holdings_data path)
    pos_from_val = reporting.build_position(snap_payload)
    assert pos_from_val["total_value"] == 1000.0
    assert pos_from_val["cash_value"] == 100.0
    assert pos_from_val["stock_value"] == 800.0
    assert pos_from_val["fund_value"] == 120.0
    assert pos_from_val["pending_asset_value"] == -20.0
    assert pos_from_val["non_cash_value"] == 900.0

    pos_from_holdings = reporting.build_position({"holdings_data": snap_payload["holdings_data"]})
    assert pos_from_holdings["stock_value"] == 800.0
    assert pos_from_holdings["pending_asset_value"] == -20.0
    assert pos_from_holdings["non_cash_value"] == 900.0

    # Holdings projection & top_holdings (pending NOT merged into CASH+MMF)
    proj_fields = report_holdings_fields(snap_payload["holdings_data"], snap_payload["position_data"])
    assert proj_fields["overview"]["pending_asset_value"] == -20.0
    top_by_code = {row["code"]: row for row in proj_fields["top_holdings"]}
    assert top_by_code["CASH+MMF"]["market_value"] == 100.0
    assert top_by_code[FUTU_PENDING_ASSET_ID]["market_value"] == -20.0
    assert top_by_code[FUTU_PENDING_ASSET_ID]["weight"] == pytest.approx(-0.02)
    assert merge_top_holdings(snap_payload["holdings_data"]["holdings"], 1000.0)[-1]["code"] == FUTU_PENDING_ASSET_ID

    # report_value_breakdown
    breakdown = report_value_breakdown(proj_fields)
    assert breakdown["total_value"] == 1000.0
    assert breakdown["cash_value"] == 100.0
    assert breakdown["stock_value"] == 800.0
    assert breakdown["fund_value"] == 120.0
    assert breakdown["pending_asset_value"] == -20.0
    assert breakdown["non_cash_value"] == 900.0

    # NAV receipt cash (including pending) ratio = (100 - 20) / 1000 = 8.0%
    nav_receipt = NavHistoryReceiptService.build_message({
        "date": "2026-12-25",
        "items": [{
            "account": "acct_a",
            "status": "written",
            "report": {
                "nav": 1.0,
                "total_value": 1000.0,
                "pnl": 0.0,
                "overview": proj_fields["overview"],
            },
        }],
    })
    assert "现金 8.00%" in nav_receipt
    assert "现金含在途资产" in nav_receipt

    # WebRepository (with snapshot persisted)
    storage.write_nav_record(nav_rec, overwrite_existing=True, dry_run=False)
    storage.batch_upsert_holding_snapshots(list(snap_rows), dry_run=False)
    web_settings = _make_settings(tmp_path)
    from dataclasses import replace as _dc_replace
    web_settings = _dc_replace(
        web_settings,
        sqlite_db_path=tmp_path / "portfolio.sqlite3",
        visible_accounts=("acct_a",),
    )
    web_repo = WebRepository(web_settings)
    overview = web_repo.read("overview", "acct_a")
    assert Decimal(overview["latest_nav"]["pending_asset_value"]) == Decimal("-20")
    assert Decimal(overview["latest_nav"]["pending_asset_weight"]) == Decimal("-0.02")
    assert Decimal(overview["latest_nav"]["cash_value"]) == Decimal("100")
    cats = {row["category"]: row for row in overview["allocation_breakdown"]["by_category"]}
    assert Decimal(cats["pending_asset"]["market_value_cny"]) == Decimal("-20")
    assert Decimal(cats["pending_asset"]["weight"]) == Decimal("-0.02")
    assert Decimal(cats["cash_and_mmf"]["market_value_cny"]) == Decimal("100")
    assert all(row["asset_id"] != FUTU_PENDING_ASSET_ID for row in overview["allocation_breakdown"]["top_holdings"])


def test_nav_invariants_allow_negative_pending_when_fund_exceeds_non_cash_and_still_catch_corruption():
    # equity=10, fund=120, pending=-20 => non_cash (stock_value)=110 < fund=120, total=210
    rows = (
        NormalizedValuationRow(
            record_id="r1", account="acct_a", asset_id="CNY-CASH", asset_name="人民币现金",
            asset_type="cash", normalized_type="cash", broker="富途", quantity=Decimal("100"),
            avg_cost=None, currency="CNY", asset_class="现金", industry="现金", tags=(),
            price=Decimal("1"), cny_price=Decimal("1"), market_value_cny=Decimal("100.00"), source="fixed",
        ),
        NormalizedValuationRow(
            record_id="r2", account="acct_a", asset_id="00700", asset_name="腾讯",
            asset_type="hk_stock", normalized_type="stock", broker="富途", quantity=Decimal("1"),
            avg_cost=Decimal("10"), currency="CNY", asset_class="港股资产", industry="互联网", tags=(),
            price=Decimal("10"), cny_price=Decimal("10"), market_value_cny=Decimal("10.00"), source="fixed",
        ),
        NormalizedValuationRow(
            record_id="r3", account="acct_a", asset_id="110011", asset_name="基金",
            asset_type="otc_fund", normalized_type="fund", broker="富途", quantity=Decimal("120"),
            avg_cost=Decimal("1"), currency="CNY", asset_class="中国资产", industry="其他", tags=(),
            price=Decimal("1"), cny_price=Decimal("1"), market_value_cny=Decimal("120.00"), source="fixed",
        ),
        NormalizedValuationRow(
            record_id="r4", account="acct_a", asset_id=FUTU_PENDING_ASSET_ID, asset_name="富途在途资产",
            asset_type="other", normalized_type="other", broker="富途", quantity=Decimal("-20"),
            avg_cost=None, currency="CNY", asset_class="另类资产", industry="其他", tags=(),
            price=Decimal("1"), cny_price=Decimal("1"), market_value_cny=Decimal("-20.00"), source="fixed",
        ),
    )
    norm = NormalizedValuationSnapshot.build(account="acct_a", rows=rows, shares=Decimal("210.00"))
    val = norm.to_portfolio_valuation()
    proj = NavCalculator.project_valuation(val, normalized_valuation=norm)
    assert proj.non_cash_value == Decimal("110.00")
    assert proj.fund_value == Decimal("120.00")
    assert proj.pending_asset_value == Decimal("-20.00")

    rec = NavCalculator.build_nav_record(
        today=date(2026, 12, 25), account="acct_a", valuation=val,
        stock_value=proj.non_cash_value, cash_value=proj.cash_value, total_value=proj.total_value,
        stock_ratio=proj.stock_weight, cash_ratio=proj.cash_weight,
        daily_cash_flow=0, monthly_cash_flow=0, yearly_cash_flow=0, yearly_data={},
        cumulative_cash_flow=0, start_year=2026, shares=proj.total_value, shares_change=0, nav=Decimal("1"),
        month_nav_change=None, year_nav_change=None, cumulative_nav_change=0,
        daily_appreciation=None, month_appreciation=None, year_appreciation=None,
        cumulative_appreciation=0, initial_value=None, first_year_data=None,
    )
    NavCalculator.assert_nav_invariants(nav_record=rec)

    # Corrupt record where fund_value (150) > stock_value - pending_value (110 - (-20) = 130) MUST fail
    corrupt = rec.model_copy(update={"fund_value": Decimal("150.00")})
    with pytest.raises(ValueError, match="fund_value"):
        NavCalculator.assert_nav_invariants(nav_record=corrupt)

    # Corrupt record with positive pending (+130) > stock_value (110) and fund_value (120) MUST fail
    corrupt_pos_pending = rec.model_copy(update={
        "details": {
            **rec.details,
            "pending_asset_value_cny": 130.0,
            "pending_asset_value_cny_exact": "130.00",
        },
    })
    with pytest.raises(ValueError, match="fund_value"):
        NavCalculator.assert_nav_invariants(nav_record=corrupt_pos_pending)

    # Valid record where cash=1000, equity=0, fund=0, pending=-20 => stock_value=-20, total=980
    cash_only_rows = (
        NormalizedValuationRow(
            record_id="r1", account="acct_a", asset_id="CNY-CASH", asset_name="人民币现金",
            asset_type="cash", normalized_type="cash", broker="富途", quantity=Decimal("1000"),
            avg_cost=None, currency="CNY", asset_class="现金", industry="现金", tags=(),
            price=Decimal("1"), cny_price=Decimal("1"), market_value_cny=Decimal("1000.00"), source="fixed",
        ),
        NormalizedValuationRow(
            record_id="r4", account="acct_a", asset_id=FUTU_PENDING_ASSET_ID, asset_name="富途在途资产",
            asset_type="other", normalized_type="other", broker="富途", quantity=Decimal("-20"),
            avg_cost=None, currency="CNY", asset_class="另类资产", industry="其他", tags=(),
            price=Decimal("1"), cny_price=Decimal("1"), market_value_cny=Decimal("-20.00"), source="fixed",
        ),
    )
    norm_cash_only = NormalizedValuationSnapshot.build(account="acct_a", rows=cash_only_rows, shares=Decimal("980.00"))
    val_cash_only = norm_cash_only.to_portfolio_valuation()
    proj_cash_only = NavCalculator.project_valuation(val_cash_only, normalized_valuation=norm_cash_only)
    rec_cash_only = NavCalculator.build_nav_record(
        today=date(2026, 12, 25), account="acct_a", valuation=val_cash_only,
        stock_value=proj_cash_only.non_cash_value, cash_value=proj_cash_only.cash_value,
        total_value=proj_cash_only.total_value, stock_ratio=proj_cash_only.stock_weight,
        cash_ratio=proj_cash_only.cash_weight, daily_cash_flow=0, monthly_cash_flow=0,
        yearly_cash_flow=0, yearly_data={}, cumulative_cash_flow=0, start_year=2026,
        shares=proj_cash_only.total_value, shares_change=0, nav=Decimal("1"),
        month_nav_change=None, year_nav_change=None, cumulative_nav_change=0,
        daily_appreciation=None, month_appreciation=None, year_appreciation=None,
        cumulative_appreciation=0, initial_value=None, first_year_data=None,
    )
    NavCalculator.assert_nav_invariants(nav_record=rec_cash_only)

    # Corrupt negative stock_value (-20) with pending=-20 but fund_value=10 (> 0) MUST fail
    corrupt_neg_stock = rec_cash_only.model_copy(update={"fund_value": Decimal("10.00")})
    with pytest.raises(ValueError, match="fund_value"):
        NavCalculator.assert_nav_invariants(nav_record=corrupt_neg_stock)


# ========== 5. Dual-Account Sync, Batch NAV Startup & Real Error Protection ==========


def test_dual_account_sync_with_negative_pending_starts_and_completes_batch_nav(tmp_path, monkeypatch):
    storage = _init_sqlite(tmp_path)
    receipts_dir = tmp_path / "futu_sync_receipts"
    evidence_store = FutuSyncEvidenceStore(receipts_dir)

    monkeypatch.setattr(config, "peek_data_dir", lambda: tmp_path)
    orig_get = config.get
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: (
            ["acct_neg", "acct_pos"]
            if key == "nav.accounts"
            else {"acct_neg": {}, "acct_pos": {}}
            if key == "futu.profiles"
            else orig_get(key, default)
        ),
    )
    monkeypatch.setattr(config, "get_bool", lambda key, default=False: False if key == "quality.onboarded" else default)

    from src.app import futu_sync_evidence, business_calendar_service
    from zoneinfo import ZoneInfo

    # Set capture timestamp inside the 08:10-09:00 Beijing early NAV window for run_date=2026-12-26 (default nav_date=2026-12-25)
    capture_utc = datetime(2026, 12, 26, 8, 20, tzinfo=ZoneInfo("Asia/Shanghai")).astimezone(UTC).isoformat().replace("+00:00", "Z")
    monkeypatch.setattr(futu_sync_evidence, "bj_today", lambda: date(2026, 12, 26))
    monkeypatch.setattr(
        business_calendar_service.BusinessCalendarService,
        "from_config",
        classmethod(lambda cls: SimpleNamespace(default_nav_date=lambda run_date=None: date(2026, 12, 25))),
    )

    # Sync both accounts: acct_neg has pending=-20 (total 1000), acct_pos has pending=+30 (total 1050)
    from dataclasses import replace as _dc_replace

    snaps = {
        "acct_neg": _dc_replace(
            _make_portfolio_snapshot(
                acc_id=1001, cash_cny=100.0, mmf=120.0, market_val=800.0, pending_asset=-20.0, snapshot_id="snap-neg",
            ),
            observed_at_utc=capture_utc,
            cash_read_started_at=capture_utc,
        ),
        "acct_pos": _dc_replace(
            _make_portfolio_snapshot(
                acc_id=1002, cash_cny=100.0, mmf=120.0, market_val=800.0, pending_asset=30.0, snapshot_id="snap-pos",
            ),
            observed_at_utc=capture_utc,
            cash_read_started_at=capture_utc,
        ),
    }
    for acct, snap in snaps.items():
        sync_svc = FutuBalanceSyncService(
            storage,
            SimpleNamespace(fetch_portfolio=lambda s=snap: s),
            evidence_store=evidence_store,
            reconciler=FutuSyncReconciler(storage, wait=lambda _: None),
            fx_loader=_fx_loader,
        )
        res = sync_svc.sync_portfolio(account=acct, dry_run=False, confirm=True)
        assert res["success"] is True, f"{acct} sync failed: {res}"

    # Stub offline deterministic quotes matching synthetic market_val=800 (8 shares * 100)
    class _OfflinePriceFetcher:
        def fetch_batch(self, codes, **kw):
            out = {}
            for code in codes:
                if code == FUTU_PENDING_ASSET_ID:
                    out[code] = get_pending_asset_price(code)
                elif code in {"CNY-CASH", "CNY-MMF"}:
                    out[code] = {"code": code, "price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"}
                elif code == "00700":
                    out[code] = {
                        "code": "00700", "price": 100.0, "cny_price": 100.0,
                        "currency": "HKD", "exchange_rate": 1.0, "source": "test_offline",
                    }
            return out

    pm = PortfolioManager(storage=storage, price_fetcher=_OfflinePriceFetcher())

    class _FakeCalendar:
        def default_nav_date(self, run_date=None):
            return date(2026, 12, 25)

        def explain(self, target_date):
            return {
                "date": target_date.isoformat(),
                "business_day": True,
                "open_markets": ["CN", "HK"],
                "markets": {"CN": True, "HK": True, "US": False},
            }

    from src.app.holdings_nav_preflight_service import ValidatedHoldingsSnapshot
    from src.app.holdings_reconciliation_service import HoldingsReconciliationEvaluation
    from src.app.holdings_validation import HoldingsValidator

    class _OfflinePreflight:
        def scan_global_orphans(self, **kw):
            return {"success": True, "status": "valid", "orphan_count": 0}

        def prepare_account(self, *, account, **kw):
            raw_records = storage.get_raw_holdings(account=account)
            report = HoldingsValidator().validate(raw_records)
            assert report.blocking_count == 0, report.as_dict()
            evaluation = HoldingsReconciliationEvaluation(
                report=report,
                account=account,
                record_id=None,
                evidence_by_account={},
            )
            validated = ValidatedHoldingsSnapshot.from_evaluation(
                account=account,
                records=raw_records,
                evaluation=evaluation,
                source_fetch_time=datetime.now(UTC),
                source_mode="sqlite",
            )
            return {
                "success": True,
                "status": "valid",
                "account": account,
                "validated_snapshot": validated,
                "holdings_snapshot": validated.provenance(),
                "warnings": [],
            }

    job = DailyNavJobService(
        storage=storage,
        portfolio=pm,
        calendar=_FakeCalendar(),
        holdings_preflight=_OfflinePreflight(),
    )
    job_result = job.run(
        nav_date="2026-12-25",
        accounts=["acct_neg", "acct_pos"],
        dry_run=False,
        confirm=True,
        now_utc=capture_utc,
    )
    assert job_result["success"] is True, [
        (i.get("account"), i.get("status"), i.get("stage"), i.get("error"))
        for i in (job_result.get("items") or [])
    ]
    assert job_result["status"] == "completed"
    by_acct = {item["account"]: item for item in job_result["items"]}
    assert by_acct["acct_neg"]["status"] == "written"
    assert by_acct["acct_pos"]["status"] == "written"

    nav_neg = storage.get_nav_on_date("acct_neg", date(2026, 12, 25))
    nav_pos = storage.get_nav_on_date("acct_pos", date(2026, 12, 25))
    assert nav_neg is not None and nav_pos is not None
    assert nav_neg.total_value == 1000.0
    assert nav_neg.cash_value == 220.0  # CNY-CASH 100 + CNY-MMF 120
    assert nav_neg.stock_value == 780.0  # stock 800 + pending -20
    assert nav_neg.details["pending_asset_value_cny"] == -20.0
    assert nav_neg.details["pending_asset_value_cny_exact"] == "-20.00"

    assert nav_pos.total_value == 1050.0
    assert nav_pos.cash_value == 220.0
    assert nav_pos.stock_value == 830.0  # stock 800 + pending +30
    assert nav_pos.details["pending_asset_value_cny"] == 30.0
    assert nav_pos.details["pending_asset_value_cny_exact"] == "30.00"

    snaps_neg = storage.list_holding_snapshots_fresh(account="acct_neg", as_of="2026-12-25")
    snap_pending_neg = next(s for s in snaps_neg if s.asset_id == FUTU_PENDING_ASSET_ID)
    assert snap_pending_neg.quantity == -20.0
    assert snap_pending_neg.market_value_cny == -20.0


def test_scheduled_morning_job_starts_nav_for_signed_pending_and_blocks_on_real_error(tmp_path):
    """Verify scheduled morning orchestration with real FutuBalanceSyncService execution."""
    calls_log = tmp_path / "calls.log"
    driver = tmp_path / "run_sync_stub.py"
    driver.write_text(
        """#!/usr/bin/env python3
import os, sys
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime, UTC
import hashlib

sys.path.insert(0, os.environ["REPO_ROOT"])
from src.app.futu_balance_sync_service import (
    FutuBalanceSyncService, FutuOpenApiBalanceProvider, FutuPortfolioSnapshot, FutuPositionSnapshot,
)
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.futu_sync_reconciler import FutuSyncReconciler
from src.storage.sqlite.storage import SqliteStorage

mode = os.environ["TEST_SCENARIO"]
account = sys.argv[1]
db_path = Path(os.environ["TEST_DB"])
receipts = Path(os.environ["TEST_RECEIPTS"])
storage = SqliteStorage(db_path, allow_uninitialized=True)
if not db_path.exists():
    storage.initialize()

row = {
    "currency": "CNH",
    "cash": "100",
    "market_val": "800",
    "fund_assets": "120",
    "pending_asset": "-20" if account == "acct_neg" else "30",
    "total_assets": "1000" if account == "acct_neg" else "1050",
    "cn_cash": "100",
    "us_cash": "0",
    "hk_cash": "0",
}
if mode == "real_missing_error" and account == "acct_neg":
    row["pending_asset"] = None

provider = FutuOpenApiBalanceProvider(acc_id=1001 if account == "acct_neg" else 1002)
try:
    pending_amt, pending_ccy = provider._pending_asset_from_row(row)
except Exception as exc:
    print(str(exc), file=sys.stderr)
    sys.exit(1)

now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
acc_id = provider.acc_id
snap = FutuPortfolioSnapshot(
    cash_by_currency={"CNY": 100.0, "USD": 0.0, "HKD": 0.0},
    mmf=120.0,
    positions=(FutuPositionSnapshot(
        asset_id="00700", asset_name="腾讯", security_type="STOCK", quantity=8.0,
        average_cost=100.0, currency="HKD", market="HK", position_side="LONG",
        raw_code="HK.00700", currency_explicit=True,
    ),),
    complete_option_markets=frozenset({"HK", "US"}),
    source="futu-openapi",
    account_id=acc_id,
    profile_fingerprint=f"sha256:p-{acc_id}",
    cash_source_fields=dict(FutuOpenApiBalanceProvider.CASH_COLUMNS),
    cash_present_by_currency={"CNY": True, "USD": True, "HKD": True},
    mmf_source_field="fund_assets",
    mmf_present=True,
    source_snapshot_id=f"snap-{account}",
    observed_at_utc=now,
    cash_read_started_at=now,
    account_fingerprint=f"sha256:{hashlib.sha256(str(acc_id).encode()).hexdigest()}",
    trd_env="REAL",
    trd_market="HK",
    refresh_cache=True,
    account_verified=True,
    pagination_complete=True,
    pending_asset=pending_amt,
    pending_asset_currency=pending_ccy,
    account_assets={
        "currency": "CNH", "cash": 100.0, "fund_assets": 120.0,
        "market_val": 800.0, "pending_asset": pending_amt,
        "total_assets": float(row["total_assets"]),
    },
)
fx = lambda: ({"USDCNY": 7.0, "HKDCNY": 1.0}, {"observed_at_utc": now, "sources": {"USDCNY": "t", "HKDCNY": "t"}, "is_stale": False})
svc = FutuBalanceSyncService(
    storage,
    SimpleNamespace(fetch_portfolio=lambda: snap),
    evidence_store=FutuSyncEvidenceStore(receipts),
    reconciler=FutuSyncReconciler(storage, wait=lambda _: None),
    fx_loader=fx,
)
res = svc.sync_portfolio(account=account, dry_run=False, confirm=True)
sys.exit(0 if res.get("success") else 1)
""",
        encoding="utf-8",
    )

    mino_stub = tmp_path / "mino"
    mino_stub.write_text(
        f"""#!/usr/bin/env bash
set -u
if [[ "$1" == "admin" && "$2" == "config" && "$3" == "scheduled-scope" ]]; then
  printf 'NAV_CONFIGURED=true\\nNAV_ACCOUNTS=acct_neg,acct_pos\\nFUTU_CONFIGURED=true\\nFUTU_ACCOUNTS=acct_neg,acct_pos\\n'
  exit 0
fi
printf '%s\\n' "$*" >> "$CALLS_LOG"
if [[ "$1" == "admin" && "$2" == "audit" && "$3" == "futu" && "$4" == "sync" ]]; then
  acct="$6"
  exec python3 "{driver}" "$acct"
fi
exit 0
""",
        encoding="utf-8",
    )
    mino_stub.chmod(0o755)

    # Scenario 1: acct_neg has valid negative pending_asset=-20 -> BOTH syncs pass -> batch NAV starts!
    env_ok = {
        **os.environ,
        "REPO_ROOT": str(REPO_ROOT),
        "MINO_BIN": str(mino_stub),
        "CALLS_LOG": str(calls_log),
        "TEST_SCENARIO": "negative_pending_ok",
        "TEST_DB": str(tmp_path / "ok.sqlite3"),
        "TEST_RECEIPTS": str(tmp_path / "ok_receipts"),
    }
    res_ok = subprocess.run([str(SCHEDULED_SCRIPT), "morning"], env=env_ok, capture_output=True, text=True, timeout=30)
    assert res_ok.returncode == 0, res_ok.stderr
    calls_ok = calls_log.read_text(encoding="utf-8").splitlines()
    assert calls_ok == [
        "admin audit futu sync --account acct_neg --write --confirm --json --no-service",
        "admin audit futu sync --account acct_pos --write --confirm --json --no-service",
        "admin job daily-job --accounts acct_neg,acct_pos --write --confirm --json --no-service",
    ]

    # Scenario 2: acct_neg has REAL missing pending_asset -> acct_pos still syncs, daily-job continues
    # with MINO_FAILED_FUTU_ACCOUNTS=acct_neg for per-account isolation, and script still exits 1!
    calls_log.unlink()
    env_bad = {
        **env_ok,
        "TEST_SCENARIO": "real_missing_error",
        "TEST_DB": str(tmp_path / "bad.sqlite3"),
        "TEST_RECEIPTS": str(tmp_path / "bad_receipts"),
    }
    res_bad = subprocess.run([str(SCHEDULED_SCRIPT), "morning"], env=env_bad, capture_output=True, text=True, timeout=30)
    assert res_bad.returncode == 1
    assert "Futu pending_asset is missing" in res_bad.stderr
    assert "Futu holdings sync failed for account acct_neg; continuing isolated NAV accounts" in res_bad.stderr
    calls_bad = calls_log.read_text(encoding="utf-8").splitlines()
    assert calls_bad == [
        "admin audit futu sync --account acct_neg --write --confirm --json --no-service",
        "admin audit futu sync --account acct_pos --write --confirm --json --no-service",
        "admin job daily-job --accounts acct_neg,acct_pos --write --confirm --json --no-service",
    ]
