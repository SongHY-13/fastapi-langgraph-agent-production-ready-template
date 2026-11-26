"""Consultation provider boundaries use synthetic responses."""

import asyncio
import json
from base64 import b64encode
from typing import Literal

import httpx
import pytest
from pydantic import ValidationError

from app.core.langgraph.consultation_graph import Evidence, ScopedInput
from app.schemas.consultation import MAX_IMAGE_BYTES, Answer, AnswerAction, AnswerSource, ImageAttachment

from app.services.consultation.attachments import ImageResolver
from app.services.consultation.identity import PlatformPrincipal
from app.services.consultation.openai_compatible import OpenAICompatibleModel
from app.services.consultation.provider_http import ProviderUnavailable
from app.services.consultation.repository import RepositoryError
from app.services.consultation.safety import ValidatedImage


def test_model_rejects_images_without_vision_approval() -> None:
    """Reject image input without contacting a text-only endpoint."""

    async def run() -> None:
        def unexpected(request: httpx.Request) -> httpx.Response:
            raise AssertionError("unexpected transport call")

        provider = OpenAICompatibleModel(httpx.MockTransport(unexpected), "http://localhost:8000/v1", "test-model")
        assert (await provider.classify("question", (ValidatedImage("image/png", b"image"),))).kind == "unavailable"

    asyncio.run(run())


@pytest.mark.parametrize("vision", [False, True])
def test_deepseek_uses_bounded_json_and_inline_vision(vision: bool) -> None:
    """Send text or approved inline vision in a bounded JSON request."""

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        assert request.headers["authorization"] == "Bearer synthetic"
        payload = json.loads(request.content)
        assert payload["model"] == "deepseek-flash"
        assert payload["thinking"] == {"type": "disabled"}
        assert payload["response_format"] == {"type": "json_object"}
        assert 0 < payload["max_tokens"] <= 768
        content = payload["messages"][1]["content"]
        if vision:
            assert content[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,YWJj"}}
        else:
            assert json.loads(content) == {"text": "question", "recent_user_messages": []}
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"kind":"normal","risk_level":"none","signals":[]}'},
                    }
                ]
            },
        )

    provider = OpenAICompatibleModel(
        httpx.MockTransport(respond),
        "https://api.deepseek.com",
        "deepseek-flash",
        api_key="synthetic",
        vision_approved=vision,
        json_mode=True,
        deepseek_disable_thinking=True,
    )
    images = (ValidatedImage("image/png", b"abc"),) if vision else ()
    assert asyncio.run(provider.classify("question", images)).kind == "normal"


@pytest.mark.parametrize("token_field", ["max_tokens", "max_completion_tokens"])
def test_local_compatible_model_uses_only_baseline_request_fields(
    monkeypatch: pytest.MonkeyPatch, token_field: Literal["max_tokens", "max_completion_tokens"]
) -> None:
    """Allow a deployment-specific base URL and a keyless local server."""

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://localhost:8000/v1/chat/completions"
        assert "authorization" not in request.headers
        payload = json.loads(request.content)
        assert payload["model"] == "customer-model"
        assert payload.keys() == {"model", "messages", token_field} and payload[token_field] == 768
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"kind":"normal","risk_level":"none","signals":[]}'},
                    }
                ]
            },
        )

    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-forwarded")
    provider = OpenAICompatibleModel(
        httpx.MockTransport(respond),
        base_url="http://localhost:8000/v1/",
        model="customer-model",
        token_limit_field=token_field,
    )
    assert asyncio.run(provider.classify("question", ())).kind == "normal"


@pytest.mark.parametrize("content", ["malformed", "[]", '{"kind":"high_risk"}', '{"kind":true}'])
def test_model_rejects_untrusted_classification(content: str) -> None:
    """Reject malformed JSON and classifications without approved semantics."""

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]})

    provider = OpenAICompatibleModel(httpx.MockTransport(respond), "http://localhost:8000/v1", "test-model")
    assert asyncio.run(provider.classify("question", ())).kind == "unavailable"


