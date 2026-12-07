"""Exercise configured model requests and fail-closed structured decisions."""

import asyncio
import json
from typing import Any

import httpx
import pytest
from langfuse import Langfuse
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.core.langgraph.consultation_graph import ScopedInput
from app.schemas.consultation import Answer, AnswerAction
from app.services.consultation.openai_compatible import OpenAICompatibleModel
from app.services.consultation.provider_http import ProviderUnavailable
from app.services.consultation.safety import ValidatedImage


def test_role_limits_and_support_review_without_sources() -> None:
    """Exercise role-specific token limits and review a source-free support reply."""
    limits: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        limits.append(payload["max_tokens"])
        data = json.loads(payload["messages"][1]["content"])
        if "recent_user_messages" in data:
            return _response({"kind": "normal", "risk_level": "none", "signals": []})
        assert data["scene"] == "youth_psych"
        if "emotion" in payload["messages"][0]["content"]:
            assert "kind、missing、retrieval_query、medical 和 emotion" in payload["messages"][0]["content"]
            return _response({"kind": "support", "emotion": "unknown", "medical": False, "missing": None, "retrieval_query": None})
        assert data["support_principles"] == "合成原则" and not data["evidence"]
        if "draft" in data:
            assert "拒绝" in payload["messages"][0]["content"] and data["followups"] == ["你想说说吗？"]
            return _response({"approved": True})
        return _response({"text": "我听到了。", "source_ids": [], "action_codes": [], "followups": ["你想说说吗？"], "medical": False})

    async def exercise() -> None:
        model = OpenAICompatibleModel(httpx.MockTransport(respond), "http://model/v1", "m",
            max_output_tokens=999, safety_max_output_tokens=11, route_max_output_tokens=22,
            draft_max_output_tokens=33, review_max_output_tokens=44)
        scoped = ScopedInput("我有点累", (), scene="youth_psych", support_only=True, support_principles="合成原则")
        await model.assess_safety(scoped.text, (), scene=scoped.scene)
        assert (await model.route_question(scoped)).kind == "support"
        candidate = await model.draft(scoped, ())
        answer = Answer(answer_id="a", sources=[], text=candidate.text, actions=[], followups=list(candidate.followups))
        assert await model.review(scoped, answer)
        assert limits == [11, 22, 33, 44]

    asyncio.run(exercise())


def _response(result: object) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4},
        },
    )


@pytest.mark.parametrize("selection", [["talk"], ["talk", "reflect"], ["open"], ["other"], ["extra_param"]])
def test_support_can_offer_one_registered_message_prefill(selection: list[str]) -> None:
    """Give the drafter only safe scene choices and submit the selected card text for review."""
    talk = AnswerAction(action_code="talk", label="聊聊我的感受", params={"kind": "prefill_message", "text": "我想再聊一会儿。"})
    reflect = AnswerAction(action_code="reflect", label="说说压力", params={"kind": "prefill_message", "text": "我想聊聊压力。"})
    other = talk.model_copy(update={"action_code": "other"})
    navigate = AnswerAction(action_code="open", label="平台入口", params={"route": "/booking"})
    extra = talk.model_copy(update={"action_code": "extra_param", "params": {**talk.params, "route": "/booking"}})
    reviewed: list[list[dict[str, object]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        instructions = payload["messages"][0]["content"]
        data = json.loads(payload["messages"][1]["content"])
        if "draft" in data:
            assert "params.text" in instructions
            reviewed.append(data["actions"])
            return _response({"approved": True})
        assert "action_choices" in instructions
        assert data["allowed_action_codes"] == ["talk", "reflect"]
        assert data["action_choices"] == [
            {"action_code": card.action_code, "label": card.label, "prefill_text": card.params["text"]}
            for card in (talk, reflect)
        ]
        return _response({"text": "我在听。", "source_ids": [], "medical": False, "action_codes": selection})

    async def exercise() -> None:
        model = OpenAICompatibleModel(
            httpx.MockTransport(respond), "http://model/v1", "m",
            scene_actions={"home_psych": (other,), "youth_psych": (talk, reflect, navigate, extra)},
        )
        scoped = ScopedInput("合成输入", (), scene="youth_psych", support_only=True, support_principles="合成原则")
        answer = Answer(answer_id="a", text="我在听。", actions=[], followups=[], sources=[])
        if selection == ["talk"]:
            candidate = await model.draft(scoped, ())
            assert candidate.actions == (talk,)
            assert await model.review(scoped, answer.model_copy(update={"actions": list(candidate.actions)}))
            assert reviewed == [[talk.model_dump(mode="json")]]
        else:
            with pytest.raises(ProviderUnavailable):
                await model.draft(scoped, ())
            cards = {item.action_code: item for item in (talk, reflect, navigate, other, extra)}
            assert not await model.review(scoped, answer.model_copy(update={"actions": [cards[code] for code in selection]}))
            assert not reviewed

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("endpoint", "key"),
    [
        ("http://localhost:1025/v1", None),
        ("http://model-node:1025/v1/chat/completions", None),
        ("https://subscription.example.test/v1/chat/completions", "synthetic-key"),
    ],
)
def test_model_configures_output_limit_and_explicit_sampling(endpoint: str, key: str | None) -> None:
    """Forward explicit generation settings to local, separate-node, and remote providers."""

    def respond(request: httpx.Request) -> httpx.Response:
        expected_url = endpoint if endpoint.endswith("/chat/completions") else endpoint + "/chat/completions"
        assert str(request.url) == expected_url
        assert request.headers.get("authorization") == (f"Bearer {key}" if key else None)
        payload = json.loads(request.content)
        assert payload["model"] == "qwen3.8"
        assert payload["max_completion_tokens"] == 4096
        assert payload["temperature"] == 0.2
        assert payload["top_p"] == 0.9
        assert "do_sample" not in payload
        assert "response_format" not in payload
        return _response({"kind": "normal", "risk_level": "none", "signals": []})

    model = OpenAICompatibleModel(
        httpx.MockTransport(respond),
        endpoint,
        "qwen3.8",
        api_key=key,
        token_limit_field="max_completion_tokens",
        max_output_tokens=4096,
        temperature=0.2,
        top_p=0.9,
    )
    assert asyncio.run(model.assess_safety("一般咨询", ())) == {
        "kind": "normal",
        "risk_level": "none",
        "signals": [],
    }


def _stream_response(*events: object) -> httpx.Response:
    body = "".join(
        f"data: {event if event == '[DONE]' else json.dumps(event, ensure_ascii=False)}\r\n\r\n" for event in events
    )
    return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=body.encode())


