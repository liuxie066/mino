"""Comprehensive offline tests for Mino #175 (`mino incidents list` & `GET /incidents`)."""
from __future__ import annotations

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import sqlite3

from fastapi.testclient import TestClient
import pytest

from src import config as app_config
from src.app.cash_flow_effect_store import CashFlowEffectStore
from src.app.incident_service import IncidentService, _open_sqlite_readonly
from src.app.operation_state_store import OperationStateStore
from src.cli.main import main as cli_main
from src.domain.incidents import (
    EMPTY_BASELINE_CURSOR,
    IncidentCursorError,
    decode_cursor,
    encode_cursor,
    sanitize_instance_id,
)
from src.service.application import PortfolioService
from src.service.client import PortfolioServiceClient, PortfolioServiceResponseError, PortfolioServiceUnavailable
from src.service.http import create_app


ISO_MICRO_RE = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$"


def _write_clean_config(tmp_path: Path, data_dir: Path, extra_yaml: str = "") -> Path:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"storage:\n  backend: sqlite\ndata:\n  dir: {data_dir}\n{extra_yaml}",
        encoding="utf-8",
    )
    return cfg


def _set_isolated_env(monkeypatch: pytest.MonkeyPatch, cfg_path: Path, data_dir: Path) -> None:
    for key in list(os.environ):
        if key.startswith(("MINO_", "PM_", "PORTFOLIO_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    app_config.reload_config()


def test_empty_nonexistent_data_dir_creates_zero_files_and_returns_stable_cursor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    missing_dir = tmp_path / "never_created_data"
    cfg = _write_clean_config(tmp_path, missing_dir)
    _set_isolated_env(monkeypatch, cfg, missing_dir)

    svc = IncidentService(data_dir=missing_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 2, 0, tzinfo=UTC))
    first = svc.list_incidents()
    assert not missing_dir.exists()
    assert first["product"] == "mino"
    assert first["instance"] == "mino-local"
    assert first["read_only"] is True
    assert first["incidents"] == []
    assert first["count"] == 0
    assert first["has_more"] is False
    assert first["next_cursor"] == EMPTY_BASELINE_CURSOR

    # Repeated idle poll with --since returns identical stable cursor and still zero files.
    second = svc.list_incidents(since=first["next_cursor"])
    assert not missing_dir.exists()
    assert second["incidents"] == []
    assert second["next_cursor"] == EMPTY_BASELINE_CURSOR
    assert second["since"] == EMPTY_BASELINE_CURSOR


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "",
        "   ",
        "v2:abc",
        "v1:not!valid!base64",
        "v1:" + "e30",  # {} missing ts/fp
        "v1:eyJ0cyI6IjIwMjYtMTItMjRUMDA6MDA6MDBaIiwiZnAiOiJhIiwiZXh0cmEiOjF9",  # extra key
        "v1:eyJ0cyI6IjIwMjYtMTItMjQgMDA6MDA6MDAiLCJmcCI6IiJ9",  # non-UTC Z timestamp
        "v1:eyJ0cyI6IjIwMjYtMTItMjRUMDA6MDA6MDBaIiwiZnAiOiI" + "Y" * 200 + "In0",
    ],
)
def test_invalid_cursor_fails_closed(bad_cursor: str):
    with pytest.raises(IncidentCursorError):
        decode_cursor(bad_cursor)


def test_same_microsecond_pagination_and_reoccurrence_advancement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    # Create two distinct futu sync receipt failures with the EXACT same microsecond timestamp.
    ts_str = "2026-12-24T01:00:00.123456Z"
    for acc in ("acct-a", "acct-b"):
        d = data_dir / "futu_sync_receipts" / acc
        d.mkdir(parents=True)
        (d / "latest.json").write_text(
            json.dumps({
                "success": False,
                "partial_write_possible": False,
                "source_metadata": {"observed_at_utc": ts_str},
            }),
            encoding="utf-8",
        )

    svc = IncidentService(data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 2, 0, tzinfo=UTC))
    p1 = svc.list_incidents(limit=1)
    assert p1["count"] == 1
    assert p1["has_more"] is True
    ev1 = p1["incidents"][0]
    assert ev1["occurred_at"] == ts_str
    assert ev1["first_seen_at"] == ts_str

    p2 = svc.list_incidents(since=p1["next_cursor"], limit=1)
    assert p2["count"] == 1
    assert p2["has_more"] is False
    ev2 = p2["incidents"][0]
    assert ev2["fingerprint"] > ev1["fingerprint"]
    assert ev2["occurred_at"] == ts_str

    p3 = svc.list_incidents(since=p2["next_cursor"], limit=10)
    assert p3["count"] == 0
    assert p3["next_cursor"] == p2["next_cursor"]

    # Re-occurrence updates timestamp -> re-emitted on incremental pull
    later_ts = "2026-12-24T01:30:00.654321Z"
    (data_dir / "futu_sync_receipts" / "acct-a" / "latest.json").write_text(
        json.dumps({
            "success": False,
            "partial_write_possible": True,
            "source_metadata": {"observed_at_utc": later_ts},
        }),
        encoding="utf-8",
    )
    p4 = svc.list_incidents(since=p3["next_cursor"], limit=10)
    assert p4["count"] == 1
    assert p4["incidents"][0]["error_code"] == "FUTU_SYNC_PARTIAL_WRITE"
    assert p4["incidents"][0]["severity"] == "critical"
    assert p4["incidents"][0]["occurred_at"] == later_ts