@pytest.mark.parametrize("action_code", ["booking", "forged"])
def test_model_draft_and_review_use_only_approved_actions(action_code: str) -> None:
    """Send allowed action codes and review the full displayed result."""
    action = AnswerAction(action_code="booking", label="预约挂号", params={})
    source = AnswerSource.model_validate(
        {"source_id": "source", "title": "流程", "source_url": "https://example.test"}
    )
    followup = "需要什么材料？"

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        instruction = payload["messages"][0]["content"]
        user_data = json.loads(payload["messages"][1]["content"])
        if "allowed_action_codes" in user_data:
            assert "中文" in instruction and "source_ids" in instruction
            assert user_data["allowed_action_codes"] == ["booking"]
            assert user_data["history"] == [["先前的问题", "先前的回答"]]
            result = {
                "text": "可预约",
                "source_ids": ["source"],
                "action_codes": [action_code],
                "followups": [followup],
                "medical": False,
            }
        else:
            assert "审核" in instruction and "approved" in instruction
            assert user_data["actions"] == [action.model_dump()]
            assert user_data["followups"] == [followup]
            result = {"approved": True}
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}]}
        )

    async def exercise() -> None:
        provider = OpenAICompatibleModel(
            httpx.MockTransport(respond), "http://localhost:8000/v1", "test-model", allowed_actions=(action,)
        )
        evidence = (Evidence(source, "流程正文"),)
        scoped = ScopedInput("如何预约？", (), (("先前的问题", "先前的回答"),), evidence=evidence)
        if action_code == "forged":
            with pytest.raises(ProviderUnavailable):
                await provider.draft(scoped, evidence)
            return
        draft = await provider.draft(scoped, evidence)
        assert draft.actions == (action,)
        assert await provider.review(
            scoped,
            Answer(
                answer_id="answer",
                text=draft.text,
                sources=[source],
                actions=list(draft.actions),
                followups=list(draft.followups),
            ),
        )

    asyncio.run(exercise())


@pytest.mark.parametrize("citation", ["a", "oversized"])
def test_model_draft_uses_ranked_passages_within_budget(citation: str) -> None:
    """Keep both ranked passages for one source and reject sources outside the evidence budget."""
    source_a = AnswerSource.model_validate({"source_id": "a", "title": "A", "source_url": "https://example.test/a"})
    source_b = AnswerSource.model_validate({"source_id": "b", "title": "B", "source_url": "https://example.test/b"})
    oversized = AnswerSource.model_validate(
        {"source_id": "oversized", "title": "oversized", "source_url": "https://example.test/oversized"}
    )
    evidence = (
        Evidence(source_a, "First"),
        Evidence(source_b, "Second"),
        Evidence(source_a, "Third"),
        Evidence(source_a, "First"),
        Evidence(oversized, "x" * 12001),
    )

    def respond(request: httpx.Request) -> httpx.Response:
        data = json.loads(json.loads(request.content)["messages"][1]["content"])
        assert data["evidence"] == [
            {"source_id": "a", "excerpt": "First"},
            {"source_id": "b", "excerpt": "Second"},
            {"source_id": "a", "excerpt": "Third"},
        ]
        result = {"text": "答复", "source_ids": [citation], "action_codes": [], "followups": [], "medical": True}
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}]}
        )

    provider = OpenAICompatibleModel(httpx.MockTransport(respond), "http://localhost:8000/v1", "test-model")
    scoped = ScopedInput("需要了解哪些康复知识？", ())
    if citation == "oversized":
        with pytest.raises(ProviderUnavailable):
            asyncio.run(provider.draft(scoped, evidence))
        return
    candidate = asyncio.run(provider.draft(scoped, evidence))
    assert candidate.source_ids == ("a",)
    assert candidate.medical is True


@pytest.mark.parametrize("medical", [None, "true", 1])
def test_model_draft_rejects_nonboolean_medical_flag(medical: object) -> None:
    """Require an explicit JSON boolean for the medical disclaimer signal."""
    source = AnswerSource.model_validate({"source_id": "a", "title": "A", "source_url": "https://example.test/a"})

    def respond(request: httpx.Request) -> httpx.Response:
        result = {"text": "答复", "source_ids": ["a"], "action_codes": [], "followups": [], "medical": medical}
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}]}
        )

    provider = OpenAICompatibleModel(httpx.MockTransport(respond), "http://localhost:8000/v1", "test-model")
    with pytest.raises(ProviderUnavailable):
        asyncio.run(provider.draft(ScopedInput("如何预约？", ()), (Evidence(source, "正文"),)))


