"""Unit & integration tests for V8 historical FX, pending FX backfill, Futu posting, delete-reversal, and auth."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
import pytest

from src.app.cash_flow_api_service import CashFlowApiError, CashFlowApiService
from src.app.cash_flow_effect_service import CashFlowEffectService
from src.app.cash_flow_effect_store import CashFlowEffectStore
from src.app.cash_flow_fx_confirmation import evaluate_cash_flow_fx_confirmation
from src.app.cash_flow_summary_service import CashFlowSummaryService
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.nav_finality import NavWriteContext
from src.app.operation_state_store import OperationStateStore
from src.domain.cash_flow_effect_inputs import (
    detect_futu_posting_anomalies,
    is_futu_other_cashflow_type,
)
from src.models import AssetType
from src.pricing.fx import FxHistoricalRateUnavailableError, FxRateService
from src.storage.sqlite import SqliteStorage, init_sqlite_storage
from src.web.auth import AuthStore


class _FakeResponse:
    def __init__(self, payload=None, *, status_code=200, exc=None):
        self._payload = payload
        self.status_code = status_code
        self._exc = exc

    def raise_for_status(self):
        if self._exc is not None:
            raise self._exc
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, handler):
        self._handler = handler
        self.calls = []

    def get(self, url, timeout=10, headers=None):
        self.calls.append(url)
        return self._handler(url)


class _OfflineCalendar:
    def default_nav_date(self, run_date=None):
        return date(2026, 7, 25)

    def previous_business_day(self, *, before: date):
        return date(2026, 7, 25)

    def is_business_day(self, value: date) -> bool:
        return True

    def explain(self, value: date) -> dict:
        return {"business_day": True, "date": value.isoformat()}


def _setup_env(tmp_path, monkeypatch, *, fx_service=None):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    monkeypatch.setattr("src.config.get_data_dir", lambda: data_dir)
    monkeypatch.setattr(
        "src.config.get",
        lambda key, default=None: (
            "2026-07-01"
            if key == "cash_flow.effects.cutover_date"
            else (
                str(data_dir)
                if key == "data.dir"
                else ({} if key == "futu.profiles" else default)
            )
        ),
    )

    db_path = data_dir / "portfolio.sqlite3"
    assert init_sqlite_storage(cutover_date="2026-07-01", data_dir=data_dir, confirm=True)["success"]
    storage = SqliteStorage(db_path=db_path, data_dir=data_dir)
    with storage.connection_manager.write_transaction() as conn:
        for acct in ("lx", "sy"):
            conn.execute(
                "INSERT INTO accounts(account_id, display_name, account_kind, base_currency, sync_mode, nav_enabled, start_year, status, created_at_utc, updated_at_utc) "
                "VALUES (?, ?, 'standard', 'CNY', 'manual', 1, 2024, 'active', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                (acct, acct.upper()),
            )
            conn.execute(
                "INSERT INTO nav_history(record_id, account, date, total_value, shares, nav, cash_value, stock_value, fund_value, details_json, created_at_utc, updated_at_utc) "
                "VALUES (?, ?, '2026-07-25', '1000.00', '1000.00', '1.000000', '500.00', '500.00', '0.00', ?, '2026-07-25T16:00:00Z', '2026-07-25T16:00:00Z')",
                (
                    f"nav-{acct}-0725",
                    acct,
                    json.dumps({
                        "finality": NavWriteContext(
                            status="final",
                            writer="daily-nav-job",
                            write_reason="canonical_daily_nav_job",
                            nav_date=date(2026, 7, 25),
                            valuation_as_of="2026-07-25T16:00:00+08:00",
                            run_id=f"run-{acct}",
                        ).to_details()
                    }),
                ),
            )

    op_store = OperationStateStore(db_path=data_dir / "mino_operation_state.sqlite3", data_dir=data_dir)
    eff_store = CashFlowEffectStore.initialize(cutover_date=date(2026, 7, 1), db_path=data_dir / "cash_flow_effects.sqlite3")
    eff_svc = CashFlowEffectService(storage=storage, store=eff_store, calendar=_OfflineCalendar())
    evidence = FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts")
    api = CashFlowApiService(
        storage=storage,
        operation_store=op_store,
        effect_store=eff_store,
        effect_service=eff_svc,
        evidence_store=evidence,
        fx_service=fx_service,
    )
    return {
        "data_dir": data_dir,
        "storage": storage,
        "op_store": op_store,
        "eff_store": eff_store,
        "eff_svc": eff_svc,
        "evidence": evidence,
        "api": api,
    }


def test_fx_historical_exact_holiday_prior_and_error_counterexamples(tmp_path):
    cache_file = tmp_path / "rate_cache.json"
    cache_file.write_text(json.dumps({"rates": {"USDCNY": 9.9999, "HKDCNY": 0.9999}, "timestamp": "2026-07-26T08:00:00"}))

    # 1. Exact trading day quote
    sess_exact = _FakeSession(lambda url: _FakeResponse({"rates": {"2026-07-23": {"CNY": 7.21}, "2026-07-24": {"CNY": 7.225}}}))
    svc_exact = FxRateService(sess_exact, cache_file=cache_file, cache_writes=False)
    res = svc_exact.fetch_historical_rate_with_evidence("USD", "2026-07-24", today=date(2026, 7, 26))
    assert res["rate"] == "7.225"
    assert res["flow_date"] == "2026-07-24"
    assert res["quote_date"] == "2026-07-24"
    assert res["used_prior_quote_date"] is False
    assert res["evidence_type"] == "provider"
    assert res["fetched_at"].endswith("Z")

    # 2. Confirmed weekend/holiday -> prior valid quote date (< flow_date)
    res_weekend = svc_exact.fetch_historical_rate_with_evidence("USD", "2026-07-26", today=date(2026, 7, 26))
    assert res_weekend["rate"] == "7.225"
    assert res_weekend["flow_date"] == "2026-07-26"
    assert res_weekend["quote_date"] == "2026-07-24"
    assert res_weekend["used_prior_quote_date"] is True

    # 3. Counterexample: weekday today quote not yet published -> must NOT silently substitute yesterday!
    with pytest.raises(FxHistoricalRateUnavailableError) as exc_unpub:
        svc_exact.fetch_historical_rate_with_evidence("USD", "2026-07-27", today=date(2026, 7, 27))
    assert exc_unpub.value.reason == "quote_not_published_yet"

    # 3b. DR-02 counterexample: past weekday (Mon 07-27) queried on Tue 07-28 when provider still only has Fri 07-24
    #     (NO later quote date > 07-27 observed!) -> MUST raise quote_not_published_yet, NOT lock Fri rate as holiday!
    with pytest.raises(FxHistoricalRateUnavailableError) as exc_lag:
        svc_exact.fetch_historical_rate_with_evidence("USD", "2026-07-27", today=date(2026, 7, 28))
    assert exc_lag.value.reason == "quote_not_published_yet"

    # 3c. DR-02 positive: confirmed holiday (Mon 07-27 skipped while Tue 07-28 quote IS published) -> falls back to Fri 07-24!
    sess_holiday = _FakeSession(lambda url: _FakeResponse({
        "rates": {"2026-07-24": {"CNY": 7.225}, "2026-07-28": {"CNY": 7.24}}
    }))
    svc_holiday = FxRateService(sess_holiday, cache_file=cache_file, cache_writes=False)
    res_hol = svc_holiday.fetch_historical_rate_with_evidence("USD", "2026-07-27", today=date(2026, 7, 28))
    assert res_hol["rate"] == "7.225"
    assert res_hol["flow_date"] == "2026-07-27"
    assert res_hol["quote_date"] == "2026-07-24"
    assert res_hol["used_prior_quote_date"] is True

    # 4. Counterexample: provider HTTP 500/timeout -> NEVER treated as holiday, NEVER uses stale rate_cache.json!
    sess_fail = _FakeSession(lambda url: _FakeResponse(status_code=503))
    svc_fail = FxRateService(sess_fail, cache_file=cache_file, cache_writes=False)
    with pytest.raises(FxHistoricalRateUnavailableError) as exc_fail:
        svc_fail.fetch_historical_rate_with_evidence("USD", "2026-07-26", max_retries=1, today=date(2026, 7, 26))
    assert exc_fail.value.reason == "provider_error"

    # 5. Counterexample: future date rejected
    with pytest.raises(FxHistoricalRateUnavailableError) as exc_future:
        svc_exact.fetch_historical_rate_with_evidence("USD", "2026-07-28", today=date(2026, 7, 26))
    assert exc_future.value.reason == "future_date"


def test_fx_confirmation_allows_bound_prior_quote_date_and_rejects_unbound():
    row = {
        "record_id": "cf_1",
        "flow_date": "2026-07-26",
        "generated_fingerprint": "fp1",
        "exchange_rate": "7.225",
        "cny_amount": "722.50",
    }
    valid_prior = {
        "confirmation_id": "c1",
        "record_id": "cf_1",
        "source_hash": "fp1",
        "exchange_rate": "7.225",
        "cny_amount": "722.50",
        "exchange_rate_date": "2026-07-24",
        "exchange_rate_source": "ecb_frankfurter_app",
        "exchange_rate_evidence_type": "provider",
        "confirmation": {
            "flow_date": "2026-07-26",
            "quote_date": "2026-07-24",
            "fetched_at": "2026-07-26T09:00:00Z",
            "used_prior_quote_date": True,
        },
    }
    assert evaluate_cash_flow_fx_confirmation(row, valid_prior)["valid"] is True

    # Counterexample: manual_supplement cannot use mismatched rate_date != flow_date
    manual_mismatch = {**valid_prior, "exchange_rate_evidence_type": "manual_supplement"}
    res_bad = evaluate_cash_flow_fx_confirmation(row, manual_mismatch)
    assert res_bad["valid"] is False
    assert res_bad["mismatch_field"] == "exchange_rate_date"


def test_auto_fx_pending_nav_pause_reuse_recheck_and_concurrent_backfill(tmp_path, monkeypatch):
    class _ToggleFx:
        def __init__(self):
            self.fail = True
            self.calls = []
            self.rates = {("USD", "2026-07-26"): ("7.20", "2026-07-24", True), ("USD", "2026-07-27"): ("7.25", "2026-07-27", False)}

        def fetch_historical_rate_with_evidence(self, currency, flow_date, **_kw):
            key = (str(currency).upper(), str(flow_date)[:10])
            self.calls.append(key)
            if self.fail:
                raise FxHistoricalRateUnavailableError("offline", reason="provider_error")
            rate, qd, prior = self.rates[key]
            return {
                "currency": key[0],
                "rate": rate,
                "flow_date": key[1],
                "quote_date": qd,
                "fetched_at": "2026-07-26T10:00:00Z",
                "source": "ecb_frankfurter_app",
                "evidence_type": "provider",
                "used_prior_quote_date": prior,
            }

    fx = _ToggleFx()
    env = _setup_env(tmp_path, monkeypatch, fx_service=fx)
    api = env["api"]
    storage = env["storage"]
    summary_svc = CashFlowSummaryService(storage=storage, operation_state_store=env["op_store"])

    # 1. Create USD when provider fails -> saves original currency, exchange_rate/cny_amount NULL, pauses NAV for lx ONLY!
    created = api.create_cash_flow(
        account="lx",
        broker="中金财富",
        flow_date="2026-07-26",
        amount="100.00",
        currency="USD",
        client_request_id="req-pending-fx-1",
        dry_run=False,
        confirm=True,
        auto_fx=True,
    )
    assert created["fx_status"] == "pending_fx"
    rid = created["record_id"]
    with storage.connection_manager.read_connection() as conn:
        row = conn.execute("SELECT * FROM cash_flow WHERE record_id=?", (rid,)).fetchone()
    assert row["exchange_rate"] is None and row["cny_amount"] is None

    # Account lx NAV dataset is blocked; sibling account sy is NOT blocked!
    ds_lx = summary_svc.build_dataset(account="lx", nav_date=date(2026, 7, 26), run_id="r-lx", start_year=2024)
    assert ds_lx.blockers, "lx must be blocked while FX is pending"
    ds_sy = summary_svc.build_dataset(account="sy", nav_date=date(2026, 7, 26), run_id="r-sy", start_year=2024)
    assert not ds_sy.blockers, "sibling account sy must not be blocked by lx pending FX"

    # 2. Provider recovers -> reconcile_pending_fx backfills rate + CNY + FX confirmation (bound to prior quote date 07-24)
    fx.fail = False
    rec = api.reconcile_pending_fx(account="lx")
    assert rec["backfilled"] == 1
    with storage.connection_manager.read_connection() as conn:
        row = conn.execute("SELECT * FROM cash_flow WHERE record_id=?", (rid,)).fetchone()
    assert Decimal(row["exchange_rate"]) == Decimal("7.20")
    assert Decimal(row["cny_amount"]) == Decimal("720.00")

    # NAV dataset for lx now passes FX confirmation (prior quote date bound)!
    ds_lx_after = summary_svc.build_dataset(account="lx", nav_date=date(2026, 7, 26), run_id="r-lx-2", start_year=2024)
    assert not ds_lx_after.blockers

    # 3. Edit same date + currency (remark/amount only) -> reuses existing FX evidence WITHOUT calling provider!
    calls_before = len(fx.calls)
    upd_same = api.update_cash_flow(
        rid,
        account="lx",
        expected_updated_at_utc=row["updated_at_utc"],
        broker="中金财富",
        flow_date="2026-07-26",
        amount="200.00",
        currency="USD",
        remark="same day edit",
        auto_fx=True,
    )
    assert upd_same["fx_status"] == "resolved"
    assert len(fx.calls) == calls_before  # Reused!
    assert Decimal(upd_same["cash_flow"]["cny_amount"]) == Decimal("1440.00")

    # 4. Edit changing flow_date -> forces fresh historical FX check!
    upd_date = api.update_cash_flow(
        rid,
        account="lx",
        expected_updated_at_utc=upd_same["cash_flow"]["updated_at_utc"],
        broker="中金财富",
        flow_date="2026-07-27",
        amount="200.00",
        currency="USD",
        remark="new date",
        auto_fx=True,
    )
    assert len(fx.calls) == calls_before + 1
    assert Decimal(upd_date["cash_flow"]["exchange_rate"]) == Decimal("7.25")
    assert Decimal(upd_date["cash_flow"]["cny_amount"]) == Decimal("1450.00")

    # 5. Concurrent delete during reconcile_pending_fx -> NEVER resurrects deleted row!
    fx.fail = True
    c2 = api.create_cash_flow(
        account="lx",
        broker="中金财富",
        flow_date="2026-07-26",
        amount="50.00",
        currency="USD",
        client_request_id="req-pending-fx-del",
        dry_run=False,
        confirm=True,
        auto_fx=True,
    )
    rid2 = c2["record_id"]

    class _DeleteMidFlightFx:
        def fetch_historical_rate_with_evidence(self, currency, flow_date, **_kw):
            with storage.connection_manager.write_transaction() as conn:
                conn.execute("DELETE FROM cash_flow WHERE record_id=?", (rid2,))
            return {
                "currency": "USD", "rate": "7.20", "flow_date": "2026-07-26", "quote_date": "2026-07-24",
                "fetched_at": "2026-07-26T10:00:00Z", "source": "ecb_frankfurter_app",
                "evidence_type": "provider", "used_prior_quote_date": True,
            }

    api._fx_service = _DeleteMidFlightFx()
    rec_del = api.reconcile_pending_fx(account="lx")
    assert rec_del["skipped_deleted"] == 1
    with storage.connection_manager.read_connection() as conn:
        assert conn.execute("SELECT 1 FROM cash_flow WHERE record_id=?", (rid2,)).fetchone() is None


def test_futu_routine_posted_date_anomaly_voucher_and_other_cashflow_guard(tmp_path, monkeypatch):
    env = _setup_env(tmp_path, monkeypatch)
    api = env["api"]
    storage = env["storage"]
    evidence = env["evidence"]

    # Counterexample: Futu cashflow_type == "其他" is NEVER treated as external deposit/withdraw
    assert is_futu_other_cashflow_type("其他") is True
    assert is_futu_other_cashflow_type("其它") is True
    assert is_futu_other_cashflow_type("other") is True
    assert is_futu_other_cashflow_type("现金存入") is False
    with pytest.raises(ValueError, match="其他"):
        CashFlowEffectService._normalize_futu_posting_input({
            "posted_date": "2026-07-26",
            "arrival_confirmed": True,
            "cashflow_type": "其他",
        })

    # Seed Futu managed account + verified sync on SAME day (2026-07-26) first
    evidence.save_cash_write("lx", {
        "status": "verified",
        "snapshot_id": "sync-same-day",
        "cash_read_started_at": "2026-07-26T18:00:00+08:00",
        "observed_at_utc": "2026-07-26T10:00:05Z",
    })
    storage.holdings.create_holding_decimal(
        account="lx", broker="富途", asset_id="CNY-CASH", asset_name="人民币现金",
        asset_type=AssetType.CASH, quantity="500.00", currency="CNY", data_source="futu_sync",
    )
    monkeypatch.setattr("src.app.cash_flow_effect_service.bj_today", lambda: date(2026, 7, 27))

    cf = api.create_cash_flow(
        account="lx", broker="富途", flow_date="2026-07-26", amount="100.00", currency="CNY",
        client_request_id="req-futu-routine-1", dry_run=False, confirm=True,
    )
    eff_id = cf["effect"]["effect_id"]

    # Routine date-only fails when sync is NOT strictly after posted_date (same day sync!)
    with pytest.raises(ValueError, match="after the posting date"):
        api.preview_effect(eff_id, futu_posting={"posted_date": "2026-07-26", "arrival_confirmed": True})

    # Next-day verified balance sync (2026-07-27 > 2026-07-26) -> routine date-only succeeds WITHOUT voucher or HH:MM:SS!
    evidence.save_cash_write("lx", {
        "status": "verified",
        "snapshot_id": "sync-next-day",
        "cash_read_started_at": "2026-07-27T08:30:00+08:00",
        "observed_at_utc": "2026-07-27T00:30:05Z",
    })
    prev = api.preview_effect(eff_id, futu_posting={"posted_date": "2026-07-26", "arrival_confirmed": True})
    assert prev["target_source"] == "futu_posting_record_only"
    assert prev["futu_posting"]["reference"] is None
    assert "posted_at" not in prev["futu_posting"]
    conf = api.confirm_effect(
        eff_id,
        preview_hash=prev["preview_hash"],
        confirm=True,
        futu_posting={"posted_date": "2026-07-26", "arrival_confirmed": True},
    )
    assert conf["effect"]["state"] == "record_only"
    # Futu CNY-CASH MUST remain untouched (500.00, zero delta!)
    assert storage.holdings.find_holding_decimal_row(account="lx", broker="富途", asset_id="CNY-CASH")["quantity"] == Decimal("500")

    # Anomaly: suspected duplicate (same amount on adjacent date 2026-07-27) MUST require explicit voucher reference!
    cf2 = api.create_cash_flow(
        account="lx", broker="富途", flow_date="2026-07-27", amount="100.00", currency="CNY",
        client_request_id="req-futu-dup-2", dry_run=False, confirm=True,
    )
    evidence.save_cash_write("lx", {
        "status": "verified",
        "snapshot_id": "sync-day-28",
        "cash_read_started_at": "2026-07-28T08:30:00+08:00",
        "observed_at_utc": "2026-07-28T00:30:05Z",
    })
    with pytest.raises(ValueError, match="voucher reference"):
        api.preview_effect(cf2["effect"]["effect_id"], futu_posting={"posted_date": "2026-07-27", "arrival_confirmed": True})
    prev2 = api.preview_effect(
        cf2["effect"]["effect_id"],
        futu_posting={"posted_date": "2026-07-27", "arrival_confirmed": True, "reference": "FT-ANOM-001"},
    )
    conf2 = api.confirm_effect(
        cf2["effect"]["effect_id"],
        preview_hash=prev2["preview_hash"],
        confirm=True,
        futu_posting={"posted_date": "2026-07-27", "arrival_confirmed": True, "reference": "FT-ANOM-001"},
    )
    assert conf2["effect"]["confirmation"]["futu_posting"]["reference"] == "FT-ANOM-001"
    assert detect_futu_posting_anomalies(
        {"account": "lx", "record_id": "r-old", "broker": "富途", "currency": "CNY", "flow_date": "2026-07-01", "signed_amount": "50"},
        [],
        today=date(2026, 7, 27),
    ) == ["historical_backfill"]


def test_unified_delete_preview_reversal_and_multidevice_password_revocation(tmp_path, monkeypatch):
    env = _setup_env(tmp_path, monkeypatch)
    api = env["api"]
    storage = env["storage"]
    storage.holdings.create_holding_decimal(
        account="lx", broker="中金财富", asset_id="CNY-CASH", asset_name="人民币现金",
        asset_type=AssetType.CASH, quantity="100.00", currency="CNY", data_source="manual",
    )

    cf = api.create_cash_flow(
        account="lx", broker="中金财富", flow_date="2026-07-26", amount="50.00", currency="CNY",
        client_request_id="req-del-rev-1", dry_run=False, confirm=True,
    )
    p = api.preview_effect(cf["effect"]["effect_id"], external_action="apply_delta")
    api.confirm_effect(cf["effect"]["effect_id"], preview_hash=p["preview_hash"], confirm=True, external_action="apply_delta")
    assert storage.holdings.find_holding_decimal_row(account="lx", broker="中金财富", asset_id="CNY-CASH")["quantity"] == Decimal("150")

    # Preview delete shows requires_reversal_choice=True and exact 150 -> 100 reversal!
    dp = api.preview_delete_cash_flow(cf["record_id"], account="lx", external_action="apply_delta")
    assert dp["requires_reversal_choice"] is True
    assert dp["target_rows"][0]["before"]["quantity"] == "150"
    assert dp["target_rows"][0]["target_quantity"] == "100"

    # One-call delete + reversal reverses balance back to 100 and leaves zero unresolved effects!
    del_res = api.delete_cash_flow(
        cf["record_id"],
        account="lx",
        expected_updated_at_utc=dp["updated_at_utc"],
        confirm=True,
        reversal_action="apply_delta",
        auto_close_delete_effect=True,
    )
    assert del_res["status_code"] == 200
    assert del_res["reversal_status"] == "completed"
    assert storage.holdings.find_holding_decimal_row(account="lx", broker="中金财富", asset_id="CNY-CASH")["quantity"] == Decimal("100")

    # Unapplied cash flow delete never reverses balance
    cf_unapplied = api.create_cash_flow(
        account="lx", broker="中金财富", flow_date="2026-07-26", amount="30.00", currency="CNY",
        client_request_id="req-del-unapplied", dry_run=False, confirm=True,
    )
    dp2 = api.preview_delete_cash_flow(cf_unapplied["record_id"], account="lx")
    assert dp2["requires_reversal_choice"] is False
    del_res2 = api.delete_cash_flow(
        cf_unapplied["record_id"],
        account="lx",
        expected_updated_at_utc=dp2["updated_at_utc"],
        confirm=True,
        auto_close_delete_effect=True,
    )
    assert del_res2["reversal_status"] == "completed"
    assert storage.holdings.find_holding_decimal_row(account="lx", broker="中金财富", asset_id="CNY-CASH")["quantity"] == Decimal("100")

    # Multi-device session revocation on password change
    auth = AuthStore.initialize(tmp_path / "auth_state" / "auth" / "auth.sqlite3", "pw-old-1", username="user")
    dev_a = auth.login("user", "pw-old-1")
    dev_b = auth.login("user", "pw-old-1")
    assert auth.session(dev_a) is not None and auth.session(dev_b) is not None
    auth.change_password(dev_a, "pw-old-1", "pw-new-2")
    assert auth.session(dev_a) is None
    assert auth.session(dev_b) is None


def test_r1_fixes_delete_already_reflected_v1_v2_archive_idempotency_and_sync_status(tmp_path, monkeypatch):
    import time
    from src.app.sync_status_service import SyncStatusService

    class _ToggleFx:
        def __init__(self):
            self.fail = True
            self.source = "ecb_frankfurter_app"

        def fetch_historical_rate_with_evidence(self, currency, flow_date, **_kw):
            if self.fail:
                raise FxHistoricalRateUnavailableError("offline", reason="provider_error")
            return {
                "currency": str(currency).upper(),
                "rate": "7.20",
                "flow_date": str(flow_date)[:10],
                "quote_date": "2026-07-24",
                "fetched_at": "2026-07-26T10:00:00Z",
                "source": self.source,
                "evidence_type": "provider",
                "used_prior_quote_date": True,
            }

    fx = _ToggleFx()
    env = _setup_env(tmp_path, monkeypatch, fx_service=fx)
    api = env["api"]
    storage = env["storage"]
    storage.holdings.create_holding_decimal(
        account="lx", broker="中金财富", asset_id="CNY-CASH", asset_name="人民币现金",
        asset_type=AssetType.CASH, quantity="1000.00", currency="CNY", data_source="manual",
    )

    # DR-01 Scenario A: deleting an already_reflected cash flow NEVER offers or executes manual reversal!
    cf_ref = api.create_cash_flow(
        account="lx", broker="中金财富", flow_date="2026-07-26", amount="200.00", currency="CNY",
        client_request_id="req-dr01-reflected", dry_run=False, confirm=True,
    )
    p_ref = api.preview_effect(cf_ref["effect"]["effect_id"], external_action="already_reflected")
    api.confirm_effect(cf_ref["effect"]["effect_id"], preview_hash=p_ref["preview_hash"], confirm=True, external_action="already_reflected")
    assert storage.holdings.find_holding_decimal_row(account="lx", broker="中金财富", asset_id="CNY-CASH")["quantity"] == Decimal("1000")

    dp_ref = api.preview_delete_cash_flow(cf_ref["record_id"], account="lx")
    assert dp_ref["requires_reversal_choice"] is False
    assert dp_ref["mode"] == "record_only"
    del_ref = api.delete_cash_flow(
        cf_ref["record_id"], account="lx", expected_updated_at_utc=dp_ref["updated_at_utc"],
        confirm=True, auto_close_delete_effect=True,
    )
    assert del_ref["status_code"] == 200 and del_ref["reversal_status"] == "completed"
    assert storage.holdings.find_holding_decimal_row(account="lx", broker="中金财富", asset_id="CNY-CASH")["quantity"] == Decimal("1000")

    # DR-01 Scenario B: v1 applied (+300 -> 1300) -> v2 edited to +350 (pending) -> delete MUST reverse v1 (+300 -> 1000)!
    cf_v1 = api.create_cash_flow(
        account="lx", broker="中金财富", flow_date="2026-07-26", amount="300.00", currency="CNY",
        client_request_id="req-dr01-v1v2", dry_run=False, confirm=True,
    )
    p_v1 = api.preview_effect(cf_v1["effect"]["effect_id"], external_action="apply_delta")
    api.confirm_effect(cf_v1["effect"]["effect_id"], preview_hash=p_v1["preview_hash"], confirm=True, external_action="apply_delta")
    assert storage.holdings.find_holding_decimal_row(account="lx", broker="中金财富", asset_id="CNY-CASH")["quantity"] == Decimal("1300")

    with storage.connection_manager.read_connection() as conn:
        u1 = conn.execute("SELECT updated_at_utc FROM cash_flow WHERE record_id=?", (cf_v1["record_id"],)).fetchone()["updated_at_utc"]
    upd_v2 = api.update_cash_flow(
        cf_v1["record_id"], account="lx", expected_updated_at_utc=u1,
        broker="中金财富", flow_date="2026-07-26", amount="350.00", currency="CNY",
    )
    dp_v2 = api.preview_delete_cash_flow(cf_v1["record_id"], account="lx", external_action="apply_delta")
    assert dp_v2["requires_reversal_choice"] is True
    assert dp_v2["target_rows"][0]["before"]["quantity"] == "1300"
    assert dp_v2["target_rows"][0]["target_quantity"] == "1000"
    del_v2 = api.delete_cash_flow(
        cf_v1["record_id"], account="lx", expected_updated_at_utc=upd_v2["cash_flow"]["updated_at_utc"],
        confirm=True, reversal_action="apply_delta", auto_close_delete_effect=True,
    )
    assert del_v2["status_code"] == 200 and del_v2["reversal_status"] == "completed"
    assert storage.holdings.find_holding_decimal_row(account="lx", broker="中金财富", asset_id="CNY-CASH")["quantity"] == Decimal("1000")

    # DR-12 + DR-11: auto_fx pending -> FX recovers -> idempotent replay does NOT 409; SyncStatusService sees FX_RATE_PENDING
    c_pend = api.create_cash_flow(
        account="lx", broker="中金财富", flow_date="2026-07-26", amount="50.00", currency="USD",
        client_request_id="req-dr12-idem-fx", dry_run=False, confirm=True, auto_fx=True,
    )
    assert c_pend["fx_status"] == "pending_fx"
    sync_svc = SyncStatusService(storage=storage, operation_store=env["op_store"], calendar=_OfflineCalendar())
    gaps = sync_svc._foreign_fx_gaps_for_account("lx", env["op_store"])
    assert any(g["code"] == "FX_RATE_PENDING" and (g.get("details") or {}).get("record_id") == c_pend["record_id"] and g["severity"] == "blocker" for g in gaps)

    status = sync_svc.get_status()
    assert next(a for a in status["accounts"] if a["account_id"] == "lx")["valuation_freshness"] == "blocked"
    assert any(g["code"] == "FX_RATE_PENDING" for g in status["blockers"])

    fx.fail = False
    fx.source = "ecb_frankfurter_dev"
    replayed = api.create_cash_flow(
        account="lx", broker="中金财富", flow_date="2026-07-26", amount="50.00", currency="USD",
        client_request_id="req-dr12-idem-fx", dry_run=False, confirm=True, auto_fx=True,
    )
    assert replayed["replayed"] is True and replayed["record_id"] == c_pend["record_id"]

    # DR-12 deadline guard on reconcile_pending_fx
    rec_to = api.reconcile_pending_fx(account="lx", deadline_monotonic=time.monotonic() - 1.0)
    assert rec_to["timed_out"] is True and rec_to["still_pending"] >= 1

    # DR-11 run_scan=False keeps discovery for subsequent enqueue_receipts=True scan
    rec_noscan = api.reconcile_pending_fx(account="lx", run_scan=False)
    assert rec_noscan["backfilled"] == 1
    scan_res = env["eff_svc"].scan(account="lx", enqueue_receipts=True)
    assert scan_res["added"] >= 1

    # DR-05: archived account rejected by reconcile_pending_fx(account=...) and skipped by global scan
    fx.fail = True
    c_arch = api.create_cash_flow(
        account="sy", broker="中金财富", flow_date="2026-07-26", amount="25.00", currency="USD",
        client_request_id="req-dr05-arch", dry_run=False, confirm=True, auto_fx=True,
    )
    with storage.connection_manager.write_transaction() as conn:
        conn.execute("UPDATE accounts SET status='archived' WHERE account_id='sy'")
    fx.fail = False
    with pytest.raises(CashFlowApiError) as exc_arch:
        api.reconcile_pending_fx(account="sy")
    assert exc_arch.value.status_code == 409 and exc_arch.value.code == "ACCOUNT_ARCHIVED"
    rec_global = api.reconcile_pending_fx()
    assert rec_global["backfilled"] == 0
    with storage.connection_manager.read_connection() as conn:
        arch_row = conn.execute("SELECT exchange_rate FROM cash_flow WHERE record_id=?", (c_arch["record_id"],)).fetchone()
    assert arch_row["exchange_rate"] is None