def test_quality_artifact_reads_datasets_and_prevents_15m_refresh_spam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    (data_dir / "quality").mkdir(parents=True)
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    def _write_artifact(obs_iso: str) -> None:
        payload = {
            "schema_version": "investment.quality_status.v1",
            "producer": {
                "service": "portfolio-management",
                "policy_version": "quality-policy-v2-exact-cost",
                "instance_id": "prod-mino-1",
            },
            "observed_at_utc": obs_iso,
            "runtime": {
                "status": "unhealthy",
                "checks": [
                    {
                        "check_id": "RT-PM-002",
                        "status": "fail",
                        "scope": {"account": "demo"},
                        "observed_at_utc": obs_iso,
                        "reason_code": "SYNC_RECEIPT_STALE",
                        "expected": {"expected_by_utc": "2026-12-24T00:25:00Z"},
                        "evidence_refs": [],
                    },
                    {
                        "check_id": "RT-PM-003",
                        "status": "fail",
                        "scope": {"account": "demo"},
                        "observed_at_utc": obs_iso,
                        "reason_code": "SYNC_RECEIPT_STALE",
                        "expected": {"provider": "futu-openapi"},  # No expected_by_utc here!
                        "evidence_refs": [],
                    },
                ],
            },
            "datasets": [
                {
                    "dataset_id": "pm.futu_snapshot",
                    "scope": {"account": "demo"},
                    "status": "unavailable",
                    "as_of_utc": obs_iso,
                    "reason_codes": ["SYNC_RECEIPT_STALE"],
                    "blocked_consumers": ["official_nav"],
                    "freshness": {
                        "status": "stale",
                        "observed_at_utc": obs_iso,
                        "expected_by_utc": "2026-12-24T00:25:00Z",
                    },
                    "evidence_refs": [],
                },
                {
                    "dataset_id": "pm.cost_basis",
                    "scope": {"account": "demo"},
                    "status": "unavailable",
                    "as_of_utc": obs_iso,
                    "reason_codes": ["EXACT_COST_PROOF_VERSION_REQUIRED"],
                    "blocked_consumers": ["cost_report", "pnl_report"],
                    "freshness": {
                        "status": "stale",
                        "observed_at_utc": obs_iso,
                        "expected_by_utc": "2026-12-24T00:25:00Z",
                    },
                    "evidence_refs": [],
                },
                {
                    "dataset_id": "pm.nav_history",
                    "scope": {"account": "demo"},
                    "status": "untrusted",
                    "as_of_utc": obs_iso,
                    "reason_codes": ["NAV_HISTORY_DUPLICATE_OR_UNAVAILABLE"],
                    "blocked_consumers": ["performance_report"],
                    "evidence_refs": [{"evidence_id": "pm-nav-audit-demo", "kind": "nav-duplicate-audit", "observed_at_utc": obs_iso}],
                },
                {
                    "dataset_id": "pm.nav",
                    "scope": {"account": "demo"},
                    "status": "untrusted",
                    "as_of_utc": obs_iso,
                    "reason_codes": ["NAV_EVIDENCE_INCOMPLETE"],
                    "blocked_consumers": ["official_nav"],
                    "evidence_refs": [{"evidence_id": "pm-nav-demo-2026-12-23", "kind": "nav-details", "observed_at_utc": obs_iso}],
                },
            ],
            # Note: incidents[] intentionally has NO 'status' key, matching quality_artifact._incident!
            "incidents": [
                {
                    "incident_id": "pm-1234",
                    "fingerprint": "abc",
                    "subject_id": "pm.futu_snapshot",
                    "scope": {"account": "demo"},
                    "state": "new",
                    "severity": "blocking",
                    "reason_code": "SYNC_RECEIPT_STALE",
                    "first_seen_at_utc": obs_iso,
                    "last_seen_at_utc": obs_iso,
                }
            ],
        }
        (data_dir / "quality" / "status.v1.json").write_text(json.dumps(payload), encoding="utf-8")

    _write_artifact("2026-12-24T00:30:00Z")
    svc = IncidentService(data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 0, 31, tzinfo=UTC))
    r1 = svc.list_incidents()
    assert r1["instance"] == "prod-mino-1"  # Priority 3 from artifact when quality.instance_id is default!
    assert r1["count"] >= 4
    by_code = {item["error_code"]: item for item in r1["incidents"]}
    assert by_code["EXACT_COST_PROOF_VERSION_REQUIRED"]["severity"] == "medium"
    assert by_code["NAV_HISTORY_DUPLICATE_OR_UNAVAILABLE"]["suggested_readback_cmd"] == "./mino admin job nav-duplicates --account demo --json"
    assert by_code["NAV_EVIDENCE_INCOMPLETE"]["occurred_at"] == "2026-12-23T00:00:00.000000Z"

    # Simulate 15-minute quality-refresh advancing observed_at_utc with same unresolved condition -> ZERO spam!
    _write_artifact("2026-12-24T00:45:00Z")
    r2 = svc.list_incidents(since=r1["next_cursor"])
    assert r2["count"] == 0
    assert r2["next_cursor"] == r1["next_cursor"]


