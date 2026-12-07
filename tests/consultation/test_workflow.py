"""Deterministic tests for consultation safety and review."""

import asyncio
import importlib
from typing import Literal, Never

import pytest
from pydantic import AnyUrl

from app.core.langgraph.consultation_graph import (
    Candidate,
    ConsultationRoute,
    ConsultationWorkflow,
    Evidence,
    ScopedInput,
)
from app.schemas.consultation import Answer, AnswerAction, AnswerSource, ImageAttachment, RiskNotice
from app.services.consultation.diagnostics import Diagnostics, diagnostic_scope
from app.services.consultation.identity import PlatformPrincipal
from app.services.consultation.repository import GenerationLease
from app.services.consultation.safety import AdmissionSafety, ConsultationTurn, SafetyDecision, SafetyGate, ValidatedImage


def test_absent_safety_provider_fails_closed() -> None:
    """Require an explicit trusted classifier."""
    safety = importlib.import_module("app.services.consultation.safety")
    gate = safety.SafetyGate()
    turn = safety.ConsultationTurn(request_id="request", text="question")
    assert asyncio.run(gate.classify_input(turn)).kind == "unavailable"


def test_text_risk_bypasses_image_loading() -> None:
    """Route text emergencies before attempting any image reads."""
    notice = RiskNotice(status="human_handoff_required", message="Platform attention required", resources=[])

    async def classify(text: str, images: tuple[ValidatedImage, ...]) -> SafetyDecision:
        assert text == "emergency" and not images
        return SafetyDecision("high_risk", notice)

    loaded = False

    async def load(image: ImageAttachment) -> ValidatedImage:
        nonlocal loaded
        loaded = True
        raise RuntimeError(image.file_id)

    image = ImageAttachment.model_validate({"file_id": "x", "media_type": "image/png", "content_base64": "eA=="})
    decision = asyncio.run(SafetyGate(classify, load).classify_input(ConsultationTurn("r", "emergency", (image,))))
    assert decision.risk == notice
    assert not loaded


@pytest.mark.parametrize(
    "mode", ["accepted", "blocked", "human_requested", "unavailable", "retrieval", "rejected", "revoked", "image_only"]
)
def test_reviewed_wire_payload(mode: str) -> None:
    """Expose only the reviewed v0.4 display payload and log the blocking stage."""

    async def classify(text: str, images: tuple[ValidatedImage, ...]) -> SafetyDecision:
        if mode == "blocked":
            return SafetyDecision("blocked")
        if mode == "human_requested":
            return SafetyDecision("human_requested")
        if mode == "unavailable":
            return SafetyDecision("unavailable")
        return SafetyDecision("normal")

    async def retrieve(scoped: ScopedInput) -> tuple[Evidence, ...]:
        if mode == "retrieval":
            raise TimeoutError
        source = AnswerSource.model_validate(
            {"source_id": "s", "title": "Source", "source_url": "https://example.test"}
        )
        return (Evidence(source, "applicable excerpt"),)

    async def draft(scoped: ScopedInput, evidence: tuple[Evidence, ...]) -> Candidate:
        return Candidate("candidate text", ("s",), followups=("candidate followup",))

    async def review(scoped: ScopedInput, answer: Answer) -> bool:
        assert answer.sources[0].source_id == "s"
        return mode != "rejected"

    async def in_scope(scoped: ScopedInput) -> bool:
        assert mode != "image_only"
        return True

    async def verify_citations(answer: Answer, evidence: tuple[Evidence, ...]) -> bool:
        assert answer.sources == [evidence[0].source]
        return mode != "revoked"

    flow = ConsultationWorkflow(
        SafetyGate(classify), retrieve, draft, review, in_scope, verify_citations=verify_citations
    )
    turn = (
        ConsultationTurn("request", "", images=(ValidatedImage("image/png", b"valid image"),))
        if mode == "image_only"
        else ConsultationTurn("request", "question")
    )
    diagnostics = Diagnostics("request", 30)
    with diagnostic_scope(diagnostics):
        result = asyncio.run(flow.run_consultation(turn))
    serialized = result.model_dump_json()
    if mode == "accepted":
        assert result.answer and result.answer.text == "candidate text"
        assert "https://example.test" in serialized
    else:
        assert "candidate" not in serialized and "https://example.test" not in serialized
    if mode == "rejected":
        assert (diagnostics.reason_stage, diagnostics.reason) == ("review", "review_rejected")
    if mode == "human_requested":
        assert result.answer is None and result.advisory and result.advisory.reason == "user_requested"
    if mode in {"unavailable", "retrieval"}:
        assert result.status == "failed" and result.answer is None
    if mode == "image_only":
        assert result.answer and result.answer.text == "你想了解图片中的哪部分内容？" and result.advisory is None


