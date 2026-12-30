import json
from datetime import datetime
from unittest.mock import Mock

from src.app.nav_history_receipt_service import NavHistoryReceiptService
from src.feishu_client import FeishuClient


def _item_text(item, *, include_diagnostics=None):
    return "\n".join(
        NavHistoryReceiptService._item_rows(
            item,
            include_diagnostics=include_diagnostics,
        )
    )


def _written(
    account,
    *,
    nav=1.0,
    total_value=100.0,
    pnl=2.0,
    cash_flow=0.0,
    mtd_nav_change=0.02,
    ytd_nav_change=0.05,
    cagr=0.0888,
    overview=None,
    warnings=None,
    holdings_digest=None,
):
    item = {
        "success": True,
        "status": "written",
        "account": account,
        "report": {
            "nav": nav,
            "total_value": total_value,
            "pnl": pnl,
            "cash_flow": cash_flow,
            "mtd_nav_change": mtd_nav_change,
            "ytd_nav_change": ytd_nav_change,
            "cagr": cagr,
            "overview": (
                dict(overview)
                if overview is not None
                else {"stock_ratio": 0.7, "fund_ratio": 0.1, "cash_ratio": 0.2}
            ),
            "warnings": warnings or [],
        },
    }
    if holdings_digest is not None:
        item["holdings_digest"] = holdings_digest
    return item


def _plan_a_sample_payload():
    return {
        "success": True,
        "status": "completed",
        "dry_run": False,
        "date": "2026-12-29",
        "run_id": "daily-nav-job-multi-20261230",
        "items": [
            _written(
                "lx",
                nav=1.274681,
                total_value=5161336.42,
                pnl=-9782.78,
                cash_flow=0.0,
                mtd_nav_change=0.0124,
                ytd_nav_change=-0.1185,
                cagr=0.0844,
                holdings_digest="abcdef1234567890",
                overview={
                    "total_value": 5161336.42,
                    "stock_ratio": 0.8124,
                    "fund_ratio": 0.0597,
                    "option_value": -26838.95,
                    "cash_ratio": 0.1300,
                    "pending_asset_value": 16000.14,
                },
                warnings=[
                    "[价格汇总] realtime=45, cache=0, stale_fallback=0, missing=0, run_reused=0"
                ],
            ),
            _written(
                "sy",
                nav=0.754078,
                total_value=3300380.65,
                pnl=-9629.97,
                cash_flow=0.0,
                mtd_nav_change=0.0022,
                ytd_nav_change=-0.2459,
                cagr=0.0,
                holdings_digest="123456abcdef7890",
                overview={
                    "total_value": 3300380.65,
                    "stock_ratio": 0.5928,
                    "fund_ratio": 0.1596,
                    "option_value": -29373.39,
                    "cash_ratio": 0.2565,
                    "pending_asset_value": 0.0,
                },
                warnings=[
                    "[价格汇总] realtime=33, cache=0, stale_fallback=0, missing=0, run_reused=11"
                ],
            ),
        ],
    }


def test_nav_receipt_plan_a_exact_sample_and_feishu_post_roundtrip():
    markdown = NavHistoryReceiptService.build_message(
        _plan_a_sample_payload(),
        executed_at=datetime(2026, 12, 30, 8, 10),
    )

    expected = (
        "# ✅ 12月29日净值已记录\n"
        "2 个账户全部成功 · 价格正常\n\n"
        "lx\u3000净值 1.274681\n"
        "总资产\u3000¥5,161,336.42\n"
        "当期盈亏\u3000-¥9,782.78\n"
        "本月 +1.24%\u3000今年 -11.85%\n"
        "复合增长率 +8.44%\n"
        "股票 81.24%\u3000基金 5.97%\n"
        "期权 -0.52%\u3000现金 13.31%\n\n"
        "sy\u3000净值 0.754078\n"
        "总资产\u3000¥3,300,380.65\n"
        "当期盈亏\u3000-¥9,629.97\n"
        "本月 +0.22%\u3000今年 -24.59%\n"
        "复合增长率 +0.00%\n"
        "股票 59.28%\u3000基金 15.96%\n"
        "期权 -0.89%\u3000现金 25.65%\n\n"
        "现金含在途资产\n"
        "实时价格 78 · 同轮复用 11\n"
        "12月30日 08:10 北京时间"
    )
    assert markdown == expected
    assert "Run ID" not in markdown
    assert "Holdings" not in markdown
    assert "跳过" not in markdown
    assert "失败" not in markdown
    assert "（" not in markdown and "(" not in markdown

    # Verify Feishu post channel compatibility without sending any real request.
    client = FeishuClient(app_id="cli_app", app_secret="secret")
    client._request = Mock(return_value={"message_id": "om_post_sample"})
    result = client.send_post_message(open_id="ou_user", markdown=markdown)
    assert result["message_id"] == "om_post_sample"
    sent_content = json.loads(client._request.call_args.kwargs["json"]["content"])
    assert sent_content["zh_cn"]["title"] == "✅ 12月29日净值已记录"
    body_lines = [
        element["text"]
        for paragraph in sent_content["zh_cn"]["content"]
        for element in paragraph
    ]
    assert body_lines[0] == "2 个账户全部成功 · 价格正常"
    assert all(not text.startswith("#") for text in body_lines)


def test_nav_receipt_dry_run_does_not_send():
    calls = []
    service = NavHistoryReceiptService(
        app_id="cli_app",
        app_secret="secret",
        open_id="ou_user",
        client_factory=lambda **kwargs: calls.append(kwargs),
    )

    result = service.send({"success": True, "dry_run": True})

    assert result["status"] == "skipped"
    assert result["reason"] == "dry_run"
    assert calls == []


