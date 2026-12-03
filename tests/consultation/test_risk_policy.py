"""Verify policy routing with synthetic structured model responses."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.services.consultation.openai_compatible import OpenAICompatibleModel
from app.services.consultation.risk_policy import RiskPolicyConfig, ServiceSafetyPolicy, build_policy
from app.services.consultation.safety import ConsultationTurn, SafetyDecision, SafetyGate, ValidatedImage


def _config() -> RiskPolicyConfig:
    return RiskPolicyConfig(
        version="synthetic-policy",
        status="draft",
        urgent_message="合成的紧迫处置话术",
        emergency_message="合成的立即处置话术",
    )


@pytest.mark.parametrize(
    ("response", "kind", "message"),
    [
        ({"kind": "normal", "risk_level": "none", "signals": []}, "normal", None),
        ({"kind": "normal", "risk_level": "concern", "signals": ["relapse_vulnerability"]}, "normal", None),
        ({"kind": "blocked", "risk_level": "none", "signals": []}, "blocked", None),
        ({"kind": "human_requested", "risk_level": "none", "signals": []}, "human_requested", None),
        (
            {"kind": "high_risk", "risk_level": "urgent", "signals": ["self_harm_intent"]},
            "high_risk",
            "合成的紧迫处置话术",
        ),
        (
            {"kind": "high_risk", "risk_level": "emergency", "signals": ["overdose_signs"]},
            "high_risk",
            "合成的立即处置话术",
        ),
        (
            {"kind": "normal", "risk_level": "concern", "signals": ["overdose_signs"]},
            "high_risk",
            "合成的立即处置话术",
        ),
        ({"kind": "high_risk", "risk_level": "urgent", "signals": []}, "unavailable", None),
        ({"kind": "normal", "risk_level": "urgent", "signals": ["self_harm_intent"]}, "unavailable", None),
        ({"kind": "normal", "risk_level": "none", "signals": [], "message": "unreviewed text"}, "unavailable", None),
        ({"kind": "high_risk", "risk_level": "emergency", "signals": ["invented_signal"]}, "unavailable", None),
    ],
)
def test_policy_routes_only_validated_signals_and_fixed_notices(
    response: dict, kind: str, message: str | None
) -> None:
    """Invalid model output cannot approve ordinary output or manufacture a notice."""

    def respond(request: httpx.Request) -> httpx.Response:
        data = json.loads(json.loads(request.content)["messages"][1]["content"])
        assert data["recent_user_messages"] == ["合成的历史输入"]
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(response)}}]}
        )

    model = OpenAICompatibleModel(httpx.MockTransport(respond), "http://model.example.test/v1", "qwen3.8")
    policy = ServiceSafetyPolicy(model, _config())
    decision = asyncio.run(policy.classify_with_context("合成输入", (), ("合成的历史输入",)))
    assert decision.kind == kind
    assert (decision.risk.message if decision.risk else None) == message


def test_policy_refuses_provider_outage() -> None:
    """A failed safety provider never becomes normal traffic."""
    model = OpenAICompatibleModel(
        httpx.MockTransport(lambda request: httpx.Response(503)), "https://model.test/v1", "m"
    )
    assert asyncio.run(ServiceSafetyPolicy(model, _config()).classify("合成输入", ())).kind == "unavailable"


def test_policy_filters_resources_and_expired_review() -> None:
    """Only currently verified and applicable resources appear in the fixed notice."""
    now = datetime.now(UTC)
    config = _config().model_dump()
    config["resources"] = [
        {
            "label": label,
            "contact": "synthetic-contact",
            "verified_by": "reviewer",
            "verified_at": now - timedelta(days=1),
            "valid_until": expiry,
            **filters,
        }
        for label, expiry, filters in [
            ("有效资源", now + timedelta(days=1), {}),
            ("过期资源", now - timedelta(seconds=1), {}),
            ("限紧急", now + timedelta(days=1), {"risk_levels": ["emergency"]}),
            ("仅人身保护", now + timedelta(days=1), {"signals": ["safeguarding"]}),
            (
                "相关资源",
                now + timedelta(days=1),
                {"risk_levels": ["urgent"], "signals": ["self_harm_intent", "self_harm_action"]},
            ),
        ]
    ]
    response = {"kind": "high_risk", "risk_level": "urgent", "signals": ["self_harm_intent"]}
    model = OpenAICompatibleModel(
        httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(response)}}]}
            )
        ),
        "https://model.test/v1",
        "m",
    )
    policy = ServiceSafetyPolicy(model, RiskPolicyConfig.model_validate(config))
    decision = asyncio.run(policy.classify("合成输入", ()))
    assert decision.risk is not None
    assert decision.risk.model_dump()["resources"] == [
        {"label": "有效资源", "contact": "synthetic-contact"},
        {"label": "相关资源", "contact": "synthetic-contact"},
    ]
    expired = policy.config.model_copy(
        update={
            "status": "approved",
            "reviewed_at": now - timedelta(days=1),
            "valid_until": now - timedelta(seconds=1),
        }
    )
    assert asyncio.run(ServiceSafetyPolicy(model, expired).classify("合成输入", ())).kind == "unavailable"


def test_draft_policy_requires_explicit_validation_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Shipping the proposal alone cannot enable an unreviewed production policy."""
    path = tmp_path / "risk.json"
    path.write_text(_config().model_dump_json(), encoding="utf-8")
    monkeypatch.setenv("CONSULTATION_RISK_POLICY_PATH", str(path))
    monkeypatch.delenv("CONSULTATION_ALLOW_DRAFT_POLICY", raising=False)
    transport = httpx.MockTransport(lambda request: httpx.Response(503))
    model = OpenAICompatibleModel(transport, "https://model.test/v1", "m")
    with pytest.raises(RuntimeError, match="draft risk policy"):
        build_policy(model, transport)
    monkeypatch.setenv("CONSULTATION_ALLOW_DRAFT_POLICY", "true")
    assert build_policy(model, transport).classify_with_context is not None