def test_duration_threshold_cursor_no_miss_listener_recovery_and_lease_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    # Seed via OperationStateStore (Beijing naive timestamps: 18:00 BJ == 10:00 UTC)
    store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    with store._connect() as conn:
        # 1. Holding case enters 'applying' at 10:00 UTC (18:00 BJ)
        conn.execute(
            """
            INSERT INTO holding_reconciliation_cases(
                case_key, record_id, account, identity_json, field, kind,
                blocks_official_nav, policy_version, current_json, proposed_json,
                record_digest, case_precondition_digest, evidence_json, state,
                created_at, updated_at
            ) VALUES ('c1', 'r1', 'demo', '{}', 'asset_name', 'missing_name', 1, 'v1', '{}', '{}', 'd1', 'p1', '{}', 'applying', '2026-12-24T18:00:00', '2026-12-24T18:00:00')
            """
        )
        # 2. Separate failure at 10:01 UTC (18:01 BJ) advances cursor to 10:01 UTC
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES ('demo', 'req-1', 'pending', 2, '2026-12-24T18:06:00', 'timeout', '2026-12-24T18:00:00', '2026-12-24T18:01:00', 'om_durable')
            """
        )
        # 3. futu_deal_listener disconnected at 18:00 BJ (10:00 UTC) with OLD verified latest_result from 14:00 BJ!
        conn.execute(
            """
            INSERT INTO futu_deal_listener(account, mapping, state_json)
            VALUES ('demo', 'acc_id:999999', ?)
            """,
            (
                json.dumps({
                    "connected": False,
                    "verified": False,
                    "fault_since": "2026-12-24T18:00:00",
                    "latest_result": {"status": "verified", "at": "2026-12-24T14:00:00"},
                }),
            ),
        )
        # 4. Recovered account in futu_deal_listener + stale futu_listener_fault outbox row WITHOUT -recovered row -> NO ghost alert!
        conn.execute(
            """
            INSERT INTO futu_deal_listener(account, mapping, state_json)
            VALUES ('recovered-acc', 'acc_id:888888', ?)
            """,
            (json.dumps({"connected": True, "verified": True}),),
        )
        conn.execute(
            """
            INSERT INTO operation_receipt_outbox(
                receipt_key, receipt_type, payload_json, status, attempt_count,
                next_attempt_at, send_started_at, created_at, updated_at
            ) VALUES (
                'listener-alert-old', 'futu_listener_fault', '{"account":"recovered-acc"}',
                'unknown', 1, '2026-12-24T17:00:00', '2026-12-24T16:50:00',
                '2026-12-24T16:50:00', '2026-12-24T16:55:00'
            )
            """
        )
        # 5. operation_receipt_outbox sending lease checked via send_started_at (18:00 BJ -> expires 10:05 UTC), NOT claimed_at (17:50 BJ)
        conn.execute(
            """
            INSERT INTO operation_receipt_outbox(
                receipt_key, receipt_type, payload_json, status, attempt_count,
                next_attempt_at, claimed_at, send_started_at, created_at, updated_at
            ) VALUES (
                'op-sending-1', 'holding_change', '{}', 'sending', 0,
                '2026-12-24T18:00:00', '2026-12-24T17:50:00', '2026-12-24T18:00:00',
                '2026-12-24T17:50:00', '2026-12-24T18:00:00'
            )
            """
        )
        # 6. nav_receipt_outbox sending lease checked via claimed_at (18:00 BJ -> expires 10:05 UTC)
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(
                receipt_key, payload_json, status, attempt_count,
                next_attempt_at, claimed_at, created_at, updated_at
            ) VALUES (
                'nav-sending-1', '{"dry_run": true}', 'sending', 0,
                '2026-12-24T18:00:00', '2026-12-24T18:00:00',
                '2026-12-24T17:59:00', '2026-12-24T18:00:00'
            )
            """
        )

    # Poll at 10:02 UTC: applying (<5m), listener (<180s), sending (<5m) are NOT yet faulted; only futu_refresh (10:01) & unknown outbox (08:55) emit.
    svc_1002 = IncidentService(data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 10, 2, tzinfo=UTC))
    r1 = svc_1002.list_incidents()
    codes_r1 = {i["error_code"] for i in r1["incidents"]}
    assert "FUTU_REFRESH_FAILING" in codes_r1
    assert "HOLDING_CASE_APPLYING_STUCK" not in codes_r1
    assert "FUTU_LISTENER_FAULT" not in codes_r1  # Neither demo (<180s) nor recovered-acc (ghost suppressed)!
    assert decode_cursor(r1["next_cursor"])[0] == datetime(2026, 12, 24, 10, 1, tzinfo=UTC)

    # Poll at 10:06 UTC with cursor from 10:01 UTC:
    # - demo listener crossed 180s at 10:03:00Z (> 10:01Z, NOT regressed to 06:00Z verified!) -> CAPTURED!
    # - holding_case applying crossed 5m at 10:05:00Z (> 10:01Z) -> CAPTURED!
    # - nav_receipt_outbox & operation_receipt_outbox sending crossed 5m at 10:05:00Z -> CAPTURED!
    svc_1006 = IncidentService(data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 10, 6, tzinfo=UTC))
    r2 = svc_1006.list_incidents(since=r1["next_cursor"])
    by_code_r2 = {i["error_code"]: i for i in r2["incidents"]}
    assert by_code_r2["FUTU_LISTENER_FAULT"]["occurred_at"] == "2026-12-24T10:03:00.000000Z"
    assert by_code_r2["FUTU_LISTENER_FAULT"]["first_seen_at"] == "2026-12-24T10:00:00.000000Z"
    assert by_code_r2["FUTU_LISTENER_FAULT"]["account"] == "demo"
    assert by_code_r2["HOLDING_CASE_APPLYING_STUCK"]["occurred_at"] == "2026-12-24T10:05:00.000000Z"
    assert by_code_r2["HOLDING_CASE_APPLYING_STUCK"]["suggested_readback_cmd"] == "./mino admin audit holdings cases --account demo --json"
    assert any(i["error_code"] == "RECEIPT_DELIVERY_UNKNOWN" and i["occurred_at"] == "2026-12-24T10:05:00.000000Z" for i in r2["incidents"])


def test_wal_sqlite_active_clean_readonly_dir_and_corrupt_mtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "wal_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES ('demo', 'wal-req', 'pending', 2, '2026-12-24T18:05:00', 'err', '2026-12-24T18:00:00', '2026-12-24T18:01:00', 'om_durable')
            """
        )

    # 1. Cleanly closed WAL DB (remove any residual -wal/-shm if present after checkpoint)
    c_ckpt = sqlite3.connect(op_db)
    try:
        c_ckpt.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        c_ckpt.close()
    for suffix in ("-wal", "-shm"):
        p = Path(f"{op_db}{suffix}")
        if p.exists():
            p.unlink()
    assert not Path(f"{op_db}-wal").exists() and not Path(f"{op_db}-shm").exists()

    svc = IncidentService(data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 12, 0, tzinfo=UTC))
    res_clean = svc.list_incidents()
    assert res_clean["count"] == 1
    assert res_clean["incidents"][0]["error_code"] == "FUTU_REFRESH_FAILING"
    assert not Path(f"{op_db}-wal").exists() and not Path(f"{op_db}-shm").exists()

    # 2. Read-only directory (chmod 0555)
    os.chmod(data_dir, 0o555)
    try:
        res_ro_dir = svc.list_incidents()
        assert res_ro_dir["count"] == 1
        assert res_ro_dir["warnings"] == []
    finally:
        os.chmod(data_dir, 0o755)

    # 3. Active WAL DB with live writer connection open
    writer = sqlite3.connect(op_db)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES ('acct2', 'wal-req-2', 'pending', 3, '2026-12-24T18:05:00', 'err', '2026-12-24T18:00:00', '2026-12-24T18:02:00', 'om_durable')
            """
        )
        writer.commit()
        res_active = svc.list_incidents()
        assert {i["account"] for i in res_active["incidents"]} == {"demo", "acct2"}
    finally:
        writer.close()

    # 4. Corrupt DB uses st_mtime (P2-R2-2) and leaks zero paths/tracebacks
    corrupt_dir = tmp_path / "corrupt_data"
    corrupt_dir.mkdir()
    corrupt_db = corrupt_dir / "mino_operation_state.sqlite3"
    corrupt_db.write_bytes(b"not-a-valid-sqlite-header")
    fixed_mtime = datetime(2026, 12, 24, 3, 45, 12, tzinfo=UTC).timestamp()
    os.utime(corrupt_db, (fixed_mtime, fixed_mtime))

    svc_corrupt = IncidentService(data_dir=corrupt_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 4, 0, tzinfo=UTC))
    res_corrupt = svc_corrupt.list_incidents()
    assert res_corrupt["count"] == 1
    ev = res_corrupt["incidents"][0]
    assert ev["error_code"] == "STORAGE_STATE_UNREADABLE"
    assert ev["occurred_at"] == "2026-12-24T03:45:12.000000Z"
    assert len(res_corrupt["warnings"]) == 1
    assert str(corrupt_dir) not in json.dumps(res_corrupt)