def _chunk(*, content: str | None = None, finish_reason: str | None = None) -> dict[str, object]:
    delta = {"content": content} if content is not None else {}
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}


def test_qwen_stream_buffers_structured_content_and_requests_usage() -> None:
    """Read the provider's full non-thinking stream before returning structured output."""

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["chat_template_kwargs"] == {"enable_thinking": False}
        assert "thinking" not in payload
        assert payload["stream"] is True
        assert payload["stream_options"] == {"include_usage": True}
        return _stream_response(
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]},
            _chunk(content='{"in_'),
            _chunk(content='scope": true}'),
            _chunk(finish_reason="stop"),
            {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}},
            "[DONE]",
        )

    model = OpenAICompatibleModel(
        httpx.MockTransport(respond), "http://model/v1", "qwen3.8", qwen_disable_thinking=True, stream=True
    )
    assert asyncio.run(model.is_in_scope(ScopedInput("咨询", ())))


@pytest.mark.parametrize(
    "tail",
    [
        (),
        (_chunk(finish_reason="stop"),),
        ("[DONE]",),
        (_chunk(finish_reason="length"), "[DONE]"),
        (_chunk(finish_reason="stop"), _chunk(content="unexpected text"), "[DONE]"),
        (_chunk(finish_reason="stop"), "[DONE]", _chunk(content="unexpected text")),
    ],
)
def test_qwen_stream_rejects_truncated_or_unfinished_output(tail: tuple[object, ...]) -> None:
    """Discard even a valid JSON object when generation fails to finish normally."""
    model = OpenAICompatibleModel(
        httpx.MockTransport(lambda request: _stream_response(_chunk(content='{"in_scope": true}'), *tail)),
        "http://model/v1",
        "qwen3.8",
        stream=True,
    )
    with pytest.raises(ProviderUnavailable):
        asyncio.run(model.is_in_scope(ScopedInput("咨询", ())))


@pytest.mark.parametrize(
    "options",
    [
        {"max_output_tokens": 0},
        {"deepseek_disable_thinking": True, "qwen_disable_thinking": True},
        {"max_output_tokens": True},
        {"max_output_tokens": 1.5},
        {"temperature": -0.1},
        {"temperature": float("nan")},
        {"temperature": 2.1},
        {"top_p": -0.1},
        {"top_p": 1.1},
        {"top_p": float("inf")},
    ],
)
def test_model_rejects_invalid_generation_settings(options: dict[str, Any]) -> None:
    """Reject invalid configuration before sending a provider request."""
    with pytest.raises(ValueError):
        OpenAICompatibleModel(httpx.MockTransport(lambda request: _response({})), "http://model/v1", "qwen", **options)


def test_safety_assessment_returns_structured_signals_and_chinese_instruction() -> None:
    """Use the safety instruction and inline images while retaining fixed JSON keys."""

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        instruction = payload["messages"][0]["content"]
        assert "风险" in instruction and "high_risk" in instruction and "risk_level" in instruction
        content = payload["messages"][1]["content"]
        assert json.loads(content[0]["text"]) == {
            "text": "我现在想伤害自己",
            "recent_user_messages": ["最近情绪很低落"],
        }
        assert content[1]["image_url"]["url"] == "data:image/png;base64,YWJj"
        assert "temperature" not in payload and "top_p" not in payload and "do_sample" not in payload
        return _response({"kind": "high_risk", "risk_level": "urgent", "signals": ["self_harm_intent"]})

    model = OpenAICompatibleModel(httpx.MockTransport(respond), "http://model/v1", "qwen", vision_approved=True)
    assert asyncio.run(
        model.assess_safety(
            "我现在想伤害自己",
            (ValidatedImage("image/png", b"abc"),),
            history=("最近情绪很低落",),
        )
    ) == {
        "kind": "high_risk",
        "risk_level": "urgent",
        "signals": ["self_harm_intent"],
    }