def test_nav_receipt_sends_one_consolidated_success_message():
    calls = []

    class FakeClient:
        def __init__(self, **kwargs):
            calls.append(("init", kwargs))

        def send_post_message(self, *, open_id, markdown):
            calls.append(("send_post", open_id, markdown))
            return {"message_id": "om_nav"}

    service = NavHistoryReceiptService(
        app_id="cli_app",
        app_secret="secret",
        open_id="ou_user",
        client_factory=FakeClient,
        now_factory=lambda: datetime(2026, 7, 18, 8, 11),
    )
    payload = {
        "success": True,
        "status": "completed",
        "dry_run": False,
        "date": "2026-07-17",
        "run_id": "daily-nav-job-multi-1",
        "items": [
            _written("lx", nav=0.957931, total_value=3893292.82, pnl=65375.44, holdings_digest="aaa111222333"),
            _written("hb", nav=1.023482, total_value=1286450.20, pnl=-3421.18),
            _written("sy", nav=0.884216, total_value=2315621.50, pnl=18932.10, cash_flow=5000),
        ],
    }

    result = service.send(payload)

    assert result == {
        "success": True,
        "status": "sent",
        "delivery_state": "accepted",
        "channel": "feishu",
        "bot": "mino",
        "message_id": "om_nav",
    }
    assert calls[0] == ("init", {"app_id": "cli_app", "app_secret": "secret"})
    assert calls[1][0:2] == ("send_post", "ou_user")
    text = calls[1][2]
    assert text.startswith("# ✅ 7月17日净值已记录\n3 个账户全部成功\n\n")
    assert "价格正常" not in text  # Must not fabricate price status when absent.
    assert "lx\u3000净值 0.957931\n总资产\u3000¥3,893,292.82\n当期盈亏\u3000+¥65,375.44" in text
    assert "hb\u3000净值 1.023482\n总资产\u3000¥1,286,450.20\n当期盈亏\u3000-¥3,421.18" in text
    assert "本月 +2.00%\u3000今年 +5.00%\n复合增长率 +8.88%\n股票 70.00%\u3000基金 10.00%\n期权 0.00%\u3000现金 20.00%" in text
    assert "资金变动\u3000+¥5,000.00" in text
    assert "现金含在途资产\n7月18日 08:11 北京时间" in text
    assert "## 告警" not in text
    assert "Run ID" not in text
    assert "Holdings" not in text


def test_nav_receipt_single_account_normal_and_without_price_summary():
    with_price = NavHistoryReceiptService.build_message(
        {
            "success": True,
            "status": "completed",
            "date": "2026-12-29",
            "run_id": "run-single-1",
            "items": [
                _written(
                    "lx",
                    nav=1.274681,
                    total_value=5161336.42,
                    pnl=1200.5,
                    warnings=["[价格汇总] realtime=20, cache=0, stale_fallback=0, missing=0"],
                )
            ],
        },
        executed_at=datetime(2026, 12, 30, 8, 10),
    )
    assert with_price.startswith("# ✅ 12月29日净值已记录\n1 个账户成功 · 价格正常\n\n")
    assert "全部成功" not in with_price
    assert "实时价格 20" in with_price
    assert "Run ID" not in with_price

    without_price = NavHistoryReceiptService.build_message(
        {
            "success": True,
            "status": "completed",
            "date": "2026-12-29",
            "items": [_written("lx")],
        },
        executed_at=datetime(2026, 12, 30, 8, 10),
    )
    assert without_price.startswith("# ✅ 12月29日净值已记录\n1 个账户成功\n\n")
    assert "价格正常" not in without_price


def test_nav_receipt_aggregates_32_holdings_closures_before_accounts():
    text = NavHistoryReceiptService.build_message(
        {
            "success": True,
            "status": "completed",
            "dry_run": False,
            "date": "2026-08-01",
            "items": [
                {
                    **_written("lx"),
                    "holdings_preflight": {
                        "case_keys": [],
                        "blocking_case_keys": [],
                        "workflow": {
                            "closed_case_keys": [f"lx-{index}" for index in range(13)]
                        },
                    },
                },
                {
                    **_written("sy"),
                    "holdings_preflight": {
                        "case_keys": [],
                        "blocking_case_keys": [],
                        "workflow": {
                            "closed_case_keys": [f"sy-{index}" for index in range(19)]
                        },
                    },
                },
            ],
        },
        executed_at=datetime(2026, 8, 1, 10, 0),
    )

    assert text.startswith("# ✅ 8月1日净值已记录\n2 个账户全部成功\n\n")
    assert "## Holdings 预检" in text
    assert "lx\u3000关闭 13" in text
    assert "sy\u3000关闭 19" in text
    assert text.index("## Holdings 预检") < text.index("lx\u3000净值 ")
    assert "Case lx-0" not in text
    assert "Case sy-0" not in text


def test_nav_receipt_keeps_bounded_action_items_and_overflow_count():
    action_items = [
        {
            "case_key": f"case-{index}",
            "record_id": f"rec-{index}",
            "field": "currency",
            "state": "pending_confirmation",
            "command": f"pm holdings resolve --case-key case-{index} --confirm",
        }
        for index in range(5)
    ]
    text = NavHistoryReceiptService.build_message(
        {
            "success": False,
            "status": "failed",
            "dry_run": False,
            "date": "2026-08-01",
            "run_id": "run-hold-block",
            "items": [
                {
                    "success": False,
                    "status": "holdings_confirmation_required",
                    "account": "lx",
                    "error": "holdings requires confirmation",
                    "holdings_preflight": {
                        "case_keys": [f"case-{index}" for index in range(7)],
                        "blocking_case_keys": [
                            f"case-{index}" for index in range(7)
                        ],
                        "workflow": {"created_case_keys": ["case-0"]},
                        "action_items": action_items,
                        "action_item_count": 7,
                        "action_item_omitted_count": 2,
                    },
                }
            ],
        },
        executed_at=datetime(2026, 8, 1, 10, 0),
    )

    assert text.startswith("# ❌ 8月1日净值记录失败\n1 个账户失败 · 本次未写入净值\n\n")
    assert "❌ lx\u3000持仓变更待确认，未写入净值" in text
    assert "lx\u3000新增 1 · 待处理 7 · 阻断 7" in text
    assert "lx\u3000Case case-0 · 记录 rec-0\n字段 currency · 状态 pending_confirmation" in text
    assert "处理\u3000pm holdings resolve --case-key case-0 --confirm" in text
    assert "Case case-4" in text
    assert "Case case-5" not in text
    assert "另有 2 条行动项未展开" in text
    assert "Run ID\u3000run-hold-block" in text