def test_nav_receipt_blocking_statuses_top_level_crash_and_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    with store._connect() as conn:
        # Run 1: acct-a blocked with holdings_preflight_failed, acct-b failed with recovery_required
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(receipt_key, payload_json, status, attempt_count, next_attempt_at, created_at, updated_at)
            VALUES ('nav:run1', ?, 'sent', 1, '2026-12-24T08:15:00', '2026-12-24T08:15:00', '2026-12-24T08:15:05')
            """,
            (
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "partial",
                    "date": "2026-12-23",
                    "items": [
                        {"account": "acct-a", "status": "holdings_preflight_failed", "success": False, "total_value": "9999999.99"},
                        {"account": "acct-b", "status": "recovery_required", "success": False, "nav": "1.2345"},
                    ],
                }),
            ),
        )
        # Run 2: acct-a later succeeds on same nav_date -> clears acct-a failure!
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(receipt_key, payload_json, status, attempt_count, next_attempt_at, created_at, updated_at)
            VALUES ('nav:run2', ?, 'sent', 1, '2026-12-24T08:30:00', '2026-12-24T08:30:00', '2026-12-24T08:30:05')
            """,
            (
                json.dumps({
                    "dry_run": False,
                    "success": True,
                    "status": "ok",
                    "date": "2026-12-23",
                    "items": [{"account": "acct-a", "status": "recorded", "success": True}],
                }),
            ),
        )
        # Run 3: top-level crash with items: [] on 2026-12-24
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(receipt_key, payload_json, status, attempt_count, next_attempt_at, created_at, updated_at)
            VALUES ('nav:run3', ?, 'sent', 1, '2026-12-24T09:00:00', '2026-12-24T09:00:00', '2026-12-24T09:00:05')
            """,
            (
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "failed",
                    "date": "2026-12-24",
                    "items": [],
                    "summary": {"failed": 1},
                    "error": "Bearer secret-token-999",
                }),
            ),
        )

    svc = IncidentService(data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 12, 0, tzinfo=UTC))
    res = svc.list_incidents()
    accounts = {i["account"] for i in res["incidents"]}
    assert "acct-a" not in accounts  # Recovered by Run 2
    assert "acct-b" in accounts
    assert None in accounts  # Top-level crash global incident
    raw_dump = json.dumps(res)
    assert "9999999.99" not in raw_dump
    assert "secret-token-999" not in raw_dump


def test_cash_flow_effects_custom_path_scan_runs_receipts_compensation_and_strict_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    custom_effects_db = tmp_path / "custom_effects" / "cf_effects.sqlite3"
    cfg = _write_clean_config(
        tmp_path,
        data_dir,
        extra_yaml=f"cash_flow:\n  effects:\n    db_path: {custom_effects_db}\n",
    )
    _set_isolated_env(monkeypatch, cfg, data_dir)

    # Initialize cash_flow_effects.sqlite3 at custom path
    eff_store = CashFlowEffectStore.initialize(cutover_date="2026-07-01", db_path=custom_effects_db, data_dir=data_dir)
    with eff_store._connect() as conn:
        # Normal pending (excluded) + compensation_pending (included)
        conn.execute(
            """
            INSERT INTO cash_flow_effects(
                effect_id, effect_kind, record_id, version, account, broker, currency,
                signed_amount, flow_date, hash_contract_version, source_hash, source_json,
                state, mode, created_at, updated_at
            ) VALUES
            ('e-ok', 'cash_flow', 'r-ok', 1, 'demo', '中金', 'CNY', '555555', '2026-08-01', 'cash-flow-effects.v1', 'h1', '{}', 'pending', 'pending_choice', '2026-12-24T10:00:00', '2026-12-24T10:00:00'),
            ('e-comp', 'cash_flow', 'r-comp', 1, '--inject;rm', '富途', 'USD', '888888.88', '2026-08-02', 'cash-flow-effects.v1', 'h2', '{"secret":"cli_secret_xyz"}', 'compensation_pending', 'pending_choice', '2026-12-24T10:00:00', '2026-12-24T10:05:00')
            """
        )
        # Failed scan run with malicious scope (never interpolated!)
        conn.execute(
            """
            INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error)
            VALUES ('scan-1', 'account:../evil;secret=123', '2026-12-24T10:00:00', '2026-12-24T10:02:00', 'failed', 'Bearer sk-leak-999 acc_id=987654321')
            """
        )
        # Invalid receipt + repeated failed receipt
        conn.execute(
            """
            INSERT INTO cash_flow_effect_receipts(receipt_key, receipt_type, payload_json, status, attempt_count, last_error, created_at, updated_at)
            VALUES
            ('rcpt-inv', 'discovery', '{"asset_id":"NVDA"}', 'invalid', 1, 'bad', '2026-12-24T10:00:00', '2026-12-24T10:03:00'),
            ('rcpt-fail1', 'discovery', '{}', 'failed', 1, 'transient', '2026-12-24T10:00:00', '2026-12-24T10:03:00'),
            ('rcpt-fail2', 'discovery', '{}', 'failed', 2, 'persisted', '2026-12-24T10:00:00', '2026-12-24T10:04:00')
            """
        )

    # compensation_tasks.jsonl (prepared & resolved excluded, pending included, ZERO locks/ created!)
    (data_dir / "compensation_tasks.jsonl").write_text(
        "\n".join([
            json.dumps({"event": "CREATED", "task_id": "t-prep", "account": "demo", "status": "prepared", "created_at": "2026-12-24T10:00:00", "updated_at": "2026-12-24T10:00:00"}),
            json.dumps({"event": "CREATED", "task_id": "t-res", "account": "demo", "status": "pending", "created_at": "2026-12-24T10:00:00", "updated_at": "2026-12-24T10:00:00"}),
            json.dumps({"event": "STATUS", "task_id": "t-res", "status": "resolved", "updated_at": "2026-12-24T10:01:00"}),
            json.dumps({"event": "CREATED", "task_id": "t-open", "account": "demo", "status": "pending", "payload": {"asset_id": "NVDA", "quantity": "12345"}, "error": "acc_id=987654321", "created_at": "2026-12-24T10:00:00", "updated_at": "2026-12-24T10:06:00"}),
        ]) + "\n",
        encoding="utf-8",
    )

    # Also test event inbox expired claimed + futu_refresh_inbox stuck running (attempt_count=1)
    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    with op_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO holding_event_inbox(
                event_id, event_type, file_token, table_id, action_list_json,
                payload_digest, state, attempt_count, next_attempt_at, claimed_at,
                received_at, updated_at
            ) VALUES ('ev-stuck', 'record_changed', 'ft_secret_tok', 'tbl_secret_id', '[]', 'd', 'claimed', 0, '2026-12-24T10:00:00', '2026-12-24T10:00:00', '2026-12-24T10:00:00', '2026-12-24T10:00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                created_at, updated_at, source
            ) VALUES ('demo', 'req-stuck-1', 'running', 1, '2026-12-24T10:00:00', '2026-12-24T10:00:00', '2026-12-24T10:00:00', 'om_durable')
            """
        )

    assert not (data_dir / "locks").exists() or not any((data_dir / "locks").glob("*compensation*"))
    svc = IncidentService(data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 12, 0, tzinfo=UTC))
    res = svc.list_incidents()
    codes = {i["error_code"] for i in res["incidents"]}
    assert {
        "CASH_FLOW_EFFECT_COMPENSATION_PENDING",
        "CASH_FLOW_SCAN_FAILED",
        "CASH_FLOW_RECEIPT_DELIVERY_UNKNOWN",
        "CASH_FLOW_RECEIPT_DELIVERY_FAILED",
        "COMPENSATION_TASK_UNRESOLVED",
        "HOLDING_EVENT_CLAIM_EXPIRED",
        "FUTU_REFRESH_RUNNING_STUCK",
    }.issubset(codes)

    # Malicious account downgraded safely
    comp_ev = next(i for i in res["incidents"] if i["error_code"] == "CASH_FLOW_EFFECT_COMPENSATION_PENDING")
    assert comp_ev["account"] is None
    assert comp_ev["suggested_readback_cmd"] == "./mino admin audit cash-flow effects list --json"

    # Zero canary leakage across entire JSON payload
    dumped = json.dumps(res)
    for canary in (
        "cli_secret_xyz",
        "sk-leak-999",
        "987654321",
        "888888.88",
        "555555",
        "NVDA",
        "12345",
        "ft_secret_tok",
        "tbl_secret_id",
        "--inject;rm",
        "../evil",
        str(tmp_path),
    ):
        assert canary not in dumped, f"leaked canary: {canary}"

    # Verify zero compensation lock files created
    if (data_dir / "locks").exists():
        assert not any("compensation" in p.name for p in (data_dir / "locks").iterdir())


