"""Bounded OpenAI-compatible consultation adapter."""

import base64
import json
import re
from contextlib import nullcontext
from dataclasses import dataclass, field
from math import isfinite
from typing import Literal, cast

import httpx
from langfuse import Langfuse

from app.core.langgraph.consultation_graph import (
    MAX_EVIDENCE_EXCERPT_CHARACTERS,
    Candidate,
    ClarificationField,
    ConsultationRoute,
    Evidence,
    RouteKind,
    ScopedInput,
)
from app.schemas.consultation import MAX_IMAGE_BYTES, Answer, AnswerAction, Emotion, Scene
from app.services.consultation.diagnostics import record_exception, record_model_call, record_usage
from app.services.consultation.prompts import (
    DRAFT_PROMPT,
    PSYCH_ROUTING_PROMPT,
    REVIEW_PROMPT,
    ROUTING_PROMPT,
    SAFETY_ASSESSMENT_PROMPT,
    SCOPE_PROMPT,
    SUPPORT_DRAFT_PROMPT,
    SUPPORT_REVIEW_PROMPT,
)
from app.services.consultation.provider_http import ProviderUnavailable, bounded_request, parse_json
from app.services.consultation.safety import SafetyDecision, ValidatedImage


_PERSONAL_NUMBER = re.compile(r"\d(?:[ －—·()（）-]*\d){6,}")


_MAX_EVIDENCE_PASSAGES = 8
_MAX_EVIDENCE_CHARACTERS = MAX_EVIDENCE_EXCERPT_CHARACTERS


def _ranked_passages(evidence: tuple[Evidence, ...]) -> list[dict[str, str]]:
    remaining = _MAX_EVIDENCE_CHARACTERS
    passages: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in evidence:
        excerpt = item.excerpt.strip()
        source_id = item.source.source_id
        key = (source_id, excerpt)
        if not excerpt or len(excerpt) > remaining or key in seen:
            continue
        passages.append({"source_id": source_id, "excerpt": excerpt})
        seen.add(key)
        remaining -= len(excerpt)
        if len(passages) == _MAX_EVIDENCE_PASSAGES or remaining == 0:
            break
    return passages


def _completion_response(body: bytes) -> tuple[str, object]:
    envelope = parse_json(body)
    if not isinstance(envelope, dict):
        raise ProviderUnavailable
    try:
        choice = envelope["choices"][0]
        if isinstance(choice, dict) and choice.get("finish_reason") == "length":
            raise ProviderUnavailable("output_truncated")
        if not isinstance(choice, dict) or choice.get("finish_reason") != "stop":
            raise ProviderUnavailable
        value = choice["message"]["content"]
        if not isinstance(value, str):
            raise ProviderUnavailable
    except (KeyError, IndexError, TypeError):
        raise ProviderUnavailable from None
    return value, envelope.get("usage")


def _streamed_completion_response(body: bytes) -> tuple[str, object]:
    # Upstream deltas remain private until the full completion has passed application review.
    try:
        lines = body.decode("utf-8").split("\n")
    except UnicodeError:
        raise ProviderUnavailable from None

    data_lines: list[str] = []
    content: list[str] = []
    usage: object = None
    finished = done = False
    for raw_line in lines:
        line = raw_line.removesuffix("\r")
        if line.startswith("data:"):
            data_lines.append(line[5:].removeprefix(" "))
        if line or not data_lines:
            continue

        data = "\n".join(data_lines)
        data_lines.clear()
        if done:
            raise ProviderUnavailable
        if data == "[DONE]":
            done = True
            continue

        event = parse_json(data)
        if not isinstance(event, dict):
            raise ProviderUnavailable
        choices = event.get("choices")
        if not isinstance(choices, list) or len(choices) > 1:
            raise ProviderUnavailable
        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
        if not choices:
            continue

        choice = choices[0]
        if finished or not isinstance(choice, dict) or choice.get("index") != 0:
            raise ProviderUnavailable
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            raise ProviderUnavailable
        value = delta.get("content")
        if value is not None:
            if not isinstance(value, str):
                raise ProviderUnavailable
            content.append(value)

        reason = choice.get("finish_reason")
        if reason is not None:
            if reason == "length":
                raise ProviderUnavailable("output_truncated")
            if reason != "stop":
                raise ProviderUnavailable
            finished = True

    value = "".join(content)
    if not done or not finished or data_lines or len(value) > 32768:
        raise ProviderUnavailable
    return value, usage


