"""Controlled Agent web-evidence supplement bridge for missing historical quotes.

Security and privacy contract:
- Disabled by default (``pricing.historical_agent_supplement.enabled: false``)
  and completely independent from per-account ``auto_recovery``.
- Outbound payload strictly contains ONLY ``{symbol, market, trade_date}``
  inside ``items`` — never account IDs, holdings quantities, balances, paths,
  or credentials.
- Subprocess mode (``mode: "command"``) executes with ``shell=False`` and a
  minimal sanitized ``env`` allowlist stripping all ``MINO_*``, ``FEISHU_*``,
  ``FUTU_*``, ``FINNHUB_*``, token, secret, key, and account variables.
- Returned candidates are raw source evidence objects adjudicated solely by
  ``src.domain.nav.quote_evidence``; this bridge never certifies official
  status or upstream independence.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import subprocess
from typing import Any, Callable, Mapping, Optional, Sequence

from src import config
from src.domain.nav.quote_evidence import RawSourceEvidence


REQUEST_SCHEMA_VERSION = "mino.quote_supplement_request.v1"
DEFAULT_TIMEOUT_SECONDS = 20
DEFAULT_MAX_RESPONSE_BYTES = 512 * 1024
_BASE_SAFE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "TZ")
_FORBIDDEN_ENV_FRAGMENTS = (
    "MINO_",
    "PM_",
    "FEISHU",
    "FUTU",
    "FINNHUB",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "CREDENTIAL",
    "API_KEY",
    "ACCOUNT",
    "KEYCHAIN",
)


@dataclass(frozen=True)
class AgentSupplementConfig:
    enabled: bool = False
    mode: str = ""  # "command" | "http"
    command: tuple[str, ...] = field(default_factory=tuple)
    endpoint: str = ""
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
    allowed_env_keys: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_config(cls) -> "AgentSupplementConfig":
        raw = config.get("pricing.historical_agent_supplement") or {}
        if not isinstance(raw, Mapping):
            return cls()
        raw_cmd = raw.get("command")
        cmd: tuple[str, ...] = ()
        if isinstance(raw_cmd, (list, tuple)):
            cmd = tuple(str(part) for part in raw_cmd if str(part))
        raw_env = raw.get("allowed_env_keys") or ()
        env_keys = tuple(str(k) for k in raw_env if str(k)) if isinstance(raw_env, (list, tuple)) else ()
        return cls(
            enabled=(raw.get("enabled") is True),
            mode=str(raw.get("mode") or "").strip().lower(),
            command=cmd,
            endpoint=str(raw.get("endpoint") or "").strip(),
            timeout_seconds=max(1, int(raw.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)),
            max_response_bytes=max(1024, int(raw.get("max_response_bytes") or DEFAULT_MAX_RESPONSE_BYTES)),
            allowed_env_keys=env_keys,
        )


@dataclass(frozen=True)
class AgentSupplementResult:
    status: str  # ok | agent_supplement_disabled | agent_supplement_unconfigured | runner_failed | invalid_response
    candidates_by_key: dict[tuple[str, str, str], list[RawSourceEvidence]] = field(default_factory=dict)
    reason: str = ""
    guidance: str = ""
    request_payload: Optional[dict[str, Any]] = None


def build_sanitized_subprocess_env(
    *,
    base_env: Optional[Mapping[str, str]] = None,
    allowed_extra_keys: Sequence[str] = (),
) -> dict[str, str]:
    """Construct a minimal subprocess environment stripping all sensitive/account vars."""
    source = os.environ if base_env is None else base_env
    sanitized: dict[str, str] = {}
    for key in _BASE_SAFE_ENV_KEYS:
        if key in source:
            sanitized[key] = str(source[key])
    for key in allowed_extra_keys:
        upper = str(key).upper()
        if any(frag in upper for frag in _FORBIDDEN_ENV_FRAGMENTS):
            continue
        if key in source:
            sanitized[key] = str(source[key])
    return sanitized


def build_minimal_outbound_payload(
    items: Sequence[Mapping[str, str]],
) -> dict[str, Any]:
    """Strictly whitelist ONLY {symbol, market, trade_date} in outbound payload."""
    clean_items: list[dict[str, str]] = []
    for item in items:
        symbol = str(item.get("symbol") or "").strip()
        market = str(item.get("market") or "").strip().upper()
        trade_date = str(item.get("trade_date") or "").strip()[:10]
        if not symbol or not market or len(trade_date) != 10:
            raise ValueError("outbound quote supplement item requires symbol, market, and trade_date")
        clean_items.append({
            "symbol": symbol,
            "market": market,
            "trade_date": trade_date,
        })
    return {
        "schema_version": REQUEST_SCHEMA_VERSION,
        "items": clean_items,
    }


def _parse_response_candidates(
    raw_body: Mapping[str, Any],
) -> dict[tuple[str, str, str], list[RawSourceEvidence]]:
    grouped: dict[tuple[str, str, str], list[RawSourceEvidence]] = {}
    raw_candidates = raw_body.get("candidates")
    if not isinstance(raw_candidates, list):
        raise ValueError("supplement response must contain a 'candidates' list")
    for entry in raw_candidates:
        if not isinstance(entry, Mapping):
            continue
        sym = str(entry.get("symbol") or "").strip()
        mkt = str(entry.get("market") or "").strip().upper()
        day = str(entry.get("trade_date") or "").strip()[:10]
        if not sym or not mkt or len(day) != 10:
            continue
        evidence = RawSourceEvidence(
            source_url=str(entry.get("source_url") or ""),
            fetched_at=str(entry.get("fetched_at") or ""),
            format_kind=str(entry.get("format_kind") or ""),
            raw_payload=str(entry.get("raw_payload") or ""),
            raw_payload_sha256=(
                str(entry["raw_payload_sha256"]) if entry.get("raw_payload_sha256") is not None else None
            ),
            claimed_symbol=sym,
            claimed_market=mkt,
            claimed_trade_date=day,
            claimed_close=(
                str(entry["close_price"]) if entry.get("close_price") is not None else None
            ),
            claimed_currency=(
                str(entry["currency"]) if entry.get("currency") is not None else None
            ),
            claimed_adjustment_basis=(
                str(entry["adjustment_basis"]) if entry.get("adjustment_basis") is not None else None
            ),
            claimed_origin_vendor=(
                str(entry["origin_vendor"]) if entry.get("origin_vendor") is not None else None
            ),
            claimed_official=bool(entry.get("claimed_official", False)),
            evidence_ref=(
                str(entry["evidence_ref"]) if entry.get("evidence_ref") is not None else None
            ),
            price_scale_note=(
                str(entry["price_scale_note"]) if entry.get("price_scale_note") is not None else None
            ),
        )
        grouped.setdefault((sym, mkt, day), []).append(evidence)
    return grouped


class AgentQuoteSupplementService:
    """Executable controlled bridge to an external Agent quote-supplement runner."""

    def __init__(
        self,
        *,
        settings: Optional[AgentSupplementConfig] = None,
        http_sender: Optional[Callable[[str, dict[str, Any], int], bytes]] = None,
    ) -> None:
        self._settings = settings
        self._http_sender = http_sender

    @classmethod
    def from_config(cls) -> "AgentQuoteSupplementService":
        return cls(settings=AgentSupplementConfig.from_config())

    @property
    def settings(self) -> AgentSupplementConfig:
        if self._settings is not None:
            return self._settings
        return AgentSupplementConfig.from_config()

    def supplement(
        self,
        items: Sequence[Mapping[str, str]],
    ) -> AgentSupplementResult:
        cfg = self.settings
        if not cfg.enabled:
            return AgentSupplementResult(
                status="agent_supplement_disabled",
                reason="pricing.historical_agent_supplement.enabled is false",
                guidance="如需行情缺失自动触发 Agent 补证，请独立启用 pricing.historical_agent_supplement.enabled 并配置执行器。",
            )

        if not items:
            return AgentSupplementResult(status="ok", candidates_by_key={}, reason="no_items")

        payload = build_minimal_outbound_payload(items)

        if cfg.mode == "command":
            if not cfg.command:
                return AgentSupplementResult(
                    status="agent_supplement_unconfigured",
                    reason="command mode enabled but command is empty",
                    guidance="请在 pricing.historical_agent_supplement.command 配置受控补证命令。",
                    request_payload=payload,
                )
            return self._run_command(cfg, payload)

        if cfg.mode == "http":
            if not cfg.endpoint:
                return AgentSupplementResult(
                    status="agent_supplement_unconfigured",
                    reason="http mode enabled but endpoint is empty",
                    guidance="请在 pricing.historical_agent_supplement.endpoint 配置本地受控补证地址。",
                    request_payload=payload,
                )
            return self._run_http(cfg, payload)

        return AgentSupplementResult(
            status="agent_supplement_unconfigured",
            reason=f"unsupported or missing agent supplement mode: {cfg.mode!r}",
            guidance="请配置 pricing.historical_agent_supplement.mode 为 command 或 http，并提供对应执行器。",
            request_payload=payload,
        )

    def _run_command(
        self,
        cfg: AgentSupplementConfig,
        payload: dict[str, Any],
    ) -> AgentSupplementResult:
        stdin_bytes = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        safe_env = build_sanitized_subprocess_env(allowed_extra_keys=cfg.allowed_env_keys)
        try:
            proc = subprocess.run(
                list(cfg.command),
                input=stdin_bytes,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=safe_env,
                shell=False,
                timeout=cfg.timeout_seconds,
                check=False,
            )
        except Exception as exc:
            return AgentSupplementResult(
                status="runner_failed",
                reason=f"command_exec_failed:{type(exc).__name__}",
                request_payload=payload,
            )
        if proc.returncode != 0:
            return AgentSupplementResult(
                status="runner_failed",
                reason=f"command_exit_code:{proc.returncode}",
                request_payload=payload,
            )
        if len(proc.stdout) > cfg.max_response_bytes:
            return AgentSupplementResult(
                status="invalid_response",
                reason="response_exceeds_max_bytes",
                request_payload=payload,
            )
        try:
            parsed = json.loads(proc.stdout.decode("utf-8"))
            if not isinstance(parsed, Mapping):
                raise ValueError("top-level JSON must be an object")
            grouped = _parse_response_candidates(parsed)
        except Exception as exc:
            return AgentSupplementResult(
                status="invalid_response",
                reason=f"invalid_json_response:{type(exc).__name__}",
                request_payload=payload,
            )
        return AgentSupplementResult(
            status="ok",
            candidates_by_key=grouped,
            reason="ok",
            request_payload=payload,
        )

    def _run_http(
        self,
        cfg: AgentSupplementConfig,
        payload: dict[str, Any],
    ) -> AgentSupplementResult:
        try:
            if self._http_sender is not None:
                raw_bytes = self._http_sender(cfg.endpoint, payload, cfg.timeout_seconds)
            else:
                import requests

                resp = requests.post(
                    cfg.endpoint,
                    json=payload,
                    timeout=cfg.timeout_seconds,
                )
                resp.raise_for_status()
                raw_bytes = resp.content
        except Exception as exc:
            return AgentSupplementResult(
                status="runner_failed",
                reason=f"http_request_failed:{type(exc).__name__}",
                request_payload=payload,
            )
        if len(raw_bytes) > cfg.max_response_bytes:
            return AgentSupplementResult(
                status="invalid_response",
                reason="response_exceeds_max_bytes",
                request_payload=payload,
            )
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(parsed, Mapping):
                raise ValueError("top-level JSON must be an object")
            grouped = _parse_response_candidates(parsed)
        except Exception as exc:
            return AgentSupplementResult(
                status="invalid_response",
                reason=f"invalid_json_response:{type(exc).__name__}",
                request_payload=payload,
            )
        return AgentSupplementResult(
            status="ok",
            candidates_by_key=grouped,
            reason="ok",
            request_payload=payload,
        )
