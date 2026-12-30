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
    EVENT_ALLOWED_KEYS,
    MAX_ERROR_REASON_LENGTH,
    IncidentCandidate,
    IncidentCursorError,
    aggregate_and_slice_incidents,
    decode_cursor,
    encode_cursor,
    is_valid_event_keys,
    sanitize_app_version,
    sanitize_error_reason,
    sanitize_instance_id,
    sanitize_request_id,
)
from src.version import get_app_version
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
    assert by_code["NAV_HISTORY_DUPLICATE_OR_UNAVAILABLE"]["suggested_readback_cmd"] == "mino admin job nav-duplicates --account demo --json"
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
    assert by_code_r2["HOLDING_CASE_APPLYING_STUCK"]["suggested_readback_cmd"] == "mino admin audit holdings cases --account demo --json"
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
    assert comp_ev["suggested_readback_cmd"] == "mino admin audit cash-flow effects list --json"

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


# ========== Scheme 3: mino.incidents.v1 self-sufficient contract & readback availability ==========


def test_incident_v1_extended_fields_and_real_futu_refresh_error_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    data_dir = tmp_path / "data"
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
            ) VALUES (
                'lx', 'req-ecs-1', 'pending', 3, '2026-12-26T18:15:00',
                'Futu pending_asset is missing or negative',
                '2026-12-26T17:00:00', '2026-12-26T18:00:00', 'om_durable'
            )
            """
        )

    svc = IncidentService(data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 26, 10, 5, tzinfo=UTC))
    res = svc.list_incidents()
    assert res["schema_version"] == "mino.incidents.v1"
    assert res["count"] == 1
    ev = res["incidents"][0]
    assert is_valid_event_keys(ev)
    assert tuple(ev.keys()) == EVENT_ALLOWED_KEYS
    assert ev["app_version"] == get_app_version()
    assert ev["error_reason"] == "Futu pending_asset is missing or negative"
    assert ev["state"] == "active"
    assert ev["account"] == "lx"
    assert ev["suggested_readback_cmd"] == "mino sync status --account lx --request-id req-ecs-1 --json"

    # HTTP GET /incidents returns the exact extended fields
    app = create_app(service=PortfolioService())
    http_client = TestClient(app, client=("127.0.0.1", 50000))
    resp = http_client.get("/incidents")
    assert resp.status_code == 200
    http_ev = resp.json()["incidents"][0]
    assert http_ev["app_version"] == get_app_version()
    assert http_ev["error_reason"] == "Futu pending_asset is missing or negative"
    assert http_ev["state"] == "active"

    # CLI table keeps original column order and appends STATE at the end (P2-3)
    rc_tbl = cli_main(["incidents", "list", "--no-service"])
    assert rc_tbl == 0
    tbl_lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    header_cols = tbl_lines[0].split()
    assert header_cols == ["SEVERITY", "ERROR_CODE", "ACCOUNT", "OCCURRED_AT", "COUNT", "SUMMARY", "STATE"]

    # CLI CSV preserves backward-compatible leading columns and appends new fields
    rc_csv = cli_main(["incidents", "list", "--no-service", "--format", "csv"])
    assert rc_csv == 0
    csv_lines = capsys.readouterr().out.strip().splitlines()
    assert csv_lines[0].startswith("product,instance,severity,error_code,fingerprint,")
    assert csv_lines[0].endswith(",suggested_readback_cmd,app_version,state,error_reason")
    assert "Futu pending_asset is missing or negative" in csv_lines[1]
    assert get_app_version() in csv_lines[1]


def test_error_reason_strict_redaction_and_version_request_id_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # P2-2: Safe technical diagnostics stay completely intact (no false positives!)
    for benign in (
        "Futu pending_asset is missing or negative",
        "Feishu rate limited (code 1254290)",
        "USD/CNY quote stale",
        "token expired",
        "recovered",
        "reconciliation failed",
    ):
        assert sanitize_error_reason(benign) == benign

    # P1-1: Empty, pure-secret, JSON-only-secret, non-HTTP URI, env-var secret, and space-path strings redact cleanly
    for empty_or_secret in (
        None,
        "",
        "   ",
        "Bearer secret-token-999",
        "Token abc_123456",
        "Authorization: Token mysecret",
        "acc_id=987654321",
        "Bearer sk-leak-999 acc_id=987654321",
        '{"password":"DUMMY","account_id":"alice","balance":123.45}',
        "postgresql://u:DUMMY@localhost:5432/x",
        "MINO_QUALITY_READ_TOKEN=DUMMY",
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token",
        "/var/lib/mino/data/portfolio.sqlite3",
        "/Users/john doe/my secret folder/config.yaml",
    ):
        assert sanitize_error_reason(empty_or_secret) is None

    # P1-1: JSON with safe diagnostic field + sensitive fields projects ONLY safe diagnostic info
    safe_json = '{"error":"pending_asset missing","password":"DUMMY","account_id":"alice","balance":123.45}'
    proj = sanitize_error_reason(safe_json)
    assert proj == "pending_asset missing"
    for forbidden in ("DUMMY", "alice", "123.45", "password"):
        assert forbidden not in proj

    # P1-1: Space-containing home path does not leak trailing segments
    space_path_err = "Cannot open /Users/john doe/my secret folder/config.yaml: permission denied"
    space_redacted = sanitize_error_reason(space_path_err)
    assert space_redacted == "Cannot open [REDACTED]: permission denied"
    assert "john doe" not in space_redacted
    assert "my secret" not in space_redacted
    assert "config.yaml" not in space_redacted

    # Mixed error keeps useful context while stripping secrets, tokens, IDs, paths, PII, amounts, IPs, URIs, env secrets
    mixed = (
        "Futu sync failed on 10.0.1.25:11111 via postgresql://u:DUMMY@localhost:5432/x "
        "MINO_QUALITY_READ_TOKEN=DUMMY /var/lib/mino/data/portfolio.sqlite3 "
        "app_secret=topsecret token='tok123' cli_secret_xyz tbl_secret_id tblAbc123456 ft_secret_tok ou_user12345 "
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc12345 "
        "alice@example.com +86-13812345678 balance=888888.88 USD 999999.99 ../evil/path "
        "C:\\Users\\bob\\secret.txt acc_id=987654321: pending_asset missing"
    )
    redacted = sanitize_error_reason(mixed)
    assert redacted is not None
    assert redacted.startswith("Futu sync failed on [REDACTED] via [REDACTED]")
    for forbidden in (
        "10.0.1.25",
        "postgresql://",
        "DUMMY",
        "MINO_QUALITY_READ_TOKEN",
        "/var/lib/mino",
        "topsecret",
        "tok123",
        "cli_secret_xyz",
        "tbl_secret_id",
        "tblAbc123456",
        "ft_secret_tok",
        "ou_user12345",
        "eyJhbGci",
        "alice@example.com",
        "13812345678",
        "888888.88",
        "999999.99",
        "../evil",
        "C:\\Users",
        "987654321",
    ):
        assert forbidden not in redacted, f"leaked sensitive value: {forbidden}"

    # Multi-line traceback extracts concise final exception line
    tb = (
        "Traceback (most recent call last):\n"
        '  File "/opt/mino/current/src/app/futu.py", line 42, in sync\n'
        "    raise RuntimeError('Futu pending_asset is missing or negative')\n"
        "RuntimeError: Futu pending_asset is missing or negative\n"
    )
    assert sanitize_error_reason(tb) == "RuntimeError: Futu pending_asset is missing or negative"

    # Length truncation bound
    long_msg = "sync failed: " + ("x" * 300)
    truncated = sanitize_error_reason(long_msg)
    assert truncated is not None
    assert len(truncated) == MAX_ERROR_REASON_LENGTH
    assert truncated.endswith("...")

    # P1-1: Strict SemVer app_version validation & token-shaped request_id rejection
    assert sanitize_app_version("0.2.48") == "0.2.48"
    assert sanitize_app_version("0.2.48-rc.1+build.7") == "0.2.48-rc.1+build.7"
    assert sanitize_app_version("ghp_1234567890abcdef") == "0.0.0"
    assert sanitize_app_version("sk-secret-token") == "0.0.0"
    assert sanitize_request_id("req-ecs-1") == "req-ecs-1"
    assert sanitize_request_id("ghp_1234567890abcdef") is None
    assert sanitize_request_id("req-secret-token-1") is None

    # End-to-end DB repro: token-shaped request_id + fake token app_version + JSON/URI/env last_error
    data_dir = tmp_path / "p1_1_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)
    op_store = OperationStateStore(db_path=data_dir / "mino_operation_state.sqlite3", data_dir=data_dir)
    with op_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES (
                'lx', 'ghp_1234567890abcdef', 'pending', 2, '2026-12-26T10:15:00',
                '{"password":"DUMMY","account_id":"alice","balance":123.45}',
                '2026-12-26T09:00:00', '2026-12-26T10:00:00', 'om_durable'
            )
            """
        )
    svc = IncidentService(
        data_dir=data_dir,
        app_version="ghp_1234567890abcdef",
        now_utc_factory=lambda: datetime(2026, 12, 26, 2, 5, tzinfo=UTC),
    )
    res = svc.list_incidents()
    ev = res["incidents"][0]
    assert ev["app_version"] == "0.0.0"
    assert ev["error_reason"] is None
    assert ev["suggested_readback_cmd"] == "mino quality status --account lx --json"
    dumped = json.dumps(res)
    for leaked in ("ghp_1234567890abcdef", "DUMMY", "alice", "123.45"):
        assert leaked not in dumped


def test_retry_root_cause_change_version_change_and_lifecycle_resolution_cursor_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    store = OperationStateStore(db_path=op_db, data_dir=data_dir)

    # T1 (v0.2.47): 2nd attempt running -> active (P1-6)
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES (
                'lx', 'req-1', 'running', 2, '2026-12-26T10:15:00',
                'Futu pending_asset is missing or negative',
                '2026-12-26T09:00:00', '2026-12-26T10:00:00', 'om_durable'
            )
            """
        )

    svc_v47 = IncidentService(
        data_dir=data_dir,
        app_version="0.2.47",
        now_utc_factory=lambda: datetime(2026, 12, 26, 2, 5, tzinfo=UTC),
    )
    r1 = svc_v47.list_incidents()
    assert r1["count"] == 1
    ev1 = r1["incidents"][0]
    fp = ev1["fingerprint"]
    assert ev1["app_version"] == "0.2.47"
    assert ev1["state"] == "active"
    assert ev1["error_reason"] == "Futu pending_asset is missing or negative"

    # P1-6: If that same 2nd attempt succeeds immediately (attempt_count stays 2), include_resolved=True emits resolved!
    with store._connect() as conn:
        conn.execute(
            """
            UPDATE futu_refresh_inbox
            SET state = 'completed', attempt_count = 2, last_error = NULL,
                result_json = '{"success": true}', updated_at = '2026-12-26T10:02:00'
            WHERE account = 'lx' AND request_id = 'req-1'
            """
        )
    r_att2_res = svc_v47.list_incidents(since=r1["next_cursor"], include_resolved=True)
    assert r_att2_res["count"] == 1
    assert r_att2_res["incidents"][0]["fingerprint"] == fp
    assert r_att2_res["incidents"][0]["state"] == "resolved"
    assert r_att2_res["incidents"][0]["error_reason"] is None

    # Restore active for multi-step retry / root-cause / version / recovery sequence
    with store._connect() as conn:
        conn.execute(
            """
            UPDATE futu_refresh_inbox
            SET state = 'pending', attempt_count = 3,
                last_error = 'Futu pending_asset is missing or negative',
                result_json = NULL, updated_at = '2026-12-26T11:00:00'
            WHERE account = 'lx' AND request_id = 'req-1'
            """
        )
    r2 = svc_v47.list_incidents(since=r1["next_cursor"])
    assert r2["count"] == 1
    ev2 = r2["incidents"][0]
    assert ev2["fingerprint"] == fp
    assert (ev2["fingerprint"], ev2["state"], ev2["app_version"], ev2["error_reason"]) == (
        fp,
        "active",
        "0.2.47",
        "Futu pending_asset is missing or negative",
    )

    # T3 (v0.2.47): root cause changes & severity escalates
    with store._connect() as conn:
        conn.execute(
            """
            UPDATE futu_refresh_inbox
            SET attempt_count = 4, last_error = 'OpenD connection refused', updated_at = '2026-12-26T12:00:00'
            WHERE account = 'lx' AND request_id = 'req-1'
            """
        )
    r3 = svc_v47.list_incidents(since=r2["next_cursor"])
    assert r3["count"] == 1
    ev3 = r3["incidents"][0]
    assert ev3["fingerprint"] == fp
    assert ev3["severity"] == "critical"
    assert ev3["error_reason"] == "OpenD connection refused"
    assert ev3["app_version"] == "0.2.47"
    assert ev3["state"] == "active"

    # T4 (v0.2.48 after release): fault recurs on new version -> consumer immediately sees version bump
    with store._connect() as conn:
        conn.execute(
            """
            UPDATE futu_refresh_inbox
            SET attempt_count = 5, updated_at = '2026-12-26T13:00:00'
            WHERE account = 'lx' AND request_id = 'req-1'
            """
        )
    svc_v48 = IncidentService(
        data_dir=data_dir,
        app_version="0.2.48",
        now_utc_factory=lambda: datetime(2026, 12, 26, 6, 5, tzinfo=UTC),
    )
    r4 = svc_v48.list_incidents(since=r3["next_cursor"])
    assert r4["count"] == 1
    ev4 = r4["incidents"][0]
    assert ev4["fingerprint"] == fp
    assert ev4["app_version"] == "0.2.48"
    assert ev4["error_reason"] == "OpenD connection refused"
    assert ev4["state"] == "active"

    # T5 (v0.2.48): refresh succeeds -> include_resolved=False stays quiet, include_resolved=True emits resolved
    with store._connect() as conn:
        conn.execute(
            """
            UPDATE futu_refresh_inbox
            SET state = 'completed', attempt_count = 6, last_error = NULL,
                result_json = '{"success": true}', updated_at = '2026-12-26T14:00:00'
            WHERE account = 'lx' AND request_id = 'req-1'
            """
        )
    r5_default = svc_v48.list_incidents(since=r4["next_cursor"])
    assert r5_default["count"] == 0

    r5 = svc_v48.list_incidents(since=r4["next_cursor"], include_resolved=True)
    assert r5["count"] == 1
    ev5 = r5["incidents"][0]
    assert ev5["fingerprint"] == fp
    assert ev5["state"] == "resolved"
    assert ev5["error_reason"] is None
    assert ev5["app_version"] == "0.2.48"

    # Idle poll after resolution returns empty & keeps cursor stable
    r5_idle = svc_v48.list_incidents(since=r5["next_cursor"], include_resolved=True)
    assert r5_idle["count"] == 0
    assert r5_idle["next_cursor"] == r5["next_cursor"]

    # T6 (v0.2.48): new failure re-opens same fingerprint -> active overrides older resolved row
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES (
                'lx', 'req-2', 'pending', 2, '2026-12-26T15:15:00',
                'Futu quote timeout',
                '2026-12-26T14:55:00', '2026-12-26T15:00:00', 'om_durable'
            )
            """
        )
    r6 = svc_v48.list_incidents(since=r5["next_cursor"], include_resolved=True)
    assert r6["count"] == 1
    ev6 = r6["incidents"][0]
    assert ev6["fingerprint"] == fp
    assert ev6["state"] == "active"
    assert ev6["error_reason"] == "Futu quote timeout"
    assert ev6["suggested_readback_cmd"] == "mino sync status --account lx --request-id req-2 --json"

    # P1-6: holding_event_inbox 2nd failure -> processed (attempt_count stays 2) emits resolved
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO holding_event_inbox(
                event_id, event_type, file_token, table_id, action_list_json,
                payload_digest, state, attempt_count, next_attempt_at,
                received_at, updated_at
            ) VALUES (
                'ev-rec-1', 'record_changed', 'ft_1', 'tbl_1', '[]', 'd',
                'processed', 2, '2026-12-26T15:10:00',
                '2026-12-26T15:05:00', '2026-12-26T15:10:00'
            )
            """
        )
    r7 = svc_v48.list_incidents(since=r6["next_cursor"], include_resolved=True)
    assert any(
        i["error_code"] == "HOLDING_EVENT_FAILED" and i["state"] == "resolved"
        for i in r7["incidents"]
    )


def test_p1_7_baseline_pagination_never_mixes_historical_resolved_and_http_cli_include_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    t1 = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 26, 10, 1, tzinfo=UTC)
    t3 = datetime(2026, 12, 26, 10, 2, tzinfo=UTC)
    cands = [
        IncidentCandidate(
            category="futu_refresh",
            error_code="FUTU_REFRESH_FAILING",
            scope_key="acct-a",
            severity="high",
            occurred_at_utc=t1,
            first_seen_at_utc=t1,
            source="operation_state.futu_refresh_inbox",
            account="acct-a",
            summary="Active A.",
            suggested_readback_cmd="mino quality status --account acct-a --json",
            state="active",
            error_reason="err A",
        ),
        IncidentCandidate(
            category="futu_refresh",
            error_code="FUTU_REFRESH_FAILING",
            scope_key="acct-b",
            severity="high",
            occurred_at_utc=t2,
            first_seen_at_utc=t1,
            source="operation_state.futu_refresh_inbox",
            account="acct-b",
            summary="Historical Resolved B.",
            suggested_readback_cmd="mino quality status --account acct-b --json",
            state="resolved",
        ),
        IncidentCandidate(
            category="futu_refresh",
            error_code="FUTU_REFRESH_FAILING",
            scope_key="acct-c",
            severity="high",
            occurred_at_utc=t3,
            first_seen_at_utc=t3,
            source="operation_state.futu_refresh_inbox",
            account="acct-c",
            summary="Active C.",
            suggested_readback_cmd="mino quality status --account acct-c --json",
            state="active",
            error_reason="err C",
        ),
    ]

    # Default (include_resolved=False): limit=1 pagination returns Active A then Active C, NEVER Resolved B!
    p1 = aggregate_and_slice_incidents(cands, instance="prod-1", app_version="0.2.48", limit=1)
    assert [i["account"] for i in p1["incidents"]] == ["acct-a"]
    assert p1["has_more"] is True

    p2 = aggregate_and_slice_incidents(
        cands, instance="prod-1", app_version="0.2.48", since_cursor=p1["next_cursor"], limit=1
    )
    assert [i["account"] for i in p2["incidents"]] == ["acct-c"]
    assert p2["has_more"] is False

    # Same-microsecond active + resolved pagination with explicit include_resolved=True
    same_ts = datetime(2026, 12, 26, 11, 0, 0, 123456, tzinfo=UTC)
    tie_cands = [
        IncidentCandidate(
            category="futu_refresh",
            error_code="FUTU_REFRESH_FAILING",
            scope_key="acct-a",
            severity="high",
            occurred_at_utc=same_ts,
            first_seen_at_utc=same_ts,
            source="operation_state.futu_refresh_inbox",
            account="acct-a",
            summary="Active.",
            suggested_readback_cmd="mino quality status --account acct-a --json",
            state="active",
            error_reason="pending_asset missing",
        ),
        IncidentCandidate(
            category="futu_refresh",
            error_code="FUTU_REFRESH_FAILING",
            scope_key="acct-b",
            severity="high",
            occurred_at_utc=same_ts,
            first_seen_at_utc=same_ts,
            source="operation_state.futu_refresh_inbox",
            account="acct-b",
            summary="Recovered.",
            suggested_readback_cmd="mino quality status --account acct-b --json",
            state="resolved",
            error_reason="should be cleared",
        ),
    ]
    prior = encode_cursor(datetime(2026, 12, 26, 9, 0, tzinfo=UTC), "prior")
    tp1 = aggregate_and_slice_incidents(
        tie_cands, instance="prod-1", app_version="0.2.48", since_cursor=prior, limit=1, include_resolved=True
    )
    tp2 = aggregate_and_slice_incidents(
        tie_cands, instance="prod-1", app_version="0.2.48", since_cursor=tp1["next_cursor"], limit=1, include_resolved=True
    )
    assert tp1["has_more"] is True and tp2["has_more"] is False
    by_acc = {ev["account"]: ev for ev in (*tp1["incidents"], *tp2["incidents"])}
    assert by_acc["acct-a"]["state"] == "active" and by_acc["acct-a"]["error_reason"] == "pending_asset missing"
    assert by_acc["acct-b"]["state"] == "resolved" and by_acc["acct-b"]["error_reason"] is None

    # HTTP GET /incidents?include_resolved=true & CLI --include-resolved wiring
    data_dir = tmp_path / "inc_res_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)
    store = OperationStateStore(db_path=data_dir / "mino_operation_state.sqlite3", data_dir=data_dir)
    with store._connect() as conn:
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                result_json, created_at, updated_at, source
            ) VALUES (
                'lx', 'req-done', 'completed', 2, '2026-12-26T10:15:00',
                '{"success": true}', '2026-12-26T09:00:00', '2026-12-26T10:00:00', 'om_durable'
            )
            """
        )
    app = create_app(service=PortfolioService())
    http_client = TestClient(app, client=("127.0.0.1", 50000))
    assert http_client.get("/incidents").json()["count"] == 0
    r_http = http_client.get("/incidents", params={"include_resolved": "true"}).json()
    assert r_http["count"] == 1
    assert r_http["incidents"][0]["state"] == "resolved"

    assert cli_main(["incidents", "list", "--no-service", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["count"] == 0
    assert cli_main(["incidents", "list", "--no-service", "--include-resolved", "--json"]) == 0
    cli_res = json.loads(capsys.readouterr().out)["data"]
    assert cli_res["count"] == 1
    assert cli_res["incidents"][0]["state"] == "resolved"


def test_p1_8_aggregation_keeps_coherent_winning_representative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Two pending refreshes on same account: newer row wins occurred_at/error_reason/summary/cmd coherently."""
    data_dir = tmp_path / "agg_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    store = OperationStateStore(db_path=data_dir / "mino_operation_state.sqlite3", data_dir=data_dir)
    with store._connect() as conn:
        # Older row: attempt_count=4 (critical), longer request_id, earlier updated_at
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES (
                'lx', 'req-old-much-longer-identifier-999', 'pending', 4, '2026-12-26T11:00:00',
                'old root cause',
                '2026-12-26T09:00:00', '2026-12-26T10:00:00', 'om_durable'
            )
            """
        )
        # Newer row: attempt_count=2 (high), shorter request_id, newer updated_at
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES (
                'lx', 'req-new', 'pending', 2, '2026-12-26T12:00:00',
                'new root cause',
                '2026-12-26T10:30:00', '2026-12-26T11:00:00', 'om_durable'
            )
            """
        )

    res = IncidentService(data_dir=data_dir).list_incidents()
    assert res["count"] == 1
    ev = res["incidents"][0]
    assert ev["occurred_at"] == "2026-12-26T03:00:00.000000Z"  # 11:00 BJ from req-new
    assert ev["first_seen_at"] == "2026-12-26T01:00:00.000000Z"  # 09:00 BJ min across group
    assert ev["severity"] == "critical"  # max across group
    assert ev["occurrence_count"] == 2  # sum across group
    assert ev["error_reason"] == "new root cause"  # coherently from req-new
    assert ev["suggested_readback_cmd"] == "mino sync status --account lx --request-id req-new --json"


def test_p2_1_nav_and_scan_repeated_success_no_duplicate_resolved_and_reopen_resets_first_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "p2_1_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    # 1. NAV receipt outbox: failed (08:00) -> ok (08:10) -> ok (08:20) must freeze resolved at 08:10!
    op_store = OperationStateStore(db_path=data_dir / "mino_operation_state.sqlite3", data_dir=data_dir)
    with op_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(receipt_key, payload_json, status, attempt_count, next_attempt_at, created_at, updated_at)
            VALUES
            ('nav:1', '{"dry_run":false,"success":false,"status":"failed","date":"2026-12-25","items":[{"account":"lx","status":"failed","success":false,"error":"err1"}]}', 'sent', 1, '2026-12-26T08:00:00', '2026-12-26T08:00:00', '2026-12-26T08:00:05'),
            ('nav:2', '{"dry_run":false,"success":true,"status":"ok","date":"2026-12-25","items":[{"account":"lx","status":"recorded","success":true}]}', 'sent', 1, '2026-12-26T08:10:00', '2026-12-26T08:10:00', '2026-12-26T08:10:05'),
            ('nav:3', '{"dry_run":false,"success":true,"status":"ok","date":"2026-12-25","items":[{"account":"lx","status":"recorded","success":true}]}', 'sent', 1, '2026-12-26T08:20:00', '2026-12-26T08:20:00', '2026-12-26T08:20:05')
            """
        )

    # 2. cash_flow_scan_runs: failed (08:00) -> completed (08:10) -> completed (08:20) freezes resolved at 08:10!
    eff_store = CashFlowEffectStore.initialize(cutover_date="2026-07-01", db_path=data_dir / "cash_flow_effects.sqlite3", data_dir=data_dir)
    with eff_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error)
            VALUES
            ('s1', 'account:lx', '2026-12-26T08:00:00', '2026-12-26T08:01:00', 'failed', 'scan err 1'),
            ('s2', 'account:lx', '2026-12-26T08:10:00', '2026-12-26T08:11:00', 'completed', NULL),
            ('s3', 'account:lx', '2026-12-26T08:20:00', '2026-12-26T08:21:00', 'completed', NULL)
            """
        )

    svc = IncidentService(data_dir=data_dir, now_utc_factory=lambda: datetime(2026, 12, 26, 12, 0, tzinfo=UTC))
    r_res = svc.list_incidents(include_resolved=True)
    by_code = {i["error_code"]: i for i in r_res["incidents"]}
    assert by_code["DAILY_NAV_JOB_FAILED"]["state"] == "resolved"
    assert by_code["DAILY_NAV_JOB_FAILED"]["occurred_at"] == "2026-12-26T00:10:00.000000Z"  # 08:10 BJ, NOT 08:20!
    assert by_code["CASH_FLOW_SCAN_FAILED"]["state"] == "resolved"
    assert by_code["CASH_FLOW_SCAN_FAILED"]["occurred_at"] == "2026-12-26T00:11:00.000000Z"  # 08:11 BJ, NOT 08:21!

    # Reopen both at 09:00 BJ -> first_seen_at must reset to 09:00 BJ (NOT 08:00 BJ!)
    with op_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(receipt_key, payload_json, status, attempt_count, next_attempt_at, created_at, updated_at)
            VALUES ('nav:4', '{"dry_run":false,"success":false,"status":"failed","date":"2026-12-25","items":[{"account":"lx","status":"failed","success":false,"error":"err2"}]}', 'sent', 1, '2026-12-26T09:00:00', '2026-12-26T09:00:00', '2026-12-26T09:00:05')
            """
        )
    with eff_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error)
            VALUES ('s4', 'account:lx', '2026-12-26T09:00:00', '2026-12-26T09:02:00', 'failed', 'scan err 2')
            """
        )
    r_reopen = svc.list_incidents(since=r_res["next_cursor"])
    reopen_by_code = {i["error_code"]: i for i in r_reopen["incidents"]}
    assert reopen_by_code["DAILY_NAV_JOB_FAILED"]["first_seen_at"] == "2026-12-26T01:00:00.000000Z"  # 09:00 BJ
    assert reopen_by_code["CASH_FLOW_SCAN_FAILED"]["first_seen_at"] == "2026-12-26T01:00:00.000000Z"  # 09:00 BJ


def test_p1_2_empty_home_isolation_never_penetrates_system_config_or_mino_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P1-2: Empty HOME without explicit MINO_CONFIG_FILE stays strictly isolated to ~/.mino."""
    empty_home = tmp_path / "isolated_empty_home"
    empty_home.mkdir()
    for key in list(os.environ):
        if key.startswith(("MINO_", "PM_", "PORTFOLIO_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setattr(app_config, "_CONFIG_FILE", app_config._DEFAULT_CONFIG_FILE_AT_IMPORT)
    monkeypatch.setattr(app_config, "default_data_dir", lambda: empty_home / ".mino" / "data")
    app_config.reload_config()

    assert app_config.get_config_file() == empty_home / ".mino" / "config.yaml"
    assert app_config.peek_data_dir() == empty_home / ".mino" / "data"
    assert not (empty_home / ".mino").exists()


def test_p1_3_p1_4_p1_5_launcher_readback_custom_override_quality_feishu_and_zero_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """Verify P1-3 (launcher + custom override warning + relative sqlite path), P1-4 (Feishu quality status),
    and P1-5 (strictly zero-write readbacks across missing and 0555 read-only dirs)."""
    import shlex

    from scripts import install_linux
    from src.storage.sqlite import SqliteStorage, init_sqlite_storage

    etc_mino = tmp_path / "etc_mino"
    etc_mino.mkdir()
    var_data = tmp_path / "var_lib_mino" / "data"
    var_data.mkdir(parents=True)
    sys_cfg = etc_mino / "config.yaml"
    sys_cfg.write_text(
        f"data:\n  dir: {var_data}\nstorage:\n  backend: sqlite\nnotifications:\n  feishu:\n    enabled: false\n",
        encoding="utf-8",
    )

    # 1. P1-3 / R43 P1-5: render_launcher exports ONLY non-secret MINO_CONFIG_FILE & MINO_DEFAULT_DATA_DIR (zero secrets, zero mino.env reads)
    paths = install_linux.InstallPaths(
        app_dir=tmp_path / "app",
        config_dir=etc_mino,
        config_file=sys_cfg,
        env_file=etc_mino / "mino.env",
        data_dir=var_data,
        reports_dir=tmp_path / "reports",
        systemd_dir=tmp_path / "systemd",
        python_bin=tmp_path / "app" / ".venv" / "bin" / "python",
        launcher_path=tmp_path / "bin" / "mino",
    )
    launcher_script = install_linux.render_launcher(paths)
    assert f'export MINO_CONFIG_FILE="{sys_cfg.resolve()}"' in launcher_script
    assert f'export MINO_DEFAULT_DATA_DIR="{var_data.resolve()}"' in launcher_script
    assert "export MINO_DATA_DIR=" not in launcher_script
    assert "mino.env" not in launcher_script

    # Seed real SQLite portfolio DB, operation state DB, cash_flow_effects DB, compensation log, and quality artifact
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=var_data, confirm=True)
    storage = SqliteStorage(db_path=var_data / "portfolio.sqlite3", data_dir=var_data)
    storage.accounts.create_account(account_id="lx", display_name="LX", base_currency="CNY")

    op_db = var_data / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=var_data)
    with op_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES (
                'lx', 'req-prod-42', 'pending', 3, '2026-12-26T18:15:00',
                'Futu pending_asset is missing or negative',
                '2026-12-26T17:00:00', '2026-12-26T18:00:00', 'om_durable'
            )
            """
        )

    eff_db = var_data / "cash_flow_effects.sqlite3"
    assert eff_db.is_file()

    (var_data / "compensation_tasks.jsonl").write_text(
        "\n".join([
            json.dumps({"event": "CREATED", "task_id": "t-done", "account": "lx", "status": "pending", "created_at": "2026-12-26T09:00:00", "updated_at": "2026-12-26T09:00:00"}),
            json.dumps({"event": "STATUS", "task_id": "t-done", "status": "resolved", "updated_at": "2026-12-26T09:05:00"}),
        ]) + "\n",
        encoding="utf-8",
    )

    (var_data / "quality").mkdir(parents=True)
    (var_data / "quality" / "status.v1.json").write_text(
        json.dumps({
            "schema_version": "investment.quality_status.v1",
            "producer": {"service": "portfolio-management", "instance_id": "ecs-prod-1"},
            "observed_at_utc": "2026-12-26T10:00:00Z",
            "runtime": {
                "status": "unhealthy",
                "checks": [
                    {
                        "check_id": "RT-PM-002",
                        "status": "fail",
                        "scope": {"account": "lx"},
                        "observed_at_utc": "2026-12-26T10:00:00Z",
                        "reason_code": "SYNC_RECEIPT_STALE",
                        "message": "RT-PM-002 for lx: SYNC_RECEIPT_STALE.",
                        "expected": {"expected_by_utc": "2026-12-26T09:25:00Z"},
                        "evidence_refs": [],
                    }
                ],
            },
            "datasets": [
                {
                    "dataset_id": "pm.futu_snapshot",
                    "scope": {"account": "lx"},
                    "status": "unavailable",
                    "as_of_utc": "2026-12-26T09:00:00Z",
                    "reason_codes": ["SYNC_RECEIPT_STALE"],
                    "blocked_consumers": ["official_nav"],
                    "freshness": {"status": "stale", "observed_at_utc": "2026-12-26T09:00:00Z", "expected_by_utc": "2026-12-26T09:25:00Z"},
                    "evidence_refs": [],
                }
            ],
            "incidents": [],
        }),
        encoding="utf-8",
    )

    # Apply the exact non-secret env exported by /usr/local/bin/mino launcher
    _set_isolated_env(monkeypatch, sys_cfg, var_data)

    res = IncidentService(now_utc_factory=lambda: datetime(2026, 12, 26, 10, 5, tzinfo=UTC)).list_incidents(include_resolved=True)
    assert res["warnings"] == []
    by_code = {item["error_code"]: item for item in res["incidents"]}
    sync_cmd = by_code["FUTU_REFRESH_FAILING"]["suggested_readback_cmd"]
    qual_cmd = by_code["SYNC_RECEIPT_STALE"]["suggested_readback_cmd"]
    comp_cmd = by_code["COMPENSATION_TASK_UNRESOLVED"]["suggested_readback_cmd"]
    assert sync_cmd == "mino sync status --account lx --request-id req-prod-42 --json"
    assert qual_cmd == "mino quality status --account lx --json"
    assert comp_cmd == "mino admin audit compensation list --include-resolved --json"

    # Execute all readbacks against checkpointed 0555 read-only dir -> ZERO writes / ZERO locks / ZERO mkdir!
    import shutil

    shutil.rmtree(var_data / "locks", ignore_errors=True)
    for db in (op_db, eff_db):
        conn_ck = sqlite3.connect(db)
        try:
            conn_ck.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn_ck.close()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{db}{suffix}")
            if sidecar.exists():
                sidecar.unlink()

    os.chmod(var_data, 0o555)
    try:
        assert cli_main(shlex.split(sync_cmd)[1:]) == 0
        sync_out = json.loads(capsys.readouterr().out)
        assert sync_out["data"]["status"] == "queued"
        assert sync_out["data"]["errors"] == ["Futu pending_asset is missing or negative"]

        assert cli_main(shlex.split(qual_cmd)[1:]) == 0
        qual_out = json.loads(capsys.readouterr().out)
        assert qual_out["data"]["accounts"] == ["lx"]
        assert len(qual_out["data"]["checks"]) == 6

        assert cli_main(shlex.split(comp_cmd)[1:]) == 0
        comp_out = json.loads(capsys.readouterr().out)
        assert comp_out["data"]["count"] == 1
        assert comp_out["data"]["tasks"][0]["task_id"] == "t-done"

        assert cli_main(["admin", "audit", "holdings", "cases", "--account", "lx", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["data"]["cases"] == []

        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["data"]["effects"] == []

        assert cli_main(["cash-flow", "effect", "list", "--account", "lx", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["data"]["effects"] == []

        assert not (var_data / "locks").exists()
    finally:
        os.chmod(var_data, 0o755)

    # P1-4 (SQLite): nonexistent --account returns partial + unavailable + ACCOUNT_NOT_FOUND warning (never ok/empty!)
    assert cli_main(["quality", "status", "--account", "ghost", "--json"]) == 0
    ghost_sq = json.loads(capsys.readouterr().out)
    assert ghost_sq["status"] == "partial"
    assert len(ghost_sq["data"]["checks"]) == 6
    assert all(c["status"] == "unavailable" for c in ghost_sq["data"]["checks"])
    assert any(w["code"] == "ACCOUNT_NOT_FOUND" for w in ghost_sq["warnings"])

    # P1-4 (Feishu): NEVER calls FeishuStorage / list_account_sources; missing domains & missing accounts are unavailable!
    feishu_data = tmp_path / "feishu_only_data"
    (feishu_data / "quality").mkdir(parents=True)
    (feishu_data / "quality" / "status.v1.json").write_text(
        (var_data / "quality" / "status.v1.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    feishu_cfg = tmp_path / "feishu_cfg.yaml"
    feishu_cfg.write_text("storage:\n  backend: feishu\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, feishu_cfg, feishu_data)

    def _forbid_feishu(*_a, **_kw):
        raise AssertionError("FeishuStorage must NOT be constructed or called during read-only quality status")

    monkeypatch.setattr("src.feishu_storage.FeishuStorage.__init__", _forbid_feishu)
    assert cli_main(["quality", "status", "--account", "lx", "--as-of", "2026-12-25", "--json"]) == 0
    fq_out = json.loads(capsys.readouterr().out)
    assert fq_out["success"] is True
    assert fq_out["status"] == "partial"
    assert fq_out["data"]["expected_nav_date"] == "2026-12-25"
    checks_by_dom = {c["domain"]: c for c in fq_out["data"]["checks"]}
    assert checks_by_dom["holdings"]["status"] == "blocked"
    # Domains missing from quality/status.v1.json MUST be unavailable, NEVER ok!
    for missing_dom in ("cash", "prices", "fx", "nav", "cash_flows"):
        assert checks_by_dom[missing_dom]["status"] == "unavailable"
        assert checks_by_dom[missing_dom]["gaps"][0]["code"] == "QUALITY_DOMAIN_EVIDENCE_MISSING"
    assert any(w["code"] == "QUALITY_STATUS_ARTIFACT_FALLBACK" for w in fq_out["warnings"])
    assert any(w["code"] == "QUALITY_ARTIFACT_AS_OF_MISMATCH" for w in fq_out["warnings"])

    # Feishu missing requested account -> partial + unavailable + ACCOUNT_NOT_IN_QUALITY_ARTIFACT warning
    assert cli_main(["quality", "status", "--account", "ghost", "--json"]) == 0
    fq_ghost = json.loads(capsys.readouterr().out)
    assert fq_ghost["status"] == "partial"
    assert len(fq_ghost["data"]["checks"]) == 6
    assert all(c["status"] == "unavailable" for c in fq_ghost["data"]["checks"])
    assert any(w["code"] == "ACCOUNT_NOT_IN_QUALITY_ARTIFACT" for w in fq_ghost["warnings"])

    # Feishu absent quality artifact -> fail closed with QUALITY_ARTIFACT_UNAVAILABLE (and ZERO mkdir!)
    absent_dir = tmp_path / "never_created_feishu_data"
    _set_isolated_env(monkeypatch, feishu_cfg, absent_dir)
    rc_abs = cli_main(["quality", "status", "--account", "lx", "--json"])
    assert rc_abs == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "QUALITY_ARTIFACT_UNAVAILABLE"
    assert not absent_dir.exists()

    # Zero-write on absent data_dir for holdings cases, cash-flow effects list, compensation list
    assert cli_main(["admin", "audit", "holdings", "cases", "--json"]) == 0
    capsys.readouterr()
    assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
    capsys.readouterr()
    assert cli_main(["admin", "audit", "compensation", "list", "--json"]) == 0
    capsys.readouterr()
    assert not absent_dir.exists()

    # P1-3: Custom MINO_OPERATION_STATE_DB_PATH emits READBACK_REQUIRES_SAME_INSTANCE_ENV warning without leaking path
    _set_isolated_env(monkeypatch, sys_cfg, var_data)
    monkeypatch.setenv("MINO_OPERATION_STATE_DB_PATH", str(op_db))
    res_override = IncidentService(data_dir=var_data).list_incidents()
    assert any(w["code"] == "READBACK_REQUIRES_SAME_INSTANCE_ENV" for w in res_override["warnings"])
    assert str(tmp_path) not in json.dumps(res_override)

    # P1-3: Relative storage.sqlite.path resolves consistently with config.get_sqlite_db_path() (project root)
    rel_cfg = tmp_path / "rel_cfg.yaml"
    rel_cfg.write_text("storage:\n  backend: sqlite\n  sqlite:\n    path: custom_rel/portfolio.sqlite3\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, rel_cfg, var_data)
    assert IncidentService(data_dir=var_data)._portfolio_db_path(var_data) == app_config.get_sqlite_db_path()


# ========== R2 Independent Review Remediation Regressions (P1-1..6, P2-1..4) ==========


def test_r2_p1_1_p1_2_p2_1_nested_json_escaped_quotes_underscore_token_and_strict_semver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P1-1 (double-encoded JSON, escaped quotes, fail-closed), P1-2 (req_ghp_*), P2-1 (strict SemVer in get_app_version)."""
    # P2-1: Strict SemVer in shared get_app_version()
    for bad_ver in ("01.2.3", "1.02.3", "1.2.3-rc..2", "ghp_1234567890abcdef", "sk-secret"):
        vf = tmp_path / f"VER_{bad_ver.replace('/', '_')}"
        vf.write_text(f"{bad_ver}\n", encoding="utf-8")
        assert get_app_version(vf) == "0.0.0"
        assert sanitize_app_version(bad_ver) == "0.0.0"
    good_vf = tmp_path / "VER_good"
    good_vf.write_text("0.2.48-rc.1+build.9\n", encoding="utf-8")
    assert get_app_version(good_vf) == "0.2.48-rc.1+build.9"

    # P1-2: Underscore-prefixed tokens rejected in request_id
    for bad_req in (
        "req_ghp_1234567890abcdef",
        "req_sk-abc1234567",
        "req_AKIAIOSFODNN7EXAMPLE",
        "req_xoxb-1234-5678",
    ):
        assert sanitize_request_id(bad_req) is None
    assert sanitize_request_id("futu_refresh_20261226_01") == "futu_refresh_20261226_01"

    # P1-1: Double-encoded JSON, escaped quotes in message, malformed structured secret blob -> end-to-end via IncidentService
    data_dir = tmp_path / "r2_p1_1_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)
    op_store = OperationStateStore(db_path=data_dir / "mino_operation_state.sqlite3", data_dir=data_dir)

    double_encoded = json.dumps(json.dumps({"password": "DUMMY", "account_id": "alice", "balance": 123.45}))
    escaped_msg = json.dumps({
        "message": 'auth failed: password="a\\"DUMMY" account_id="alice\\"tail_secret"'
    })
    malformed_blob = 'sync failed {"password":"DUMMY_TRUNC","account_id":"alice_trunc"'

    with op_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES
            ('acct1', 'req_ghp_1234567890abcdef', 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', '2026-12-26T10:00:00', 'om_durable'),
            ('acct2', 'req-ok-2', 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', '2026-12-26T10:01:00', 'om_durable'),
            ('acct3', 'req-ok-3', 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', '2026-12-26T10:02:00', 'om_durable')
            """,
            (double_encoded, escaped_msg, malformed_blob),
        )

    res = IncidentService(data_dir=data_dir, app_version="01.2.3").list_incidents()
    by_acc = {i["account"]: i for i in res["incidents"]}
    assert by_acc["acct1"]["error_reason"] is None
    assert by_acc["acct1"]["app_version"] == "0.0.0"
    assert by_acc["acct1"]["suggested_readback_cmd"] == "mino quality status --account acct1 --json"
    assert by_acc["acct2"]["error_reason"] is not None
    assert "auth failed" in by_acc["acct2"]["error_reason"]
    assert by_acc["acct3"]["error_reason"] == "sync failed [REDACTED]"

    dumped = json.dumps(res)
    for leaked in ("DUMMY", "alice", "123.45", "tail_secret", "DUMMY_TRUNC", "alice_trunc", "req_ghp_1234567890abcdef"):
        assert leaked not in dumped, f"leaked: {leaked}"


def test_r2_p1_3_p1_4_feishu_group_quality_check_unknown_dataset_incomplete_evidence_and_empty_accounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """P1-3 & P1-4: zero FeishuStorage init on --group & quality check, unknown dataset not mapped to holdings,
    incomplete trusted evidence marked unavailable, empty accounts never return ok + checks=[]."""
    from src.storage.sqlite import init_sqlite_storage

    def _forbid_feishu(*_a, **_kw):
        raise AssertionError("FeishuStorage must NOT be constructed during offline quality status/check")

    monkeypatch.setattr("src.feishu_storage.FeishuStorage.__init__", _forbid_feishu)

    feishu_data = tmp_path / "feishu_r2"
    (feishu_data / "quality").mkdir(parents=True)
    feishu_cfg = tmp_path / "feishu_r2.yaml"
    feishu_cfg.write_text("storage:\n  backend: feishu\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, feishu_cfg, feishu_data)

    # Seed artifact with: unknown dataset pm.future=trusted, pm.prices=trusted with incomplete evidence!
    (feishu_data / "quality" / "status.v1.json").write_text(
        json.dumps({
            "schema_version": "investment.quality_status.v1",
            "producer": {"service": "portfolio-management", "instance_id": "ecs-1"},
            "observed_at_utc": "2026-12-26T10:00:00Z",
            "runtime": {"status": "healthy", "checks": []},
            "datasets": [
                {
                    "dataset_id": "pm.future",
                    "scope": {"account": "lx"},
                    "status": "trusted",
                    "required_evidence_complete": True,
                    "as_of_utc": "2026-12-26T10:00:00Z",
                    "evidence_refs": [{"kind": "future", "evidence_id": "e1"}],
                },
                {
                    "dataset_id": "pm.prices",
                    "scope": {"account": "lx"},
                    "status": "trusted",
                    "required_evidence_complete": False,
                    "as_of_utc": "2026-12-26T10:00:00Z",
                    "evidence_refs": [],
                },
            ],
            "incidents": [],
        }),
        encoding="utf-8",
    )

    # 1. P1-3: quality status --group foo fails immediately without constructing FeishuStorage
    rc_grp = cli_main(["quality", "status", "--group", "foo", "--json"])
    assert rc_grp == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "UNSUPPORTED_STORAGE_BACKEND"

    # 2. P1-3: quality check --account lx succeeds read-only from artifact without constructing FeishuStorage
    rc_chk = cli_main(["quality", "check", "--account", "lx", "--json"])
    assert rc_chk == 0
    chk_out = json.loads(capsys.readouterr().out)
    assert chk_out["status"] == "partial"
    assert chk_out["data"]["storage"]["backend"] == "feishu"
    assert any(w["code"] == "QUALITY_CHECK_ARTIFACT_FALLBACK" for w in chk_out["warnings"])

    # 3. P1-4(b)+(c): pm.future NOT mapped to holdings, pm.prices incomplete evidence -> unavailable (NOT ok!)
    rc_st = cli_main(["quality", "status", "--account", "lx", "--json"])
    assert rc_st == 0
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["status"] == "partial"
    by_dom = {c["domain"]: c for c in st_out["data"]["checks"]}
    assert by_dom["holdings"]["status"] == "unavailable"
    assert by_dom["prices"]["status"] == "unavailable"
    assert any(g["code"] == "QUALITY_EVIDENCE_INCOMPLETE" for g in by_dom["prices"]["gaps"])
    assert any(w["code"] == "UNKNOWN_QUALITY_DATASET" and w["dataset_id"] == "pm.future" for w in st_out["warnings"])

    # 4. P1-4(a): Feishu empty datasets + --all without configured accounts -> QUALITY_ACCOUNTS_UNAVAILABLE (never ok/empty!)
    (feishu_data / "quality" / "status.v1.json").write_text(
        json.dumps({
            "schema_version": "investment.quality_status.v1",
            "producer": {"service": "portfolio-management", "instance_id": "ecs-1"},
            "observed_at_utc": "2026-12-26T10:00:00Z",
            "runtime": {"status": "healthy", "checks": []},
            "datasets": [],
            "incidents": [],
        }),
        encoding="utf-8",
    )
    rc_empty_all = cli_main(["quality", "status", "--all", "--json"])
    assert rc_empty_all == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "QUALITY_ACCOUNTS_UNAVAILABLE"

    # With locally configured quality.accounts -> emits unavailable per domain for configured account
    feishu_cfg.write_text("storage:\n  backend: feishu\nquality:\n  accounts:\n    - lx\n", encoding="utf-8")
    app_config.reload_config()
    rc_cfg_all = cli_main(["quality", "status", "--all", "--json"])
    assert rc_cfg_all == 0
    cfg_out = json.loads(capsys.readouterr().out)
    assert cfg_out["status"] == "partial"
    assert len(cfg_out["data"]["checks"]) == 6
    assert all(c["status"] == "unavailable" for c in cfg_out["data"]["checks"])

    # 5. P1-4(d): SQLite empty accounts -> status="unavailable" + NO_ACCOUNTS_IN_STORAGE; account w/o artifact -> prices/fx unavailable!
    sq_data = tmp_path / "sq_empty_r2"
    sq_data.mkdir()
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=sq_data, confirm=True)
    sq_cfg = _write_clean_config(tmp_path, sq_data)
    _set_isolated_env(monkeypatch, sq_cfg, sq_data)

    # Remove default account if created so DB truly has 0 accounts
    with sqlite3.connect(sq_data / "portfolio.sqlite3") as conn:
        conn.execute("DELETE FROM accounts")
        conn.commit()
    assert cli_main(["quality", "status", "--all", "--json"]) == 0
    sq_empty_out = json.loads(capsys.readouterr().out)
    assert sq_empty_out["status"] == "unavailable"
    assert any(w["code"] == "NO_ACCOUNTS_IN_STORAGE" for w in sq_empty_out["warnings"])

    from src.storage.sqlite import SqliteStorage

    SqliteStorage(db_path=sq_data / "portfolio.sqlite3", data_dir=sq_data).accounts.create_account(
        account_id="lx", display_name="LX", base_currency="CNY"
    )
    assert cli_main(["quality", "status", "--account", "lx", "--json"]) == 0
    sq_no_art = json.loads(capsys.readouterr().out)
    sq_by_dom = {c["domain"]: c for c in sq_no_art["data"]["checks"]}
    assert sq_by_dom["prices"]["status"] == "unavailable"
    assert sq_by_dom["fx"]["status"] == "unavailable"

    # 6. P1-3: NAV incident readback command uses offline-safe `mino quality status`
    op_store = OperationStateStore(db_path=sq_data / "mino_operation_state.sqlite3", data_dir=sq_data)
    with op_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(receipt_key, payload_json, status, attempt_count, next_attempt_at, created_at, updated_at)
            VALUES ('nav:fail', '{"dry_run":false,"success":false,"status":"failed","date":"2026-12-25","items":[{"account":"lx","status":"failed","success":false}]}', 'sent', 1, '2026-12-26T08:00:00', '2026-12-26T08:00:00', '2026-12-26T08:00:05')
            """
        )
    nav_inc = next(
        i for i in IncidentService(data_dir=sq_data).list_incidents()["incidents"]
        if i["error_code"] == "DAILY_NAV_JOB_FAILED"
    )
    assert nav_inc["suggested_readback_cmd"] == "mino quality status --account lx --json"


def test_r2_p1_5_p2_3_p2_4_offline_compensation_pending_list_conn_cleanup_and_active_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """P1-5 (non-empty compensation_pending offline account filter), P2-3 (connection cleanup), P2-4 (cold & active WAL)."""
    data_dir = tmp_path / "r2_eff_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    eff_db = data_dir / "cash_flow_effects.sqlite3"
    eff_store = CashFlowEffectStore.initialize(cutover_date="2026-07-01", db_path=eff_db, data_dir=data_dir)
    with eff_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO cash_flow_effects(
                effect_id, effect_kind, record_id, version, account, broker, currency,
                signed_amount, flow_date, hash_contract_version, source_hash, source_json,
                state, mode, created_at, updated_at
            ) VALUES
            ('e-comp-lx', 'cash_flow', 'r-lx', 1, 'lx', '富途', 'USD', '100', '2026-08-01', 'cash-flow-effects.v1', 'h1', '{"account":"lx"}', 'compensation_pending', 'pending_choice', '2026-12-26T10:00:00', '2026-12-26T10:05:00'),
            ('e-no-acc', 'cash_flow', 'r-none', 1, '', '富途', 'USD', '50', '2026-08-01', 'cash-flow-effects.v1', 'h2', '{}', 'compensation_pending', 'pending_choice', '2026-12-26T10:00:00', '2026-12-26T10:05:00')
            """
        )

    # P1-5: Never crashes with NoneType.get_cash_flows, returns lx effect + explicit offline warnings!
    assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--account", "lx", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["success"] is True
    assert [e["effect_id"] for e in out["data"]["effects"]] == ["e-comp-lx"]
    warn_codes = {w["code"] for w in out["data"].get("warnings", ())}
    assert "OFFLINE_COMPENSATION_ACCOUNT_UNVERIFIED" in warn_codes
    assert "EFFECT_ACCOUNT_UNRESOLVED_OFFLINE" in warn_codes

    # P2-3 & P2-4: Active WAL reads latest uncommitted-to-main committed row and NEVER uses immutable=1 while -wal exists
    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    with op_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES ('lx', 'req-wal-1', 'pending', 2, '2026-12-26T10:15:00', 'initial err', '2026-12-26T09:00:00', '2026-12-26T10:00:00', 'om_durable')
            """
        )

    # Keep active WAL open with a live writer committing a new row without checkpointing
    writer = sqlite3.connect(op_db)
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES ('lx', 'req-wal-live', 'pending', 3, '2026-12-26T10:15:00', 'live wal err', '2026-12-26T09:00:00', '2026-12-26T10:05:00', 'om_durable')
            """
        )
        writer.commit()
        assert Path(f"{op_db}-wal").exists()

        # Active WAL readback sees live committed row
        assert cli_main(["sync", "status", "--account", "lx", "--request-id", "req-wal-live", "--json"]) == 0
        live_out = json.loads(capsys.readouterr().out)
        assert live_out["data"]["errors"] == ["live wal err"]

        # P2-3 & R4 P2-5: CashFlowEffectStore closes failed first connection BEFORE second sqlite3.connect (immutable=1)
        events: list[tuple[str, int]] = []
        opened: list[object] = []
        closed: list[object] = []
        real_connect = sqlite3.connect

        class _TrackedEffConn:
            def __init__(self, inner: sqlite3.Connection, conn_id: int, fail_first_exec: bool = False) -> None:
                self._inner = inner
                self._conn_id = conn_id
                self._fail = fail_first_exec

            def execute(self, sql, *args, **kwargs):
                if self._fail and "sqlite_master" in str(sql):
                    raise sqlite3.OperationalError("simulated readonly failure")
                return self._inner.execute(sql, *args, **kwargs)

            def close(self) -> None:
                events.append(("close", self._conn_id))
                closed.append(self)
                self._inner.close()

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            def __setattr__(self, name: str, value) -> None:
                if name in ("_inner", "_conn_id", "_fail"):
                    super().__setattr__(name, value)
                else:
                    setattr(self._inner, name, value)

        # Checkpoint eff_db so cold WAL fallback to immutable=1 can exercise connection close
        ck = real_connect(eff_db)
        try:
            ck.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            ck.close()
        for suf in ("-wal", "-shm"):
            p = Path(f"{eff_db}{suf}")
            if p.exists():
                p.unlink()

        call_num = {"n": 0}

        def _fake_eff_connect(target, *args, **kwargs):
            call_num["n"] += 1
            cid = call_num["n"]
            events.append(("connect", cid))
            wrapped = _TrackedEffConn(
                real_connect(target, *args, **kwargs),
                conn_id=cid,
                fail_first_exec=(cid == 1),
            )
            opened.append(wrapped)
            return wrapped

        monkeypatch.setattr("src.app.cash_flow_effect_store.sqlite3.connect", _fake_eff_connect)
        ro_eff = CashFlowEffectStore(db_path=eff_db, read_only=True)
        assert len(ro_eff.list_effects()) == 2
        assert len(opened) >= 2
        assert len(closed) == len(opened)
        assert events.index(("close", 1)) < events.index(("connect", 2))
    finally:
        writer.close()


def test_r2_p1_6_p2_2_client_storage_env_override_routing_and_relative_installer_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """P1-6 (client custom storage env override routes direct or warns on explicit HTTP) & P2-2 (relative --data-dir)."""
    from scripts import install_linux

    # P1-6: Client sets MINO_OPERATION_STATE_DB_PATH -> default CLI routes directly to local store & warns (no HTTP mismatch!)
    data_dir = tmp_path / "srv_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    custom_op_db = tmp_path / "custom_op" / "op.sqlite3"
    custom_store = OperationStateStore(db_path=custom_op_db, data_dir=tmp_path / "custom_op")
    with custom_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES ('lx', 'req-custom-1', 'pending', 2, '2026-12-26T10:15:00', 'custom store err', '2026-12-26T09:00:00', '2026-12-26T10:00:00', 'om_durable')
            """
        )

    monkeypatch.setenv("MINO_OPERATION_STATE_DB_PATH", str(custom_op_db))
    monkeypatch.setattr(
        PortfolioServiceClient,
        "list_incidents",
        lambda self, **kw: {
            "schema_version": "mino.incidents.v1",
            "product": "mino",
            "instance": "http-srv",
            "read_only": True,
            "since": None,
            "next_cursor": EMPTY_BASELINE_CURSOR,
            "has_more": False,
            "count": 0,
            "incidents": [],
            "warnings": [],
        },
    )

    # Without --service-url: bypasses HTTP to read the matching custom local store directly + warns
    assert cli_main(["incidents", "list", "--json"]) == 0
    local_out = json.loads(capsys.readouterr().out)
    assert local_out["meta"]["transport"] == "direct_readonly"
    assert local_out["data"]["count"] == 1
    assert any(w["code"] == "READBACK_REQUIRES_SAME_INSTANCE_ENV" for w in local_out["warnings"])
    assert str(tmp_path) not in json.dumps(local_out)

    # With explicit --service-url: uses HTTP transport AND emits CLIENT_STORAGE_ENV_MAY_DIFFER_FROM_SERVICE warning (no path leak!)
    assert cli_main(["incidents", "list", "--service-url", "http://127.0.0.1:8765", "--json"]) == 0
    http_out = json.loads(capsys.readouterr().out)
    assert http_out["meta"]["transport"] == "http_service"
    assert any(w["code"] == "CLIENT_STORAGE_ENV_MAY_DIFFER_FROM_SERVICE" for w in http_out["warnings"])
    assert str(tmp_path) not in json.dumps(http_out)

    # P2-2: build_paths resolves relative --data-dir once to absolute path shared by config YAML, mino.env, and launcher
    monkeypatch.chdir(tmp_path)
    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(tmp_path / "etc"),
        "--data-dir", "./rel_state_dir",
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "mino"),
    ])
    paths = install_linux.build_paths(args)
    expected_abs = (tmp_path / "rel_state_dir").resolve()
    assert paths.data_dir.is_absolute()
    assert paths.data_dir.resolve() == expected_abs
    assert str(paths.data_dir) in install_linux.render_config_yaml(paths)
    assert f"MINO_DATA_DIR={paths.data_dir}" in install_linux.render_env_file(paths)
    launcher_rendered = install_linux.render_launcher(paths)
    assert f'export MINO_DEFAULT_DATA_DIR="{paths.data_dir}"' in launcher_rendered
    assert "export MINO_DATA_DIR=" not in launcher_rendered


def test_r3_p1_1_p1_2_p2_2_truncated_json_escaped_quotes_request_id_and_ascii_semver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R3 P1-1 (truncated JSON tail & double-escaped quotes), P1-2 (req_JWT & req_t-/u-), P2-2 (ASCII SemVer & bad UTF-8)."""
    from src import version as app_version_mod
    from src.domain.incidents import sanitize_app_version, sanitize_request_id

    data_dir = tmp_path / "r3_san_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    double_escaped_payload = json.dumps({"message": r'password=\"a\\"DUMMY\"'})
    double_escaped_with_prefix = json.dumps(
        {"message": r'login failed: password=\"a b\\"DUMMY\" status=ok'}
    )
    jwt_req_id = "req_eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.ABCD"
    feishu_t_req_id = "req_t-1234567890abcdef"
    feishu_u_req_id = "req_u-1234567890abcdef"

    # Unit checks for P1-2 & P2-2
    assert sanitize_request_id(jwt_req_id) is None
    assert sanitize_request_id(feishu_t_req_id) is None
    assert sanitize_request_id(feishu_u_req_id) is None
    assert sanitize_app_version("1２.2.3") == "0.0.0"
    assert sanitize_app_version("1.2.3-rc.2٣") == "0.0.0"
    assert sanitize_app_version("1.2.3-rc.2") == "1.2.3-rc.2"

    # P2-2: Non-ASCII digit VERSION and invalid UTF-8 VERSION fail closed to "0.0.0"
    non_ascii_ver = tmp_path / "VERSION_NONASCII"
    non_ascii_ver.write_text("1２.2.3\n", encoding="utf-8")
    assert app_version_mod.get_app_version(non_ascii_ver) == "0.0.0"

    bad_utf8_ver = tmp_path / "VERSION_BAD_UTF8"
    bad_utf8_ver.write_bytes(b"\xff\xfe\x00invalid\n")
    assert app_version_mod.get_app_version(bad_utf8_ver) == "0.0.0"

    # P1-1 & P1-2 end-to-end via IncidentService
    with op_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES
            ('acc-trunc', ?, 'pending', 2, '2026-12-26T10:15:00', '{"password":"ABC}DUMMY', '2026-12-26T09:00:00', '2026-12-26T10:00:00', 'om_durable'),
            ('acc-trunc-pre', ?, 'pending', 2, '2026-12-26T10:15:00', 'sync failed {"password":"ABC}DUMMY', '2026-12-26T09:00:00', '2026-12-26T10:01:00', 'om_durable'),
            ('acc-esc', ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', '2026-12-26T10:02:00', 'om_durable'),
            ('acc-esc-pre', 'req-ok-4', 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', '2026-12-26T10:03:00', 'om_durable')
            """,
            (
                jwt_req_id,
                feishu_t_req_id,
                feishu_u_req_id,
                double_escaped_payload,
                double_escaped_with_prefix,
            ),
        )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload)
    for forbidden in ("DUMMY", "ABC", "eyJhbGci", "t-1234567890abcdef", "u-1234567890abcdef"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    assert by_acc["acc-trunc"]["error_reason"] is None
    assert by_acc["acc-trunc"]["suggested_readback_cmd"] == "mino quality status --account acc-trunc --json"
    assert by_acc["acc-trunc-pre"]["error_reason"] == "sync failed [REDACTED]"
    assert by_acc["acc-trunc-pre"]["suggested_readback_cmd"] == "mino quality status --account acc-trunc-pre --json"
    assert by_acc["acc-esc"]["error_reason"] is None
    assert by_acc["acc-esc"]["suggested_readback_cmd"] == "mino quality status --account acc-esc --json"
    assert by_acc["acc-esc-pre"]["error_reason"] == "login failed: [REDACTED]"
    assert by_acc["acc-esc-pre"]["suggested_readback_cmd"] == "mino sync status --account acc-esc-pre --request-id req-ok-4 --json"


def test_r3_p1_3_p1_4_p2_1_feishu_nav_readback_sqlite_quality_check_and_domains_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """R3 P1-3 (Feishu pm.nav_history readback zero FeishuStorage), P1-4 (SQLite quality check), P2-1 (--domains & evidence_refs)."""
    import shlex
    from src.storage.sqlite import SqliteStorage, init_sqlite_storage

    # 1. P1-3 & P2-1 on Feishu backend: forbid FeishuStorage construction completely
    feishu_data = tmp_path / "feishu_r3"
    (feishu_data / "quality").mkdir(parents=True)
    feishu_cfg = tmp_path / "feishu_r3.yaml"
    feishu_cfg.write_text("storage:\n  backend: feishu\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, feishu_cfg, feishu_data)
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "feishu")
    monkeypatch.setattr(
        "src.feishu_storage.FeishuStorage.__init__",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("FeishuStorage must NOT be constructed")),
    )

    (feishu_data / "quality" / "status.v1.json").write_text(
        json.dumps({
            "schema_version": "investment.quality_status.v1",
            "producer": {"service": "portfolio-management", "instance_id": "ecs-1"},
            "observed_at_utc": "2026-12-26T10:00:00Z",
            "runtime": {"status": "degraded", "checks": []},
            "datasets": [
                {
                    "dataset_id": "pm.nav_history",
                    "scope": {"account": "lx"},
                    "status": "unavailable",
                    "reason_codes": ["NAV_HISTORY_DUPLICATE"],
                    "required_evidence_complete": False,
                    "evidence_refs": [],
                },
                {
                    "dataset_id": "pm.prices",
                    "scope": {"account": "lx"},
                    "status": "trusted",
                    # Omitted required_evidence_complete -> must NOT be ok!
                    "evidence_refs": [{"evidence_id": "ev-price-1"}],
                },
                {
                    "dataset_id": "pm.fx",
                    "scope": {"account": "lx"},
                    "status": "trusted",
                    "required_evidence_complete": True,
                    # Empty object evidence_refs -> must NOT be ok!
                    "evidence_refs": [{}],
                },
            ],
            "incidents": [],
        }),
        encoding="utf-8",
    )

    # P1-3: pm.nav_history incident recommends offline-safe quality status, and executing it constructs 0 FeishuStorage
    nav_inc = next(
        inc for inc in IncidentService(data_dir=feishu_data).list_incidents()["incidents"]
        if inc["error_code"] == "NAV_HISTORY_DUPLICATE"
    )
    assert nav_inc["suggested_readback_cmd"] == "mino quality status --account lx --json"
    readback_argv = shlex.split(nav_inc["suggested_readback_cmd"])[1:]
    assert cli_main(readback_argv) == 0
    rb_out = json.loads(capsys.readouterr().out)
    assert rb_out["status"] == "partial"
    by_dom = {c["domain"]: c for c in rb_out["data"]["checks"]}
    # P2-1: omitted required_evidence_complete AND evidence_refs=[{}] both fail closed to unavailable
    assert by_dom["prices"]["status"] == "unavailable"
    assert any(g["code"] == "QUALITY_EVIDENCE_INCOMPLETE" for g in by_dom["prices"]["gaps"])
    assert by_dom["fx"]["status"] == "unavailable"
    assert any(g["code"] == "QUALITY_EVIDENCE_INCOMPLETE" for g in by_dom["fx"]["gaps"])

    # P2-1: --domains "," and --domains "" rejected with exit code 2
    for bad_domains in (",", " , , ", ""):
        assert cli_main(["quality", "status", "--account", "lx", "--domains", bad_domains, "--json"]) == 2
        err_out = json.loads(capsys.readouterr().out)
        assert err_out["error"]["code"] == "INVALID_ARGUMENTS"

    # 2. P1-4: SQLite quality check --account ghost returns status="partial" (NOT "ok"), and reads local quality artifact!
    sq_data = tmp_path / "sq_r3"
    sq_data.mkdir()
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=sq_data, confirm=True)
    (sq_data / "quality").mkdir(parents=True, exist_ok=True)
    sq_cfg = _write_clean_config(tmp_path, sq_data)
    _set_isolated_env(monkeypatch, sq_cfg, sq_data)
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "sqlite")

    SqliteStorage(db_path=sq_data / "portfolio.sqlite3", data_dir=sq_data).accounts.create_account(
        account_id="lx", display_name="LX", base_currency="CNY"
    )

    assert cli_main(["quality", "check", "--account", "ghost", "--json"]) == 0
    ghost_out = json.loads(capsys.readouterr().out)
    assert ghost_out["status"] == "partial"
    assert any(w["code"] == "ACCOUNT_NOT_FOUND" and w["account_id"] == "ghost" for w in ghost_out["warnings"])
    assert len(ghost_out["data"]["checks"]) == 6
    assert all(c["status"] == "unavailable" for c in ghost_out["data"]["checks"])

    # Write valid local quality/status.v1.json and confirm SQLite `quality check` consumes prices/fx evidence
    (sq_data / "quality" / "status.v1.json").write_text(
        json.dumps({
            "schema_version": "investment.quality_status.v1",
            "producer": {"service": "portfolio-management", "instance_id": "sq-1"},
            "observed_at_utc": "2026-12-26T10:00:00Z",
            "runtime": {"status": "healthy", "checks": []},
            "datasets": [
                {
                    "dataset_id": "pm.prices",
                    "scope": {"account": "lx"},
                    "status": "trusted",
                    "as_of_utc": "2026-12-26T09:50:00Z",
                    "required_evidence_complete": True,
                    "evidence_refs": [{"evidence_id": "ev-p-1"}],
                },
                {
                    "dataset_id": "pm.fx",
                    "scope": {"account": "lx"},
                    "status": "trusted",
                    "as_of_utc": "2026-12-26T09:55:00Z",
                    "required_evidence_complete": True,
                    "evidence_refs": [{"evidence_id": "ev-fx-1"}],
                },
            ],
            "incidents": [],
        }),
        encoding="utf-8",
    )
    assert cli_main(["quality", "check", "--account", "lx", "--json"]) == 0
    lx_chk = json.loads(capsys.readouterr().out)
    lx_by_dom = {c["domain"]: c for c in lx_chk["data"]["checks"]}
    assert lx_by_dom["prices"]["status"] == "ok"
    assert lx_by_dom["prices"]["last_success_at"] == "2026-12-26T09:50:00Z"
    assert lx_by_dom["fx"]["status"] == "ok"
    assert lx_by_dom["fx"]["last_success_at"] == "2026-12-26T09:55:00Z"


def test_r3_p2_3_p2_4_p2_5_env_data_dir_override_reinstall_mismatch_warning_and_cash_flow_active_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """R3 P2-3 (MINO_DATA_DIR w/o YAML data.dir & install_linux mino.env conflict), P2-4 (store-wide wording), P2-5 (CashFlowEffectStore active WAL)."""
    from scripts import install_linux

    # 1. P2-3(a): YAML has NO data.dir, client sets MINO_DATA_DIR != default_data_dir() -> routes direct or warns on --service-url
    alt_data = tmp_path / "alt_env_data"
    alt_data.mkdir()
    no_datadir_cfg = tmp_path / "no_datadir.yaml"
    no_datadir_cfg.write_text("storage:\n  backend: feishu\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, no_datadir_cfg, alt_data)
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "feishu")

    op_store = OperationStateStore(db_path=alt_data / "mino_operation_state.sqlite3", data_dir=alt_data)
    with op_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES ('lx', 'req-alt-1', 'pending', 2, '2026-12-26T10:15:00', 'alt env err', '2026-12-26T09:00:00', '2026-12-26T10:00:00', 'om_durable')
            """
        )

    monkeypatch.setattr(
        PortfolioServiceClient,
        "list_incidents",
        lambda self, **kw: {
            "schema_version": "mino.incidents.v1",
            "product": "mino",
            "instance": "http-srv",
            "read_only": True,
            "since": None,
            "next_cursor": EMPTY_BASELINE_CURSOR,
            "has_more": False,
            "count": 0,
            "incidents": [],
            "warnings": [],
        },
    )
    assert cli_main(["incidents", "list", "--json"]) == 0
    direct_out = json.loads(capsys.readouterr().out)
    assert direct_out["meta"]["transport"] == "direct_readonly"
    assert direct_out["data"]["count"] == 1

    assert cli_main(["incidents", "list", "--service-url", "http://127.0.0.1:8765", "--json"]) == 0
    http_out = json.loads(capsys.readouterr().out)
    assert http_out["meta"]["transport"] == "http_service"
    assert any(w["code"] == "CLIENT_STORAGE_ENV_MAY_DIFFER_FROM_SERVICE" for w in http_out["warnings"])
    assert str(alt_data) not in json.dumps(http_out)

    # 2. P2-3(b): install_linux fails closed when existing mino.env has MINO_DATA_DIR conflicting with --data-dir
    etc_dir = tmp_path / "inst_etc"
    etc_dir.mkdir()
    (etc_dir / "mino.env").write_text(
        f"MINO_DATA_DIR={tmp_path / 'old_data_dir'}\nMINO_API_SECRET=dummy-ignored\n",
        encoding="utf-8",
    )
    conflict_args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "inst_app"),
        "--config-dir", str(etc_dir),
        "--data-dir", str(tmp_path / "new_data_dir"),
        "--reports-dir", str(tmp_path / "inst_reports"),
        "--systemd-dir", str(tmp_path / "inst_systemd"),
        "--launcher", str(tmp_path / "inst_bin" / "mino"),
    ])
    with pytest.raises(RuntimeError, match="conflicts with --data-dir"):
        install_linux.build_plan(conflict_args)

    # 3. P2-4 & P2-5: CashFlowEffectStore active WAL visibility, NEVER immutable=1 with -wal, ordered close, zero file mutations
    eff_dir = tmp_path / "eff_active_wal"
    eff_dir.mkdir()
    eff_cfg = _write_clean_config(tmp_path, eff_dir)
    _set_isolated_env(monkeypatch, eff_cfg, eff_dir)
    eff_db = eff_dir / "cash_flow_effects.sqlite3"
    eff_store = CashFlowEffectStore.initialize(cutover_date="2026-07-01", db_path=eff_db, data_dir=eff_dir)
    with eff_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO cash_flow_effects(
                effect_id, effect_kind, record_id, version, account, broker, currency,
                signed_amount, flow_date, hash_contract_version, source_hash, source_json,
                state, mode, created_at, updated_at
            ) VALUES (
                'e-base-other', 'cash_flow', 'r-other', 1, 'other', '富途', 'USD',
                '10', '2026-08-01', 'cash-flow-effects.v1', 'hb', '{"account":"other"}',
                'compensation_pending', 'pending_choice', '2026-12-26T09:00:00', '2026-12-26T09:05:00'
            )
            """
        )

    def _snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
        snap: dict[str, tuple[int, int]] = {}
        for p in sorted(root.rglob("*")):
            if p.is_file():
                st = p.stat()
                snap[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns)
        return snap

    writer = sqlite3.connect(eff_db)
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            """
            INSERT INTO cash_flow_effects(
                effect_id, effect_kind, record_id, version, account, broker, currency,
                signed_amount, flow_date, hash_contract_version, source_hash, source_json,
                state, mode, created_at, updated_at
            ) VALUES (
                'e-wal-live-lx', 'cash_flow', 'r-lx-live', 1, 'lx', '富途', 'USD',
                '200', '2026-08-02', 'cash-flow-effects.v1', 'hlive', '{"account":"lx"}',
                'compensation_pending', 'pending_choice', '2026-12-26T10:00:00', '2026-12-26T10:10:00'
            )
            """
        )
        writer.commit()
        assert Path(f"{eff_db}-wal").exists() and Path(f"{eff_db}-wal").stat().st_size > 0

        before_snap = _snapshot_tree(eff_dir)
        connect_uris: list[str] = []
        opened_conns: list[object] = []
        closed_conns: list[object] = []
        real_connect = sqlite3.connect

        class _SpyConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def close(self) -> None:
                closed_conns.append(self)
                self._inner.close()

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

            def __setattr__(self, name: str, value) -> None:
                if name == "_inner":
                    super().__setattr__(name, value)
                else:
                    setattr(self._inner, name, value)

        def _spy_connect(target, *args, **kwargs):
            connect_uris.append(str(target))
            wrapped = _SpyConn(real_connect(target, *args, **kwargs))
            opened_conns.append(wrapped)
            return wrapped

        monkeypatch.setattr("src.app.cash_flow_effect_store.sqlite3.connect", _spy_connect)

        # Direct CashFlowEffectStore read-only query sees live WAL commit
        ro_store = CashFlowEffectStore(db_path=eff_db, read_only=True)
        effects = ro_store.list_effects()
        assert {e["effect_id"] for e in effects} == {"e-base-other", "e-wal-live-lx"}

        # End-to-end CLI readback sees live WAL commit + P2-4 store-wide warning wording
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--account", "lx", "--json"]) == 0
        eff_out = json.loads(capsys.readouterr().out)
        assert [e["effect_id"] for e in eff_out["data"]["effects"]] == ["e-wal-live-lx"]
        comp_warn = next(
            w for w in eff_out["data"]["warnings"]
            if w["code"] == "OFFLINE_COMPENSATION_ACCOUNT_UNVERIFIED"
        )
        assert comp_warn["store_wide_unverified_count"] == 2
        assert "count" not in comp_warn
        assert "store-wide" in comp_warn["message"]

        # P2-5 assertions: NEVER immutable=1 while -wal exists, ordered close, zero file mutations
        assert connect_uris, "expected sqlite3.connect calls"
        assert all("immutable=1" not in uri for uri in connect_uris)
        assert closed_conns == opened_conns
        assert _snapshot_tree(eff_dir) == before_snap
    finally:
        writer.close()


def test_r4_p1_1_p1_2_unclosed_quotes_semicolon_kv_and_underscore_prefixed_request_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R4 P1-1 (unclosed quotes fail-closed & semicolon-delimited KV) and P1-2 (req_u_/req_t_/req_bascn...)."""
    from src.domain.incidents import sanitize_request_id

    data_dir = tmp_path / "r4_san_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)

    bad_rids = {
        "acc-u": "req_u_1234567890abcdef",
        "acc-t": "req_t_1234567890abcdef",
        "acc-bascn": "req_bascnABC123456789",
        "acc-cli": "req_cli_1234567890abcdef",
        "acc-ou": "req_ou_1234567890abcdef",
    }
    for rid in bad_rids.values():
        assert sanitize_request_id(rid) is None

    unclosed_dq_json = json.dumps({"message": 'login failed: password="ABC DUMMY'})
    unclosed_sq_json = json.dumps({"message": "login failed: password='ABC DUMMY"})
    unclosed_esc_dq_json = json.dumps({"message": r'login failed: password=\"ABC DUMMY'})
    semicolon_err = "auth failed;password=DUMMY"
    semicolon_multi_err = "sync failed;account_id=alice;balance=123.45"

    with op_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, created_at, updated_at, source
            ) VALUES
            ('acc-u', ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', '2026-12-26T10:00:00', 'om_durable'),
            ('acc-t', ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', '2026-12-26T10:01:00', 'om_durable'),
            ('acc-bascn', ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', '2026-12-26T10:02:00', 'om_durable'),
            ('acc-cli', ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', '2026-12-26T10:03:00', 'om_durable'),
            ('acc-ou', ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', '2026-12-26T10:04:00', 'om_durable')
            """,
            (
                bad_rids["acc-u"],
                unclosed_dq_json,
                bad_rids["acc-t"],
                semicolon_err,
                bad_rids["acc-bascn"],
                unclosed_sq_json,
                bad_rids["acc-cli"],
                unclosed_esc_dq_json,
                bad_rids["acc-ou"],
                semicolon_multi_err,
            ),
        )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload)
    for forbidden in (
        "ABC",
        "DUMMY",
        "alice",
        "123.45",
        "u_1234567890abcdef",
        "t_1234567890abcdef",
        "bascnABC123456789",
        "cli_1234567890abcdef",
        "ou_1234567890abcdef",
    ):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    assert by_acc["acc-u"]["error_reason"] == "login failed: [REDACTED]"
    assert by_acc["acc-t"]["error_reason"] == "auth failed;[REDACTED]"
    assert by_acc["acc-bascn"]["error_reason"] == "login failed: [REDACTED]"
    assert by_acc["acc-cli"]["error_reason"] == "login failed: [REDACTED]"
    assert by_acc["acc-ou"]["error_reason"] == "sync failed;[REDACTED]"
    for acc in bad_rids:
        assert by_acc[acc]["suggested_readback_cmd"] == f"mino quality status --account {acc} --json"


def test_r4_p1_3_p2_1_case_sensitive_account_matching_and_strict_evidence_ref_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """R4 P1-3 (exact case matching lx vs LX in SQLite & Feishu) and P2-1 (reject kind-only & bool evidence_id)."""
    from src.storage.sqlite import SqliteStorage, init_sqlite_storage

    # 1. P1-3 (SQLite): lx has trusted prices/fx; LX has none -> LX MUST stay unavailable in both status & check
    sq_data = tmp_path / "sq_r4_case"
    sq_data.mkdir()
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=sq_data, confirm=True)
    (sq_data / "quality").mkdir(parents=True, exist_ok=True)
    sq_cfg = _write_clean_config(tmp_path, sq_data)
    _set_isolated_env(monkeypatch, sq_cfg, sq_data)
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "sqlite")

    storage = SqliteStorage(db_path=sq_data / "portfolio.sqlite3", data_dir=sq_data)
    storage.accounts.create_account(account_id="lx", display_name="lx lower", base_currency="CNY")
    storage.accounts.create_account(account_id="LX", display_name="LX upper", base_currency="CNY")

    (sq_data / "quality" / "status.v1.json").write_text(
        json.dumps({
            "schema_version": "investment.quality_status.v1",
            "producer": {"service": "portfolio-management", "instance_id": "sq-case"},
            "observed_at_utc": "2026-12-26T10:00:00Z",
            "runtime": {"status": "healthy", "checks": []},
            "datasets": [
                {
                    "dataset_id": "pm.prices",
                    "scope": {"account": "lx"},
                    "status": "trusted",
                    "as_of_utc": "2026-12-26T09:50:00Z",
                    "required_evidence_complete": True,
                    "evidence_refs": [{"evidence_id": "ev-lx-price"}],
                },
                {
                    "dataset_id": "pm.fx",
                    "scope": {"account": "lx"},
                    "status": "trusted",
                    "as_of_utc": "2026-12-26T09:55:00Z",
                    "required_evidence_complete": True,
                    "evidence_refs": [{"evidence_id": "ev-lx-fx"}],
                },
            ],
            "incidents": [],
        }),
        encoding="utf-8",
    )

    assert cli_main(["quality", "status", "--account", "LX", "--domains", "prices,fx", "--json"]) == 0
    upper_st = json.loads(capsys.readouterr().out)
    assert upper_st["status"] == "partial"
    assert all(c["status"] == "unavailable" and c["last_success_at"] is None for c in upper_st["data"]["checks"])

    assert cli_main(["quality", "check", "--account", "LX", "--json"]) == 0
    upper_chk = json.loads(capsys.readouterr().out)
    upper_by_dom = {c["domain"]: c for c in upper_chk["data"]["checks"]}
    assert upper_by_dom["prices"]["status"] == "unavailable"
    assert upper_by_dom["prices"]["last_success_at"] is None
    assert upper_by_dom["fx"]["status"] == "unavailable"
    assert upper_by_dom["fx"]["last_success_at"] is None

    assert cli_main(["quality", "status", "--account", "lx", "--domains", "prices,fx", "--json"]) == 0
    lower_st = json.loads(capsys.readouterr().out)
    assert lower_st["status"] == "ok"
    assert all(c["status"] == "ok" and c["last_success_at"] is not None for c in lower_st["data"]["checks"])

    assert cli_main(["quality", "check", "--account", "lx", "--json"]) == 0
    lower_chk = json.loads(capsys.readouterr().out)
    lower_by_dom = {c["domain"]: c for c in lower_chk["data"]["checks"]}
    assert lower_by_dom["prices"]["status"] == "ok"
    assert lower_by_dom["fx"]["status"] == "ok"

    # 2. P1-3 (Feishu) & P2-1 (reject kind-only & boolean evidence_id)
    feishu_data = tmp_path / "feishu_r4_ev"
    (feishu_data / "quality").mkdir(parents=True)
    feishu_cfg = tmp_path / "feishu_r4_ev.yaml"
    feishu_cfg.write_text("storage:\n  backend: feishu\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, feishu_cfg, feishu_data)
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "feishu")
    monkeypatch.setattr(
        "src.feishu_storage.FeishuStorage.__init__",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("FeishuStorage must NOT be constructed")),
    )
    (feishu_data / "quality" / "status.v1.json").write_text(
        json.dumps({
            "schema_version": "investment.quality_status.v1",
            "producer": {"service": "portfolio-management", "instance_id": "ecs-r4"},
            "observed_at_utc": "2026-12-26T10:00:00Z",
            "runtime": {"status": "healthy", "checks": []},
            "datasets": [
                {
                    "dataset_id": "pm.prices",
                    "scope": {"account": "lx"},
                    "status": "trusted",
                    "required_evidence_complete": True,
                    "evidence_refs": [{"kind": "quote"}],
                },
                {
                    "dataset_id": "pm.fx",
                    "scope": {"account": "lx"},
                    "status": "trusted",
                    "required_evidence_complete": True,
                    "evidence_refs": [{"evidence_id": True}],
                },
                {
                    "dataset_id": "pm.nav",
                    "scope": {"account": "lx"},
                    "status": "trusted",
                    "as_of_utc": "2026-12-26T09:59:00Z",
                    "required_evidence_complete": True,
                    "evidence_refs": [{"evidence_id": "ev-nav-real"}],
                },
            ],
            "incidents": [],
        }),
        encoding="utf-8",
    )

    assert cli_main(["quality", "status", "--account", "lx", "--domains", "prices,fx,nav", "--json"]) == 0
    ev_out = json.loads(capsys.readouterr().out)
    assert ev_out["status"] == "partial"
    ev_dom = {c["domain"]: c for c in ev_out["data"]["checks"]}
    assert ev_dom["prices"]["status"] == "unavailable"
    assert any(g["code"] == "QUALITY_EVIDENCE_INCOMPLETE" for g in ev_dom["prices"]["gaps"])
    assert ev_dom["fx"]["status"] == "unavailable"
    assert any(g["code"] == "QUALITY_EVIDENCE_INCOMPLETE" for g in ev_dom["fx"]["gaps"])
    assert ev_dom["nav"]["status"] == "ok"

    # Feishu exact case match: querying LX must NOT borrow lx's nav evidence
    assert cli_main(["quality", "status", "--account", "LX", "--domains", "nav", "--json"]) == 0
    feishu_upper = json.loads(capsys.readouterr().out)
    assert feishu_upper["status"] == "partial"
    assert feishu_upper["data"]["checks"][0]["status"] == "unavailable"
    assert any(w["code"] == "ACCOUNT_NOT_IN_QUALITY_ARTIFACT" and w["account_id"] == "LX" for w in feishu_upper["warnings"])


def test_r4_p2_2_p2_3_p2_4_service_env_warning_redacted_install_error_and_store_wide_comp_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """R4 P2-2 (IncidentService warns when MINO_DATA_DIR overrides default without YAML data.dir),
    P2-3 (install_linux never echoes raw mino.env value/inline comment),
    P2-4 (store_wide_unverified_count includes unattributed compensation_pending rows)."""
    from scripts import install_linux

    # 1. P2-2: YAML has no data.dir + MINO_DATA_DIR != default_data_dir() -> IncidentService emits path-free warning
    alt_data = tmp_path / "r4_alt_service_data"
    alt_data.mkdir()
    no_dir_cfg = tmp_path / "r4_no_dir.yaml"
    no_dir_cfg.write_text("storage:\n  backend: feishu\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, no_dir_cfg, alt_data)
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "feishu")

    svc_res = IncidentService().list_incidents()
    assert any(w["code"] == "READBACK_REQUIRES_SAME_INSTANCE_ENV" for w in svc_res["warnings"])
    assert str(alt_data) not in json.dumps(svc_res)

    # 2. P2-3: install_linux conflict error never echoes raw mino.env value or inline comment secret
    etc_dir = tmp_path / "r4_inst_etc"
    etc_dir.mkdir()
    (etc_dir / "mino.env").write_text(
        "MINO_DATA_DIR=/old/secret_path # MINO_API_SECRET=DUMMY\n",
        encoding="utf-8",
    )
    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "inst_app"),
        "--config-dir", str(etc_dir),
        "--data-dir", str(tmp_path / "new_data_dir"),
        "--reports-dir", str(tmp_path / "inst_reports"),
        "--systemd-dir", str(tmp_path / "inst_systemd"),
        "--launcher", str(tmp_path / "inst_bin" / "mino"),
    ])
    with pytest.raises(RuntimeError) as exc_info:
        install_linux.build_plan(args)
    err_msg = str(exc_info.value)
    assert "MINO_DATA_DIR" in err_msg
    assert str(etc_dir / "mino.env") in err_msg
    for forbidden in ("/old/secret_path", "MINO_API_SECRET", "DUMMY"):
        assert forbidden not in err_msg

    # 3. P2-4: store_wide_unverified_count includes unattributed compensation_pending rows
    eff_dir = tmp_path / "r4_eff_store_wide"
    eff_dir.mkdir()
    eff_cfg = _write_clean_config(tmp_path, eff_dir)
    _set_isolated_env(monkeypatch, eff_cfg, eff_dir)
    eff_db = eff_dir / "cash_flow_effects.sqlite3"
    eff_store = CashFlowEffectStore.initialize(cutover_date="2026-07-01", db_path=eff_db, data_dir=eff_dir)
    with eff_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO cash_flow_effects(
                effect_id, effect_kind, record_id, version, account, broker, currency,
                signed_amount, flow_date, hash_contract_version, source_hash, source_json,
                state, mode, created_at, updated_at
            ) VALUES
            ('e-comp-lx', 'cash_flow', 'r-lx', 1, 'lx', '富途', 'USD', '100', '2026-08-01', 'cash-flow-effects.v1', 'h1', '{"account":"lx"}', 'compensation_pending', 'pending_choice', '2026-12-26T10:00:00', '2026-12-26T10:05:00'),
            ('e-comp-unattr', 'cash_flow', 'r-unattr', 1, '', '富途', 'USD', '50', '2026-08-01', 'cash-flow-effects.v1', 'h2', '{}', 'compensation_pending', 'pending_choice', '2026-12-26T10:00:00', '2026-12-26T10:05:00')
            """
        )

    assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--account", "lx", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [e["effect_id"] for e in out["data"]["effects"]] == ["e-comp-lx"]
    comp_warn = next(
        w for w in out["data"]["warnings"]
        if w["code"] == "OFFLINE_COMPENSATION_ACCOUNT_UNVERIFIED"
    )
    assert comp_warn["store_wide_unverified_count"] == 2
    unresolved_warn = next(
        w for w in out["data"]["warnings"]
        if w["code"] == "EFFECT_ACCOUNT_UNRESOLVED_OFFLINE"
    )
    assert unresolved_warn["count"] == 1


def test_r5_p1_1_p1_2_p2_1_colon_boundary_quoted_auth_header_and_closed_quote_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R5 P1-1 (colon key boundary), P1-2 (quoted Authorization header), P2-1 (strict stop at closing quote)."""
    data_dir = tmp_path / "r5_san_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)

    cases = [
        ("acc-c1", json.dumps({"message": 'login failed:password="ABC DUMMY'}), "login failed:[REDACTED]"),
        ("acc-c2", "auth failed:password=DUMMY", "auth failed:[REDACTED]"),
        ("acc-c3", 'auth failed:password="ABC":retry later', "auth failed:[REDACTED]"),
        ("acc-c4", "sync failed:account_id=alice;balance=123.45", "sync failed:[REDACTED]"),
        ("acc-c5", "sync failed:balance=123.45", "sync failed:[REDACTED]"),
        ("acc-a1", 'auth failed;Authorization: "ABC DEF DUMMY" retry later', "auth failed;[REDACTED]"),
        ("acc-a2", 'auth failed;Authorization: "ABC DEF DUMMY', "auth failed;[REDACTED]"),
        ("acc-a3", "auth failed;Authorization: Bearer tok123456 retry later", "auth failed;[REDACTED]"),
        ("acc-a4", "auth failed;Authorization: Basic dXNlcjpwYXNz retry later", "auth failed;[REDACTED]"),
        ("acc-a5", 'auth failed;Authorization: Bearer "ABC DEF DUMMY" retry later', "auth failed;[REDACTED]"),
        ("acc-q1", 'auth failed;password="ABC DUMMY"，请重试', "auth failed;[REDACTED]"),
        ("acc-q2", 'password="ABC":retry later', None),
        ("acc-q3", json.dumps({"message": r'login failed: password=\"a\\"DUMMY\"，请重试'}), "login failed: [REDACTED]"),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r5-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("ABC", "DEF", "DUMMY", "alice", "123.45", "tok123456", "dXNlcjpwYXNz"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason


def test_r6_linear_scanner_escaped_quotes_cjk_delims_urls_adjacent_keys_and_auth_suffixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R6 P1-1..P1-4 & P2: deterministic linear scanner end-to-end via IncidentService."""
    data_dir = tmp_path / "r6_linear_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)

    # P1-1: multi-layer escaped quotes (\\\" inside \") for password, Authorization, Authorization: Bearer
    raw_pwd_esc = r'auth failed;password="ABC\" DEF DUMMY"，请重试'
    raw_auth_esc = r'auth failed;Authorization: "ABC\" DEF DUMMY"，请重试'
    raw_bearer_esc = r'auth failed;Authorization: Bearer "ABC\" DEF DUMMY"，请重试'
    # P1-1 unclosed multi-layer escaped quote fails closed to end of string
    raw_unclosed_esc = r'auth failed;password=\"ABC\\\" DEF DUMMY'

    cases = [
        # P1-1
        (
            "acc-p11-pwd",
            json.dumps({"message": json.dumps(raw_pwd_esc, ensure_ascii=False)[1:-1]}),
            "auth failed;[REDACTED]",
        ),
        (
            "acc-p11-auth",
            json.dumps({"message": json.dumps(raw_auth_esc, ensure_ascii=False)[1:-1]}),
            "auth failed;[REDACTED]",
        ),
        (
            "acc-p11-bearer",
            json.dumps({"message": json.dumps(raw_bearer_esc, ensure_ascii=False)[1:-1]}),
            "auth failed;[REDACTED]",
        ),
        (
            "acc-p11-unclosed",
            json.dumps({"message": raw_unclosed_esc}),
            "auth failed;[REDACTED]",
        ),
        # P1-2: fullwidth/CJK punctuation boundaries (： ， ；) — unified fail-closed preserves prefix
        (
            "acc-p12-colon",
            '登录失败：password="ABC DUMMY"，请重试',
            "登录失败：[REDACTED]",
        ),
        (
            "acc-p12-comma",
            'auth failed;password="ABC"，password="DEF DUMMY"，请重试',
            "auth failed;[REDACTED]",
        ),
        (
            "acc-p12-semi",
            'auth failed；password="ABC"；password="DEF DUMMY"；请重试',
            "auth failed；[REDACTED]",
        ),
        # P1-3: URL inside quoted sensitive value (linear scan runs before _URI_RE)
        (
            "acc-p13-pwd-url",
            r'auth failed;password="ABC https://host/\" DEF DUMMY"，请重试',
            "auth failed;[REDACTED]",
        ),
        (
            "acc-p13-auth-url",
            r'auth failed;Authorization: "ABC https://host/\" DEF DUMMY"，请重试',
            "auth failed;[REDACTED]",
        ),
        (
            "acc-p13-bearer-url",
            r'auth failed;Authorization: Bearer "ABC https://host/\" DEF DUMMY"，请重试',
            "auth failed;[REDACTED]",
        ),
        # P1-4: unquoted plain value & fail-closed Authorization header
        (
            "acc-p14-colon-kv",
            'auth failed:password=ABC:password="DEF DUMMY" retry later',
            "auth failed:[REDACTED]",
        ),
        (
            "acc-p14-noscheme-auth",
            'Authorization: ABC password="DEF DUMMY" retry later',
            None,
        ),
        # P2: fail-closed Authorization header & standalone Basic credential stopping before CJK punctuation
        (
            "acc-p2-bearer-colon",
            "auth failed;Authorization: Bearer ABCDUMMY:retry later",
            "auth failed;[REDACTED]",
        ),
        (
            "acc-p2-basic-cjk",
            "auth failed;Authorization: Basic ABCDUMMY，稍后再试",
            "auth failed;[REDACTED]",
        ),
        (
            "acc-p2-standalone-basic-cjk",
            "Basic ABCDUMMY，稍后再试",
            "[REDACTED]，稍后再试",
        ),
    ]

    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r6-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("DUMMY", "ABC", "DEF", "https://host/"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason


def test_r7_p1_1_p1_2_p1_3_p2_1_p2_2_delims_cjk_quotes_digest_admin_readback_and_linear_perf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """R7 P1-1 (。！？、& delimiters), P1-2 (fullwidth ： & “...”/‘...’), P1-3 (Digest & embedded KV in Auth),
    P2-1 (non-cash_flow / mixed compensation_pending readback), P2-2 (strict O(N) linear time across 1K-8K)."""
    import shlex
    import time
    from src.domain.incidents import _redact_sensitive_assignments_linear, sanitize_error_reason

    # 1. P1-1, P1-2, P1-3 end-to-end via IncidentService
    data_dir = tmp_path / "r7_san_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    cases = [
        # P1-1: 。 、 & ！ ？ symmetric delimiter splitting — unified fail-closed preserves prefix
        ("acc-d-period", '登录失败：password=ABC。password="DEF DUMMY"，请重试', "登录失败：[REDACTED]"),
        ("acc-d-dunhao", '登录失败：password=ABC、password="DEF DUMMY"，请重试', "登录失败：[REDACTED]"),
        ("acc-d-amp", '登录失败：password=ABC&password="DEF DUMMY"，请重试', "登录失败：[REDACTED]"),
        ("acc-d-excl", '登录失败：password=ABC！password="DEF DUMMY"，请重试', "登录失败：[REDACTED]"),
        ("acc-d-qmark", '登录失败：password=ABC？password="DEF DUMMY"，请重试', "登录失败：[REDACTED]"),
        # P1-2: fullwidth ： operator & CJK paired quotes “...” / ‘...’ (unified fail-closed)
        ("acc-fw-pwd", 'password："ABC DUMMY"', None),
        ("acc-fw-auth", '登录失败：Authorization：Bearer "ABC DUMMY"，请重试', "登录失败：[REDACTED]"),
        ("acc-cjk-dq", "password=“ABC DUMMY”，请重试", None),
        ("acc-cjk-sq", "password=‘ABC DUMMY’，请重试", None),
        ("acc-cjk-unclosed", "登录失败：password=“ABC DUMMY，请重试", "登录失败：[REDACTED]"),
        # P1-3: Authorization headers fail closed while preserving prefixes
        (
            "acc-digest-full",
            'Authorization: Digest username="alice", realm="demo", nonce="DUMMY", uri="/", response="ABCDUMMY"',
            None,
        ),
        (
            "acc-digest-suffix",
            'auth failed;Authorization: Digest username="alice", realm="demo", nonce="DUMMY", uri="/", response="ABCDUMMY"; retry later',
            "auth failed;[REDACTED]",
        ),
        (
            "acc-digest-unclosed",
            'auth failed;Authorization: Digest username="alice", nonce="DUMMY',
            "auth failed;[REDACTED]",
        ),
        ("acc-auth-kv", 'Authorization: password="ABC DUMMY"', None),
        (
            "acc-auth-kv-suffix",
            'auth failed;Authorization: password="ABC DUMMY" retry later',
            "auth failed;[REDACTED]",
        ),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r7-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("ABC", "DEF", "DUMMY", "alice", "demo"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason

    # 2. P2-1: Feishu backend non-cash_flow & mixed compensation_pending recommend admin audit & readback hits e1
    feishu_dir = tmp_path / "r7_feishu_eff"
    feishu_dir.mkdir()
    feishu_cfg = tmp_path / "r7_feishu_eff.yaml"
    feishu_cfg.write_text(f"data:\n  dir: {feishu_dir}\nstorage:\n  backend: feishu\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, feishu_cfg, feishu_dir)
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "feishu")
    monkeypatch.setattr(
        "src.feishu_storage.FeishuStorage.__init__",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("FeishuStorage must NOT be constructed")),
    )

    eff_db = feishu_dir / "cash_flow_effects.sqlite3"
    eff_store = CashFlowEffectStore.initialize(cutover_date="2026-07-01", db_path=eff_db, data_dir=feishu_dir)
    with eff_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO cash_flow_effects(
                effect_id, effect_kind, record_id, version, account, broker, currency,
                signed_amount, flow_date, hash_contract_version, source_hash, source_json,
                state, mode, created_at, updated_at
            ) VALUES
            ('e1', 'broker_cash_reconciliation', 'r-reconcile-1', 1, 'lx', '富途', 'USD', '100', '2026-08-01', 'cash-flow-effects.v1', 'h1', '{"account":"lx"}', 'compensation_pending', 'pending_choice', '2026-12-26T10:00:00', '2026-12-26T10:05:00'),
            ('e2-reconcile', 'broker_cash_reconciliation', 'r-mix-1', 1, 'lx-mix', '富途', 'USD', '50', '2026-08-01', 'cash-flow-effects.v1', 'h2', '{"account":"lx-mix"}', 'compensation_pending', 'pending_choice', '2026-12-26T10:00:00', '2026-12-26T10:01:00'),
            ('e2-cf-newer', 'cash_flow', 'r-mix-2', 1, 'lx-mix', '富途', 'USD', '75', '2026-08-01', 'cash-flow-effects.v1', 'h3', '{"account":"lx-mix"}', 'compensation_pending', 'pending_choice', '2026-12-26T10:00:00', '2026-12-26T10:10:00')
            """
        )

    eff_incidents = {
        inc["account"]: inc
        for inc in IncidentService(data_dir=feishu_dir).list_incidents()["incidents"]
        if inc["error_code"] == "CASH_FLOW_EFFECT_COMPENSATION_PENDING"
    }
    lx_cmd = eff_incidents["lx"]["suggested_readback_cmd"]
    mix_cmd = eff_incidents["lx-mix"]["suggested_readback_cmd"]
    assert lx_cmd == "mino admin audit cash-flow effects list --account lx --json"
    assert mix_cmd == "mino admin audit cash-flow effects list --account lx-mix --json"

    # Execute generated readback command and assert it actually returns e1 with zero FeishuStorage init
    assert cli_main(shlex.split(lx_cmd)[1:]) == 0
    rb_lx = json.loads(capsys.readouterr().out)
    assert [e["effect_id"] for e in rb_lx["data"]["effects"]] == ["e1"]

    assert cli_main(shlex.split(mix_cmd)[1:]) == 0
    rb_mix = json.loads(capsys.readouterr().out)
    assert {e["effect_id"] for e in rb_mix["data"]["effects"]} == {"e2-reconcile", "e2-cf-newer"}

    # 3. P2-2: Strict O(N) linear time across 1KB / 2KB / 4KB / 8KB (no quadratic O(N^2) blow-up)
    for gen in (
        lambda n: "TOKEN" * (n // 5),
        lambda n: "TOKEN " * (n // 6),
        lambda n: "\\" * n,
    ):
        timings: dict[int, float] = {}
        for size in (1024, 2048, 4096, 8192):
            sample = gen(size)
            t0 = time.perf_counter()
            for _ in range(3):
                _redact_sensitive_assignments_linear(sample)
                sanitize_error_reason(sample)
            timings[size] = (time.perf_counter() - t0) / 3.0
        # Linear 8x growth should be ~8x (quadratic would be ~64x); allow generous headroom for CI jitter.
        assert timings[8192] < 0.25
        assert timings[8192] / max(timings[1024], 1e-6) < 20.0


def test_r8_p1_1_p1_2_p1_3_p2_1_p2_2_auth_eq_punct_cookie_no_recursion_and_linear_token_email(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R8 P1-1 (Authorization= & Bearer nested KV), P1-2 (!/?/. before KV), P1-3 (multi-pair Cookie/Set-Cookie),
    P2-1 (no RecursionError on 600x nested Authorization:), P2-2 (O(N) Token + A*N and TOKEN- repeat)."""
    import time
    from src.domain.incidents import sanitize_error_reason

    data_dir = tmp_path / "r8_san_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    cases = [
        # P1-1: Authorization= / Authorization: fail closed with zero leakage
        ("acc-aeq-1", "Authorization=Bearer ABCDUMMY retry", None),
        ("acc-aeq-2", 'Authorization=Bearer "ABC DEF DUMMY" retry', None),
        ("acc-aeq-3", 'Authorization: Bearer password="ABC DUMMY" retry', None),
        ("acc-aeq-4", 'Authorization=Bearer password="ABC DUMMY" retry', None),
        # P1-2: ! / ? / . after secret KV — unified fail-closed redacts to EOF with zero leak
        ("acc-p-excl", 'password=ABC!password="DEF DUMMY" retry', None),
        ("acc-p-qmark", 'password=ABC?password="DEF DUMMY" retry', None),
        ("acc-p-dot", 'password=ABC.password="DEF DUMMY" retry', None),
        ("acc-p-keepdot", "password=abc.def.ghi retry", None),
        # P1-3: Cookie / Set-Cookie fail closed while preserving prefixes
        ("acc-ck-1", "Cookie: sid=ABC; session=DUMMY", None),
        ("acc-ck-2", "auth failed;Cookie: sid=ABC; session=DUMMY; retry later", "auth failed;[REDACTED]"),
        (
            "acc-ck-3",
            'auth failed;Set-Cookie: sid="ABC DEF"; session="GHI DUMMY"; retry later',
            "auth failed;[REDACTED]",
        ),
        ("acc-ck-4", "Cookie: sid=ABC; session=DUMMY，请重试", None),
        # P2-1: 600x nested Authorization: must NOT raise RecursionError and must fail closed
        ("acc-nest-1", "Authorization: " * 600 + 'password="ABC DUMMY"', None),
        ("acc-nest-2", "auth failed; " + "Authorization: " * 600 + 'password="ABC DUMMY"', "auth failed; [REDACTED]"),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r8-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("ABC", "DEF", "GHI", "DUMMY"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason

    # P2-2: Full sanitize_error_reason strictly O(N) on 'Token ' + 'A'*N, 'TOKEN-' repeat, and '@' spam
    assert sanitize_error_reason("auth failed: token expired") == "auth failed: token expired"
    assert sanitize_error_reason("auth failed: Token AbcDef123 retry") == "auth failed: [REDACTED] retry"
    assert sanitize_error_reason("contact alice@example.com. retry") == "contact [REDACTED]. retry"
    assert sanitize_error_reason("failed https://user@example.com/secret retry") == "failed [REDACTED] retry"

    for gen in (
        lambda n: "Token " + "A" * n,
        lambda n: "TOKEN-" * (n // 6),
        lambda n: "a@" * (n // 2),
    ):
        timings: dict[int, float] = {}
        for size in (1024, 2048, 4096, 8192):
            sample = gen(size)
            t0 = time.perf_counter()
            for _ in range(3):
                sanitize_error_reason(sample)
            timings[size] = (time.perf_counter() - t0) / 3.0
        assert timings[8192] < 0.25
        assert timings[8192] / max(timings[1024], 1e-6) < 20.0


def test_r9_p1_1_p1_2_p1_3_p2_rfc6265_cookie_quote_wrapped_bearer_split_and_linear_currency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R9 P1-1 (RFC 6265 Cookie/Set-Cookie), P1-2 (quote-wrapped headers/assignments),
    P1-3 (Bearer cred split before embedded KV), P2 (O(N) linear currency scanner on '1,'*(N//2))."""
    import time
    from src.domain.incidents import sanitize_error_reason

    data_dir = tmp_path / "r9_san_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    cases = [
        # P1-1: Cookie / Set-Cookie fail closed with zero leakage
        ("acc-ck-amp", "Cookie: sid=ABC&DUMMY; session=MORESECRET; retry later", None),
        (
            "acc-sck-amp",
            "Set-Cookie: sid=ABC&x=DUMMY; Path=/; Secure; retry later",
            None,
        ),
        ("acc-ck-dollar", "Cookie: sid=ABC; app$session=DUMMY", None),
        ("acc-ck-dollar-cjk", "Cookie: sid=ABC; app$session=DUMMY，请重试", None),
        (
            "acc-sck-exp",
            "Set-Cookie: sid=ABC; Expires=Wed, 21 Oct 2015 07:28:00 GMT; HttpOnly; Partitioned; retry later",
            None,
        ),
        # P1-2: quote-wrapped sensitive headers fail closed (preserving prefix) + quoted key compat
        (
            "acc-qw-auth",
            'request failed: \'Authorization=Bearer "ABC DUMMY"\' retry',
            "request failed: '[REDACTED]",
        ),
        ("acc-qw-cookie", "'Cookie: sid=ABC; session=DUMMY' retry", None),
        ("acc-qkey-compat", 'auth failed; "password": "ABC"', "auth failed; [REDACTED]"),
        # P1-3: Authorization headers fail closed with zero leakage
        ("acc-b-dotkv", 'Authorization: Bearer ABC.password="DEF DUMMY" retry', None),
        ("acc-b-eqkv", 'Authorization: Bearer ABC=password="DEF DUMMY" retry', None),
        ("acc-b-jwt", "Authorization: Bearer eyJhbGci.eyJzdWI.SflKxw retry", None),
        ("acc-b-b64", "Authorization: Basic dXNlcjpwYXNz== retry", None),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r9-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("ABC", "DEF", "DUMMY", "MORESECRET", "eyJhbGci", "dXNlcjpwYXNz"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason

    # P2: Currency redaction parity + O(N) linear time on '1,' * (N // 2) across 1K..8K
    assert sanitize_error_reason("loss $1,234.56 today") == "loss [REDACTED] today"
    assert sanitize_error_reason("loss USD -500.25 today") == "loss [REDACTED] today"
    assert sanitize_error_reason("loss 1,000 CNY today") == "loss [REDACTED] today"

    timings: dict[int, float] = {}
    for size in (1024, 2048, 4096, 8192):
        sample = "1," * (size // 2)
        t0 = time.perf_counter()
        for _ in range(3):
            sanitize_error_reason(sample)
        timings[size] = (time.perf_counter() - t0) / 3.0
    assert timings[8192] < 0.25
    assert timings[8192] / max(timings[1024], 1e-6) < 20.0


def test_r10_p1_1_p1_2_p2_1_cookie_chars_auth_schemes_and_signed_currency_trailing_comma(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R10 P1-1 (cookie values with )/]/}/'), P1-2 (ApiKey/OAuth/AWS4/unknown Authorization schemes),
    P2-1 ($-500.25 & USD 123,fees without swallowing trailing comma)."""
    data_dir = tmp_path / "r10_san_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    cases = [
        # P1-1: Cookie / Set-Cookie fail closed with zero leakage
        ("acc-c-rparen", "Cookie: sid=ABC)DUMMY; session=MORESECRET; retry later", None),
        ("acc-c-sq", "Cookie: sid=ABC'DUMMY; session=MORESECRET; retry later", None),
        ("acc-c-rbrack", "Set-Cookie: sid=ABC]DUMMY; Path=/; Secure; retry later", None),
        ("acc-c-rbrace", "Cookie: sid=ABC}DUMMY; session=MORESECRET; retry later", None),
        ("acc-c-wrapped", "'Cookie: sid=ABC'DUMMY; session=MORESECRET' retry", None),
        # P1-2: Authorization schemes all fail closed with zero leakage
        ("acc-a-apikey", "Authorization: ApiKey ABCDUMMY retry", None),
        ("acc-a-bot", "Authorization: Bot ABCDUMMY retry", None),
        (
            "acc-a-oauth",
            'Authorization: OAuth oauth_consumer_key="ABC", oauth_signature="DUMMY"; retry later',
            None,
        ),
        (
            "acc-a-aws4",
            "Authorization: AWS4-HMAC-SHA256 Credential=AKIA1234567890AB/20261226/us-east-1/s3/aws4_request, SignedHeaders=host;x-amz-date, Signature=abcdef123456; retry later",
            None,
        ),
        ("acc-a-unk-cred", "Authorization: CustomScheme ABCDUMMY retry", None),
        ("acc-a-unk-q", 'Authorization: CustomScheme "ABC DEF DUMMY" retry', None),
        ("acc-a-unk-kv", 'Authorization: CustomScheme password="ABC DUMMY" retry', None),
        ("acc-a-unk-prm", 'Authorization: CustomScheme key="ABC", sig="DUMMY"; retry later', None),
        ("acc-a-unk-amb", "Authorization: CustomScheme @@@ DUMMY; retry later", None),
        # P2-1: signed symbol currency ($-500.25) & trailing comma preserved (USD 123,fees)
        ("acc-m-negsym", "loss $-500.25 today", "loss [REDACTED] today"),
        ("acc-m-possym", "gain $+500.25 today", "gain [REDACTED] today"),
        ("acc-m-comma", "loss USD 123,fees", "loss [REDACTED],fees"),
        ("acc-m-symcomma", "loss $123,fees", "loss [REDACTED],fees"),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r10-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("ABC", "DEF", "DUMMY", "MORESECRET", "AKIA", "abcdef123456", "500.25", "123"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason


def test_r11_unified_cookie_rfc6265_and_authorization_token68_vs_param_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R11 P1-1 (Cookie double-quote only & outer-quote lookahead), P1-2 (HTTP token schemes),
    P1-3 (param lists starting with sensitive keys), P1-4 (!/%// in unquoted param values),
    P2-1 (token68 ending in = preserves ; retry later)."""
    data_dir = tmp_path / "r11_san_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    cases = [
        # P1-1..P2-1: All Cookie / Authorization shapes fail closed uniformly with zero leakage
        ("acc-ck-sq", "Cookie: sid='ABC'DUMMY; session=MORESECRET; retry later", None),
        ("acc-ck-outer", "'Cookie: sid=ABC'; session=MORESECRET' retry", None),
        ("acc-ck-outer-stop", "'Cookie: sid=ABC'; retry later", None),
        ("acc-sch-x", "Authorization: X DUMMY; retry later", None),
        ("acc-sch-plus", "Authorization: Foo+Bar DUMMY; retry later", None),
        ("acc-pl-custom", "Authorization: CustomScheme token=ABC, sig=DUMMY; retry later", None),
        ("acc-pl-apikey", 'Authorization: ApiKey key="ABC DUMMY", sig=MORESECRET; retry later', None),
        ("acc-pl-bearer", 'Authorization: Bearer password="ABC DUMMY", sig=MORESECRET; retry later', None),
        ("acc-pv-excl", "Authorization: OAuth key=ABC!DUMMY, sig=MORESECRET; retry later", None),
        ("acc-pv-pct", "Authorization: CustomScheme key=ABC%2FDUMMY, sig=MORESECRET; retry later", None),
        ("acc-t68-custom", "Authorization: CustomScheme YWJjZGU=; retry later", None),
        ("acc-t68-oauth", "Authorization: OAuth YWJjZGU=; retry later", None),
        ("acc-t68-basic", "Authorization: Basic dXNlcjpwYXNz==; retry later", None),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r11-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("ABC", "DUMMY", "MORESECRET", "YWJjZGU", "dXNlcjpwYXNz"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason


def test_r12_outer_quote_tightening_rfc9110_single_quote_and_empty_comma_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R12 P1-1 (outer closing quote disallows )/]/} and , in auth param list),
    P1-2 (RFC 9110 single-quote as token char in param value & scheme),
    P1-3 (skip consecutive empty comma items ,, / , , in auth param lists)."""
    data_dir = tmp_path / "r12_san_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    cases = [
        # P1-1..P1-3: All Cookie / Authorization cases fail closed uniformly with zero leakage
        ("acc-oq-rparen", "'Cookie: sid=ABC')DUMMY; session=MORESECRET' retry", None),
        ("acc-oq-rbrack", "'Cookie: sid=ABC']DUMMY; session=MORESECRET' retry", None),
        ("acc-oq-rbrace", "'Cookie: sid=ABC'}DUMMY; session=MORESECRET' retry", None),
        ("acc-oq-authcomma", "'Authorization: OAuth key=ABC', sig=MORESECRET' retry", None),
        ("acc-sq-param", "Authorization: OAuth key='ABC'DUMMY, sig=MORESECRET; retry later", None),
        ("acc-sq-scheme", "Authorization: 'Foo' DUMMY; retry later", None),
        ("acc-sq-scheme-pl", "Authorization: 'Foo' key=ABC, sig=MORESECRET; retry later", None),
        ("acc-sq-whole", "Authorization: 'ABC DEF DUMMY' retry later", None),
        ("acc-ec-double", "Authorization: OAuth key=ABC,, sig=MORESECRET; retry later", None),
        ("acc-ec-spaced", "Authorization: OAuth key=ABC, , sig=MORESECRET; retry later", None),
        ("acc-ec-residual", "Authorization: OAuth key=ABC, stray_secret_DUMMY; retry later", None),
        ("acc-ec-trailsemi", "Authorization: OAuth key=ABC,,; retry later", None),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r12-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("ABC", "DEF", "DUMMY", "MORESECRET", "stray_secret"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason


def test_r13_fail_closed_http_headers_proxy_auth_prefixes_json_siblings_and_glued_kv_quotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R13 architecture simplification: fail-closed HTTP credential headers (Authorization,
    Proxy-Authorization, Cookie, Set-Cookie), prefix/JSON-sibling/diagnostic preservation,
    and hardened glued trailing text after closed quotes on regular kv fields."""
    data_dir = tmp_path / "r13_fc_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    cases = [
        # R13 P1-1..P1-3 & P2-1 exact reproductions -> fail-closed None, zero leakage
        ("acc-r13-p11-ck", "'Cookie: sid=ABC' ; session=MORESECRET' retry", None),
        ("acc-r13-p11-au", "'Authorization: OAuth key=ABC' , sig=MORESECRET' retry", None),
        ("acc-r13-p12-a", "Authorization: 'Foo key=ABC', sig=MORESECRET; retry later", None),
        ("acc-r13-p12-b", "Authorization: 'Foo' status = DUMMY; retry later", None),
        ("acc-r13-p13-dq", 'Authorization: OAuth key="ABC"DUMMY, sig=MORESECRET; retry later', None),
        ("acc-r13-p13-sq", "Authorization: OAuth key='ABC DUMMY', sig=MORESECRET; retry later", None),
        ("acc-r13-p21", "Authorization: OAuth key=ABC, sig=; retry later", None),
        # Proxy-Authorization fail-closed (bare and with prefix)
        ("acc-r13-proxy", "Proxy-Authorization: Basic dXNlcjpwYXNz; retry later", None),
        (
            "acc-r13-proxy-pre",
            "upstream 407: Proxy-Authorization: Basic dXNlcjpwYXNz; retry later",
            "upstream 407: [REDACTED]",
        ),
        # Diagnostic prefixes before HTTP headers preserved
        (
            "acc-r13-pre-auth",
            "auth failed; Authorization: Bearer DUMMY; retry later",
            "auth failed; [REDACTED]",
        ),
        (
            "acc-r13-pre-ck",
            "upstream 401: Cookie: sid=ABC; session=MORESECRET",
            "upstream 401: [REDACTED]",
        ),
        # JSON sibling safe field preserved while header leaf fails closed
        (
            "acc-r13-json-sib",
            json.dumps({"error": "upstream 401", "detail": "Authorization: Bearer DUMMY"}),
            "upstream 401",
        ),
        # Non-assignment normal diagnostics preserved verbatim
        ("acc-r13-diag-auth", "authorization failed: timeout", "authorization failed: timeout"),
        ("acc-r13-diag-ck", "cookie expired", "cookie expired"),
        ("acc-r13-diag-tok", "token expired", "token expired"),
        (
            "acc-r13-diag-futu",
            "Futu pending_asset is missing or negative",
            "Futu pending_asset is missing or negative",
        ),
        # Unified fail-closed secret KV: preserves prefix, drops entire assignment tail
        ("acc-r13-kv-glued1", 'password="ABC"DUMMY', None),
        ("acc-r13-kv-glued2", 'login failed: password="ABC"DUMMY; retry later', "login failed: [REDACTED]"),
        ("acc-r13-kv-glued3", "login failed: token='ABC'DUMMY，请重试", "login failed: [REDACTED]"),
        ("acc-r13-kv-clean1", 'password="ABC"; retry later', None),
        ("acc-r13-kv-clean2", 'login failed: password="ABC"，请重试', "login failed: [REDACTED]"),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r13-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("ABC", "DUMMY", "MORESECRET", "dXNlcjpwYXNz"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason


def test_r14_universal_boundary_nested_kv_json_headers_multiline_tb_cjk_quotes_and_result_json_dict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R14 P1-1 (universal non-ident left boundary), P1-2 (nested kv & punctuation split after quote),
    P1-3 (JSON Proxy-Authorization/Set-Cookie subtree skip), P1-4 (multi-line Traceback exception block),
    P2-1 (CJK quote residual emptiness), P2-2 (structured result_json.error dict), and O(N) scaling."""
    import time
    from src.domain.incidents import sanitize_error_reason

    data_dir = tmp_path / "r14_san_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    cases = [
        # P1-1: universal complement left boundary (], |, <, >) while preserving ident_ & hyphenated non-keys
        ("acc-ub-ck", "[warn]Cookie: sid=ABC", "[warn][REDACTED]"),
        ("acc-ub-proxy", "user|Proxy-Authorization: OAuth key=DUMMY", "user|[REDACTED]"),
        ("acc-ub-auth", "[warn]Authorization: Bearer DUMMY", "[warn][REDACTED]"),
        ("acc-ub-ident", "sync_state=keep_me", "sync_state=keep_me"),
        ("acc-ub-ident2", "token_count=3", "token_count=3"),
        # P1-2: nested sensitive header/KV — unified fail-closed preserves prefix with zero leakage
        ("acc-nk-ck", 'password="ABC"!Cookie: sid=DUMMY', None),
        ("acc-nk-ck-pre", 'login failed: password="ABC"!Cookie: sid=DUMMY', "login failed: [REDACTED]"),
        ("acc-nk-pwd-e", 'password="ABC"!password="DEF DUMMY"', None),
        ("acc-nk-pwd-q", 'login failed: password="ABC"?password="DEF DUMMY"', "login failed: [REDACTED]"),
        ("acc-nk-pwd-d", 'login failed: password="ABC".password="DEF DUMMY"', "login failed: [REDACTED]"),
        ("acc-nk-tok-au", "token=Authorization: OAuth key=DUMMY", None),
        ("acc-nk-tok-pre", "auth failed; token=Authorization: OAuth key=DUMMY", "auth failed; [REDACTED]"),
        ("acc-nk-deep", "token=" * 600 + 'password="ABC DUMMY"', None),
        # P1-3: JSON Proxy-Authorization & Set-Cookie subtrees skipped completely
        (
            "acc-jh-proxy",
            json.dumps({"error": "timeout", "Proxy-Authorization": {"message": "DUMMY"}}),
            "timeout",
        ),
        (
            "acc-jh-setck",
            json.dumps({"error": "timeout", "Set-Cookie": {"detail": "DUMMY"}}),
            "timeout",
        ),
        # P1-4: multi-line Traceback preserves full final exception block (never drops Cookie: head)
        (
            "acc-tb-multi",
            'Traceback (most recent call last):\n  File "/app/x.py", line 1\n    run()\nError: Cookie: sid=ABC;\n session=DUMMY',
            "Error: [REDACTED]",
        ),
        (
            "acc-tb-min",
            "Traceback (most recent call last):\nError: Cookie: sid=ABC;\n session=DUMMY",
            "Error: [REDACTED]",
        ),
        (
            "acc-tb-single",
            'Traceback (most recent call last):\n  File "/app/x.py", line 1\n    run()\nValueError: Futu pending_asset is missing or negative',
            "ValueError: Futu pending_asset is missing or negative",
        ),
        # P2-1: CJK quotes/brackets wrapped around headers reduce to None
        ("acc-cjk-dq", "“Cookie: sid=ABC”", None),
        ("acc-cjk-sq", "‘Authorization: OAuth key=ABC’", None),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r14-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )
        # P2-2: last_error is NULL, result_json.error is a nested dict -> structured pass-through
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, result_json, created_at, updated_at, source
            ) VALUES (
                'acc-rj-dict', 'req-r14-rj', 'completed', 2, '2026-12-26T10:15:00',
                NULL, ?, '2026-12-26T09:00:00', '2026-12-26T10:30:00', 'om_durable'
            )
            """,
            (
                json.dumps({
                    "success": False,
                    "status": "failed",
                    "error": {
                        "error": "upstream 401",
                        "detail": "Authorization: Bearer DUMMY",
                    },
                }),
            ),
        )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("ABC", "DEF", "DUMMY", "sid=", "session="):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason
    assert by_acc["acc-rj-dict"]["error_reason"] == "upstream 401"

    # O(N) linear scaling guard on punctuation-dense & pipe-delimited inputs
    for gen in (
        lambda n: "password=a" + "!" * n,
        lambda n: "a|b" * (n // 3),
        lambda n: "token=" * (n // 6) + "x",
    ):
        timings: dict[int, float] = {}
        for size in (1024, 2048, 4096, 8192):
            sample = gen(size)
            t0 = time.perf_counter()
            for _ in range(3):
                sanitize_error_reason(sample)
            timings[size] = (time.perf_counter() - t0) / 3.0
        assert timings[8192] < 0.25
        assert timings[8192] / max(timings[1024], 1e-6) < 20.0


def test_r15_unindented_tb_json_before_tb_leading_delim_no_financial_downgrade_hyphen_and_bs_perf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R15 P1-1 (unindented multi-line Traceback & pre-TB prefix), P1-2 (JSON decoded before TB),
    P1-3 (leading delimiter before sensitive header/KV), P1-4 (no financial downgrade on outer kv),
    P1-5 (standalone hyphen delimiter vs compound key hyphen), P2-1 (O(N) backslash runs in kv)."""
    import time
    from src.domain.incidents import sanitize_error_reason

    data_dir = tmp_path / "r15_san_data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)

    op_db = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=data_dir)
    cases = [
        # P1-1: unindented continuation lines & pre-Traceback credential prefix
        (
            "acc-tb-unind",
            "Traceback (most recent call last):\nError: Cookie: sid=ABC;\nsession=DUMMY",
            "Error: [REDACTED]",
        ),
        (
            "acc-tb-frames",
            'Traceback (most recent call last):\n  File "/app/x.py", line 1\n    run()\n    ^^^\nError: Cookie: sid=ABC;\nsession=DUMMY',
            "Error: [REDACTED]",
        ),
        (
            "acc-tb-pre",
            'Error: Cookie: sid=ABC;\nTraceback (most recent call last):\n  File "/app/x.py", line 1\n    run()\nRuntimeError: boom',
            "Error: [REDACTED]",
        ),
        # P1-2: structured & truncated JSON containing Proxy-Authorization + Traceback text
        (
            "acc-jtb-valid",
            json.dumps({
                "error": "timeout",
                "Proxy-Authorization": {"message": "Traceback (most recent call last): DUMMY"},
            }),
            "timeout",
        ),
        (
            "acc-jtb-trunc",
            '{"error":"timeout","Proxy-Authorization":{"message":"Traceback (most recent call last): DUMMY',
            None,
        ),
        (
            "acc-jtb-pretr",
            'sync failed {"Proxy-Authorization":{"message":"Traceback (most recent call last): DUMMY',
            "sync failed [REDACTED]",
        ),
        # P1-3: leading separator(s) immediately before sensitive header/KV
        ("acc-ld-ck1", "token=!Cookie: sid=DUMMY", None),
        ("acc-ld-ck2", "token=!!Cookie: sid=DUMMY", None),
        ("acc-ld-pwd", 'password=!password="DEF DUMMY"', None),
        ("acc-ld-pre", "auth failed; token=!Cookie: sid=DUMMY", "auth failed; [REDACTED]"),
        # P1-4: outer kv never downgrades to numeric-only financial key
        ("acc-nf-price", "token=price=DUMMY", None),
        ("acc-nf-amt", "token=amount=1DUMMY", None),
        ("acc-nf-topnum", "price=123.45", None),
        ("acc-nf-toptxt", "price=unavailable", "price=unavailable"),
        # P1-5: standalone hyphen delimiter vs compound-key internal hyphen
        ("acc-hy-warn", "[warn]-Cookie: sid=DUMMY", "[warn]-[REDACTED]"),
        ("acc-hy-sp", "auth failed -Cookie: sid=DUMMY", "auth failed -[REDACTED]"),
        ("acc-hy-dbl", "--Cookie: sid=DUMMY", None),
        ("acc-hy-comp1", "X-Cookie: keep_me", "X-Cookie: keep_me"),
        ("acc-hy-comp2", "non-secret=keep_me", "non-secret=keep_me"),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r15-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("ABC", "DEF", "DUMMY", "sid=", "session="):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason

    # P2-1: O(N) linear scaling guard on backslash runs inside plain & glued-quoted kv values
    for gen in (
        lambda n: "password=a" + "\\" * n,
        lambda n: 'password="a"' + "\\" * n,
    ):
        timings: dict[int, float] = {}
        for size in (1024, 2048, 4096, 8192):
            sample = gen(size)
            t0 = time.perf_counter()
            for _ in range(3):
                sanitize_error_reason(sample)
            timings[size] = (time.perf_counter() - t0) / 3.0
        assert timings[8192] < 0.25
        assert timings[8192] / max(timings[1024], 1e-6) < 20.0


def test_r16_traceback_standalone_glued_kv_nested_financial_json_keys_and_compound_linear(tmp_path):
    """R16 end-to-end regression: standalone-line Traceback + post-Traceback JSON re-filtering,
    closed-quote immediately adjacent to sensitive header/KV, outer secret KV encountering nested
    financial key, JSON ACCESS_KEY/AUTH_KEY alignment, and O(N) compound-key scanning."""
    import time

    data_dir = tmp_path / "data"
    op_store = OperationStateStore(data_dir / "mino_operation_state.sqlite3")
    tb = "Traceback (most recent call last):"

    cases: list[tuple[str, str, str | None]] = [
        # P1-1: standalone-line Traceback header + post-Traceback structured/truncated JSON re-filter
        (
            "acc-tb-emb1",
            tb + '\nError: {"Proxy-Authorization":{"message":"' + tb + ' DUMMY"}}',
            "Error: [REDACTED]",
        ),
        (
            "acc-tb-trunc",
            tb + '\nError: {"Set-Cookie":{"message":"' + tb + ' DUMMY',
            "Error: [REDACTED]",
        ),
        (
            "acc-tb-whole",
            tb + '\n{"error":"timeout","Proxy-Authorization":{"message":"' + tb + ' DUMMY"}}',
            "timeout",
        ),
        (
            "acc-tb-frames",
            tb
            + '\n  File "/opt/mino/app.py", line 42, in run\n'
            + '    raise RuntimeError("fail")\n'
            + 'Error: {"error":"upstream 502","ACCESS_KEY":{"detail":"'
            + tb
            + ' DUMMY"}}',
            "Error: upstream 502",
        ),
        # P1-2: closed quote immediately adjacent to sensitive header/KV at quoted_end
        ("acc-gl-ck1", 'password="a"Cookie: sid=DUMMY', None),
        ("acc-gl-ck2", 'login failed: password="a"Cookie: sid=DUMMY', "login failed: [REDACTED]"),
        ("acc-gl-kv1", 'password="a"password="b DUMMY"', None),
        ("acc-gl-kv2", 'login failed: password="a"password="b DUMMY"', "login failed: [REDACTED]"),
        ("acc-gl-hdr", 'token="a"Authorization: Bearer DUMMY', None),
        ("acc-gl-qk", 'password="a""password"="b DUMMY"', None),
        # P1-3: outer secret KV encountering nested financial key keeps secret KV semantics
        ("acc-nf-q", 'token=price="a DUMMY"', None),
        ("acc-nf-sp", "token=price= DUMMY", None),
        ("acc-nf-preq", 'auth failed; token=price="a DUMMY"', "auth failed; [REDACTED]"),
        ("acc-nf-presp", "auth failed; token=price= DUMMY", "auth failed; [REDACTED]"),
        ("acc-nf-chain", "auth failed; token=price=amount=DUMMY retry later", "auth failed; [REDACTED]"),
        ("acc-nf-top-ok", "price=unavailable", "price=unavailable"),
        ("acc-nf-top-num", "price=123.45", None),
        # P1-4: JSON sensitive key alignment (ACCESS_KEY, AUTH_KEY, hyphenated & suffixed variants)
        ("acc-jk-acc", json.dumps({"error": "timeout", "ACCESS_KEY": {"message": "DUMMY"}}), "timeout"),
        ("acc-jk-auth", json.dumps({"error": "timeout", "AUTH_KEY": {"message": "DUMMY"}}), "timeout"),
        ("acc-jk-aws", json.dumps({"error": "timeout", "AWS_ACCESS_KEY": {"detail": "DUMMY"}}), "timeout"),
        ("acc-jk-awsid", json.dumps({"error": "timeout", "AWS_ACCESS_KEY_ID": {"detail": "DUMMY"}}), "timeout"),
        ("acc-jk-hy", json.dumps({"error": "timeout", "x-auth-key": {"detail": "DUMMY"}}), "timeout"),
        ("acc-jk-trunc", 'sync failed {"ACCESS_KEY":{"message":"DUMMY', "sync failed [REDACTED]"),
        ("acc-kv-acc", "sync failed access_key=DUMMY", "sync failed [REDACTED]"),
        ("acc-kv-auth", "sync failed auth_key=DUMMY", "sync failed [REDACTED]"),
        # P2-1: compound-key preservation alongside standalone hyphen delimiters
        ("acc-ck-x", "X-Cookie: keep_me", "X-Cookie: keep_me"),
        ("acc-ck-sc", "set-cookie: sid=DUMMY", None),
        ("acc-ck-ns", "non-secret=keep_me", "non-secret=keep_me"),
        ("acc-ck-warn", "[warn]-Cookie: sid=DUMMY", "[warn]-[REDACTED]"),
        ("acc-ck-dbl", "foo--Cookie: sid=DUMMY", "foo--[REDACTED]"),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r16-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("DUMMY", "sid=", "Bearer"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason

    # P2-1: O(N) linear scaling guard on double-hyphen and alternating-hyphen compound runs
    for gen in (
        lambda n: "a--" * (n // 3),
        lambda n: "a-" * (n // 2),
    ):
        timings: dict[int, float] = {}
        for size in (1024, 2048, 4096, 8192):
            sample = gen(size)
            t0 = time.perf_counter()
            for _ in range(3):
                sanitize_error_reason(sample)
            timings[size] = (time.perf_counter() - t0) / 3.0
        assert timings[8192] < 0.25
        assert timings[8192] / max(timings[1024], 1e-6) < 20.0


def test_r17_kv_auth_scheme_multi_embedded_json_and_nested_financial_inline_quotes(tmp_path):
    """R17 end-to-end regression: secret KV auth scheme prefix (Bearer/Basic/Token),
    multi-segment linear embedded JSON scanning with fail-closed truncated sensitive tail,
    nested financial keys after leading separators & inline quoted sub-values, and O(N) bounds."""
    import time

    data_dir = tmp_path / "data"
    op_store = OperationStateStore(data_dir / "mino_operation_state.sqlite3")

    cases: list[tuple[str, str, str | None]] = [
        # P1-1: secret KV value start with Bearer/Basic/Token scheme prefix
        ("acc-sc-br", "token=Bearer DUMMY", None),
        ("acc-sc-bs", "token=Basic DUMMY", None),
        ("acc-sc-brq", 'token=Bearer "ABC DUMMY"', None),
        ("acc-sc-tk", "token=Token sk_live_DUMMY1234", None),
        ("acc-sc-ctx", "auth failed; token=Bearer DUMMY; retry later", "auth failed; [REDACTED]"),
        ("acc-sc-bsctx", "auth failed; secret=Basic dXNlcjpwYXNz; retry later", "auth failed; [REDACTED]"),
        # P1-2: multi-segment embedded JSON linear scan + truncated sensitive tail fail-closed
        ("acc-ej-xak", 'Error: {} {"x-auth-key":{"message":"DUMMY', "Error: [REDACTED]"),
        ("acc-ej-aws", 'Error: {} {"AWS_ACCESS_KEY_ID":{"message":"DUMMY', "Error: [REDACTED]"),
        (
            "acc-ej-ok",
            'Error: {} {"error":"timeout","AWS_ACCESS_KEY_ID":{"message":"DUMMY"}}',
            "Error: [REDACTED] timeout",
        ),
        ("acc-ej-warn", 'Error: [warn] {"x-auth-key":"DUMMY', "Error: [warn] [REDACTED]"),
        ("acc-ej-arr", 'Error: {} [{"AWS_ACCESS_KEY_ID":"DUMMY', "Error: [REDACTED]"),
        # P1-3: outer secret KV with nested financial key after leading separators & inline quoted sub-values
        ("acc-nf-par", 'token=(price="a DUMMY")', None),
        ("acc-nf-ex", "token=!price= DUMMY", None),
        ("acc-nf-ex2", 'token=!!price="a DUMMY"', None),
        ("acc-nf-mid", 'token=abc!price="a DUMMY"', None),
        ("acc-nf-foo", 'token=(foo="a DUMMY")', None),
        ("acc-nf-glq", 'password="a"price="b DUMMY"', None),
        ("acc-nf-glex", 'password="a"!price="b DUMMY"', None),
        ("acc-nf-top-n", "price=123.45", None),
        ("acc-nf-top-t", "price=unavailable", "price=unavailable"),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r17-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("DUMMY", "ABC", "dXNlcjpwYXNz", "x-auth-key", "AWS_ACCESS_KEY_ID"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason

    # P1-2: O(N) linear scaling guard on repeated JSON openers / empty objects
    for gen in (
        lambda n: "{" * n,
        lambda n: "{} " * (n // 3),
        lambda n: "Error: " + "{} " * (n // 3),
    ):
        timings: dict[int, float] = {}
        for size in (1024, 2048, 4096, 8192):
            sample = gen(size)
            t0 = time.perf_counter()
            for _ in range(3):
                sanitize_error_reason(sample)
            timings[size] = (time.perf_counter() - t0) / 3.0
        assert timings[8192] < 0.25
        assert timings[8192] / max(timings[1024], 1e-6) < 20.0


def test_r18_unified_fail_closed_unicode_space_embedded_json_and_nav_outbox_dict(tmp_path):
    """R18 end-to-end regression: unified fail-closed secret assignments, Unicode horizontal
    whitespace normalization, secret KV boundary before embedded JSON, single-source-of-truth
    truncated JSON sensitive keys, X-Auth-Key/X-API-Key headers, nav_receipt_outbox structured
    error dict pass-through, and O(N) non-JSON bracket scanning."""
    import time

    data_dir = tmp_path / "data"
    op_store = OperationStateStore(data_dir / "mino_operation_state.sqlite3")

    cases: list[tuple[str, str, str | None]] = [
        # P1-1: unified fail-closed for secret KV assignments (retaining prefix & JSON siblings)
        ("acc-fc-foo", 'token=(foo= "a DUMMY")', None),
        ("acc-fc-br", "token=(Bearer DUMMY)", None),
        ("acc-fc-pre", "auth failed; token=Bearer DUMMY; retry later", "auth failed; [REDACTED]"),
        ("acc-fc-pwd", 'login failed: password="ABC"; retry later', "login failed: [REDACTED]"),
        (
            "acc-fc-jsib",
            json.dumps({"error": "login failed", "password": "ABC", "detail": "retry later"}),
            "login failed; retry later",
        ),
        ("acc-fc-diag", "Futu pending_asset is missing or negative", "Futu pending_asset is missing or negative"),
        ("acc-fc-fin-ok", "price=unavailable", "price=unavailable"),
        ("acc-fc-fin-num", "auth failed: price=123.45; retry later", "auth failed: [REDACTED]; retry later"),
        # P1-2: Unicode horizontal whitespace normalized before KV/JSON/Traceback handling
        ("acc-ws-ideog", "token=\u3000DUMMY", None),
        ("acc-ws-nbsp", "token=Bearer\u00a0DUMMY", None),
        ("acc-ws-pre", "auth failed; token=\u3000Bearer\u00a0DUMMY", "auth failed; [REDACTED]"),
        # P1-3: embedded JSON preceded by secret KV assignment never expands leaf message
        ("acc-ej-tok1", 'token={"message":"ABC DUMMY"}', None),
        ("acc-ej-tok2", 'token: {"message":"ABC DUMMY"}', None),
        ("acc-ej-tok3", 'auth failed; token={"message":"ABC DUMMY"}', "auth failed; [REDACTED]"),
        ("acc-ej-tok4", 'auth failed; "token": {"message":"ABC DUMMY"}', "auth failed; [REDACTED]"),
        (
            "acc-ej-safe",
            'Error: {"error":"timeout","AWS_ACCESS_KEY_ID":{"message":"DUMMY"}}',
            "Error: timeout",
        ),
        # P1-4: single-source-of-truth truncated JSON sensitive key detection
        ("acc-tj-hold", 'Error: {"holdings":["DUMMY', "Error: [REDACTED]"),
        ("acc-tj-price", 'Error: {"price":"123.45', "Error: [REDACTED]"),
        ("acc-tj-pos", 'Error: {"positions":[{"symbol":"DUMMY', "Error: [REDACTED]"),
        ("acc-tj-safe", 'Error: {"message":"timeout"', "Error: [REDACTED]"),
        ("acc-tj-valid", 'Error: {"message":"timeout"}', "Error: timeout"),
        # P1-5: X-Auth-Key / X-API-Key fail closed while preserving X-Cookie / non-secret
        ("acc-hd-xauth", "X-Auth-Key: DUMMY", None),
        ("acc-hd-xapi", "X-API-Key: DUMMY", None),
        ("acc-hd-pre", "upstream 401: X-API-Key: DUMMY", "upstream 401: [REDACTED]"),
        ("acc-hd-xck", "X-Cookie: keep_me", "X-Cookie: keep_me"),
        ("acc-hd-ns", "non-secret=keep_me", "non-secret=keep_me"),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r18-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )
        # P1-6: nav_receipt_outbox DAILY_NAV_JOB_FAILED with nested dict item["error"]
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(
                receipt_key, payload_json, status, attempt_count,
                next_attempt_at, created_at, updated_at
            ) VALUES (
                'nav:r18-dict-err', ?, 'sent', 1,
                '2026-12-26T08:15:00', '2026-12-26T08:15:00', '2026-12-26T08:15:05'
            )
            """,
            (
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "failed",
                    "date": "2026-12-26",
                    "items": [
                        {
                            "account": "acc-nav-dict",
                            "status": "failed",
                            "success": False,
                            "error": {"message": "timeout", "holdings": ["DUMMY"]},
                        }
                    ],
                }),
            ),
        )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("DUMMY", "ABC", "123.45", "X-Auth-Key", "X-API-Key"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason

    nav_incidents = [
        inc
        for inc in payload["incidents"]
        if inc["error_code"] == "DAILY_NAV_JOB_FAILED" and inc["account"] == "acc-nav-dict"
    ]
    assert len(nav_incidents) == 1
    assert nav_incidents[0]["error_reason"] == "timeout"

    # P2-1: O(N) linear scaling guard on non-JSON bracket spam ("[x" * k) across 1K..16K
    timings: dict[int, float] = {}
    for size in (1024, 2048, 4096, 8192, 16384):
        sample = "[x" * (size // 2)
        t0 = time.perf_counter()
        for _ in range(3):
            sanitize_error_reason(sample)
        timings[size] = (time.perf_counter() - t0) / 3.0
    assert timings[16384] < 0.25
    assert timings[16384] / max(timings[1024], 1e-6) < 40.0


def test_r19_embedded_json_word_boundary_quoted_underscore_env_keys_and_unbounded_json_key_scan(tmp_path):
    """R19 end-to-end regression: embedded JSON replacement preserves word boundaries,
    quoted & underscore-prefixed env secret keys fail closed, and linear unbounded JSON key
    scanner decodes escapes & fails closed on long/malformed keys in strict O(N)."""
    import time

    data_dir = tmp_path / "data"
    op_store = OperationStateStore(data_dir / "mino_operation_state.sqlite3")
    long_token_key = "X" * 75 + "_token"

    cases: list[tuple[str, str, str | None]] = [
        # P1-1: embedded JSON replacement preserves word boundaries without breaking punctuation
        ("acc-wb-tok", 'Error: {"message":"ok"}token=DUMMY', "Error: ok [REDACTED]"),
        ("acc-wb-auth", 'Error: {"message":"ok"}Authorization: DUMMY', "Error: ok [REDACTED]"),
        ("acc-wb-qenv", 'Error: {"message":"ok"}"AWS_ACCESS_KEY_ID"="DUMMY"', "Error: ok [REDACTED]"),
        ("acc-wb-semi", 'Error: {"message":"ok"}; retry later', "Error: ok; retry later"),
        ("acc-wb-left", 'Error{"message":"ok"}token=DUMMY', "Error ok [REDACTED]"),
        # P1-2: quoted & underscore-prefixed env secret keys fail closed while preserving controls
        ("acc-ek-q1", '"AWS_ACCESS_KEY_ID"="DUMMY"', None),
        ("acc-ek-qjson", '"AWS_ACCESS_KEY_ID": {"message":"DUMMY"}', None),
        ("acc-ek-u1", "_API_KEY=DUMMY", None),
        ("acc-ek-uq", '"_API_KEY"="DUMMY"', None),
        ("acc-ek-pre", 'upstream 401: _API_KEY=DUMMY', "upstream 401: [REDACTED]"),
        ("acc-ek-xck", "X-Cookie: keep_me", "X-Cookie: keep_me"),
        ("acc-ek-ns", "non-secret=keep_me", "non-secret=keep_me"),
        # P1-3: unbounded linear JSON key scan with Unicode escape decoding & malformed-key fail-closed
        ("acc-jk-uni", r'Error: {"hold\u0069ngs":["DUMMY', "Error: [REDACTED]"),
        ("acc-jk-long", f'Error: {{"message":"ok","{long_token_key}":"DUMMY', "Error: [REDACTED]"),
        ("acc-jk-bad-esc", r'Error: {"hold\uZZZZngs":["DUMMY', "Error: [REDACTED]"),
        ("acc-jk-unclosed-key", 'Error: {"message":"ok","hold', "Error: [REDACTED]"),
        ("acc-jk-safe", 'Error: {"message":"timeout"', "Error: [REDACTED]"),
        ("acc-jk-safe-val", 'Error: {"message":"timeout', "Error: [REDACTED]"),
        ("acc-jk-valid", 'Error: {"message":"timeout"}', "Error: timeout"),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r19-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )
        # Also verify via nav_receipt_outbox DAILY_NAV_JOB_FAILED path
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(
                receipt_key, payload_json, status, attempt_count,
                next_attempt_at, created_at, updated_at
            ) VALUES (
                'nav:r19-edge', ?, 'sent', 1,
                '2026-12-26T08:15:00', '2026-12-26T08:15:00', '2026-12-26T08:15:05'
            )
            """,
            (
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "failed",
                    "date": "2026-12-26",
                    "items": [
                        {
                            "account": "acc-nav-r19-1",
                            "status": "failed",
                            "success": False,
                            "error": 'Error: {"message":"ok"}token=DUMMY',
                        },
                        {
                            "account": "acc-nav-r19-2",
                            "status": "failed",
                            "success": False,
                            "error": r'Error: {"hold\u0069ngs":["DUMMY',
                        },
                    ],
                }),
            ),
        )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("DUMMY", "AWS_ACCESS_KEY_ID", "_API_KEY", long_token_key, r"hold\u0069ngs"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason

    nav_by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "DAILY_NAV_JOB_FAILED"
    }
    assert nav_by_acc["acc-nav-r19-1"]["error_reason"] == "Error: ok [REDACTED]"
    assert nav_by_acc["acc-nav-r19-2"]["error_reason"] == "Error: [REDACTED]"

    # P1-3: O(N) linear scaling guard on long keys, multi-quote strings, and underscore runs (1K..16K)
    for gen in (
        lambda n: 'Error: {"' + "X" * n + '_token":"DUMMY',
        lambda n: 'Error: {' + '"a":"b",' * (n // 8),
        lambda n: "_" * n + "=x",
    ):
        timings: dict[int, float] = {}
        for size in (1024, 2048, 4096, 8192, 16384):
            sample = gen(size)
            t0 = time.perf_counter()
            for _ in range(3):
                sanitize_error_reason(sample)
            timings[size] = (time.perf_counter() - t0) / 3.0
        assert timings[16384] < 0.25
        assert timings[16384] / max(timings[1024], 1e-6) < 40.0


def test_r20_truncated_nested_escaped_json_and_env_secret_json_keys(tmp_path):
    """R20 end-to-end regression: truncated outer JSON with nested escaped JSON in string values
    (closed, unicode-escaped, and unclosed) and single-source-of-truth uppercase env secret JSON
    keys (PGPASSWORD/MYSECRET/APPTOKEN) across futu_refresh_inbox and nav_receipt_outbox."""
    import time

    data_dir = tmp_path / "data"
    op_store = OperationStateStore(data_dir / "mino_operation_state.sqlite3")

    cases: list[tuple[str, str, str | None]] = [
        # P1-1: truncated outer JSON with nested escaped JSON in string value
        ("acc-nj-1", r'Error: {"message":"{\"holdings\":[\"DUMMY\"]}"', "Error: [REDACTED]"),
        ("acc-nj-uni", r'Error: {"message":"{\"hold\\u0069ngs\":[\"DUMMY\"]}"', "Error: [REDACTED]"),
        ("acc-nj-trunc", r'Error: {"message":"{\"holdings\":[\"DUMMY', "Error: [REDACTED]"),
        ("acc-nj-safe", 'Error: {"message":"timeout"', "Error: [REDACTED]"),
        ("acc-nj-safe-open", 'Error: {"message":"timeout', "Error: [REDACTED]"),
        ("acc-nj-valid", 'Error: {"message":"timeout"}', "Error: timeout"),
        # P1-2: uppercase env secret keys in JSON/dict/truncated JSON (single source of truth)
        ("acc-ev-emb", 'Error: {"PGPASSWORD":{"message":"DUMMY"}}', "Error: [REDACTED]"),
        ("acc-ev-sib", json.dumps({"error": "timeout", "PGPASSWORD": {"message": "DUMMY"}}), "timeout"),
        ("acc-ev-trunc", 'Error: {"PGPASSWORD":["DUMMY', "Error: [REDACTED]"),
        ("acc-ev-sec", json.dumps({"error": "timeout", "MYSECRET": {"detail": "DUMMY"}}), "timeout"),
        ("acc-ev-tok", json.dumps({"error": "timeout", "APPTOKEN": {"detail": "DUMMY"}}), "timeout"),
        ("acc-ev-err", json.dumps({"ERROR": "timeout"}), "timeout"),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r20-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )
        # Also verify via nav_receipt_outbox DAILY_NAV_JOB_FAILED path (strings & nested dict)
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(
                receipt_key, payload_json, status, attempt_count,
                next_attempt_at, created_at, updated_at
            ) VALUES (
                'nav:r20-edge', ?, 'sent', 1,
                '2026-12-26T08:15:00', '2026-12-26T08:15:00', '2026-12-26T08:15:05'
            )
            """,
            (
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "failed",
                    "date": "2026-12-26",
                    "items": [
                        {
                            "account": "acc-nav-r20-1",
                            "status": "failed",
                            "success": False,
                            "error": r'Error: {"message":"{\"holdings\":[\"DUMMY\"]}"',
                        },
                        {
                            "account": "acc-nav-r20-2",
                            "status": "failed",
                            "success": False,
                            "error": r'Error: {"message":"{\"hold\\u0069ngs\":[\"DUMMY\"]}"',
                        },
                        {
                            "account": "acc-nav-r20-3",
                            "status": "failed",
                            "success": False,
                            "error": r'Error: {"message":"{\"holdings\":[\"DUMMY',
                        },
                        {
                            "account": "acc-nav-r20-4",
                            "status": "failed",
                            "success": False,
                            "error": {"PGPASSWORD": {"message": "DUMMY"}},
                        },
                        {
                            "account": "acc-nav-r20-5",
                            "status": "failed",
                            "success": False,
                            "error": {"error": "timeout", "PGPASSWORD": {"message": "DUMMY"}},
                        },
                    ],
                }),
            ),
        )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("DUMMY", "PGPASSWORD", "MYSECRET", "APPTOKEN", r"hold\u0069ngs", '\\"holdings\\"'):
        assert forbidden not in serialized
    for inc in payload["incidents"]:
        assert "holdings" not in (inc.get("error_reason") or "")

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason

    nav_by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "DAILY_NAV_JOB_FAILED"
    }
    assert nav_by_acc["acc-nav-r20-1"]["error_reason"] == "Error: [REDACTED]"
    assert nav_by_acc["acc-nav-r20-2"]["error_reason"] == "Error: [REDACTED]"
    assert nav_by_acc["acc-nav-r20-3"]["error_reason"] == "Error: [REDACTED]"
    assert nav_by_acc["acc-nav-r20-4"]["error_reason"] is None
    assert nav_by_acc["acc-nav-r20-5"]["error_reason"] == "timeout"
    assert sanitize_error_reason({"PGPASSWORD": {"message": "DUMMY"}}) is None

    # P1-1: O(N) linear scaling guard on nested escaped JSON string values (1K..16K)
    for gen in (
        lambda n: 'Error: {"a":[' + r'"{\"m\":\"ok\"}",' * (n // 16),
        lambda n: 'Error: {"m":"{\\"x\\":\\"' + "A" * n + '\\"}"',
    ):
        timings: dict[int, float] = {}
        for size in (1024, 2048, 4096, 8192, 16384):
            sample = gen(size)
            t0 = time.perf_counter()
            for _ in range(3):
                sanitize_error_reason(sample)
            timings[size] = (time.perf_counter() - t0) / 3.0
        assert timings[16384] < 0.25
        assert timings[16384] / max(timings[1024], 1e-6) < 40.0


def test_r21_unconditional_truncated_json_fail_closed_surrogates_and_linear_perf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R21 end-to-end regression: unconditional fail-closed on truncated/malformed JSON
    containers (including escaped colons and nested broken quoted JSON), preservation of valid
    JSON & non-JSON templates/log prefixes, lone UTF-16 surrogate HTTP 200 handling on /incidents,
    and O(N) linear bounds."""
    import time

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)
    op_store = OperationStateStore(data_dir / "mino_operation_state.sqlite3")

    cases: list[tuple[str, str, str | None]] = [
        # P1-1: escaped colon inside nested JSON (both truncated & valid outer JSON)
        ("acc-r21-p1-t", r'Error: {"message":"{\"PGPASSWORD\"\u003a\"DUMMY\"}"', "Error: [REDACTED]"),
        ("acc-r21-p1-v", r'Error: {"message":"{\"PGPASSWORD\"\u003a\"DUMMY\"}"}', "Error: [REDACTED]"),
        # P1-2: double-quoted unescaped nested JSON (both truncated & valid outer JSON)
        ("acc-r21-p2-t", r'Error: {"message":"\"{\"holdings\":[\"DUMMY\"]}\""', "Error: [REDACTED]"),
        ("acc-r21-p2-v", r'Error: {"message":"\"{\"holdings\":[\"DUMMY\"]}\""}', "Error: [REDACTED]"),
        # Valid JSON diagnostic extraction & non-JSON templates/log prefixes preserved
        ("acc-r21-ok", 'Error: {"message":"timeout"}', "Error: timeout"),
        (
            "acc-r21-ok2",
            'Error: {"error":"timeout","PGPASSWORD":{"message":"DUMMY"}}',
            "Error: timeout",
        ),
        ("acc-r21-tpl", "Error: {symbol} not found", "Error: {symbol} not found"),
        ("acc-r21-warn", "Error: [warn] upstream failed", "Error: [warn] upstream failed"),
        ("acc-r21-num", "Error: [123] upstream failed", "Error: [123] upstream failed"),
        ("acc-r21-diag", "Futu pending_asset is missing or negative", "Futu pending_asset is missing or negative"),
        ("acc-r21-fin", "price=unavailable", "price=unavailable"),
        # P2-1: lone UTF-16 surrogate -> None; valid paired emoji surrogate -> preserved
        ("acc-r21-lone", r'{"message":"\ud83d"}', None),
        ("acc-r21-lone-mix", r'{"message":"oops \ud83d failed"}', "oops failed"),
        ("acc-r21-emoji", r'{"message":"\ud83d\ude00"}', "\U0001f600"),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r21-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(
                receipt_key, payload_json, status, attempt_count,
                next_attempt_at, created_at, updated_at
            ) VALUES (
                'nav:r21-edge', ?, 'sent', 1,
                '2026-12-26T08:15:00', '2026-12-26T08:15:00', '2026-12-26T08:15:05'
            )
            """,
            (
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "failed",
                    "date": "2026-12-26",
                    "items": [
                        {
                            "account": "acc-nav-r21-1",
                            "status": "failed",
                            "success": False,
                            "error": r'Error: {"message":"{\"PGPASSWORD\"\u003a\"DUMMY\"}"',
                        },
                        {
                            "account": "acc-nav-r21-2",
                            "status": "failed",
                            "success": False,
                            "error": r'Error: {"message":"{\"PGPASSWORD\"\u003a\"DUMMY\"}"}',
                        },
                        {
                            "account": "acc-nav-r21-3",
                            "status": "failed",
                            "success": False,
                            "error": r'Error: {"message":"\"{\"holdings\":[\"DUMMY\"]}\""',
                        },
                        {
                            "account": "acc-nav-r21-4",
                            "status": "failed",
                            "success": False,
                            "error": r'Error: {"message":"\"{\"holdings\":[\"DUMMY\"]}\""}',
                        },
                    ],
                }),
            ),
        )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    # Must be strictly valid UTF-8 (zero lone surrogates) and zero leaked secrets
    serialized.encode("utf-8")
    for forbidden in ("DUMMY", "PGPASSWORD", r"\u003a"):
        assert forbidden not in serialized
    for inc in payload["incidents"]:
        assert "holdings" not in (inc.get("error_reason") or "")

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason

    nav_by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "DAILY_NAV_JOB_FAILED"
    }
    for acc in ("acc-nav-r21-1", "acc-nav-r21-2", "acc-nav-r21-3", "acc-nav-r21-4"):
        assert nav_by_acc[acc]["error_reason"] == "Error: [REDACTED]"

    # P2-1 HTTP route check: FastAPI GET /incidents returns 200 (never 500 UnicodeEncodeError)
    app = create_app(service=PortfolioService())
    client = TestClient(app, client=("127.0.0.1", 50000))
    resp = client.get("/incidents")
    assert resp.status_code == 200
    http_payload = resp.json()
    http_by_acc = {
        inc["account"]: inc
        for inc in http_payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    assert http_by_acc["acc-r21-lone"]["error_reason"] is None
    assert http_by_acc["acc-r21-lone-mix"]["error_reason"] == "oops failed"
    assert http_by_acc["acc-r21-emoji"]["error_reason"] == "\U0001f600"

    # O(N) linear scaling guard across 1K..16K
    for gen in (
        lambda n: '{"' * (n // 2),
        lambda n: "{} " * (n // 3),
        lambda n: "[x" * (n // 2),
        lambda n: "{" * n,
    ):
        timings: dict[int, float] = {}
        for size in (1024, 2048, 4096, 8192, 16384):
            sample = gen(size)
            t0 = time.perf_counter()
            for _ in range(3):
                sanitize_error_reason(sample)
            timings[size] = (time.perf_counter() - t0) / 3.0
        assert timings[16384] < 0.25
        assert timings[16384] / max(timings[1024], 1e-6) < 40.0


def test_r22_complement_openers_strict_control_chars_json_constants_and_surrogate_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R22 end-to-end regression: complement JSON opener matching, strict raw control-char
    rejection before normalization, strict NaN/Infinity/-Infinity rejection, lone UTF-16
    surrogate JSON key subtree skip, dual-path + FastAPI /incidents 200 check, and O(N) bounds."""
    import time

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)
    op_store = OperationStateStore(data_dir / "mino_operation_state.sqlite3")

    cases: list[tuple[str, str, str | None]] = [
        # P1-1: complement container opener matching (fail-closed containers, preserved templates/tags)
        ("acc-r22-arr1", '[1,"DUMMY"', None),
        ("acc-r22-arr2", 'Error: [true,"DUMMY"', "Error: [REDACTED]"),
        ("acc-r22-arr3", 'Error: [0,"DUMMY"]', "Error: [REDACTED]"),
        ("acc-r22-obj1", 'Error: {, "holdings":"DUMMY"}', "Error: [REDACTED]"),
        ("acc-r22-tpl", "missing {symbol}", "missing {symbol}"),
        ("acc-r22-tag1", "[warn] upstream timeout", "[warn] upstream timeout"),
        ("acc-r22-tag2", "[123] sync failed", "[123] sync failed"),
        ("acc-r22-tag3", "[2026-12-26] ok", "[2026-12-26] ok"),
        # P1-2: raw \n / \t inside JSON strings fail closed (never scrubbed into valid JSON)
        ("acc-r22-nl", 'Error: {"message":"DUMMY\nx"}', "Error: [REDACTED]"),
        ("acc-r22-tab", '{"message":"DUMMY\tx"}', None),
        ("acc-r22-uvws", 'token=\u3000{"message":"DUMMY"}', None),
        # P1-3: strict rejection of NaN / Infinity / -Infinity
        ("acc-r22-nan", 'Error: {"message":"DUMMY","x":NaN}', "Error: [REDACTED]"),
        ("acc-r22-inf", '{"message":"DUMMY","x":Infinity}', None),
        ("acc-r22-ninf", 'Error: {"message":"DUMMY","x":-Infinity}', "Error: [REDACTED]"),
        # P2-1: JSON keys containing lone UTF-16 surrogates skip entire subtree
        ("acc-r22-skey1", r'{"hold\ud83dings":{"message":"DUMMY"}}', None),
        ("acc-r22-skey2", r'{"error":"timeout","hold\ud83dings":{"message":"DUMMY"}}', "timeout"),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r22-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(
                receipt_key, payload_json, status, attempt_count,
                next_attempt_at, created_at, updated_at
            ) VALUES (
                'nav:r22-edge', ?, 'sent', 1,
                '2026-12-26T08:15:00', '2026-12-26T08:15:00', '2026-12-26T08:15:05'
            )
            """,
            (
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "failed",
                    "date": "2026-12-26",
                    "items": [
                        {
                            "account": "acc-nav-r22-1",
                            "status": "failed",
                            "success": False,
                            "error": 'Error: [true,"DUMMY"',
                        },
                        {
                            "account": "acc-nav-r22-2",
                            "status": "failed",
                            "success": False,
                            "error": 'Error: {"message":"DUMMY\nx"}',
                        },
                        {
                            "account": "acc-nav-r22-3",
                            "status": "failed",
                            "success": False,
                            "error": 'Error: {"message":"DUMMY","x":NaN}',
                        },
                        {
                            "account": "acc-nav-r22-4",
                            "status": "failed",
                            "success": False,
                            "error": r'{"error":"timeout","hold\ud83dings":{"message":"DUMMY"}}',
                        },
                    ],
                }),
            ),
        )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    serialized.encode("utf-8")
    for forbidden in ("DUMMY", "NaN", "Infinity"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in cases:
        assert by_acc[acc]["error_reason"] == expected_reason

    nav_by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "DAILY_NAV_JOB_FAILED"
    }
    assert nav_by_acc["acc-nav-r22-1"]["error_reason"] == "Error: [REDACTED]"
    assert nav_by_acc["acc-nav-r22-2"]["error_reason"] == "Error: [REDACTED]"
    assert nav_by_acc["acc-nav-r22-3"]["error_reason"] == "Error: [REDACTED]"
    assert nav_by_acc["acc-nav-r22-4"]["error_reason"] == "timeout"

    # FastAPI GET /incidents returns 200 with strictly UTF-8 JSON and zero DUMMY
    app = create_app(service=PortfolioService())
    client = TestClient(app, client=("127.0.0.1", 50000))
    resp = client.get("/incidents")
    assert resp.status_code == 200
    assert "DUMMY" not in resp.text

    # O(N) linear scaling guard on [warn] tags, [x spam, and { spam across 1K..16K
    for gen in (
        lambda n: "[warn] " * (n // 7),
        lambda n: "[x" * (n // 2),
        lambda n: "{" * n,
    ):
        timings: dict[int, float] = {}
        for size in (1024, 2048, 4096, 8192, 16384):
            sample = gen(size)
            t0 = time.perf_counter()
            for _ in range(3):
                sanitize_error_reason(sample)
            timings[size] = (time.perf_counter() - t0) / 3.0
        assert timings[16384] < 0.25
        assert timings[16384] / max(timings[1024], 1e-6) < 40.0


def test_r23_ansi_after_strict_json_traceback_prefix_newlines_and_non_finite_parsed_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R23 end-to-end regression: ANSI stripping after strict JSON decoding, Traceback prefix
    newline preservation, and non-finite float (NaN/Infinity/-Infinity) rejection in parsed
    result_json / payload_json while preserving incident fault detection signals."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)
    op_store = OperationStateStore(data_dir / "mino_operation_state.sqlite3")

    tb = "Traceback (most recent call last):"
    text_cases: list[tuple[str, str, str | None]] = [
        # P1-1: raw ESC/ANSI inside JSON fails strict decoding; outer ANSI around valid JSON/text still stripped
        ("acc-r23-ansi1", '{"message":"DUMMY\x1b[0m"}', None),
        ("acc-r23-ansi2", '\x1b[31mError: {"message":"DUMMY\x1b[0m"}', "Error: [REDACTED]"),
        ("acc-r23-ansi2b", 'Error: \x1b["DUMMY"', "Error: [REDACTED]"),
        ("acc-r23-ansi3", '\x1b[31mError: {"message":"ok"}\x1b[0m', "Error: ok"),
        (
            "acc-r23-ansi4",
            "\x1b[31mFutu pending_asset is missing or negative\x1b[0m",
            "Futu pending_asset is missing or negative",
        ),
        # P1-2: Traceback prefix keeps raw \n intact so strict JSON rejects embedded raw newline
        ("acc-r23-tb1", 'Error: {"message":"DUMMY\nx"}\n' + tb, "Error: [REDACTED]"),
        ("acc-r23-tb2", 'Error: {"message":"DUMMY\nx"}\n' + tb + "\nValueError: bad", "Error: [REDACTED]"),
        ("acc-r23-tb3", "Error: Cookie: sid=ABC;\n" + tb + "\nValueError: DUMMY", "Error: [REDACTED]"),
    ]
    with op_store._connect() as conn:
        for idx, (acc, err_text, _) in enumerate(text_cases):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r23-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )

        # P1-3 (Futu): last_error=NULL + result_json containing NaN / Infinity / -Infinity (pending & completed)
        futu_nf_rows = [
            ("acc-r23-fnf1", "completed", 1, '{"success":false,"status":"failed","error":{"message":"DUMMY","x":NaN}}'),
            ("acc-r23-fnf2", "completed", 1, '{"success":false,"status":"failed","error":"DUMMY","x":Infinity}'),
            ("acc-r23-fnf3", "pending", 2, '{"success":false,"status":"failed","error":{"message":"DUMMY"},"x":-Infinity}'),
        ]
        for idx, (acc, st, attempts, rjson) in enumerate(futu_nf_rows):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, result_json, created_at, updated_at, source
                ) VALUES (?, ?, ?, ?, '2026-12-26T10:15:00', NULL, ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r23-nf-{idx}", st, attempts, rjson, f"2026-12-26T10:{30 + idx:02d}:00"),
            )

        # P1-3 (NAV): top-level & item-level payload_json containing NaN / Infinity / -Infinity
        nav_rows = [
            (
                "nav:r23-top-nan",
                '{"dry_run":false,"success":false,"status":"failed","date":"2026-12-24",'
                '"error":{"message":"DUMMY","x":NaN},"items":[]}',
            ),
            (
                "nav:r23-item-inf",
                '{"dry_run":false,"success":false,"status":"failed","date":"2026-12-25",'
                '"items":[{"account":"acc-nav-r23-1","status":"failed","success":false,'
                '"error":{"message":"DUMMY","x":Infinity}}]}',
            ),
            (
                "nav:r23-item-sib-ninf",
                '{"dry_run":false,"success":false,"status":"failed","date":"2026-12-26","x":-Infinity,'
                '"items":[{"account":"acc-nav-r23-2","status":"failed","success":false,"error":"DUMMY"}]}',
            ),
            (
                "nav:r23-ansi-tb",
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "failed",
                    "date": "2026-12-26",
                    "items": [
                        {
                            "account": "acc-nav-r23-3",
                            "status": "failed",
                            "success": False,
                            "error": '\x1b[31mError: {"message":"DUMMY\x1b[0m"}',
                        },
                        {
                            "account": "acc-nav-r23-4",
                            "status": "failed",
                            "success": False,
                            "error": 'Error: {"message":"DUMMY\nx"}\n' + tb + "\nValueError: bad",
                        },
                    ],
                }),
            ),
        ]
        for idx, (rkey, pjson) in enumerate(nav_rows):
            conn.execute(
                """
                INSERT INTO nav_receipt_outbox(
                    receipt_key, payload_json, status, attempt_count,
                    next_attempt_at, created_at, updated_at
                ) VALUES (?, ?, 'sent', 1, '2026-12-26T08:15:00', ?, ?)
                """,
                (rkey, pjson, f"2026-12-26T08:{15 + idx:02d}:00", f"2026-12-26T08:{15 + idx:02d}:05"),
            )

    payload = IncidentService(data_dir=data_dir).list_incidents()
    serialized = json.dumps(payload, ensure_ascii=False)
    serialized.encode("utf-8")
    for forbidden in ("DUMMY", "NaN", "Infinity", "\x1b"):
        assert forbidden not in serialized

    by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in text_cases:
        assert by_acc[acc]["error_reason"] == expected_reason
    # Futu non-finite rows STILL emit FUTU_REFRESH_FAILING, with error_reason suppressed to None
    for acc in ("acc-r23-fnf1", "acc-r23-fnf2", "acc-r23-fnf3"):
        assert acc in by_acc
        assert by_acc[acc]["error_reason"] is None

    nav_incidents = [inc for inc in payload["incidents"] if inc["error_code"] == "DAILY_NAV_JOB_FAILED"]
    nav_by_acc = {inc["account"]: inc for inc in nav_incidents}
    # Top-level NAV crash (account=None) STILL emits DAILY_NAV_JOB_FAILED with error_reason=None
    assert None in nav_by_acc
    assert nav_by_acc[None]["error_reason"] is None
    assert nav_by_acc["acc-nav-r23-1"]["error_reason"] is None
    assert nav_by_acc["acc-nav-r23-2"]["error_reason"] is None
    assert nav_by_acc["acc-nav-r23-3"]["error_reason"] == "Error: [REDACTED]"
    assert nav_by_acc["acc-nav-r23-4"]["error_reason"] == "Error: [REDACTED]"

    # Direct domain check for parsed dicts containing NaN / Infinity / -Infinity
    assert sanitize_error_reason({"message": "DUMMY", "x": float("nan")}) is None
    assert sanitize_error_reason({"message": "DUMMY", "x": float("inf")}) is None
    assert sanitize_error_reason({"message": "DUMMY", "x": float("-inf")}) is None

    # FastAPI GET /incidents returns 200 with strictly UTF-8 JSON and zero DUMMY
    app = create_app(service=PortfolioService())
    client = TestClient(app, client=("127.0.0.1", 50000))
    resp = client.get("/incidents")
    assert resp.status_code == 200
    assert "DUMMY" not in resp.text


def test_r24_feishu_token_suffixes_tight_ansi_lossless_traceback_nav_recovery_and_quality_linear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """R24 end-to-end regression: Feishu token fields & underscore credential suffixes, tight ANSI
    CSI regex (never eating array literals), lossless Traceback slicing (no splitlines / ANSI-line
    drop / cross-frame JSON stitching), explicit NAV recovery evidence, and O(N) quality checks."""
    import time

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)
    op_store = OperationStateStore(data_dir / "mino_operation_state.sqlite3")

    tb = "Traceback (most recent call last):"
    vectors: list[tuple[str, str, str | None]] = [
        # P1-1: Feishu tokens & underscore credential suffixes in plain text & JSON leaves
        ("acc-r24-ft1", "Error: tenant_access_token=DUMMY", "Error: [REDACTED]"),
        ("acc-r24-ft2", '{"message":"tenant_access_token=DUMMY"}', None),
        ("acc-r24-ft3", "Error: app_access_token=DUMMY", "Error: [REDACTED]"),
        ("acc-r24-ft4", "Error: user_access_token=DUMMY", "Error: [REDACTED]"),
        ("acc-r24-ft5", "Error: custom_api_key=DUMMY", "Error: [REDACTED]"),
        ("acc-r24-ft6", 'tenant_access_token={"message":"DUMMY"}', None),
        ("acc-r24-ok1", "X-Cookie: keep_me", "X-Cookie: keep_me"),
        ("acc-r24-ok2", "non-secret=keep_me", "non-secret=keep_me"),
        ("acc-r24-ok3", "token_count=3", "token_count=3"),
        # P1-2: tight ANSI CSI regex never eats array literals starting with t/f/n/N
        ("acc-r24-ar1", 'Error: \x1b[true,"DUMMY"]', "Error: [REDACTED]"),
        ("acc-r24-ar2", 'Error: \x1b[false,"DUMMY"', "Error: [REDACTED]"),
        ("acc-r24-ar3", 'Error: \x1b[null,"DUMMY"', "Error: [REDACTED]"),
        ("acc-r24-ar4", 'Error: \x1b[NaN,"DUMMY"', "Error: [REDACTED]"),
        ("acc-r24-clr1", '\x1b[31mError: {"message":"ok"}\x1b[0m', "Error: ok"),
        (
            "acc-r24-clr2",
            "\x1b[31mFutu pending_asset is missing or negative\x1b[0m",
            "Futu pending_asset is missing or negative",
        ),
        # P1-3: lossless Traceback slicing (no ANSI-only line drop, no \x0b split, no cross-frame JSON stitch)
        ("acc-r24-tb1", 'Error: {\n\x1b[0m\n"message":"DUMMY"}\n' + tb, "Error: [REDACTED]"),
        ("acc-r24-tb2", 'Error: {\x0b"message":"DUMMY"}\n' + tb, "Error: [REDACTED]"),
        (
            "acc-r24-tb3",
            'Error: {\n' + tb + '\n  File "a.py", line 1\n"message":"DUMMY"}',
            "Error: [REDACTED]",
        ),
        (
            "acc-r24-tb4",
            '{\n' + tb + '\n  File "a.py", line 1\n"message":"DUMMY"}',
            None,
        ),
        (
            "acc-r24-tb5",
            "Error: Cookie: sid=ABC;\n" + tb + '\n  File "a.py", line 1\nValueError: DUMMY',
            "Error: [REDACTED]",
        ),
    ]

    with op_store._connect() as conn:
        # Path 1: Futu pending last_error
        for idx, (acc, err_text, _) in enumerate(vectors):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r24-p-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )

        # Path 2: Futu completed failed result_json.error
        completed_checks = [
            ("acc-r24-c-ft", "Error: tenant_access_token=DUMMY", "Error: [REDACTED]"),
            ("acc-r24-c-ar", 'Error: \x1b[true,"DUMMY"]', "Error: [REDACTED]"),
            ("acc-r24-c-tb", 'Error: {\n\x1b[0m\n"message":"DUMMY"}\n' + tb, "Error: [REDACTED]"),
            ("acc-r24-c-vt", 'Error: {\x0b"message":"DUMMY"}\n' + tb, "Error: [REDACTED]"),
        ]
        for idx, (acc, err_text, _) in enumerate(completed_checks):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, result_json, created_at, updated_at, source
                ) VALUES (?, ?, 'completed', 1, '2026-12-26T10:15:00', NULL, ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (
                    acc,
                    f"req-r24-c-{idx}",
                    json.dumps({"success": False, "status": "failed", "error": err_text}),
                    f"2026-12-26T10:{40 + idx:02d}:00",
                ),
            )

        # Path 3 & 4: NAV top-level & item-level error + P2-1 incomplete receipt must NOT clear failure
        nav_rows = [
            # Top-level crash with P1-1 / P1-2 / P1-3 payload
            (
                "nav:r24-top-err",
                "2026-12-26T08:01:00",
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "failed",
                    "date": "2026-12-24",
                    "error": 'Error: \x1b[false,"DUMMY"',
                    "items": [],
                }),
            ),
            # Item-level errors for P1-1, P1-2, P1-3
            (
                "nav:r24-items-err",
                "2026-12-26T08:02:00",
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "failed",
                    "date": "2026-12-25",
                    "items": [
                        {
                            "account": "acc-nav-r24-ft",
                            "status": "failed",
                            "success": False,
                            "error": "Error: tenant_access_token=DUMMY",
                        },
                        {
                            "account": "acc-nav-r24-tb",
                            "status": "failed",
                            "success": False,
                            "error": 'Error: {\n' + tb + '\n  File "a.py", line 1\n"message":"DUMMY"}',
                        },
                    ],
                }),
            ),
            # P2-1: alice fails, then incomplete receipt {"items":[{"account":"alice"}]} arrives -> stays active!
            (
                "nav:r24-alice-1-fail",
                "2026-12-26T08:10:00",
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "failed",
                    "date": "2026-12-26",
                    "items": [{"account": "alice", "status": "failed", "error": "quote timeout"}],
                }),
            ),
            (
                "nav:r24-alice-2-incomplete",
                "2026-12-26T08:20:00",
                json.dumps({
                    "dry_run": False,
                    "date": "2026-12-26",
                    "items": [{"account": "alice"}],
                }),
            ),
            # P2-1 control: bob fails, then explicit success receipt arrives -> transitions to resolved!
            (
                "nav:r24-bob-1-fail",
                "2026-12-26T08:10:00",
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "failed",
                    "date": "2026-12-26",
                    "items": [{"account": "bob", "status": "failed", "error": "quote timeout"}],
                }),
            ),
            (
                "nav:r24-bob-2-ok",
                "2026-12-26T08:25:00",
                json.dumps({
                    "dry_run": False,
                    "success": True,
                    "status": "completed",
                    "date": "2026-12-26",
                    "items": [{"account": "bob", "status": "written", "success": True}],
                }),
            ),
        ]
        for rkey, ts_str, pjson in nav_rows:
            conn.execute(
                """
                INSERT INTO nav_receipt_outbox(
                    receipt_key, payload_json, status, attempt_count,
                    next_attempt_at, created_at, updated_at
                ) VALUES (?, ?, 'sent', 1, ?, ?, ?)
                """,
                (rkey, pjson, ts_str, ts_str, ts_str),
            )

    payload = IncidentService(data_dir=data_dir).list_incidents(include_resolved=True)
    serialized = json.dumps(payload, ensure_ascii=False)
    serialized.encode("utf-8")
    for forbidden in ("DUMMY", "tenant_access_token", "app_access_token", "user_access_token", "\x1b"):
        assert forbidden not in serialized

    futu_by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    for acc, _, expected_reason in vectors + completed_checks:
        assert futu_by_acc[acc]["error_reason"] == expected_reason

    nav_by_acc = {
        inc["account"]: inc
        for inc in payload["incidents"]
        if inc["error_code"] == "DAILY_NAV_JOB_FAILED"
    }
    assert nav_by_acc[None]["error_reason"] == "Error: [REDACTED]"
    assert nav_by_acc["acc-nav-r24-ft"]["error_reason"] == "Error: [REDACTED]"
    assert nav_by_acc["acc-nav-r24-tb"]["error_reason"] == "Error: [REDACTED]"
    # P2-1 assertions: alice remains active (not falsely resolved); bob is resolved
    assert nav_by_acc["alice"]["state"] == "active"
    assert nav_by_acc["alice"]["error_reason"] == "quote timeout"
    assert nav_by_acc["bob"]["state"] == "resolved"

    # FastAPI GET /incidents returns 200 UTF-8 and zero DUMMY
    app = create_app(service=PortfolioService())
    client = TestClient(app, client=("127.0.0.1", 50000))
    resp = client.get("/incidents?include_resolved=true")
    assert resp.status_code == 200
    assert "DUMMY" not in resp.text

    # P2-2: quality runtime checks N=50/200/400 scale linearly (no O(N^2) rescan of payload)
    q_dir = tmp_path / "q_scale"
    (q_dir / "quality").mkdir(parents=True)
    timings: dict[int, float] = {}
    for count in (50, 200, 400):
        artifact = {
            "schema_version": "1.0",
            "observed_at_utc": "2026-12-26T08:00:00Z",
            "runtime": {
                "checks": [
                    {
                        "check_id": f"RT-{i}",
                        "status": "fail",
                        "reason_code": f"RT_FAIL_{i}",
                        "scope": {"account": f"acc-{i}"},
                        "message": f"runtime check {i} failed",
                    }
                    for i in range(count)
                ]
            },
            "datasets": [],
        }
        (q_dir / "quality" / "status.v1.json").write_text(json.dumps(artifact), encoding="utf-8")
        svc = IncidentService(data_dir=q_dir)
        t0 = time.perf_counter()
        for _ in range(3):
            svc.list_incidents(limit=count + 10)
        timings[count] = (time.perf_counter() - t0) / 3.0
    assert timings[400] < 0.5
    assert timings[400] / max(timings[50], 1e-6) < 25.0


def test_r25_tb_prefix_truncated_flag_storage_override_readback_comp_lifecycle_installer_and_scan_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """R25 end-to-end regression:
    - P1-1: explicit truncated_to_eof flag prevents appending exc_raw after secret/broken-JSON prefix;
    - P1-2: MINO_SQLITE_DB_PATH local override routes nav-duplicates readback directly to instance A
      (zero HTTP calls to default service B, strictly read-only);
    - P2-1: sibling unfinished compensation task blocks premature resolved emission until all finish;
    - P2-2: install_linux resolves relative MINO_DATA_DIR in existing mino.env against app_dir, not cwd;
    - P2-3: CASH_FLOW_SCAN_FAILED readback includes read-only scan_runs summary with redacted error.
    """
    import shlex
    from scripts.install_linux import InstallPaths, _verify_existing_env_data_dir_matches
    from src.storage.sqlite import init_sqlite_storage

    tb = "Traceback (most recent call last):"
    v_secret_json = 'Error: tenant_access_token={\n' + tb + '\n  File "a.py", line 1\n"message":"DUMMY"}'
    v_ansi_cookie = '\x1b[31mError: Cookie: sid=ABC;\x1b[0m\n' + tb + "\nValueError: DUMMY"
    v_safe_prefix = 'Error: {"message":"ok"}\n' + tb + '\n  File "a.py", line 1\nValueError: bad'

    # --- P1-1: 4 paths + FastAPI GET /incidents HTTP 200 UTF-8 ---
    data_dir = tmp_path / "r25_p11"
    data_dir.mkdir()
    cfg = _write_clean_config(tmp_path, data_dir)
    _set_isolated_env(monkeypatch, cfg, data_dir)
    op_store = OperationStateStore(data_dir / "mino_operation_state.sqlite3")

    with op_store._connect() as conn:
        for idx, (acc, err_text) in enumerate([
            ("acc-p11-p1", v_secret_json),
            ("acc-p11-p2", v_ansi_cookie),
            ("acc-p11-p3", v_safe_prefix),
        ]):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', 2, '2026-12-26T10:15:00', ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (acc, f"req-r25-p-{idx}", err_text, f"2026-12-26T10:{idx:02d}:00"),
            )
        for idx, (acc, err_text) in enumerate([
            ("acc-p11-c1", v_secret_json),
            ("acc-p11-c2", v_ansi_cookie),
        ]):
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, attempt_count, next_attempt_at,
                    last_error, result_json, created_at, updated_at, source
                ) VALUES (?, ?, 'completed', 1, '2026-12-26T10:15:00', NULL, ?, '2026-12-26T09:00:00', ?, 'om_durable')
                """,
                (
                    acc,
                    f"req-r25-c-{idx}",
                    json.dumps({"success": False, "status": "failed", "error": err_text}),
                    f"2026-12-26T10:{20 + idx:02d}:00",
                ),
            )
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(
                receipt_key, payload_json, status, attempt_count,
                next_attempt_at, created_at, updated_at
            ) VALUES ('nav:r25-top', ?, 'sent', 1, '2026-12-26T08:00:00', '2026-12-26T08:00:00', '2026-12-26T08:00:05')
            """,
            (
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "failed",
                    "date": "2026-12-24",
                    "error": v_secret_json,
                    "items": [],
                }),
            ),
        )
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox(
                receipt_key, payload_json, status, attempt_count,
                next_attempt_at, created_at, updated_at
            ) VALUES ('nav:r25-items', ?, 'sent', 1, '2026-12-26T08:01:00', '2026-12-26T08:01:00', '2026-12-26T08:01:05')
            """,
            (
                json.dumps({
                    "dry_run": False,
                    "success": False,
                    "status": "failed",
                    "date": "2026-12-25",
                    "items": [
                        {"account": "acc-nav-r25-1", "status": "failed", "success": False, "error": v_secret_json},
                        {"account": "acc-nav-r25-2", "status": "failed", "success": False, "error": v_ansi_cookie},
                    ],
                }),
            ),
        )

    p11_payload = IncidentService(data_dir=data_dir).list_incidents()
    p11_serialized = json.dumps(p11_payload, ensure_ascii=False)
    p11_serialized.encode("utf-8")
    for forbidden in ("DUMMY", "ABC", "tenant_access_token", "Cookie:", "\x1b"):
        assert forbidden not in p11_serialized

    futu_by_acc = {
        inc["account"]: inc
        for inc in p11_payload["incidents"]
        if inc["error_code"] == "FUTU_REFRESH_FAILING"
    }
    assert futu_by_acc["acc-p11-p1"]["error_reason"] == "Error: [REDACTED]"
    assert futu_by_acc["acc-p11-p2"]["error_reason"] == "Error: [REDACTED]"
    assert futu_by_acc["acc-p11-p3"]["error_reason"] == "Error: ok ValueError: bad"
    assert futu_by_acc["acc-p11-c1"]["error_reason"] == "Error: [REDACTED]"
    assert futu_by_acc["acc-p11-c2"]["error_reason"] == "Error: [REDACTED]"

    nav_by_acc = {
        inc["account"]: inc
        for inc in p11_payload["incidents"]
        if inc["error_code"] == "DAILY_NAV_JOB_FAILED"
    }
    assert nav_by_acc[None]["error_reason"] == "Error: [REDACTED]"
    assert nav_by_acc["acc-nav-r25-1"]["error_reason"] == "Error: [REDACTED]"
    assert nav_by_acc["acc-nav-r25-2"]["error_reason"] == "Error: [REDACTED]"

    app = create_app(service=PortfolioService())
    client = TestClient(app, client=("127.0.0.1", 50000))
    resp = client.get("/incidents")
    assert resp.status_code == 200
    assert "DUMMY" not in resp.text

    # --- P1-2: MINO_SQLITE_DB_PATH=Instance A + mock HTTP service B -> readback hits A with 0 HTTP calls ---
    inst_a_dir = tmp_path / "inst_a"
    inst_a_dir.mkdir()
    inst_a_db = tmp_path / "custom_a" / "portfolio.sqlite3"
    inst_a_db.parent.mkdir()
    init_sqlite_storage(cutover_date="2026-01-01", db_path=inst_a_db, data_dir=inst_a_dir, confirm=True)
    with sqlite3.connect(inst_a_db) as conn:
        conn.execute(
            """
            INSERT INTO accounts(account_id, display_name, created_at_utc, updated_at_utc)
            VALUES ('alice', 'Alice', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO nav_history(
                record_id, account, date, total_value, shares, nav, created_at_utc, updated_at_utc
            ) VALUES (
                'nav-alice-1', 'alice', '2026-12-25', '100.00', '100.000000', '1.000000',
                '2026-12-25T16:00:00Z', '2026-12-25T16:00:00Z'
            )
            """
        )
    (inst_a_dir / "quality").mkdir(parents=True)
    (inst_a_dir / "quality" / "status.v1.json").write_text(
        json.dumps({
            "schema_version": "1.0",
            "observed_at_utc": "2026-12-26T08:00:00Z",
            "runtime": {"checks": []},
            "datasets": [
                {
                    "dataset_id": "pm.nav_history",
                    "status": "unavailable",
                    "scope": {"account": "alice"},
                    "reason_codes": ["NAV_HISTORY_DUPLICATE"],
                    "checks": [{"message": "duplicate nav detected"}],
                }
            ],
        }),
        encoding="utf-8",
    )
    cfg_a = tmp_path / "cfg_a.yaml"
    cfg_a.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {inst_a_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, cfg_a, inst_a_dir)
    monkeypatch.setenv("MINO_SQLITE_DB_PATH", str(inst_a_db))
    app_config.reload_config()

    http_b_calls: list[str] = []

    class _FakeHttpServiceB:
        def __init__(self, *args, **kwargs):
            pass

        def list_incidents(self, **kwargs):
            http_b_calls.append("list_incidents")
            return {"incidents": [], "count": 0}

        def audit_nav_history_duplicates(self, account=None):
            http_b_calls.append("audit_nav_history_duplicates")
            return {"success": True, "account": account, "record_count": 0, "duplicates": []}

    monkeypatch.setattr("src.service.client.PortfolioServiceClient", _FakeHttpServiceB)
    monkeypatch.setattr("src.cli.commands.incidents.PortfolioServiceClient", _FakeHttpServiceB)

    capsys.readouterr()
    assert cli_main(["incidents", "list", "--json"]) == 0
    inc_out = json.loads(capsys.readouterr().out)
    assert inc_out["meta"]["transport"] == "direct_readonly"
    dup_inc = next(i for i in inc_out["data"]["incidents"] if i["error_code"] == "NAV_HISTORY_DUPLICATE")
    readback_cmd = dup_inc["suggested_readback_cmd"]
    assert readback_cmd == "mino admin job nav-duplicates --account alice --json"

    # Execute the exact suggested_readback_cmd (WITHOUT --no-service) in the same env -> must hit Instance A!
    argv = shlex.split(readback_cmd)[1:]
    assert cli_main(argv) == 0
    rb_out = json.loads(capsys.readouterr().out)
    assert http_b_calls == []
    assert rb_out["data"]["account"] == "alice"
    assert rb_out["data"]["record_count"] == 1

    # --- P2-1: sibling unfinished compensation task blocks premature resolved ---
    comp_dir = tmp_path / "r25_comp"
    comp_dir.mkdir()
    comp_log = comp_dir / "compensation_tasks.jsonl"
    comp_log.write_text(
        "\n".join([
            json.dumps({"task_id": "t-a", "account": "alice", "status": "pending", "created_at": "2026-12-26T10:01:00", "updated_at": "2026-12-26T10:01:00"}),
            json.dumps({"task_id": "t-b", "account": "alice", "status": "pending", "created_at": "2026-12-26T10:02:00", "updated_at": "2026-12-26T10:02:00"}),
        ]) + "\n",
        encoding="utf-8",
    )
    svc_t1 = IncidentService(
        data_dir=comp_dir,
        now_utc_factory=lambda: datetime(2026, 12, 26, 2, 2, 30, tzinfo=UTC),
    )
    first_poll = svc_t1.list_incidents(include_resolved=True)
    cursor_1 = first_poll["next_cursor"]
    assert any(i["account"] == "alice" and i["state"] == "active" for i in first_poll["incidents"])

    # 10:03 A resolves, 10:04 B moves to running (<10m): 10:05 poll MUST NOT emit premature resolved!
    with comp_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"task_id": "t-a", "account": "alice", "status": "resolved", "updated_at": "2026-12-26T10:03:00"}) + "\n")
        fh.write(json.dumps({"task_id": "t-b", "account": "alice", "status": "running", "updated_at": "2026-12-26T10:04:00"}) + "\n")

    svc_t2 = IncidentService(
        data_dir=comp_dir,
        now_utc_factory=lambda: datetime(2026, 12, 26, 2, 5, 0, tzinfo=UTC),
    )
    mid_poll = svc_t2.list_incidents(since=cursor_1, include_resolved=True)
    assert not any(i["account"] == "alice" and i["state"] == "resolved" for i in mid_poll["incidents"])

    # 10:06 B also resolves -> now alice transitions to resolved!
    with comp_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"task_id": "t-b", "account": "alice", "status": "resolved", "updated_at": "2026-12-26T10:06:00"}) + "\n")

    svc_t3 = IncidentService(
        data_dir=comp_dir,
        now_utc_factory=lambda: datetime(2026, 12, 26, 2, 7, 0, tzinfo=UTC),
    )
    final_poll = svc_t3.list_incidents(since=cursor_1, include_resolved=True)
    resolved_alice = [i for i in final_poll["incidents"] if i["account"] == "alice" and i["state"] == "resolved"]
    assert len(resolved_alice) == 1
    assert resolved_alice[0]["occurred_at"] == "2026-12-26T02:06:00.000000Z"

    # --- P2-2: install_linux resolves relative MINO_DATA_DIR in existing env file against app_dir ---
    build_cwd = tmp_path / "__r25_build__"
    app_dir = tmp_path / "__r25_app__"
    etc_dir = tmp_path / "__r25_etc__"
    for d in (build_cwd, app_dir, etc_dir):
        d.mkdir()
    env_file = etc_dir / "mino.env"
    env_file.write_text("MINO_DATA_DIR=data\n", encoding="utf-8")
    monkeypatch.chdir(build_cwd)

    def _make_install_paths(data_target: Path) -> InstallPaths:
        return InstallPaths(
            app_dir=app_dir,
            config_dir=etc_dir,
            config_file=etc_dir / "config.yaml",
            env_file=env_file,
            data_dir=data_target,
            reports_dir=tmp_path / "reports",
            systemd_dir=tmp_path / "systemd",
            python_bin=tmp_path / "venv" / "bin" / "python",
            launcher_path=tmp_path / "bin" / "mino",
        )

    # Matching app_dir/data MUST succeed even when cwd != app_dir
    _verify_existing_env_data_dir_matches(_make_install_paths(app_dir / "data"))
    # Passing cwd/data MUST fail with conflict
    with pytest.raises(RuntimeError, match="conflicts with --data-dir"):
        _verify_existing_env_data_dir_matches(_make_install_paths(build_cwd / "data"))

    # --- P2-3: CASH_FLOW_SCAN_FAILED readback includes scan_runs status & timestamps (empty effects) ---
    cf_dir = tmp_path / "r25_cf"
    cf_dir.mkdir()
    cf_cfg = tmp_path / "r25_cf.yaml"
    cf_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {cf_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, cf_cfg, cf_dir)

    cf_db = cf_dir / "cash_flow_effects.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=cf_db, data_dir=cf_dir)
    cf_store = CashFlowEffectStore(db_path=cf_db, data_dir=cf_dir)
    scan_1 = cf_store.begin_scan(scope="all")
    cf_store.finish_scan(scan_1, status="failed", error="upstream 502: token=DUMMY")
    scan_2 = cf_store.begin_scan(scope="all")
    cf_store.finish_scan(scan_2, status="completed")

    cf_inc_payload = IncidentService(data_dir=cf_dir).list_incidents(include_resolved=True)
    scan_incs = [i for i in cf_inc_payload["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
    assert len(scan_incs) == 1
    assert scan_incs[0]["state"] == "resolved"
    scan_rb_cmd = scan_incs[0]["suggested_readback_cmd"]
    assert scan_rb_cmd == "mino admin audit cash-flow effects list --json"

    capsys.readouterr()
    assert cli_main(shlex.split(scan_rb_cmd)[1:]) == 0
    cf_rb_out = json.loads(capsys.readouterr().out)
    assert cf_rb_out["data"]["effects"] == []
    runs = cf_rb_out["data"]["scan_runs"]
    assert len(runs) == 2
    by_id = {r["scan_run_id"]: r for r in runs}
    assert by_id[scan_1]["status"] == "failed"
    assert by_id[scan_1]["scope"] == "all"
    assert by_id[scan_1]["started_at"] is not None
    assert by_id[scan_1]["completed_at"] is not None
    assert by_id[scan_1]["error_reason"] == "upstream 502: [REDACTED]"
    assert by_id[scan_2]["status"] == "completed"
    assert by_id[scan_2]["error_reason"] is None
    assert "DUMMY" not in json.dumps(cf_rb_out)


def test_r26_scan_scope_redaction_sql_account_filter_global_pin_and_report_routing_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """R26 end-to-end regression:
    - P1-1: scan_runs[].scope uses shared whitelist ('all' / 'account:<safe>' / 'scoped') with zero secret leak;
    - P2-1: list_recent_scans filters in SQL before LIMIT for --account and pins global ('all') runs
      so 10 bob scans cannot evict failed 'all' or pollute '--account alice';
    - P2-2: MINO_SQLITE_DB_PATH routes nav-duplicates directly to local instance A (0 HTTP calls),
      while unrelated `report daily --preview` keeps HTTP service routing intact.
    """
    import shlex
    from src.storage.sqlite import init_sqlite_storage

    # --- P1-1: malicious scan scope redacted to 'scoped' with zero DUMMY ---
    cf_evil_dir = tmp_path / "r26_evil_scope"
    cf_evil_dir.mkdir()
    cf_evil_cfg = tmp_path / "r26_evil.yaml"
    cf_evil_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {cf_evil_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, cf_evil_cfg, cf_evil_dir)
    evil_db = cf_evil_dir / "cash_flow_effects.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=evil_db, data_dir=cf_evil_dir)
    evil_store = CashFlowEffectStore(db_path=evil_db, data_dir=cf_evil_dir)
    evil_scan = evil_store.begin_scan(scope="account:../evil;secret=DUMMY")
    evil_store.finish_scan(evil_scan, status="failed", error="upstream: token=DUMMY")

    capsys.readouterr()
    assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
    evil_out = json.loads(capsys.readouterr().out)
    assert len(evil_out["data"]["scan_runs"]) == 1
    assert evil_out["data"]["scan_runs"][0]["scope"] == "scoped"
    assert evil_out["data"]["scan_runs"][0]["error_reason"] == "upstream: [REDACTED]"
    assert "DUMMY" not in json.dumps(evil_out)

    # --- P2-1(a): global scope=all failed + 10 bob completed -> readback still surfaces scope=all ---
    cf_all_dir = tmp_path / "r26_all_pin"
    cf_all_dir.mkdir()
    cf_all_cfg = tmp_path / "r26_all.yaml"
    cf_all_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {cf_all_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, cf_all_cfg, cf_all_dir)
    all_db = cf_all_dir / "cash_flow_effects.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=all_db, data_dir=cf_all_dir)
    all_store = CashFlowEffectStore(db_path=all_db, data_dir=cf_all_dir)
    all_fail_id = all_store.begin_scan(scope="all")
    all_store.finish_scan(all_fail_id, status="failed", error="global timeout")
    for _ in range(10):
        bob_id = all_store.begin_scan(scope="account:bob")
        all_store.finish_scan(bob_id, status="completed")

    all_inc_payload = IncidentService(data_dir=cf_all_dir).list_incidents()
    all_scan_inc = next(i for i in all_inc_payload["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED")
    assert all_scan_inc["account"] is None
    assert all_scan_inc["suggested_readback_cmd"] == "mino admin audit cash-flow effects list --json"
    capsys.readouterr()
    assert cli_main(shlex.split(all_scan_inc["suggested_readback_cmd"])[1:]) == 0
    all_rb_out = json.loads(capsys.readouterr().out)
    all_runs = [r for r in all_rb_out["data"]["scan_runs"] if r["scope"] == "all"]
    assert len(all_runs) == 1
    assert all_runs[0]["scan_run_id"] == all_fail_id
    assert all_runs[0]["status"] == "failed"

    # --- P2-1(b): alice failed + 10 bob completed -> suggested cmd uses --account alice & returns ONLY alice ---
    cf_acc_dir = tmp_path / "r26_acc_filter"
    cf_acc_dir.mkdir()
    cf_acc_cfg = tmp_path / "r26_acc.yaml"
    cf_acc_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {cf_acc_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, cf_acc_cfg, cf_acc_dir)
    acc_db = cf_acc_dir / "cash_flow_effects.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=acc_db, data_dir=cf_acc_dir)
    acc_store = CashFlowEffectStore(db_path=acc_db, data_dir=cf_acc_dir)
    alice_fail_id = acc_store.begin_scan(scope="account:alice")
    acc_store.finish_scan(alice_fail_id, status="failed", error="alice scan error")
    for _ in range(10):
        bob_id = acc_store.begin_scan(scope="account:bob")
        acc_store.finish_scan(bob_id, status="completed")

    acc_inc_payload = IncidentService(data_dir=cf_acc_dir).list_incidents()
    alice_inc = next(
        i for i in acc_inc_payload["incidents"]
        if i["error_code"] == "CASH_FLOW_SCAN_FAILED" and i["account"] == "alice"
    )
    assert alice_inc["suggested_readback_cmd"] == "mino admin audit cash-flow effects list --account alice --json"
    capsys.readouterr()
    assert cli_main(shlex.split(alice_inc["suggested_readback_cmd"])[1:]) == 0
    alice_rb_out = json.loads(capsys.readouterr().out)
    alice_runs = alice_rb_out["data"]["scan_runs"]
    assert len(alice_runs) == 1
    assert alice_runs[0]["scan_run_id"] == alice_fail_id
    assert alice_runs[0]["scope"] == "account:alice"
    assert alice_runs[0]["status"] == "failed"

    # --- P2-2: MINO_SQLITE_DB_PATH bypasses HTTP for nav-duplicates, preserves HTTP for report daily --preview ---
    inst_dir = tmp_path / "r26_inst_a"
    inst_dir.mkdir()
    inst_db = tmp_path / "r26_custom_a" / "portfolio.sqlite3"
    inst_db.parent.mkdir()
    init_sqlite_storage(cutover_date="2026-01-01", db_path=inst_db, data_dir=inst_dir, confirm=True)
    with sqlite3.connect(inst_db) as conn:
        conn.execute(
            """
            INSERT INTO accounts(account_id, display_name, created_at_utc, updated_at_utc)
            VALUES ('alice', 'Alice', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO nav_history(
                record_id, account, date, total_value, shares, nav, created_at_utc, updated_at_utc
            ) VALUES (
                'nav-r26-1', 'alice', '2026-12-25', '100.00', '100.000000', '1.000000',
                '2026-12-25T16:00:00Z', '2026-12-25T16:00:00Z'
            )
            """
        )
    inst_cfg = tmp_path / "r26_inst.yaml"
    inst_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {inst_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, inst_cfg, inst_dir)
    monkeypatch.setenv("MINO_SQLITE_DB_PATH", str(inst_db))
    app_config.reload_config()

    http_calls: list[str] = []

    class _FakeHttpClient:
        def __init__(self, *args, **kwargs):
            pass

        def audit_nav_history_duplicates(self, account=None):
            http_calls.append("audit_nav_history_duplicates")
            return {"success": True, "account": account, "record_count": 0, "duplicates": []}

        def generate_report(self, **kwargs):
            http_calls.append("generate_report")
            return {"success": True, "route": "http", "account": kwargs.get("account")}

    monkeypatch.setattr("src.service.client.PortfolioServiceClient", _FakeHttpClient)

    capsys.readouterr()
    assert cli_main(["admin", "job", "nav-duplicates", "--account", "alice", "--json"]) == 0
    dup_out = json.loads(capsys.readouterr().out)
    assert dup_out["data"]["record_count"] == 1
    assert http_calls == []

    assert cli_main(["admin", "job", "report", "daily", "--preview", "--account", "alice", "--json"]) == 0
    rep_out = json.loads(capsys.readouterr().out)
    assert rep_out["data"]["route"] == "http"
    assert http_calls == ["generate_report"]


def test_r27_camelcase_auth_token_redaction_global_scan_slot_reservation_and_scope_folding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """R27 end-to-end regression:
    - P1-1: camelCase credential keys (accessToken, clientSecret, etc.) & X-Auth-Token header
      redacted across GET /incidents, scan_runs[].error_reason, and JSON subtrees while preserving
      X-Cookie / non-secret negative controls;
    - P2-1: list_recent_scans reserves global ('all') slots first so both 9-bob and 10-bob runs
      never evict r1 (all failed);
    - P2-2: account:alice <-> alice fold into one canonical bucket bidirectionally for active ->
      resolved transitions & incremental cursors, while distinct malformed scopes stay isolated.
    """
    # --- P1-1: camelCase keys & X-Auth-Token across GET /incidents & cash-flow effects list ---
    cf_p1_dir = tmp_path / "r27_p1"
    cf_p1_dir.mkdir()
    cf_p1_cfg = tmp_path / "r27_p1.yaml"
    cf_p1_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {cf_p1_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, cf_p1_cfg, cf_p1_dir)
    cf_p1_db = cf_p1_dir / "cash_flow_effects.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=cf_p1_db, data_dir=cf_p1_dir)

    p1_scan_cases = [
        ("all", "upstream: accessToken=DUMMY", "upstream: [REDACTED]"),
        ("account:acc1", "upstream: X-Auth-Token: DUMMY", "upstream: [REDACTED]"),
        ("account:acc2", '{"clientSecret":{"message":"DUMMY"}}', None),
        ("account:acc3", '{"error":"timeout","clientSecret":{"message":"DUMMY"}}', "timeout"),
        ("account:acc4", "upstream: refreshToken=DUMMY", "upstream: [REDACTED]"),
        ("account:acc5", "upstream: tenantAccessToken=DUMMY", "upstream: [REDACTED]"),
        ("account:acc6", "upstream: dbPassword=DUMMY", "upstream: [REDACTED]"),
        ("account:acc7", "upstream: privateKey=DUMMY", "upstream: [REDACTED]"),
        ("account:acc8", "X-Cookie: keep_me", "X-Cookie: keep_me"),
        ("account:acc9", "non-secret=keep_me", "non-secret=keep_me"),
    ]
    with sqlite3.connect(cf_p1_db) as conn:
        for idx, (sc, err_text, _) in enumerate(p1_scan_cases):
            ts = f"2026-12-26T09:{idx:02d}:00"
            conn.execute(
                """
                INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error)
                VALUES (?, ?, ?, ?, 'failed', ?)
                """,
                (f"r27-p1-{idx}", sc, ts, ts, err_text),
            )

    app = create_app(service=PortfolioService())
    client = TestClient(app, client=("127.0.0.1", 50000))
    resp = client.get("/incidents")
    assert resp.status_code == 200
    assert "DUMMY" not in resp.text
    http_by_scope = {
        (inc["account"] or "all"): inc["error_reason"]
        for inc in resp.json()["incidents"]
        if inc["error_code"] == "CASH_FLOW_SCAN_FAILED"
    }
    for sc, _, expected_reason in p1_scan_cases:
        key = sc[len("account:"):] if sc.startswith("account:") else "all"
        assert http_by_scope[key] == expected_reason

    capsys.readouterr()
    assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
    rb_p1 = json.loads(capsys.readouterr().out)
    assert "DUMMY" not in json.dumps(rb_p1)
    rb_by_id = {r["scan_run_id"]: r["error_reason"] for r in rb_p1["data"]["scan_runs"]}
    for idx, (_, _, expected_reason) in enumerate(p1_scan_cases):
        assert rb_by_id[f"r27-p1-{idx}"] == expected_reason

    # Extra direct checks for camelCase IDs/keys & controls
    assert sanitize_error_reason("upstream: apiKey=DUMMY") == "upstream: [REDACTED]"
    assert sanitize_error_reason("upstream: authToken=DUMMY") == "upstream: [REDACTED]"
    assert sanitize_error_reason("upstream: userId=alice") == "upstream: [REDACTED]"
    assert sanitize_error_reason("upstream: accountId=alice") == "upstream: [REDACTED]"
    assert sanitize_error_reason("tokenCount=3") == "tokenCount=3"

    # --- P2-1: global ('all') slot reservation on 9-bob and 10-bob boundaries ---
    for bob_count in (9, 10):
        bd = tmp_path / f"r27_bob_{bob_count}"
        bd.mkdir()
        bdb = bd / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=bdb, data_dir=bd)
        with sqlite3.connect(bdb) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status) "
                "VALUES ('r0', 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'completed')"
            )
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES ('r1', 'all', '2026-12-26T08:01:00', '2026-12-26T08:01:05', 'failed', 'all scan boom')"
            )
            for k in range(bob_count):
                ts = f"2026-12-26T08:{2 + k:02d}:00"
                conn.execute(
                    "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status) "
                    "VALUES (?, 'account:bob', ?, ?, 'completed')",
                    (f"r{2 + k}", ts, ts),
                )
        ro_store = CashFlowEffectStore(db_path=bdb, read_only=True, data_dir=bd)
        runs = ro_store.list_recent_scans(limit=10)
        assert len(runs) == 10
        ids = [r["scan_run_id"] for r in runs]
        assert "r1" in ids
        assert "r0" in ids

    # --- P2-2: bidirectional canonical folding (account:alice <-> alice) & malformed scope isolation ---
    fold_dir = tmp_path / "r27_fold"
    fold_dir.mkdir()
    fold_db = fold_dir / "cash_flow_effects.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=fold_db, data_dir=fold_dir)
    with sqlite3.connect(fold_db) as conn:
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
            "VALUES ('a1', 'account:alice', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', 'boom')"
        )
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
            "VALUES ('b1', 'bob', '2026-12-26T08:00:10', '2026-12-26T08:00:15', 'failed', 'boom')"
        )
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
            "VALUES ('m1', '../bad1', '2026-12-26T08:00:20', '2026-12-26T08:00:25', 'failed', 'boom')"
        )

    svc_fold = IncidentService(data_dir=fold_dir)
    p_init = svc_fold.list_incidents(include_resolved=True)
    cursor_init = p_init["next_cursor"]
    init_by_acc = {i["account"]: i["state"] for i in p_init["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"}
    assert init_by_acc["alice"] == "active"
    assert init_by_acc["bob"] == "active"
    assert init_by_acc[None] == "active"

    # Now resolve alice via bare 'alice', resolve bob via 'account:bob', and add unrelated '../bad2' completed
    with sqlite3.connect(fold_db) as conn:
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status) "
            "VALUES ('a2', 'alice', '2026-12-26T08:05:00', '2026-12-26T08:05:05', 'completed')"
        )
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status) "
            "VALUES ('b2', 'account:bob', '2026-12-26T08:05:10', '2026-12-26T08:05:15', 'completed')"
        )
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status) "
            "VALUES ('m2', '../bad2', '2026-12-26T08:05:20', '2026-12-26T08:05:25', 'completed')"
        )

    # Incremental poll since cursor_init must emit resolved ONCE for alice and ONCE for bob
    p_inc = svc_fold.list_incidents(since=cursor_init, include_resolved=True)
    inc_by_acc = {i["account"]: i for i in p_inc["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"}
    assert inc_by_acc["alice"]["state"] == "resolved"
    assert inc_by_acc["bob"]["state"] == "resolved"
    assert None not in inc_by_acc  # '../bad1' was NOT cleared by '../bad2'

    # Full poll confirms '../bad1' stays active while alice & bob are resolved
    p_full = svc_fold.list_incidents(include_resolved=True)
    full_by_acc = {i["account"]: i["state"] for i in p_full["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"}
    assert full_by_acc["alice"] == "resolved"
    assert full_by_acc["bob"] == "resolved"
    assert full_by_acc[None] == "active"

    # Subsequent ok run for alice does not re-emit resolved
    with sqlite3.connect(fold_db) as conn:
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status) "
            "VALUES ('a3', 'account:alice', '2026-12-26T08:10:00', '2026-12-26T08:10:05', 'completed')"
        )
    p_noop = svc_fold.list_incidents(since=p_inc["next_cursor"], include_resolved=True)
    assert p_noop["incidents"] == []


def test_r28_word_segment_secret_keys_sql_scope_trim_and_running_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R28 regressions:
    - P1-1: Word-segment camelCase/snake_case secret keys (secretKey, xSecretKey, clientSecretKey,
      privateKeyPem, sessionCookie, awsAccessKeyId, accessTokenValue) redacted across both
      GET /incidents and `mino admin audit cash-flow effects list --json`, while preserving
      negative controls (X-Cookie, non-secret, tokenCount, token_count).
    - P2-1: SQL account filter handles outer and post-`account:` whitespace (`account: alice`,
      ` alice `) strictly case-sensitively without matching `account:Alice` or `account:bob`.
    - P2-2: Intermediate `running` scan run between `failed` and `completed` preserves
      failure state while running and emits `resolved` once upon subsequent `completed`.
    """
    # --- P1-1: Word-segment camelCase/snake_case secret keys + negative controls ---
    p1_cases = [
        ("upstream: secretKey=DUMMY", "upstream: [REDACTED]"),
        ("upstream: xSecretKey=DUMMY", "upstream: [REDACTED]"),
        ("upstream: clientSecretKey=DUMMY", "upstream: [REDACTED]"),
        ("upstream: privateKeyPem=DUMMY", "upstream: [REDACTED]"),
        ("upstream: sessionCookie=DUMMY", "upstream: [REDACTED]"),
        ("upstream: awsAccessKeyId=DUMMY", "upstream: [REDACTED]"),
        ("upstream: accessTokenValue=DUMMY", "upstream: [REDACTED]"),
        ("upstream: signingKey=DUMMY", "upstream: [REDACTED]"),
        ('{"clientSecretKey":{"message":"DUMMY"}}', None),
        ('{"error":"timeout","privateKeyPem":{"message":"DUMMY"}}', "timeout"),
        ('{"error":"timeout","sessionCookie":{"message":"DUMMY"}}', "timeout"),
    ]
    neg_controls = [
        "upstream: X-Cookie: keep_me",
        "upstream: non-secret=keep_me",
        "upstream: tokenCount=3",
        "upstream: token_count=3",
    ]

    for idx, (raw_err, expected_reason) in enumerate(p1_cases):
        case_dir = tmp_path / f"r28_p1_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r28_p1_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r28-p1-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        http_text = resp.text
        assert "DUMMY" not in http_text, f"HTTP leaked DUMMY for {raw_err!r}: {http_text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        rc = cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"])
        assert rc == 0
        cli_raw = capsys.readouterr().out
        assert "DUMMY" not in cli_raw, f"CLI leaked DUMMY for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


    for idx, ctrl_err in enumerate(neg_controls):
        case_dir = tmp_path / f"r28_neg_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r28_neg_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r28-neg-{idx}", ctrl_err),
            )
        svc_neg = IncidentService(data_dir=case_dir)
        inc_neg = [i for i in svc_neg.list_incidents()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc_neg) == 1
        assert inc_neg[0]["error_reason"] == ctrl_err

        capsys.readouterr()
        rc = cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"])
        assert rc == 0
        cli_neg = json.loads(capsys.readouterr().out)
        assert cli_neg["data"]["scan_runs"][0]["error_reason"] == ctrl_err

    # --- P2-1: SQL account filter handles whitespace in `account: alice` and ` alice ` strictly case-sensitively ---
    ws_dir = tmp_path / "r28_p2_1"
    ws_dir.mkdir()
    ws_cfg = tmp_path / "r28_p2_1.yaml"
    ws_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {ws_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, ws_cfg, ws_dir)
    ws_db = ws_dir / "cash_flow_effects.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=ws_db, data_dir=ws_dir)
    with sqlite3.connect(ws_db) as conn:
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
            "VALUES ('a-ws1', 'account: alice', '2026-12-26T08:01:00', '2026-12-26T08:01:05', 'failed', 'timeout')"
        )
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status) "
            "VALUES ('a-ws2', ' alice ', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'completed')"
        )
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status) "
            "VALUES ('b-other', 'account:bob', '2026-12-26T08:03:00', '2026-12-26T08:03:05', 'completed')"
        )

    svc_ws = IncidentService(data_dir=ws_dir)
    ws_incs = {i["account"]: i for i in svc_ws.list_incidents()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"}
    assert "alice" in ws_incs
    assert ws_incs["alice"]["suggested_readback_cmd"] == "mino admin audit cash-flow effects list --account alice --json"

    # Add case-variant account:Alice and verify strict case-sensitive SQL filtering
    with sqlite3.connect(ws_db) as conn:
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
            "VALUES ('a-upper', 'account:Alice', '2026-12-26T08:02:00', '2026-12-26T08:02:05', 'failed', 'other')"
        )

    capsys.readouterr()
    rc = cli_main([
        "admin", "audit", "cash-flow", "effects", "list", "--account", "alice", "--json",
    ])
    assert rc == 0
    ws_cli = json.loads(capsys.readouterr().out)
    returned_ids = [r["scan_run_id"] for r in ws_cli["data"]["scan_runs"]]
    assert returned_ids == ["a-ws1", "a-ws2"]
    assert all(r["scope"] == "account:alice" for r in ws_cli["data"]["scan_runs"])

    capsys.readouterr()
    rc_upper = cli_main([
        "admin", "audit", "cash-flow", "effects", "list", "--account", "Alice", "--json",
    ])
    assert rc_upper == 0
    ws_cli_upper = json.loads(capsys.readouterr().out)
    assert [r["scan_run_id"] for r in ws_cli_upper["data"]["scan_runs"]] == ["a-upper"]

    # --- P2-2: Intermediate `running` row between `failed` and `completed` ---
    run_dir = tmp_path / "r28_p2_2"
    run_dir.mkdir()
    run_db = run_dir / "cash_flow_effects.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=run_db, data_dir=run_dir)
    with sqlite3.connect(run_db) as conn:
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
            "VALUES ('f1', 'account:alice', '2026-12-26T08:01:00+00:00', '2026-12-26T08:01:05+00:00', 'failed', 'upstream 503')"
        )

    svc_run = IncidentService(
        data_dir=run_dir,
        now_utc_factory=lambda: datetime(2026, 12, 26, 8, 1, 30, tzinfo=UTC),
    )
    p1 = svc_run.list_incidents(include_resolved=True)
    c1 = p1["next_cursor"]
    inc1 = [i for i in p1["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
    assert len(inc1) == 1
    assert inc1[0]["state"] == "active"

    # Insert intermediate `running` at 08:02 — failure MUST remain active (not silently cleared or resolved)
    with sqlite3.connect(run_db) as conn:
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, status) "
            "VALUES ('r1', 'account:alice', '2026-12-26T08:02:00+00:00', 'running')"
        )
    svc_running = IncidentService(
        data_dir=run_dir,
        now_utc_factory=lambda: datetime(2026, 12, 26, 8, 2, 30, tzinfo=UTC),
    )
    p2 = svc_running.list_incidents(include_resolved=True)
    inc2 = [i for i in p2["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
    assert len(inc2) == 1
    assert inc2[0]["state"] == "active"
    assert inc2[0]["error_reason"] == "upstream 503"

    # Also verify incremental poll since c1 while running does NOT prematurely emit resolved
    p2_inc = svc_running.list_incidents(since=c1, include_resolved=True)
    assert [i for i in p2_inc["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"] == []

    # Now insert `completed` at 08:03 — MUST emit `resolved` ONCE on since=c1
    with sqlite3.connect(run_db) as conn:
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status) "
            "VALUES ('c1', 'account:alice', '2026-12-26T08:03:00+00:00', '2026-12-26T08:03:05+00:00', 'completed')"
        )
    svc_done = IncidentService(
        data_dir=run_dir,
        now_utc_factory=lambda: datetime(2026, 12, 26, 8, 3, 30, tzinfo=UTC),
    )
    p3 = svc_done.list_incidents(since=c1, include_resolved=True)
    inc3 = [i for i in p3["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
    assert len(inc3) == 1
    assert inc3[0]["state"] == "resolved"
    assert inc3[0]["account"] == "alice"

    # Subsequent running scan after recovery must not lose the resolved state
    with sqlite3.connect(run_db) as conn:
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, status) "
            "VALUES ('r2', 'account:alice', '2026-12-26T08:05:00+00:00', 'running')"
        )
    svc_after = IncidentService(
        data_dir=run_dir,
        now_utc_factory=lambda: datetime(2026, 12, 26, 8, 5, 30, tzinfo=UTC),
    )
    p4 = svc_after.list_incidents(since=c1, include_resolved=True)
    inc4 = [i for i in p4["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
    assert len(inc4) == 1
    assert inc4[0]["state"] == "resolved"
    # And polling since p3["next_cursor"] emits nothing duplicate
    assert svc_after.list_incidents(since=p3["next_cursor"], include_resolved=True)["incidents"] == []


def test_r29_hyphenated_secret_keys_case_sensitive_scan_fingerprints_and_unicode_ws_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R29 regressions:
    - P1-1: Hyphenated credential keys (`secret-key`, `client-secret-key`, `private-key-pem`,
      `session-cookie`, `db-password`, `x-client-secret`) share the unified word-segment rules
      across GET /incidents and `mino admin audit cash-flow effects list --json`, while preserving
      negative controls (`X-Cookie: keep_me`, `non-secret=keep_me`, `tokenCount=3`, `token-count=3`).
    - P1-2: `CASH_FLOW_SCAN_FAILED` / `CASH_FLOW_SCAN_STUCK` fingerprints preserve exact account
      case (`alice` vs `Alice`) so both emit independent incidents and `alice` recovery on
      `GET /incidents?include_resolved=true&since=<cursor>` is never swallowed while `Alice` stays active.
    - P2-1: `list_recent_scans` normalizes scope via `sanitize_scan_scope` (covering `\\t`, `\\n`,
      `\\u3000`, etc.) before SQL LIMIT, matching `account:\\talice`, `\\talice\\n`, `\\u3000alice\\u3000`
      while strictly excluding `account:Alice` and `account:bob`.
    """
    # --- P1-1: Hyphenated credential keys + negative controls on both HTTP and CLI ---
    p1_cases = [
        ("upstream: secret-key=DUMMY", "upstream: [REDACTED]"),
        ("upstream: client-secret-key=DUMMY", "upstream: [REDACTED]"),
        ("upstream: private-key-pem=DUMMY", "upstream: [REDACTED]"),
        ("upstream: session-cookie=DUMMY", "upstream: [REDACTED]"),
        ("upstream: db-password=DUMMY", "upstream: [REDACTED]"),
        ("upstream: x-client-secret=DUMMY", "upstream: [REDACTED]"),
        ('{"client-secret-key":{"message":"DUMMY"}}', None),
        ('{"error":"timeout","private-key-pem":{"message":"DUMMY"}}', "timeout"),
    ]
    neg_controls = [
        "upstream: X-Cookie: keep_me",
        "upstream: non-secret=keep_me",
        "upstream: tokenCount=3",
        "upstream: token-count=3",
    ]

    for idx, (raw_err, expected_reason) in enumerate(p1_cases):
        case_dir = tmp_path / f"r29_p1_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r29_p1_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r29-p1-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        assert "DUMMY" not in resp.text, f"HTTP leaked DUMMY for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        assert "DUMMY" not in cli_raw, f"CLI leaked DUMMY for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


    for idx, ctrl_err in enumerate(neg_controls):
        case_dir = tmp_path / f"r29_neg_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r29_neg_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r29-neg-{idx}", ctrl_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents")
        assert resp.status_code == 200
        inc_neg = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc_neg) == 1
        assert inc_neg[0]["error_reason"] == ctrl_err

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_neg = json.loads(capsys.readouterr().out)
        assert cli_neg["data"]["scan_runs"][0]["error_reason"] == ctrl_err

    # --- P1-2: Case-sensitive fingerprints for alice vs Alice ---
    fp_dir = tmp_path / "r29_fp_case"
    fp_dir.mkdir()
    fp_cfg = tmp_path / "r29_fp_case.yaml"
    fp_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {fp_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, fp_cfg, fp_dir)
    fp_db = fp_dir / "cash_flow_effects.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=fp_db, data_dir=fp_dir)
    with sqlite3.connect(fp_db) as conn:
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
            "VALUES ('f-low', 'account:alice', '2026-12-26T08:01:00+00:00', '2026-12-26T08:01:05+00:00', 'failed', 'err-low')"
        )
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
            "VALUES ('f-cap', 'account:Alice', '2026-12-26T08:02:00+00:00', '2026-12-26T08:02:05+00:00', 'failed', 'err-cap')"
        )

    app_fp = create_app(service=PortfolioService())
    client_fp = TestClient(app_fp, client=("127.0.0.1", 50000))
    resp_init = client_fp.get("/incidents")
    assert resp_init.status_code == 200
    body_init = resp_init.json()
    init_incs = {
        i["account"]: i
        for i in body_init["incidents"]
        if i["error_code"] == "CASH_FLOW_SCAN_FAILED"
    }
    assert set(init_incs.keys()) == {"alice", "Alice"}
    assert init_incs["alice"]["fingerprint"] != init_incs["Alice"]["fingerprint"]
    assert init_incs["alice"]["suggested_readback_cmd"] == "mino admin audit cash-flow effects list --account alice --json"
    assert init_incs["Alice"]["suggested_readback_cmd"] == "mino admin audit cash-flow effects list --account Alice --json"
    cursor_before_recovery = body_init["next_cursor"]

    # Recover only `alice` at 08:03; incremental poll must emit `alice` resolved while `Alice` stays active
    with sqlite3.connect(fp_db) as conn:
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status) "
            "VALUES ('c-low', 'account:alice', '2026-12-26T08:03:00+00:00', '2026-12-26T08:03:05+00:00', 'completed')"
        )

    resp_inc = client_fp.get(
        "/incidents",
        params={"include_resolved": "true", "since": cursor_before_recovery},
    )
    assert resp_inc.status_code == 200
    inc_events = [
        i for i in resp_inc.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"
    ]
    assert len(inc_events) == 1
    assert inc_events[0]["account"] == "alice"
    assert inc_events[0]["state"] == "resolved"
    assert inc_events[0]["fingerprint"] == init_incs["alice"]["fingerprint"]

    resp_active = client_fp.get("/incidents")
    assert resp_active.status_code == 200
    active_events = [
        i for i in resp_active.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"
    ]
    assert len(active_events) == 1
    assert active_events[0]["account"] == "Alice"
    assert active_events[0]["state"] == "active"

    # Verify legacy fingerprint compatibility for lowercase accounts & 'all'
    from src.domain.incidents import compute_incident_fingerprint

    assert compute_incident_fingerprint(
        "cash_flow_scan", "CASH_FLOW_SCAN_FAILED", "alice", case_sensitive_scope=True
    ) == compute_incident_fingerprint(
        "cash_flow_scan", "CASH_FLOW_SCAN_FAILED", "alice", case_sensitive_scope=False
    )
    assert compute_incident_fingerprint(
        "cash_flow_scan", "CASH_FLOW_SCAN_FAILED", "all", case_sensitive_scope=False
    ) == compute_incident_fingerprint(
        "cash_flow_scan", "CASH_FLOW_SCAN_FAILED", "all", case_sensitive_scope=True
    )

    # --- P2-1: Unicode/control whitespace SQL filtering via sanitize_scan_scope ---
    uws_dir = tmp_path / "r29_p2_1"
    uws_dir.mkdir()
    uws_cfg = tmp_path / "r29_p2_1.yaml"
    uws_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {uws_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, uws_cfg, uws_dir)
    uws_db = uws_dir / "cash_flow_effects.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=uws_db, data_dir=uws_dir)
    with sqlite3.connect(uws_db) as conn:
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
            "VALUES ('u1', ?, '2026-12-26T08:03:00', '2026-12-26T08:03:05', 'failed', 'timeout')",
            ("account:\talice",),
        )
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status) "
            "VALUES ('u2', ?, '2026-12-26T08:02:00', '2026-12-26T08:02:05', 'completed')",
            ("\talice\n",),
        )
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status) "
            "VALUES ('u3', ?, '2026-12-26T08:01:00', '2026-12-26T08:01:05', 'completed')",
            ("\u3000alice\u3000",),
        )
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
            "VALUES ('u-cap', ?, '2026-12-26T08:04:00', '2026-12-26T08:04:05', 'failed', 'cap-err')",
            ("account:\tAlice",),
        )
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status) "
            "VALUES ('u-bob', 'account:bob', '2026-12-26T08:05:00', '2026-12-26T08:05:05', 'completed')"
        )

    capsys.readouterr()
    assert cli_main([
        "admin", "audit", "cash-flow", "effects", "list", "--account", "alice", "--json",
    ]) == 0
    uws_payload = json.loads(capsys.readouterr().out)
    assert [r["scan_run_id"] for r in uws_payload["data"]["scan_runs"]] == ["u1", "u2", "u3"]
    assert all(r["scope"] == "account:alice" for r in uws_payload["data"]["scan_runs"])


def test_r30_subscripted_secret_keys_and_global_vs_account_all_fingerprints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R30 regressions:
    - P1: Subscripted secret key assignments (`client-secret-key[0]=DUMMY`, `secret-key[]=DUMMY`,
      `secret-key[0][1]=DUMMY`, `secret-key['k']=DUMMY`, `secret-key["k"]=DUMMY`, JSON-wrapped
      versions, and secret-key[0]={"message":"DUMMY"}) are redacted cleanly across both
      GET /incidents and `mino admin audit cash-flow effects list --json`, while preserving
      negative controls (`X-Cookie: keep_me`, `non-secret=keep_me`, `non-secret[0]=keep_me`,
      `tokenCount[0]=3`).
    - P2: Global `all` (`account=None`) and explicit account `account:all` (`account="all"`)
      produce distinct fingerprints so both emit independently and recovering `account:all`
      emits `resolved` on incremental `--include-resolved --since=<cursor>` while global `all`
      stays `active`.
    """
    from src.domain.incidents import compute_incident_fingerprint

    # --- P1: Subscripted secret keys + negative controls across HTTP and CLI ---
    p1_cases = [
        ("upstream: client-secret-key[0]=DUMMY", "upstream: [REDACTED]"),
        ('{"error":{"message":"upstream: client-secret-key[0]=DUMMY"}}', "upstream: [REDACTED]"),
        ("upstream: secret-key[]=DUMMY", "upstream: [REDACTED]"),
        ("upstream: secret-key[0][1]=DUMMY", "upstream: [REDACTED]"),
        ("upstream: secret-key['k']=DUMMY", "upstream: [REDACTED]"),
        ('upstream: secret-key["k"]=DUMMY', "upstream: [REDACTED]"),
        ('upstream: client-secret-key[0]={"message":"DUMMY"}', "upstream: [REDACTED]"),
        ('upstream: secret-key[]={"message":"DUMMY"}', "upstream: [REDACTED]"),
    ]
    neg_controls = [
        "upstream: X-Cookie: keep_me",
        "upstream: non-secret=keep_me",
        "upstream: non-secret[0]=keep_me",
        "upstream: tokenCount[0]=3",
    ]

    for idx, (raw_err, expected_reason) in enumerate(p1_cases):
        case_dir = tmp_path / f"r30_sub_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r30_sub_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r30-sub-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        assert "DUMMY" not in resp.text, f"HTTP leaked DUMMY for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        assert "DUMMY" not in cli_raw, f"CLI leaked DUMMY for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


    for idx, ctrl_err in enumerate(neg_controls):
        case_dir = tmp_path / f"r30_neg_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r30_neg_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r30-neg-{idx}", ctrl_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents")
        assert resp.status_code == 200
        inc_neg = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc_neg) == 1
        assert inc_neg[0]["error_reason"] == ctrl_err

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_neg = json.loads(capsys.readouterr().out)
        assert cli_neg["data"]["scan_runs"][0]["error_reason"] == ctrl_err

    # --- P2: Global `all` vs explicit account `account:all` fingerprint isolation ---
    all_dir = tmp_path / "r30_all_vs_account_all"
    all_dir.mkdir()
    all_cfg = tmp_path / "r30_all_vs_account_all.yaml"
    all_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {all_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, all_cfg, all_dir)
    all_db = all_dir / "cash_flow_effects.sqlite3"
    CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=all_db, data_dir=all_dir)
    with sqlite3.connect(all_db) as conn:
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
            "VALUES ('g-fail', 'all', '2026-12-26T08:01:00+00:00', '2026-12-26T08:01:05+00:00', 'failed', 'global-err')"
        )
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
            "VALUES ('a-fail', 'account:all', '2026-12-26T08:02:00+00:00', '2026-12-26T08:02:05+00:00', 'failed', 'acct-err')"
        )

    app_all = create_app(service=PortfolioService())
    client_all = TestClient(app_all, client=("127.0.0.1", 50000))
    resp_init = client_all.get("/incidents")
    assert resp_init.status_code == 200
    body_init = resp_init.json()
    init_by_acc = {
        i["account"]: i
        for i in body_init["incidents"]
        if i["error_code"] == "CASH_FLOW_SCAN_FAILED"
    }
    assert set(init_by_acc.keys()) == {None, "all"}
    assert init_by_acc[None]["fingerprint"] == compute_incident_fingerprint(
        "cash_flow_scan", "CASH_FLOW_SCAN_FAILED", "all"
    )
    assert init_by_acc["all"]["fingerprint"] != init_by_acc[None]["fingerprint"]
    assert init_by_acc[None]["suggested_readback_cmd"] == "mino admin audit cash-flow effects list --json"
    assert init_by_acc["all"]["suggested_readback_cmd"] == "mino admin audit cash-flow effects list --account all --json"
    cursor_init = body_init["next_cursor"]

    # Recover only explicit `account:all` at 08:03; global `all` must stay active
    with sqlite3.connect(all_db) as conn:
        conn.execute(
            "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status) "
            "VALUES ('a-ok', 'account:all', '2026-12-26T08:03:00+00:00', '2026-12-26T08:03:05+00:00', 'completed')"
        )

    resp_inc = client_all.get(
        "/incidents",
        params={"include_resolved": "true", "since": cursor_init},
    )
    assert resp_inc.status_code == 200
    inc_events = [
        i for i in resp_inc.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"
    ]
    assert len(inc_events) == 1
    assert inc_events[0]["account"] == "all"
    assert inc_events[0]["state"] == "resolved"
    assert inc_events[0]["fingerprint"] == init_by_acc["all"]["fingerprint"]

    resp_active = client_all.get("/incidents")
    assert resp_active.status_code == 200
    active_events = [
        i for i in resp_active.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"
    ]
    assert len(active_events) == 1
    assert active_events[0]["account"] is None
    assert active_events[0]["state"] == "active"
    assert active_events[0]["fingerprint"] == init_by_acc[None]["fingerprint"]


def test_r31_quoted_and_spaced_subscripts_and_real_scan_account_all_encoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R31 regressions:
    - P1: Quoted keys with inside/after subscripts and horizontal whitespace before subscripts
      (`"client-secret-key[0]"=DUMMY`, `"client-secret-key [0]"=DUMMY`, `"client-secret-key[]"=DUMMY`,
      `"client-secret-key"[0]=DUMMY`, `"client-secret-key" [0]=DUMMY`, `client-secret-key [0]=DUMMY`,
      `client-secret-key []=DUMMY`, and JSON-value variants) redact cleanly on both GET /incidents
      and `mino admin audit cash-flow effects list --json`, while preserving negative controls.
    - P2: Real `CashFlowEffectService.scan(account=None)` vs `scan(account="all")` encode distinct
      scopes (`"all"` vs `"account:all"`), producing two independent incidents on `GET /incidents`
      and accurate `--account all` readback via `mino admin audit cash-flow effects list`.
    """
    from src.app.cash_flow_effect_service import CashFlowEffectService

    # --- P1: Quoted subscripts & spaced subscripts + negative controls ---
    p1_cases = [
        ('upstream: "client-secret-key[0]"=DUMMY', "upstream: [REDACTED]"),
        ('upstream: "client-secret-key [0]"=DUMMY', "upstream: [REDACTED]"),
        ('upstream: "client-secret-key[]"=DUMMY', "upstream: [REDACTED]"),
        ('upstream: "client-secret-key"[0]=DUMMY', "upstream: [REDACTED]"),
        ('upstream: "client-secret-key" [0]=DUMMY', "upstream: [REDACTED]"),
        ("upstream: client-secret-key [0]=DUMMY", "upstream: [REDACTED]"),
        ("upstream: client-secret-key []=DUMMY", "upstream: [REDACTED]"),
        ('upstream: "client-secret-key[0]"={"message":"DUMMY"}', "upstream: [REDACTED]"),
        ('upstream: client-secret-key [0]={"message":"DUMMY"}', "upstream: [REDACTED]"),
    ]
    neg_controls = [
        "upstream: X-Cookie: keep_me",
        "upstream: non-secret=keep_me",
        "upstream: non-secret [0]=keep_me",
        'upstream: "non-secret[0]"=keep_me',
        "upstream: tokenCount[0]=3",
    ]

    for idx, (raw_err, expected_reason) in enumerate(p1_cases):
        case_dir = tmp_path / f"r31_p1_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r31_p1_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r31-p1-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        assert "DUMMY" not in resp.text, f"HTTP leaked DUMMY for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        assert "DUMMY" not in cli_raw, f"CLI leaked DUMMY for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


    for idx, ctrl_err in enumerate(neg_controls):
        case_dir = tmp_path / f"r31_neg_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r31_neg_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r31-neg-{idx}", ctrl_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents")
        assert resp.status_code == 200
        inc_neg = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc_neg) == 1
        assert inc_neg[0]["error_reason"] == ctrl_err

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_neg = json.loads(capsys.readouterr().out)
        assert cli_neg["data"]["scan_runs"][0]["error_reason"] == ctrl_err

    # --- P2: Real CashFlowEffectService.scan(account=None) vs scan(account="all") ---
    scan_dir = tmp_path / "r31_real_scan_all"
    scan_dir.mkdir()
    scan_cfg = tmp_path / "r31_real_scan_all.yaml"
    scan_cfg.write_text(
        f"storage:\n  backend: sqlite\ndata:\n  dir: {scan_dir}\n"
        f"cash_flow:\n  effects:\n    cutover_date: '2026-01-01'\n",
        encoding="utf-8",
    )
    _set_isolated_env(monkeypatch, scan_cfg, scan_dir)
    scan_db = scan_dir / "cash_flow_effects.sqlite3"
    store = CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=scan_db, data_dir=scan_dir)

    class _FailingStorage:
        def get_cash_flows(self, *args, **kwargs):
            raise RuntimeError("upstream read failed")

        def get_cash_flows_fresh(self, *args, **kwargs):
            raise RuntimeError("upstream read failed")

    effect_svc = CashFlowEffectService(storage=_FailingStorage(), store=store)
    with pytest.raises(RuntimeError, match="upstream read failed"):
        effect_svc.scan(account=None)
    with pytest.raises(RuntimeError, match="upstream read failed"):
        effect_svc.scan(account="all")
    with pytest.raises(RuntimeError, match="upstream read failed"):
        effect_svc.scan(account="alice")

    # Verify stored scopes in DB preserve legacy 'alice' while encoding explicit 'all' as 'account:all'
    with sqlite3.connect(scan_db) as conn:
        raw_scopes = [
            row[0]
            for row in conn.execute(
                "SELECT scope FROM cash_flow_scan_runs ORDER BY rowid ASC"
            ).fetchall()
        ]
    assert raw_scopes == ["all", "account:all", "alice"]

    # GET /incidents must return three independent active incidents (None, 'all', 'alice')
    app_scan = create_app(service=PortfolioService())
    client_scan = TestClient(app_scan, client=("127.0.0.1", 50000))
    resp_scan = client_scan.get("/incidents")
    assert resp_scan.status_code == 200
    scan_incs = {
        i["account"]: i
        for i in resp_scan.json()["incidents"]
        if i["error_code"] == "CASH_FLOW_SCAN_FAILED"
    }
    assert set(scan_incs.keys()) == {None, "all", "alice"}
    assert len({i["fingerprint"] for i in scan_incs.values()}) == 3
    assert scan_incs[None]["suggested_readback_cmd"] == "mino admin audit cash-flow effects list --json"
    assert scan_incs["all"]["suggested_readback_cmd"] == "mino admin audit cash-flow effects list --account all --json"
    assert scan_incs["alice"]["suggested_readback_cmd"] == "mino admin audit cash-flow effects list --account alice --json"

    # Readback with --account all must hit ONLY the explicit account:all scan run
    capsys.readouterr()
    assert cli_main([
        "admin", "audit", "cash-flow", "effects", "list", "--account", "all", "--json",
    ]) == 0
    rb_all = json.loads(capsys.readouterr().out)
    assert len(rb_all["data"]["scan_runs"]) == 1
    assert rb_all["data"]["scan_runs"][0]["scope"] == "account:all"
    assert rb_all["data"]["scan_runs"][0]["status"] == "failed"


def test_r32_bracket_inner_spaces_json_subscript_keys_and_reject_account_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R32 regressions:
    - P1-1: Bounded subscripts support horizontal whitespace inside brackets (`[ 0 ]`, `[ 'k' ]`,
      `[ ]`) consistently across quoted/unquoted KV and embedded JSON scanners.
    - P1-2: Structured JSON key sensitivity strips trailing bounded subscripts (`token[0]`,
      `password[0]`, `client-secret-key[ 0 ]`) before matching, preserving safe siblings and
      negative controls like `{"non-secret[0]":{"message":"timeout"}}`.
    - P2: `CashFlowEffectService._encode_scan_scope` rejects raw `account:`-prefixed account
      arguments with `ValueError` without writing to `cash_flow_scan_runs`.
    """
    from src.app.cash_flow_effect_service import CashFlowEffectService

    dual_cases = [
        # P1-1: inner bracket horizontal whitespace
        ('upstream: "client-secret-key[ 0 ]"=DUMMY', "upstream: [REDACTED]"),
        ("upstream: client-secret-key[ 0 ]=DUMMY", "upstream: [REDACTED]"),
        ("upstream: secret-key[ ]=DUMMY", "upstream: [REDACTED]"),
        ('upstream: "client-secret-key[ \'k\' ]"=DUMMY', "upstream: [REDACTED]"),
        ('upstream: "client-secret-key[ 0 ]"={"message":"DUMMY"}', "upstream: [REDACTED]"),
        # P1-2: JSON structured keys with trailing bounded subscripts
        ('{"token[0]":{"message":"DUMMY"}}', None),
        ('{"error":"timeout","token[0]":{"message":"DUMMY"}}', "timeout"),
        ('{"error":"timeout","password[0]":{"message":"DUMMY"}}', "timeout"),
        ('{"error":"timeout","client-secret-key[ 0 ]":{"message":"DUMMY"}}', "timeout"),
        # Negative controls
        ('{"non-secret[0]":{"message":"timeout"}}', "timeout"),
        ("upstream: X-Cookie: keep_me", "upstream: X-Cookie: keep_me"),
        ("upstream: non-secret=keep_me", "upstream: non-secret=keep_me"),
        ("upstream: tokenCount[0]=3", "upstream: tokenCount[0]=3"),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r32_dual_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r32_dual_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r32-dual-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        assert "DUMMY" not in resp.text, f"HTTP leaked DUMMY for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        assert "DUMMY" not in cli_raw, f"CLI leaked DUMMY for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


    # --- P2: Reject reserved 'account:' prefix on scan(account=...) ---
    rej_dir = tmp_path / "r32_reject_prefix"
    rej_dir.mkdir()
    rej_cfg = tmp_path / "r32_reject_prefix.yaml"
    rej_cfg.write_text(
        f"storage:\n  backend: sqlite\ndata:\n  dir: {rej_dir}\n"
        f"cash_flow:\n  effects:\n    cutover_date: '2026-01-01'\n",
        encoding="utf-8",
    )
    _set_isolated_env(monkeypatch, rej_cfg, rej_dir)
    rej_db = rej_dir / "cash_flow_effects.sqlite3"
    store = CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=rej_db, data_dir=rej_dir)

    class _DummyStorage:
        def get_cash_flows_fresh(self, *args, **kwargs):
            raise RuntimeError("should not run")

    svc = CashFlowEffectService(storage=_DummyStorage(), store=store)
    with pytest.raises(ValueError, match="account:"):
        svc.scan(account="account:all")
    with pytest.raises(ValueError, match="account:"):
        svc.scan(account="ACCOUNT:alice")

    # No spurious failed scan rows written when rejected at entry
    with sqlite3.connect(rej_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cash_flow_scan_runs").fetchone()[0] == 0


def test_r33_quoted_inner_bracket_subscripts_and_quoted_key_inner_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R33 regressions:
    - P1-1: `_walk_back_kv_key_subscripts` enumerates candidate `[` left-to-right within the
      bounded span so quoted inner `[` (e.g. `token['[']`, `password['a[b']`) never truncates
      outer subscript matching in JSON keys or KV headers.
    - P1-2: Quoted keys allow bounded horizontal whitespace inside quotes (after opening quote
      and before closing quote after key/subscripts), e.g. `"token[0] "=DUMMY`,
      `"client-secret-key[ 0 ] "=DUMMY`, `" token[0] "=DUMMY`, while preserving negative controls.
    """
    dual_cases = [
        # P1-1: quoted inner `[` inside subscript
        ('''{"token['[']":{"message":"DUMMY"}}''', None),
        ('''{"error":"timeout","password['a[b']":{"message":"DUMMY"}}''', "timeout"),
        ('''upstream: token['[']=DUMMY''', "upstream: [REDACTED]"),
        ('''upstream: "token['['] "=DUMMY''', "upstream: [REDACTED]"),
        # P1-2: bounded horizontal whitespace inside quoted keys
        ('upstream: "token[0] "=DUMMY', "upstream: [REDACTED]"),
        ('upstream: "client-secret-key[ 0 ] "=DUMMY', "upstream: [REDACTED]"),
        ('upstream: " token[0] "=DUMMY', "upstream: [REDACTED]"),
        ('upstream: " token[0] "={"message":"DUMMY"}', "upstream: [REDACTED]"),
        ('upstream: "token[0]"=DUMMY', "upstream: [REDACTED]"),
        # Negative controls & non-quoted sibling quote
        ('auth failed "hello" token[]=DUMMY', 'auth failed "hello" [REDACTED]'),
        ('{"non-secret[0]":{"message":"timeout"}}', "timeout"),
        ("upstream: X-Cookie: keep_me", "upstream: X-Cookie: keep_me"),
        ("upstream: non-secret=keep_me", "upstream: non-secret=keep_me"),
        ('upstream: " non-secret "=keep_me', 'upstream: " non-secret "=keep_me'),
        ("upstream: tokenCount[0]=3", "upstream: tokenCount[0]=3"),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r33_dual_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r33_dual_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r33-dual-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        assert "DUMMY" not in resp.text, f"HTTP leaked DUMMY for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        assert "DUMMY" not in cli_raw, f"CLI leaked DUMMY for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason



def test_r34_generic_base_key_and_bounded_linear_path_scanner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R34 regressions:
    - JSON keys extract base name before first `[` or `.` without parsing subscript syntax:
      `{"token['']":{"message":"DUMMY"}}` -> None,
      `{"error":"timeout","password['a\\'b[c']":{"message":"DUMMY"}}` -> "timeout",
      `{"error":"timeout","token[0].key":{"message":"DUMMY"}}` -> "timeout",
      while preserving `non-secret[0]`, `non-secret[0].key`, and `tokenCount[0]`.
    - Plaintext KV scanner skips bounded linear `[...]` (with escaped quotes/empty quotes/nested `[`)
      and `.ident` path segments across `token[0].key=DUMMY`, `token['']=DUMMY`,
      `password['a\\'b[c']=DUMMY`, `token[0].key={"message":"DUMMY"}`, `"token[0].key "=DUMMY`.
    - Adversarial 1K -> 16K unclosed/repeated bracket inputs stay strictly O(N) linear.
    """
    import time

    dual_cases = [
        # JSON base-key extraction (empty quotes, escaped quotes + inner '[', dot path)
        ('''{"token['']":{"message":"DUMMY"}}''', None),
        (json.dumps({"error": "timeout", "password['a\\'b[c']": {"message": "DUMMY"}}), "timeout"),
        ('{"error":"timeout","token[0].key":{"message":"DUMMY"}}', "timeout"),
        # Plaintext KV bounded linear path suffix
        ("upstream: token[0].key=DUMMY", "upstream: [REDACTED]"),
        ("upstream: token['']=DUMMY", "upstream: [REDACTED]"),
        (r"upstream: password['a\'b[c']=DUMMY", "upstream: [REDACTED]"),
        ('upstream: token[0].key={"message":"DUMMY"}', "upstream: [REDACTED]"),
        ('upstream: "token[0].key "=DUMMY', "upstream: [REDACTED]"),
        ('upstream: " token[ 0 ].key "={"message":"DUMMY"}', "upstream: [REDACTED]"),
        # Negative controls (JSON + plaintext)
        ('{"non-secret[0]":{"message":"timeout"}}', "timeout"),
        ('{"non-secret[0].key":{"message":"timeout"}}', "timeout"),
        ('{"tokenCount[0]":{"message":"timeout"}}', "timeout"),
        ("upstream: X-Cookie: keep_me", "upstream: X-Cookie: keep_me"),
        ("upstream: non-secret=keep_me", "upstream: non-secret=keep_me"),
        ("upstream: non-secret[0]=keep_me", "upstream: non-secret[0]=keep_me"),
        ("upstream: non-secret[0].key=keep_me", "upstream: non-secret[0].key=keep_me"),
        ("upstream: tokenCount[0]=3", "upstream: tokenCount[0]=3"),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r34_dual_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r34_dual_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r34-dual-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        assert "DUMMY" not in resp.text, f"HTTP leaked DUMMY for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        assert "DUMMY" not in cli_raw, f"CLI leaked DUMMY for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


    # 1K -> 16K O(N) linear benchmark on unclosed subscript & repeated path inputs
    for pattern_fn in (
        lambda n: "upstream: token[" + ("a" * n),
        lambda n: "upstream: " + ("token[0].key " * (n // 13)),
        lambda n: "upstream: " + ("token[" * (n // 6)),
    ):
        t0 = time.perf_counter()
        sanitize_error_reason(pattern_fn(1024))
        t1k = time.perf_counter() - t0
        t0 = time.perf_counter()
        sanitize_error_reason(pattern_fn(16384))
        t16k = time.perf_counter() - t0
        assert t16k < 0.2, f"16K path scan too slow: {t16k:.4f}s (1K={t1k:.4f}s)"


def test_r35_unicode_dot_paths_case_sensitive_account_fingerprints_and_non_finite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R35 regressions:
    - P1-1: Dot path segments allow horizontal whitespace after `.` and Unicode identifiers
      (`token. key=DUMMY`, `token.值=DUMMY`, `upstream: token[0]. key={"message":"DUMMY"}`)
      across both GET /incidents and `mino admin audit cash-flow effects list --json`, while
      preserving negative controls (`non-secret. key=keep_me`, `tokenCount.值=3`, `X-Cookie: keep_me`).
    - P1-2: All account-scoped incident sources (futu_refresh_inbox, nav_receipt_outbox,
      compensation_tasks) preserve exact account case in fingerprints so `Alice` vs `alice`
      emit independent events and single-account recovery on `--include-resolved --since=<cursor>`
      is never swallowed, while lowercase accounts retain bit-for-bit legacy fingerprints.
    - P2: `contains_non_finite_float` handles root floats, nested containers, and clean objects.
    """
    from src.domain.incidents import compute_incident_fingerprint, contains_non_finite_float

    # --- P1-1: Dot path with spaces & Unicode segments on both HTTP and CLI ---
    dual_cases = [
        ("token. key=DUMMY", None),
        ("token.值=DUMMY", None),
        ('upstream: token[0]. key={"message":"DUMMY"}', "upstream: [REDACTED]"),
        ("upstream: token[0].值=DUMMY", "upstream: [REDACTED]"),
        ('upstream: "token. 值 "=DUMMY', "upstream: [REDACTED]"),
        # Negative controls
        ("upstream: non-secret. key=keep_me", "upstream: non-secret. key=keep_me"),
        ("upstream: tokenCount.值=3", "upstream: tokenCount.值=3"),
        ("upstream: X-Cookie: keep_me", "upstream: X-Cookie: keep_me"),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r35_dot_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r35_dot_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r35-dot-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        assert "DUMMY" not in resp.text, f"HTTP leaked DUMMY for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        assert "DUMMY" not in cli_raw, f"CLI leaked DUMMY for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


    # --- P1-2: futu_refresh_inbox Alice vs alice independent fingerprints & incremental recovery ---
    op_dir = tmp_path / "r35_op_case"
    op_dir.mkdir()
    op_cfg = tmp_path / "r35_op_case.yaml"
    op_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {op_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, op_cfg, op_dir)
    op_db = op_dir / "mino_operation_state.sqlite3"
    with sqlite3.connect(op_db) as conn:
        conn.execute(
            """
            CREATE TABLE futu_refresh_inbox (
                account TEXT,
                request_id TEXT,
                state TEXT,
                attempt_count INTEGER,
                result_json TEXT,
                last_error TEXT,
                created_at TEXT,
                updated_at TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox
            (account, request_id, state, attempt_count, result_json, last_error, created_at, updated_at)
            VALUES
            ('Alice', 'r35-Alice', 'pending', 2, NULL, 'timeout', '2026-12-26T08:00:00Z', '2026-12-26T08:01:00Z'),
            ('alice', 'r35-alice', 'pending', 2, NULL, 'timeout', '2026-12-26T08:00:00Z', '2026-12-26T08:01:00Z')
            """
        )
        conn.execute(
            """
            CREATE TABLE nav_receipt_outbox (
                receipt_key TEXT,
                payload_json TEXT,
                status TEXT,
                attempt_count INTEGER,
                claimed_at TEXT,
                last_error TEXT,
                created_at TEXT,
                updated_at TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox
            (receipt_key, payload_json, status, attempt_count, claimed_at, last_error, created_at, updated_at)
            VALUES
            ('nav-1', ?, 'sent', 1, NULL, NULL, '2026-12-26T08:01:00Z', '2026-12-26T08:01:00Z')
            """,
            (
                json.dumps(
                    {
                        "nav_date": "2026-12-26",
                        "success": False,
                        "items": [
                            {"account": "Alice", "status": "failed", "success": False, "error": "boom-A"},
                            {"account": "alice", "status": "failed", "success": False, "error": "boom-a"},
                        ],
                    }
                ),
            ),
        )

    # Also seed compensation_tasks.jsonl with Alice + alice pending
    comp_log = op_dir / "compensation_tasks.jsonl"
    comp_log.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "task_id": "t-Alice",
                        "account": "Alice",
                        "status": "failed",
                        "error": "comp-A",
                        "created_at": "2026-12-26T08:00:00Z",
                        "updated_at": "2026-12-26T08:01:00Z",
                    }
                ),
                json.dumps(
                    {
                        "task_id": "t-alice",
                        "account": "alice",
                        "status": "failed",
                        "error": "comp-a",
                        "created_at": "2026-12-26T08:00:00Z",
                        "updated_at": "2026-12-26T08:01:00Z",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    app_op = create_app(service=PortfolioService())
    client_op = TestClient(app_op, client=("127.0.0.1", 50000))
    resp_init = client_op.get("/incidents")
    assert resp_init.status_code == 200
    body_init = resp_init.json()
    cursor_init = body_init["next_cursor"]

    for code in ("FUTU_REFRESH_FAILING", "DAILY_NAV_JOB_FAILED", "COMPENSATION_TASK_UNRESOLVED"):
        by_acc = {i["account"]: i for i in body_init["incidents"] if i["error_code"] == code}
        assert set(by_acc.keys()) == {"Alice", "alice"}, f"{code} merged Alice/alice: {by_acc}"
        assert by_acc["Alice"]["fingerprint"] != by_acc["alice"]["fingerprint"]
    # Lowercase `alice` fingerprint remains bit-for-bit identical to legacy case-insensitive hash
    refresh_alice_fp = next(
        i["fingerprint"]
        for i in body_init["incidents"]
        if i["error_code"] == "FUTU_REFRESH_FAILING" and i["account"] == "alice"
    )
    assert refresh_alice_fp == compute_incident_fingerprint(
        "futu_refresh", "FUTU_REFRESH_FAILING", "alice", case_sensitive_scope=False
    )

    # Recover ONLY `Alice` across all 3 sources; `alice` remains active
    with sqlite3.connect(op_db) as conn:
        conn.execute(
            """
            UPDATE futu_refresh_inbox
            SET state = 'completed',
                result_json = '{"success": true}',
                last_error = NULL,
                updated_at = '2026-12-26T08:05:00Z'
            WHERE account = 'Alice'
            """
        )
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox
            (receipt_key, payload_json, status, attempt_count, claimed_at, last_error, created_at, updated_at)
            VALUES
            ('nav-2', ?, 'sent', 1, NULL, NULL, '2026-12-26T08:05:00Z', '2026-12-26T08:05:00Z')
            """,
            (
                json.dumps(
                    {
                        "nav_date": "2026-12-26",
                        "success": True,
                        "items": [{"account": "Alice", "status": "ok", "success": True}],
                    }
                ),
            ),
        )
    with comp_log.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "task_id": "t-Alice",
                    "account": "Alice",
                    "status": "resolved",
                    "updated_at": "2026-12-26T08:05:00Z",
                }
            )
            + "\n"
        )

    resp_rec = client_op.get(
        "/incidents",
        params={"include_resolved": "true", "since": cursor_init},
    )
    assert resp_rec.status_code == 200
    rec_by_code = {i["error_code"]: i for i in resp_rec.json()["incidents"]}
    for code in ("FUTU_REFRESH_FAILING", "DAILY_NAV_JOB_FAILED", "COMPENSATION_TASK_UNRESOLVED"):
        assert code in rec_by_code, f"Missing resolved event for Alice in {code}"
        assert rec_by_code[code]["account"] == "Alice"
        assert rec_by_code[code]["state"] == "resolved"

    resp_still_active = client_op.get("/incidents")
    assert resp_still_active.status_code == 200
    for code in ("FUTU_REFRESH_FAILING", "DAILY_NAV_JOB_FAILED", "COMPENSATION_TASK_UNRESOLVED"):
        active_accs = [i["account"] for i in resp_still_active.json()["incidents"] if i["error_code"] == code]
        assert active_accs == ["alice"]

    # --- P2: contains_non_finite_float coverage ---
    assert contains_non_finite_float(float("nan")) is True
    assert contains_non_finite_float(float("inf")) is True
    assert contains_non_finite_float({"a": [1, float("-inf")]}) is True
    assert contains_non_finite_float({"a": [1, 2.5, "ok"]}) is False
    assert contains_non_finite_float(1.5) is False


def test_r36_uax31_combining_mark_paths_and_nav_explicit_global_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R36 regressions:
    - P1-1: Dot path segments follow UAX #31 identifier continue chars (`ch == '-' or ('a' + ch).isidentifier()`),
      covering combining marks (`token.e\\u0301=DUMMY`, `token.का=DUMMY`, `upstream: token[0].का={"message":"DUMMY"}`)
      across both GET /incidents and `mino admin audit cash-flow effects list --json`, while preserving
      negative controls (`non-secret.e\\u0301=keep_me`, `tokenCount.का=3`, `X-Cookie: keep_me`).
    - P1-2: `_collect_nav_receipt_outbox` folds global NAV (`("global",)`) separately from explicit
      account `global` (`("account", "global")`) and isolates reserved account names in fingerprints:
      failing account `global` followed by `alice` success (`status=completed, success=true`) leaves
      account `global` active with no spurious `resolved`, and subsequent `global` success recovers it cleanly.
    """
    from src.domain.incidents import compute_incident_fingerprint

    # --- P1-1: UAX #31 combining marks in dot paths on HTTP and CLI ---
    dual_cases = [
        ("token.e\u0301=DUMMY", None),
        ("token.\u0915\u093e=DUMMY", None),
        ('upstream: token[0].\u0915\u093e={"message":"DUMMY"}', "upstream: [REDACTED]"),
        ("upstream: token[0].e\u0301=DUMMY", "upstream: [REDACTED]"),
        # Negative controls
        ("upstream: non-secret.e\u0301=keep_me", "upstream: non-secret.e\u0301=keep_me"),
        ("upstream: tokenCount.\u0915\u093e=3", "upstream: tokenCount.\u0915\u093e=3"),
        ("upstream: X-Cookie: keep_me", "upstream: X-Cookie: keep_me"),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r36_uax_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r36_uax_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r36-uax-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        assert "DUMMY" not in resp.text, f"HTTP leaked DUMMY for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        assert "DUMMY" not in cli_raw, f"CLI leaked DUMMY for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


    # --- P1-2: Explicit account 'global' vs global NAV folding & fingerprint isolation ---
    nav_dir = tmp_path / "r36_nav_global"
    nav_dir.mkdir()
    nav_cfg = tmp_path / "r36_nav_global.yaml"
    nav_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {nav_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, nav_cfg, nav_dir)
    nav_db = nav_dir / "mino_operation_state.sqlite3"
    with sqlite3.connect(nav_db) as conn:
        conn.execute(
            """
            CREATE TABLE nav_receipt_outbox (
                receipt_key TEXT,
                payload_json TEXT,
                status TEXT,
                attempt_count INTEGER,
                claimed_at TEXT,
                last_error TEXT,
                created_at TEXT,
                updated_at TEXT
            )
            """
        )
        # 08:01Z: explicit account "global" fails
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox
            (receipt_key, payload_json, status, attempt_count, claimed_at, last_error, created_at, updated_at)
            VALUES
            ('nav-r1', ?, 'sent', 1, NULL, NULL, '2026-12-26T08:01:00Z', '2026-12-26T08:01:00Z')
            """,
            (
                json.dumps(
                    {
                        "date": "2026-12-26",
                        "success": False,
                        "items": [{"account": "global", "status": "failed", "success": False, "error": "acct-global-err"}],
                    }
                ),
            ),
        )
        # 08:05Z: unrelated account "alice" succeeds with top-level status=completed, success=true
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox
            (receipt_key, payload_json, status, attempt_count, claimed_at, last_error, created_at, updated_at)
            VALUES
            ('nav-r2', ?, 'sent', 1, NULL, NULL, '2026-12-26T08:05:00Z', '2026-12-26T08:05:00Z')
            """,
            (
                json.dumps(
                    {
                        "date": "2026-12-26",
                        "success": True,
                        "status": "completed",
                        "complete_account_scope": False,
                        "items": [{"account": "alice", "status": "written", "success": True}],
                    }
                ),
            ),
        )

    app_nav = create_app(service=PortfolioService())
    client_nav = TestClient(app_nav, client=("127.0.0.1", 50000))
    resp_mid = client_nav.get("/incidents", params={"include_resolved": "true"})
    assert resp_mid.status_code == 200
    body_mid = resp_mid.json()
    nav_mid = [i for i in body_mid["incidents"] if i["error_code"] == "DAILY_NAV_JOB_FAILED"]
    assert len(nav_mid) == 1
    assert nav_mid[0]["account"] == "global"
    assert nav_mid[0]["state"] == "active"
    # Fingerprint for explicit account "global" must NOT collide with global NAV fingerprint
    global_nav_fp = compute_incident_fingerprint(
        "daily_nav_job", "DAILY_NAV_JOB_FAILED", "global:2026-12-26", case_sensitive_scope=False
    )
    assert nav_mid[0]["fingerprint"] != global_nav_fp
    cursor_mid = body_mid["next_cursor"]

    # 08:10Z: explicit account "global" itself succeeds -> must now emit resolved with matching fingerprint
    with sqlite3.connect(nav_db) as conn:
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox
            (receipt_key, payload_json, status, attempt_count, claimed_at, last_error, created_at, updated_at)
            VALUES
            ('nav-r3', ?, 'sent', 1, NULL, NULL, '2026-12-26T08:10:00Z', '2026-12-26T08:10:00Z')
            """,
            (
                json.dumps(
                    {
                        "date": "2026-12-26",
                        "success": True,
                        "status": "completed",
                        "items": [{"account": "global", "status": "written", "success": True}],
                    }
                ),
            ),
        )

    resp_rec = client_nav.get(
        "/incidents",
        params={"include_resolved": "true", "since": cursor_mid},
    )
    assert resp_rec.status_code == 200
    nav_rec = [i for i in resp_rec.json()["incidents"] if i["error_code"] == "DAILY_NAV_JOB_FAILED"]
    assert len(nav_rec) == 1
    assert nav_rec[0]["account"] == "global"
    assert nav_rec[0]["state"] == "resolved"
    assert nav_rec[0]["fingerprint"] == nav_mid[0]["fingerprint"]


def test_r37_json_dotted_key_segments_and_zwnj_zwj_path_chars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R37 regressions:
    - P1-1: `_is_sensitive_json_key` evaluates every `.`-separated segment (taking base before `[`),
      blocking `{"headers.Authorization":{"message":"DUMMY"}}`, `{"error":"timeout","data.token":{...}}`,
      and `{"error":"timeout","a[0].token[1]":{...}}` while preserving `headers.X-Cookie` and `data.tokenCount`.
    - P1-2: `_is_path_segment_char` includes UAX #31 join controls `U+200C` (ZWNJ) and `U+200D` (ZWJ),
      redacting `token.क्\\u200dष=DUMMY`, `token.क्\\u200cष=DUMMY`, and
      `upstream: token[0].क्\\u200dष={"message":"DUMMY"}` while preserving negative controls.
    """
    dual_cases = [
        # P1-1: dotted JSON keys
        ('{"headers.Authorization":{"message":"DUMMY"}}', None),
        ('{"error":"timeout","data.token":{"message":"DUMMY"}}', "timeout"),
        ('{"error":"timeout","a[0].token[1]":{"message":"DUMMY"}}', "timeout"),
        ('{"headers.X-Cookie":{"message":"timeout"}}', "timeout"),
        ('{"data.tokenCount":{"message":"timeout"}}', "timeout"),
        # P1-2: ZWNJ / ZWJ join controls in dot path segments
        ("token.\u0915\u094d\u200d\u0937=DUMMY", None),
        ("token.\u0915\u094d\u200c\u0937=DUMMY", None),
        ('upstream: token[0].\u0915\u094d\u200d\u0937={"message":"DUMMY"}', "upstream: [REDACTED]"),
        # Negative controls
        ("upstream: non-secret.\u0915\u094d\u200d\u0937=keep_me", "upstream: non-secret.\u0915\u094d\u200d\u0937=keep_me"),
        ("upstream: tokenCount.\u0915\u094d\u200d\u0937=3", "upstream: tokenCount.\u0915\u094d\u200d\u0937=3"),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r37_dual_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r37_dual_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r37-dual-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        assert "DUMMY" not in resp.text, f"HTTP leaked DUMMY for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        assert "DUMMY" not in cli_raw, f"CLI leaked DUMMY for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason



def test_r38_named_subscript_and_any_segment_sensitive_paths_with_linear_perf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R38 regressions:
    - P1-1: Structured JSON keys extract all base, dot, and unquoted bracket-name segments
      (`{"data[token]":{"message":"DUMMY"}}`, `{"error":"timeout","data['Authorization']":{...}}`,
      `{"error":"timeout","a[0].b[\"secret\"]":{...}}`) and block any sensitive segment while
      preserving numeric indices & negative controls (`data[0]`, `headers[X-Cookie]`, `data[tokenCount]`).
    - P1-2: Plaintext KV and embedded JSON preprocessing evaluate all segments of bounded paths
      (`"data.token"=DUMMY`, `headers[Authorization]=DUMMY`, `headers["Authorization"]=DUMMY`,
      `upstream: headers["Authorization"]={"message":"DUMMY"}`), preserve all negative controls
      (`headers[X-Cookie]=keep_me`, `headers["X-Cookie"]=keep_me`, `data.tokenCount=3`,
      `"data.non-secret"=keep_me`, `data[0]=123`), and remain strictly O(N) on `"a."*(n//2)` and
      `"a[0]"*(n//4)`.
    """
    import time

    dual_cases = [
        # P1-1: JSON named subscripts
        ('{"data[token]":{"message":"DUMMY"}}', None),
        ('{"error":"timeout","data[token]":{"message":"DUMMY"}}', "timeout"),
        ('''{"error":"timeout","data['Authorization']":{"message":"DUMMY"}}''', "timeout"),
        ('{"error":"timeout","a[0].b[\\"secret\\"]":{"message":"DUMMY"}}', "timeout"),
        ('{"data[0]":{"message":"timeout"}}', "timeout"),
        ('{"headers[X-Cookie]":{"message":"timeout"}}', "timeout"),
        ('{"data[tokenCount]":{"message":"timeout"}}', "timeout"),
        # P1-2: Plaintext KV any-segment sensitive paths
        ('"data.token"=DUMMY', None),
        ("headers[Authorization]=DUMMY", None),
        ('headers["Authorization"]=DUMMY', None),
        ('upstream: headers["Authorization"]={"message":"DUMMY"}', "upstream: [REDACTED]"),
        ('upstream: "data.token"=DUMMY', "upstream: [REDACTED]"),
        # Negative controls
        ("upstream: headers[X-Cookie]=keep_me", "upstream: headers[X-Cookie]=keep_me"),
        ('upstream: headers["X-Cookie"]=keep_me', 'upstream: headers["X-Cookie"]=keep_me'),
        ("upstream: data.tokenCount=3", "upstream: data.tokenCount=3"),
        ('upstream: "data.non-secret"=keep_me', 'upstream: "data.non-secret"=keep_me'),
        ("upstream: data[0]=123", "upstream: data[0]=123"),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r38_dual_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r38_dual_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r38-dual-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        assert "DUMMY" not in resp.text, f"HTTP leaked DUMMY for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        assert "DUMMY" not in cli_raw, f"CLI leaked DUMMY for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


    # 1K -> 16K O(N) linear benchmark on dotted & subscripted non-assignment chains
    for pattern_fn in (
        lambda n: "a." * (n // 2),
        lambda n: "a[0]" * (n // 4),
    ):
        t0 = time.perf_counter()
        sanitize_error_reason(pattern_fn(1024))
        t1k = time.perf_counter() - t0
        t0 = time.perf_counter()
        sanitize_error_reason(pattern_fn(16384))
        t16k = time.perf_counter() - t0
        assert t16k < 0.2, f"16K path scan too slow: {t16k:.4f}s (1K={t1k:.4f}s)"


def test_r39_key_path_token_re_unicode_roots_and_escaped_subscript_quotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R39 regressions:
    - P1-1: Unified `_KEY_PATH_TOKEN_RE` covers quoted dot paths (`data."token"`) and nested
      subscripts (`data[token[0]]`) in structured JSON keys while preserving negative controls.
    - P1-2: Plaintext KV and embedded JSON preprocessing support Unicode root identifiers
      (`数据[token]=DUMMY`, `数据["Authorization"]=DUMMY`, `upstream: 数据["Authorization"]={"message":"DUMMY"}`)
      and preserve `数据[0]=123`, `数据[X-Cookie]=keep_me`, with O(N) linear performance on `"数据."*(n//3)`.
    - P2-1: Paired backslash-escaped quotes inside subscripts (`headers[\\"Authorization\\"]=DUMMY`,
      `headers[\\"X-Cookie\\"]=keep_me`) are scanned and preserved consistently.
    """
    import time

    dual_cases = [
        # P1-1: JSON quoted dot path & nested subscript
        ('{"error":"timeout","data.\\"token\\"":{"message":"DUMMY"}}', "timeout"),
        ('{"error":"timeout","data[token[0]]":{"message":"DUMMY"}}', "timeout"),
        ('{"data[0]":{"message":"timeout"}}', "timeout"),
        ('{"headers[X-Cookie]":{"message":"timeout"}}', "timeout"),
        ('{"headers.X-Cookie":{"message":"timeout"}}', "timeout"),
        ('{"data[tokenCount]":{"message":"timeout"}}', "timeout"),
        ('{"non-secret[0].key":{"message":"timeout"}}', "timeout"),
        # P1-2: Unicode root identifiers
        ("数据[token]=DUMMY", None),
        ('数据["Authorization"]=DUMMY', None),
        ('upstream: 数据["Authorization"]={"message":"DUMMY"}', "upstream: [REDACTED]"),
        ('upstream: data."token"=DUMMY', "upstream: [REDACTED]"),
        ("upstream: 数据[0]=123", "upstream: 数据[0]=123"),
        ("upstream: 数据[X-Cookie]=keep_me", "upstream: 数据[X-Cookie]=keep_me"),
        ('upstream: 数据["X-Cookie"]=keep_me', 'upstream: 数据["X-Cookie"]=keep_me'),
        # P2-1: Backslash-escaped quotes inside subscripts
        (r'headers[\"Authorization\"]=DUMMY', None),
        (r'upstream: headers[\"Authorization\"]=DUMMY', "upstream: [REDACTED]"),
        (r'headers[\"X-Cookie\"]=keep_me', r'headers[\"X-Cookie\"]=keep_me'),
        (r'upstream: headers[\"X-Cookie\"]=keep_me', r'upstream: headers[\"X-Cookie\"]=keep_me'),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r39_dual_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r39_dual_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r39-dual-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        assert "DUMMY" not in resp.text, f"HTTP leaked DUMMY for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        assert "DUMMY" not in cli_raw, f"CLI leaked DUMMY for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


    # 1K -> 16K O(N) linear benchmark on Unicode dotted chain
    for pattern_fn in (lambda n: "数据." * (n // 3),):
        t0 = time.perf_counter()
        sanitize_error_reason(pattern_fn(1024))
        t1k = time.perf_counter() - t0
        t0 = time.perf_counter()
        sanitize_error_reason(pattern_fn(16384))
        t16k = time.perf_counter() - t0
        assert t16k < 0.2, f"16K Unicode path scan too slow: {t16k:.4f}s (1K={t1k:.4f}s)"


def test_r40_underscore_root_paths_and_quoted_or_subscripted_financial_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R40 regressions:
    - P1-1: Non-alphabetic underscore/digit roots (`_`, `_1`) followed by sensitive subscripts
      (`_[token]=DUMMY`, `_["Authorization"]=DUMMY`, `_1[token]=DUMMY`,
      `upstream: _["Authorization"]={"message":"DUMMY"}`) redact cleanly across both
      GET /incidents and `mino admin audit cash-flow effects list --json`, while `_["X-Cookie"]=keep_me`
      is preserved verbatim.
    - P1-2: Financial keys reuse `path_tokens` so quoted and subscripted financial assignments
      (`"amount"=123.45`, `upstream: 'balance': 123.45`, `数据["balance"]=123.45`) redact numeric
      values while non-numeric diagnostics (`price=unavailable`, `数据["price"]=unavailable`) stay intact.
    """
    dual_cases = [
        # P1-1: underscore / underscore+digit roots with sensitive subscripts
        ("_[token]=DUMMY", None),
        ('_["Authorization"]=DUMMY', None),
        ("_1[token]=DUMMY", None),
        ('upstream: _["Authorization"]={"message":"DUMMY"}', "upstream: [REDACTED]"),
        ('_["X-Cookie"]=keep_me', '_["X-Cookie"]=keep_me'),
        # P1-2: quoted & subscripted financial keys
        ('"amount"=123.45', None),
        ("upstream: 'balance': 123.45", "upstream: [REDACTED]"),
        ('数据["balance"]=123.45', None),
        ("price=unavailable", "price=unavailable"),
        ('数据["price"]=unavailable', '数据["price"]=unavailable'),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r40_dual_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r40_dual_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r40-dual-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        assert "DUMMY" not in resp.text, f"HTTP leaked DUMMY for {raw_err!r}: {resp.text}"
        assert "123.45" not in resp.text, f"HTTP leaked 123.45 for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        assert "DUMMY" not in cli_raw, f"CLI leaked DUMMY for {raw_err!r}: {cli_raw}"
        assert "123.45" not in cli_raw, f"CLI leaked 123.45 for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason



def test_r41_unicode_termination_spaced_financial_subscripts_and_numeric_formats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R41 regressions:
    - P1-3: Non-identifier Unicode `isalpha()` characters (e.g. `\\u037a`, `\\u037a=x`, and every
      BMP `ch.isalpha() and not ch.isidentifier()` codepoint) terminate immediately without hanging.
    - P1-1: Embedded JSON preprocessing protects financial KV subscripts even with spaces after the
      root (`a ["balance"]=123.45` -> None, `a ["price"]=unavailable` preserved, and trailing JSON
      after a financial assignment is still filtered).
    - P1-2: Financial value regex covers quoted spaces (`" 123.45"`), fullwidth yen `￥` (`\\uffe5`),
      leading-dot decimals (`.45`), and scientific notation (`1.2e5`).
    """
    # --- P1-3: Fast termination on \u037a and all BMP non-identifier isalpha() characters ---
    assert sanitize_error_reason("\u037a") == "\u037a"
    assert sanitize_error_reason("\u037a=x") == "\u037a=x"
    assert sanitize_error_reason("\u037a token=DUMMY") == "\u037a [REDACTED]"
    special_alpha = [chr(cp) for cp in range(0x10000) if chr(cp).isalpha() and not chr(cp).isidentifier()]
    assert "\u037a" in special_alpha
    for ch in special_alpha:
        assert sanitize_error_reason(ch) is not None
        assert sanitize_error_reason(f"{ch}=x") is not None

    # --- P1-1 & P1-2: Spaced financial subscripts & extended financial number formats ---
    dual_cases = [
        # P1-1: spaced financial subscripts + trailing JSON filtering
        ('a ["balance"]=123.45', None),
        ('a ["price"]=unavailable', 'a ["price"]=unavailable'),
        ('a ["balance"]=123.45; {"error":"timeout","token":{"message":"DUMMY"}}', "[REDACTED]; timeout"),
        # P1-2: quoted whitespace, fullwidth yen, leading-dot decimal, scientific notation
        ('a["balance"]=" 123.45"', None),
        ('a["balance"]=\uffe5123.45', None),
        ('a["balance"]=.45', None),
        ('a["balance"]=1.2e5', None),
        ('upstream: a["balance"]=-.45e+3', "upstream: [REDACTED]"),
        # Negative controls
        ("price=unavailable", "price=unavailable"),
        ('a["price"]=unavailable', 'a["price"]=unavailable'),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r41_dual_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r41_dual_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r41-dual-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        http_scrubbed = re.sub(
            r"sha256:[0-9a-f]{32}|v1:[A-Za-z0-9_-]+|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z",
            "",
            resp.text,
        )
        for forbidden in ("DUMMY", "123.45", ".45", "1.2e5", "e5"):
            assert forbidden not in http_scrubbed, f"HTTP leaked {forbidden!r} for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        cli_scrubbed = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", "", cli_raw)
        for forbidden in ("DUMMY", "123.45", ".45", "1.2e5", "e5"):
            assert forbidden not in cli_scrubbed, f"CLI leaked {forbidden!r} for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason



def test_r42_standalone_bracket_paths_and_currency_code_scientific_amounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R42 regressions:
    - P1-1: Standalone `[` key paths after non-identifier prefixes (`get()["token"]=DUMMY`,
      `\\u037a ["balance"]=123.45`, `get()["token"]={"message":"DUMMY"}`) redact cleanly across
      both GET /incidents and `mino admin audit cash-flow effects list --json`, while
      `get()["price"]=unavailable` stays intact.
    - P1-2: Financial KV regex and standalone currency scanner share leading-dot decimals,
      scientific notation, and currency code prefixes/suffixes (`a["balance"]=CNY 1.2e5`,
      `a ["balance"]=USD .45`, `upstream: CNY .45`, `upstream: 1.2e5 USD`, `upstream: .45 USD`).
    - P2-1: Whole-payload leak assertions strip dynamic RFC3339 timestamps & hash tokens so
      wall-clock milliseconds (e.g. `.45xxxx`) never cause flaky false positives.
    """
    dual_cases = [
        # P1-1: standalone `[` paths after non-identifier prefixes
        ('get()["token"]=DUMMY', "get()[REDACTED]"),
        ('\u037a ["balance"]=123.45', "\u037a [REDACTED]"),
        ('get()["token"]={"message":"DUMMY"}', "get()[REDACTED]"),
        ('get()["price"]=unavailable', 'get()["price"]=unavailable'),
        # P1-2: currency code prefixes/suffixes + leading-dot + scientific notation
        ('a["balance"]=CNY 1.2e5', None),
        ('a ["balance"]=USD .45', None),
        ('a["balance"]=" 1.2e5 USD "', None),
        ("upstream: CNY .45", "upstream: [REDACTED]"),
        ("upstream: 1.2e5 USD", "upstream: [REDACTED]"),
        ("upstream: .45 USD", "upstream: [REDACTED]"),
        # Negative controls
        ("price=unavailable", "price=unavailable"),
        ('a["price"]=unavailable', 'a["price"]=unavailable'),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r42_dual_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r42_dual_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r42-dual-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        http_scrubbed = re.sub(
            r"sha256:[0-9a-f]{32}|v1:[A-Za-z0-9_-]+|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z",
            "",
            resp.text,
        )
        for forbidden in ("DUMMY", "123.45", ".45", "1.2e5", "e5"):
            assert forbidden not in http_scrubbed, f"HTTP leaked {forbidden!r} for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        cli_scrubbed = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", "", cli_raw)
        for forbidden in ("DUMMY", "123.45", ".45", "1.2e5", "e5"):
            assert forbidden not in cli_scrubbed, f"CLI leaked {forbidden!r} for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


def test_r43_numeric_prefix_subscripts_trailing_dot_sci_quoted_financial_and_launcher_default_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R43 regressions:
    - P1-1: Numeric-prefixed bracket key paths (`0["token"]=DUMMY`, `0["token"]={"message":"DUMMY"}`,
      `row 0["balance"]=123.45`) redact cleanly across HTTP + CLI while `0["price"]=unavailable`
      and `0["non-secret"]=keep_me` stay intact.
    - P1-2: Trailing-dot scientific notation (`1.e+05`, `1.e5`) is redacted in both standalone
      currency amounts and financial KV values without swallowing trailing sentence periods
      (`upstream: USD 100. retry later`).
    - P1-3: Quoted financial values with unit suffixes or truncated closing quotes
      (`a["balance"]=" 1.2e5`, `a["balance"]="123.45元"`, `a["balance"]="123.45元", retry later`)
      redact cleanly while `price=unavailable` and `a["price"]="unavailable"` remain intact.
    - P1-5: Launcher's `MINO_DEFAULT_DATA_DIR` provides a low-priority fallback data directory
      without triggering the `feishu` -> `sqlite` auto-switch when stale `portfolio.sqlite3` exists.
    """
    from argparse import Namespace
    from src import config as app_config
    from src.cli.runtime import apply_runtime_env_overrides, has_client_storage_env_override

    dual_cases = [
        # P1-1: numeric-prefixed bracket key paths
        ('0["token"]=DUMMY', "0[REDACTED]"),
        ('0["token"]={"message":"DUMMY"}', "0[REDACTED]"),
        ('row 0["balance"]=123.45', "row 0[REDACTED]"),
        ('0["price"]=unavailable', '0["price"]=unavailable'),
        ('0["non-secret"]=keep_me', '0["non-secret"]=keep_me'),
        # P1-2: trailing-dot scientific notation & sentence-ending period guard
        ("upstream: 1.e+05 USD", "upstream: [REDACTED]"),
        ("upstream: USD 1.e+05", "upstream: [REDACTED]"),
        ('a["balance"]="1.e5"', None),
        ("upstream: USD 100. retry later", "upstream: [REDACTED]. retry later"),
        # P1-3: unclosed quoted numeric financial values & quoted values with unit suffixes
        ('a["balance"]=" 1.2e5', None),
        ('a["balance"]="123.45元"', None),
        ('a["balance"]="123.45元", retry later', "[REDACTED], retry later"),
        # Negative controls
        ("price=unavailable", "price=unavailable"),
        ('a["price"]="unavailable"', 'a["price"]="unavailable"'),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r43_dual_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r43_dual_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r43-dual-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        http_scrubbed = re.sub(
            r"sha256:[0-9a-f]{32}|v1:[A-Za-z0-9_-]+|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z",
            "",
            resp.text,
        )
        for forbidden in ("DUMMY", "123.45", "1.2e5", "1.e+05", "1.e5", "100."):
            assert forbidden not in http_scrubbed, f"HTTP leaked {forbidden!r} for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        cli_scrubbed = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", "", cli_raw)
        for forbidden in ("DUMMY", "123.45", "1.2e5", "1.e+05", "1.e5", "100."):
            assert forbidden not in cli_scrubbed, f"CLI leaked {forbidden!r} for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason

    # P1-5: Feishu backend + stale portfolio.sqlite3 + launcher MINO_DEFAULT_DATA_DIR must stay on feishu
    feishu_data = tmp_path / "feishu_data"
    feishu_data.mkdir()
    (feishu_data / "portfolio.sqlite3").write_bytes(b"")  # stale sqlite file
    feishu_cfg = tmp_path / "feishu_cfg.yaml"
    feishu_cfg.write_text(
        f"storage:\n  backend: feishu\ndata:\n  dir: {feishu_data}\n",
        encoding="utf-8",
    )
    for var in (
        "MINO_DATA_DIR",
        "PM_DATA_DIR",
        "MINO_DEFAULT_DATA_DIR",
        "MINO_STORAGE_BACKEND",
        "PM_STORAGE_BACKEND",
        "MINO_SQLITE_DB_PATH",
        "PM_SQLITE_DB_PATH",
        "MINO_CASH_FLOW_EFFECTS_DB_PATH",
        "PM_CASH_FLOW_EFFECTS_DB_PATH",
        "MINO_OPERATION_STATE_DB_PATH",
        "PM_OPERATION_STATE_DB_PATH",
        "PORTFOLIO_CONFIG_FILE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MINO_CONFIG_FILE", str(feishu_cfg))
    monkeypatch.setenv("MINO_DEFAULT_DATA_DIR", str(feishu_data))
    app_config.reload_config()

    apply_runtime_env_overrides(Namespace())
    assert app_config.get_storage_backend() == "feishu"
    assert app_config.peek_data_dir().resolve() == feishu_data.resolve()
    assert has_client_storage_env_override() is False

    # Precedence check: YAML data.dir wins over MINO_DEFAULT_DATA_DIR, and MINO_DEFAULT_DATA_DIR wins over ~/.mino/data
    fallback_dir = tmp_path / "fallback_data"
    fallback_dir.mkdir()
    monkeypatch.setenv("MINO_DEFAULT_DATA_DIR", str(fallback_dir))
    assert app_config.peek_data_dir().resolve() == feishu_data.resolve()

    no_dir_cfg = tmp_path / "no_dir_cfg.yaml"
    no_dir_cfg.write_text("storage:\n  backend: sqlite\n", encoding="utf-8")
    monkeypatch.setenv("MINO_CONFIG_FILE", str(no_dir_cfg))
    app_config.reload_config()
    assert app_config.peek_data_dir().resolve() == fallback_dir.resolve()

    # Explicit MINO_DATA_DIR still auto-switches feishu -> sqlite when portfolio.sqlite3 exists
    monkeypatch.setenv("MINO_CONFIG_FILE", str(feishu_cfg))
    monkeypatch.setenv("MINO_DATA_DIR", str(feishu_data))
    app_config.reload_config()
    prev = apply_runtime_env_overrides(Namespace())
    try:
        assert app_config.get_storage_backend() == "sqlite"
    finally:
        for k, v in prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        app_config.reload_config()


def test_r44_escaped_subscript_keys_unicode_minus_spaced_sign_and_narrow_space_grouping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R44 regressions:
    - P1-2: Escaped Unicode literals inside bounded key paths / subscripts (`0["\\u0074oken"]=DUMMY`,
      `0["\\u0074oken"]={"message":"DUMMY"}`, `0['\\u0074oken']=DUMMY`, `"\\u0074oken"=DUMMY`,
      `0["\\u0062alance"]=123.45`) decode before sensitivity matching across both GET /incidents
      and `mino admin audit cash-flow effects list --json`, while preserving `0["non-secret"]=keep_me`.
    - P1-3: Financial KV and standalone currency scanners handle Unicode minus U+2212 (`−`),
      optional horizontal space after sign (`USD - 1.e+05`), and 3-digit space/U+202F grouping
      (`USD 1\\u202f234.56`), without swallowing ordinary spaces (`USD 100 20`), trailing sentence
      periods (`USD 100. retry later`), date-adjacent amounts (`2026-12-26 100 USD`), or `unavailable`.
    """
    dual_cases = [
        # P1-2: escaped quoted keys / subscripts
        (r'0["\u0074oken"]=DUMMY', "0[REDACTED]"),
        (r'0["\u0074oken"]={"message":"DUMMY"}', "0[REDACTED]"),
        (r"0['\u0074oken']=DUMMY", "0[REDACTED]"),
        (r'"\u0074oken"=DUMMY', None),
        (r'0["\u0062alance"]=123.45', "0[REDACTED]"),
        ('0["non-secret"]=keep_me', '0["non-secret"]=keep_me'),
        # P1-3: Unicode minus, space after sign, and 3-digit grouping (incl. U+202F narrow space)
        ('a["balance"]="\u22121.e+05元"', None),
        ("upstream: USD \u22121.e+05", "upstream: [REDACTED]"),
        ("upstream: USD - 1.e+05", "upstream: [REDACTED]"),
        ("upstream: USD 1\u202f234.56", "upstream: [REDACTED]"),
        ("upstream: \u2212 1\u202f234.56 USD", "upstream: [REDACTED]"),
        ("upstream: USD 100 20", "upstream: [REDACTED] 20"),
        ("2026-12-26 100 USD", "2026-12-26 [REDACTED]"),
        ("upstream: USD 100. retry later", "upstream: [REDACTED]. retry later"),
        ("price=unavailable", "price=unavailable"),
        ('a["price"]="unavailable"', 'a["price"]="unavailable"'),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r44_dual_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r44_dual_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r44-dual-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        http_scrubbed = re.sub(
            r"sha256:[0-9a-f]{32}|v1:[A-Za-z0-9_-]+|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z",
            "",
            resp.text,
        )
        for forbidden in ("DUMMY", "123.45", "1.e+05", "234.56", "100."):
            assert forbidden not in http_scrubbed, f"HTTP leaked {forbidden!r} for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        cli_scrubbed = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", "", cli_raw)
        for forbidden in ("DUMMY", "123.45", "1.e+05", "234.56", "100."):
            assert forbidden not in cli_scrubbed, f"CLI leaked {forbidden!r} for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


def test_r45_sandwiched_currency_accounting_parens_phone_order_and_fullwidth_digits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R45 regressions:
    - P1-1: Currency code sandwiched between left & right numbers (`HTTP 500 USD −1.e+05`,
      `HTTP 500 USD 1\\u202f234.56`, `HTTP 500 USD (1,234.56)`) consumes the right-side amount too,
      while `upstream: USD 100 20` keeps `20`.
    - P1-3: Accounting parenthesized negative amounts (`a["balance"]="(123.45)"`,
      `upstream: USD (1,234.56)`, `upstream: (1,234.56) USD`, `upstream: ($123.45)`) redact cleanly,
      while `price=unavailable` and `a["price"]="(unavailable)"` remain intact.
    - P2-2: Currency amount redaction runs before phone redaction so `upstream: USD 13800138000.25`
      becomes `"upstream: [REDACTED]"` while standalone `call 13800138000` still redacts to `"call [REDACTED]"`.
    - P2-3: Currency & numeric scanning supports Unicode decimal digits (`upstream: USD １２３.４５`).
    """
    dual_cases = [
        # P1-1: currency code sandwiched between numbers
        ("HTTP 500 USD \u22121.e+05", "HTTP [REDACTED]"),
        ("HTTP 500 USD 1\u202f234.56", "HTTP [REDACTED]"),
        ("HTTP 500 USD (1,234.56)", "HTTP [REDACTED]"),
        ("upstream: USD 100 20", "upstream: [REDACTED] 20"),
        # P1-3: accounting parenthesized negative amounts
        ('a["balance"]="(123.45)"', None),
        ('a["balance"]=(123.45)', None),
        ("upstream: USD (1,234.56)", "upstream: [REDACTED]"),
        ("upstream: (1,234.56) USD", "upstream: [REDACTED]"),
        ("upstream: ($123.45)", "upstream: [REDACTED]"),
        # P2-2: currency before phone redaction
        ("upstream: USD 13800138000.25", "upstream: [REDACTED]"),
        ("call 13800138000", "call [REDACTED]"),
        # P2-3: Unicode decimal digits (fullwidth)
        ("upstream: USD \uff11\uff12\uff13.\uff14\uff15", "upstream: [REDACTED]"),
        # Negative controls
        ("upstream: USD 100. retry later", "upstream: [REDACTED]. retry later"),
        ("price=unavailable", "price=unavailable"),
        ('a["price"]="(unavailable)"', 'a["price"]="(unavailable)"'),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r45_dual_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r45_dual_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r45-dual-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        http_scrubbed = re.sub(
            r"sha256:[0-9a-f]{32}|v1:[A-Za-z0-9_-]+|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z",
            "",
            resp.text,
        )
        for forbidden in (
            "1.e+05",
            "234.56",
            "123.45",
            "13800138000",
            ".25",
            "\uff11\uff12\uff13",
            "\uff14\uff15",
            "100.",
        ):
            assert forbidden not in http_scrubbed, f"HTTP leaked {forbidden!r} for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        cli_scrubbed = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", "", cli_raw)
        for forbidden in (
            "1.e+05",
            "234.56",
            "123.45",
            "13800138000",
            ".25",
            "\uff11\uff12\uff13",
            "\uff14\uff15",
            "100.",
        ):
            assert forbidden not in cli_scrubbed, f"CLI leaked {forbidden!r} for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


def test_r46_financial_kv_following_amount_fullwidth_punct_overlap_phone_and_kmb_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R46 regressions:
    - P1-1: Financial KV ending in a currency code consumes a following amount (`price=500 USD (1,234.56)`,
      `balance=500 USD 13800138000.25`, `price=500 USD −1.e+05`), while `USD 100 20` keeps `20`.
    - P1-2: Fullwidth decimal `．`, comma `，`, and parens `（`/`）` (`upstream: １２３．４５ USD`,
      `upstream: ￥１，２３４．５６`, `a["balance"]="（123.45）"`) redact cleanly while preserving
      `price=unavailable` and `a["price"]="（unavailable）"`.
    - P2-1: Overlapping currency-amount and phone-number spans merge cleanly in O(N)
      (`USD 100 138 0013 8000` -> None, `call 138 0013 8000 USD 100` -> `"call [REDACTED]"`,
      `upstream: USD 13800138000.25` -> `"upstream: [REDACTED]"`).
    - P2-3: Word-bounded K/M/B magnitude suffixes (`upstream: USD 1.23M`, `upstream: USD 500K`,
      `upstream: USD 2.5B`, `balance=1.23M`) redact cleanly without affecting ordinary words.
    """
    dual_cases = [
        # P1-1: financial KV ending with currency code + following amount
        ("price=500 USD (1,234.56)", None),
        ("balance=500 USD 13800138000.25", None),
        ("price=500 USD \u22121.e+05", None),
        ("upstream: USD 100 20", "upstream: [REDACTED] 20"),
        # P1-2: fullwidth decimal/comma/parens
        ("upstream: \uff11\uff12\uff13\uff0e\uff14\uff15 USD", "upstream: [REDACTED]"),
        ("upstream: \uffe5\uff11\uff0c\uff12\uff13\uff14\uff0e\uff15\uff16", "upstream: [REDACTED]"),
        ('a["balance"]="\uff08123.45\uff09"', None),
        # P2-1: overlapping currency + segmented phone spans
        ("USD 100 138 0013 8000", None),
        ("call 138 0013 8000 USD 100", "call [REDACTED]"),
        ("upstream: USD 13800138000.25", "upstream: [REDACTED]"),
        ("call 138 0013 8000", "call [REDACTED]"),
        # P2-3: K/M/B magnitude suffixes
        ("upstream: USD 1.23M", "upstream: [REDACTED]"),
        ("upstream: USD 500K", "upstream: [REDACTED]"),
        ("upstream: USD 2.5B", "upstream: [REDACTED]"),
        ("balance=1.23M", None),
        # Negative controls
        ("upstream: USD 100. retry later", "upstream: [REDACTED]. retry later"),
        ("price=unavailable", "price=unavailable"),
        ('a["price"]="\uff08unavailable\uff09"', 'a["price"]="\uff08unavailable\uff09"'),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r46_dual_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r46_dual_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r46-dual-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        http_scrubbed = re.sub(
            r"sha256:[0-9a-f]{32}|v1:[A-Za-z0-9_-]+|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z",
            "",
            resp.text,
        )
        for forbidden in (
            "1,234.56",
            "13800138000",
            ".25",
            "1.e+05",
            "\uff11\uff12\uff13",
            "\uff12\uff13\uff14",
            "123.45",
            "0013",
            "8000",
            "1.23M",
            "500K",
            "2.5B",
        ):
            assert forbidden not in http_scrubbed, f"HTTP leaked {forbidden!r} for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        cli_scrubbed = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", "", cli_raw)
        for forbidden in (
            "1,234.56",
            "13800138000",
            ".25",
            "1.e+05",
            "\uff11\uff12\uff13",
            "\uff12\uff13\uff14",
            "123.45",
            "0013",
            "8000",
            "1.23M",
            "500K",
            "2.5B",
        ):
            assert forbidden not in cli_scrubbed, f"CLI leaked {forbidden!r} for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


def test_r47_tight_currency_suffix_and_financial_kv_phone_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R47 regressions:
    - P1-1: Financial KV with no space before trailing currency code (`price=500USD (1,234.56)`)
      still scans and consumes the following amount cleanly across both HTTP and CLI.
    - P1-2: Financial KV spans overlapping space- or hyphen-segmented phone numbers
      (`price=500 USD 138 0013 8000`, `price=USD 138 0013 8000`, `price=USD 138-0013-8000`)
      extend through the complete phone number without leaving trailing digits, while
      `upstream: USD 100 20` and ordinary diagnostics stay intact.
    """
    dual_cases = [
        ("price=500USD (1,234.56)", None),
        ("price=500 USD 138 0013 8000", None),
        ("price=USD 138 0013 8000", None),
        ("price=USD 138-0013-8000", None),
        ("price=100 call 138 0013 8000", "[REDACTED] call [REDACTED]"),
        ("upstream: USD 100 20", "upstream: [REDACTED] 20"),
        ("price=unavailable", "price=unavailable"),
    ]

    for idx, (raw_err, expected_reason) in enumerate(dual_cases):
        case_dir = tmp_path / f"r47_dual_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r47_dual_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r47-dual-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        http_scrubbed = re.sub(
            r"sha256:[0-9a-f]{32}|v1:[A-Za-z0-9_-]+|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z",
            "",
            resp.text,
        )
        for forbidden in ("1,234.56", "0013", "8000", "500USD"):
            assert forbidden not in http_scrubbed, f"HTTP leaked {forbidden!r} for {raw_err!r}: {resp.text}"
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        cli_scrubbed = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", "", cli_raw)
        for forbidden in ("1,234.56", "0013", "8000", "500USD"):
            assert forbidden not in cli_scrubbed, f"CLI leaked {forbidden!r} for {raw_err!r}: {cli_raw}"
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason


def test_r48_phone_cjk_currency_bounds_nav_code_switch_and_default_data_dir_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R48 regressions:
    - P1-1: `_PHONE_RE` uses ASCII identifier / 3-letter currency boundaries so CJK-adjacent
      and currency-tight phone numbers (`price=USD138-0013-8000`, `price=USD 138 0013 8000失败`,
      `price=100 联系13800138000`) redact across HTTP + CLI while ASCII identifiers
      (`abc13800138000`, `id_13800138000`, `myusd13800138000`) remain intact.
    - P1-2: Daily NAV fault code switch (`BLOCKED` @ 08:00 -> `FAILED` @ 08:10 -> `written` @ 08:20)
      maintains independent `first_seen_at` per fault code and explicitly closes `BLOCKED` @ 08:10
      and `FAILED` @ 08:20 across incremental cursor queries.
    - P2-1: `READBACK_REQUIRES_SAME_INSTANCE_ENV` compares `MINO_DATA_DIR` against
      `YAML -> MINO_DEFAULT_DATA_DIR -> HOME`, avoiding false warnings when `MINO_DATA_DIR` equals
      `MINO_DEFAULT_DATA_DIR` while still warning on genuine path divergence.
    """
    from src import config as app_config

    # P1-1: dual HTTP + CLI phone boundary checks
    phone_cases = [
        ("price=USD138-0013-8000", None),
        ("price=USD 138 0013 8000失败", "[REDACTED]失败"),
        ("price=100 联系13800138000", "[REDACTED] 联系[REDACTED]"),
        ("abc13800138000", "abc13800138000"),
        ("id_13800138000", "id_13800138000"),
        ("myusd13800138000", "myusd13800138000"),
    ]
    for idx, (raw_err, expected_reason) in enumerate(phone_cases):
        case_dir = tmp_path / f"r48_phone_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r48_phone_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r48-phone-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason
        if idx < 3:
            http_scrubbed = re.sub(
                r"sha256:[0-9a-f]{32}|v1:[A-Za-z0-9_-]+|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z",
                "",
                resp.text,
            )
            for forbidden in ("0013", "8000", "13800138000"):
                assert forbidden not in http_scrubbed, f"HTTP leaked {forbidden!r}: {resp.text}"

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason
        if idx < 3:
            cli_scrubbed = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", "", cli_raw)
            for forbidden in ("0013", "8000", "13800138000"):
                assert forbidden not in cli_scrubbed, f"CLI leaked {forbidden!r}: {cli_raw}"

    # P1-2: NAV code switch (BLOCKED @ 08:00 -> FAILED @ 08:10 -> written @ 08:20) with cursors
    nav_dir = tmp_path / "r48_nav_switch"
    nav_dir.mkdir()
    nav_cfg = tmp_path / "r48_nav_switch.yaml"
    nav_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {nav_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, nav_cfg, nav_dir)
    op_db = nav_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_db, data_dir=nav_dir)

    def _insert_nav_receipt(rkey: str, ts_iso: str, item_status: str, item_success: bool) -> None:
        payload = json.dumps({
            "date": "2026-12-26",
            "success": item_success,
            "status": item_status,
            "items": [{"account": "alice", "status": item_status, "success": item_success}],
        })
        with op_store._connect() as conn:
            conn.execute(
                """
                INSERT INTO nav_receipt_outbox(
                    receipt_key, payload_json, status, attempt_count,
                    next_attempt_at, created_at, updated_at
                ) VALUES (?, ?, 'sent', 1, ?, ?, ?)
                """,
                (rkey, payload, ts_iso, ts_iso, ts_iso),
            )

    app = create_app(service=PortfolioService())
    client = TestClient(app, client=("127.0.0.1", 50000))

    # Step 1: 08:00 holdings_preflight_failed -> BLOCKED active(first_seen=08:00)
    _insert_nav_receipt("rk-1", "2026-12-26T08:00:00+00:00", "holdings_preflight_failed", False)
    r1 = client.get("/incidents", params={"include_resolved": "true"})
    assert r1.status_code == 200
    d1 = r1.json()
    nav_codes = {"DAILY_NAV_JOB_BLOCKED", "DAILY_NAV_JOB_FAILED"}
    nav1 = [i for i in d1["incidents"] if i["error_code"] in nav_codes]
    assert len(nav1) == 1
    assert nav1[0]["error_code"] == "DAILY_NAV_JOB_BLOCKED"
    assert nav1[0]["state"] == "active"
    assert nav1[0]["first_seen_at"] == "2026-12-26T08:00:00.000000Z"
    assert nav1[0]["occurred_at"] == "2026-12-26T08:00:00.000000Z"
    cursor1 = d1["next_cursor"]
    assert cursor1

    # Step 2: 08:10 failed -> BLOCKED resolved@08:10 (first_seen=08:00) + FAILED active(first_seen=08:10)
    _insert_nav_receipt("rk-2", "2026-12-26T08:10:00+00:00", "failed", False)
    r2 = client.get("/incidents", params={"include_resolved": "true", "since": cursor1})
    assert r2.status_code == 200
    d2 = r2.json()
    nav2 = {i["error_code"]: i for i in d2["incidents"] if i["error_code"] in nav_codes}
    assert set(nav2.keys()) == {"DAILY_NAV_JOB_BLOCKED", "DAILY_NAV_JOB_FAILED"}
    assert nav2["DAILY_NAV_JOB_BLOCKED"]["state"] == "resolved"
    assert nav2["DAILY_NAV_JOB_BLOCKED"]["occurred_at"] == "2026-12-26T08:10:00.000000Z"
    assert nav2["DAILY_NAV_JOB_BLOCKED"]["first_seen_at"] == "2026-12-26T08:00:00.000000Z"
    assert nav2["DAILY_NAV_JOB_FAILED"]["state"] == "active"
    assert nav2["DAILY_NAV_JOB_FAILED"]["occurred_at"] == "2026-12-26T08:10:00.000000Z"
    assert nav2["DAILY_NAV_JOB_FAILED"]["first_seen_at"] == "2026-12-26T08:10:00.000000Z"
    cursor2 = d2["next_cursor"]
    assert cursor2

    # Step 3: 08:20 written -> FAILED resolved@08:20 (first_seen=08:10); BLOCKED not re-emitted
    _insert_nav_receipt("rk-3", "2026-12-26T08:20:00+00:00", "written", True)
    r3 = client.get("/incidents", params={"include_resolved": "true", "since": cursor2})
    assert r3.status_code == 200
    d3 = r3.json()
    nav3 = [i for i in d3["incidents"] if i["error_code"] in nav_codes]
    assert len(nav3) == 1
    assert nav3[0]["error_code"] == "DAILY_NAV_JOB_FAILED"
    assert nav3[0]["state"] == "resolved"
    assert nav3[0]["occurred_at"] == "2026-12-26T08:20:00.000000Z"
    assert nav3[0]["first_seen_at"] == "2026-12-26T08:10:00.000000Z"

    # P2-1: No false READBACK_REQUIRES_SAME_INSTANCE_ENV when MINO_DATA_DIR == MINO_DEFAULT_DATA_DIR
    fake_home = tmp_path / "r48_home"
    fake_home.mkdir()
    dir_a = tmp_path / "r48_A"
    dir_b = tmp_path / "r48_B"
    dir_a.mkdir()
    dir_b.mkdir()
    no_dir_cfg = tmp_path / "r48_no_dir.yaml"
    no_dir_cfg.write_text("storage:\n  backend: sqlite\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    _set_isolated_env(monkeypatch, no_dir_cfg, dir_a)
    monkeypatch.setenv("MINO_DEFAULT_DATA_DIR", str(dir_a))
    app_config.reload_config()

    resp_same = TestClient(create_app(service=PortfolioService()), client=("127.0.0.1", 50000)).get("/incidents")
    assert resp_same.status_code == 200
    assert not any(w["code"] == "READBACK_REQUIRES_SAME_INSTANCE_ENV" for w in resp_same.json()["warnings"])

    # Divergent MINO_DATA_DIR != MINO_DEFAULT_DATA_DIR still warns
    monkeypatch.setenv("MINO_DATA_DIR", str(dir_b))
    app_config.reload_config()
    resp_diff = TestClient(create_app(service=PortfolioService()), client=("127.0.0.1", 50000)).get("/incidents")
    assert resp_diff.status_code == 200
    assert any(w["code"] == "READBACK_REQUIRES_SAME_INSTANCE_ENV" for w in resp_diff.json()["warnings"])


def test_r49_phone_right_currency_code_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """R49 P1: `_PHONE_RE` right boundary symmetrically supports standalone 3-letter currency codes
    (`联系138-0013-8000USD失败` -> `"联系[REDACTED]失败"`, `price=138-0013-8000USD` -> None) while
    preserving ASCII identifier negative controls (`13800138000usd_id`, `13800138000abc`,
    `abc13800138000`, `myusd13800138000`)."""
    dual_cases = [
        ("联系138-0013-8000USD失败", "联系[REDACTED]失败", True),
        ("price=138-0013-8000USD", None, True),
        ("13800138000usd_id", "13800138000usd_id", False),
        ("13800138000abc", "13800138000abc", False),
        ("abc13800138000", "abc13800138000", False),
        ("myusd13800138000", "myusd13800138000", False),
    ]
    for idx, (raw_err, expected_reason, must_redact) in enumerate(dual_cases):
        case_dir = tmp_path / f"r49_phone_{idx}"
        case_dir.mkdir()
        case_cfg = tmp_path / f"r49_phone_{idx}.yaml"
        case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
        _set_isolated_env(monkeypatch, case_cfg, case_dir)
        db = case_dir / "cash_flow_effects.sqlite3"
        CashFlowEffectStore.initialize(cutover_date="2026-01-01", db_path=db, data_dir=case_dir)
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO cash_flow_scan_runs(scan_run_id, scope, started_at, completed_at, status, error) "
                "VALUES (?, 'all', '2026-12-26T08:00:00', '2026-12-26T08:00:05', 'failed', ?)",
                (f"r49-phone-{idx}", raw_err),
            )
        app = create_app(service=PortfolioService())
        client = TestClient(app, client=("127.0.0.1", 50000))
        resp = client.get("/incidents", params={"include_resolved": "true"})
        assert resp.status_code == 200
        inc = [i for i in resp.json()["incidents"] if i["error_code"] == "CASH_FLOW_SCAN_FAILED"]
        assert len(inc) == 1
        assert inc[0]["error_reason"] == expected_reason
        if must_redact:
            http_scrubbed = re.sub(
                r"sha256:[0-9a-f]{32}|v1:[A-Za-z0-9_-]+|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z",
                "",
                resp.text,
            )
            for forbidden in ("138-0013-8000", "0013", "8000", "USD"):
                assert forbidden not in http_scrubbed, f"HTTP leaked {forbidden!r}: {resp.text}"

        capsys.readouterr()
        assert cli_main(["admin", "audit", "cash-flow", "effects", "list", "--json"]) == 0
        cli_raw = capsys.readouterr().out
        cli_payload = json.loads(cli_raw)
        assert len(cli_payload["data"]["scan_runs"]) == 1
        assert cli_payload["data"]["scan_runs"][0]["error_reason"] == expected_reason
        if must_redact:
            cli_scrubbed = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", "", cli_raw)
            for forbidden in ("138-0013-8000", "0013", "8000", "USD"):
                assert forbidden not in cli_scrubbed, f"CLI leaked {forbidden!r}: {cli_raw}"


def test_daily_nav_job_failed_incident_surfaces_upstream_option_calendar_root_cause_and_sanitizes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case_dir = tmp_path / "nav_option_root_cause"
    case_dir.mkdir(parents=True, exist_ok=True)
    case_cfg = tmp_path / "nav_option_root_cause.yaml"
    case_cfg.write_text(f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n", encoding="utf-8")
    _set_isolated_env(monkeypatch, case_cfg, case_dir)

    nav_db = case_dir / "mino_operation_state.sqlite3"
    OperationStateStore(db_path=nav_db)
    with sqlite3.connect(nav_db) as conn:
        # Account sy: legacy/downstream-only error text paired with structured failure root cause
        # Account lx: already-formatted error text carrying upstream option_calendar_unavailable
        payload = {
            "date": "2026-12-25",
            "success": False,
            "status": "partial",
            "dry_run": False,
            "items": [
                {
                    "account": "sy",
                    "status": "failed",
                    "success": False,
                    "error": "holding snapshot price fields are required: HK.CNC270128P20000 token=secret999 10.2.3.4",
                    "failure": {
                        "exception_type": "ValueError",
                        "first_error_category": "option_calendar_unavailable",
                        "first_error_market": "HK",
                        "first_error_reason": "opend_rate_limited",
                        "missing_price_count": 13,
                        "final_error_category": "missing_snapshot_price",
                    },
                },
                {
                    "account": "lx",
                    "status": "failed",
                    "success": False,
                    "error": (
                        "option_close_unavailable market=US missing_prices=2; "
                        "downstream: holding snapshot price fields are required: US.AAPL260116C200"
                    ),
                    "failure": {
                        "exception_type": "ValueError",
                        "first_error_category": "option_close_unavailable",
                        "first_error_market": "US",
                        "missing_price_count": 2,
                        "final_error_category": "missing_snapshot_price",
                    },
                },
            ],
        }
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox
            (receipt_key, payload_json, status, attempt_count, next_attempt_at, claimed_at, last_error, created_at, updated_at)
            VALUES
            ('nav:2026-12-25-option-root', ?, 'sent', 1, '2026-12-28T00:10:00Z', NULL, NULL, '2026-12-28T00:10:00Z', '2026-12-28T00:10:00Z')
            """,
            (json.dumps(payload),),
        )

    app = create_app(service=PortfolioService())
    client = TestClient(app, client=("127.0.0.1", 50000))
    resp = client.get("/incidents", params={"include_resolved": "true"})
    assert resp.status_code == 200
    by_account = {
        i["account"]: i
        for i in resp.json()["incidents"]
        if i["error_code"] == "DAILY_NAV_JOB_FAILED"
    }
    assert set(by_account) == {"sy", "lx"}

    sy_reason = by_account["sy"]["error_reason"]
    assert sy_reason is not None
    assert sy_reason.startswith(
        "option_calendar_unavailable market=HK reason=opend_rate_limited missing_prices=13; downstream:"
    )
    assert "secret999" not in resp.text
    assert "10.2.3.4" not in resp.text

    lx_reason = by_account["lx"]["error_reason"]
    assert lx_reason is not None
    assert lx_reason.startswith("option_close_unavailable market=US missing_prices=2; downstream:")
    assert lx_reason.count("option_close_unavailable") == 1


def test_auto_nav_calendar_failure_buckets_on_candidate_date_and_resolves_on_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from datetime import date
    from types import SimpleNamespace

    from src.domain.incidents import compute_incident_fingerprint

    case_dir = tmp_path / "nav_auto_cal_candidate_date"
    case_dir.mkdir(parents=True, exist_ok=True)
    case_cfg = tmp_path / "nav_auto_cal_candidate_date.yaml"
    case_cfg.write_text(
        f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n"
        "notifications:\n  feishu:\n    enabled: false\n"
        "nav:\n  accounts:\n    - lx\n",
        encoding="utf-8",
    )
    _set_isolated_env(monkeypatch, case_cfg, case_dir)

    nav_db = case_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=nav_db)

    # 1. On 2026-12-28, auto NAV calendar fails on candidate 2026-12-25 (all markets rate-limited)
    opend_calls = []

    class RateLimitedContext:
        def request_trading_days(self, *, market, start, end):
            opend_calls.append((market, start, end))
            return (-1, "频率太高，请求失败，每30秒最多30次")

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "futu", SimpleNamespace(
        OpenQuoteContext=lambda **_kwargs: RateLimitedContext(),
        TradeDateMarket=SimpleNamespace(CN="CN", HK="HK", US="US"),
        RET_OK=0,
    ))

    svc = PortfolioService(
        storage=object(),
        portfolio=SimpleNamespace(reporting_service=object()),
        default_account="lx",
        operation_state_store=op_store,
    )
    fail_result = svc.daily_nav_job(
        run_date=date(2026, 12, 28),
        accounts=["lx"],
        dry_run=False,
        confirm=True,
        run_id="run-20261228-auto-fail",
    )
    assert fail_result["success"] is False
    assert fail_result["date"] == "unknown"
    assert fail_result["candidate_date"] == "2026-12-25"
    assert fail_result["failure"]["candidate_date"] == "2026-12-25"
    # Must NOT re-query OpenD in the exception handler after calendar failure
    assert len(opend_calls) == 3

    # Persist the failed receipt into nav_receipt_outbox at 2026-12-28T00:10:00Z
    with sqlite3.connect(nav_db) as conn:
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox
            (receipt_key, payload_json, status, attempt_count, next_attempt_at, claimed_at, last_error, created_at, updated_at)
            VALUES
            ('nav:run-20261228-auto-fail', ?, 'sent', 1, '2026-12-28T00:10:00Z', NULL, NULL, '2026-12-28T00:10:00Z', '2026-12-28T00:10:00Z')
            """,
            (json.dumps(fail_result),),
        )

    app = create_app(service=PortfolioService())
    client = TestClient(app, client=("127.0.0.1", 50000))
    resp_fail = client.get("/incidents", params={"include_resolved": "true"})
    assert resp_fail.status_code == 200
    active = [i for i in resp_fail.json()["incidents"] if i["error_code"] == "DAILY_NAV_JOB_FAILED"]
    assert len(active) == 1
    assert active[0]["state"] == "active"
    assert "2026-12-25" in active[0]["summary"]
    assert active[0]["fingerprint"] == compute_incident_fingerprint(
        "daily_nav_job", "DAILY_NAV_JOB_FAILED", "global:2026-12-25", case_sensitive_scope=False
    )

    # 2. Subsequent successful run for 2026-12-25 automatically resolves that exact incident
    with sqlite3.connect(nav_db) as conn:
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox
            (receipt_key, payload_json, status, attempt_count, next_attempt_at, claimed_at, last_error, created_at, updated_at)
            VALUES
            ('nav:run-20261228-recover', ?, 'sent', 1, '2026-12-28T00:25:00Z', NULL, NULL, '2026-12-28T00:25:00Z', '2026-12-28T00:25:00Z')
            """,
            (
                json.dumps({
                    "date": "2026-12-25",
                    "success": True,
                    "status": "completed",
                    "dry_run": False,
                    "items": [{"account": "lx", "status": "written", "success": True}],
                }),
            ),
        )

    resp_ok = client.get("/incidents", params={"include_resolved": "true"})
    assert resp_ok.status_code == 200
    resolved = [i for i in resp_ok.json()["incidents"] if i["error_code"] == "DAILY_NAV_JOB_FAILED"]
    assert len(resolved) == 1
    assert resolved[0]["state"] == "resolved"
    assert resolved[0]["fingerprint"] == active[0]["fingerprint"]


def test_downstream_calendar_error_after_resolved_date_keeps_resolved_date_and_auto_resolves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from datetime import date
    from types import SimpleNamespace

    from src.app.business_calendar_service import TradingCalendarUnavailableError
    from src.app.daily_nav_job_service import DailyNavJobService
    from src.domain.incidents import compute_incident_fingerprint

    case_dir = tmp_path / "nav_downstream_cal_err_after_resolved_date"
    case_dir.mkdir(parents=True, exist_ok=True)
    case_cfg = tmp_path / "nav_downstream_cal_err_after_resolved_date.yaml"
    case_cfg.write_text(
        f"storage:\n  backend: sqlite\ndata:\n  dir: {case_dir}\n"
        "notifications:\n  feishu:\n    enabled: false\n"
        "nav:\n  accounts:\n    - lx\n",
        encoding="utf-8",
    )
    _set_isolated_env(monkeypatch, case_cfg, case_dir)

    nav_db = case_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=nav_db)

    opend_calls = []

    class OpenDec25Context:
        def request_trading_days(self, *, market, start, end):
            opend_calls.append((market, start, end))
            if market == "CN":
                return (0, [{"time": "2026-12-25", "trade_date_type": "WHOLE"}])
            return (0, [])

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "futu", SimpleNamespace(
        OpenQuoteContext=lambda **_kwargs: OpenDec25Context(),
        TradeDateMarket=SimpleNamespace(CN="CN", HK="HK", US="US"),
        RET_OK=0,
    ))

    def _fail_with_cal_err(self, *args, **kwargs):
        raise TradingCalendarUnavailableError(
            "trading calendar unavailable for 2026-12-24 (HK:opend_rate_limited)",
            candidate_date=date(2026, 12, 24),
            market_errors={"HK": "opend_rate_limited"},
        )

    monkeypatch.setattr(DailyNavJobService, "_resolve_accounts", _fail_with_cal_err)

    svc = PortfolioService(
        storage=object(),
        portfolio=SimpleNamespace(reporting_service=object()),
        default_account="lx",
        operation_state_store=op_store,
    )
    fail_result = svc.daily_nav_job(
        run_date=date(2026, 12, 28),
        accounts=["lx"],
        dry_run=False,
        confirm=True,
        run_id="run-20261228-downstream-cal-err",
    )

    assert fail_result["success"] is False
    assert fail_result["date"] == "2026-12-25"
    assert "candidate_date" not in fail_result
    assert "candidate_date" not in fail_result["failure"]
    assert len(opend_calls) == 3

    with sqlite3.connect(nav_db) as conn:
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox
            (receipt_key, payload_json, status, attempt_count, next_attempt_at, claimed_at, last_error, created_at, updated_at)
            VALUES
            ('nav:run-20261228-downstream-cal-err', ?, 'sent', 1, '2026-12-28T00:10:00Z', NULL, NULL, '2026-12-28T00:10:00Z', '2026-12-28T00:10:00Z')
            """,
            (json.dumps(fail_result),),
        )

    app = create_app(service=PortfolioService())
    client = TestClient(app, client=("127.0.0.1", 50000))
    resp_fail = client.get("/incidents", params={"include_resolved": "true"})
    assert resp_fail.status_code == 200
    active = [i for i in resp_fail.json()["incidents"] if i["error_code"] == "DAILY_NAV_JOB_FAILED"]
    assert len(active) == 1
    assert active[0]["state"] == "active"
    assert "2026-12-25" in active[0]["summary"]
    assert active[0]["fingerprint"] == compute_incident_fingerprint(
        "daily_nav_job", "DAILY_NAV_JOB_FAILED", "global:2026-12-25", case_sensitive_scope=False
    )

    with sqlite3.connect(nav_db) as conn:
        conn.execute(
            """
            INSERT INTO nav_receipt_outbox
            (receipt_key, payload_json, status, attempt_count, next_attempt_at, claimed_at, last_error, created_at, updated_at)
            VALUES
            ('nav:run-20261228-downstream-recover', ?, 'sent', 1, '2026-12-28T00:25:00Z', NULL, NULL, '2026-12-28T00:25:00Z', '2026-12-28T00:25:00Z')
            """,
            (
                json.dumps({
                    "date": "2026-12-25",
                    "success": True,
                    "status": "completed",
                    "dry_run": False,
                    "items": [{"account": "lx", "status": "written", "success": True}],
                }),
            ),
        )

    resp_ok = client.get("/incidents", params={"include_resolved": "true"})
    assert resp_ok.status_code == 200
    resolved = [i for i in resp_ok.json()["incidents"] if i["error_code"] == "DAILY_NAV_JOB_FAILED"]
    assert len(resolved) == 1
    assert resolved[0]["state"] == "resolved"
    assert resolved[0]["fingerprint"] == active[0]["fingerprint"]


def test_sqlite_quality_nav_freshness_e2e_across_midnight_stale_missing_and_cli_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """End-to-end SQLite regression: PMQualityService -> IncidentService -> mino quality status.

    Verifies all 4 operational states with fixed virtual clocks (zero real-clock or OpenD calls):
    1. Cross-midnight (Wed 00:05 CST) holding Mon T-2 NAV -> all trusted, 0 incidents, CLI ok.
    2. Normal up-to-date (Wed 09:00 CST) holding Tue T-1 NAV -> all trusted, 0 incidents, CLI ok.
    3. Real missed run past 08:25 CST (Wed 08:26 CST) holding Mon NAV -> ONLY pm.nav stale
       (NAV_EVIDENCE_STALE @ 08:25 CST, zero 15m spam, prices/fx stay trusted, CLI nav=blocked).
    4. Zero NAV records in DB at Wed 00:05 CST (evening Futu sync at 17:25 CST) ->
       all 3 fail closed and anchor on 08:25 CST NAV window, NEVER 17:25 CST!
    """
    from datetime import date
    import yaml

    from src.app.business_calendar_service import BusinessCalendarService
    from src.app.futu_sync_evidence import FutuSyncEvidenceStore
    from src.app.quality.artifact import QualityArtifactStore
    from src.app.quality.service import PMQualityService
    from src.app.sync_status_service import SyncStatusService
    from src.models import AssetType, NAVHistory
    from src.storage.sqlite import SqliteStorage

    def _forbid_opend(*_args, **_kwargs):
        raise AssertionError("offline quality E2E must NEVER invoke OpenD")

    monkeypatch.setattr(BusinessCalendarService, "_futu_market_days", classmethod(_forbid_opend))
    monkeypatch.setattr(BusinessCalendarService, "_futu_market_days_window", classmethod(_forbid_opend))

    data_dir = tmp_path / "e2e_data"
    data_dir.mkdir(parents=True)
    cfg = tmp_path / "e2e_config.yaml"
    cfg.write_text(
        yaml.safe_dump({
            "storage": {"backend": "sqlite", "sqlite": {"path": str(data_dir / "portfolio.sqlite3")}},
            "data": {"dir": str(data_dir)},
            "quality": {"accounts": ["lx"], "instance_id": "e2e-mino"},
            "futu": {
                "profiles": {
                    "lx": {
                        "host": "127.0.0.1",
                        "port": 11111,
                        "acc_id": 123456,
                        "trd_env": "REAL",
                        "trd_market": "US",
                    }
                }
            },
        }),
        encoding="utf-8",
    )
    _set_isolated_env(monkeypatch, cfg, data_dir)
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("MINO_SQLITE_DB_PATH", str(data_dir / "portfolio.sqlite3"))
    app_config.reload_config()

    storage = SqliteStorage(
        db_path=data_dir / "portfolio.sqlite3",
        data_dir=data_dir,
        auto_initialize=True,
    )
    storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="futu_opend")
    storage.holdings.create_holding_decimal(
        account="lx",
        broker="富途",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        quantity="1000.00",
        currency="CNY",
        data_source="futu_sync",
    )

    receipt_store = FutuSyncEvidenceStore(data_dir / "futu_sync_receipts")
    artifact_store = QualityArtifactStore(data_dir / "quality" / "status.v1.json")
    settings = app_config.get_futu_account_settings("lx")

    def _save_receipt(obs_utc: str, run_id: str) -> None:
        receipt_store.save(
            "lx",
            run_id,
            {
                "schema_version": "pm.futu_sync_receipt.v1",
                "sync_run_id": run_id,
                "account": "lx",
                "source_snapshot_id": f"snap-{run_id}",
                "source_metadata": {
                    "provider": "futu-openapi",
                    "source_snapshot_id": f"snap-{run_id}",
                    "observed_at_utc": obs_utc,
                    "account_fingerprint": settings["account_fingerprint"],
                    "profile_fingerprint": settings["profile_fingerprint"],
                    "trd_env": "REAL",
                    "trd_market": "US",
                    "cash": {
                        "mode": "per_currency",
                        "present": True,
                        "source_fields": {"CNY": "cn_cash", "USD": "us_cash", "HKD": "hk_cash"},
                        "present_by_currency": {"CNY": True, "USD": True, "HKD": True},
                    },
                    "fund_mmf": {"present": True, "source_field": "fund_assets"},
                    "refresh_cache": True,
                    "account_verified": True,
                    "pagination_complete": True,
                    "position_snapshot_included": True,
                    "position_count": 1,
                    "payload_sha256": "0" * 64,
                },
                "stages": {
                    "positions": {"status": "succeeded"},
                    "securities_cash": {"status": "succeeded"},
                    "fund_mmf": {"status": "succeeded"},
                    "pending_asset": {"status": "succeeded"},
                },
                "success": True,
                "holdings_digest_version": "pm.futu_holdings_digest.v3",
                "partial_write_possible": False,
                "reconciliation": {
                    "status": "trusted",
                    "datasets": {
                        "pm.holdings_quantity": {"status": "trusted", "reason_code": "MATCH"},
                        "pm.pending_asset": {"status": "trusted"},
                        "pm.total_assets": {"status": "trusted"},
                        "pm.cost_basis": {"status": "trusted", "reason_code": "MATCH"},
                        "pm.cash_aggregate": {"status": "trusted", "reason_code": "AGGREGATE_CASH_STRUCTURALLY_VALID"},
                        "pm.fund_mmf": {"status": "trusted", "reason_code": "MATCH"},
                    },
                },
            },
        )
        storage.accounts.update_account("lx", online_sync_at_utc=obs_utc)

    def _nav_details(nav_date: date, obs_utc: str) -> dict:
        return {
            "valuation_quality": {
                "observed_at_utc": obs_utc,
                "prices": {"status": "trusted"},
                "fx": {"status": "trusted"},
            },
            "finality": {
                "version": 1,
                "status": "final",
                "nav_date": nav_date.isoformat(),
                "valuation_as_of": obs_utc,
                "writer": "daily-nav-job",
                "write_reason": "canonical_daily_nav_job",
                "run_id": f"nav-{nav_date.isoformat()}",
            },
        }

    clock = {"now": datetime(2026, 12, 29, 16, 5, tzinfo=UTC)}  # Wed 2026-12-30 00:05 CST
    orig_sync_init = SyncStatusService.__init__

    def _patched_sync_init(self, *args, **kwargs):
        kwargs.setdefault("now_utc_factory", lambda: clock["now"])
        orig_sync_init(self, *args, **kwargs)

    monkeypatch.setattr(SyncStatusService, "__init__", _patched_sync_init)
    # Also simulate bj_today() == Wed 2026-12-30 so old get_nav_history(days=1) would have returned []!
    monkeypatch.setattr("src.storage.sqlite.repositories.nav_history.bj_today", lambda: date(2026, 12, 30))

    def _run_quality_status_cli() -> dict:
        svc = PortfolioService(storage=storage)
        assert cli_main(["quality", "status", "--account", "lx", "--json"], service=svc) == 0
        return json.loads(capsys.readouterr().out)

    # --- State 4: Zero NAV records in SQLite DB at Wed 00:05 CST (Futu evening slot = Tue 17:25 CST) ---
    _save_receipt("2026-12-29T09:11:00Z", "sync-tue-eve")
    q_svc = PMQualityService(
        storage,
        receipt_store=receipt_store,
        artifact_store=artifact_store,
        instance_id="e2e-mino",
        now_fn=lambda: clock["now"],
    )
    q_svc.refresh(accounts=["lx"])

    inc_missing = IncidentService(data_dir=data_dir, now_utc_factory=lambda: clock["now"]).list_incidents()
    missing_by_code = {item["error_code"]: item for item in inc_missing["incidents"]}
    assert {"PRICE_EVIDENCE_INCOMPLETE", "FX_EVIDENCE_INCOMPLETE", "NAV_EVIDENCE_INCOMPLETE"} <= set(missing_by_code)
    # All 3 missing-NAV incidents must anchor on Tue 08:25 CST (00:25 UTC), NEVER Tue 17:25 CST (09:25 UTC)!
    for code in ("PRICE_EVIDENCE_INCOMPLETE", "FX_EVIDENCE_INCOMPLETE", "NAV_EVIDENCE_INCOMPLETE"):
        assert missing_by_code[code]["occurred_at"] == "2026-12-29T00:25:00.000000Z"

    cli_missing = _run_quality_status_cli()
    cli_missing_by_dom = {c["domain"]: c for c in cli_missing["data"]["checks"]}
    assert cli_missing_by_dom["prices"]["status"] == "unavailable"
    assert cli_missing_by_dom["fx"]["status"] == "unavailable"
    assert cli_missing_by_dom["nav"]["status"] in {"blocked", "unavailable"}

    # --- State 1: Cross-midnight Wed 00:05 CST with Mon 2026-12-28 NAV ---
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 12, 28),
            account="lx",
            total_value=1000.0,
            shares=1000.0,
            nav=1.0,
            details=_nav_details(date(2026, 12, 28), "2026-12-29T00:12:00Z"),
        )
    )
    # Confirm the old bug condition: get_nav_history(days=1) returns [] when bj_today() is 2026-12-30!
    assert storage.get_nav_history("lx", days=1, fresh=True) == []

    q_svc.refresh(accounts=["lx"])
    inc_midnight = IncidentService(data_dir=data_dir, now_utc_factory=lambda: clock["now"]).list_incidents()
    assert inc_midnight["count"] == 0

    cli_midnight = _run_quality_status_cli()
    cli_midnight_by_dom = {c["domain"]: c for c in cli_midnight["data"]["checks"]}
    assert cli_midnight["status"] == "ok"
    assert cli_midnight_by_dom["prices"]["status"] == "ok"
    assert cli_midnight_by_dom["fx"]["status"] == "ok"
    assert cli_midnight_by_dom["nav"]["status"] == "ok"
    assert cli_midnight_by_dom["nav"]["gaps"] == []

    # --- State 3: Real missed run past 08:25 CST (Wed 08:26 CST still only Mon NAV) ---
    clock["now"] = datetime(2026, 12, 30, 0, 26, tzinfo=UTC)  # Wed 08:26 CST
    _save_receipt("2026-12-30T00:11:00Z", "sync-wed-morn")
    q_svc.refresh(accounts=["lx"])

    inc_stale = IncidentService(data_dir=data_dir, now_utc_factory=lambda: clock["now"]).list_incidents()
    assert inc_stale["count"] == 1
    stale_ev = inc_stale["incidents"][0]
    assert stale_ev["error_code"] == "NAV_EVIDENCE_STALE"
    assert stale_ev["occurred_at"] == "2026-12-30T00:25:00.000000Z"  # Exact Wed 08:25 CST deadline!
    assert "2026-12-28" in (stale_ev.get("error_reason") or "")
    assert "2026-12-29" in (stale_ev.get("error_reason") or "")

    # 15-minute refresh at Wed 08:41 CST -> ZERO duplicate spam!
    clock["now"] = datetime(2026, 12, 30, 0, 41, tzinfo=UTC)
    q_svc.refresh(accounts=["lx"])
    inc_stale_repeat = IncidentService(data_dir=data_dir, now_utc_factory=lambda: clock["now"]).list_incidents(
        since=inc_stale["next_cursor"]
    )
    assert inc_stale_repeat["count"] == 0

    cli_stale = _run_quality_status_cli()
    cli_stale_by_dom = {c["domain"]: c for c in cli_stale["data"]["checks"]}
    assert cli_stale["status"] == "partial"
    assert cli_stale_by_dom["prices"]["status"] == "ok"
    assert cli_stale_by_dom["fx"]["status"] == "ok"
    assert cli_stale_by_dom["nav"]["status"] == "blocked"
    assert [b["code"] for b in cli_stale_by_dom["nav"]["blockers"]] == ["NAV_EVIDENCE_STALE"]
    # R1-8: merged artifact nav blocker updates summary counts consistently
    assert cli_stale["data"]["summary"]["total_blockers"] == 1
    assert cli_stale["data"]["summary"]["blocked_account_count"] == 1
    assert cli_stale["data"]["summary"]["fresh_account_count"] == 0
    assert cli_stale["data"]["summary"]["stale_account_count"] == 0

    # R1-3 & R1-8: explicit same-day --as-of 2026-12-30 matches expected_nav_date=2026-12-29 identically
    svc_as_of = PortfolioService(storage=storage)
    assert cli_main(["quality", "status", "--account", "lx", "--as-of", "2026-12-30", "--json"], service=svc_as_of) == 0
    cli_same_day = json.loads(capsys.readouterr().out)
    cli_same_day_by_dom = {c["domain"]: c for c in cli_same_day["data"]["checks"]}
    assert cli_same_day["status"] == "partial"
    assert cli_same_day_by_dom["nav"]["status"] == "blocked"
    assert [b["code"] for b in cli_same_day_by_dom["nav"]["blockers"]] == ["NAV_EVIDENCE_STALE"]
    assert cli_same_day["data"]["summary"]["total_blockers"] == 1
    assert cli_same_day["data"]["summary"]["blocked_account_count"] == 1

    assert cli_main(["quality", "check", "--account", "lx", "--as-of", "2026-12-30", "--json"], service=svc_as_of) == 0
    cli_check_same_day = json.loads(capsys.readouterr().out)
    assert cli_check_same_day["status"] == "partial"
    assert [b["code"] for b in cli_check_same_day["data"]["blockers"]] == ["NAV_EVIDENCE_STALE"]
    assert cli_check_same_day["data"]["summary"]["total_blockers"] == 1
    assert cli_check_same_day["data"]["summary"]["blocked_account_count"] == 1

    # R2-P2-1 / R1-8: --domains filtering boundary (prices,fx excludes nav blocker vs --domains nav includes it)
    for extra_args in ([], ["--as-of", "2026-12-30"]):
        assert cli_main(
            ["quality", "status", "--account", "lx", "--domains", "prices,fx", *extra_args, "--json"],
            service=svc_as_of,
        ) == 0
        cli_pf = json.loads(capsys.readouterr().out)
        assert cli_pf["status"] == "ok"
        assert {c["domain"]: c["status"] for c in cli_pf["data"]["checks"]} == {
            "prices": "ok",
            "fx": "ok",
        }
        assert all(c["blockers"] == [] for c in cli_pf["data"]["checks"])
        assert cli_pf["data"]["summary"]["total_blockers"] == 0
        assert cli_pf["data"]["summary"]["blocked_account_count"] == 0

        assert cli_main(
            ["quality", "status", "--account", "lx", "--domains", "nav", *extra_args, "--json"],
            service=svc_as_of,
        ) == 0
        cli_nav_only = json.loads(capsys.readouterr().out)
        assert cli_nav_only["status"] == "partial"
        assert len(cli_nav_only["data"]["checks"]) == 1
        assert cli_nav_only["data"]["checks"][0]["domain"] == "nav"
        assert cli_nav_only["data"]["checks"][0]["status"] == "blocked"
        assert [b["code"] for b in cli_nav_only["data"]["checks"][0]["blockers"]] == ["NAV_EVIDENCE_STALE"]
        assert cli_nav_only["data"]["summary"]["total_blockers"] == 1
        assert cli_nav_only["data"]["summary"]["blocked_account_count"] == 1

    # R1-3: mismatched historical --as-of 2026-12-29 (expected_nav_date=2026-12-28) does NOT merge Dec 30's blocker
    assert cli_main(["quality", "status", "--account", "lx", "--as-of", "2026-12-29", "--json"], service=svc_as_of) == 0
    cli_hist = json.loads(capsys.readouterr().out)
    cli_hist_by_dom = {c["domain"]: c for c in cli_hist["data"]["checks"]}
    assert cli_hist["status"] == "ok"
    assert cli_hist_by_dom["nav"]["status"] == "ok"
    assert cli_hist_by_dom["nav"]["blockers"] == []
    assert cli_hist["data"]["summary"]["total_blockers"] == 0

    # R1-3: fallback window derivation from observed_at_utc when extensions.pm.expected_nav_date is absent
    legacy_artifact = json.loads((data_dir / "quality" / "status.v1.json").read_text(encoding="utf-8"))
    for ds in legacy_artifact["datasets"]:
        if ds["dataset_id"] == "pm.nav":
            ds.pop("extensions", None)
    (data_dir / "quality" / "status.v1.json").write_text(json.dumps(legacy_artifact), encoding="utf-8")
    assert cli_main(["quality", "status", "--account", "lx", "--as-of", "2026-12-30", "--json"], service=svc_as_of) == 0
    cli_legacy_match = json.loads(capsys.readouterr().out)
    cli_legacy_nav = next(c for c in cli_legacy_match["data"]["checks"] if c["domain"] == "nav")
    assert cli_legacy_match["status"] == "partial"
    assert cli_legacy_nav["status"] == "blocked"
    assert [b["code"] for b in cli_legacy_nav["blockers"]] == ["NAV_EVIDENCE_STALE"]
    q_svc.refresh(accounts=["lx"])

    # Also verify non-SQLite (Feishu) CLI artifact fallback gives identical semantics with zero FeishuStorage init
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "feishu")
    monkeypatch.setattr(
        "src.feishu_storage.FeishuStorage.__init__",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("FeishuStorage must NOT be constructed")),
    )
    assert cli_main(["quality", "status", "--account", "lx", "--domains", "prices,fx,nav", "--json"]) == 0
    feishu_stale = json.loads(capsys.readouterr().out)
    feishu_stale_by_dom = {c["domain"]: c for c in feishu_stale["data"]["checks"]}
    assert feishu_stale_by_dom["prices"]["status"] == "ok"
    assert feishu_stale_by_dom["fx"]["status"] == "ok"
    assert feishu_stale_by_dom["nav"]["status"] == "blocked"
    assert [b["code"] for b in feishu_stale_by_dom["nav"]["blockers"]] == ["NAV_EVIDENCE_STALE"]

    # --- State 2: Normal up-to-date (Wed 09:00 CST after Tue 2026-12-29 NAV is written) ---
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "sqlite")
    clock["now"] = datetime(2026, 12, 30, 1, 0, tzinfo=UTC)  # Wed 09:00 CST
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 12, 29),
            account="lx",
            total_value=1020.0,
            shares=1000.0,
            nav=1.02,
            details=_nav_details(date(2026, 12, 29), "2026-12-30T00:50:00Z"),
        )
    )
    q_svc.refresh(accounts=["lx"])

    inc_ok = IncidentService(data_dir=data_dir, now_utc_factory=lambda: clock["now"]).list_incidents()
    assert inc_ok["count"] == 0

    cli_ok = _run_quality_status_cli()
    cli_ok_by_dom = {c["domain"]: c for c in cli_ok["data"]["checks"]}
    assert cli_ok["status"] == "ok"
    assert cli_ok_by_dom["prices"]["status"] == "ok"
    assert cli_ok_by_dom["fx"]["status"] == "ok"
    assert cli_ok_by_dom["nav"]["status"] == "ok"
    assert cli_ok_by_dom["nav"]["gaps"] == []

    # --- R1-1: Future +1 day NAV (Thu 2026-12-31 while clock is Wed 2026-12-30 09:00 CST) ---
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 12, 31),
            account="lx",
            total_value=1030.0,
            shares=1000.0,
            nav=1.03,
            details=_nav_details(date(2026, 12, 31), "2026-12-31T00:12:00Z"),
        )
    )
    q_svc.refresh(accounts=["lx"])
    inc_skew = IncidentService(data_dir=data_dir, now_utc_factory=lambda: clock["now"]).list_incidents()
    skew_by_code = {item["error_code"]: item for item in inc_skew["incidents"]}
    assert {"NAV_EVIDENCE_CLOCK_SKEW", "PRICE_EVIDENCE_INCOMPLETE", "FX_EVIDENCE_INCOMPLETE"} <= set(skew_by_code)
    for code in ("NAV_EVIDENCE_CLOCK_SKEW", "PRICE_EVIDENCE_INCOMPLETE", "FX_EVIDENCE_INCOMPLETE"):
        assert skew_by_code[code]["occurred_at"] == "2026-12-30T00:25:00.000000Z"
    skew_cursor_ts, _ = decode_cursor(inc_skew["next_cursor"])
    assert skew_cursor_ts <= clock["now"]