def test_nav_receipt_enforces_action_cap_and_tolerates_malformed_counts():
    text = NavHistoryReceiptService.build_message(
        {
            "success": False,
            "status": "failed",
            "dry_run": False,
            "date": "2026-08-01",
            "items": [
                {
                    "success": False,
                    "status": "holdings_confirmation_required",
                    "account": "lx",
                    "error": "holdings requires confirmation",
                    "holdings_preflight": {
                        "pending_case_keys": [
                            f"case-{index}" for index in range(7)
                        ],
                        "blocking_case_keys": [
                            f"case-{index}" for index in range(7)
                        ],
                        "action_items": [
                            {
                                "case_key": f"case-{index}",
                                "record_id": f"rec-{index}",
                                "field": "currency",
                                "state": "pending_confirmation",
                                "command": f"resolve-{index}",
                            }
                            for index in range(7)
                        ],
                        "action_item_count": "not-an-int",
                        "action_item_omitted_count": "also-not-an-int",
                    },
                }
            ],
        },
        executed_at=datetime(2026, 8, 1, 10, 0),
    )

    assert "Case case-4" in text
    assert "Case case-5" not in text
    assert "另有 2 条行动项未展开" in text


def test_nav_receipt_renders_global_blocker_once_despite_account_copies():
    global_preflight = {
        "success": False,
        "status": "holdings_confirmation_required",
        "scope": "global",
        "global_blocker": True,
        "error": "holdings contains records without an account",
        "case_keys": ["global-case"],
        "pending_case_keys": ["global-case"],
        "blocking_case_keys": ["global-case"],
        "workflow": {"created_case_keys": ["global-case"]},
        "action_items": [
            {
                "case_key": "global-case",
                "record_id": "__global_orphan_holdings__",
                "field": "__global__:account",
                "state": "pending_manual_edit",
                "command": "pm holdings reconcile --notify --confirm",
            }
        ],
        "action_item_count": 1,
        "action_item_omitted_count": 0,
    }
    text = NavHistoryReceiptService.build_message(
        {
            "success": False,
            "status": "partial",
            "dry_run": False,
            "date": "2026-08-01",
            "global_holdings_preflight": global_preflight,
            "items": [
                {**global_preflight, "account": "lx"},
                {**global_preflight, "account": "sy"},
            ],
        },
        executed_at=datetime(2026, 8, 1, 10, 0),
    )

    assert text.count("全局\u3000新增 1 · 待处理 1 · 阻断 1") == 1
    assert text.count("全局\u3000Case global-case") == 1
    assert "现金含在途资产" not in text


def test_nav_receipt_formats_negative_and_missing_nav_changes():
    negative = _item_text(
        _written("lx", mtd_nav_change=-0.0456, ytd_nav_change=-0.0123, cagr=-0.0456)
    )
    missing = _item_text(
        _written("hb", mtd_nav_change=None, ytd_nav_change=None, cagr=None)
    )

    assert "本月 -4.56%\u3000今年 -1.23%" in negative
    assert "复合增长率 -4.56%" in negative
    assert "本月 —\u3000今年 —" in missing
    assert "复合增长率 —\n" in missing


def test_nav_receipt_formats_existing_nav_skip():
    text = NavHistoryReceiptService.build_message(
        {
            "success": True,
            "status": "completed",
            "dry_run": False,
            "date": "2026-07-17",
            "run_id": "run-existing-skip",
            "items": [
                {
                    "success": True,
                    "status": "skipped_existing_nav",
                    "account": "lx",
                    "nav": 0.957931,
                    "total_value": 3893292.82,
                }
            ],
        },
        executed_at=datetime(2026, 7, 20, 8, 11),
    )

    assert text.startswith("# ⏭ 7月17日无需记录\n1 个账户已跳过 · 本次未写入净值\n\n")
    assert "⏭ lx\u3000当日净值已存在，未重复写入\n净值 0.957931 · 总资产 ¥3,893,292.82" in text
    assert "Run ID\u3000run-existing-skip" in text
    assert "现金含在途资产" not in text


def test_nav_receipt_mixed_written_and_skipped_puts_skip_upfront():
    text = NavHistoryReceiptService.build_message(
        {
            "success": True,
            "status": "completed",
            "dry_run": False,
            "date": "2026-12-29",
            "run_id": "run-mixed-skip",
            "items": [
                _written(
                    "lx",
                    nav=1.274681,
                    total_value=5161336.42,
                    pnl=-9782.78,
                    holdings_digest="abcdef1234567890",
                    warnings=["[价格汇总] realtime=45, cache=0, stale_fallback=0, missing=0"],
                ),
                {
                    "success": True,
                    "status": "skipped_account_disabled",
                    "account": "sy",
                    "reason": "archived",
                },
            ],
        },
        executed_at=datetime(2026, 12, 30, 8, 10),
    )

    assert text.startswith("# ✅ 12月29日净值已记录\n跳过 1 · 成功 1 · 价格正常\n\n")
    assert "失败" not in text
    assert "⏭ sy\u3000账户已归档，本次未写入" in text
    assert text.index("⏭ sy") < text.index("lx\u3000净值 1.274681")
    assert "Holdings\u3000abcdef123456" in text
    assert "Run ID\u3000run-mixed-skip" in text


def test_nav_receipt_formats_partial_failure_and_puts_failure_and_warning_upfront():
    text = NavHistoryReceiptService.build_message(
        {
            "success": False,
            "status": "partial",
            "dry_run": False,
            "date": "2026-07-17",
            "run_id": "run-partial-1",
            "items": [
                _written("lx", warnings=["FUTU price unavailable"], holdings_digest="lx111222333444"),
                {
                    "success": False,
                    "status": "cash_flow_error",
                    "account": "hb",
                    "error": "cash_flow has invalid manual rows",
                },
            ],
        },
        executed_at=datetime(2026, 7, 18, 8, 11),
    )

    assert text.startswith("# ⚠️ 7月17日净值部分失败\n失败 1 · 成功 1 · 含 1 条告警\n\n")
    assert "跳过" not in text
    assert "❌ hb\u3000现金流校验失败，未写入净值\n原因\u3000cash_flow has invalid manual rows" in text
    assert "## 告警\nlx\u3000FUTU price unavailable" in text
    assert text.index("❌ hb") < text.index("## 告警") < text.index("lx\u3000净值 ")
    assert "价格正常" not in text
    assert "Holdings\u3000lx1112223334" in text
    assert "Run ID\u3000run-partial-1" in text


