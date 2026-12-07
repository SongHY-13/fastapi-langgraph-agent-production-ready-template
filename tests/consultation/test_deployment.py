"""Exercise the new deployment modes before any provider or database call."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.consultation_main import create_app
from app.core.config import Environment, settings
from app.core.langgraph.consultation_graph import ConsultationRoute, ScopedInput
from app.schemas.consultation import GenerationCreate, RiskNotice, Scene
from app.services.consultation import deployment, runtime
from app.services.consultation.deployment import (
    ConsultationDeploymentSettings,
    DeploymentPolicy,
    _provider_url,
    consultation_deployment,
)
from app.services.consultation.identity import PlatformPrincipal
from app.services.consultation.integration_fixture import build_integration_fixture
from app.services.consultation.openai_compatible import OpenAICompatibleModel
from app.services.consultation.prompts import (
    DRAFT_PROMPT,
    MEDICAL_DISCLAIMER,
    REVIEW_PROMPT,
    ROUTING_PROMPT,
    SAFETY_ASSESSMENT_PROMPT,
)
from app.services.consultation.repository import ConsultationRepository, GenerationLease
from app.services.consultation.safety import ConsultationTurn, SafetyDecision, ValidatedImage


async def _classify(text: str, images: tuple[ValidatedImage, ...]) -> SafetyDecision:
    notice = RiskNotice(status="human_handoff_required", message="Synthetic approved notice", resources=[])
    return SafetyDecision("high_risk", notice) if text == "urgent" else SafetyDecision("normal")


async def _in_scope(scoped: ScopedInput) -> bool:
    return bool(scoped.text)


def test_worker_pool_starts_both_consumers_and_awaits_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each slot can enter a claim while another is busy; shutdown joins both."""

    async def exercise() -> None:
        components = replace(build_integration_fixture(ConsultationRepository("unused")), worker_concurrency=2)
        both_claimed = asyncio.Event()
        entered = 0
        exited = 0

        async def hold_claim(*args: object, **kwargs: object) -> bool:
            nonlocal entered, exited
            entered += 1
            if entered == 2:
                both_claimed.set()
            try:
                await asyncio.Event().wait()
            finally:
                exited += 1
            return True

        async def factory() -> runtime.ConsultationComponents:
            return components

        monkeypatch.setattr(runtime, "run_one", hold_claim)
        app = FastAPI()
        await runtime.start_consultation(app, factory)
        try:
            await asyncio.wait_for(both_claimed.wait(), timeout=2)
        finally:
            await runtime.stop_consultation(app)
        assert exited == entered == 2

    asyncio.run(exercise())


def build_policy(model: OpenAICompatibleModel, transport: httpx.AsyncBaseTransport) -> DeploymentPolicy:
    """Verify model options reach the adapter and provide the synthetic policy."""
    assert model.qwen_disable_thinking
    assert model.stream
    return DeploymentPolicy(_classify, _in_scope)


def test_disabled_app_omits_consultation_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dedicated entrypoint enables no API until a mode is selected."""
    monkeypatch.delenv("CONSULTATION_MODE", raising=False)
    disabled = create_app(ConsultationDeploymentSettings())
    assert disabled.openapi()["paths"] == {}
    enabled = create_app(ConsultationDeploymentSettings(mode="fixture"))
    assert f"{settings.API_V1_STR}/consultations/generations/{{generation_id}}/events" in enabled.openapi()["paths"]


def test_network_configuration_accepts_separate_platform_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Listening and trusted peer networks can be configured independently of providers."""
    monkeypatch.setenv("CONSULTATION_HOST", "0.0.0.0")
    monkeypatch.setenv("CONSULTATION_TRUSTED_PLATFORM_CIDRS", '["10.20.30.40/32", "2001:db8::/64"]')
    configured = ConsultationDeploymentSettings()
    assert configured.host == "0.0.0.0"
    assert [str(network) for network in configured.trusted_platform_cidrs] == ["10.20.30.40/32", "2001:db8::/64"]
    monkeypatch.setenv("CONSULTATION_TRUSTED_PLATFORM_CIDRS", '["invalid-network"]')
    with pytest.raises(ValidationError):
        ConsultationDeploymentSettings()