def test_http_endpoint_loopback_isolation_and_cli_service_first_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir, extra_yaml="quality:\n  instance_id: prod-host-a\n")
    _set_isolated_env(monkeypatch, cfg, data_dir)

    # Seed one incident + legacy warning scenario in another dir
    d = data_dir / "futu_sync_receipts" / "demo"
    d.mkdir(parents=True)
    (d / "latest.json").write_text(
        json.dumps({"success": False, "source_metadata": {"observed_at_utc": "2026-12-24T01:00:00Z"}}),
        encoding="utf-8",
    )

    service = PortfolioService()
    app = create_app(service=service)
    client = TestClient(app, client=("127.0.0.1", 50000))
    remote_client = TestClient(app, client=("10.0.0.9", 50000))

    # 0. Non-loopback peer is rejected with 403 LOOPBACK_ONLY_ROUTE
    denied = remote_client.get("/incidents")
    assert denied.status_code == 403
    assert denied.json()["error_code"] == "LOOPBACK_ONLY_ROUTE"

    # 1. Loopback GET /incidents works & sets Cache-Control: no-store
    resp = client.get("/incidents")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["success"] is True
    assert body["instance"] == "prod-host-a"
    assert body["count"] == 1

    # 2. Invalid cursor returns HTTP 400 INVALID_CURSOR
    bad = client.get("/incidents", params={"since": "bad-cursor"})
    assert bad.status_code == 400
    assert bad.json()["error_code"] == "INVALID_CURSOR"

    # 3. CLI service-first works even when MINO_DATA_DIR & MINO_CONFIG_FILE are set (P1-1!)
    def _fake_list_incidents(self, *, since=None, limit=100):
        r = client.get("/incidents", params={"since": since, "limit": limit} if since is not None else {"limit": limit})
        if r.status_code >= 400:
            err = r.json()
            raise PortfolioServiceResponseError(
                f"HTTP {r.status_code}",
                status_code=r.status_code,
                error_code=err.get("error_code"),
                error_message=err.get("message"),
            )
        return r.json()

    monkeypatch.setattr(PortfolioServiceClient, "list_incidents", _fake_list_incidents)
    rc = cli_main(["incidents", "list", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["success"] is True
    assert out["meta"]["transport"] == "http_service"
    assert "success" not in out["data"]
    assert "warnings" not in out["data"]
    assert out["data"]["count"] == 1

    # 4. HTTP 400 INVALID_CURSOR maps to CLI INVALID_CURSOR (exit 2)
    rc_bad = cli_main(["incidents", "list", "--since", "bad-cursor", "--json"])
    assert rc_bad == 2
    out_bad = json.loads(capsys.readouterr().out)
    assert out_bad["error"]["code"] == "INVALID_CURSOR"

    # 5. CLI explicit --data-dir bypasses local service -> direct_readonly
    rc_dir = cli_main(["incidents", "list", "--data-dir", str(data_dir), "--json"])
    assert rc_dir == 0
    out_dir = json.loads(capsys.readouterr().out)
    assert out_dir["meta"]["transport"] == "direct_readonly"

    # 6. Service unavailable falls back cleanly -> direct_fallback_unavailable
    monkeypatch.setattr(
        PortfolioServiceClient,
        "list_incidents",
        lambda self, **kw: (_ for _ in ()).throw(PortfolioServiceUnavailable("conn refused")),
    )
    rc_fb = cli_main(["incidents", "list", "--json"])
    assert rc_fb == 0
    out_fb = json.loads(capsys.readouterr().out)
    assert out_fb["meta"]["transport"] == "direct_fallback_unavailable"

    # 7. Default URL HTTP 404 + Mino /health -> direct_fallback_http_404; explicit --service-url 404 -> fail closed!
    monkeypatch.setattr(
        PortfolioServiceClient,
        "list_incidents",
        lambda self, **kw: (_ for _ in ()).throw(PortfolioServiceResponseError("HTTP 404", status_code=404)),
    )
    monkeypatch.setattr(PortfolioServiceClient, "is_available", lambda self: True)
    rc_404_ok = cli_main(["incidents", "list", "--json"])
    assert rc_404_ok == 0
    out_404_ok = json.loads(capsys.readouterr().out)
    assert out_404_ok["meta"]["transport"] == "direct_fallback_http_404"

    rc_404_explicit = cli_main(["incidents", "list", "--service-url", "http://127.0.0.1:19999", "--json"])
    assert rc_404_explicit == 1
    out_404_exp = json.loads(capsys.readouterr().out)
    assert out_404_exp["error"]["code"] == "INCIDENTS_ENDPOINT_UNAVAILABLE"

    # 8. Legacy env PORTFOLIO_SERVICE_URL also blocks 404 fallback (P2-R2-3)
    monkeypatch.setenv("PORTFOLIO_SERVICE_URL", "http://127.0.0.1:19999")
    rc_404_env = cli_main(["incidents", "list", "--json"])
    assert rc_404_env == 1
    out_404_env = json.loads(capsys.readouterr().out)
    assert out_404_env["error"]["code"] == "INCIDENTS_ENDPOINT_UNAVAILABLE"
    monkeypatch.delenv("PORTFOLIO_SERVICE_URL", raising=False)

    # 9. Table, CSV, --schema, and FORMAT_CONFLICT
    rc_tbl = cli_main(["incidents", "list", "--no-service"])
    assert rc_tbl == 0
    assert "FUTU_SYNC_FAILED" in capsys.readouterr().out

    rc_csv = cli_main(["incidents", "list", "--no-service", "--format", "csv"])
    assert rc_csv == 0
    csv_out = capsys.readouterr().out
    assert csv_out.startswith("product,instance,severity,error_code,fingerprint,")
    assert "FUTU_SYNC_FAILED" in csv_out

    rc_schema = cli_main(["incidents", "list", "--schema"])
    assert rc_schema == 0
    schema_obj = json.loads(capsys.readouterr().out)
    assert schema_obj["command"] == "mino incidents list"
    assert schema_obj["mutating"] is False

    rc_conflict = cli_main(["incidents", "list", "--no-service", "--json", "--format", "csv"])
    assert rc_conflict == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "FORMAT_CONFLICT"


def test_legacy_operation_db_emits_warning_without_creating_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "legacy_data"
    data_dir.mkdir()
    (data_dir / "pm_operation_state.sqlite3").write_bytes(b"placeholder")
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    svc = IncidentService(data_dir=data_dir)
    res = svc.list_incidents()
    assert not (data_dir / "mino_operation_state.sqlite3").exists()
    assert any(w["code"] == "LEGACY_MIGRATION_REQUIRED" for w in res["warnings"])
    assert str(data_dir) not in json.dumps(res)


def test_sqlite_readonly_connections_always_closed_including_corrupt_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "fd_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    OperationStateStore(db_path=op_db, data_dir=data_dir)
    corrupt_effects = data_dir / "cash_flow_effects.sqlite3"
    corrupt_effects.write_bytes(b"corrupt-sqlite-bytes")

    opened: list[object] = []
    closed: list[object] = []
    real_connect = sqlite3.connect

    class _TrackedConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def close(self) -> None:
            closed.append(self)
            self._inner.close()

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        def __setattr__(self, name: str, value) -> None:
            if name == "_inner":
                super().__setattr__(name, value)
            else:
                setattr(self._inner, name, value)

    def _tracking_connect(*args, **kwargs):
        wrapped = _TrackedConn(real_connect(*args, **kwargs))
        opened.append(wrapped)
        return wrapped

    monkeypatch.setattr("src.app.incident_service.sqlite3.connect", _tracking_connect)
    svc = IncidentService(data_dir=data_dir)
    res = svc.list_incidents()
    assert len(opened) >= 2
    assert len(closed) == len(opened)
    assert any(i["error_code"] == "STORAGE_STATE_UNREADABLE" for i in res["incidents"])
    for item in res["incidents"]:
        assert re.fullmatch(ISO_MICRO_RE, item["occurred_at"])
        assert re.fullmatch(ISO_MICRO_RE, item["first_seen_at"])


def test_quality_freshness_stale_with_old_receipt_evidence_and_clock_skew_anti_poisoning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "data"
    (data_dir / "quality").mkdir(parents=True)
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    # Part A: Real PMQualityService attaches old futu-sync-receipt evidence to SYNC_RECEIPT_STALE.
    # Caller already polled up to 2026-12-23T12:00:00Z (AFTER old receipt 2026-12-23T00:10:00Z).
    prior_cursor = encode_cursor(datetime(2026, 12, 23, 12, 0, tzinfo=UTC), "prior-fp")

    def _write_stale_artifact(*, obs_iso: str, expected_by_iso: str, reason: str, receipt_obs_iso: str) -> None:
        receipt_ev = [{
            "evidence_id": "pm-sync-old",
            "kind": "futu-sync-receipt",
            "observed_at_utc": receipt_obs_iso,
        }]
        payload = {
            "schema_version": "investment.quality_status.v1",
            "producer": {"service": "portfolio-management", "instance_id": "prod-mino-1"},
            "observed_at_utc": obs_iso,
            "runtime": {
                "status": "unhealthy",
                "checks": [
                    {
                        "check_id": "RT-PM-002",
                        "status": "fail",
                        "scope": {"account": "demo"},
                        "observed_at_utc": obs_iso,
                        "reason_code": reason,
                        "expected": {"expected_by_utc": expected_by_iso},
                        "evidence_refs": receipt_ev,
                    },
                    {
                        "check_id": "RT-PM-003",
                        "status": "fail",
                        "scope": {"account": "demo"},
                        "observed_at_utc": obs_iso,
                        "reason_code": reason,
                        "expected": {"provider": "futu-openapi"},
                        "evidence_refs": receipt_ev,
                    },
                ],
            },
            "datasets": [
                {
                    "dataset_id": "pm.futu_snapshot",
                    "scope": {"account": "demo"},
                    "status": "unavailable",
                    "as_of_utc": receipt_obs_iso,
                    "reason_codes": [reason],
                    "blocked_consumers": ["official_nav"],
                    "freshness": {
                        "status": "stale" if reason == "SYNC_RECEIPT_STALE" else "unknown",
                        "observed_at_utc": receipt_obs_iso,
                        "expected_by_utc": expected_by_iso,
                    },
                    "evidence_refs": receipt_ev,
                },
                {
                    "dataset_id": "pm.futu_sync",
                    "scope": {"account": "demo"},
                    "status": "unavailable",
                    "as_of_utc": receipt_obs_iso,
                    "reason_codes": [reason],
                    "blocked_consumers": ["official_nav"],
                    "freshness": {
                        "status": "stale" if reason == "SYNC_RECEIPT_STALE" else "unknown",
                        "observed_at_utc": receipt_obs_iso,
                        "expected_by_utc": expected_by_iso,
                    },
                    "evidence_refs": receipt_ev,
                },
            ],
            "incidents": [],
        }
        (data_dir / "quality" / "status.v1.json").write_text(json.dumps(payload), encoding="utf-8")

    _write_stale_artifact(
        obs_iso="2026-12-24T00:30:00Z",
        expected_by_iso="2026-12-24T00:25:00Z",
        reason="SYNC_RECEIPT_STALE",
        receipt_obs_iso="2026-12-23T00:10:00Z",
    )
    svc_morning = IncidentService(data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 0, 31, tzinfo=UTC))
    r1 = svc_morning.list_incidents(since=prior_cursor)
    stale_events = [i for i in r1["incidents"] if i["error_code"] == "SYNC_RECEIPT_STALE"]
    assert len(stale_events) == 2  # quality_runtime + quality dataset
    assert all(ev["occurred_at"] == "2026-12-24T00:25:00.000000Z" for ev in stale_events)

    # 15-minute refresh within the same missed window -> zero duplicate noise.
    _write_stale_artifact(
        obs_iso="2026-12-24T00:45:00Z",
        expected_by_iso="2026-12-24T00:25:00Z",
        reason="SYNC_RECEIPT_STALE",
        receipt_obs_iso="2026-12-23T00:10:00Z",
    )
    r_quiet = IncidentService(
        data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 0, 46, tzinfo=UTC)
    ).list_incidents(since=r1["next_cursor"])
    assert r_quiet["count"] == 0
    assert r_quiet["next_cursor"] == r1["next_cursor"]

    # Next missed window advances expected_by_utc -> re-emitted cleanly.
    _write_stale_artifact(
        obs_iso="2026-12-24T09:30:00Z",
        expected_by_iso="2026-12-24T09:25:00Z",
        reason="SYNC_RECEIPT_STALE",
        receipt_obs_iso="2026-12-23T00:10:00Z",
    )
    r_next_win = IncidentService(
        data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 9, 31, tzinfo=UTC)
    ).list_incidents(since=r_quiet["next_cursor"])
    assert len(r_next_win["incidents"]) == 2
    assert all(ev["occurred_at"] == "2026-12-24T09:25:00.000000Z" for ev in r_next_win["incidents"])

    # Part B: Future timestamp in SYNC_RECEIPT_CLOCK_SKEW & failed futu sync receipt must NOT poison next_cursor.
    skew_dir = data_dir / "futu_sync_receipts" / "skew-acc"
    skew_dir.mkdir(parents=True)
    (skew_dir / "latest.json").write_text(
        json.dumps({
            "success": False,
            "completed_at_utc": "2026-12-24T09:30:00Z",
            "source_metadata": {"observed_at_utc": "2026-12-24T12:00:00Z"},  # +2.5h future!
        }),
        encoding="utf-8",
    )
    _write_stale_artifact(
        obs_iso="2026-12-24T09:31:00Z",
        expected_by_iso="2026-12-24T09:25:00Z",
        reason="SYNC_RECEIPT_CLOCK_SKEW",
        receipt_obs_iso="2026-12-24T12:00:00Z",  # +2.5h future!
    )
    now_skew = datetime(2026, 12, 24, 9, 32, tzinfo=UTC)
    r_skew = IncidentService(data_dir=data_dir, now_utc_factory=lambda: now_skew).list_incidents()
    assert any(i["error_code"] == "SYNC_RECEIPT_CLOCK_SKEW" for i in r_skew["incidents"])
    assert any(i["error_code"] == "FUTU_SYNC_FAILED" and i["account"] == "skew-acc" for i in r_skew["incidents"])
    cursor_ts, _ = decode_cursor(r_skew["next_cursor"])
    assert cursor_ts <= now_skew
    for item in r_skew["incidents"]:
        assert item["occurred_at"] <= "2026-12-24T09:32:00.000000Z"

    # Subsequent normal incident at 09:40Z must NOT be swallowed by the cursor.
    normal_dir = data_dir / "futu_sync_receipts" / "normal-acc"
    normal_dir.mkdir(parents=True)
    (normal_dir / "latest.json").write_text(
        json.dumps({
            "success": False,
            "source_metadata": {"observed_at_utc": "2026-12-24T09:40:00Z"},
        }),
        encoding="utf-8",
    )
    r_after = IncidentService(
        data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 9, 41, tzinfo=UTC)
    ).list_incidents(since=r_skew["next_cursor"])
    assert [i["account"] for i in r_after["incidents"]] == ["normal-acc"]
    assert r_after["incidents"][0]["occurred_at"] == "2026-12-24T09:40:00.000000Z"


