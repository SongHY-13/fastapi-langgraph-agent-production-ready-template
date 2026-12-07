"""Controlled consultation graph with request data held outside checkpoint state."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Literal, TypedDict
from uuid import uuid4

from langchain_core.callbacks import BaseCallbackHandler
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from app.schemas.consultation import (
    Advisory,
    Answer,
    AnswerAction,
    AnswerSource,
    Emotion,
    GenerationCreate,
    GenerationResult,
    PsychologyMetadata,
    RiskNotice,
    Scene,
)
from app.services.consultation.diagnostics import (
    record_exception, record_reason, record_retrieval, record_safety_reused, stage,
)
from app.services.consultation.generations import ReviewedGeneration
from app.services.consultation.prompts import MEDICAL_DISCLAIMER
from app.services.consultation.identity import PlatformPrincipal
from app.services.consultation.repository import GenerationLease, RepositoryError
from app.services.consultation.safety import ConsultationTurn, SafetyDecision, SafetyGate, ValidatedImage


MAX_EVIDENCE_EXCERPT_CHARACTERS = 12_000


@dataclass(frozen=True, slots=True, repr=False)
class EvidenceBinding:
    """Internal identity of the reviewed document used at retrieval."""

    dataset_id: str
    document_id: str
    published_version: str
    sha256: str | None


@dataclass(frozen=True, slots=True, repr=False)
class Evidence:
    """A trusted applicable source with its supporting passage."""

    source: AnswerSource
    excerpt: str
    binding: EvidenceBinding | None = None


@dataclass(frozen=True, slots=True, repr=False)
class ScopedInput:
    """Current content approved for provider processing."""

    text: str
    images: tuple[ValidatedImage, ...]
    history: tuple[tuple[str, str], ...] = ()
    retrieval_query: str | None = None
    evidence: tuple[Evidence, ...] = ()
    scene: Scene = "general"
    support_only: bool = False
    support_principles: str = ""


@dataclass(frozen=True, slots=True, repr=False)
class Candidate:
    """Draft output awaiting citation, action and safety review."""

    text: str
    source_ids: tuple[str, ...]
    actions: tuple[AnswerAction, ...] = ()
    followups: tuple[str, ...] = ()
    medical: bool = False


type RouteKind = Literal["answer", "support", "clarify", "legal_handoff", "out_of_scope"]
type ClarificationField = Literal["procedure", "region", "applicant", "stage", "topic"]


@dataclass(frozen=True, slots=True, repr=False)
class ConsultationRoute:
    """Internal routing information for an input already reviewed for safety."""

    kind: RouteKind
    missing: ClarificationField | None = None
    retrieval_query: str | None = None
    medical: bool = False
    emotion: Emotion = "unknown"


_CLARIFICATION_QUESTIONS: dict[ClarificationField, str] = {
    "procedure": "请问你具体想办理哪项业务？",
    "region": "请问你准备在哪个省或市办理？只需要告诉我地区。",
    "applicant": "请问你想了解本人办理，还是家属代办的流程？",
    "stage": "请问你目前准备首次申请，还是已经提交了申请？",
    "topic": "你想具体了解哪项知识、政策或办理事项？",
}


type Retrieve = Callable[[ScopedInput], Awaitable[tuple[Evidence, ...]]]
type Draft = Callable[[ScopedInput, tuple[Evidence, ...]], Awaitable[Candidate]]
type Review = Callable[[ScopedInput, Answer], Awaitable[bool]]
type VerifyCitations = Callable[[Answer, tuple[Evidence, ...]], Awaitable[bool]]
type VerifySceneCitations = Callable[[Answer, tuple[Evidence, ...], Scene], Awaitable[bool]]
type InScope = Callable[[ScopedInput], Awaitable[bool]]
type RouteQuestion = Callable[[ScopedInput], Awaitable[ConsultationRoute]]
type ResolveImages = Callable[[GenerationLease], Awaitable[tuple[ValidatedImage, ...]]]


class _State(TypedDict):
    outcome: str


@dataclass(slots=True, repr=False, kw_only=True)
class _Run:
    turn: ConsultationTurn
    text_decision: SafetyDecision | None = None
    is_active: Callable[[], Awaitable[bool]] | None = None
    result: GenerationResult
    scoped: ScopedInput
    route: ConsultationRoute = ConsultationRoute("answer")
    level: Literal["routine", "concern"] = "routine"
    candidate: Answer | None = None
    unanswered: bool = False
    effective: bool = False
    clarification: bool = False


class ConsultationWorkflow:
    """Run with trusted providers and pass only outcome markers to graph tracing."""

    def __init__(
        self,
        safety: SafetyGate,
        retrieve: Retrieve,
        draft: Draft,
        review: Review,
        in_scope: InScope,
        *,
        allowed_actions: tuple[AnswerAction, ...] = (),
        verify_citations: VerifyCitations | None = None,
        verify_scene_citations: VerifySceneCitations | None = None,
        scene_actions: dict[Scene, tuple[AnswerAction, ...]] | None = None,
        support_principles: dict[Scene, str] | None = None,
        resolve_images: ResolveImages | None = None,
        checkpointer: BaseCheckpointSaver | None = None,
        trace_handler: BaseCallbackHandler | None = None,
        route_question: RouteQuestion | None = None,
        legal_aid_action_code: str | None = None,
    ) -> None:
        """Build the graph with explicitly trusted provider contracts."""
        self.safety = safety
        self._retrieve = retrieve
        self._draft = draft
        self._review = review
        self._in_scope = in_scope
        self._route_question = route_question
        self._allowed_actions = allowed_actions
        self._scene_actions = scene_actions or {}
        self._support_principles = support_principles or {}
        self._legal_aid_code = legal_aid_action_code
        self._verify_citations = verify_citations
        self._verify_scene_citations = verify_scene_citations
        self._resolve_images = resolve_images
        self._trace_handler = trace_handler
        graph = StateGraph(_State, context_schema=_Run)
        graph.add_node("worker_safety", self._worker_safety)
        graph.add_node("route", self._route)
        graph.add_node("retrieval", self._retrieval)
        graph.add_node("draft", self._compose)
        graph.add_node("review", self._check_output)
        graph.add_node("citation_check", self._citation_check)
        graph.add_edge(START, "worker_safety")
        for node, targets in (
            ("worker_safety", ["route"]), ("route", ["retrieval", "draft"]),
            ("retrieval", ["draft"]), ("draft", ["review"]), ("review", ["citation_check"]),
        ):
            graph.add_conditional_edges(node, self._next, {key: key for key in [*targets, END]})
        graph.add_edge("citation_check", END)
        self._graph = graph.compile(checkpointer=checkpointer)

    @staticmethod
    def _next(state: _State) -> str:
        return state["outcome"]

    @staticmethod
    async def _ensure_active(is_active: Callable[[], Awaitable[bool]] | None) -> None:
        if is_active is not None and not await is_active():
            raise RepositoryError("LEASE_LOST")

    def _actions(self, scene: Scene) -> tuple[AnswerAction, ...]:
        return self._scene_actions.get(scene, self._allowed_actions if scene == "general" else ())

    async def _worker_safety(self, state: _State, runtime: Runtime[_Run]) -> _State:
        run = runtime.context
        await self._ensure_active(run.is_active)
        with stage("worker_safety"):
            decision, images = await self.safety.inspect(run.turn, text_decision=run.text_decision)
        result = run.result
        result.risk = decision.risk
        run.level = decision.service_level
        if decision.kind == "unavailable":
            result.status = "failed"
        elif decision.kind == "human_requested":
            result.advisory = Advisory(code="human_handoff_suggested", reason="user_requested")
        elif decision.kind == "blocked":
            result.answer = self._message("抱歉，无法回应该请求。")
        elif decision.kind == "normal":
            if run.turn.text.strip():
                run.scoped = replace(run.scoped, images=images)
                return {"outcome": "route"}
            result.answer = self._message("你想了解图片中的哪部分内容？")
        return {"outcome": END}

    async def _route(self, state: _State, runtime: Runtime[_Run]) -> _State:
        run = runtime.context
        await self._ensure_active(run.is_active)
        scoped = run.scoped
        with stage("route"):
            route = (
                await self._route_question(scoped)
                if self._route_question is not None
                else ConsultationRoute("answer" if await self._in_scope(scoped) else "out_of_scope")
            )
        run.route = route
        if route.kind == "clarify":
            run.result.answer = self._message(_CLARIFICATION_QUESTIONS[route.missing or "topic"])
            run.clarification = True
        elif route.kind == "legal_handoff":
            run.result.answer = self._message("这涉及对具体个案的判断。建议咨询有资质的法律服务人员，结合你的情况确认下一步。")
            action = next((a for a in self._actions(scoped.scene) if a.action_code == self._legal_aid_code), None)
            if action is not None:
                run.result.answer.actions = [action.model_copy(update={"params": {**action.params, "source": "ai_consultation"}})]
        elif route.kind == "out_of_scope":
            run.result.answer = self._message("该问题超出本咨询的服务范围。")
            run.unanswered = True
        elif route.kind == "support":
            if scoped.scene == "general" or not scoped.support_principles.strip() or route.medical:
                return self._blocked(run)
            run.scoped = replace(scoped, support_only=True)
            return {"outcome": "draft"}
        else:
            run.scoped = replace(scoped, retrieval_query=route.retrieval_query)
            return {"outcome": "retrieval"}
        return {"outcome": END}

    async def _retrieval(self, state: _State, runtime: Runtime[_Run]) -> _State:
        run = runtime.context
        await self._ensure_active(run.is_active)
        try:
            with stage("retrieval"):
                evidence = await self._retrieve(run.scoped)
                record_retrieval(len(evidence))
        except Exception as exc:
            record_exception(exc)
            run.result.status = "failed"
            return {"outcome": END}
        if not evidence:
            record_reason("no_evidence")
            message = "暂未找到适用的依据。"
            if run.scoped.scene != "general":
                message = "暂未找到适合你这个问题的已审核资料。你愿意说说此刻最需要哪方面的支持吗？"
            run.result.answer = self._message(message)
            run.unanswered = True
            return {"outcome": END}
        run.scoped = replace(run.scoped, evidence=evidence)
        return {"outcome": "draft"}

    def _blocked(self, run: _Run) -> _State:
        run.result.answer = self._message("暂无法提供经核实的答复。")
        return {"outcome": END}

    async def _compose(self, state: _State, runtime: Runtime[_Run]) -> _State:
        run = runtime.context
        await self._ensure_active(run.is_active)
        scoped = run.scoped
        try:
            with stage("draft"):
                candidate = await self._draft(scoped, scoped.evidence)
                sources = {item.source.source_id: item.source for item in scoped.evidence}
                if (
                    not candidate.text.strip()
                    or (not candidate.source_ids and not scoped.support_only)
                    or (
                        scoped.support_only
                        and (
                            candidate.medical
                            or candidate.source_ids
                            or len(candidate.actions) > 1
                            or any(action.prefill_text is None for action in candidate.actions)
                        )
                    )
                    or any(key not in sources for key in candidate.source_ids)
                    or any(action not in self._actions(scoped.scene) for action in candidate.actions)
                ):
                    record_reason("invalid_model_output")
                    return self._blocked(run)
                text = candidate.text
                if (run.route.medical or candidate.medical) and text.count(MEDICAL_DISCLAIMER) != 1:
                    text = f"{text.replace(MEDICAL_DISCLAIMER, '').strip()}\n\n{MEDICAL_DISCLAIMER}"
                run.candidate = Answer(
                    answer_id=uuid4().hex, text=text,
                    sources=[sources[key] for key in dict.fromkeys(candidate.source_ids)],
                    actions=list(candidate.actions), followups=list(candidate.followups),
                    psychology=PsychologyMetadata(
                        intent="support" if scoped.support_only else "information", emotion=run.route.emotion,
                        service_level=run.level, recommended_codes=[item.action_code for item in candidate.actions],
                    ) if scoped.scene != "general" else None,
                )
        except Exception as exc:
            record_exception(exc)
            return self._blocked(run)
        return {"outcome": "review"}

    async def _check_output(self, state: _State, runtime: Runtime[_Run]) -> _State:
        run = runtime.context
        await self._ensure_active(run.is_active)
        assert run.candidate is not None
        try:
            with stage("review"):
                if not await self._review(run.scoped, run.candidate):
                    record_reason("review_rejected")
                    return self._blocked(run)
        except Exception as exc:
            record_exception(exc)
            return self._blocked(run)
        if run.scoped.support_only:
            run.result.answer = run.candidate
            run.effective = True
            return {"outcome": END}
        return {"outcome": "citation_check"}

    async def _citation_check(self, state: _State, runtime: Runtime[_Run]) -> _State:
        run = runtime.context
        await self._ensure_active(run.is_active)
        assert run.candidate is not None
        try:
            with stage("citation_check"):
                if self._verify_scene_citations is not None:
                    verified = await self._verify_scene_citations(run.candidate, run.scoped.evidence, run.scoped.scene)
                else:
                    verified = run.scoped.scene == "general" and self._verify_citations is not None and await self._verify_citations(run.candidate, run.scoped.evidence)
                if not verified:
                    record_reason("citation_revoked")
                    return self._blocked(run)
        except Exception as exc:
            record_exception(exc)
            return self._blocked(run)
        run.result.answer = run.candidate
        run.effective = True
        return {"outcome": END}

    @staticmethod
    def _message(text: str) -> Answer:
        return Answer(answer_id=uuid4().hex, text=text, sources=[], actions=[], followups=[])

    async def _run(
        self,
        turn: ConsultationTurn,
        text_decision: SafetyDecision | None = None,
        *,
        history: tuple[tuple[str, str], ...] = (),
        thread_id: str | None = None,
        is_active: Callable[[], Awaitable[bool]] | None = None,
    ) -> _Run:
        run = _Run(
            turn=turn, text_decision=text_decision, is_active=is_active,
            result=GenerationResult(status="completed", answer=None, risk=None, advisory=None, request_id=turn.request_id),
            scoped=ScopedInput(turn.text, (), history, scene=turn.scene, support_principles=self._support_principles.get(turn.scene, "")),
        )
        await self._graph.ainvoke(
            {"outcome": "started"},
            config={
                "configurable": {"thread_id": thread_id or uuid4().hex},
                "callbacks": [self._trace_handler] if self._trace_handler else [],
            },
            context=run,
        )
        return run

    async def run_consultation(self, turn: ConsultationTurn) -> GenerationResult:
        """Return reviewed wire data for the current turn."""
        run = await self._run(turn)
        assert run.result is not None
        return run.result

    async def check_admission(
        self, principal: PlatformPrincipal, session_id: str, request: GenerationCreate
    ) -> RiskNotice | None:
        """Classify an already platform-authorized submission before slot admission."""
        decision = await self.safety.classify_input(
            ConsultationTurn(uuid4().hex, request.text, tuple(request.attachments), scene=request.scene or "general")
        )
        if decision.kind == "unavailable":
            raise RepositoryError("SERVICE_UNAVAILABLE")
        return decision.risk

    async def run_lease(
        self, lease: GenerationLease, *, is_active: Callable[[], Awaitable[bool]] | None = None
    ) -> ReviewedGeneration:
        """Adapt reviewed output to the durable worker finalizer."""
        images = ()
        await self._ensure_active(is_active)
        text_decision = lease.reusable_safety(self.safety.revision() if self.safety.revision else None)
        if text_decision is not None:
            record_safety_reused()
        if lease.attachments and lease.text.strip():
            with stage("worker_safety"):
                text_decision = await self.safety.classify_input(
                    ConsultationTurn(lease.generation_id, lease.text, history=lease.safety_history, scene=lease.scene)
                )
        if lease.attachments and (text_decision is None or text_decision.kind != "high_risk"):
            if self._resolve_images is None:
                raise RepositoryError("ATTACHMENT_UNAVAILABLE")
            await self._ensure_active(is_active)
            images = await self._resolve_images(lease)
            if len(images) != len(lease.attachments) or any(
                image.media_type != attachment["media_type"]
                for image, attachment in zip(images, lease.attachments, strict=True)
            ):
                raise RepositoryError("ATTACHMENT_UNAVAILABLE")
        run = await self._run(
            ConsultationTurn(lease.generation_id, lease.text, images=images, history=lease.safety_history, scene=lease.scene),
            text_decision,
            history=lease.history,
            thread_id=lease.session_id,
            is_active=is_active,
        )
        result = run.result
        assert result is not None
        if result.status != "completed":
            raise RepositoryError("GENERATION_FAILED")
        return ReviewedGeneration(
            result.answer,
            result.advisory,
            run.unanswered,
            run.effective,
            result.risk,
            clarification=run.clarification,
        )
