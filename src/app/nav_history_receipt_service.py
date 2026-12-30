"""Send one consolidated Feishu receipt after a real daily NAV job."""
from __future__ import annotations

import math
import re
from datetime import date, datetime
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from src import config
from src.feishu.errors import FeishuMessageNotSent
from src.feishu_client import FeishuClient


_BEIJING = ZoneInfo("Asia/Shanghai")
_MAX_HOLDINGS_ACTION_ITEMS_PER_SCOPE = 5
_MISSING = "—"
_FULLWIDTH_SPACE = "\u3000"
_BLOCKING_STATUSES = {
    "failed",
    "partial",
    "cash_flow_check_failed",
    "cash_flow_error",
    "cash_flow_pending",
    "nav_history_duplicate",
    "recovery_required",
    "existing_nav_not_final",
    "holdings_confirmation_required",
    "holdings_evidence_unavailable",
    "holdings_preflight_failed",
}
_FAILURE_IMPACT_BY_STATUS = {
    "recovery_required": "快照待恢复，净值未完整落盘",
    "existing_nav_not_final": "已有净值未定稿，未覆盖写入",
    "nav_history_duplicate": "历史净值存在重复记录，未写入净值",
    "holdings_confirmation_required": "持仓变更待确认，未写入净值",
    "holdings_evidence_unavailable": "持仓证据不可用，未写入净值",
    "holdings_preflight_failed": "持仓预检失败，未写入净值",
    "cash_flow_pending": "现金流待确认，未写入净值",
    "cash_flow_error": "现金流校验失败，未写入净值",
    "cash_flow_check_failed": "现金流校验失败，未写入净值",
}
_PRICE_SUMMARY_RE = re.compile(
    r"^\[价格汇总\]\s*"
    r"realtime=(?P<realtime>\d+),\s*"
    r"cache=(?P<cache>\d+),\s*"
    r"stale_fallback=(?P<stale>\d+),\s*"
    r"missing=(?P<missing>\d+)"
    r"(?:,\s*run_reused=(?P<run_reused>\d+))?"
)
_PRICE_MISSING_ERROR_MARKERS = (
    "missing snapshot price",
    "holding snapshot price fields are required",
    "价格缺失",
    "unpriced",
)
_PRICE_MISSING_CATEGORIES = frozenset({
    "missing_snapshot_price",
    "option_close_unavailable",
})
_PRICE_STALE_CATEGORIES = frozenset({
    "option_fx_stale",
})


def _nonnegative_int(value: Any, *, default: int = 0) -> int:
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return max(int(default), 0)


def _flat_text(value: Any) -> str:
    text = "" if value is None else str(value)
    return " · ".join(part.strip() for part in text.splitlines() if part.strip())


def _is_snapshot_failure(item: dict[str, Any]) -> bool:
    status = str(item.get("status") or "")
    nav_result = item.get("nav_result") if isinstance(item.get("nav_result"), dict) else {}
    return (
        status == "recovery_required"
        or item.get("snapshot_persisted") is False
        or str(item.get("snapshot_status") or "") == "failed"
        or nav_result.get("snapshot_persisted") is False
        or str(nav_result.get("snapshot_status") or "") == "failed"
    )


def _is_nav_persisted_failure(item: dict[str, Any]) -> bool:
    return _is_snapshot_failure(item) or item.get("nav_persisted") is True


def _has_explicit_write_failure(item: dict[str, Any]) -> bool:
    nav_result = item.get("nav_result") if isinstance(item.get("nav_result"), dict) else {}
    nav_status = str(nav_result.get("status") or "")
    return (
        item.get("nav_persisted") is False
        or _is_snapshot_failure(item)
        or nav_result.get("success") is False
        or nav_status in _BLOCKING_STATUSES
    )


def _extract_holdings_digest(item: dict[str, Any]) -> str:
    holdings_snapshot = item.get("holdings_snapshot")
    nav_result = item.get("nav_result") if isinstance(item.get("nav_result"), dict) else {}
    nav_result_snapshot = nav_result.get("holdings_snapshot")
    raw_digest = (
        item.get("holdings_digest")
        or (
            holdings_snapshot.get("normalized_holdings_digest")
            if isinstance(holdings_snapshot, dict)
            else None
        )
        or item.get("normalized_holdings_digest")
        or item.get("raw_record_digest")
        or nav_result.get("holdings_digest")
        or (
            nav_result_snapshot.get("normalized_holdings_digest")
            if isinstance(nav_result_snapshot, dict)
            else None
        )
        or nav_result.get("normalized_holdings_digest")
    )
    return _flat_text(raw_digest)[:12] if raw_digest else ""


def _parse_iso_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value or "").strip()
    if len(raw) < 10 or raw.lower() == "unknown":
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _format_nav_date_label(value: Any, *, reference_year: int) -> str:
    parsed = _parse_iso_date(value)
    if parsed is None:
        return ""
    if parsed.year == reference_year:
        return f"{parsed.month}月{parsed.day}日"
    return f"{parsed.year}年{parsed.month}月{parsed.day}日"


def _format_timestamp(now: datetime) -> str:
    return f"{now.month}月{now.day}日 {now.strftime('%H:%M')} 北京时间"