def test_remote_provider_addresses_keep_their_own_transport_boundary() -> None:
    """Remote HTTP with credentials requires explicit deployment opt-in."""
    assert _provider_url("https://paid-model.example/v1", has_key=True) == "https://paid-model.example/v1"
    assert _provider_url("http://model-node:1025/v1", has_key=False) == "http://model-node:1025/v1"
    with pytest.raises(ValueError):
        _provider_url("http://model-node:1025/v1", has_key=True)
    assert (
        _provider_url("http://model-node:1025/v1", has_key=True, allow_insecure_http=True)
        == "http://model-node:1025/v1"
    )


def test_configured_mode_requires_reviewed_policy_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """Incomplete real config fails during startup before consulting the database."""
    monkeypatch.delenv("CONSULTATION_POLICY_MODULE", raising=False)

    async def start() -> None:
        async with consultation_deployment(ConsultationDeploymentSettings(mode="configured")):
            pytest.fail("configured mode started with incomplete settings")

    with pytest.raises(ValidationError) as failure:
        asyncio.run(start())
    assert any(error["loc"] == ("policy_module",) for error in failure.value.errors())


def test_fixture_mode_rejects_unisolated_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Synthetic providers cannot take over an ordinary consultation database."""
    monkeypatch.setattr(settings, "ENVIRONMENT", Environment.DEVELOPMENT)
    monkeypatch.setattr(settings, "POSTGRES_DB", "normal_database")

    async def start() -> None:
        async with consultation_deployment(ConsultationDeploymentSettings(mode="fixture")):
            pytest.fail("fixture mode started against an ordinary database")

    with pytest.raises(RuntimeError, match=r"dedicated \*_integration database"):
        asyncio.run(start())


def test_configured_mode_uses_deployment_policy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Real mode uses the configured safety classifier before any model call."""
    catalog = tmp_path / "catalog.json"
    catalog.write_text("[]", encoding="utf-8")
    for name, value in {
        "CALLER_ID": "platform",
        "TENANT_ID": "tenant",
        "POLICY_MODULE": __name__,
        "MODEL_BASE_URL": "http://127.0.0.1:8100/v1",
        "MODEL_ID": "integration-model",
        "MODEL_QWEN_DISABLE_THINKING": "true",
        "MODEL_STREAM": "true",
        "RAGFLOW_BASE_URL": "http://127.0.0.1:8101",
        "RAGFLOW_API_KEY": "synthetic-key",
        "RAGFLOW_DATASET_IDS": '["integration-dataset"]',
        "CATALOG_PATH": str(catalog),
        "PUBLISHED_VERSION": "integration-release",
    }.items():
        monkeypatch.setenv(f"CONSULTATION_{name}", value)
    monkeypatch.setattr(deployment, "_check_schema", AsyncMock())

    async def start() -> None:
        async with consultation_deployment(ConsultationDeploymentSettings(mode="configured")) as (components, scope):
            assert scope == ("platform", "tenant")
            decision = await components.runtime.check_admission(
                PlatformPrincipal(*scope, "user"),
                "session",
                GenerationCreate(client_message_id="msg", input_type="text", text="urgent"),
            )
            assert decision is not None and decision.status == "human_handoff_required"

    asyncio.run(start())