def test_nav_receipt_formats_structured_cash_flow_blockers_without_raw_json():
    raw_error = (
        'NAV 写入拒绝：cash-flow dataset has blockers: '
        '[{"reason_code":"EFFECT_GATE_BLOCKED",'
        '"effect_store_revision":"internal-revision"}]'
    )
    text = NavHistoryReceiptService.build_message(
        {
            "success": False,
            "status": "partial",
            "dry_run": False,
            "date": "2026-08-13",
            "run_id": "daily-nav-job-friendly",
            "items": [
                {
                    "success": False,
                    "status": "failed",
                    "account": "lx",
                    "error": raw_error,
                    "failure": {
                        "code": "CASH_FLOW_DATASET_BLOCKED",
                        "blockers": [{
                            "reason_code": "EFFECT_GATE_BLOCKED",
                            "message": "cash-flow holding effects are unresolved",
                            "record_id": "",
                            "field": None,
                            "details": {
                                "gate": {
                                    "blockers": [{
                                        "effect_id": "cfe_cash_flow",
                                        "effect_kind": "cash_flow",
                                        "state": "pending",
                                        "record_id": "cf_1",
                                        "flow_date": "2026-08-13",
                                        "broker": "平安证券",
                                        "currency": "CNY",
                                        "signed_amount": "1000.00",
                                        "last_error": None,
                                    }]
                                }
                            },
                        }],
                    },
                },
                {
                    "success": False,
                    "status": "failed",
                    "account": "sy",
                    "error": raw_error,
                    "failure": {
                        "code": "CASH_FLOW_DATASET_BLOCKED",
                        "blockers": [{
                            "reason_code": "EFFECT_GATE_BLOCKED",
                            "message": "cash-flow holding effects are unresolved",
                            "record_id": "",
                            "field": None,
                            "details": {
                                "gate": {
                                    "blockers": [{
                                        "effect_id": "cfe_futu",
                                        "effect_kind": "broker_cash_reconciliation",
                                        "state": "pending",
                                        "record_id": "futu-reconciliation:USD",
                                        "flow_date": "2026-08-13",
                                        "broker": "富途",
                                        "currency": "USD",
                                        "signed_amount": "0.00",
                                        "last_error": None,
                                    }]
                                }
                            },
                        }],
                    },
                },
            ],
        },
        executed_at=datetime(2026, 8, 14, 8, 13),
    )

    assert (
        "❌ lx\u3000出入金待确认，未写入净值\n"
        "平安证券 CNY · +1,000.00 CNY · 2026-08-13\n"
        "处理\u3000运行 mino admin audit cash-flow review --account lx --json，按提示预览并确认"
    ) in text
    assert (
        "❌ sy\u3000Futu 现金待核对，未写入净值\n"
        "富途 USD · 2026-08-13\n"
        "处理\u3000检查 OpenD 后运行 mino admin audit cash-flow review --account sy --json"
    ) in text
    assert "Run ID\u3000daily-nav-job-friendly" in text
    assert "EFFECT_GATE_BLOCKED" not in text
    assert "effect_store_revision" not in text
    assert "internal-revision" not in text
    assert raw_error not in text


def test_nav_receipt_unknown_structured_cash_flow_refusal_uses_run_id_guidance():
    row = _item_text({
        "success": False,
        "status": "failed",
        "account": "lx",
        "error": "internal mismatch details",
        "failure": {
            "code": "CASH_FLOW_DATASET_SCOPE_MISMATCH",
            "blockers": [],
        },
    })

    assert row == (
        "❌ lx\u3000Cash Flow 数据校验未通过，未写入净值\n"
        "处理\u3000请根据本回执 Run ID 排查后重试"
    )
    assert "internal mismatch details" not in row


def test_nav_receipt_does_not_claim_generic_structured_failure_is_cash_flow():
    row = _item_text({
        "success": False,
        "status": "failed",
        "account": "lx",
        "stage": "existing_nav_check",
        "error": "existing NAV read failed",
        "failure": {
            "stage": "existing_nav_check",
            "exception_type": "RuntimeError",
            "message": "existing NAV read failed",
        },
    })

    assert row == (
        "❌ lx\u3000未写入净值\n"
        "阶段\u3000existing_nav_check\n"
        "原因\u3000existing NAV read failed"
    )
    assert "Cash Flow" not in row


def test_nav_receipt_effect_gate_failure_does_not_instruct_table_edit():
    row = _item_text({
        "success": False,
        "status": "failed",
        "account": "lx",
        "error": "durable diagnostic",
        "failure": {
            "code": "CASH_FLOW_DATASET_BLOCKED",
            "blockers": [{
                "reason_code": "EFFECT_GATE_FAILED",
                "message": "cash-flow holding effect gate failed",
                "record_id": "",
                "field": None,
            }],
        },
    })

    assert row == (
        "❌ lx\u3000Cash Flow 处理状态校验未完成，未写入净值\n"
        "处理\u3000请根据本回执 Run ID 排查 effect gate 后重试"
    )
    assert "修正 Cash Flow 表" not in row


def test_nav_receipt_formats_snapshot_recovery_error():
    text = NavHistoryReceiptService.build_message(
        {
            "success": False,
            "status": "recovery_required",
            "dry_run": False,
            "date": "2026-07-17",
            "items": [
                {
                    "success": False,
                    "status": "recovery_required",
                    "account": "lx",
                    "error": "snapshot write failed",
                    "snapshot_error": "snapshot write failed",
                    "task_id": "repair_snapshot_1",
                    "retry_command": "pm compensation retry --task-id repair_snapshot_1 --confirm",
                }
            ],
        },
        executed_at=datetime(2026, 7, 18, 8, 11),
    )

    assert "1 个账户快照待恢复 · 净值未完整落盘" in text
    assert "❌ lx\u3000快照待恢复，净值未完整落盘\n原因\u3000snapshot write failed" in text
    assert "任务\u3000repair_snapshot_1" in text
    assert "处理\u3000pm compensation retry --task-id repair_snapshot_1 --confirm" in text
    assert "unknown error" not in text