def test_worker_text_risk_precedes_attachment_resolution() -> None:
    """Persist a changed text risk disposition even when the image is unavailable."""
    notice = RiskNotice(status="human_handoff_required", message="Platform attention required", resources=[])

    async def classify(text: str, images: tuple[ValidatedImage, ...]) -> SafetyDecision:
        return SafetyDecision("high_risk", notice)

    async def unavailable(*args: object) -> Never:
        raise AssertionError("Risk must bypass all remaining providers")

    workflow = ConsultationWorkflow(
        SafetyGate(classify), unavailable, unavailable, unavailable, unavailable, resolve_images=unavailable
    )
    lease = GenerationLease(
        "generation",
        "session",
        "turn",
        PlatformPrincipal("platform", "tenant", "subject"),
        "urgent text",
        "text",
        [{"file_id": "file", "media_type": "image/png"}],
        "token",
        1,
    )
    result = asyncio.run(workflow.run_lease(lease))
    assert result.risk == notice and result.answer is None


@pytest.mark.parametrize("kind", ["clarify", "legal_handoff"])
def test_business_route_finishes_before_retrieval(kind: Literal["clarify", "legal_handoff"]) -> None:
    """Deliver a safe clarification or approved legal referral through the existing answer."""
    action = AnswerAction(action_code="platform_legal_aid", label="法律援助", params={})

    async def classify(text: str, images: tuple[ValidatedImage, ...]) -> SafetyDecision:
        return SafetyDecision("normal")

    async def route(scoped: ScopedInput) -> ConsultationRoute:
        return ConsultationRoute("clarify", missing="procedure") if kind == "clarify" else ConsultationRoute(kind)

    async def unused(*args: object) -> Never:
        raise AssertionError("An early business route must not call the remaining providers")

    workflow = ConsultationWorkflow(
        SafetyGate(classify),
        unused,
        unused,
        unused,
        unused,
        allowed_actions=(action,),
        route_question=route,
        legal_aid_action_code=action.action_code,
    )
    lease = GenerationLease(
        "generation",
        "session",
        "turn",
        PlatformPrincipal("platform", "tenant", "subject"),
        "我想办理",
        "text",
        [],
        "token",
        1,
    )
    result = asyncio.run(workflow.run_lease(lease))
    assert result.answer and not result.answer.sources
    assert not result.unanswered and not result.effective
    assert result.clarification == (kind == "clarify")
    if kind == "clarify":
        assert "办理" in result.answer.text and not result.answer.actions
    else:
        assert "法律" in result.answer.text
        assert result.answer.actions == [
            AnswerAction(action_code=action.action_code, label=action.label, params={"source": "ai_consultation"})
        ]


def test_resolved_query_and_medical_notice_reach_review_before_delivery() -> None:
    """Keep the raw text and review the actual answer with its evidence and mandatory notice."""
    disclaimer = "本内容不构成医疗建议，具体诊疗请遵医嘱"
    source = AnswerSource(source_id="s", title="Source", source_url=AnyUrl("https://example.test"))
    evidence = (Evidence(source, "Review passage"),)

    async def classify(text: str, images: tuple[ValidatedImage, ...]) -> SafetyDecision:
        assert text == "这个怎么办"
        return SafetyDecision("normal")

    async def route(scoped: ScopedInput) -> ConsultationRoute:
        return ConsultationRoute("answer", retrieval_query="戒断管理", medical=True)

    async def retrieve(scoped: ScopedInput) -> tuple[Evidence, ...]:
        assert scoped.text == "这个怎么办" and scoped.retrieval_query == "戒断管理"
        return evidence

    async def draft(scoped: ScopedInput, passages: tuple[Evidence, ...]) -> Candidate:
        assert passages == evidence
        return Candidate("经过审校的医学科普。", ("s",))

    async def review(scoped: ScopedInput, answer: Answer) -> bool:
        assert scoped.text == "这个怎么办" and scoped.evidence == evidence
        assert answer.text.count(disclaimer) == 1
        return True

    async def unused(*args: object) -> Never:
        raise AssertionError("Configured routing replaces the legacy scope call")

    async def verify(answer: Answer, passages: tuple[Evidence, ...]) -> bool:
        return True

    workflow = ConsultationWorkflow(
        SafetyGate(classify), retrieve, draft, review, unused, route_question=route, verify_citations=verify
    )
    result = asyncio.run(workflow.run_consultation(ConsultationTurn("request", "这个怎么办")))
    assert result.answer and result.answer.text.endswith(disclaimer)