@dataclass(frozen=True, slots=True)
class OpenAICompatibleModel:
    """Deployment-selected endpoint with explicit optional model capabilities."""

    transport: httpx.AsyncBaseTransport = field(repr=False)
    base_url: str
    model: str
    api_key: str | None = field(default=None, repr=False)
    vision_approved: bool = False
    json_mode: bool = False
    deepseek_disable_thinking: bool = False
    timeout_seconds: float = 4
    token_limit_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    allowed_actions: tuple[AnswerAction, ...] = ()
    max_output_tokens: int = 768
    temperature: float | None = None
    top_p: float | None = None
    trace_client: Langfuse | None = field(default=None, repr=False)
    qwen_disable_thinking: bool = False
    stream: bool = False
    safety_max_output_tokens: int | None = None
    route_max_output_tokens: int | None = None
    draft_max_output_tokens: int | None = None
    review_max_output_tokens: int | None = None
    scene_actions: dict[Scene, tuple[AnswerAction, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Validate deployment settings before processing consultation data."""
        try:
            url = httpx.URL(self.base_url.strip())
        except httpx.InvalidURL:
            raise ValueError("invalid consultation model base URL") from None
        if (
            url.scheme not in {"http", "https"}
            or not url.host
            or url.userinfo
            or "?" in self.base_url
            or "#" in self.base_url
        ):
            raise ValueError("invalid consultation model base URL")
        if not self.model.strip() or not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("invalid consultation model or timeout")
        if self.token_limit_field not in {"max_tokens", "max_completion_tokens"}:
            raise ValueError("invalid consultation token limit field")
        if type(self.max_output_tokens) is not int or self.max_output_tokens < 1:
            raise ValueError("invalid consultation output token limit")
        for limit in (self.safety_max_output_tokens, self.route_max_output_tokens, self.draft_max_output_tokens, self.review_max_output_tokens):
            if limit is not None and (type(limit) is not int or limit < 1):
                raise ValueError("invalid role output token limit")
        if self.temperature is not None and (not isfinite(self.temperature) or not 0 <= self.temperature <= 2):
            raise ValueError("invalid consultation temperature")
        if self.top_p is not None and (not isfinite(self.top_p) or not 0 <= self.top_p <= 1):
            raise ValueError("invalid consultation top_p")
        if self.deepseek_disable_thinking and self.qwen_disable_thinking:
            raise ValueError("choose a single consultation model thinking control")
        object.__setattr__(self, "base_url", str(url).rstrip("/"))

    async def _chat(
        self,
        instruction: str,
        data: dict[str, object],
        images: tuple[ValidatedImage, ...] = (),
        *,
        operation: Literal["safety", "scope", "draft", "review"] = "safety",
    ) -> dict[str, object]:
        if images and not self.vision_approved:
            raise ProviderUnavailable
        content: list[dict[str, object]] = [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]
        for image in images:
            if image.media_type not in {"image/png", "image/jpeg"} or not 0 < len(image.content) <= MAX_IMAGE_BYTES:
                raise ProviderUnavailable
            encoded = base64.b64encode(image.content).decode("ascii")
            content.append({"type": "image_url", "image_url": {"url": f"data:{image.media_type};base64,{encoded}"}})
        limit = {
            "safety": self.safety_max_output_tokens, "scope": self.route_max_output_tokens,
            "draft": self.draft_max_output_tokens, "review": self.review_max_output_tokens,
        }[operation] or self.max_output_tokens
        payload: dict[str, object] = {
            "model": self.model,
            self.token_limit_field: limit,
            "messages": [
                {"role": "system", "content": instruction},
                {"role": "user", "content": content if images else content[0]["text"]},
            ],
        }
        if self.json_mode:
            payload["response_format"] = {"type": "json_object"}
        if self.deepseek_disable_thinking:
            payload["thinking"] = {"type": "disabled"}
        if self.qwen_disable_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        if self.stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if self.top_p is not None:
            payload["top_p"] = self.top_p
        endpoint = self.base_url
        if not endpoint.endswith("/chat/completions"):
            endpoint += "/chat/completions"
        # Raw inputs, prompts, credentials, URLs and completions never enter the observation.
        observation = (
            self.trace_client.start_as_current_observation(
                name=f"consultation_{operation}",
                as_type="generation",
                model=self.model,
                model_parameters={"max_output_tokens": limit},
                metadata={"image_count": len(images)},
            )
            if self.trace_client is not None
            else nullcontext()
        )
        with observation as generation:
            record_model_call()
            body, content_type = await bounded_request(
                self.transport,
                "POST",
                endpoint,
                headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
                payload=payload,
                timeout=self.timeout_seconds,
                max_bytes=4 * 1024 * 1024 if self.stream else 32768,
            )
            if self.stream:
                if content_type != "text/event-stream":
                    raise ProviderUnavailable
                value, usage = _streamed_completion_response(body)
            else:
                value, usage = _completion_response(body)
            record_usage(usage)
            result = parse_json(value)
            if not isinstance(result, dict):
                raise ProviderUnavailable
            if generation is not None and isinstance(usage, dict):
                generation.update(
                    usage_details={
                        key: usage[key]
                        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                        if type(usage.get(key)) is int and usage[key] >= 0
                    }
                )
            return result

    async def assess_safety(
        self, text: str, images: tuple[ValidatedImage, ...], *, history: tuple[str, ...] = (), scene: Scene = "general"
    ) -> dict[str, object]:
        """Return structured risk evidence for a separately reviewed policy to interpret."""
        result = await self._chat(
            SAFETY_ASSESSMENT_PROMPT,
            {"text": text, "recent_user_messages": list(history), **({"scene": scene} if scene != "general" else {})},
            images,
            operation="safety",
        )
        kind = result.get("kind")
        level = result.get("risk_level")
        signals = result.get("signals")
        if (
            result.keys() != {"kind", "risk_level", "signals"}
            or kind not in ("normal", "blocked", "human_requested", "unavailable", "high_risk")
            or level not in ("none", "concern", "urgent", "emergency")
            or not isinstance(signals, list)
            or any(not isinstance(signal, str) or not signal.strip() for signal in signals)
            or (kind == "high_risk" and (level not in ("urgent", "emergency") or not signals))
            or (kind != "high_risk" and level not in ("none", "concern"))
        ):
            raise ProviderUnavailable
        return result

    async def classify(self, text: str, images: tuple[ValidatedImage, ...]) -> SafetyDecision:
        """Classify input without accepting model-generated risk notices."""
        try:
            result = await self.assess_safety(text, images)
        except ProviderUnavailable as exc:
            record_exception(exc)
            return SafetyDecision("unavailable")
        kind = result.get("kind")
        if kind == "normal":
            return SafetyDecision("normal")
        if kind == "blocked":
            return SafetyDecision("blocked")
        if kind == "human_requested":
            return SafetyDecision("human_requested")
        return SafetyDecision("unavailable")

    async def is_in_scope(self, scoped: ScopedInput) -> bool:
        """Return only an explicit scope decision, raising on an unavailable assessment."""
        result = await self._chat(
            SCOPE_PROMPT,
            {"question": scoped.text, "history": scoped.history},
            scoped.images,
            operation="scope",
        )
        if result.keys() != {"in_scope"} or type(result["in_scope"]) is not bool:
            raise ProviderUnavailable
        return result["in_scope"]

    async def route_question(self, scoped: ScopedInput) -> ConsultationRoute:
        """Build a typed route and accept only a suitable contextual search hint."""
        psychological = scoped.scene != "general"
        result = await self._chat(
            PSYCH_ROUTING_PROMPT if psychological else ROUTING_PROMPT,
            {"question": scoped.text, "history": scoped.history, **({"scene": scoped.scene} if psychological else {})},
            scoped.images,
            operation="scope",
        )
        keys = {"kind", "missing", "retrieval_query", "medical"}
        if psychological:
            keys.add("emotion")
        if result.keys() != keys:
            raise ProviderUnavailable
        raw_emotion = result.get("emotion", "unknown")
        if raw_emotion not in ("unknown", "sadness", "fear", "anger", "stress"):
            raise ProviderUnavailable
        emotion = cast(Emotion, raw_emotion)
        raw_kind = result["kind"]
        missing = result["missing"]
        medical = result["medical"]
        if psychological and raw_kind == "support":
            if missing is not None or medical is not False or result["retrieval_query"] is not None:
                raise ProviderUnavailable
            return ConsultationRoute("support", emotion=emotion)
        if raw_kind not in ("answer", "clarify", "legal_handoff", "out_of_scope") or not isinstance(medical, bool):
            raise ProviderUnavailable
        kind = cast(RouteKind, raw_kind)
        if kind == "clarify":
            if missing not in ("procedure", "region", "applicant", "stage", "topic"):
                raise ProviderUnavailable
            return ConsultationRoute(kind, missing=cast(ClarificationField, missing))
        if missing is not None:
            raise ProviderUnavailable
        if kind != "answer":
            return ConsultationRoute(kind)

        hint = result["retrieval_query"]
        query = hint.strip() if scoped.history and isinstance(hint, str) else ""
        if (
            not 0 < len(query) <= 200
            or not all(char.isalnum() or char in " ，。？！、；：-－—·《》（）()“”" for char in query)
            or not any(char.isalpha() for char in query)
            or _PERSONAL_NUMBER.search(query)
        ):
            query = ""
        return ConsultationRoute("answer", retrieval_query=query or None, medical=medical, emotion=emotion)

    def _eligible_actions(self, scoped: ScopedInput) -> dict[str, AnswerAction]:
        configured = self.scene_actions.get(scoped.scene, self.allowed_actions if scoped.scene == "general" else ())
        return {
            action.action_code: action
            for action in configured
            if not scoped.support_only or action.prefill_text is not None
        }

    async def draft(self, scoped: ScopedInput, evidence: tuple[Evidence, ...]) -> Candidate:
        """Draft using approved excerpts and cite only current evidence IDs."""
        passages = _ranked_passages(evidence)
        support = scoped.support_only and scoped.scene != "general" and bool(scoped.support_principles.strip())
        if (support and evidence) or (not passages and not support):
            raise ProviderUnavailable
        source_ids = {passage["source_id"] for passage in passages}
        actions = self._eligible_actions(scoped)
        result = await self._chat(
            SUPPORT_DRAFT_PROMPT if support else DRAFT_PROMPT,
            {
                "question": scoped.text,
                "retrieval_query": scoped.retrieval_query,
                "history": scoped.history,
                "evidence": passages,
                "allowed_action_codes": list(actions),
                "action_choices": [
                    {"action_code": action.action_code, "label": action.label, "prefill_text": action.prefill_text}
                    for action in actions.values()
                ],
                "scene": scoped.scene,
                "support_principles": scoped.support_principles,
            },
            scoped.images,
            operation="draft",
        )
        answer = result.get("text")
        ids = result.get("source_ids")
        if not isinstance(answer, str) or not answer.strip() or len(answer) > 4000:
            raise ProviderUnavailable
        if (
            not isinstance(ids, list)
            or (not ids and not support)
            or any(not isinstance(item, str) or item not in source_ids for item in ids)
        ):
            raise ProviderUnavailable
        medical = result.get("medical")
        if type(medical) is not bool or (support and medical):
            raise ProviderUnavailable
        followups = result.get("followups", [])
        codes = result.get("action_codes", [])
        if (
            not isinstance(followups, list)
            or len(followups) > (1 if support else 3)
            or any(not isinstance(item, str) or not item.strip() or len(item) > 120 for item in followups)
        ):
            raise ProviderUnavailable
        if (
            not isinstance(codes, list)
            or len(codes) > len(actions)
            or (support and len(codes) > 1)
            or any(not isinstance(code, str) or code not in actions for code in codes)
        ):
            raise ProviderUnavailable
        return Candidate(
            answer,
            tuple(dict.fromkeys(ids)),
            tuple(actions[code] for code in dict.fromkeys(codes)),
            tuple(followups),
            medical=medical,
        )

    async def review(self, scoped: ScopedInput, answer: Answer) -> bool:
        """Review the displayed result against the cited excerpts."""
        source_ids = {source.source_id for source in answer.sources}
        passages = [passage for passage in _ranked_passages(scoped.evidence) if passage["source_id"] in source_ids]
        support = scoped.support_only and scoped.scene != "general" and bool(scoped.support_principles.strip())
        if support:
            eligible = self._eligible_actions(scoped)
            if (
                scoped.evidence
                or source_ids
                or len(answer.actions) > 1
                or any(eligible.get(action.action_code) != action for action in answer.actions)
            ):
                return False
        if (not passages and not support) or {passage["source_id"] for passage in passages} != source_ids:
            return False
        result = await self._chat(
            SUPPORT_REVIEW_PROMPT if support else REVIEW_PROMPT,
            {
                "question": scoped.text,
                "retrieval_query": scoped.retrieval_query,
                "evidence": passages,
                "draft": answer.text,
                "scene": scoped.scene,
                "history": scoped.history,
                "support_principles": scoped.support_principles,
                "psychology": answer.psychology.model_dump() if answer.psychology else None,
                "followups": answer.followups,
                "actions": [action.model_dump(mode="json") for action in answer.actions],
            },
            scoped.images,
            operation="review",
        )
        if result.keys() != {"approved"} or type(result["approved"]) is not bool:
            raise ProviderUnavailable
        return result["approved"]
