"""Regression tests for Plan A: unified offline static 3-market exchange calendar.

Verifies:
1. 2027-01-02 08:25 CST (New Year holiday 2027-01-01 closed in CN/HK/US) keeps
   2026-12-31 NAV fresh/trusted even when legacy 2026 calendar.holidays / nav.holidays
   remain in config.yaml.
2. 2026-10-02 08:25 CST (2026-10-01 closed in CN/HK but US open) is NEVER falsely
   exempted by legacy calendar.holidays / nav.holidays; reports NAV_EVIDENCE_STALE.
3. Out-of-coverage dates (2028-01-04 08:25 CST, beyond 2024-2027) fail closed across
   evaluate_nav_freshness, PMQualityService, IncidentService, quality status/check,
   and performance nav/return/drawdown/attribution with calendar_verified=False and
   zero unhandled exceptions.
4. Zero OpenD calls across all offline read paths.
5. Smooth upgrade compatibility when legacy calendar.holidays / nav.holidays sections
   exist in config.yaml (config doctor, quality status/check, DailyNavJobService).
6. Legacy holiday helpers and nav.holidays operator config key are removed.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from src import config
from src.app.business_calendar_service import BusinessCalendarService
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.incident_service import IncidentService
from src.app.nav_finality import NavWriteContext
from src.app.performance_query_service import PerformanceQueryService
from src.app.quality.artifact import QualityArtifactStore
from src.app.quality.nav_freshness import (
    evaluate_nav_freshness,
    load_offline_nav_calendar,
)
from src.app.quality.service import PMQualityService
from src.cli.main import main as cli_main
from src.cli.runtime import build_offline_calendar
from src.models import AssetType, NAVHistory
from src.service.application import PortfolioService
from src.storage.sqlite import SqliteStorage


@pytest.fixture(autouse=True)
def _restore_config_cache():
    yield
    config.reload_config()


def _forbid_opend_calendar(monkeypatch) -> list[str]:
    calls: list[str] = []

    def _fail_days(cls, day):
        calls.append(f"_futu_market_days:{day}")
        raise AssertionError("offline static calendar path must NEVER call OpenD")

    def _fail_window(cls, start, end, *, markets=None):
        calls.append(f"_futu_market_days_window:{start}..{end}")
        raise AssertionError("offline static calendar path must NEVER call OpenD")

    monkeypatch.setattr(BusinessCalendarService, "_futu_market_days", classmethod(_fail_days))
    monkeypatch.setattr(
        BusinessCalendarService,
        "_futu_market_days_window",
        classmethod(_fail_window),
    )
    for sdk_name in ("futu", "moomoo"):
        try:
            sdk_mod = importlib.import_module(sdk_name)
        except ImportError:
            sdk_mod = None
        if sdk_mod is not None and hasattr(sdk_mod, "OpenQuoteContext"):
            def _fail_ctx(*_args, _name=sdk_name, **_kwargs):
                calls.append(f"{_name}.OpenQuoteContext")
                raise AssertionError(f"offline path must NEVER open {_name}.OpenQuoteContext")

            monkeypatch.setattr(sdk_mod, "OpenQuoteContext", _fail_ctx)
    return calls


def _final_nav_details(nav_date: date, *, observed_at_utc: str) -> dict:
    return {
        "valuation_quality": {
            "observed_at_utc": observed_at_utc,
            "prices": {"status": "trusted"},
            "fx": {"status": "trusted"},
        },
        "finality": NavWriteContext(
            status="final",
            writer="daily-nav-job",
            write_reason="canonical_daily_nav_job",
            nav_date=nav_date,
            valuation_as_of=observed_at_utc,
            run_id=f"run-{nav_date.isoformat()}",
        ).to_details(),
    }


def _trusted_receipt(account: str, *, observed_at_utc: str, acc_id: int) -> dict:
    from src.app.futu_sync_evidence import FUTU_ASSET_DATASETS, FUTU_HOLDINGS_DIGEST_VERSION
    from src.app.quality.futu_evidence import resolve_account_mappings

    mapping = resolve_account_mappings([account])[account]["settings"]
    return {
        "schema_version": "pm.futu_sync_receipt.v1",
        "account": account,
        "sync_run_id": f"sync-{account}-1",
        "source_snapshot_id": f"snap-{account}-1",
        "success": True,
        "partial_write_possible": False,
        "holdings_digest_version": FUTU_HOLDINGS_DIGEST_VERSION,
        "source_metadata": {
            "provider": "futu-openapi",
            "source_snapshot_id": f"snap-{account}-1",
            "observed_at_utc": observed_at_utc,
            "account_fingerprint": mapping["account_fingerprint"],
            "profile_fingerprint": mapping["profile_fingerprint"],
            "trd_env": mapping["trd_env"],
            "trd_market": mapping["trd_market"],
            "cash": {
                "mode": "per_currency",
                "present": True,
                "source_fields": {
                    "CNY": "cn_cash",
                    "USD": "us_cash",
                    "HKD": "hk_cash",
                },
                "present_by_currency": {
                    "CNY": True,
                    "USD": True,
                    "HKD": True,
                },
            },
            "fund_mmf": {"present": True, "source_field": "fund_assets"},
            "refresh_cache": True,
            "account_verified": True,
            "pagination_complete": True,
            "position_snapshot_included": True,
            "position_count": 1,
            "payload_sha256": "a" * 64,
        },
        "stages": {
            "positions": {"status": "succeeded"},
            "securities_cash": {"status": "succeeded"},
            "fund_mmf": {"status": "succeeded"},
            "pending_asset": {"status": "succeeded"},
        },
        "reconciliation": {
            "status": "trusted",
            "datasets": {
                ds_id: {"status": "trusted", "reason_code": "MATCH"}
                for ds_id in (
                    "pm.holdings_quantity",
                    "pm.cost_basis",
                    "pm.cash_aggregate",
                    "pm.fund_mmf",
                    *FUTU_ASSET_DATASETS,
                )
            },
        },
    }


def _seed_sqlite_account(
    tmp_path: Path,
    monkeypatch,
    *,
    accounts: tuple[str, ...] = ("lx", "sy"),
    extra_config: dict | None = None,
) -> tuple[SqliteStorage, Path, Path]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "portfolio.sqlite3"
    cfg_path = tmp_path / "config.yaml"
    profiles = {
        acc: {
            "host": "127.0.0.1",
            "port": 11111,
            "acc_id": 100000 + idx,
            "trd_env": "REAL",
            "trd_market": "US",
        }
        for idx, acc in enumerate(accounts, start=1)
    }
    cfg = {
        "storage": {"backend": "sqlite", "sqlite": {"path": str(db_path)}},
        "data": {"dir": str(data_dir)},
        "notifications": {"feishu": {"enabled": False}},
        "quality": {"onboarded": True, "accounts": list(accounts)},
        "futu": {"profiles": profiles},
    }
    if extra_config:
        cfg.update(extra_config)
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("MINO_SQLITE_DB_PATH", str(db_path))
    monkeypatch.delenv("PORTFOLIO_CONFIG_FILE", raising=False)
    monkeypatch.delenv("PM_DATA_DIR", raising=False)
    monkeypatch.delenv("PM_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("PM_SQLITE_DB_PATH", raising=False)
    config.reload_config()

    storage = SqliteStorage(db_path=db_path, data_dir=data_dir, auto_initialize=True)
    for acc in accounts:
        storage.accounts.create_account(account_id=acc, display_name=acc.upper(), sync_mode="manual")
        storage.accounts.update_account(acc, manual_snapshot_at_utc="2027-01-01T00:00:00Z")
        storage.holdings.create_holding_decimal(
            account=acc,
            broker="华泰",
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            quantity="100000.00",
            currency="CNY",
            data_source="manual",
        )
    return storage, data_dir, cfg_path


def test_2027_new_year_holiday_keeps_2026_12_31_nav_fresh_despite_stale_legacy_holidays(
    monkeypatch,
    tmp_path: Path,
    capsys,
):
    calls = _forbid_opend_calendar(monkeypatch)
    # Mirror production ECS legacy config: stale 2026 calendar.holidays ending 2026-10-07
    storage, data_dir, _ = _seed_sqlite_account(
        tmp_path,
        monkeypatch,
        accounts=("lx", "sy"),
        extra_config={
            "calendar": {"holidays": ["2026-01-01", "2026-10-01", "2026-10-07"]},
            "nav": {"holidays": ["2026-01-01", "2026-10-01"]},
        },
    )
    now_utc = datetime(2027, 1, 2, 0, 25, 0, tzinfo=UTC)  # Sat 2027-01-02 08:25 CST
    receipt_store = FutuSyncEvidenceStore(data_dir / "futu_sync_receipts")
    for idx, acc in enumerate(("lx", "sy"), start=1):
        receipt_store.save(
            acc,
            f"sync-{acc}-1",
            _trusted_receipt(acc, observed_at_utc="2027-01-02T00:11:00Z", acc_id=100000 + idx),
        )
        storage.write_nav_record(
            NAVHistory(
                date=date(2026, 12, 31),
                account=acc,
                total_value=100000.0,
                shares=100000.0,
                nav=1.0,
                details=_final_nav_details(date(2026, 12, 31), observed_at_utc="2027-01-01T00:12:00Z"),
            )
        )

    # 1. PMQualityService: both lx and sy pm.nav are trusted & fresh, 0 NAV_EVIDENCE_STALE
    payload = PMQualityService(
        storage,
        receipt_store=receipt_store,
        artifact_store=QualityArtifactStore(data_dir / "quality" / "status.v1.json"),
        now_fn=lambda: now_utc,
    ).refresh(accounts=["lx", "sy"])
    nav_datasets = [
        ds for ds in payload["datasets"] if ds["dataset_id"] == "pm.nav"
    ]
    assert len(nav_datasets) == 2
    for ds in nav_datasets:
        assert ds["status"] == "trusted"
        assert ds["freshness"]["status"] == "fresh"
        assert ds["extensions"]["pm"]["expected_nav_date"] == "2026-12-31"
        assert ds["extensions"]["pm"]["latest_nav_date"] == "2026-12-31"
        assert "NAV_EVIDENCE_STALE" not in ds["reason_codes"]
    assert [i for i in payload["incidents"] if i["reason_code"] == "NAV_EVIDENCE_STALE"] == []

    # 2. CLI quality status / check
    svc = PortfolioService(storage=storage, now_utc_factory=lambda: now_utc)
    rc_qs = cli_main(["quality", "status", "--all", "--domain", "nav", "--json"], service=svc)
    qs_out = json.loads(capsys.readouterr().out)
    assert rc_qs == 0
    assert qs_out["data"]["calendar_basis"] == "static_exchange_calendar"
    assert qs_out["data"]["calendar_verified"] is True
    assert qs_out["meta"]["calendar_basis"] == "static_exchange_calendar"
    assert qs_out["meta"]["calendar_verified"] is True
    assert qs_out["data"]["expected_nav_date"] == "2026-12-31"
    for chk in qs_out["data"]["checks"]:
        assert chk["status"] == "ok"
        assert chk["gaps"] == []

    # 3. CLI performance nav across 2026-12-31 .. 2027-01-04 (2027-01-01 closed in CN/HK/US)
    storage.write_nav_record(
        NAVHistory(
            date=date(2027, 1, 4),
            account="lx",
            total_value=101000.0,
            shares=100000.0,
            nav=1.01,
            details=_final_nav_details(date(2027, 1, 4), observed_at_utc="2027-01-05T00:12:00Z"),
        )
    )
    rc_pn = cli_main(
        ["performance", "nav", "--account", "lx", "--from", "2026-12-31", "--to", "2027-01-04", "--json"],
        service=svc,
    )
    pn_out = json.loads(capsys.readouterr().out)
    assert rc_pn == 0
    assert pn_out["status"] == "ok"
    assert pn_out["data"]["calendar_basis"] == "static_exchange_calendar"
    assert pn_out["data"]["calendar_verified"] is True
    assert pn_out["meta"]["calendar_basis"] == "static_exchange_calendar"
    assert pn_out["meta"]["calendar_verified"] is True
    assert pn_out["data"]["gaps"] == []
    assert calls == []


def test_2026_10_02_single_market_holiday_not_exempted_by_legacy_holidays(
    monkeypatch,
    tmp_path: Path,
    capsys,
):
    calls = _forbid_opend_calendar(monkeypatch)
    # Even if legacy config lists 2026-10-01 (CN/HK closed, US OPEN), it must NOT exempt NAV!
    storage, data_dir, _ = _seed_sqlite_account(
        tmp_path,
        monkeypatch,
        accounts=("lx",),
        extra_config={
            "calendar": {"holidays": ["2026-10-01", "2026-10-02"]},
            "nav": {"holidays": ["2026-10-01", "2026-10-02"]},
        },
    )
    now_utc = datetime(2026, 10, 2, 0, 25, 0, tzinfo=UTC)  # Fri 2026-10-02 08:25 CST
    receipt_store = FutuSyncEvidenceStore(data_dir / "futu_sync_receipts")
    receipt_store.save(
        "lx",
        "sync-lx-1",
        _trusted_receipt("lx", observed_at_utc="2026-10-02T00:11:00Z", acc_id=100001),
    )
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 9, 30),
            account="lx",
            total_value=100000.0,
            shares=100000.0,
            nav=1.0,
            details=_final_nav_details(date(2026, 9, 30), observed_at_utc="2026-10-01T00:12:00Z"),
        )
    )

    payload = PMQualityService(
        storage,
        receipt_store=receipt_store,
        artifact_store=QualityArtifactStore(data_dir / "quality" / "status.v1.json"),
        now_fn=lambda: now_utc,
    ).build(accounts=["lx"])
    nav_ds = next(ds for ds in payload["datasets"] if ds["dataset_id"] == "pm.nav")
    assert nav_ds["status"] == "untrusted"
    assert nav_ds["freshness"]["status"] == "stale"
    assert nav_ds["reason_codes"] == ["NAV_EVIDENCE_STALE"]
    assert nav_ds["extensions"]["pm"]["expected_nav_date"] == "2026-10-01"
    assert nav_ds["extensions"]["pm"]["latest_nav_date"] == "2026-09-30"

    # CLI quality status reports confirmed NAV_BEHIND_BUSINESS_DAY (not UNVERIFIED_WEEKDAY_GAP)
    svc = PortfolioService(storage=storage, now_utc_factory=lambda: now_utc)
    rc_qs = cli_main(["quality", "status", "--account", "lx", "--domain", "nav", "--json"], service=svc)
    qs_out = json.loads(capsys.readouterr().out)
    assert rc_qs == 0
    assert qs_out["data"]["calendar_basis"] == "static_exchange_calendar"
    assert qs_out["data"]["calendar_verified"] is True
    assert qs_out["data"]["expected_nav_date"] == "2026-10-01"
    nav_chk = qs_out["data"]["checks"][0]
    assert nav_chk["status"] == "stale"
    assert any(g["code"] == "NAV_BEHIND_BUSINESS_DAY" for g in nav_chk["gaps"])

    # Performance nav across 2026-09-30 .. 2026-10-02 missing 2026-10-01 reports MISSING_BUSINESS_DAY_NAV
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 10, 2),
            account="lx",
            total_value=100500.0,
            shares=100000.0,
            nav=1.005,
            details=_final_nav_details(date(2026, 10, 2), observed_at_utc="2026-10-03T00:12:00Z"),
        )
    )
    perf_res = PerformanceQueryService(storage=storage).get_nav_series(
        "lx",
        start_date=date(2026, 9, 30),
        end_date=date(2026, 10, 2),
    )
    assert perf_res["status"] == "partial"
    assert perf_res["calendar_basis"] == "static_exchange_calendar"
    assert perf_res["calendar_verified"] is True
    assert perf_res["gaps"][0]["code"] == "MISSING_BUSINESS_DAY_NAV"
    assert perf_res["gaps"][0]["confirmed"] is True
    assert perf_res["gaps"][0]["dates"] == ["2026-10-01"]
    assert calls == []


def test_out_of_coverage_2028_fails_closed_everywhere_with_zero_unhandled_exceptions(
    monkeypatch,
    tmp_path: Path,
    capsys,
):
    calls = _forbid_opend_calendar(monkeypatch)
    storage, data_dir, _ = _seed_sqlite_account(tmp_path, monkeypatch, accounts=("lx",))
    now_2028 = datetime(2028, 1, 4, 0, 25, 0, tzinfo=UTC)  # Tue 2028-01-04 08:25 CST (checks 2028-01-03 Mon)
    receipt_store = FutuSyncEvidenceStore(data_dir / "futu_sync_receipts")
    receipt_store.save(
        "lx",
        "sync-lx-1",
        _trusted_receipt("lx", observed_at_utc="2028-01-04T00:11:00Z", acc_id=100001),
    )
    storage.write_nav_record(
        NAVHistory(
            date=date(2027, 12, 31),
            account="lx",
            total_value=100000.0,
            shares=100000.0,
            nav=1.0,
            details=_final_nav_details(date(2027, 12, 31), observed_at_utc="2028-01-01T00:12:00Z"),
        )
    )

    # 1. evaluate_nav_freshness fails closed without raising
    freshness = evaluate_nav_freshness(
        date(2027, 12, 31),
        now=now_2028,
        observed_at_utc="2028-01-01T00:12:00Z",
    )
    assert freshness.status == "unknown"
    assert freshness.reason_code == "NAV_CALENDAR_CONFIG_INVALID"
    assert freshness.expected_nav_date is None
    assert freshness.expected_by_utc == datetime(2028, 1, 4, 0, 25, 0, tzinfo=UTC)
    assert freshness.calendar_error and "2028-01-04" in freshness.calendar_error
    assert "calendar_out_of_coverage" in freshness.calendar_error

    # 2. PMQualityService.refresh publishes fail-closed artifact + IncidentService emits alert anchored to 08:25 CST
    artifact_store = QualityArtifactStore(data_dir / "quality" / "status.v1.json")
    qsvc = PMQualityService(
        storage,
        receipt_store=receipt_store,
        artifact_store=artifact_store,
        instance_id="out-of-coverage-test",
        now_fn=lambda: now_2028,
    )
    published = qsvc.refresh(accounts=["lx"])
    nav_ds = next(ds for ds in published["datasets"] if ds["dataset_id"] == "pm.nav")
    assert nav_ds["status"] == "untrusted"
    assert nav_ds["reason_codes"] == ["NAV_CALENDAR_CONFIG_INVALID"]
    assert nav_ds["freshness"]["status"] == "unknown"
    assert nav_ds["freshness"]["expected_by_utc"] == "2028-01-04T00:25:00Z"
    assert nav_ds["extensions"]["pm"]["expected_nav_date"] is None
    assert "2028-01-04" in (nav_ds["extensions"]["pm"].get("calendar_error") or "")
    assert "2028-01-04" in nav_ds["checks"][0]["message"]

    incidents = IncidentService(data_dir=data_dir, now_utc_factory=lambda: now_2028).list_incidents()
    cal_inc = [item for item in incidents["incidents"] if item["error_code"] == "NAV_CALENDAR_CONFIG_INVALID"]
    assert len(cal_inc) == 1
    assert cal_inc[0]["occurred_at"] == "2028-01-04T00:25:00.000000Z"
    assert cal_inc[0]["account"] == "lx"

    # 3. quality status & quality check fail closed gracefully with calendar_verified=False and storage.readable=True
    svc = PortfolioService(storage=storage, now_utc_factory=lambda: now_2028)
    rc_qs = cli_main(["quality", "status", "--account", "lx", "--domain", "nav", "--json"], service=svc)
    qs_out = json.loads(capsys.readouterr().out)
    assert rc_qs == 0
    assert qs_out["data"]["calendar_basis"] == "static_exchange_calendar"
    assert qs_out["data"]["calendar_verified"] is False
    assert qs_out["meta"]["calendar_verified"] is False
    assert qs_out["data"]["expected_nav_date"] is None
    nav_chk = qs_out["data"]["checks"][0]
    assert nav_chk["status"] == "blocked"
    assert any(b["code"] == "NAV_CALENDAR_CONFIG_INVALID" for b in nav_chk["blockers"])
    assert any(w["code"] == "NAV_CALENDAR_CONFIG_INVALID" for w in qs_out["warnings"])

    rc_qc = cli_main(["quality", "check", "--account", "lx", "--json"], service=svc)
    qc_out = json.loads(capsys.readouterr().out)
    assert rc_qc == 0
    assert qc_out["data"]["calendar_verified"] is False
    assert qc_out["meta"]["calendar_verified"] is False
    assert qc_out["data"]["storage"]["readable"] is True
    assert any(b["code"] == "NAV_CALENDAR_CONFIG_INVALID" for b in qc_out["data"]["blockers"])

    # 4. performance nav / return / drawdown / attribution across 2028 fail closed with calendar_verified=False
    storage.write_nav_record(
        NAVHistory(
            date=date(2028, 1, 5),
            account="lx",
            total_value=102000.0,
            shares=100000.0,
            nav=1.02,
            details=_final_nav_details(date(2028, 1, 5), observed_at_utc="2028-01-06T00:12:00Z"),
        )
    )
    for cmd_args in (
        ["performance", "nav", "--account", "lx", "--from", "2027-12-31", "--to", "2028-01-05", "--json"],
        ["performance", "return", "--account", "lx", "--from", "2028-01-01", "--to", "2028-01-05", "--json"],
        ["performance", "drawdown", "--account", "lx", "--from", "2027-12-31", "--to", "2028-01-05", "--json"],
        ["performance", "attribution", "--account", "lx", "--from", "2028-01-01", "--to", "2028-01-05", "--group-by", "asset", "--json"],
    ):
        rc = cli_main(cmd_args, service=svc)
        out = json.loads(capsys.readouterr().out)
        assert rc == 0, f"{cmd_args} failed: {out}"
        assert out["meta"]["calendar_verified"] is False
        if "calendar_verified" in out["data"]:
            assert out["data"]["calendar_verified"] is False
        assert any(g["code"] == "NAV_CALENDAR_CONFIG_INVALID" for g in out["data"]["gaps"])
        assert any(w["code"] == "NAV_CALENDAR_CONFIG_INVALID" for w in out["warnings"])
        # Must never guess 2028-01-03/04 as confirmed missing business days
        assert not any(g["code"] == "MISSING_BUSINESS_DAY_NAV" for g in out["data"]["gaps"])

    # Empty range strictly outside coverage (no NAV rows) must also report calendar_verified=False
    rc_empty = cli_main(
        ["performance", "nav", "--account", "lx", "--from", "2028-02-01", "--to", "2028-02-03", "--json"],
        service=svc,
    )
    empty_out = json.loads(capsys.readouterr().out)
    assert rc_empty == 0
    assert empty_out["data"]["calendar_verified"] is False
    assert empty_out["meta"]["calendar_verified"] is False
    assert calls == []


def test_legacy_holidays_in_config_do_not_break_doctor_quality_or_daily_nav_job(
    monkeypatch,
    tmp_path: Path,
    capsys,
):
    calls = _forbid_opend_calendar(monkeypatch)
    storage, _data_dir, _cfg_path = _seed_sqlite_account(
        tmp_path,
        monkeypatch,
        accounts=("lx",),
        extra_config={
            "calendar": {"holidays": ["2026-01-01", "2026-10-07", "malformed-legacy-entry"]},
            "nav": {
                "accounts": ["lx"],
                "holidays": ["2026-01-01", "bad-date-string"],
                "calendar_source": "static",
            },
        },
    )
    now_utc = datetime(2027, 1, 2, 0, 25, 0, tzinfo=UTC)
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 12, 31),
            account="lx",
            total_value=100000.0,
            shares=100000.0,
            nav=1.0,
            details=_final_nav_details(date(2026, 12, 31), observed_at_utc="2027-01-01T00:12:00Z"),
        )
    )

    # 1. admin config doctor succeeds with zero issues from legacy calendar.holidays / nav.holidays
    svc = PortfolioService(storage=storage, now_utc_factory=lambda: now_utc)
    rc_doc = cli_main(["admin", "config", "doctor", "--json"], service=svc)
    doc_out = json.loads(capsys.readouterr().out)
    assert rc_doc == 0
    assert doc_out["status"] == "ok"
    assert doc_out["data"]["issues"] == []

    # 2. quality status succeeds cleanly
    rc_qs = cli_main(["quality", "status", "--all", "--domain", "nav", "--json"], service=svc)
    qs_out = json.loads(capsys.readouterr().out)
    assert rc_qs == 0
    assert qs_out["data"]["expected_nav_date"] == "2026-12-31"
    assert qs_out["data"]["calendar_verified"] is True

    # 3. Real PortfolioService.daily_nav_job (mino-nav-daily path) resolves 2026-12-31 on 2027-01-02
    #    (skips New Year 2027-01-01) and skips existing 2026-12-31 NAV cleanly with zero OpenD I/O
    #    (note: restore _futu_market_days before from_config() because from_config() prioritizes
    #    monkeypatched _futu_market_days over nav.calendar_source=static; socket guard still forbids OpenD).
    assert calls == []
    with monkeypatch.context() as m:
        from src.app.business_calendar_service import _DEFAULT_FUTU_MARKET_DAYS_FUNC

        m.setattr(
            BusinessCalendarService,
            "_futu_market_days",
            classmethod(_DEFAULT_FUTU_MARKET_DAYS_FUNC),
        )
        result = svc.daily_nav_job(run_date=date(2027, 1, 2), accounts=["lx"], dry_run=True)
    assert result["success"] is True, result
    assert result["date"] == "2026-12-31"
    assert calls == []


def test_non_sqlite_artifact_quality_reflects_static_calendar_coverage(
    monkeypatch,
    tmp_path: Path,
    capsys,
):
    calls = _forbid_opend_calendar(monkeypatch)
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "storage": {"backend": "feishu"},
                "data": {"dir": str(data_dir)},
                "quality": {"accounts": ["lx"]},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "feishu")
    monkeypatch.delenv("PORTFOLIO_CONFIG_FILE", raising=False)
    monkeypatch.delenv("PM_DATA_DIR", raising=False)
    monkeypatch.delenv("PM_STORAGE_BACKEND", raising=False)
    config.reload_config()

    # 1. In-coverage healthy artifact -> calendar_verified=True
    artifact_ok = {
        "observed_at_utc": "2027-01-02T00:25:00Z",
        "datasets": [
            {
                "dataset_id": "pm.nav",
                "scope": {"account": "lx"},
                "status": "trusted",
                "as_of_utc": "2027-01-02T00:25:00Z",
                "required_evidence_complete": True,
                "evidence_refs": [{"evidence_id": "pm-nav-lx-2026-12-31"}],
                "reason_codes": ["NAV_EVIDENCE_COMPLETE"],
            }
        ],
    }
    fake_svc_ok = SimpleNamespace(_storage=None, quality_status=lambda: artifact_ok)
    rc_ok = cli_main(["quality", "status", "--account", "lx", "--domain", "nav", "--json"], service=fake_svc_ok)
    out_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == 0
    assert out_ok["data"]["calendar_basis"] == "static_exchange_calendar"
    assert out_ok["data"]["calendar_verified"] is True
    assert out_ok["meta"]["calendar_verified"] is True

    # 2. Out-of-coverage artifact (2028-01-04 / NAV_CALENDAR_CONFIG_INVALID) -> calendar_verified=False
    artifact_oob = {
        "observed_at_utc": "2028-01-04T00:25:00Z",
        "datasets": [
            {
                "dataset_id": "pm.nav",
                "scope": {"account": "lx"},
                "status": "untrusted",
                "as_of_utc": "2028-01-04T00:25:00Z",
                "required_evidence_complete": False,
                "evidence_refs": [],
                "reason_codes": ["NAV_CALENDAR_CONFIG_INVALID"],
            }
        ],
    }
    fake_svc_oob = SimpleNamespace(_storage=None, quality_status=lambda: artifact_oob)
    rc_oob = cli_main(["quality", "status", "--account", "lx", "--domain", "nav", "--json"], service=fake_svc_oob)
    out_oob = json.loads(capsys.readouterr().out)
    assert rc_oob == 0
    assert out_oob["data"]["calendar_basis"] == "static_exchange_calendar"
    assert out_oob["data"]["calendar_verified"] is False
    assert out_oob["meta"]["calendar_verified"] is False
    assert calls == []


def test_legacy_holiday_helpers_and_config_key_removed():
    import inspect
    import src.app.quality.nav_freshness as nf
    import src.cli.commands.quality as qcli

    assert not hasattr(nf, "OfflineHolidayConfigError")
    assert not hasattr(nf, "parse_holiday_collection")
    assert not hasattr(nf, "parse_configured_holidays")
    assert "nav.holidays" not in config.OPERATOR_CONFIG_KEYS
    assert "nav.holidays" not in config.OPERATOR_DEFAULTS
    # R1-06: retired dead branches removed
    assert not hasattr(qcli, "_normalize_offline_gap")
    assert "nav_calendar_error" not in inspect.signature(
        PMQualityService._valuation_and_nav_datasets
    ).parameters

    cal = load_offline_nav_calendar()
    assert cal.calendar_source == "static_exchange_calendar"
    assert cal.is_verified is True

    cal2, meta = build_offline_calendar()
    assert cal2.calendar_source == "static_exchange_calendar"
    assert meta["calendar_basis"] == "static_exchange_calendar"
    assert meta["calendar_verified"] is True


# ==============================================================================
# R1 Counterexample Regressions (R1-01 .. R1-05)
# ==============================================================================


@pytest.mark.parametrize(
    ("now_utc", "latest_nav", "expected_by_iso"),
    [
        # Mon 2028-01-03 08:25 CST: window.run_day=2028-01-03, traverses weekend 2028-01-02/01 -> must fail closed!
        (datetime(2028, 1, 3, 0, 25, 0, tzinfo=UTC), date(2027, 12, 31), "2028-01-03T00:25:00Z"),
        # Sat 2028-01-01 08:25 CST: window.run_day=2028-01-01 out of coverage -> must fail closed!
        (datetime(2028, 1, 1, 0, 25, 0, tzinfo=UTC), date(2027, 12, 31), "2028-01-01T00:25:00Z"),
        # Mon 2028-01-03 08:24 CST: latest completed window is Sat 2028-01-01 08:25 CST -> out of coverage!
        (datetime(2028, 1, 3, 0, 24, 0, tzinfo=UTC), date(2027, 12, 31), "2028-01-01T00:25:00Z"),
        # Thu 2024-01-04 08:25 CST with out-of-coverage latest_nav_date=2023-12-29 -> must fail closed!
        (datetime(2024, 1, 4, 0, 25, 0, tzinfo=UTC), date(2023, 12, 29), "2024-01-04T00:25:00Z"),
    ],
)
def test_r1_01_weekend_and_participating_date_out_of_coverage_fail_closed_everywhere(
    monkeypatch,
    tmp_path: Path,
    capsys,
    now_utc: datetime,
    latest_nav: date,
    expected_by_iso: str,
):
    calls = _forbid_opend_calendar(monkeypatch)
    storage, data_dir, _ = _seed_sqlite_account(tmp_path, monkeypatch, accounts=("lx",))
    receipt_store = FutuSyncEvidenceStore(data_dir / "futu_sync_receipts")
    receipt_obs = (
        datetime.fromisoformat(expected_by_iso.replace("Z", "+00:00"))
        .replace(minute=11)
        .isoformat()
        .replace("+00:00", "Z")
    )
    receipt_store.save("lx", "sync-lx-1", _trusted_receipt("lx", observed_at_utc=receipt_obs, acc_id=100001))
    nav_obs = f"{latest_nav.isoformat()}T16:12:00Z"
    storage.write_nav_record(
        NAVHistory(
            date=latest_nav,
            account="lx",
            total_value=100000.0,
            shares=100000.0,
            nav=1.0,
            details=_final_nav_details(latest_nav, observed_at_utc=nav_obs),
        )
    )

    # 1. evaluate_nav_freshness fails closed
    freshness = evaluate_nav_freshness(latest_nav, now=now_utc, observed_at_utc=nav_obs)
    assert freshness.status == "unknown"
    assert freshness.reason_code == "NAV_CALENDAR_CONFIG_INVALID"
    assert freshness.expected_nav_date is None
    assert freshness.calendar_error

    # 2. SQLite quality status & check WITHOUT quality artifact -> fail closed
    svc = PortfolioService(storage=storage, now_utc_factory=lambda: now_utc)
    for cmd in (
        ["quality", "status", "--account", "lx", "--domain", "nav", "--json"],
        ["quality", "check", "--account", "lx", "--json"],
    ):
        rc = cli_main(cmd, service=svc)
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["data"]["calendar_verified"] is False
        assert out["meta"]["calendar_verified"] is False
        assert out["data"]["expected_nav_date"] is None
        nav_chk = next(c for c in out["data"]["checks"] if c["domain"] == "nav")
        assert nav_chk["status"] == "blocked"
        assert any(b["code"] == "NAV_CALENDAR_CONFIG_INVALID" for b in nav_chk["blockers"])
        assert any(w["code"] == "NAV_CALENDAR_CONFIG_INVALID" for w in out["warnings"])

    # 3. PMQualityService.refresh + IncidentService -> fail closed & alert anchored to window
    artifact_store = QualityArtifactStore(data_dir / "quality" / "status.v1.json")
    published = PMQualityService(
        storage,
        receipt_store=receipt_store,
        artifact_store=artifact_store,
        instance_id="r1-01-test",
        now_fn=lambda: now_utc,
    ).refresh(accounts=["lx"])
    nav_ds = next(ds for ds in published["datasets"] if ds["dataset_id"] == "pm.nav")
    assert nav_ds["status"] == "untrusted"
    assert nav_ds["reason_codes"] == ["NAV_CALENDAR_CONFIG_INVALID"]
    assert nav_ds["freshness"]["status"] == "unknown"
    assert nav_ds["freshness"]["expected_by_utc"] == expected_by_iso
    assert nav_ds["extensions"]["pm"]["expected_nav_date"] is None
    assert nav_ds["extensions"]["pm"].get("calendar_error")

    incidents = IncidentService(data_dir=data_dir, now_utc_factory=lambda: now_utc).list_incidents()
    cal_inc = [item for item in incidents["incidents"] if item["error_code"] == "NAV_CALENDAR_CONFIG_INVALID"]
    assert len(cal_inc) == 1
    assert cal_inc[0]["occurred_at"] == expected_by_iso.replace("Z", ".000000Z")

    # 4. SQLite quality status & check WITH quality artifact present -> still fail closed
    for cmd in (
        ["quality", "status", "--account", "lx", "--domain", "nav", "--json"],
        ["quality", "check", "--account", "lx", "--json"],
    ):
        rc = cli_main(cmd, service=svc)
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["data"]["calendar_verified"] is False
        assert out["meta"]["calendar_verified"] is False
        assert out["data"]["expected_nav_date"] is None
        nav_chk = next(c for c in out["data"]["checks"] if c["domain"] == "nav")
        assert nav_chk["status"] == "blocked"
        assert any(b["code"] == "NAV_CALENDAR_CONFIG_INVALID" for b in nav_chk["blockers"])
    assert calls == []


def _legacy_v0256_artifact(
    *,
    observed_at_utc: str,
    nav_status: str,
    nav_reason_codes: list[str],
    nav_blocked_by: list[str],
    latest_nav_date: str | None,
    expected_nav_date: str | None,
    include_latest_ext: bool = True,
    prices_status: str = "trusted",
    include_nav_evidence: bool = True,
) -> dict:
    nav_ds: dict = {
        "dataset_id": "pm.nav",
        "scope": {"account": "lx"},
        "status": nav_status,
        "as_of_utc": observed_at_utc,
        "required_evidence_complete": nav_status == "trusted",
        "evidence_refs": (
            [{"evidence_id": f"pm-nav-lx-{latest_nav_date}", "kind": "nav-details", "observed_at_utc": observed_at_utc}]
            if include_nav_evidence and latest_nav_date
            else ([{"evidence_id": "ev-nav-opaque"}] if include_nav_evidence else [])
        ),
        "blocked_consumers": [] if nav_status == "trusted" else ["official_nav"],
        "blocked_by": list(nav_blocked_by),
        "usable_for": ["official_nav"] if nav_status == "trusted" else [],
        "reason_codes": list(nav_reason_codes),
        "freshness": {
            "status": "fresh" if nav_status == "trusted" else "stale",
            "observed_at_utc": observed_at_utc,
            "expected_by_utc": observed_at_utc,
            "grace_seconds": 900.0,
        },
        "checks": [
            {
                "check_id": "PM-NAV-001",
                "status": "pass" if nav_status == "trusted" else "fail",
                "severity": "info" if nav_status == "trusted" else "blocking",
                "reason_code": nav_reason_codes[0] if nav_reason_codes else "NAV_EVIDENCE_COMPLETE",
                "message": "legacy v0.2.56 artifact message",
            }
        ],
    }
    if include_latest_ext:
        nav_ds["extensions"] = {
            "pm": {
                "latest_nav_date": latest_nav_date,
                "expected_nav_date": expected_nav_date,
                "required_trigger_at_utc": observed_at_utc,
            }
        }
    return {
        "schema_version": "investment.quality_status.v1",
        "observed_at_utc": observed_at_utc,
        "runtime": {"status": "healthy", "as_of_utc": observed_at_utc, "checks": []},
        "datasets": [
            {
                "dataset_id": "pm.prices",
                "scope": {"account": "lx"},
                "status": prices_status,
                "as_of_utc": observed_at_utc,
                "required_evidence_complete": prices_status == "trusted",
                "evidence_refs": [{"evidence_id": "pm-nav-lx-prices"}] if prices_status == "trusted" else [],
                "blocked_consumers": [] if prices_status == "trusted" else ["official_nav"],
                "reason_codes": (
                    ["PRICE_EVIDENCE_COMPLETE"] if prices_status == "trusted" else ["PRICE_EVIDENCE_INCOMPLETE"]
                ),
            },
            {
                "dataset_id": "pm.fx",
                "scope": {"account": "lx"},
                "status": "trusted",
                "as_of_utc": observed_at_utc,
                "required_evidence_complete": True,
                "evidence_refs": [{"evidence_id": "pm-nav-lx-fx"}],
                "blocked_consumers": [],
                "reason_codes": ["FX_EVIDENCE_COMPLETE"],
            },
            nav_ds,
        ],
        "incidents": [],
    }


def test_r1_02_legacy_and_oob_artifacts_reevaluated_locally_without_refresh(
    monkeypatch,
    tmp_path: Path,
    capsys,
):
    calls = _forbid_opend_calendar(monkeypatch)
    data_dir = tmp_path / "data"
    (data_dir / "quality").mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "storage": {"backend": "feishu"},
                "data": {"dir": str(data_dir)},
                "quality": {"accounts": ["lx"]},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "feishu")
    monkeypatch.delenv("PORTFOLIO_CONFIG_FILE", raising=False)
    monkeypatch.delenv("PM_DATA_DIR", raising=False)
    monkeypatch.delenv("PM_STORAGE_BACKEND", raising=False)
    config.reload_config()

    refresh_calls: list[str] = []

    def _run_artifact_scenario(artifact: dict, *, now_utc: datetime):
        artifact_path = data_dir / "quality" / "status.v1.json"
        artifact_path.write_text(json.dumps(artifact), encoding="utf-8")
        fake_svc = SimpleNamespace(
            _storage=None,
            quality_status=lambda: json.loads(artifact_path.read_text(encoding="utf-8")),
            refresh_quality_status=lambda **_kw: refresh_calls.append("refresh"),
        )
        rc_s = cli_main(["quality", "status", "--account", "lx", "--domain", "prices,nav", "--json"], service=fake_svc)
        st_out = json.loads(capsys.readouterr().out)
        rc_c = cli_main(["quality", "check", "--account", "lx", "--json"], service=fake_svc)
        ck_out = json.loads(capsys.readouterr().out)
        inc_out = IncidentService(data_dir=data_dir, now_utc_factory=lambda: now_utc).list_incidents()
        assert rc_s == 0
        assert rc_c == 0
        return st_out, ck_out, inc_out

    # Scenario A: 2026-10-02 legacy artifact falsely trusted latest=2026-09-30 (single-market CN/HK holiday)
    st_a, ck_a, inc_a = _run_artifact_scenario(
        _legacy_v0256_artifact(
            observed_at_utc="2026-10-02T00:25:00Z",
            nav_status="trusted",
            nav_reason_codes=["NAV_EVIDENCE_COMPLETE"],
            nav_blocked_by=[],
            latest_nav_date="2026-09-30",
            expected_nav_date="2026-09-30",
        ),
        now_utc=datetime(2026, 10, 2, 0, 30, tzinfo=UTC),
    )
    for out in (st_a, ck_a):
        assert out["data"]["calendar_verified"] is True
        nav_chk = next(c for c in out["data"]["checks"] if c["domain"] == "nav")
        assert nav_chk["status"] == "blocked"
        assert any(b["code"] == "NAV_EVIDENCE_STALE" for b in nav_chk["blockers"])
    assert any(i["error_code"] == "NAV_EVIDENCE_STALE" for i in inc_a["incidents"])

    # Scenario B: 2027-01-02 legacy v0.2.56 false-positive NAV_EVIDENCE_STALE (latest=2026-12-31, expected=2027-01-01)
    st_b, ck_b, inc_b = _run_artifact_scenario(
        _legacy_v0256_artifact(
            observed_at_utc="2027-01-02T00:25:00Z",
            nav_status="untrusted",
            nav_reason_codes=["NAV_EVIDENCE_STALE"],
            nav_blocked_by=["nav_freshness:stale"],
            latest_nav_date="2026-12-31",
            expected_nav_date="2027-01-01",
        ),
        now_utc=datetime(2027, 1, 2, 0, 30, tzinfo=UTC),
    )
    for out in (st_b, ck_b):
        assert out["data"]["calendar_verified"] is True
        nav_chk = next(c for c in out["data"]["checks"] if c["domain"] == "nav")
        assert nav_chk["status"] == "ok"
        assert nav_chk["blockers"] == []
    assert [i for i in inc_b["incidents"] if i["error_code"] == "NAV_EVIDENCE_STALE"] == []

    # Scenario C: 2027-01-02 legacy artifact with companion prices blocker -> preserves non-freshness blockers!
    st_c, ck_c, inc_c = _run_artifact_scenario(
        _legacy_v0256_artifact(
            observed_at_utc="2027-01-02T00:25:00Z",
            nav_status="untrusted",
            nav_reason_codes=["NAV_EVIDENCE_INCOMPLETE"],
            nav_blocked_by=["pm.prices", "nav_freshness:stale"],
            latest_nav_date="2026-12-31",
            expected_nav_date="2027-01-01",
            prices_status="unavailable",
        ),
        now_utc=datetime(2027, 1, 2, 0, 30, tzinfo=UTC),
    )
    for out in (st_c, ck_c):
        assert out["data"]["calendar_verified"] is True
        nav_chk = next(c for c in out["data"]["checks"] if c["domain"] == "nav")
        prices_chk = next(c for c in out["data"]["checks"] if c["domain"] == "prices")
        assert nav_chk["status"] == "blocked"
        assert any(b["code"] == "NAV_EVIDENCE_INCOMPLETE" for b in nav_chk["blockers"])
        assert prices_chk["status"] == "blocked"
    inc_codes_c = {i["error_code"] for i in inc_c["incidents"]}
    assert "NAV_EVIDENCE_INCOMPLETE" in inc_codes_c
    assert "PRICE_EVIDENCE_INCOMPLETE" in inc_codes_c
    assert "NAV_EVIDENCE_STALE" not in inc_codes_c

    # Scenario D: 2028-01-04 out-of-coverage artifact marked trusted -> upgraded to NAV_CALENDAR_CONFIG_INVALID & verified=False
    st_d, ck_d, inc_d = _run_artifact_scenario(
        _legacy_v0256_artifact(
            observed_at_utc="2028-01-04T00:25:00Z",
            nav_status="trusted",
            nav_reason_codes=["NAV_EVIDENCE_COMPLETE"],
            nav_blocked_by=[],
            latest_nav_date="2028-01-03",
            expected_nav_date="2028-01-03",
        ),
        now_utc=datetime(2028, 1, 4, 0, 30, tzinfo=UTC),
    )
    for out in (st_d, ck_d):
        assert out["data"]["calendar_verified"] is False
        assert out["meta"]["calendar_verified"] is False
        nav_chk = next(c for c in out["data"]["checks"] if c["domain"] == "nav")
        assert nav_chk["status"] == "blocked"
        assert any(b["code"] == "NAV_CALENDAR_CONFIG_INVALID" for b in nav_chk["blockers"])
        assert any(w["code"] == "NAV_CALENDAR_CONFIG_INVALID" for w in out["warnings"])
    assert any(i["error_code"] == "NAV_CALENDAR_CONFIG_INVALID" for i in inc_d["incidents"])

    # Scenario E: artifact lacking latest_nav_date evidence -> MUST NOT claim calendar_verified=True
    st_e, ck_e, _ = _run_artifact_scenario(
        _legacy_v0256_artifact(
            observed_at_utc="2026-12-26T09:59:00Z",
            nav_status="trusted",
            nav_reason_codes=["NAV_EVIDENCE_COMPLETE"],
            nav_blocked_by=[],
            latest_nav_date=None,
            expected_nav_date=None,
            include_latest_ext=False,
            include_nav_evidence=True,
        ),
        now_utc=datetime(2026, 12, 26, 10, 0, tzinfo=UTC),
    )
    for out in (st_e, ck_e):
        assert out["data"]["calendar_verified"] is False
        assert out["meta"]["calendar_verified"] is False

    # Scenario F (R1-02 Point A / R1-07): explicit null and empty-string latest_nav_date
    # (as emitted by PMQualityService.refresh for a no-NAV account) -> MUST report calendar_verified=False
    for raw_missing_latest in (None, "", "   "):
        st_f, ck_f, _ = _run_artifact_scenario(
            _legacy_v0256_artifact(
                observed_at_utc="2027-01-02T00:25:00Z",
                nav_status="untrusted",
                nav_reason_codes=["NAV_EVIDENCE_INCOMPLETE"],
                nav_blocked_by=["nav_finality:missing_finality", "nav_freshness:missing"],
                latest_nav_date=raw_missing_latest,
                expected_nav_date="2026-12-31",
                include_latest_ext=True,
                include_nav_evidence=False,
            ),
            now_utc=datetime(2027, 1, 2, 0, 30, tzinfo=UTC),
        )
        for out in (st_f, ck_f):
            assert out["data"]["calendar_verified"] is False
            assert out["meta"]["calendar_verified"] is False
            nav_chk = next(c for c in out["data"]["checks"] if c["domain"] == "nav")
            assert nav_chk["status"] == "blocked"

    # Real PMQualityService.refresh artifact for an account with NO persisted NAV (emits latest_nav_date=None)
    no_nav_storage = SimpleNamespace(
        get_latest_nav=lambda _account, *, fresh=False: None,
        audit_nav_history_duplicates=lambda account: {"success": True, "duplicate_group_count": 0},
    )
    real_no_nav_artifact = PMQualityService(
        no_nav_storage,
        receipt_store=FutuSyncEvidenceStore(data_dir / "futu_sync_receipts"),
        artifact_store=QualityArtifactStore(data_dir / "quality" / "real_no_nav.json"),
        now_fn=lambda: datetime(2027, 1, 2, 0, 25, tzinfo=UTC),
    ).build(accounts=["lx"])
    real_nav_ds = next(ds for ds in real_no_nav_artifact["datasets"] if ds["dataset_id"] == "pm.nav")
    assert real_nav_ds["extensions"]["pm"]["latest_nav_date"] is None
    st_f_real, ck_f_real, _ = _run_artifact_scenario(
        real_no_nav_artifact,
        now_utc=datetime(2027, 1, 2, 0, 30, tzinfo=UTC),
    )
    for out in (st_f_real, ck_f_real):
        assert out["data"]["calendar_verified"] is False
        assert out["meta"]["calendar_verified"] is False
        nav_chk = next(c for c in out["data"]["checks"] if c["domain"] == "nav")
        assert nav_chk["status"] == "blocked"

    # Scenario G (R1-07): missing or empty observation timestamp -> calendar_verified=False
    for missing_obs in ("", None):
        art_missing_obs = _legacy_v0256_artifact(
            observed_at_utc="2027-01-02T00:25:00Z",
            nav_status="trusted",
            nav_reason_codes=["NAV_EVIDENCE_COMPLETE"],
            nav_blocked_by=[],
            latest_nav_date="2026-12-31",
            expected_nav_date="2026-12-31",
        )
        if missing_obs is None:
            art_missing_obs.pop("observed_at_utc", None)
            for ds in art_missing_obs["datasets"]:
                ds.pop("as_of_utc", None)
        else:
            art_missing_obs["observed_at_utc"] = ""
            for ds in art_missing_obs["datasets"]:
                ds["as_of_utc"] = ""
        st_g, ck_g, _ = _run_artifact_scenario(
            art_missing_obs,
            now_utc=datetime(2027, 1, 2, 0, 30, tzinfo=UTC),
        )
        for out in (st_g, ck_g):
            assert out["data"]["calendar_verified"] is False
            assert out["meta"]["calendar_verified"] is False

    # Scenario H (R1-02 Point B / R1-07): pm.nav_history duplicate combined with legacy 2027-01-02
    # false-positive NAV_EVIDENCE_STALE -> preserves BOTH history blockers and replaces stale message!
    art_hist_dup = _legacy_v0256_artifact(
        observed_at_utc="2027-01-02T00:25:00Z",
        nav_status="untrusted",
        nav_reason_codes=["NAV_EVIDENCE_STALE"],
        nav_blocked_by=["nav_freshness:stale"],
        latest_nav_date="2026-12-31",
        expected_nav_date="2027-01-01",
    )
    nav_ds_h = next(ds for ds in art_hist_dup["datasets"] if ds["dataset_id"] == "pm.nav")
    nav_ds_h["checks"][0]["message"] = (
        "pm.nav is stale: latest NAV date 2026-12-31 precedes expected business day 2027-01-01."
    )
    art_hist_dup["datasets"].append(
        {
            "dataset_id": "pm.nav_history",
            "scope": {"account": "lx"},
            "status": "untrusted",
            "as_of_utc": "2027-01-02T00:25:00Z",
            "required_evidence_complete": False,
            "evidence_refs": [{"evidence_id": "pm-nav-audit-lx", "kind": "nav-duplicate-audit"}],
            "blocked_consumers": ["performance_report"],
            "reason_codes": ["NAV_HISTORY_DUPLICATE_OR_UNAVAILABLE"],
            "checks": [
                {
                    "check_id": "PM-NAV-002",
                    "status": "fail",
                    "severity": "blocking",
                    "reason_code": "NAV_HISTORY_DUPLICATE_OR_UNAVAILABLE",
                    "message": "pm.nav_history duplicate rows detected for account lx.",
                }
            ],
        }
    )
    st_h, ck_h, inc_h = _run_artifact_scenario(
        art_hist_dup,
        now_utc=datetime(2027, 1, 2, 0, 30, tzinfo=UTC),
    )
    for out in (st_h, ck_h):
        assert out["data"]["calendar_verified"] is True
        nav_chk = next(c for c in out["data"]["checks"] if c["domain"] == "nav")
        assert nav_chk["status"] == "blocked"
        blocker_by_code = {b["code"]: b for b in nav_chk["blockers"]}
        assert "NAV_HISTORY_UNTRUSTED" in blocker_by_code
        assert "NAV_HISTORY_DUPLICATE_OR_UNAVAILABLE" in blocker_by_code
        assert "NAV_EVIDENCE_STALE" not in blocker_by_code
        hist_msg = str(blocker_by_code["NAV_HISTORY_UNTRUSTED"].get("message") or "")
        assert "pm.nav is stale" not in hist_msg.lower()
        assert "2027-01-01" not in hist_msg
        assert "pm.nav_history" in hist_msg
    inc_by_code_h = {i["error_code"]: i for i in inc_h["incidents"]}
    assert "NAV_HISTORY_UNTRUSTED" in inc_by_code_h
    assert "NAV_HISTORY_DUPLICATE_OR_UNAVAILABLE" in inc_by_code_h
    assert "NAV_EVIDENCE_STALE" not in inc_by_code_h
    inc_hist_reason = str(inc_by_code_h["NAV_HISTORY_UNTRUSTED"].get("error_reason") or "")
    assert "pm.nav is stale" not in inc_hist_reason.lower()
    assert "2027-01-01" not in inc_hist_reason

    assert refresh_calls == []
    assert calls == []


def test_r1_03_performance_return_and_attribution_check_requested_bounds_against_static_coverage(
    monkeypatch,
    tmp_path: Path,
    capsys,
):
    calls = _forbid_opend_calendar(monkeypatch)
    storage, _data_dir, _ = _seed_sqlite_account(tmp_path, monkeypatch, accounts=("lx",))
    for d, val, nav in (
        (date(2024, 1, 2), 100000.0, 1.0),
        (date(2024, 1, 3), 100500.0, 1.005),
        (date(2024, 1, 4), 101000.0, 1.01),
        (date(2024, 1, 5), 101500.0, 1.015),
        (date(2027, 12, 30), 120000.0, 1.2),
        (date(2027, 12, 31), 121200.0, 1.212),
    ):
        storage.write_nav_record(
            NAVHistory(
                date=d,
                account="lx",
                total_value=val,
                shares=100000.0,
                nav=nav,
                details=_final_nav_details(d, observed_at_utc=f"{d.isoformat()}T16:12:00Z"),
            )
        )

    svc = PortfolioService(storage=storage)
    # 1. Requested end_date=2028-01-04 exceeds coverage even though actual end_point is 2027-12-31
    for cmd in (
        ["performance", "return", "--account", "lx", "--from", "2027-12-31", "--to", "2028-01-04", "--json"],
        [
            "performance",
            "attribution",
            "--account",
            "lx",
            "--from",
            "2027-12-31",
            "--to",
            "2028-01-04",
            "--group-by",
            "asset",
            "--json",
        ],
        # 2. Requested start_date=2023-12-29 precedes coverage even though actual anchor is 2024-01-02
        ["performance", "return", "--account", "lx", "--from", "2023-12-29", "--to", "2024-01-05", "--json"],
        [
            "performance",
            "attribution",
            "--account",
            "lx",
            "--from",
            "2023-12-29",
            "--to",
            "2024-01-05",
            "--group-by",
            "asset",
            "--json",
        ],
    ):
        rc = cli_main(cmd, service=svc)
        out = json.loads(capsys.readouterr().out)
        assert rc == 0, f"{cmd} failed: {out}"
        assert out["data"]["calendar_verified"] is False
        assert out["meta"]["calendar_verified"] is False
        assert any(g["code"] == "NAV_CALENDAR_CONFIG_INVALID" for g in out["data"]["gaps"])
        assert any(w["code"] == "NAV_CALENDAR_CONFIG_INVALID" for w in out["warnings"])
    assert calls == []


def test_r1_04_sync_status_service_defaults_to_offline_static_calendar_even_with_futu_profiles(
    monkeypatch,
    tmp_path: Path,
):
    from src.app.sync_status_service import SyncStatusService

    calls = _forbid_opend_calendar(monkeypatch)
    # futu.profiles IS populated and nav.calendar_source is NOT set
    storage, _data_dir, _ = _seed_sqlite_account(tmp_path, monkeypatch, accounts=("lx",))
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 12, 31),
            account="lx",
            total_value=100000.0,
            shares=100000.0,
            nav=1.0,
            details=_final_nav_details(date(2026, 12, 31), observed_at_utc="2027-01-01T00:12:00Z"),
        )
    )

    direct_sync = SyncStatusService(storage=storage)
    svc = PortfolioService(storage=storage)
    factory_sync = svc.sync_status_service()

    for sync_svc in (direct_sync, factory_sync):
        assert sync_svc.calendar.calendar_source == "static_exchange_calendar"
        st_2027 = sync_svc.get_status(accounts=["lx"], run_date=date(2027, 1, 2))
        assert st_2027["expected_nav_date"] == "2026-12-31"
        assert "calendar_error" not in st_2027

        st_2028 = sync_svc.get_status(accounts=["lx"], run_date=date(2028, 1, 4))
        assert st_2028["expected_nav_date"] is None
        assert st_2028.get("calendar_error")
        lx_gaps = st_2028["accounts"][0]["gaps"]
        assert any(g["code"] == "NAV_CALENDAR_CONFIG_INVALID" and g["severity"] == "blocker" for g in lx_gaps)

    assert calls == []


def test_r1_05_performance_nav_date_max_9999_12_31_does_not_overflow(
    monkeypatch,
    tmp_path: Path,
    capsys,
):
    calls = _forbid_opend_calendar(monkeypatch)
    storage, _data_dir, _ = _seed_sqlite_account(tmp_path, monkeypatch, accounts=("lx",))
    storage.write_nav_record(
        NAVHistory(
            date=date(9999, 12, 31),
            account="lx",
            total_value=100000.0,
            shares=100000.0,
            nav=1.0,
            details=_final_nav_details(date(9999, 12, 31), observed_at_utc="9999-12-31T16:12:00Z"),
        )
    )
    svc = PortfolioService(storage=storage)
    rc = cli_main(
        ["performance", "nav", "--account", "lx", "--date", "9999-12-31", "--json"],
        service=svc,
    )
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["data"]["calendar_verified"] is False
    assert out["meta"]["calendar_verified"] is False
    assert any(g["code"] == "NAV_CALENDAR_CONFIG_INVALID" for g in out["data"]["gaps"])
    assert any(w["code"] == "NAV_CALENDAR_CONFIG_INVALID" for w in out["warnings"])
    assert calls == []