def test_nav_receipt_formats_existing_nav_not_final_as_blocker():
    text = NavHistoryReceiptService.build_message(
        {
            "success": False,
            "status": "failed",
            "dry_run": False,
            "date": "2026-07-20",
            "items": [
                {
                    "success": False,
                    "status": "existing_nav_not_final",
                    "account": "lx",
                    "error": "existing row requires classification",
                }
            ],
        },
        executed_at=datetime(2026, 7, 21, 8, 11),
    )

    assert text.startswith("# ❌ 7月20日净值记录失败\n1 个账户失败 · 本次未写入净值\n\n")
    assert "❌ lx\u3000已有净值未定稿，未覆盖写入\n原因\u3000existing row requires classification" in text


def test_nav_receipt_compacts_healthy_price_summaries_across_accounts():
    text = NavHistoryReceiptService.build_message(
        {
            "success": True,
            "status": "completed",
            "dry_run": False,
            "date": "2026-07-16",
            "items": [
                _written(
                    "lx",
                    warnings=[
                        "[价格汇总] realtime=29, cache=0, stale_fallback=0, missing=0; "
                        "tencent_batch=reqs=1, elapsed_ms=20, returned=15/15"
                    ],
                ),
                _written(
                    "hb",
                    warnings=[
                        "[价格汇总] realtime=14, cache=0, stale_fallback=0, missing=0; "
                        "tencent_batch=reqs=1, elapsed_ms=9, returned=12/12"
                    ],
                ),
                _written(
                    "sy",
                    warnings=[
                        "[价格汇总] realtime=16, cache=0, stale_fallback=0, missing=0; "
                        "tencent_batch=reqs=1, elapsed_ms=9, returned=8/8"
                    ],
                ),
            ],
        },
        executed_at=datetime(2026, 7, 17, 8, 11),
    )

    assert "3 个账户全部成功 · 价格正常" in text
    assert "实时价格 59" in text
    assert "tencent_batch" not in text
    assert "elapsed_ms" not in text
    assert "## 告警" not in text


def test_nav_receipt_renders_same_run_reuse_and_accepts_legacy_summary():
    text = NavHistoryReceiptService.build_message(
        {
            "success": True,
            "status": "completed",
            "dry_run": False,
            "date": "2026-07-22",
            "items": [
                _written(
                    "lx",
                    warnings=[
                        "[价格汇总] realtime=3, cache=0, stale_fallback=0, missing=0, run_reused=0"
                    ],
                ),
                _written(
                    "sy",
                    warnings=[
                        "[价格汇总] realtime=5, cache=0, stale_fallback=0, missing=0, run_reused=3"
                    ],
                ),
                _written(
                    "hb",
                    warnings=["[价格汇总] realtime=2, cache=1, stale_fallback=0, missing=0"],
                ),
            ],
        },
        executed_at=datetime(2026, 7, 23, 8, 11),
    )

    assert "实时价格 10 · 缓存 1 · 同轮复用 3" in text


def test_nav_receipt_highlights_problematic_price_accounts_upfront_with_ids():
    text = NavHistoryReceiptService.build_message(
        {
            "success": True,
            "status": "completed",
            "dry_run": False,
            "date": "2026-07-16",
            "run_id": "run-price-bad",
            "items": [
                _written(
                    "lx",
                    holdings_digest="lx111222333444",
                    warnings=["[价格汇总] realtime=28, cache=0, stale_fallback=1, missing=0"],
                ),
                _written(
                    "hb",
                    holdings_digest="hb555666777888",
                    warnings=["[价格汇总] realtime=13, cache=0, stale_fallback=0, missing=1"],
                ),
            ],
        },
        executed_at=datetime(2026, 7, 17, 8, 11),
    )

    assert text.startswith("# ⚠️ 7月16日净值已记录\n2 个账户已记录 · 价格异常\n\n")
    assert "## 价格异常\n部分持仓缺价，估值可能偏差\nlx 过期回退 1 · hb 缺失 1\n实时价格 41 · 过期回退 1 · 缺失 1" in text
    assert text.index("## 价格异常") < text.index("lx\u3000净值 ")
    assert "全部成功" not in text
    assert "（" not in text and "(" not in text
    assert "Holdings\u3000lx1112223334" in text
    assert "Holdings\u3000hb5556667778" in text
    assert "Run ID\u3000run-price-bad" in text


def test_nav_receipt_stale_only_price_surfaces_upfront_without_claiming_missing():
    text = NavHistoryReceiptService.build_message(
        {
            "success": True,
            "status": "completed",
            "dry_run": False,
            "date": "2026-12-29",
            "run_id": "run-price-stale",
            "items": [
                _written(
                    "lx",
                    warnings=["[价格汇总] realtime=28, cache=0, stale_fallback=1, missing=0"],
                )
            ],
        },
        executed_at=datetime(2026, 12, 30, 8, 10),
    )

    assert text.startswith("# ⚠️ 12月29日净值已记录\n1 个账户已记录 · 价格有过期回退\n\n")
    assert "## 价格需关注\n部分持仓沿用旧价，估值可能滞后\nlx 过期回退 1\n实时价格 28 · 过期回退 1" in text
    assert text.index("## 价格需关注") < text.index("lx\u3000净值 ")
    assert "Run ID\u3000run-price-stale" in text


def test_nav_receipt_missing_config_and_send_failure_are_reported():
    missing = NavHistoryReceiptService(app_id="", app_secret="", open_id="").send(
        {"success": False, "dry_run": False}
    )
    assert missing["success"] is False
    assert missing["status"] == "failed"
    assert "feishu.agent.app_id" in missing["error"]

    class FailedClient:
        def __init__(self, **_kwargs):
            pass

        def send_post_message(self, *, open_id, markdown):
            del open_id, markdown
            raise RuntimeError("send failed")

    failed = NavHistoryReceiptService(
        app_id="cli_app",
        app_secret="secret",
        open_id="ou_user",
        client_factory=FailedClient,
    ).send({"success": False, "dry_run": False, "status": "failed", "error": "nav failed"})
    assert failed == {
        "success": False,
        "status": "unknown",
        "delivery_state": "unknown",
        "channel": "feishu",
        "bot": "mino",
        "error": "send failed",
    }


