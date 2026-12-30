from __future__ import annotations

import hashlib
import json
from pathlib import Path

from scripts.export_om_openapi import render_contract

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "contracts" / "om-api" / "v1.openapi.json"
MANIFEST = ROOT / "contracts" / "om-api" / "manifest.json"


def test_checked_in_openapi_matches_fastapi_and_manifest() -> None:
    assert CONTRACT.read_text(encoding="utf-8") == render_contract()
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert manifest["api_version"] == "portfolio.api.v1"
    assert manifest["release_state"] == "unreleased"
    assert manifest["contract_release"] is None
    assert "source_commit" not in manifest
    assert manifest["sha256"] == "fc2af4327fa862755b0d2a23df1569e93631e72d5ef5cc953f99add4001208ef"
    assert manifest["sha256"] == hashlib.sha256(CONTRACT.read_bytes()).hexdigest()


def test_openapi_required_response_contracts_are_machine_readable() -> None:
    document = json.loads(CONTRACT.read_text(encoding="utf-8"))
    assert set(document["components"]["schemas"]["PublicErrorResponse"]["required"]) == {
        "success",
        "error_code",
        "message",
        "request_id",
        "details",
    }
    capital = document["paths"]["/api/v1/analysis/capital-facts"]["get"]
    valuation = document["paths"]["/api/v1/analysis/valuation-evidence"]["post"]
    assert capital["responses"]["200"]["content"]["application/json"]["schema"]
    assert valuation["responses"]["200"]["content"]["application/json"]["schema"]
    assert capital["responses"]["503"]["content"]["application/json"]["schema"]
    assert "/api/v1/futu/holdings/refresh-requests" not in document["paths"]
    assert "/api/v1/futu/holdings/durable-refresh-requests" not in document["paths"]
    assert "FutuHoldingsRefreshRequest" not in document["components"]["schemas"]
    assert "FutuHoldingsRefreshAcceptedResponse" not in document["components"]["schemas"]
    assert "NavRecordRequest" not in document["components"]["schemas"]
    assert "DailyNavJobRequest" not in document["components"]["schemas"]
    full_report_schema = document["components"]["schemas"]["FullReportResponse"]
    assert "distribution" in full_report_schema["required"]
    assert full_report_schema["properties"]["distribution"] == {
        "additionalProperties": True,
        "title": "Distribution",
        "type": "object",
    }


def test_agent_routes_are_live_but_not_in_published_om_contract():
    from types import SimpleNamespace
    from src.service.http import create_app
    from scripts.export_om_openapi import build_contract
    live = create_app(service=SimpleNamespace()).openapi()
    assert any(path.startswith('/api/v1/agent/') for path in live['paths'])
    assert not any(path.startswith('/api/v1/agent/') for path in build_contract()['paths'])
