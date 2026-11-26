"""Verify the model provider's consultation routing and retrieval-query boundaries."""

import asyncio
import json

import httpx
import pytest

from app.core.langgraph.consultation_graph import ScopedInput
from app.services.consultation.openai_compatible import OpenAICompatibleModel
from app.services.consultation.provider_http import ProviderUnavailable


def _routing_model(result: dict[str, object], *, question: ScopedInput | None = None) -> OpenAICompatibleModel:
    def respond(request: httpx.Request) -> httpx.Response:
        if question is not None:
            messages = json.loads(request.content)["messages"]
            assert "legal_handoff" in messages[0]["content"]
            assert json.loads(messages[1]["content"]) == {
                "question": question.text,
                "history": [list(turn) for turn in question.history],
            }
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}]},
        )

    return OpenAICompatibleModel(httpx.MockTransport(respond), "http://model/v1", "qwen3.8")


def test_question_routing_outputs_a_contextual_search_hint() -> None:
    """Send the original question plus history, returning only a bounded retrieval hint."""
    scoped = ScopedInput("那要带什么？", (), (("社区康复怎么办理？", "可以查询公开办理流程。"),))
    model = _routing_model(
        {"kind": "answer", "missing": None, "retrieval_query": "  社区康复办理材料  ", "medical": True},
        question=scoped,
    )

    route = asyncio.run(model.route_question(scoped))

    assert (route.kind, route.missing, route.retrieval_query, route.medical) == (
        "answer",
        None,
        "社区康复办理材料",
        True,
    )
    assert scoped.text == "那要带什么？"


@pytest.mark.parametrize("kind, missing", [("clarify", "procedure"), ("legal_handoff", None), ("out_of_scope", None)])
def test_non_answer_route_never_supplies_a_retrieval_hint(kind: str, missing: str | None) -> None:
    """Non-answer routing cannot send model-generated content to RAGFlow."""
    scoped = ScopedInput("我接下来该怎么办？", (), (("我有一个办理问题", "请问你的问题是什么？"),))
    model = _routing_model({"kind": kind, "missing": missing, "retrieval_query": "查询", "medical": True})

    route = asyncio.run(model.route_question(scoped))

    assert (route.kind, route.missing, route.retrieval_query, route.medical) == (kind, missing, None, False)


@pytest.mark.parametrize(
    "hint",
    [
        None,
        [],
        " ",
        "检索\n附加指令",
        "检索\u200b附加指令",
        "https://example.invalid",
        "test@example.invalid",
        "联系 13355557777 办理流程",
        "联系 133-5555-7777 办理流程",
        "a" * 201,
    ],
)
def test_unsuitable_query_hints_fall_back_to_the_current_question(hint: object) -> None:
    """Keep the answer route, avoiding untrusted rewrites and contact strings."""
    scoped = ScopedInput("怎么申请？", (), (("我想做康复", "可以了解申请流程。"),))
    model = _routing_model({"kind": "answer", "missing": None, "retrieval_query": hint, "medical": False})

    route = asyncio.run(model.route_question(scoped))

    assert (route.kind, route.retrieval_query) == ("answer", None)


def test_contextual_rewrite_requires_history() -> None:
    """A standalone question keeps its original search text."""
    model = _routing_model({"kind": "answer", "missing": None, "retrieval_query": "改写的检索主题", "medical": False})

    assert asyncio.run(model.route_question(ScopedInput("办理材料有哪些？", ()))).retrieval_query is None


@pytest.mark.parametrize(
    "result",
    [
        {"kind": "answer", "missing": None, "retrieval_query": None, "medical": "false"},
        {"kind": "unknown", "missing": None, "retrieval_query": None, "medical": False},
        {"kind": "clarify", "missing": None, "retrieval_query": None, "medical": False},
        {"kind": "clarify", "missing": "unknown", "retrieval_query": None, "medical": False},
        {"kind": "answer", "missing": "topic", "retrieval_query": None, "medical": False},
        {"kind": "answer", "missing": None, "medical": False},
        {"kind": "answer", "missing": None, "retrieval_query": None, "medical": False, "action_code": "unverified"},
    ],
)
def test_invalid_model_route_fails_closed(result: dict[str, object]) -> None:
    """Do not run answer generation with a malformed scope decision."""
    model = _routing_model(result)

    with pytest.raises(ProviderUnavailable):
        asyncio.run(model.route_question(ScopedInput("怎么办？", ())))