def test_nav_receipt_defaults_to_conversation_role(monkeypatch):
    requested = []
    values = {
        "feishu.agent.app_id": "cli_agent",
        "feishu.agent.app_secret": "agent_secret",
        "feishu.agent.open_id": "ou_user",
    }

    def fake_get(key, default=None):
        requested.append(key)
        return values.get(key, default)

    monkeypatch.setattr("src.app.nav_history_receipt_service.config.get", fake_get)

    service = NavHistoryReceiptService()

    assert (service.app_id, service.app_secret, service.open_id) == (
        "cli_agent",
        "agent_secret",
        "ou_user",
    )
    assert requested == list(values)


def test_nav_receipt_formats_top_level_skip_without_account_items():
    text = NavHistoryReceiptService.build_message(
        {
            "success": True,
            "status": "skipped_non_business_day",
            "dry_run": False,
            "date": "2026-07-18",
            "items": [],
            "run_id": "run-skip",
        },
        executed_at=datetime(2026, 7, 19, 8, 10),
    )

    assert text == (
        "# ⏭ 7月18日无需记录\n"
        "非交易日 · 本次未写入净值\n\n"
        "Run ID\u3000run-skip\n"
        "7月19日 08:10 北京时间"
    )


def test_nav_receipt_formats_top_level_failure_with_unknown_date_and_candidate():
    text = NavHistoryReceiptService.build_message(
        {
            "success": False,
            "status": "failed",
            "date": "unknown",
            "candidate_date": "2026-12-25",
            "stage": "calendar_check",
            "error": "trading calendar unavailable",
            "run_id": "run-cal-fail",
            "items": [],
        },
        executed_at=datetime(2026, 12, 28, 8, 10),
    )

    assert text.startswith("# ❌ 净值记录失败\n任务执行失败 · 本次未写入净值\n\n")
    assert "候选净值日期\u30002026-12-25" in text
    assert "阶段\u3000calendar_check" in text
    assert "原因\u3000trading calendar unavailable" in text
    assert "Run ID\u3000run-cal-fail" in text
    assert "unknown" not in text


def test_nav_receipt_includes_structured_failure_stage():
    text = NavHistoryReceiptService.build_message(
        {
            "success": False,
            "status": "failed",
            "date": "2026-07-27",
            "run_id": "run-failed",
            "items": [
                {
                    "success": False,
                    "status": "failed",
                    "account": "lx",
                    "stage": "cash_flow_reconcile",
                    "error": "FieldNameNotFound",
                }
            ],
        },
        executed_at=datetime(2026, 7, 28, 8, 10),
    )

    assert "阶段\u3000cash_flow_reconcile" in text
    assert "原因\u3000FieldNameNotFound" in text
    assert "Run ID\u3000run-failed" in text


def test_nav_receipt_renders_holdings_digest_only_on_abnormal_runs():
    abnormal = NavHistoryReceiptService.build_message(
        {
            "success": False,
            "status": "partial",
            "date": "2026-07-31",
            "run_id": "run-holdings",
            "items": [
                {
                    "success": True,
                    "status": "written",
                    "account": "lx",
                    "holdings_digest": "abcdef1234567890",
                    "report": {
                        "nav": 1,
                        "total_value": 100,
                        "pnl": 0,
                        "ytd_nav_change": 0,
                        "overview": {
                            "stock_ratio": 0,
                            "fund_ratio": 0,
                            "cash_ratio": 1,
                        },
                    },
                },
                {
                    "success": False,
                    "status": "holdings_confirmation_required",
                    "account": "sy",
                    "raw_record_digest": "123456abcdef7890",
                    "error": "manual confirmation required",
                },
            ],
        },
        executed_at=datetime(2026, 8, 1, 8, 10),
    )

    assert "Holdings\u3000abcdef123456" in abnormal
    assert "Holdings\u3000123456abcdef" in abnormal
    assert "Run ID\u3000run-holdings" in abnormal
    assert "❌ sy\u3000持仓变更待确认，未写入净值" in abnormal
    assert abnormal.index("❌ sy") < abnormal.index("lx\u3000净值 1.000000")


def test_nav_receipt_groups_pending_cash_and_keeps_signed_options_and_funds():
    from copy import deepcopy

    item = _written("example", total_value=1000)
    item["report"]["overview"] = {
        "total_value": 1000,
        "stock_ratio": 0.7,
        "fund_ratio": 0.1,
        "cash_ratio": 0.25,
        "pending_asset_value": 50,
        "option_value": -100,
    }
    original = deepcopy(item)
    rows = NavHistoryReceiptService._item_rows(item)
    assert rows[0] == "example\u3000净值 1.000000"
    assert rows[1] == "总资产\u3000¥1,000.00"
    assert rows[2] == "当期盈亏\u3000+¥2.00"
    assert rows[3] == "本月 +2.00%\u3000今年 +5.00%"
    assert rows[4] == "复合增长率 +8.88%"
    assert rows[5] == "股票 70.00%\u3000基金 10.00%"
    assert rows[6] == "期权 -10.00%\u3000现金 30.00%"
    assert item == original  # Notification grouping must not alter accounting facts.


def test_nav_receipt_zero_total_and_unknown_values_are_not_fabricated():
    item = _written("example", total_value=0)
    item["report"]["overview"].update(pending_asset_value=50, option_value=-10)
    text = _item_text(item)
    assert "期权 —\u3000现金 —" in text
    item["report"]["total_value"] = -100
    assert "期权 —\u3000现金 —" in _item_text(item)
    item["report"]["total_value"] = 1000
    item["report"]["overview"].update(pending_asset_value=None, option_value=None)
    assert "期权 —\u3000现金 —" in _item_text(item)


