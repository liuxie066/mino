"""Bounded, loopback-only single-writer transport and 3-DB ledger identity helpers.

Uses Python stdlib only; never exposes upstream diagnostics.
"""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit


LEDGER_FINGERPRINT_HEADER = "X-Mino-Ledger-Fingerprint"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def canonical_path_str(path: str | Path) -> str:
    """Return a symlink-resolved absolute path string safe for cross-process equality."""
    expanded = os.path.expanduser(str(path))
    return os.path.realpath(os.path.abspath(expanded))


def is_valid_ledger_fingerprint(value: object) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value))


def read_sqlite_database_id(sqlite_db_path: str | Path) -> str:
    """Read immutable `db_meta.database_id` from a SQLite primary DB in strict read-only mode."""
    resolved = Path(canonical_path_str(sqlite_db_path))
    if not resolved.is_file():
        raise FileNotFoundError(f"SQLite primary database not found: {resolved}")
    conn = sqlite3.connect(
        f"{resolved.as_uri()}?mode=ro",
        uri=True,
        timeout=5.0,
        isolation_level=None,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute(
            "SELECT value FROM db_meta WHERE key = 'database_id'"
        ).fetchone()
        if row is None or not str(row["value"] or "").strip():
            raise ValueError(f"SQLite database missing db_meta.database_id: {resolved}")
        return str(row["value"]).strip()
    finally:
        conn.close()


def compute_ledger_fingerprint(
    *,
    database_id: str,
    sqlite_db_path: str | Path,
    effects_db_path: str | Path,
    operation_state_db_path: str | Path,
) -> str:
    """Return an ASCII-safe 64-hex SHA-256 binding primary database_id and all 3 DB paths."""
    clean_id = str(database_id or "").strip()
    if not clean_id:
        raise ValueError("database_id must be non-empty")
    payload = {
        "database_id": clean_id,
        "sqlite_db_path": canonical_path_str(sqlite_db_path),
        "effects_db_path": canonical_path_str(effects_db_path),
        "operation_state_db_path": canonical_path_str(operation_state_db_path),
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def resolve_ledger_identity(
    *,
    sqlite_db_path: str | Path,
    effects_db_path: str | Path,
    operation_state_db_path: str | Path,
    data_dir: str | Path | None = None,
) -> dict[str, str]:
    """Read live SQLite database_id and return canonical 3-DB identity + fingerprint."""
    database_id = read_sqlite_database_id(sqlite_db_path)
    canon_sqlite = canonical_path_str(sqlite_db_path)
    canon_effects = canonical_path_str(effects_db_path)
    canon_op = canonical_path_str(operation_state_db_path)
    fingerprint = compute_ledger_fingerprint(
        database_id=database_id,
        sqlite_db_path=canon_sqlite,
        effects_db_path=canon_effects,
        operation_state_db_path=canon_op,
    )
    out: dict[str, str] = {
        "storage_backend": "sqlite",
        "database_id": database_id,
        "sqlite_db_path": canon_sqlite,
        "effects_db_path": canon_effects,
        "operation_state_db_path": canon_op,
        "ledger_fingerprint": fingerprint,
    }
    if data_dir is not None:
        out["data_dir"] = canonical_path_str(data_dir)
    return out


def validate_api_base_url(value: str, web_port: int) -> str:
    try:
        if not isinstance(value, str) or '%' in value or any(c.isspace() for c in value):
            raise ValueError
        url = urlsplit(value)
        if (url.scheme != 'http' or not value.startswith('http://') or url.username is not None
                or url.password is not None or url.path or url.query or url.fragment
                or '?' in value or '#' in value or url.port is None
                or not 1 <= url.port <= 65535 or url.port == web_port
                or not ipaddress.ip_address(url.hostname).is_loopback):
            raise ValueError
        return value
    except (ValueError, TypeError):
        raise ValueError('web.api_base_url 必须为不同端口的数值回环 HTTP 地址') from None


class WriteError(Exception):
    def __init__(self, status=503, code='WRITE_BACKEND_UNAVAILABLE', message='写入服务暂不可用，请稍后重试，只读页面不受影响'):
        self.status, self.code, self.message = status, code, message
        super().__init__(message)


def mapped_error(status, code, *, holding=False):
    if status == 422 and (code in {'INVALID_HOLDING_PAYLOAD', 'INVALID_BROKER_IDENTITY'} or
                          holding and code in {'NUMERIC_PRECISION_EXCEEDED', 'CASH_PRECISION_EXCEEDED', 'INVALID_REQUEST'}):
        return WriteError(422, code, '持仓填写内容不符合要求，请核对券商、代码、类型、币种、数量、成本与合约乘数')
    groups = [
        ({'LEDGER_MISMATCH'}, 409, 'LEDGER_MISMATCH', 'Web 与写入 API 指向不同账本，已拒绝写入；只读页面不受影响'),
        ({'LEGACY_ASSET_ID_CONFLICT'}, 409, 'LEGACY_ASSET_ID_CONFLICT', '该券商下已存在旧格式同标的代码，请先清理或迁移旧记录后再新增'),
        ({'RESERVED_FUTU_ASSET'}, 422, 'RESERVED_FUTU_ASSET', '富途在途资产为只读，无法手工维护'),
        ({'EFFECT_PREVIEW_STALE', 'HOLDING_MUTATION_CONFLICT'}, 409, 'EFFECT_PREVIEW_STALE', '预览依据已变化，请刷新后重新预览'),
        ({'PRECEDING_NAV_REQUIRED'}, 409, 'PRECEDING_NAV_REQUIRED', '缺少前一日正式净值，请先补齐后再确认'),
        ({'NEGATIVE_CASH_BALANCE'}, 422, 'NEGATIVE_CASH_BALANCE', '现金余额不足，确认后的余额不能为负'),
        ({'FUTU_VOUCHER_REQUIRED'}, 422, 'FUTU_VOUCHER_REQUIRED', '当前属于异常核对场景，请补充填写富途凭证编号'),
        ({'FUTU_SYNC_REQUIRED'}, 409, 'FUTU_SYNC_REQUIRED', '尚未等到入账日之后的富途已核验余额同步，请等待同步完成后再确认'),
        ({'FUTU_POSTING_ALREADY_CLAIMED'}, 409, 'FUTU_POSTING_ALREADY_CLAIMED', '该笔富途入账记录已被其他现金流认领，请核对凭证编号避免重复'),
        ({'INVALID_EFFECT_INPUT'}, 422, 'INVALID_EFFECT_INPUT', '请核对现金处理方式、富途入账日期或凭证信息'),
        ({'SERVICE_BACKUP_QUIESCING'}, 503, 'WRITE_BACKEND_QUIESCING', '系统正在执行数据备份，请稍后再试'),
        ({'UNSUPPORTED_STORAGE_BACKEND'}, 503, 'WRITE_BACKEND_UNAVAILABLE', '当前存储后端暂不支持写入操作'),
        ({'ACCOUNT_NOT_FOUND'}, 404, 'ACCOUNT_NOT_FOUND', '未找到该账户'),
        ({'ACCOUNT_ARCHIVED'}, 409, 'ACCOUNT_ARCHIVED', '该账户已归档，无法写入'),
        ({'CASH_FLOW_DEDUP_CONFLICT', 'CASH_FLOW_PENDING_DUPLICATE', 'CASH_FLOW_STALE_DEDUP_CONFLICT'}, 409, 'CASH_FLOW_DUPLICATE', '同日期、同券商、同币种、同金额的现金流已存在或待核实'),
        ({'CASH_FLOW_REQUEST_ID_CONFLICT', 'CASH_FLOW_IDENTITY_CONFLICT'}, 409, 'IDEMPOTENCY_CONFLICT', '重复提交标识冲突，请刷新后重试'),
        ({'CASH_FLOW_VERSION_CONFLICT', 'HOLDING_VERSION_CONFLICT'}, 409, 'VERSION_CONFLICT', '该记录已被其他操作更新，请刷新后重试'),
        ({'FX_CONFIRMATION_CONFLICT'}, 409, 'FX_CONFIRMATION_CONFLICT', '汇率确认记录已变化或存在冲突，请刷新后核对'),
        ({'CASH_FLOW_ROW_DRIFTED'}, 409, 'CASH_FLOW_ROW_DRIFTED', '保存期间该笔现金流内容已发生变更，请刷新后重试'),
        ({'EFFECT_APPLYING_IN_PROGRESS'}, 409, 'EFFECT_IN_PROGRESS', '该记录关联的现金变动正在处理中，暂不可修改或删除'),
        ({'EFFECT_COMPENSATION_PENDING'}, 409, 'EFFECT_COMPENSATION_PENDING', '确认执行未完全成功，已进入失败待人工核查状态，请刷新后核对现金余额与待处理记录'),
        ({'EFFECT_CORRECTION_REQUIRED'}, 409, 'EFFECT_CORRECTION_REQUIRED', '确认期间现金流来源已变化，已生成新的修正待核对项，请刷新后核对'),
        ({'EFFECT_ALREADY_FINALIZED'}, 409, 'EFFECT_ALREADY_FINALIZED', '该条现金影响此前已完成确认，请刷新查看最新状态'),
        ({'FUTU_MANAGED_HOLDING_READONLY', 'AMBIGUOUS_FUTU_BROKER_ALIAS'}, 409, 'FUTU_HOLDING_READONLY', '富途同步持仓为只读，无法手工修改或删除'),
        ({'AMBIGUOUS_BROKER_NAME'}, 409, 'BROKER_NAME_CONFLICT', '券商名称存在拼写或空格冲突，请使用统一名称'),
        ({'HOLDING_ALREADY_EXISTS'}, 409, 'HOLDING_ALREADY_EXISTS', '该券商下已存在相同代码的持仓，请直接编辑原记录'),
        ({'CASH_FLOW_NOT_FOUND', 'HOLDING_NOT_FOUND', 'EFFECT_NOT_FOUND'}, 404, 'RECORD_NOT_FOUND', '未找到对应的记录，可能已被删除'),
    ]
    for codes, target_status, target, message in groups:
        if code in codes:
            return WriteError(target_status, target, message)
    if status == 422 and isinstance(code, str) and ((code.startswith('INVALID_') and code != 'INVALID_REQUEST') or code in {'NUMERIC_PRECISION_EXCEEDED', 'CASH_PRECISION_EXCEEDED', 'NON_CANONICAL_FUTU_BROKER'}):
        return WriteError(422, code, '填写内容不符合要求，请核对日期、金额、券商及汇率证据')
    if status == 409:
        return WriteError(409, 'EFFECT_REVIEW_REQUIRED', '记录状态或核对依据已变化，请刷新后重新预览')
    if status in (400, 422):
        return WriteError(422, 'INVALID_REQUEST', '请核对填写内容与确认选项')
    return WriteError()


class WriteClient:
    def __init__(
        self,
        api_base_url,
        web_port,
        *,
        sqlite_db_path: str | Path | None = None,
        effects_db_path: str | Path | None = None,
        operation_state_db_path: str | Path | None = None,
        ledger_fingerprint: str | None = None,
    ):
        self.url = urlsplit(validate_api_base_url(api_base_url, web_port))
        self.sqlite_db_path = Path(sqlite_db_path) if sqlite_db_path is not None else None
        self.effects_db_path = Path(effects_db_path) if effects_db_path is not None else None
        self.operation_state_db_path = Path(operation_state_db_path) if operation_state_db_path is not None else None
        self._static_ledger_fingerprint = ledger_fingerprint

    def _current_ledger_fingerprint(self) -> str:
        if self.sqlite_db_path is not None and self.effects_db_path is not None and self.operation_state_db_path is not None:
            try:
                identity = resolve_ledger_identity(
                    sqlite_db_path=self.sqlite_db_path,
                    effects_db_path=self.effects_db_path,
                    operation_state_db_path=self.operation_state_db_path,
                )
                return str(identity['ledger_fingerprint'])
            except Exception:
                raise WriteError(409, 'LEDGER_MISMATCH', '无法核验本地账本身份，已拒绝写入；只读页面不受影响') from None
        if is_valid_ledger_fingerprint(self._static_ledger_fingerprint):
            return str(self._static_ledger_fingerprint)
        raise WriteError(409, 'LEDGER_MISMATCH', '缺少本地账本身份绑定，已拒绝写入；只读页面不受影响')

    def fetch_ledger_identity(self, *, timeout: float = 2.0) -> dict | None:
        """Query loopback `/internal/web/v2/ledger-identity` without proxies or redirects."""
        connection = http.client.HTTPConnection(self.url.hostname, self.url.port, timeout=timeout)
        try:
            connection.connect()
            connection.sock.settimeout(timeout)
            connection.request('GET', '/internal/web/v2/ledger-identity')
            response = connection.getresponse()
            raw = response.read(65537)
            if response.status != 200 or len(raw) > 65536:
                return None
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get('success') is not True:
                return None
            return data
        except (OSError, ValueError, http.client.HTTPException):
            return None
        finally:
            connection.close()

    def request(self, method, path, payload, username):
        # http.client connects directly: no environment proxies, DNS or redirect following.
        if (
            any(seg in {'.', '..'} for seg in path.split('/'))
            or not re.fullmatch(r'/internal/web/v2/accounts/[a-z0-9_-]+/(?:cash-flows|holdings)(?:/reconcile-fx|/[A-Za-z0-9_.:-]+(?:/delete-preview)?|/effects/[A-Za-z0-9_.:-]+/(?:preview|confirm))?', path)
        ):
            raise WriteError(422, 'INVALID_REQUEST', '请求参数格式不正确')
        ledger_fingerprint = self._current_ledger_fingerprint()
        actor = 'mino_web:' + re.sub(r'[^A-Za-z0-9_.@-]', '_', username)[:64]
        connection = http.client.HTTPConnection(self.url.hostname, self.url.port, timeout=3)
        try:
            connection.connect()
            connection.sock.settimeout(15)
            connection.request(
                method,
                path,
                json.dumps(payload),
                {
                    'Content-Type': 'application/json',
                    'X-Mino-Actor': actor,
                    LEDGER_FINGERPRINT_HEADER: ledger_fingerprint,
                },
            )
            response = connection.getresponse()
            raw = response.read(1048577)
            if len(raw) > 1048576:
                raise WriteError()
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise WriteError()
            if not 200 <= response.status < 300 or data.get('success') is False:
                if response.status == 404 and data.get('error_code') is None and data.get('code') is None:
                    raise WriteError(409, 'LEDGER_MISMATCH', '写入 API 不支持账本身份核验，已拒绝写入；只读页面不受影响')
                raise mapped_error(response.status, data.get('error_code') or data.get('code'), holding='/holdings' in path)
            # Remove optional internal discovery diagnostics even on successful writes.
            return response.status, {k: v for k, v in data.items() if k not in {'discovery_error', 'error', 'message'}}
        except WriteError:
            raise
        except (OSError, ValueError, http.client.HTTPException):
            raise WriteError() from None
        finally:
            connection.close()