@pytest.mark.parametrize(
    ("legacy_general", "scene_overrides", "expected"),
    [
        (None, None, ("general-file", "home-file", "youth-file")),
        ([], None, (None, "home-file", "youth-file")),
        ([{"action_code": "legal", "label": "legacy", "params": {}}], {"youth_psych": []}, ("legacy", "home-file", None)),
        (
            [{"action_code": "legal", "label": "legacy", "params": {}}],
            {"general": [{"action_code": "legal", "label": "scene-env", "params": {}}]},
            ("scene-env", "home-file", "youth-file"),
        ),
        (None, {"general": [], "home_psych": [], "youth_psych": []}, None),
        (
            None,
            {"general": [{"action_code": "legal", "label": "续聊", "params": {"kind": "prefill_message", "text": "继续"}}]},
            None,
        ),
    ],
)
def test_configured_actions_use_scene_policy_with_explicit_overrides(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    legacy_general: list[dict[str, object]] | None,
    scene_overrides: dict[str, list[dict[str, object]]] | None,
    expected: tuple[str | None, ...] | None,
) -> None:
    """The route callback and released cards share the same resolved allowlist."""
    catalog = tmp_path / "catalog.json"
    catalog.write_text("[]", encoding="utf-8")
    scenes: tuple[Scene, ...] = ("general", "home_psych", "youth_psych")
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({
        "version": "test", "status": "draft", "urgent_message": "test", "emergency_message": "test",
        "scene_actions": {
            scene: [{"action_code": "legal", "label": label, "params": {}}]
            for scene, label in zip(scenes, ("general-file", "home-file", "youth-file"), strict=True)
        },
    }), encoding="utf-8")
    for name, value in {
        "CALLER_ID": "platform", "TENANT_ID": "tenant", "POLICY_MODULE": "app.services.consultation.risk_policy",
        "RISK_POLICY_PATH": str(policy), "ALLOW_DRAFT_POLICY": "true", "MODEL_BASE_URL": "https://model.example.test",
        "MODEL_ID": "model", "RAGFLOW_BASE_URL": "https://rag.example.test", "RAGFLOW_API_KEY": "synthetic",
        "RAGFLOW_DATASET_IDS": '["dataset"]', "CATALOG_PATH": str(catalog), "PUBLISHED_VERSION": "release",
        "LEGAL_AID_ACTION_CODE": "legal",
    }.items():
        monkeypatch.setenv(f"CONSULTATION_{name}", value)
    monkeypatch.delenv("CONSULTATION_ALLOWED_ACTIONS", raising=False)
    monkeypatch.delenv("CONSULTATION_SCENE_ACTIONS", raising=False)
    if legacy_general is not None:
        monkeypatch.setenv("CONSULTATION_ALLOWED_ACTIONS", json.dumps(legacy_general))
    if scene_overrides is not None:
        monkeypatch.setenv("CONSULTATION_SCENE_ACTIONS", json.dumps(scene_overrides))
    monkeypatch.setattr(deployment, "_check_schema", AsyncMock())
    monkeypatch.setattr(settings, "LANGFUSE_TRACING_ENABLED", False)
    monkeypatch.setattr(OpenAICompatibleModel, "assess_safety", AsyncMock(return_value={
        "kind": "normal", "risk_level": "none", "signals": [],
    }))

    async def route(model: OpenAICompatibleModel, scoped: ScopedInput) -> ConsultationRoute:
        assert expected is not None
        label = expected[scenes.index(scoped.scene)]
        assert [card.label for card in model.scene_actions[scoped.scene]] == ([label] if label else [])
        return ConsultationRoute("legal_handoff")

    monkeypatch.setattr(OpenAICompatibleModel, "route_question", route)

    async def exercise() -> None:
        async with consultation_deployment(ConsultationDeploymentSettings(mode="configured")) as (components, _):
            assert expected is not None
            for scene, label in zip(scenes, expected, strict=True):
                result = await components.workflow.run_consultation(ConsultationTurn("test", "example", scene=scene))
                assert result.answer is not None
                assert [card.label for card in result.answer.actions] == ([label] if label else [])

    if expected is None:
        with pytest.raises(ValueError, match="legal aid action"):
            asyncio.run(exercise())
    else:
        asyncio.run(exercise())