def test_nav_receipt_completed_clears_top_level_crash_and_emits_daily_nav_job_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    with store._connect() as conn:
        # Top-level crash on 2026-12-24 later cleared by real DailyNavJobService status="completed"
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(receipt_key, payload_json, status, attempt_count, next_attempt_at, created_at, updated_at)
            VALUES ('nav:crash1', ?, 'sent', 1, '2026-12-24T08:10:00', '2026-12-24T08:10:00', '2026-12-24T08:10:05')
            """,
            (json.dumps({"dry_run": False, "success": False, "status": "failed", "date": "2026-12-24", "items": []}),),
        )
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(receipt_key, payload_json, status, attempt_count, next_attempt_at, created_at, updated_at)
            VALUES ('nav:recover1', ?, 'sent', 1, '2026-12-24T08:20:00', '2026-12-24T08:20:00', '2026-12-24T08:20:05')
            """,
            (json.dumps({"dry_run": False, "success": True, "status": "completed", "date": "2026-12-24", "items": []}),),
        )
        # Top-level crash on 2026-12-22 cleared by skipped_no_accounts
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(receipt_key, payload_json, status, attempt_count, next_attempt_at, created_at, updated_at)
            VALUES ('nav:crash2', ?, 'sent', 1, '2026-12-22T08:10:00', '2026-12-22T08:10:00', '2026-12-22T08:10:05')
            """,
            (json.dumps({"dry_run": False, "success": False, "status": "failed", "date": "2026-12-22", "items": []}),),
        )
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(receipt_key, payload_json, status, attempt_count, next_attempt_at, created_at, updated_at)
            VALUES ('nav:recover2', ?, 'sent', 1, '2026-12-22T08:20:00', '2026-12-22T08:20:00', '2026-12-22T08:20:05')
            """,
            (json.dumps({"dry_run": False, "success": True, "status": "skipped_no_accounts", "date": "2026-12-22", "items": []}),),
        )
        # Real blocking statuses with success=False -> DAILY_NAV_JOB_BLOCKED; hard failures -> DAILY_NAV_JOB_FAILED
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(receipt_key, payload_json, status, attempt_count, next_attempt_at, created_at, updated_at)
            VALUES ('nav:mixed', ?, 'sent', 1, '2026-12-23T08:15:00', '2026-12-23T08:15:00', '2026-12-23T08:15:05')
            """,
            (
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "completed",
                    "date": "2026-12-23",
                    "items": [
                        {"account": "acct-preflight", "status": "holdings_preflight_failed", "success": False},
                        {"account": "acct-dup", "status": "nav_history_duplicate", "success": False},
                        {"account": "acct-recovery", "status": "recovery_required", "success": False},
                        {"account": "acct-failed", "status": "failed", "success": False},
                    ],
                }),
            ),
        )

    svc = IncidentService(data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 12, 0, tzinfo=UTC))
    res = svc.list_incidents()
    by_account = {i["account"]: i for i in res["incidents"]}
    assert None not in by_account  # Both top-level crashes cleared by completed / skipped_no_accounts!
    assert by_account["acct-preflight"]["error_code"] == "DAILY_NAV_JOB_BLOCKED"
    assert by_account["acct-preflight"]["severity"] == "high"
    assert by_account["acct-dup"]["error_code"] == "DAILY_NAV_JOB_BLOCKED"
    assert by_account["acct-dup"]["severity"] == "high"
    assert by_account["acct-recovery"]["error_code"] == "DAILY_NAV_JOB_FAILED"
    assert by_account["acct-recovery"]["severity"] == "critical"
    assert by_account["acct-failed"]["error_code"] == "DAILY_NAV_JOB_FAILED"
    assert by_account["acct-failed"]["severity"] == "high"


def test_cli_default_port_non_mino_404_html_fails_closed_without_body_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    # Non-Mino HTTP service on default 127.0.0.1:8765 returns 404 on /incidents and 404 HTML on /health.
    # Notice we do NOT mock PortfolioServiceClient.is_available!
    monkeypatch.setattr(
        PortfolioServiceClient,
        "list_incidents",
        lambda self, **kw: (_ for _ in ()).throw(PortfolioServiceResponseError("HTTP 404", status_code=404)),
    )
    monkeypatch.setattr(
        PortfolioServiceClient,
        "health",
        lambda self: (_ for _ in ()).throw(
            PortfolioServiceResponseError(
                "service returned non-JSON response: <html>SECRET_NON_MINO_BODY</html>",
                status_code=404,
            )
        ),
    )

    rc = cli_main(["incidents", "list", "--json"])
    captured = capsys.readouterr()
    assert rc == 1
    out = json.loads(captured.out)
    assert out["success"] is False
    assert out["status"] == "unavailable"
    assert out["error"]["code"] == "INCIDENTS_ENDPOINT_UNAVAILABLE"
    assert "SECRET_NON_MINO_BODY" not in captured.out
    assert "SECRET_NON_MINO_BODY" not in captured.err


def test_futu_sync_partial_write_merges_with_quality_artifact_single_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "data"
    (data_dir / "quality").mkdir(parents=True)
    receipt_dir = data_dir / "futu_sync_receipts" / "demo"
    receipt_dir.mkdir(parents=True)
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    ts = "2026-12-24T01:00:00Z"
    (receipt_dir / "latest.json").write_text(
        json.dumps({
            "success": False,
            "partial_write_possible": True,
            "source_metadata": {"observed_at_utc": ts},
        }),
        encoding="utf-8",
    )
    (data_dir / "quality" / "status.v1.json").write_text(
        json.dumps({
            "schema_version": "investment.quality_status.v1",
            "producer": {"service": "portfolio-management", "instance_id": "prod-mino-1"},
            "observed_at_utc": "2026-12-24T01:05:00Z",
            "runtime": {
                "status": "unhealthy",
                "checks": [
                    {
                        "check_id": "RT-PM-002",
                        "status": "fail",
                        "scope": {"account": "demo"},
                        "observed_at_utc": "2026-12-24T01:05:00Z",
                        "reason_code": "PM_SYNC_WINDOW_FAILED",
                        "evidence_refs": [{"kind": "futu-sync-receipt", "observed_at_utc": ts}],
                    }
                ],
            },
            "datasets": [
                {
                    "dataset_id": "pm.futu_sync",
                    "scope": {"account": "demo"},
                    "status": "unavailable",
                    "as_of_utc": ts,
                    "reason_codes": ["FUTU_SYNC_INCOMPLETE"],
                    "blocked_consumers": ["official_nav"],
                    "evidence_refs": [{"kind": "futu-sync-receipt", "observed_at_utc": ts}],
                }
            ],
            "incidents": [],
        }),
        encoding="utf-8",
    )

    svc = IncidentService(data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 1, 10, tzinfo=UTC))
    res = svc.list_incidents()
    assert res["count"] == 1
    ev = res["incidents"][0]
    assert ev["error_code"] == "FUTU_SYNC_PARTIAL_WRITE"
    assert ev["severity"] == "critical"
    assert ev["occurrence_count"] == 3


def test_leading_hyphen_instance_id_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    assert sanitize_instance_id("-bad-inst") is None
    assert sanitize_instance_id("--flag") is None
    assert sanitize_instance_id("prod-mino-1") == "prod-mino-1"

    svc = IncidentService(data_dir=data_dir, instance_id="-bad-inst")
    assert svc.list_incidents()["instance"] == "mino-local"


def test_symlinked_wal_sqlite_checks_resolved_sidecars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    real_dir = tmp_path / "real_storage"
    real_dir.mkdir()
    data_dir = tmp_path / "link_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    real_db = real_dir / "target_op_state.sqlite3"
    store = OperationStateStore(db_path=real_db, data_dir=real_dir)
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES ('demo', 'sym-req', 'pending', 2, '2026-12-24T18:05:00', 'err', '2026-12-24T18:00:00', '2026-12-24T18:01:00', 'om_durable')
            """
        )

    symlink_db = data_dir / "mino_operation_state.sqlite3"
    symlink_db.symlink_to(real_db)

    writer = sqlite3.connect(real_db)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES ('acct2', 'sym-req-2', 'pending', 2, '2026-12-24T18:05:00', 'err', '2026-12-24T18:00:00', '2026-12-24T18:02:00', 'om_durable')
            """
        )
        writer.commit()

        # Sidecars live next to resolved target, NOT next to the symlink.
        assert Path(f"{real_db}-wal").exists()
        assert not Path(f"{symlink_db}-wal").exists()

        # Normal read through symlink sees committed WAL rows.
        svc = IncidentService(data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 24, 12, 0, tzinfo=UTC))
        res = svc.list_incidents()
        assert {i["account"] for i in res["incidents"]} == {"demo", "acct2"}

        # If mode=ro fails while target -wal exists, _open_sqlite_readonly MUST NOT fall back to immutable=1.
        attempted_uris: list[str] = []

        def _failing_connect(database, *args, **kwargs):
            attempted_uris.append(str(database))
            raise sqlite3.OperationalError("simulated read-only open failure")

        monkeypatch.setattr("src.app.incident_service.sqlite3.connect", _failing_connect)
        with pytest.raises(sqlite3.OperationalError):
            with _open_sqlite_readonly(symlink_db):
                pass
        assert len(attempted_uris) == 1
        assert "immutable=1" not in attempted_uris[0]
    finally:
        writer.close()