def test_nav_receipt_missing_and_non_finite_data_never_falsely_reports_success():
    # Empty payload must not report success or normal prices.
    empty_text = NavHistoryReceiptService.build_message(
        {},
        executed_at=datetime(2026, 12, 30, 8, 10),
    )
    assert empty_text.startswith("# ⚠️ 净值状态待核实\n未返回账户结果 · 请核查任务状态\n\n")
    assert "全部成功" not in empty_text
    assert "价格正常" not in empty_text

    # Contradictory success=False on written item must be treated as failure.
    contradictory = NavHistoryReceiptService.build_message(
        {
            "success": False,
            "date": "2026-12-29",
            "items": [{"success": False, "status": "written", "account": "lx", "error": "commit failed"}],
        },
        executed_at=datetime(2026, 12, 30, 8, 10),
    )
    assert contradictory.startswith("# ❌ 12月29日净值记录失败\n1 个账户失败 · 本次未写入净值\n\n")
    assert "❌ lx\u3000未写入净值\n原因\u3000commit failed" in contradictory

    # Non-finite / bool / missing report fields render as em-dash without crashing.
    bad_numbers = _item_text({
        "success": True,
        "status": "written",
        "account": "lx",
        "report": {
            "nav": float("nan"),
            "total_value": float("inf"),
            "pnl": True,
            "mtd_nav_change": None,
            "ytd_nav_change": "n/a",
            "cagr": float("-inf"),
            "overview": {},
        },
    })
    assert bad_numbers == (
        "lx\u3000净值 —\n"
        "总资产\u3000—\n"
        "当期盈亏\u3000—\n"
        "本月 —\u3000今年 —\n"
        "复合增长率 —\n"
        "股票 —\u3000基金 —\n"
        "期权 —\u3000现金 —"
    )


def test_nav_receipt_cross_year_date_includes_year():
    text = NavHistoryReceiptService.build_message(
        {
            "success": True,
            "status": "completed",
            "date": "2026-12-31",
            "items": [_written("lx")],
        },
        executed_at=datetime(2027, 1, 1, 8, 10),
    )
    assert text.startswith("# ✅ 2026年12月31日净值已记录\n")
    assert text.endswith("1月1日 08:10 北京时间")


def test_nav_receipt_normal_prices_are_not_warnings():
    item = _written("example", warnings=[
        "[价格汇总] realtime=2, cache=0, stale_fallback=0, missing=0",
        "another warning",
    ])
    text = NavHistoryReceiptService.build_message(
        {"date": "2026-12-29", "run_id": "run-warn-1", "items": [item]},
        executed_at=datetime(2026, 12, 30, 8, 10),
    )
    assert text.startswith("# ⚠️ 12月29日净值已记录\n1 个账户已记录 · 价格正常 · 含 1 条告警\n\n")
    assert "## 告警\nexample\u3000another warning" in text
    assert text.index("## 告警") < text.index("example\u3000净值 ")
    assert "实时价格 2" in text
    assert "Run ID\u3000run-warn-1" in text


def test_nav_receipt_distinguishes_post_write_partial_report_and_snapshot_failures():
    report_partial = NavHistoryReceiptService.build_message(
        {
            "success": False,
            "status": "partial",
            "dry_run": False,
            "date": "2026-12-29",
            "run_id": "run-partial-report",
            "items": [
                {
                    "success": False,
                    "status": "partial",
                    "account": "lx",
                    "error": "daily report payload build failed",
                    "nav_persisted": True,
                    "nav_result": {
                        "success": True,
                        "holdings_digest": "deadbeef12345678",
                    },
                }
            ],
        },
        executed_at=datetime(2026, 12, 30, 8, 10),
    )

    assert report_partial.startswith("# ⚠️ 12月29日净值部分失败\n1 个账户净值已写入但报表失败\n\n")
    assert "❌ lx\u3000净值已写入，后续报表生成失败" in report_partial
    assert "原因\u3000daily report payload build failed" in report_partial
    assert "Holdings\u3000deadbeef1234" in report_partial
    assert "Run ID\u3000run-partial-report" in report_partial
    assert "未写入净值" not in report_partial

    snapshot_partial = NavHistoryReceiptService.build_message(
        {
            "success": False,
            "status": "partial",
            "dry_run": False,
            "date": "2026-12-29",
            "run_id": "run-partial-snap",
            "items": [
                {
                    "success": False,
                    "status": "partial",
                    "account": "sy",
                    "error": "snapshot write timed out",
                    "snapshot_persisted": False,
                    "snapshot_status": "failed",
                    "snapshot_error": "snapshot write timed out",
                    "task_id": "snap_task_99",
                    "retry_command": "mino admin audit compensation retry --task-id snap_task_99 --confirm",
                    "holdings_snapshot": {
                        "normalized_holdings_digest": "cafe0123456789ab",
                    },
                }
            ],
        },
        executed_at=datetime(2026, 12, 30, 8, 10),
    )

    assert snapshot_partial.startswith("# ⚠️ 12月29日净值部分失败\n1 个账户净值已写入但快照失败\n\n")
    assert "❌ sy\u3000净值已写入，持仓快照失败" in snapshot_partial
    assert "原因\u3000snapshot write timed out" in snapshot_partial
    assert "任务\u3000snap_task_99" in snapshot_partial
    assert "处理\u3000mino admin audit compensation retry --task-id snap_task_99 --confirm" in snapshot_partial
    assert "Holdings\u3000cafe01234567" in snapshot_partial
    assert "Run ID\u3000run-partial-snap" in snapshot_partial
    assert "未写入净值" not in snapshot_partial