def test_model_review_uses_only_retained_cited_evidence_and_resolved_query() -> None:
    """Ground the output review in the same excerpts available when drafting."""
    source_a = AnswerSource.model_validate({"source_id": "a", "title": "A", "source_url": "https://example.test/a"})
    source_b = AnswerSource.model_validate({"source_id": "b", "title": "B", "source_url": "https://example.test/b"})
    uncited_excerpt = "x" * 11990
    scoped = ScopedInput(
        "要什么材料？",
        (),
        retrieval_query="入所申请材料",
        evidence=(
            Evidence(source_a, "材料列表"),
            Evidence(source_b, uncited_excerpt),
            Evidence(source_a, "不应因审核过滤其他来源而补进这段"),
        ),
    )
    requests: list[object] = []

    def respond(request: httpx.Request) -> httpx.Response:
        data = json.loads(json.loads(request.content)["messages"][1]["content"])
        requests.append(data)
        assert data["question"] == "要什么材料？"
        assert data["retrieval_query"] == "入所申请材料"
        assert data["evidence"] == [{"source_id": "a", "excerpt": "材料列表"}]
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": '{"approved":true}'}}]}
        )

    provider = OpenAICompatibleModel(httpx.MockTransport(respond), "http://localhost:8000/v1", "test-model")
    answer = Answer(answer_id="answer", text="请携带材料。", sources=[source_a], actions=[], followups=[])
    assert asyncio.run(provider.review(scoped, answer))
    assert not asyncio.run(provider.review(ScopedInput("缺少证据", ()), answer))
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("host", "status", "media_type", "decoded", "code", "calls"),
    [
        ("other.example", 200, "image/png", True, "INVALID_ATTACHMENT", 0),
        ("images.example", 302, "image/png", True, "ATTACHMENT_UNAVAILABLE", 1),
        ("images.example", 200, "image/jpeg", True, "INVALID_ATTACHMENT", 1),
        ("images.example", 403, "image/png", True, "ATTACHMENT_UNAVAILABLE", 1),
        ("images.example", 200, "image/png", False, "INVALID_ATTACHMENT", 1),
        ("images.example", 200, "image/png", None, "IMAGE_UNSUPPORTED", 0),
    ],
)
def test_image_resolver_rejects_unapproved_or_unreadable_transport(
    host: str, status: int, media_type: str, decoded: bool | None, code: str, calls: int
) -> None:
    """Reject unavailable or unauthorized image input before classification."""
    requests: list[httpx.URL] = []

    async def authorize(principal: PlatformPrincipal, file_id: str) -> ImageAttachment | None:
        raise AssertionError("load accepts an already-authorized attachment")

    async def decode(image: ValidatedImage) -> bool:
        return decoded is True

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url)
        return httpx.Response(
            status,
            headers={"Content-Type": media_type, "Location": "https://other.example/redirect"},
            content=b"\x89PNG\r\n\x1a\n",
        )

    resolver = ImageResolver(
        authorize, decode if decoded is not None else None, httpx.MockTransport(respond), frozenset({"images.example"})
    )
    attachment = ImageAttachment.model_validate(
        {"file_id": "image", "media_type": "image/png", "read_url": f"https://{host}/original"}
    )
    with pytest.raises(RepositoryError, match=code):
        asyncio.run(resolver.load(attachment))
    assert len(requests) == calls


def test_inline_image_rejects_oversize_decoded_bytes() -> None:
    """Apply the size limit to decoded image bytes."""
    encoded = b64encode(b"x" * (MAX_IMAGE_BYTES + 1)).decode("ascii")
    with pytest.raises(ValidationError, match="inline image exceeds"):
        ImageAttachment(file_id="image", media_type="image/png", content_base64=encoded)


def test_model_draft_and_review_keep_full_size_ragflow_passage() -> None:
    """Retain a valid maximum-size passage through both model calls."""
    source = AnswerSource.model_validate(
        {"source_id": "long", "title": "Long passage", "source_url": "https://example.test/long"}
    )
    excerpt = "文" * 12000
    evidence = (Evidence(source, excerpt),)
    scoped = ScopedInput("question", (), evidence=evidence)
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        data = json.loads(json.loads(request.content)["messages"][1]["content"])
        assert data["evidence"] == [{"source_id": "long", "excerpt": excerpt}]
        if "allowed_action_codes" in data:
            seen.append("draft")
            result = {"text": "答复", "source_ids": ["long"], "action_codes": [], "followups": [], "medical": False}
        else:
            seen.append("review")
            result = {"approved": True}
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}]}
        )

    async def exercise() -> None:
        model = OpenAICompatibleModel(httpx.MockTransport(respond), "http://127.0.0.1:8000/v1", "test")
        draft = await model.draft(scoped, evidence)
        answer = Answer(answer_id="a", text=draft.text, sources=[source], actions=[], followups=[])
        assert await model.review(scoped, answer)

    asyncio.run(exercise())
    assert seen == ["draft", "review"]