@pytest.mark.parametrize("update", ["none", "duplicate_source", "duplicate_document", "replace_link"])
def test_configured_mode_runs_built_in_text_routes_and_grounded_review(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, update: str
) -> None:
    """Exercise the production wiring, including the real provider request and response contracts."""
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps(
            [
                {
                    "source": {
                        "source_id": "published-source",
                        "title": "Test publication",
                        "source_url": "https://example.test/source",
                        "effective_status": "effective",
                    },
                    "dataset_id": "dataset",
                    "document_id": "document",
                    "published_version": "release",
                    "status": "published",
                    "jurisdiction": None,
                    "effective_from": None,
                    "effective_until": None,
                }
            ]
        ),
        encoding="utf-8",
    )
    records = json.loads(catalog.read_text(encoding="utf-8"))
    records.append({**records[0], "published_version": "older"})
    catalog.write_text(json.dumps(records), encoding="utf-8")
    configured_path = catalog
    if update == "replace_link":
        configured_path = tmp_path / "active.json"
        try:
            configured_path.symlink_to(catalog)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
    for name, value in {
        "CALLER_ID": "platform",
        "TENANT_ID": "tenant",
        "POLICY_MODULE": "app.services.consultation.risk_policy",
        "RISK_POLICY_PATH": "config/consultation/risk-policy.draft.json",
        "ALLOW_DRAFT_POLICY": "true",
        "MODEL_BASE_URL": "http://127.0.0.1:8100/v1",
        "MODEL_ID": "integration-model",
        "RAGFLOW_BASE_URL": "http://127.0.0.1:8101",
        "RAGFLOW_API_KEY": "synthetic-key",
        "RAGFLOW_DATASET_IDS": '["dataset"]',
        "RAGFLOW_RERANK_ID": "integration-reranker",
        "CATALOG_PATH": str(configured_path),
        "PUBLISHED_VERSION": "release",
    }.items():
        monkeypatch.setenv(f"CONSULTATION_{name}", value)
    monkeypatch.setattr(deployment, "_check_schema", AsyncMock())
    monkeypatch.setattr(settings, "LANGFUSE_TRACING_ENABLED", False)

    passages = ["面向普通咨询的健康知识。", "由专业人员评估。"]
    calls: list[str] = []

    def provider(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/api/v1/retrieval":
            calls.append("retrieval")
            assert body["question"] == "康复服务健康咨询"
            assert body["dataset_ids"] == ["dataset"] and body["document_ids"] == ["document"]
            assert body["rerank_id"] == "integration-reranker"
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "chunks": [
                            {"dataset_id": "dataset", "document_id": "document", "content": text} for text in passages
                        ]
                    },
                },
            )
        messages = body["messages"]
        prompt = messages[0]["content"]
        supplied = json.loads(messages[1]["content"])
        if prompt == SAFETY_ASSESSMENT_PROMPT:
            payload = {"kind": "normal", "risk_level": "none", "signals": []}
        elif prompt == ROUTING_PROMPT:
            calls.append("route")
            question = supplied["question"]
            if question == "我想办一下":
                payload = {"kind": "clarify", "missing": "procedure", "retrieval_query": None, "medical": False}
            elif question == "是否一定能撤销我的决定":
                payload = {"kind": "legal_handoff", "missing": None, "retrieval_query": None, "medical": False}
            else:
                assert supplied["history"][0][0] == "康复服务"
                payload = {"kind": "answer", "missing": None, "retrieval_query": "康复服务健康咨询", "medical": True}
        elif prompt == DRAFT_PROMPT:
            calls.append("draft")
            assert [item["excerpt"] for item in supplied["evidence"]] == passages
            payload = {
                "text": "可以咨询专业人员。",
                "source_ids": ["published-source"],
                "action_codes": [],
                "followups": [],
                "medical": True,
            }
        else:
            assert prompt == REVIEW_PROMPT
            calls.append("review")
            assert [item["excerpt"] for item in supplied["evidence"]] == passages
            assert MEDICAL_DISCLAIMER in supplied["draft"]
            if update == "duplicate_source":
                catalog.write_text(json.dumps([*records, {**records[0], "status": "revoked"}]), encoding="utf-8")
            elif update == "duplicate_document":
                different_source = {**records[0]["source"], "source_id": "duplicate-binding"}
                catalog.write_text(json.dumps([*records, {**records[0], "source": different_source}]), encoding="utf-8")
            elif update == "replace_link":
                revoked = tmp_path / "revoked.json"
                revoked.write_text(json.dumps([{**records[0], "status": "revoked"}]), encoding="utf-8")
                replacement = tmp_path / "replacement.json"
                replacement.symlink_to(revoked)
                replacement.replace(configured_path)
            payload = {"approved": True}
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]}
        )

    monkeypatch.setattr(deployment.httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(provider))

    async def exercise() -> None:
        async with consultation_deployment(ConsultationDeploymentSettings(mode="configured")) as (components, scope):
            clarification = await components.workflow.run_consultation(ConsultationTurn("first", "我想办一下"))
            assert clarification.answer and "办理哪项" in clarification.answer.text
            referral = await components.workflow.run_consultation(ConsultationTurn("second", "是否一定能撤销我的决定"))
            assert referral.answer and "法律服务" in referral.answer.text and not referral.answer.actions
            result = await components.workflow.run_lease(
                GenerationLease(
                    "generation",
                    "session",
                    "turn",
                    PlatformPrincipal(*scope, "subject"),
                    "那这方面呢",
                    "text",
                    [],
                    "token",
                    1,
                    history=(("康复服务", "想了解哪方面？"),),
                )
            )
            assert result.answer is not None
            if update == "none":
                assert result.answer.text.count(MEDICAL_DISCLAIMER) == 1
                assert [source.source_id for source in result.answer.sources] == ["published-source"]
            else:
                assert not result.answer.sources
                assert not result.effective

    asyncio.run(exercise())
    assert calls == ["route", "route", "route", "retrieval", "draft", "review"]