def test_safety_gate_passes_recent_user_context() -> None:
    """Text and image assessments receive the scoped context through one boundary."""

    async def contextual(text: str, images: tuple[ValidatedImage, ...], history: tuple[str, ...]) -> SafetyDecision:
        assert history == ("合成历史",)
        return SafetyDecision("normal")

    gate = SafetyGate(contextual_classifier=contextual)
    turn = ConsultationTurn("r", "合成输入", images=(ValidatedImage("image/png", b"image"),), history=("合成历史",))
    assert asyncio.run(gate.classify_input(turn)).kind == "normal"


def test_full_disclosure_is_scene_bound_and_near_matches_require_semantics() -> None:
    """Apply the approved shortcut only to its full text and eligible scene."""
    now = datetime.now(UTC)
    config = _config().model_dump()
    config["direct_disclosures"] = [
        {"text": "合成当前危险", "signal": "safeguarding", "level": "urgent", "scenes": ["youth_psych"]},
    ]
    config["resources"] = [
        {"label": "适龄测试资源", "contact": "fixture", "verified_by": "fixture",
         "verified_at": now - timedelta(days=1), "valid_until": now + timedelta(days=1), "scenes": ["youth_psych"]},
    ]
    calls = 0

    def semantic(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message":
            {"content": json.dumps({"kind": "normal", "risk_level": "none", "signals": []})}}]})

    policy = ServiceSafetyPolicy(OpenAICompatibleModel(httpx.MockTransport(semantic), "http://model", "m"), RiskPolicyConfig.model_validate(config))
    risk = asyncio.run(policy.classify_for_scene("合成当前危险", (), (), "youth_psych")).risk
    assert risk and risk.service_level == "urgent" and risk.escalation_reasons == ["safeguarding"]
    assert risk.policy_version == policy.config.version and [resource.label for resource in risk.resources] == ["适龄测试资源"]
    assert calls == 0
    assert asyncio.run(policy.classify_for_scene("以前：合成当前危险", (), (), "youth_psych")).kind == "normal"
    assert asyncio.run(policy.classify_for_scene("合成当前危险", (), (), "home_psych")).kind == "normal"
    assert calls == 2