def test_nav_receipt_does_not_claim_normal_prices_when_coverage_incomplete_or_failed():
    # 1. Drop sy's price summary from Plan A sample -> must NOT claim 价格正常 or partial count.
    incomplete_payload = _plan_a_sample_payload()
    incomplete_payload["items"][1]["report"]["warnings"] = []
    incomplete_text = NavHistoryReceiptService.build_message(
        incomplete_payload,
        executed_at=datetime(2026, 12, 30, 8, 10),
    )
    assert incomplete_text.startswith("# ✅ 12月29日净值已记录\n2 个账户全部成功\n\n")
    assert "价格正常" not in incomplete_text
    assert "实时价格" not in incomplete_text

    # 2. Replace sy with missing snapshot price failure -> must report 价格异常 upfront.
    missing_price_payload = _plan_a_sample_payload()
    missing_price_payload["success"] = False
    missing_price_payload["status"] = "partial"
    missing_price_payload["items"][1] = {
        "success": False,
        "status": "failed",
        "account": "sy",
        "error": "missing snapshot price",
        "failure": {
            "exception_type": "ValueError",
            "first_error_category": "missing_snapshot_price",
            "final_error_category": "missing_snapshot_price",
            "missing_price_count": 1,
        },
    }
    missing_price_text = NavHistoryReceiptService.build_message(
        missing_price_payload,
        executed_at=datetime(2026, 12, 30, 8, 10),
    )
    assert missing_price_text.startswith("# ⚠️ 12月29日净值部分失败\n失败 1 · 成功 1 · 价格异常\n\n")
    assert "价格正常" not in missing_price_text
    assert "## 价格异常\n部分持仓缺价，估值可能偏差\nsy 缺失 1\n实时价格 45 · 缺失 1" in missing_price_text
    assert missing_price_text.index("## 价格异常") < missing_price_text.index("lx\u3000净值 ")
    assert "Run ID\u3000daily-nav-job-multi-20261230" in missing_price_text

    # 3. Failed non-price account without price summary -> must NOT claim 价格正常 for the whole job.
    non_price_fail_payload = _plan_a_sample_payload()
    non_price_fail_payload["success"] = False
    non_price_fail_payload["status"] = "partial"
    non_price_fail_payload["items"][1] = {
        "success": False,
        "status": "cash_flow_error",
        "account": "sy",
        "error": "cash_flow invalid",
    }
    non_price_fail_text = NavHistoryReceiptService.build_message(
        non_price_fail_payload,
        executed_at=datetime(2026, 12, 30, 8, 10),
    )
    assert non_price_fail_text.startswith("# ⚠️ 12月29日净值部分失败\n失败 1 · 成功 1\n\n")
    assert "价格正常" not in non_price_fail_text


def test_nav_receipt_surfaces_top_level_status_contradiction_and_keeps_diagnostics():
    contradictory_payload = _plan_a_sample_payload()
    contradictory_payload["status"] = "failed"
    text = NavHistoryReceiptService.build_message(
        contradictory_payload,
        executed_at=datetime(2026, 12, 30, 8, 10),
    )

    assert text.startswith("# ⚠️ 12月29日净值状态待核实\n任务状态矛盾 · 待核实 · 成功 2 · 价格正常\n\n")
    assert "顶层状态\u3000failed" in text
    assert "原因\u3000顶层返回状态与账户明细不一致，请核查任务日志" in text
    assert text.index("顶层状态\u3000failed") < text.index("lx\u3000净值 1.274681")
    assert "全部成功" not in text
    assert "Holdings\u3000abcdef123456" in text
    assert "Holdings\u3000123456abcdef" in text
    assert "Run ID\u3000daily-nav-job-multi-20261230" in text


def test_nav_receipt_missing_metric_footnote_appears_only_when_missing_present():
    complete = NavHistoryReceiptService.build_message(
        _plan_a_sample_payload(),
        executed_at=datetime(2026, 12, 30, 8, 10),
    )
    assert "— 表示当前缺少对应口径数据" not in complete

    with_missing = NavHistoryReceiptService.build_message(
        {
            "success": True,
            "status": "completed",
            "date": "2026-12-29",
            "items": [_written("lx", cagr=None)],
        },
        executed_at=datetime(2026, 12, 30, 8, 10),
    )
    assert "复合增长率 —" in with_missing
    assert "— 表示当前缺少对应口径数据" in with_missing


def test_nav_receipt_flags_written_item_with_explicit_write_or_snapshot_failure():
    # 1. nav_persisted=False on an item labeled status="written"
    p1 = _plan_a_sample_payload()
    p1["items"][1]["nav_persisted"] = False
    t1 = NavHistoryReceiptService.build_message(p1, executed_at=datetime(2026, 12, 30, 8, 10))
    assert t1.startswith("# ⚠️ 12月29日净值部分失败\n失败 1 · 成功 1 · 价格正常\n\n")
    assert "全部成功" not in t1
    assert "❌ sy\u3000未写入净值" in t1
    assert "nav_persisted=False" in t1
    assert "Run ID\u3000daily-nav-job-multi-20261230" in t1
    assert "Holdings\u3000123456abcdef" in t1

    # 2. snapshot_persisted=False on an item labeled status="written"
    p2 = _plan_a_sample_payload()
    p2["items"][1]["snapshot_persisted"] = False
    t2 = NavHistoryReceiptService.build_message(p2, executed_at=datetime(2026, 12, 30, 8, 10))
    assert t2.startswith("# ⚠️ 12月29日净值部分失败\n失败 1 · 成功 1 · 价格正常\n\n")
    assert "❌ sy\u3000净值已写入，持仓快照失败" in t2
    assert "Run ID\u3000daily-nav-job-multi-20261230" in t2
    assert "Holdings\u3000123456abcdef" in t2

    # 3. Nested nav_result partial/snapshot failure on an item labeled status="written"
    p3 = _plan_a_sample_payload()
    p3["items"][1]["nav_result"] = {
        "status": "partial",
        "success": False,
        "snapshot_persisted": False,
        "task_id": "repair",
        "error": "failure",
    }
    t3 = NavHistoryReceiptService.build_message(p3, executed_at=datetime(2026, 12, 30, 8, 10))
    assert t3.startswith("# ⚠️ 12月29日净值部分失败\n失败 1 · 成功 1 · 价格正常\n\n")
    assert "❌ sy\u3000净值已写入，持仓快照失败\n原因\u3000failure\n任务\u3000repair" in t3
    assert "Run ID\u3000daily-nav-job-multi-20261230" in t3
    assert "Holdings\u3000123456abcdef" in t3


def test_nav_receipt_option_fx_stale_reports_price_abnormal_not_stale_fallback():
    text = NavHistoryReceiptService.build_message(
        {
            "success": False,
            "status": "failed",
            "date": "2026-12-29",
            "run_id": "run-fx-stale",
            "items": [
                {
                    "success": False,
                    "status": "failed",
                    "account": "sy",
                    "error": "stale option FX rejected",
                    "failure": {
                        "first_error_category": "option_fx_stale",
                        "final_error_category": "option_fx_stale",
                    },
                }
            ],
        },
        executed_at=datetime(2026, 12, 30, 8, 10),
    )
    assert "价格异常" in text
    assert "价格有过期回退" not in text
    assert "沿用旧价" not in text
    assert "## 价格异常\n期权汇率已过期，估值受阻\nsy 期权汇率过期" in text
