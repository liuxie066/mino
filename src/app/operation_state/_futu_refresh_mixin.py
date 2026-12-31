"""Durable refresh admission with internal source identity; execution belongs to the exclusive worker."""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Any, Mapping

from .._json import canonical_json
from ._receipt_tx import insert_operation_receipt_tx


def is_legacy_failed_manual_cli_row(row: Mapping[str, Any]) -> bool:
    """Identify pre-S1 manual_cli rows settled as failed while left in state='pending'.

    Un-attempted pending manual_cli rows (attempt_count=0, result=None, last_error=None)
    and recovered in-flight rows (result=None, last_error=None) return False.
    Non-manual sources (om_durable, futu_listener) always return False.
    """
    if str(row.get("source") or "").strip().lower() != "manual_cli":
        return False
    if str(row.get("state") or "").strip().lower() != "pending":
        return False
    parsed = row.get("result")
    if parsed is None and row.get("result_json") is not None:
        try:
            parsed = json.loads(row["result_json"])
        except Exception:
            parsed = None
    if isinstance(parsed, Mapping) and parsed.get("success") is False:
        return True
    if row.get("last_error") is not None and int(row.get("attempt_count") or 0) > 0:
        return True
    return False


def _finalize_legacy_failed_manual_cli_tx(
    conn: Any,
    now_iso: str,
    *,
    account: str | None = None,
) -> int:
    """Transition legacy failed manual_cli pending rows to terminal state='completed' in place."""
    if account is not None:
        rows = conn.execute(
            """
            SELECT account, request_id, state, source, attempt_count, result_json, last_error
            FROM futu_refresh_inbox
            WHERE account = ? AND source = 'manual_cli' AND state = 'pending'
              AND (result_json IS NOT NULL OR last_error IS NOT NULL)
            """,
            (account,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT account, request_id, state, source, attempt_count, result_json, last_error
            FROM futu_refresh_inbox
            WHERE source = 'manual_cli' AND state = 'pending'
              AND (result_json IS NOT NULL OR last_error IS NOT NULL)
            """
        ).fetchall()
    updated = 0
    for row in rows:
        row_dict = dict(row)
        if not is_legacy_failed_manual_cli_row(row_dict):
            continue
        cur = conn.execute(
            """
            UPDATE futu_refresh_inbox
            SET state = 'completed', updated_at = ?
            WHERE account = ? AND request_id = ? AND source = 'manual_cli' AND state = 'pending'
            """,
            (now_iso, row_dict["account"], row_dict["request_id"]),
        )
        updated += int(cur.rowcount or 0)
    return updated


class FutuRefreshInflightConflictError(ValueError):
    """Raised when a manual_cli sync admission conflicts with an existing in-flight request."""

    def __init__(self, *, account: str, request_id: str, inflight_request_id: str, inflight_state: str):
        self.account = account
        self.request_id = request_id
        self.inflight_request_id = inflight_request_id
        self.inflight_state = inflight_state
        super().__init__(
            f"account {account!r} already has an in-flight manual sync request "
            f"{inflight_request_id!r} (state={inflight_state}); "
            f"cannot admit a different request_id={request_id!r} until it finishes"
        )


class FutuRefreshMixin:
    def find_inflight_futu_refresh(
        self,
        *,
        account: str,
        exclude_request_id: str | None = None,
        sources: tuple[str, ...] = ("manual_cli",),
    ) -> dict[str, Any] | None:
        if not sources:
            return None
        placeholders = ", ".join("?" for _ in sources)
        params: list[Any] = [account, *sources]
        sql = (
            f"SELECT * FROM futu_refresh_inbox "
            f"WHERE account = ? AND state IN ('pending', 'running') AND source IN ({placeholders})"
        )
        if exclude_request_id is not None:
            sql += " AND request_id != ?"
            params.append(exclude_request_id)
        sql += " ORDER BY created_at, request_id"
        conn_ctx = self._connect() if self.read_only else self._connect_inbox_accept()
        with conn_ctx as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        for row in rows:
            item = dict(row)
            raw = item.pop("result_json", None)
            item["result"] = json.loads(raw) if raw is not None else None
            if is_legacy_failed_manual_cli_row(item):
                continue
            return item
        return None

    def accept_futu_refresh(self, *, account: str, request_id: str, source: str = "om_durable") -> None:
        now = self.now_factory().isoformat()
        with self._connect_inbox_accept() as conn:
            if source == "manual_cli":
                conn.execute("BEGIN IMMEDIATE")
                _finalize_legacy_failed_manual_cli_tx(conn, now, account=account)
                existing = conn.execute(
                    "SELECT request_id, state FROM futu_refresh_inbox WHERE account = ? AND request_id = ?",
                    (account, request_id),
                ).fetchone()
                if existing is not None:
                    return
                inflight = conn.execute(
                    """
                    SELECT request_id, state FROM futu_refresh_inbox
                    WHERE account = ? AND source = 'manual_cli' AND state IN ('pending', 'running')
                    ORDER BY created_at, request_id LIMIT 1
                    """,
                    (account,),
                ).fetchone()
                if inflight is not None:
                    raise FutuRefreshInflightConflictError(
                        account=account,
                        request_id=request_id,
                        inflight_request_id=str(inflight["request_id"]),
                        inflight_state=str(inflight["state"]),
                    )
            conn.execute(
                """
                INSERT INTO futu_refresh_inbox(
                    account, request_id, state, next_attempt_at, created_at, updated_at, source
                ) VALUES (?, ?, 'pending', ?, ?, ?, ?)
                ON CONFLICT(account, request_id) DO NOTHING
                """,
                (account, request_id, now, now, now, source),
            )

    def recover_futu_refreshes(self) -> None:
        """Only call under worker lifetime ownership, with no sync in flight."""
        now = self.now_factory().isoformat()
        with self._connect_inbox_accept() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _finalize_legacy_failed_manual_cli_tx(conn, now)
            conn.execute(
                """
                UPDATE futu_refresh_inbox SET state = 'pending',
                    next_attempt_at = ?, updated_at = ? WHERE state = 'running'
                """,
                (now, now),
            )

    def claim_futu_refresh(self, *, mode="off", mappings=None) -> dict[str, Any] | None:
        now = self.now_factory().isoformat()
        with self._connect_inbox_accept() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _finalize_legacy_failed_manual_cli_tx(conn, now)
            from ._futu_listener_mixin import reconcile_listener_tasks
            reconcile_listener_tasks(conn, mode, mappings or {}, now)
            blocked = conn.execute("SELECT 1 FROM futu_refresh_inbox WHERE source='om_durable' AND state!='completed' LIMIT 1").fetchone()
            allowed = ('manual_cli', 'futu_listener') if mode == 'active' and not blocked else ('manual_cli',) if mode == 'active' else ('manual_cli', 'om_durable')
            row = conn.execute(
                """
                SELECT * FROM futu_refresh_inbox
                WHERE state = 'pending' AND next_attempt_at <= ? AND source IN (?, ?)
                ORDER BY next_attempt_at, account, request_id LIMIT 1
                """,
                (now, allowed[0], allowed[-1]),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                """
                UPDATE futu_refresh_inbox SET state = 'running',
                    attempt_count = attempt_count + 1, updated_at = ?
                WHERE account = ? AND request_id = ? AND state = 'pending'
                """,
                (now, row["account"], row["request_id"]),
            )
        return dict(row)

    def settle_futu_refresh(
        self, *, account: str, request_id: str, result: dict[str, Any],
        receipt_payload: dict[str, Any] | None = None,
    ) -> None:
        now = self.now_factory()
        success = result.get("success") is True
        with self._connect_inbox_accept() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM futu_refresh_inbox
                WHERE account = ? AND request_id = ?
                """,
                (account, request_id),
            ).fetchone()
            if row is not None and row['source'] == 'futu_listener' and row['result_json'] is not None:
                from ._futu_listener_mixin import (
                    is_listener_result_summary, listener_result_fingerprint, listener_result_summary,
                )
                stored = json.loads(row['result_json'])
                matches = (stored['result_fingerprint'] == listener_result_fingerprint(result)
                           if is_listener_result_summary(stored)
                           else row['result_json'] == canonical_json(result))
                if matches and stored.get('status') != 'skipped' and row['state'] in ('completed', 'pending'):
                    # Both successful and retryable settlements can lose their ACK.
                    conn.execute('UPDATE futu_refresh_inbox SET result_json=? WHERE account=? AND request_id=?',
                                 (canonical_json(listener_result_summary(result)), account, request_id))
                    return
            if row is not None and row["state"] == "completed":
                # A committed settlement may have lost its acknowledgement.
                if row["result_json"] == canonical_json(result):
                    return
                raise ValueError("completed Futu refresh has a different result")
            if row is None or row["state"] != "running":
                raise KeyError(f"running Futu refresh not found: {account}/{request_id}")
            stored_result = result
            if row['source'] == 'futu_listener':
                from ._futu_listener_mixin import settle_listener_tx
                success = settle_listener_tx(conn, row, result, now)
                from ._futu_listener_mixin import listener_result_summary
                stored_result = listener_result_summary(result)
                receipt_payload = None
            if success and receipt_payload is not None:
                if receipt_payload["account"] != account:
                    raise ValueError("Futu receipt account does not match refresh")
                insert_operation_receipt_tx(
                    conn,
                    receipt_key=f"futu-refresh-quantity:{account}:{request_id}",
                    receipt_type="futu_refresh_quantity_changed",
                    payload=receipt_payload,
                    now=now.isoformat(),
                )
            delay = (1, 5, 15, 60)[min(int(row["attempt_count"]) - 1, 3)]
            # manual_cli requests are terminal on failure (state='completed' with result.success=False);
            # om_durable and futu_listener retain retry backoff (state='pending').
            next_state = (
                "completed"
                if (success or row["source"] == "manual_cli")
                else "pending"
            )
            conn.execute(
                """
                UPDATE futu_refresh_inbox SET state = ?, result_json = ?,
                    last_error = ?, next_attempt_at = ?, updated_at = ?
                WHERE account = ? AND request_id = ? AND state = 'running'
                """,
                (
                    next_state, canonical_json(stored_result),
                    None if success else str(result.get("error") or "sync unsuccessful"),
                    now.isoformat() if next_state == "completed" else (now + timedelta(minutes=delay)).isoformat(),
                    now.isoformat(),
                    account, request_id,
                ),
            )

    def get_futu_refresh(self, *, account: str, request_id: str) -> dict[str, Any] | None:
        conn_ctx = self._connect() if self.read_only else self._connect_inbox_accept()
        with conn_ctx as conn:
            row = conn.execute(
                "SELECT * FROM futu_refresh_inbox WHERE account = ? AND request_id = ?",
                (account, request_id),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        raw = item.pop("result_json")
        item["result"] = json.loads(raw) if raw is not None else None
        return item