@pytest.mark.parametrize(
    "result",
    [
        {"kind": "normal"},
        {"kind": "normal", "risk_level": "none", "signals": "none"},
        {"kind": "normal", "risk_level": "none", "signals": [True]},
        {"kind": "invented", "risk_level": "none", "signals": []},
        {"kind": "high_risk", "risk_level": "concern", "signals": ["self_harm_intent"]},
        {"kind": "high_risk", "risk_level": "emergency", "signals": []},
        {"kind": "normal", "risk_level": "urgent", "signals": ["self_harm_intent"]},
        {"kind": "normal", "risk_level": "none", "signals": [], "message": "unapproved notice"},
    ],
)
def test_safety_assessment_rejects_ambiguous_or_unapproved_fields(result: dict[str, object]) -> None:
    """Keep malformed model output out of the reviewed policy mapping."""
    model = OpenAICompatibleModel(httpx.MockTransport(lambda request: _response(result)), "http://model/v1", "qwen")
    with pytest.raises(ProviderUnavailable):
        asyncio.run(model.assess_safety("咨询", ()))


@pytest.mark.parametrize("in_scope", [True, False])
def test_scope_uses_independent_chinese_instruction_and_context(in_scope: bool) -> None:
    """Distinguish a real scope decision from a safety decision using the current context."""

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        instruction = payload["messages"][0]["content"]
        assert "服务范围" in instruction and "in_scope" in instruction
        assert json.loads(payload["messages"][1]["content"]) == {
            "question": "这个怎么办？",
            "history": [["办理流程", "现有答复"]],
        }
        return _response({"in_scope": in_scope})

    model = OpenAICompatibleModel(httpx.MockTransport(respond), "http://model/v1", "qwen")
    assert asyncio.run(model.is_in_scope(ScopedInput("这个怎么办？", (), (("办理流程", "现有答复"),)))) is in_scope


@pytest.mark.parametrize("result", [{}, {"in_scope": "false"}, {"in_scope": 0}, {"in_scope": True, "extra": 1}])
def test_scope_malformed_decision_raises_provider_failure(result: dict[str, object]) -> None:
    """A provider failure must not count as an out-of-scope user turn."""
    model = OpenAICompatibleModel(httpx.MockTransport(lambda request: _response(result)), "http://model/v1", "qwen")
    with pytest.raises(ProviderUnavailable):
        asyncio.run(model.is_in_scope(ScopedInput("咨询", ())))


def test_scope_transport_failure_raises_provider_failure() -> None:
    """Propagate a failed scope check as unavailable."""
    model = OpenAICompatibleModel(httpx.MockTransport(lambda request: httpx.Response(503)), "http://model/v1", "qwen")
    with pytest.raises(ProviderUnavailable):
        asyncio.run(model.is_in_scope(ScopedInput("咨询", ())))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [200, 503])
def test_direct_model_trace_contains_metadata_without_consultation_content(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    stream: bool,
) -> None:
    """Export real generation spans without raw prompts, credentials, images, or model output."""
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    exporter = InMemorySpanExporter()
    traces = TracerProvider()
    traces.add_span_processor(SimpleSpanProcessor(exporter))
    client = Langfuse(tracing_enabled=False)
    monkeypatch.setattr(client, "_otel_tracer", traces.get_tracer("consultation-test"))

    def respond(request: httpx.Request) -> httpx.Response:
        if status != 200:
            return httpx.Response(status)
        if stream:
            return _stream_response(
                _chunk(content='{"in_scope": true}'),
                _chunk(finish_reason="stop"),
                {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 4}},
                "[DONE]",
            )
        return _response({"in_scope": True})

    model = OpenAICompatibleModel(
        httpx.MockTransport(respond),
        "https://model.example.test/v1",
        "qwen3.8",
        api_key="secret-marker",
        vision_approved=True,
        trace_client=client,
        stream=stream,
    )
    scoped = ScopedInput("private-input-marker", (ValidatedImage("image/png", b"private-image-marker"),))
    try:
        if status == 503:
            with pytest.raises(ProviderUnavailable):
                asyncio.run(model.is_in_scope(scoped))
        else:
            assert asyncio.run(model.is_in_scope(scoped))
        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        attributes = dict(spans[0].attributes or {})
        assert attributes["langfuse.observation.type"] == "generation"
        assert attributes["langfuse.observation.model.name"] == "qwen3.8"
        assert "langfuse.observation.input" not in attributes
        assert "langfuse.observation.output" not in attributes
        if status == 200:
            assert json.loads(str(attributes["langfuse.observation.usage_details"])) == {
                "prompt_tokens": 12,
                "completion_tokens": 4,
            }
        rendered = str(attributes) + str(spans[0].events)
        assert "private-input-marker" not in rendered and "private-image-marker" not in rendered
        assert "secret-marker" not in rendered and "image_url" not in rendered and "in_scope" not in rendered
    finally:
        traces.shutdown()
