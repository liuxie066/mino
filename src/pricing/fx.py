"""FX rate service with memory and file fallback cache."""
from __future__ import annotations
import logging

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from src import config
from src.time_utils import bj_now_naive, bj_today

from .payload import positive_finite_decimal, remaining_timeout, sleep_with_deadline


_REQUIRED_RATES = ("USDCNY", "HKDCNY")
_HISTORICAL_CURRENCIES = frozenset({"CNY", "USD", "HKD"})
_HISTORICAL_LOOKBACK_DAYS = 14


class FxHistoricalRateUnavailableError(RuntimeError):
    """Raised when a traceable historical FX quote cannot be obtained."""

    def __init__(self, message: str, *, reason: str) -> None:
        self.reason = reason
        super().__init__(message)


def _canonical_rate_text(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


class FxRateService:
    """Fetch USD/HKD to CNY rates with a 24-hour cache and stale fallback."""

    def __init__(self, session, cache_file: Optional[Path] = None, *, cache_writes: bool = True):
        self.session = session
        self.cache_file = cache_file or (config.get_data_dir() / "rate_cache.json")
        self.cache_writes = cache_writes
        self._rate_cache: Dict[str, float] = {}
        self._rate_cache_time: Optional[datetime] = None
        self._rate_cache_sources: Dict[str, str] = {}

    @staticmethod
    def _evidence(sources: Dict[str, str], moment: Optional[datetime], status: str) -> Dict:
        observed = (
            (moment.replace(tzinfo=ZoneInfo("Asia/Shanghai")) if moment.tzinfo is None else moment)
            .astimezone(timezone.utc).isoformat()
            if moment else None
        )
        return {
            "sources": dict(sources), "observed_at_utc": observed,
            "cache_status": status, "is_stale": status == "stale_fallback",
        }

    @staticmethod
    def _validated_rates(rates) -> Optional[Dict[str, float]]:
        if not isinstance(rates, dict):
            return None
        try:
            return {
                key: float(positive_finite_decimal(rates[key], key))
                for key in _REQUIRED_RATES
            }
        except (KeyError, TypeError, ValueError):
            return None

    def load_cache_from_file(self) -> Optional[Dict]:
        try:
            if self.cache_file.exists():
                with open(self.cache_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return {
                    "rates": data.get("rates", {}),
                    "timestamp": data.get("timestamp"),
                    "sources": data.get("sources", {}),
                }
        except (json.JSONDecodeError, IOError) as e:
            logging.getLogger(__name__).warning(f"[警告] 加载汇率缓存文件失败: {e}")
        return None

    def save_cache_to_file(self, rates: Dict[str, float], sources: Optional[Dict[str, str]] = None) -> None:
        validated = self._validated_rates(rates)
        if validated is None:
            raise ValueError("cannot persist invalid FX rates")
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            now = bj_now_naive()
            data = {
                "rates": validated,
                "timestamp": now.isoformat(),
                "cached_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                "sources": sources or {},
            }
            with open(self.cache_file, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except IOError as e:
            logging.getLogger(__name__).warning(f"[警告] 保存汇率缓存文件失败: {e}")

    def fetch_exchange_rates(self, max_retries: int = 3, *, deadline: float | None = None) -> Dict[str, float]:
        rates, _evidence = self.fetch_exchange_rates_with_evidence(max_retries=max_retries, deadline=deadline, require_source=False)
        return rates

    def fetch_exchange_rates_with_evidence(self, max_retries: int = 3, *, deadline: float | None = None, require_source: bool = True) -> tuple[Dict[str, float], Dict]:
        now = bj_now_naive()
        memory_rates = self._validated_rates(self._rate_cache)
        if self._rate_cache_time and memory_rates is not None:
            if (now - self._rate_cache_time).total_seconds() < 86400 and (
                not require_source or all(
                    isinstance(self._rate_cache_sources.get(key), str)
                    and self._rate_cache_sources[key].strip()
                    for key in _REQUIRED_RATES
                )
            ):
                self._rate_cache = memory_rates
                return dict(memory_rates), self._evidence(self._rate_cache_sources, self._rate_cache_time, "memory")
        elif self._rate_cache_time:
            self._rate_cache_time = None

        file_cache = self.load_cache_from_file() if not self._rate_cache_time else None
        file_rates = self._validated_rates(file_cache.get("rates")) if file_cache else None
        file_sources = file_cache.get("sources", {}) if file_cache else {}
        if not isinstance(file_sources, dict):
            file_sources = {}
        file_cache_time = None
        if file_cache and file_cache.get("timestamp"):
            try:
                file_cache_time = datetime.fromisoformat(file_cache["timestamp"])
                if file_cache_time.tzinfo is not None:
                    file_cache_time = file_cache_time.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
            except (ValueError, TypeError):
                file_cache_time = None
        if file_rates is not None and file_cache_time is not None:
            if (now - file_cache_time).total_seconds() < 86400 and (
                not require_source or all(
                    isinstance(file_sources.get(key), str) and file_sources[key].strip()
                    for key in _REQUIRED_RATES
                )
            ):
                self._rate_cache = file_rates
                self._rate_cache_time = file_cache_time
                self._rate_cache_sources = file_sources
                logging.getLogger(__name__).info(
                    f"[汇率] 从文件加载缓存: USD/CNY={file_rates['USDCNY']}, "
                    f"HKD/CNY={file_rates['HKDCNY']}"
                )
                return dict(file_rates), self._evidence(file_sources, file_cache_time, "file")

        def fetch_single_rate(currency: str) -> tuple[float, str]:
            sources = (
                self._fetch_from_open_er_api,
                self._fetch_from_exchangerate_api,
                self._fetch_from_chinamoney,
                self._fetch_from_exchangerate_host,
            )
            last_error: Exception | None = None
            for source in sources:
                for attempt in range(max_retries):
                    try:
                        rate = source(currency, deadline=deadline)
                        return float(positive_finite_decimal(rate, f"{currency}CNY")), source.__name__
                    except Exception as exc:
                        last_error = exc
                        if attempt < max_retries - 1:
                            sleep_with_deadline(2 ** attempt, deadline)
            raise RuntimeError(f"all FX sources failed: {last_error}")

        try:
            usd, usd_source = fetch_single_rate("USD")
            hkd, hkd_source = fetch_single_rate("HKD")
            rates = {
                "USDCNY": round(usd, 4),
                "HKDCNY": round(hkd, 4),
            }
            validated = self._validated_rates(rates)
            if validated is None:
                raise RuntimeError("FX providers returned invalid rates")
            self._rate_cache = validated
            self._rate_cache_time = now
            self._rate_cache_sources = {"USDCNY": usd_source, "HKDCNY": hkd_source}
            if self.cache_writes:
                self.save_cache_to_file(validated, self._rate_cache_sources)
            logging.getLogger(__name__).info(f"[汇率] 已更新缓存: USD/CNY={validated['USDCNY']}, HKD/CNY={validated['HKDCNY']}")
            return dict(validated), self._evidence(self._rate_cache_sources, now, "provider")
        except Exception as exc:
            fallback_rates = memory_rates or file_rates
            fallback_time = self._rate_cache_time if memory_rates is not None else file_cache_time
            fallback_sources = self._rate_cache_sources if memory_rates is not None else file_sources
            if fallback_rates is not None:
                age_str = "未知"
                if fallback_time is not None:
                    age_str = f"{(now - fallback_time).total_seconds() / 3600:.1f}"
                logging.getLogger(__name__).warning(f"[⚠️ 警告] 获取实时汇率失败: {exc}")
                logging.getLogger(__name__).warning(
                    f"[⚠️ 警告] 使用 {age_str} 小时前的过期汇率: "
                    f"USD/CNY={fallback_rates['USDCNY']}, HKD/CNY={fallback_rates['HKDCNY']}"
                )
                self._rate_cache = fallback_rates
                self._rate_cache_time = fallback_time
                self._rate_cache_sources = fallback_sources
                return dict(fallback_rates), self._evidence(fallback_sources, fallback_time, "stale_fallback")
            self._rate_cache_time = None
            raise RuntimeError(f"获取汇率失败且没有可用缓存: {exc}") from exc

    def _fetch_from_open_er_api(self, currency: str, *, deadline: float | None = None) -> float:
        url = f"https://open.er-api.com/v6/latest/{currency}"
        response = self.session.get(url, timeout=remaining_timeout(deadline, 10))
        response.raise_for_status()
        data = response.json()
        if data.get("result") != "success":
            raise ValueError(f"open.er-api 返回异常: {data}")
        return data["rates"]["CNY"]

    def _fetch_from_exchangerate_api(self, currency: str, *, deadline: float | None = None) -> float:
        url = f"https://api.exchangerate-api.com/v4/latest/{currency}"
        response = self.session.get(url, timeout=remaining_timeout(deadline, 10))
        response.raise_for_status()
        return response.json()["rates"]["CNY"]

    def _fetch_from_chinamoney(self, currency: str, *, deadline: float | None = None) -> float:
        currency_pair = f"{currency}CNY"
        url = f"https://hq.sinajs.cn/list=fx_s{currency_pair.lower()}"
        response = self.session.get(
            url,
            timeout=remaining_timeout(deadline, 10),
            headers={"Referer": "https://finance.sina.com.cn"},
        )
        response.raise_for_status()
        content = response.text
        if "var hq_str_" in content:
            parts = content.split('"')[1].split(",")
            if len(parts) >= 8:
                return (float(parts[0]) + float(parts[2])) / 2
        raise ValueError(f"无法解析新浪汇率数据: {content[:100]}")

    def _fetch_from_exchangerate_host(self, currency: str, *, deadline: float | None = None) -> float:
        url = f"https://api.exchangerate.host/convert?from={currency}&to=CNY&amount=1"
        response = self.session.get(url, timeout=remaining_timeout(deadline, 10))
        response.raise_for_status()
        return response.json()["result"]

    def _parse_historical_series(
        self,
        payload: Any,
        *,
        end_date: date,
    ) -> Dict[str, Decimal]:
        if not isinstance(payload, dict):
            raise ValueError("historical FX payload must be a JSON object")
        raw_rates = payload.get("rates")
        if not isinstance(raw_rates, dict):
            raise ValueError("historical FX payload missing rates object")
        parsed: Dict[str, Decimal] = {}
        for day_key, entry in raw_rates.items():
            try:
                parsed_day = date.fromisoformat(str(day_key)[:10])
            except ValueError:
                continue
            if parsed_day.isoformat() != str(day_key) or parsed_day > end_date:
                continue
            if not isinstance(entry, dict) or "CNY" not in entry:
                continue
            rate = positive_finite_decimal(entry["CNY"], f"CNY@{day_key}")
            parsed[parsed_day.isoformat()] = rate
        return parsed

    def _fetch_historical_from_frankfurter_app(
        self,
        currency: str,
        start_date: date,
        end_date: date,
        *,
        deadline: float | None = None,
    ) -> tuple[Dict[str, Decimal], str]:
        url = (
            f"https://api.frankfurter.app/{start_date.isoformat()}..{end_date.isoformat()}"
            f"?from={currency}&to=CNY"
        )
        response = self.session.get(url, timeout=remaining_timeout(deadline, 10))
        response.raise_for_status()
        return self._parse_historical_series(response.json(), end_date=end_date), "ecb_frankfurter_app"

    def _fetch_historical_from_frankfurter_dev(
        self,
        currency: str,
        start_date: date,
        end_date: date,
        *,
        deadline: float | None = None,
    ) -> tuple[Dict[str, Decimal], str]:
        url = (
            f"https://api.frankfurter.dev/v1/{start_date.isoformat()}..{end_date.isoformat()}"
            f"?base={currency}&symbols=CNY"
        )
        response = self.session.get(url, timeout=remaining_timeout(deadline, 10))
        response.raise_for_status()
        return self._parse_historical_series(response.json(), end_date=end_date), "ecb_frankfurter_dev"

    def fetch_historical_rate_with_evidence(
        self,
        currency: str,
        flow_date: date | str,
        *,
        deadline: float | None = None,
        max_retries: int = 2,
        today: date | None = None,
    ) -> Dict[str, Any]:
        """Fetch a traceable historical FX quote for (currency, flow_date).

        Rules:
        - Never substitutes live /latest/ rates or stale 24h cache for historical dates.
        - Provider/network errors raise FxHistoricalRateUnavailableError(reason='provider_error')
          and are NEVER treated as a market holiday.
        - Only falls back to the latest valid prior quote date (< flow_date within 14 days)
          when the provider responds cleanly confirming no quote exists on flow_date
          (weekend or past non-quote holiday).
        """
        resolved_currency = str(currency or "").strip().upper()
        if resolved_currency not in _HISTORICAL_CURRENCIES:
            raise FxHistoricalRateUnavailableError(
                f"unsupported currency for historical FX: {currency!r}",
                reason="invalid_currency",
            )
        if isinstance(flow_date, datetime):
            parsed_date = flow_date.date()
        elif isinstance(flow_date, date):
            parsed_date = flow_date
        else:
            raw_date = str(flow_date or "").strip()
            if len(raw_date) != 10:
                raise FxHistoricalRateUnavailableError(
                    f"invalid flow_date: {flow_date!r}",
                    reason="invalid_date",
                )
            try:
                parsed_date = date.fromisoformat(raw_date)
            except ValueError as exc:
                raise FxHistoricalRateUnavailableError(
                    f"invalid flow_date: {flow_date!r}",
                    reason="invalid_date",
                ) from exc

        flow_iso = parsed_date.isoformat()
        fetched_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        if resolved_currency == "CNY":
            return {
                "currency": "CNY",
                "rate": "1",
                "flow_date": flow_iso,
                "quote_date": flow_iso,
                "fetched_at": fetched_at,
                "source": "cny_fixed",
                "evidence_type": "provider",
                "used_prior_quote_date": False,
            }

        today_bj = today if today is not None else bj_today()
        if parsed_date > today_bj:
            raise FxHistoricalRateUnavailableError(
                f"cannot resolve historical FX for future date {flow_iso}",
                reason="future_date",
            )

        start_date = parsed_date - timedelta(days=_HISTORICAL_LOOKBACK_DAYS)
        # Look ahead up to 7 days (capped at today_bj) so we can verify whether the provider
        # has published a strictly later trading day (confirming flow_date was a holiday/non-quote day),
        # rather than mistaking a lagged weekday for a holiday.
        query_end = min(parsed_date + timedelta(days=7), today_bj)
        providers = (
            self._fetch_historical_from_frankfurter_app,
            self._fetch_historical_from_frankfurter_dev,
        )
        series: Optional[Dict[str, Decimal]] = None
        provider_source: Optional[str] = None
        last_error: Optional[Exception] = None
        for provider in providers:
            for attempt in range(max(1, int(max_retries))):
                try:
                    series, provider_source = provider(
                        resolved_currency,
                        start_date,
                        query_end,
                        deadline=deadline,
                    )
                    fetched_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                    break
                except Exception as exc:
                    last_error = exc
                    if attempt < max(1, int(max_retries)) - 1:
                        sleep_with_deadline(min(1.0, 0.25 * (2 ** attempt)), deadline)
            if series is not None:
                break

        if series is None or provider_source is None:
            raise FxHistoricalRateUnavailableError(
                f"historical FX providers failed for {resolved_currency}@{flow_iso}: {last_error}",
                reason="provider_error",
            )

        if flow_iso in series:
            return {
                "currency": resolved_currency,
                "rate": _canonical_rate_text(series[flow_iso]),
                "flow_date": flow_iso,
                "quote_date": flow_iso,
                "fetched_at": fetched_at,
                "source": provider_source,
                "evidence_type": "provider",
                "used_prior_quote_date": False,
            }

        # No quote on flow_date itself. Only fall back to a prior valid quote date when
        # flow_date is a weekend OR the provider already published a strictly later quote date
        # (proving flow_date was genuinely skipped as a non-quote holiday, not merely lagged).
        has_later_quote = any(day > flow_iso for day in series)
        confirmed_no_quote = parsed_date.weekday() >= 5 or has_later_quote
        if not confirmed_no_quote:
            raise FxHistoricalRateUnavailableError(
                f"historical FX quote for {resolved_currency}@{flow_iso} is not published yet",
                reason="quote_not_published_yet",
            )

        prior_dates = sorted(day for day in series if day < flow_iso)
        if not prior_dates:
            raise FxHistoricalRateUnavailableError(
                f"no historical FX quote available within {_HISTORICAL_LOOKBACK_DAYS} days before {flow_iso}",
                reason="no_quote_in_window",
            )
        chosen_quote_date = prior_dates[-1]
        return {
            "currency": resolved_currency,
            "rate": _canonical_rate_text(series[chosen_quote_date]),
            "flow_date": flow_iso,
            "quote_date": chosen_quote_date,
            "fetched_at": fetched_at,
            "source": provider_source,
            "evidence_type": "provider",
            "used_prior_quote_date": True,
        }