class NavHistoryReceiptService:
    """Best-effort NAV receipt; notification failure never rewrites job status."""

    def __init__(
        self,
        *,
        app_id: Optional[str] = None,
        app_secret: Optional[str] = None,
        open_id: Optional[str] = None,
        client_factory: Callable[..., Any] = FeishuClient,
        now_factory: Optional[Callable[[], datetime]] = None,
    ):
        try:
            notifications_enabled = config.feishu_notifications_enabled()
        except ValueError:
            notifications_enabled = False
        self.app_id = (
            app_id
            if app_id is not None
            else (config.get("feishu.agent.app_id") if notifications_enabled else None)
        )
        self.app_secret = (
            app_secret
            if app_secret is not None
            else (config.get("feishu.agent.app_secret") if notifications_enabled else None)
        )
        self.open_id = (
            open_id
            if open_id is not None
            else (config.get("feishu.agent.open_id") if notifications_enabled else None)
        )
        self.client_factory = client_factory
        self.now_factory = now_factory or (lambda: datetime.now(_BEIJING))

    def send(self, job_result: dict[str, Any]) -> dict[str, Any]:
        if bool(job_result.get("dry_run", True)):
            return {
                "success": True,
                "status": "skipped",
                "channel": "feishu",
                "bot": "mino",
                "reason": "dry_run",
            }
        try:
            notifications_enabled = config.feishu_notifications_enabled()
        except ValueError as exc:
            return {
                "success": False,
                "status": "failed",
                "delivery_state": "failed",
                "channel": "feishu",
                "bot": "mino",
                "error": str(exc),
            }
        if not notifications_enabled:
            return {
                "success": True,
                "status": "skipped",
                "delivery_state": "skipped",
                "channel": "feishu",
                "bot": "mino",
                "reason": "notifications_disabled",
            }

        missing = [
            key
            for key, value in (
                ("feishu.agent.app_id", self.app_id),
                ("feishu.agent.app_secret", self.app_secret),
                ("feishu.agent.open_id", self.open_id),
            )
            if not config.is_non_blank_str(value)
        ]
        if missing:
            return {
                "success": False,
                "status": "failed",
                "delivery_state": "failed",
                "channel": "feishu",
                "bot": "mino",
                "error": f"missing receipt config: {', '.join(missing)}",
            }

        try:
            markdown = self.build_message(job_result, executed_at=self.now_factory())
            client = self.client_factory(
                app_id=str(self.app_id),
                app_secret=str(self.app_secret),
            )
        except Exception as exc:
            return {
                "success": False,
                "status": "failed",
                "delivery_state": "failed",
                "channel": "feishu",
                "bot": "mino",
                "error": str(exc) or type(exc).__name__,
            }

        try:
            sent = client.send_post_message(
                open_id=str(self.open_id),
                markdown=markdown,
            )
            return {
                "success": True,
                "status": "sent",
                "delivery_state": "accepted",
                "channel": "feishu",
                "bot": "mino",
                "message_id": sent.get("message_id"),
            }
        except Exception as exc:
            delivery_state = "failed" if isinstance(exc, FeishuMessageNotSent) else "unknown"
            return {
                "success": False,
                "status": delivery_state,
                "delivery_state": delivery_state,
                "channel": "feishu",
                "bot": "mino",
                "error": str(exc) or type(exc).__name__,
            }

    @classmethod
    def build_message(
        cls,
        job_result: dict[str, Any],
        *,
        executed_at: Optional[datetime] = None,
    ) -> str:
        items = [item for item in list(job_result.get("items") or []) if isinstance(item, dict)]
        written_items = [item for item in items if cls._item_category(item) == "written"]
        skipped_items = [item for item in items if cls._item_category(item) == "skipped"]
        failed_items = [item for item in items if cls._item_category(item) == "failed"]

        written, skipped, failed = cls._counts(job_result, items)
        now = executed_at or datetime.now(_BEIJING)
        if now.tzinfo is None:
            now = now.replace(tzinfo=_BEIJING)
        else:
            now = now.astimezone(_BEIJING)

        date_label = _format_nav_date_label(job_result.get("date"), reference_year=now.year)
        price_info = cls._extract_price_and_warnings(
            items,
            relevant_items=[*written_items, *failed_items],
        )
        price_totals = price_info["totals"]
        warnings = price_info["warnings"]
        price_state = cls._price_state(price_info)
        holdings_rows, has_holdings_issues = cls._holdings_preflight_rows(job_result, items)

        top_status = str(job_result.get("status") or "")
        top_level_failed = job_result.get("success") is False or top_status in _BLOCKING_STATUSES
        top_level_skipped = top_status.startswith("skipped_")
        has_top_level_contradiction = bool(items) and (
            (top_level_failed and failed == 0)
            or (top_level_skipped and (written > 0 or failed > 0))
        )

        has_price_issue = price_state in {"abnormal", "stale"}
        has_warnings = bool(warnings)
        is_clean_normal = (
            failed == 0
            and skipped == 0
            and written > 0
            and not top_level_failed
            and not has_top_level_contradiction
            and not has_price_issue
            and not has_warnings
            and not has_holdings_issues
        )
        include_diagnostics = not is_clean_normal

        title = cls._format_title(
            job_result,
            date_label=date_label,
            failed_items=failed_items,
            written=written,
            skipped=skipped,
            failed=failed,
            has_attention=has_price_issue or has_warnings or has_holdings_issues,
            has_top_level_contradiction=has_top_level_contradiction,
        )
        summary_line = cls._format_summary_line(
            job_result,
            items=items,
            failed_items=failed_items,
            written=written,
            skipped=skipped,
            failed=failed,
            price_state=price_state,
            warning_count=len(warnings),
            has_holdings_issues=has_holdings_issues,
            has_top_level_contradiction=has_top_level_contradiction,
        )

        blocks: list[list[str]] = [[f"# {title}", summary_line]]

        # 1. Top-level diagnostics when no per-account items exist or when
        #    top-level status/success contradicts the item outcomes.
        if not items or has_top_level_contradiction:
            top_block = cls._top_level_detail_block(
                job_result,
                skipped=skipped,
                failed=failed,
                has_contradiction=has_top_level_contradiction,
            )
            if top_block:
                blocks.append(top_block)

        # 2. Failed accounts upfront (reason and impact first).
        for item in failed_items:
            blocks.append(cls._item_rows(item, include_diagnostics=True))

        # 3. Holdings preflight summary / blockers before written accounts.
        if holdings_rows:
            blocks.append(["## Holdings 预检", *holdings_rows])

        # 4. Abnormal/stale prices upfront before written accounts.
        if has_price_issue:
            blocks.append(cls._price_issue_block(price_info=price_info))

        # 5. Extra warnings upfront before written accounts.
        if warnings:
            blocks.append(["## 告警", *warnings])

        # 6. Skipped accounts upfront before written accounts.
        for item in skipped_items:
            blocks.append(cls._item_rows(item, include_diagnostics=True))

        # 7. Written account cards.
        has_missing_metric = False
        for item in written_items:
            written_rows = cls._item_rows(item, include_diagnostics=include_diagnostics)
            if any(_MISSING in row for row in written_rows):
                has_missing_metric = True
            blocks.append(written_rows)

        # 8. Footer block.
        footer: list[str] = []
        if written_items:
            footer.append("现金含在途资产")
            if has_missing_metric:
                footer.append("— 表示当前缺少对应口径数据")
        if price_state == "normal":
            footer.append(cls._format_price_counts(price_totals))
        run_id = _flat_text(job_result.get("run_id"))
        if include_diagnostics and run_id:
            footer.append(f"Run ID{_FULLWIDTH_SPACE}{run_id}")
        footer.append(_format_timestamp(now))
        blocks.append(footer)

        return "\n\n".join("\n".join(block) for block in blocks if block).strip()

    @staticmethod
    def _item_category(item: dict[str, Any]) -> str:
        status = str(item.get("status") or "")
        if (
            item.get("success") is False
            or status in _BLOCKING_STATUSES
            or _has_explicit_write_failure(item)
        ):
            return "failed"
        if status == "written":
            return "written"
        if status.startswith("skipped_"):
            return "skipped"
        return "failed"

    @classmethod
    def _counts(cls, job_result: dict[str, Any], items: list[dict[str, Any]]) -> tuple[int, int, int]:
        written = 0
        skipped = 0
        failed = 0
        for item in items:
            category = cls._item_category(item)
            if category == "written":
                written += 1
            elif category == "skipped":
                skipped += 1
            else:
                failed += 1
        if not items:
            status = str(job_result.get("status") or "")
            if job_result.get("success") is False or status in _BLOCKING_STATUSES:
                failed = 1
            elif status.startswith("skipped_"):
                skipped = 1
        return written, skipped, failed

    @staticmethod
    def _price_state(price_info: dict[str, Any]) -> Optional[str]:
        totals = price_info["totals"]
        if (
            totals["missing"]
            or price_info["has_explicit_missing"]
            or price_info["has_explicit_fx_stale"]
        ):
            return "abnormal"
        if totals["stale"]:
            return "stale"
        if not any(totals.values()):
            return None
        if not price_info["all_relevant_covered"]:
            return "incomplete"
        return "normal"

    @staticmethod
    def _format_price_counts(price_totals: dict[str, int]) -> str:
        parts = [f"实时价格 {price_totals['realtime']}"]
        if price_totals["cache"]:
            parts.append(f"缓存 {price_totals['cache']}")
        if price_totals["stale"]:
            parts.append(f"过期回退 {price_totals['stale']}")
        if price_totals["missing"]:
            parts.append(f"缺失 {price_totals['missing']}")
        if price_totals["run_reused"]:
            parts.append(f"同轮复用 {price_totals['run_reused']}")
        return " · ".join(parts)

    @classmethod
    def _price_issue_block(
        cls,
        *,
        price_info: dict[str, Any],
    ) -> list[str]:
        price_totals = price_info["totals"]
        price_account_issues = price_info["account_issues"]
        if price_totals["missing"] or price_info["has_explicit_missing"]:
            rows = [
                "## 价格异常",
                "部分持仓缺价，估值可能偏差",
            ]
        elif price_info["has_explicit_fx_stale"]:
            rows = [
                "## 价格异常",
                "期权汇率已过期，估值受阻",
            ]
        else:
            rows = [
                "## 价格需关注",
                "部分持仓沿用旧价，估值可能滞后",
            ]
        if price_account_issues:
            rows.append(" · ".join(price_account_issues))
        if price_info["has_summary"]:
            rows.append(cls._format_price_counts(price_totals))
        return rows

    @staticmethod
    def _format_title(
        job_result: dict[str, Any],
        *,
        date_label: str,
        failed_items: list[dict[str, Any]],
        written: int,
        skipped: int,
        failed: int,
        has_attention: bool,
        has_top_level_contradiction: bool,
    ) -> str:
        prefix = date_label
        if has_top_level_contradiction:
            return f"⚠️ {prefix}净值状态待核实"
        if failed and (written or skipped):
            return f"⚠️ {prefix}净值部分失败"
        if failed and failed_items and any(
            _is_nav_persisted_failure(item) or str(item.get("status") or "") == "partial"
            for item in failed_items
        ):
            if all(str(item.get("status") or "") == "recovery_required" for item in failed_items):
                return f"❌ {prefix}净值记录失败"
            return f"⚠️ {prefix}净值部分失败"
        if failed or job_result.get("success") is False:
            return f"❌ {prefix}净值记录失败"
        if written:
            emoji = "⚠️" if has_attention else "✅"
            return f"{emoji} {prefix}净值已记录"
        if skipped:
            return f"⏭ {prefix}无需记录" if prefix else "⏭ 净值无需记录"
        return f"⚠️ {prefix}净值状态待核实"

    @staticmethod
    def _format_summary_line(
        job_result: dict[str, Any],
        *,
        items: list[dict[str, Any]],
        failed_items: list[dict[str, Any]],
        written: int,
        skipped: int,
        failed: int,
        price_state: Optional[str],
        warning_count: int,
        has_holdings_issues: bool,
        has_top_level_contradiction: bool,
    ) -> str:
        parts: list[str] = []
        if has_top_level_contradiction:
            parts.append("任务状态矛盾 · 待核实")
            if failed:
                parts.append(f"失败 {failed}")
            if skipped:
                parts.append(f"跳过 {skipped}")
            if written:
                parts.append(f"成功 {written}")
        elif failed and (written or skipped):
            parts.append(f"失败 {failed}")
            if skipped:
                parts.append(f"跳过 {skipped}")
            if written:
                parts.append(f"成功 {written}")
        elif failed or job_result.get("success") is False:
            if not items:
                parts.append("任务执行失败 · 本次未写入净值")
            elif failed_items and all(
                str(item.get("status") or "") == "recovery_required"
                for item in failed_items
            ):
                if failed == 1:
                    parts.append("1 个账户快照待恢复 · 净值未完整落盘")
                else:
                    parts.append(f"{failed} 个账户快照待恢复 · 净值未完整落盘")
            elif failed_items and all(_is_snapshot_failure(item) for item in failed_items):
                if failed == 1:
                    parts.append("1 个账户净值已写入但快照失败")
                else:
                    parts.append(f"{failed} 个账户净值已写入但快照失败")
            elif failed_items and all(
                item.get("nav_persisted") is True and not _is_snapshot_failure(item)
                for item in failed_items
            ):
                if failed == 1:
                    parts.append("1 个账户净值已写入但报表失败")
                else:
                    parts.append(f"{failed} 个账户净值已写入但报表失败")
            elif failed_items and any(
                _is_nav_persisted_failure(item) or str(item.get("status") or "") == "partial"
                for item in failed_items
            ):
                if failed == 1:
                    parts.append("1 个账户部分失败 · 请核查落盘状态")
                else:
                    parts.append(f"{failed} 个账户失败 · 部分账户可能已写入")
            elif failed == 1:
                parts.append("1 个账户失败 · 本次未写入净值")
            else:
                parts.append(f"{failed} 个账户全部失败 · 本次未写入净值")
        elif written and skipped:
            parts.append(f"跳过 {skipped}")
            parts.append(f"成功 {written}")
        elif written:
            has_issue = (
                price_state in {"abnormal", "stale"}
                or warning_count > 0
                or has_holdings_issues
            )
            if has_issue:
                parts.append(f"{written} 个账户已记录")
            elif written == 1:
                parts.append("1 个账户成功")
            else:
                parts.append(f"{written} 个账户全部成功")
        elif skipped:
            if not items:
                top_status = str(job_result.get("status") or "")
                if top_status == "skipped_non_business_day":
                    parts.append("非交易日 · 本次未写入净值")
                elif top_status == "skipped_no_accounts":
                    parts.append("无适用账户 · 本次未写入净值")
                else:
                    parts.append("已跳过 · 本次未写入净值")
            elif skipped == 1:
                parts.append("1 个账户已跳过 · 本次未写入净值")
            else:
                parts.append(f"{skipped} 个账户全部跳过 · 本次未写入净值")
        else:
            parts.append("未返回账户结果 · 请核查任务状态")

        if price_state == "normal":
            parts.append("价格正常")
        elif price_state == "abnormal":
            parts.append("价格异常")
        elif price_state == "stale":
            parts.append("价格有过期回退")

        if warning_count > 0:
            parts.append(f"含 {warning_count} 条告警")
        if has_holdings_issues and not failed:
            parts.append("持仓待处理")

        return " · ".join(parts)

    @staticmethod
    def _top_level_detail_block(
        job_result: dict[str, Any],
        *,
        skipped: int,
        failed: int,
        has_contradiction: bool = False,
    ) -> list[str]:
        rows: list[str] = []
        raw_date = str(job_result.get("date") or "").strip()
        candidate_date = _flat_text(job_result.get("candidate_date"))
        if (not raw_date or raw_date.lower() == "unknown") and candidate_date:
            rows.append(f"候选净值日期{_FULLWIDTH_SPACE}{candidate_date}")
        if has_contradiction:
            top_status = _flat_text(job_result.get("status"))
            if top_status:
                rows.append(f"顶层状态{_FULLWIDTH_SPACE}{top_status}")
            if job_result.get("success") is False:
                rows.append(f"任务标记{_FULLWIDTH_SPACE}success=False")
        stage = _flat_text(job_result.get("stage"))
        if stage:
            rows.append(f"阶段{_FULLWIDTH_SPACE}{stage}")
        error = _flat_text(job_result.get("error"))
        if error:
            rows.append(f"原因{_FULLWIDTH_SPACE}{error}")
        elif has_contradiction:
            rows.append(f"原因{_FULLWIDTH_SPACE}顶层返回状态与账户明细不一致，请核查任务日志")
        elif skipped:
            top_status = str(job_result.get("status") or "")
            if top_status not in {"skipped_non_business_day", "skipped_no_accounts"} and top_status:
                rows.append(f"原因{_FULLWIDTH_SPACE}{_flat_text(top_status)}")
        elif failed:
            rows.append(f"原因{_FULLWIDTH_SPACE}任务未返回错误详情")
        return rows

    @classmethod
    def _holdings_preflight_rows(
        cls,
        job_result: dict[str, Any],
        items: list[dict[str, Any]],
    ) -> tuple[list[str], bool]:
        rows: list[str] = []
        has_issues = False
        global_preflight = job_result.get("global_holdings_preflight")
        if isinstance(global_preflight, dict):
            scope_rows, scope_issue = cls._holdings_scope_rows("全局", global_preflight)
            rows.extend(scope_rows)
            has_issues = has_issues or scope_issue
        for item in items:
            preflight = item.get("holdings_preflight")
            if not isinstance(preflight, dict):
                continue
            scope = _flat_text(item.get("account") or preflight.get("account")) or _MISSING
            scope_rows, scope_issue = cls._holdings_scope_rows(scope, preflight)
            rows.extend(scope_rows)
            has_issues = has_issues or scope_issue
        return rows, has_issues

    @staticmethod
    def _holdings_scope_rows(
        scope: str,
        preflight: dict[str, Any],
    ) -> tuple[list[str], bool]:
        workflow = dict(preflight.get("workflow") or {})
        created_count = len(workflow.get("created_case_keys") or [])
        reopened_count = len(workflow.get("reopened_case_keys") or [])
        closed_count = len(workflow.get("closed_case_keys") or [])
        superseded_count = len(workflow.get("superseded_case_keys") or [])
        pending_count = len(
            preflight.get("pending_case_keys")
            if preflight.get("pending_case_keys") is not None
            else (preflight.get("case_keys") or [])
        )
        blocking_count = len(preflight.get("blocking_case_keys") or [])
        counts = [
            ("新增", created_count),
            ("重开", reopened_count),
            ("关闭", closed_count),
            ("替代", superseded_count),
            ("待处理", pending_count),
            ("阻断", blocking_count),
        ]
        raw_action_items = [
            item
            for item in list(preflight.get("action_items") or [])
            if isinstance(item, dict)
        ]
        action_items = raw_action_items[:_MAX_HOLDINGS_ACTION_ITEMS_PER_SCOPE]
        action_count = max(
            _nonnegative_int(
                preflight.get("action_item_count")
                if preflight.get("action_item_count") is not None
                else len(raw_action_items),
                default=len(raw_action_items),
            ),
            len(raw_action_items),
        )
        omitted_count = max(
            _nonnegative_int(preflight.get("action_item_omitted_count")),
            action_count - len(action_items),
            len(raw_action_items) - len(action_items),
        )
        has_issue = bool(
            created_count
            or reopened_count
            or pending_count
            or blocking_count
            or action_count
            or preflight.get("success") is False
        )
        if not any(count for _, count in counts) and not action_count:
            return [], has_issue

        count_text = " · ".join(
            f"{label} {count}" for label, count in counts if count
        )
        rows = [f"{scope}{_FULLWIDTH_SPACE}{count_text}"] if count_text else []
        for item in action_items:
            case_key = _flat_text(item.get("case_key")) or _MISSING
            record_id = _flat_text(item.get("record_id")) or _MISSING
            field = _flat_text(item.get("field")) or _MISSING
            state = _flat_text(item.get("state")) or _MISSING
            command = _flat_text(item.get("command")) or _MISSING
            rows.append(
                f"{scope}{_FULLWIDTH_SPACE}Case {case_key} · 记录 {record_id}"
            )
            rows.append(f"字段 {field} · 状态 {state}")
            rows.append(f"处理{_FULLWIDTH_SPACE}{command}")
        if omitted_count:
            rows.append(
                f"{scope}{_FULLWIDTH_SPACE}另有 {omitted_count} 条行动项未展开，请从 Holdings Case 审计查询"
            )
        return rows, has_issue

    @classmethod
    def _item_rows(
        cls,
        item: dict[str, Any],
        *,
        include_diagnostics: Optional[bool] = None,
    ) -> list[str]:
        account = _flat_text(item.get("account")) or _MISSING
        status = str(item.get("status") or "")
        category = cls._item_category(item)
        show_diagnostics = (
            (category != "written")
            if include_diagnostics is None
            else bool(include_diagnostics)
        )
        digest_str = _extract_holdings_digest(item)

        if category == "written":
            report = item.get("report") if isinstance(item.get("report"), dict) else {}
            overview = (
                report.get("overview")
                if isinstance(report.get("overview"), dict)
                else {}
            )
            total = _as_float(overview.get("total_value", report.get("total_value")))
            cash_ratio = _as_float(overview.get("cash_ratio"))
            pending = _as_float(overview.get("pending_asset_value", 0))
            option = _as_float(overview.get("option_value", 0))
            option_ratio = (
                option / total
                if total is not None and total > 0 and option is not None
                else None
            )
            if total is None or total <= 0:
                cash_ratio = None
            elif pending:
                cash_ratio = (
                    cash_ratio + pending / total
                    if cash_ratio is not None
                    else None
                )
            elif pending is None:
                cash_ratio = None

            rows = [
                f"{account}{_FULLWIDTH_SPACE}净值 {_format_nav(report.get('nav'))}",
                f"总资产{_FULLWIDTH_SPACE}{_format_money(report.get('total_value'))}",
                f"当期盈亏{_FULLWIDTH_SPACE}{_format_signed_money(report.get('pnl'))}",
            ]
            cash_flow = _as_float(report.get("cash_flow"))
            if cash_flow not in (None, 0.0):
                rows.append(
                    f"资金变动{_FULLWIDTH_SPACE}{_format_signed_money(cash_flow)}"
                )
            rows.extend([
                f"本月 {_format_signed_pct(report.get('mtd_nav_change'))}"
                f"{_FULLWIDTH_SPACE}今年 {_format_signed_pct(report.get('ytd_nav_change'))}",
                f"复合增长率 {_format_signed_pct(report.get('cagr'))}",
                f"股票 {_format_pct(overview.get('stock_ratio'))}"
                f"{_FULLWIDTH_SPACE}基金 {_format_pct(overview.get('fund_ratio'))}",
                f"期权 {_format_pct(option_ratio)}"
                f"{_FULLWIDTH_SPACE}现金 {_format_pct(cash_ratio)}",
            ])
            if show_diagnostics and digest_str:
                rows.append(f"Holdings{_FULLWIDTH_SPACE}{digest_str}")
            return rows

        if category == "skipped":
            rows = cls._skipped_item_rows(item, account=account, status=status)
            if show_diagnostics and digest_str:
                rows.append(f"Holdings{_FULLWIDTH_SPACE}{digest_str}")
            return rows

        cash_flow_rows = cls._cash_flow_failure_rows(item, account=account)
        if cash_flow_rows:
            if show_diagnostics and digest_str:
                cash_flow_rows.append(f"Holdings{_FULLWIDTH_SPACE}{digest_str}")
            return cash_flow_rows

        rows = cls._generic_failure_rows(item, account=account, status=status)
        if show_diagnostics and digest_str:
            rows.append(f"Holdings{_FULLWIDTH_SPACE}{digest_str}")
        return rows

    @staticmethod
    def _skipped_item_rows(
        item: dict[str, Any],
        *,
        account: str,
        status: str,
    ) -> list[str]:
        if status == "skipped_existing_nav":
            rows = [f"⏭ {account}{_FULLWIDTH_SPACE}当日净值已存在，未重复写入"]
            details: list[str] = []
            if _as_float(item.get("nav")) is not None:
                details.append(f"净值 {_format_nav(item.get('nav'))}")
            if _as_float(item.get("total_value")) is not None:
                details.append(f"总资产 {_format_money(item.get('total_value'))}")
            if details:
                rows.append(" · ".join(details))
            return rows

        if status == "skipped_account_disabled":
            reason = str(item.get("reason") or "")
            if reason == "archived":
                return [f"⏭ {account}{_FULLWIDTH_SPACE}账户已归档，本次未写入"]
            return [f"⏭ {account}{_FULLWIDTH_SPACE}账户已停用净值记录，本次未写入"]

        reason_text = _flat_text(item.get("reason") or status)
        rows = [f"⏭ {account}{_FULLWIDTH_SPACE}已跳过，未写入净值"]
        if reason_text:
            rows.append(f"原因{_FULLWIDTH_SPACE}{reason_text}")
        return rows

    @staticmethod
    def _generic_failure_rows(
        item: dict[str, Any],
        *,
        account: str,
        status: str,
    ) -> list[str]:
        nav_result = item.get("nav_result") if isinstance(item.get("nav_result"), dict) else {}
        if _is_snapshot_failure(item):
            if status == "recovery_required":
                headline = f"❌ {account}{_FULLWIDTH_SPACE}快照待恢复，净值未完整落盘"
            else:
                headline = f"❌ {account}{_FULLWIDTH_SPACE}净值已写入，持仓快照失败"
        elif item.get("nav_persisted") is True:
            headline = f"❌ {account}{_FULLWIDTH_SPACE}净值已写入，后续报表生成失败"
        elif status == "partial" or str(nav_result.get("status") or "") == "partial":
            headline = f"❌ {account}{_FULLWIDTH_SPACE}部分失败，需核查写入状态"
        else:
            impact = _FAILURE_IMPACT_BY_STATUS.get(status)
            if impact:
                headline = f"❌ {account}{_FULLWIDTH_SPACE}{impact}"
            elif status and status not in {"failed", "written"}:
                headline = f"❌ {account}{_FULLWIDTH_SPACE}未写入净值 · {_flat_text(status)}"
            else:
                headline = f"❌ {account}{_FULLWIDTH_SPACE}未写入净值"

        rows = [headline]
        stage = _flat_text(item.get("stage"))
        if stage:
            rows.append(f"阶段{_FULLWIDTH_SPACE}{stage}")
        raw_error = (
            item.get("error")
            or item.get("snapshot_error")
            or nav_result.get("error")
            or nav_result.get("snapshot_error")
        )
        if not raw_error and status == "written" and item.get("nav_persisted") is False:
            raw_error = "状态标记为已写入但返回 nav_persisted=False，请核查落盘状态"
        error = _flat_text(raw_error) or "未知原因"
        rows.append(f"原因{_FULLWIDTH_SPACE}{error}")
        task_id = _flat_text(
            item.get("task_id")
            or item.get("snapshot_task_id")
            or nav_result.get("task_id")
            or nav_result.get("snapshot_task_id")
        )
        if task_id:
            rows.append(f"任务{_FULLWIDTH_SPACE}{task_id}")
        retry_command = _flat_text(
            item.get("retry_command")
            or item.get("snapshot_retry_command")
            or nav_result.get("retry_command")
            or nav_result.get("snapshot_retry_command")
        )
        if retry_command:
            rows.append(f"处理{_FULLWIDTH_SPACE}{retry_command}")
        return rows

    @staticmethod
    def _cash_flow_failure_rows(
        item: dict[str, Any],
        *,
        account: str,
    ) -> Optional[list[str]]:
        failure = item.get("failure")
        if not isinstance(failure, dict):
            return None
        code = str(failure.get("code") or "")
        if not code.startswith("CASH_FLOW_"):
            return None
        if code != "CASH_FLOW_DATASET_BLOCKED":
            return [
                f"❌ {account}{_FULLWIDTH_SPACE}Cash Flow 数据校验未通过，未写入净值",
                f"处理{_FULLWIDTH_SPACE}请根据本回执 Run ID 排查后重试",
            ]
        blockers = [
            blocker
            for blocker in list(failure.get("blockers") or [])
            if isinstance(blocker, dict)
        ]
        effect_blockers: list[dict[str, Any]] = []
        for blocker in blockers:
            if blocker.get("reason_code") != "EFFECT_GATE_BLOCKED":
                continue
            details = blocker.get("details")
            gate = details.get("gate") if isinstance(details, dict) else None
            if isinstance(gate, dict):
                effect_blockers.extend(
                    row
                    for row in list(gate.get("blockers") or [])
                    if isinstance(row, dict)
                )
        if not effect_blockers:
            first = blockers[0] if blockers else {}
            if str(first.get("reason_code") or "").startswith("EFFECT_"):
                return [
                    f"❌ {account}{_FULLWIDTH_SPACE}Cash Flow 处理状态校验未完成，未写入净值",
                    f"处理{_FULLWIDTH_SPACE}请根据本回执 Run ID 排查 effect gate 后重试",
                ]
            record = _flat_text(first.get("record_id")) or _MISSING
            field = _flat_text(first.get("field")) or _MISSING
            return [
                f"❌ {account}{_FULLWIDTH_SPACE}Cash Flow 数据待修正，未写入净值",
                f"记录 {record} · 字段 {field}",
                f"处理{_FULLWIDTH_SPACE}修正 Cash Flow 表后按本回执 Run ID 重试",
            ]

        effect = effect_blockers[0]
        operations = [
            operation
            for operation in list(effect.get("operations") or [])
            if isinstance(operation, dict)
        ]
        operation = operations[0] if operations else effect
        kind = str(effect.get("effect_kind") or "")
        state = str(effect.get("state") or "")
        broker = _flat_text(operation.get("broker"))
        currency = _flat_text(operation.get("currency"))
        identity = " ".join(part for part in (broker, currency) if part)
        amount = _as_float(operation.get("signed_amount"))
        amount_text = (
            f"{amount:+,.2f}{f' {currency}' if currency else ''}"
            if amount is not None and amount != 0
            else ""
        )
        flow_date = _flat_text(operation.get("flow_date"))

        if state == "compensation_pending":
            label = "Cash Flow 写入恢复未完成"
            action = (
                "运行 mino admin audit cash-flow effects retry "
                f"--effect-id {_flat_text(effect.get('effect_id')) or 'EFFECT_ID'} --confirm"
            )
        elif kind == "cash_flow":
            label = "出入金待确认"
            action = (
                f"运行 mino admin audit cash-flow review --account {account} --json，"
                "按提示预览并确认"
            )
        elif broker == "富途" or kind == "broker_cash_reconciliation":
            label = "Futu 现金待核对"
            action = (
                "检查 OpenD 后运行 "
                f"mino admin audit cash-flow review --account {account} --json"
            )
        else:
            label = "现金余额待处理"
            action = f"运行 mino admin audit cash-flow review --account {account} --json"

        rows = [f"❌ {account}{_FULLWIDTH_SPACE}{label}，未写入净值"]
        meta_parts = [part for part in (identity, amount_text, flow_date) if part]
        if meta_parts:
            rows.append(" · ".join(meta_parts))
        rows.append(f"处理{_FULLWIDTH_SPACE}{action}")
        omitted = len(effect_blockers) - 1 + max(len(operations) - 1, 0)
        if omitted:
            rows.append(f"另有 {omitted} 项待处理")
        return rows

    @staticmethod
    def _extract_price_and_warnings(
        items: list[dict[str, Any]],
        *,
        relevant_items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        warnings: list[str] = []
        price_totals = {
            "realtime": 0,
            "cache": 0,
            "stale": 0,
            "missing": 0,
            "run_reused": 0,
        }
        price_account_issues: list[str] = []
        covered_item_ids: set[int] = set()
        has_summary = False
        has_explicit_missing = False
        has_explicit_fx_stale = False

        for item in items:
            account = _flat_text(item.get("account")) or _MISSING
            report = item.get("report") if isinstance(item.get("report"), dict) else {}
            nav_result = item.get("nav_result") if isinstance(item.get("nav_result"), dict) else {}
            raw_warnings = (
                report.get("warnings")
                if report.get("warnings")
                else (nav_result.get("warnings") or item.get("warnings") or [])
            )
            account_missing_from_summary = 0
            account_stale_from_summary = 0
            for warning in raw_warnings:
                match = _PRICE_SUMMARY_RE.match(str(warning))
                if match:
                    has_summary = True
                    covered_item_ids.add(id(item))
                    counts = {
                        key: int(value or 0)
                        for key, value in match.groupdict().items()
                    }
                    for key, value in counts.items():
                        price_totals[key] += value
                    account_stale_from_summary += counts["stale"]
                    account_missing_from_summary += counts["missing"]
                    account_issues = []
                    if counts["stale"]:
                        account_issues.append(f"过期回退 {counts['stale']}")
                    if counts["missing"]:
                        account_issues.append(f"缺失 {counts['missing']}")
                    if account_issues:
                        price_account_issues.append(
                            f"{account} {'、'.join(account_issues)}"
                        )
                    continue
                flat_warning = _flat_text(warning)
                if flat_warning:
                    warnings.append(f"{account}{_FULLWIDTH_SPACE}{flat_warning}")

            failure = item.get("failure") if isinstance(item.get("failure"), dict) else {}
            first_cat = str(failure.get("first_error_category") or "")
            final_cat = str(failure.get("final_error_category") or "")
            missing_count = _as_float(failure.get("missing_price_count"))
            error_lower = str(item.get("error") or "").lower()
            has_missing_signal = (
                (missing_count is not None and missing_count > 0)
                or first_cat in _PRICE_MISSING_CATEGORIES
                or final_cat in _PRICE_MISSING_CATEGORIES
                or any(marker in error_lower for marker in _PRICE_MISSING_ERROR_MARKERS)
            )
            if has_missing_signal and account_missing_from_summary == 0:
                has_explicit_missing = True
                if missing_count is not None and missing_count > 0:
                    count_int = int(missing_count)
                    price_totals["missing"] += count_int
                    price_account_issues.append(f"{account} 缺失 {count_int}")
                else:
                    price_account_issues.append(f"{account} 缺价")

            if (
                (first_cat in _PRICE_STALE_CATEGORIES or final_cat in _PRICE_STALE_CATEGORIES)
                and account_stale_from_summary == 0
            ):
                has_explicit_fx_stale = True
                price_account_issues.append(f"{account} 期权汇率过期")

        all_relevant_covered = bool(relevant_items) and all(
            id(item) in covered_item_ids for item in relevant_items
        )
        return {
            "totals": price_totals,
            "account_issues": price_account_issues,
            "warnings": warnings,
            "has_summary": has_summary,
            "all_relevant_covered": all_relevant_covered,
            "has_explicit_missing": has_explicit_missing,
            "has_explicit_fx_stale": has_explicit_fx_stale,
        }


def _as_float(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _format_nav(value: Any) -> str:
    number = _as_float(value)
    return f"{number:.6f}" if number is not None else _MISSING


def _format_money(value: Any) -> str:
    number = _as_float(value)
    if number is None:
        return _MISSING
    if abs(round(number, 2)) == 0:
        return "¥0.00"
    if number < 0:
        return f"-¥{abs(number):,.2f}"
    return f"¥{number:,.2f}"


def _format_signed_money(value: Any) -> str:
    number = _as_float(value)
    if number is None:
        return _MISSING
    if abs(round(number, 2)) == 0:
        return "+¥0.00"
    sign = "+" if number >= 0 else "-"
    return f"{sign}¥{abs(number):,.2f}"


def _format_pct(value: Any) -> str:
    number = _as_float(value)
    if number is None:
        return _MISSING
    pct = number * 100
    if abs(round(pct, 2)) == 0:
        pct = 0.0
    return f"{pct:.2f}%"


def _format_signed_pct(value: Any) -> str:
    number = _as_float(value)
    if number is None:
        return _MISSING
    pct = number * 100
    if abs(round(pct, 2)) == 0:
        return "+0.00%"
    sign = "+" if pct >= 0 else "-"
    return f"{sign}{abs(pct):.2f}%"
