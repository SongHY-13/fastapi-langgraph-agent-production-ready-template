"""Lifespan helpers for an explicitly injected consultation runtime.

This module deliberately does not construct platform credentials, provider
clients, or a database repository. Deployments must supply reviewed adapters;
without them the consultation API remains unavailable.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

from fastapi import FastAPI
from langchain_core.callbacks import BaseCallbackHandler

from app.core.langgraph.consultation_graph import ConsultationWorkflow, Evidence, InScope, RouteQuestion, ScopedInput
from app.core.observability import langfuse_callback_handler
from app.schemas.consultation import Answer, GenerationCreate, ImageAttachment, RiskNotice, Scene
from app.services.consultation.attachments import ImageResolver
from app.services.consultation.diagnostics import record_exception
from app.services.consultation.generations import ConsultationRuntime, ReviewedGeneration, run_one
from app.services.consultation.identity import PlatformAuthenticator, PlatformPrincipal
from app.services.consultation.openai_compatible import OpenAICompatibleModel
from app.services.consultation.repository import AdmissionContext, ConsultationRepository, GenerationLease, RepositoryError
from app.services.consultation.retrieval import RAGFlow, RetrievalScope
from app.services.consultation.safety import ConsultationTurn, SafetyDecision, SafetyGate


@dataclass(frozen=True, slots=True)
class ConsultationComponents:
    """Fully configured dependencies supplied by an approved deployment."""

    runtime: ConsultationRuntime
    workflow: ConsultationWorkflow
    worker_enabled: bool = True
    lease_seconds: int = 60
    poll_seconds: float = 0.5
    worker_concurrency: int = 1

    def __post_init__(self) -> None:
        """Reject unsafe worker timing before starting application traffic."""
        if self.lease_seconds < 2:
            raise ValueError("consultation worker lease must be at least two seconds")
        if self.worker_concurrency < 1:
            raise ValueError("consultation worker concurrency must be positive")
        if not 0 < self.poll_seconds <= 30:
            raise ValueError("consultation worker poll interval must be between zero and thirty seconds")


def compose_consultation(
    *,
    repository: ConsultationRepository,
    authenticate: PlatformAuthenticator,
    safety: SafetyGate,
    ragflow: RAGFlow,
    retrieval_scope: RetrievalScope,
    model: OpenAICompatibleModel,
    in_scope: InScope,
    route_question: RouteQuestion | None = None,
    legal_aid_action_code: str | None = None,
    image_resolver: ImageResolver | None = None,
    trace_handler: BaseCallbackHandler | None = None,
    lease_seconds: int = 60,
    poll_seconds: float = 0.5,
    worker_concurrency: int = 1,
    slow_stage_seconds: float = 5.0,
    support_principles: dict[Scene, str] | None = None,
) -> ConsultationComponents:
    """Compose only caller supplied, reviewed consultation dependencies.

    No secrets, transports, or network clients are loaded or created here. The
    retrieval scope is deployment supplied and is captured for both retrieval
    and fresh citation validation.
    """
    accepts_images = image_resolver is not None and image_resolver.decode is not None and model.vision_approved

    async def retrieve(scoped: ScopedInput) -> tuple[Evidence, ...]:
        return await ragflow(scoped, replace(retrieval_scope, scene=scoped.scene))

    async def verify_citations(answer: Answer, evidence: tuple[Evidence, ...]) -> bool:
        return await ragflow.verify_citations(answer, evidence, retrieval_scope)

    async def verify_scene_citations(answer: Answer, evidence: tuple[Evidence, ...], scene: Scene) -> bool:
        return await ragflow.verify_citations(answer, evidence, replace(retrieval_scope, scene=scene))

    async def refresh_attachments(principal: PlatformPrincipal, attachments: list[ImageAttachment]) -> None:
        if image_resolver is None:
            raise RepositoryError("ATTACHMENT_UNAVAILABLE")
        await image_resolver.load_images(attachments, principal)

    async def assess_admission(
        principal: PlatformPrincipal, request: GenerationCreate, context: AdmissionContext
    ) -> tuple[SafetyDecision, str | None]:
        revision = safety.revision() if safety.revision is not None else None
        text_only = ConsultationTurn("admission", request.text, history=context.history, scene=context.scene)
        if not request.attachments:
            decision = await safety.classify_input(text_only)
            return decision, revision
        decision = await safety.classify_input(text_only) if request.text.strip() else None
        if decision is not None and decision.risk is not None:
            return decision, None
        if image_resolver is None or not accepts_images:
            raise RepositoryError("IMAGE_UNSUPPORTED")
        images = await image_resolver.load_images(request.attachments, principal)
        decision, _ = await safety.inspect(replace(text_only, images=tuple(images)), text_decision=decision)
        return decision, None

    async def check_admission(
        principal: PlatformPrincipal, session_id: str, request: GenerationCreate
    ) -> RiskNotice | None:
        history = (
            await repository.safety_context(principal, session_id)
            if safety.contextual_classifier or safety.classify_for_scene else ()
        )
        decision, _ = await assess_admission(principal, request, AdmissionContext(request.scene or "general", history))
        if decision.kind == "unavailable":
            raise RepositoryError("SERVICE_UNAVAILABLE")
        return decision.risk

    workflow = ConsultationWorkflow(
        safety,
        retrieve,
        model.draft,
        model.review,
        in_scope,
        allowed_actions=model.allowed_actions,
        scene_actions=model.scene_actions,
        support_principles=support_principles,
        route_question=route_question,
        legal_aid_action_code=legal_aid_action_code,
        verify_citations=verify_citations,
        verify_scene_citations=verify_scene_citations,
        resolve_images=image_resolver.resolve_lease if image_resolver is not None else None,
        trace_handler=trace_handler or langfuse_callback_handler,
    )
    runtime = ConsultationRuntime(
        repository=repository,
        authenticate=authenticate,
        check_admission=check_admission,
        assess_admission=assess_admission,
        slow_stage_seconds=slow_stage_seconds,
        accepts_images=accepts_images,
        refresh_attachments=refresh_attachments if accepts_images else None,
    )
    return ConsultationComponents(
        runtime, workflow, lease_seconds=lease_seconds, poll_seconds=poll_seconds, worker_concurrency=worker_concurrency
    )


async def _worker_loop(components: ConsultationComponents) -> None:
    """Poll durable work sequentially; each run is bounded by its lease."""
    repository = components.runtime.repository

    async def generate(lease: GenerationLease) -> ReviewedGeneration:
        return await components.workflow.run_lease(lease, is_active=lambda: repository.lease_active(lease))

    while True:
        try:
            worked = await run_one(
                components.runtime.repository,
                generate,
                lease_seconds=components.lease_seconds,
                accepts_images=components.runtime.accepts_images,
                slow_stage_seconds=components.runtime.slow_stage_seconds,
            )
            if not worked:
                await asyncio.sleep(components.poll_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            record_exception(exc)
            await asyncio.sleep(components.poll_seconds)


async def _worker_pool(components: ConsultationComponents) -> None:
    """Join all consumers at shutdown, including their current provider operations."""
    async with asyncio.TaskGroup() as group:
        for index in range(components.worker_concurrency):
            group.create_task(_worker_loop(components), name=f"consultation-worker-{index}")


async def start_consultation(
    app: FastAPI,
    components_factory: Callable[[], Awaitable[ConsultationComponents | None]],
) -> asyncio.Task[None] | None:
    """Install explicitly approved runtime components and start its worker.

    The factory returns ``None`` when consultation is not configured. This is
    the normal default-deny state. It must not manufacture a fallback identity
    adapter or provider when deployment configuration is incomplete.
    """
    components = await components_factory()
    state = app.state
    if getattr(state, "consultation_components", None) is not None:
        raise RuntimeError("consultation runtime is already activated")
    if components is None:
        state.consultation_runtime = None
        state.consultation_components = None
        state.consultation_worker = None
        return None

    state.consultation_runtime = components.runtime
    state.consultation_components = components
    if not components.worker_enabled:
        state.consultation_worker = None
        return None

    task = asyncio.create_task(_worker_pool(components), name="consultation-workers")
    state.consultation_worker = task
    return task


async def stop_consultation(app: FastAPI) -> None:
    """Stop the worker cleanly during application shutdown."""
    state = app.state
    task: asyncio.Task[None] | None = getattr(state, "consultation_worker", None)
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    state.consultation_worker = None
    state.consultation_runtime = None
    state.consultation_components = None