@pytest.mark.parametrize("scene", ["home_psych", "youth_psych"])
def test_support_receives_scene_principles_and_skips_retrieval(scene: Literal["home_psych", "youth_psych"]) -> None:
    """Review a supportive response using the principles approved for this entry."""
    calls: list[str] = []
    card = AnswerAction(action_code="talk", label="聊聊感受", params={"kind": "prefill_message", "text": "我想再聊一会儿。"})

    async def classify(text: str, images: tuple[ValidatedImage, ...]) -> SafetyDecision:
        calls.append("safety")
        return SafetyDecision("normal", service_level="concern")

    async def route(scoped: ScopedInput) -> ConsultationRoute:
        calls.append("route")
        assert scoped.scene == scene
        return ConsultationRoute("support", emotion="stress")

    async def draft(scoped: ScopedInput, evidence: tuple[Evidence, ...]) -> Candidate:
        calls.append("draft")
        assert not evidence and scoped.support_principles == "合成沟通原则"
        return Candidate("听起来这段时间你的压力很大。", (), (card,))

    async def review(scoped: ScopedInput, answer: Answer) -> bool:
        calls.append("review")
        assert not answer.sources and scoped.support_only
        assert answer.actions == [card]
        return True

    async def unused(*args: object) -> Never:
        raise AssertionError("support must bypass retrieval and citation services")

    workflow = ConsultationWorkflow(
        SafetyGate(classify), unused, draft, review, unused, route_question=route,
        support_principles={scene: "合成沟通原则"}, scene_actions={scene: (card,)},
    )
    result = asyncio.run(workflow.run_consultation(ConsultationTurn("request", "我好累", scene=scene)))
    assert calls == ["safety", "route", "draft", "review"]
    assert result.answer and result.answer.psychology
    assert result.answer.psychology.model_dump() == {
        "intent": "support", "emotion": "stress", "service_level": "concern", "recommended_codes": ["talk"],
    }


@pytest.mark.parametrize("revision,expected_calls", [("current", 0), ("old", 1)])
@pytest.mark.parametrize("kind", ["blocked", "human_requested"])
def test_lease_reuse_preserves_nonordinary_dispositions(
    revision: str, expected_calls: int, kind: Literal["blocked", "human_requested"],
) -> None:
    """Keep a refusal or handoff when reusing or refreshing an admission decision."""
    calls = 0

    async def classify(text: str, images: tuple[ValidatedImage, ...]) -> SafetyDecision:
        nonlocal calls
        calls += 1
        return SafetyDecision(kind)

    async def unused(*args: object) -> Never:
        raise AssertionError("terminal safety dispositions must bypass routing")

    workflow = ConsultationWorkflow(SafetyGate(classify, revision=lambda: "current"), unused, unused, unused, unused)
    lease = GenerationLease(
        "g", "s", "t", PlatformPrincipal("p", "t", "u"), "text", "text", [], "token", 1,
        admission_safety=AdmissionSafety(revision=revision, context_hash=AdmissionSafety.context_id("text", (), "general"), kind=kind),
    )
    result = asyncio.run(workflow.run_lease(lease))
    assert calls == expected_calls
    assert (result.advisory is not None) == (kind == "human_requested")
    assert (result.answer is not None) == (kind == "blocked")
