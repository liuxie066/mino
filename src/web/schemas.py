"""Small response helpers; money is serialized as exact decimal text."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo("Asia/Shanghai")


def decimal_value(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def number(value, places=None):
    value = decimal_value(value)
    if value is None:
        return None
    if places is not None:
        value = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    return format(value, 'f')


def utc(value, *, naive_tz=None):
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if result.tzinfo is None:
            if naive_tz is None:
                return None
            result = result.replace(tzinfo=naive_tz)
        return result.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def timestamp(value, *, naive_tz=None):
    parsed = utc(value, naive_tz=naive_tz)
    return parsed.isoformat().replace('+00:00', 'Z') if parsed else None


def beijing(value, *, naive_tz=None):
    parsed = utc(value, naive_tz=naive_tz)
    return parsed.astimezone(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M BJ') if parsed else None


def reason(code, label=None):
    labels = {
        'MISSING_INCEPTION_ANCHOR': '缺少起始基准净值',
        'MISSING_INITIAL_VALUE_ANCHOR': '缺少有效初始本金基准',
        'UNPRICED_ASSET': '该资产尚未估值',
        'VALUATION_BREAKDOWN_UNAVAILABLE': '暂无可靠估值明细',
        'PENDING_RECONCILIATION': '数据待补齐核实',
    }
    return {'code': code, 'label': label or labels.get(code, '暂无可靠数据')}
