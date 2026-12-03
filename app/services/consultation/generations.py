"""Injectable admission and one durable worker iteration."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from tenacity import RetryCallState, retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.core.logging import logger
from app.schemas.consultation import (
    Advisory,
    Answer,
    FailurePayload,
    GenerationAccepted,
    GenerationCreate,
    ImageAttachment,
    RiskNotice,
)
from app.services.consultation.diagnostics import (
    Diagnostics,
    diagnostic_scope,
    record_exception,
    record_reason,
    record_replay,
    stage,
)
from app.services.consultation.identity import PlatformAuthenticator, PlatformPrincipal
from app.services.consultation.repository import (
    AdmissionContext,
    AdmissionContextChanged,
    ConsultationRepository,
    GenerationLease,
    RepositoryError,
    SubmissionPriority,
)
from app.services.consultation.safety import AdmissionSafety, SafetyDecision


@dataclass(frozen=True, slots=True)
class ReviewedGeneration:
    """Reviewed output and its display metadata."""

    answer: Answer | None
    advisory: Advisory | None = None
    unanswered: bool = False
    effective: bool = True
    risk: RiskNotice | None = None
    clarification: bool = False


type AdmissionCheck = Callable[[PlatformPrincipal, str, GenerationCreate], Awaitable[RiskNotice | None]]
type AssessAdmission = Callable[
    [PlatformPrincipal, GenerationCreate, AdmissionContext], Awaitable[tuple[SafetyDecision, str | None]]
]
type RefreshAttachments = Callable[[PlatformPrincipal, list[ImageAttachment]], Awaitable[None]]
type ReviewedRunner = Callable[[GenerationLease], Awaitable[ReviewedGeneration]]


def _context_unstable(_: RetryCallState) -> GenerationAccepted:
    raise RepositoryError("SERVICE_UNAVAILABLE")


@dataclass(frozen=True, slots=True)
class ConsultationRuntime:
    """Explicitly configured trusted authentication, admission and durable storage."""

    repository: ConsultationRepository
    authenticate: PlatformAuthenticator
    check_admission: AdmissionCheck
    accepts_images: bool = False
    refresh_attachments: RefreshAttachments | None = None
    assess_admission: AssessAdmission | None = None
    slow_stage_seconds: float = 5.0

    @retry(
        retry=retry_if_exception_type(AdmissionContextChanged),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.01, max=0.1),
        retry_error_callback=_context_unstable,
    )
    async def submit(
        self, principal: PlatformPrincipal, session_id: str, request: GenerationCreate, request_id: str
    ) -> GenerationAccepted:
        """Verify session and attachments, then classify risk before admission."""
        prepared = await self.repository.prepare_submission(principal, session_id, request, request_id)
        if isinstance(prepared, GenerationAccepted):
            record_replay()
            return prepared
        snapshot = None
        with stage("admission_safety"):
            if self.assess_admission is None:
                bound = request.model_copy(update={"scene": prepared.scene})
                risk = await self.check_admission(principal, session_id, bound)
            else:
                decision, revision = await self.assess_admission(principal, request, prepared)
                if decision.kind == "unavailable":
                    raise RepositoryError("SERVICE_UNAVAILABLE")
                risk = decision.risk
                if (
                    revision
                    and request.input_type == "text"
                    and not request.attachments
                    and decision.kind in ("normal", "blocked", "human_requested")
                ):
                    snapshot = AdmissionSafety(
                        revision=revision,
                        context_hash=AdmissionSafety.context_id(request.text, prepared.history, prepared.scene),
                        kind=decision.kind,
                        service_level=decision.service_level,
                    )
        if risk is None and request.attachments and not self.accepts_images:
            raise RepositoryError("IMAGE_UNSUPPORTED")
        with stage("publish"):
            return await self.repository.create_or_get(
                principal,
                session_id,
                request,
                priority=SubmissionPriority.HIGH_RISK if risk else SubmissionPriority.NORMAL,
                risk=risk,
                request_id=request_id,
                expected_context=prepared,
                admission_safety=snapshot,
            )

    async def regenerate(
        self,
        principal: PlatformPrincipal,
        session_id: str,
        answer_id: str,
        idempotency_key: str,
        attachments: list[ImageAttachment],
        request_id: str,
    ) -> GenerationAccepted:
        """Verify ownership before authorizing refreshed attachment reads."""
        replay = await self.repository.regenerate(
            principal,
            session_id,
            answer_id,
            idempotency_key,
            attachments,
            request_id=request_id,
            probe=True,
        )
        if replay is not None:
            return replay
        if attachments:
            if not self.accepts_images:
                raise RepositoryError("IMAGE_UNSUPPORTED")
            if self.refresh_attachments is None:
                raise RepositoryError("ATTACHMENT_UNAVAILABLE")
            await self.refresh_attachments(principal, attachments)
        with stage("publish"):
            accepted = await self.repository.regenerate(
                principal,
                session_id,
                answer_id,
                idempotency_key,
                attachments,
                request_id=request_id,
            )
        assert isinstance(accepted, GenerationAccepted)
        return accepted


async def run_one(
    repository: ConsultationRepository,
    generate: ReviewedRunner,
    *,
    lease_seconds: int = 60,
    accepts_images: bool = False,
    slow_stage_seconds: float = 5.0,
) -> bool:
    """Claim one task and atomically publish reviewed output with its terminal state."""
    if lease_seconds < 2:
        raise ValueError("worker lease must be at least two seconds")
    lease = await repository.claim(lease_seconds=lease_seconds)
    if lease is None:
        return False
    diagnostics = Diagnostics(lease.request_id, slow_stage_seconds, lease.generation_id, lease.version)
    with diagnostic_scope(diagnostics):
        wait = {"task_age_ms" if lease.reclaimed else "queue_ms": lease.task_age_ms}
        logger.info("consultation_generation_claimed", **diagnostics.ids(), reclaimed=lease.reclaimed, **wait)
        try:
            outcome = await _execute(repository, generate, lease, lease_seconds, accepts_images, diagnostics)
        except Exception as exc:
            record_exception(exc)
            # The transaction outcome is unknown. Leave the durable lease for recovery.
            outcome = "publish_error"
        logger.info(
            "consultation_generation_finished",
            outcome=outcome,
            safety_reused=diagnostics.safety_reused,
            **diagnostics.summary(),
        )
    return True


async def _execute(
    repository: ConsultationRepository,
    generate: ReviewedRunner,
    lease: GenerationLease,
    lease_seconds: int,
    accepts_images: bool,
    diagnostics: Diagnostics,
) -> str:
    reviewed = None
    failure = None
    try:
        if lease.attachments and not accepts_images:
            raise RepositoryError("IMAGE_UNSUPPORTED")
        reviewed = await asyncio.wait_for(generate(lease), timeout=lease_seconds - 1)
    except RepositoryError as exc:
        if exc.code == "LEASE_LOST":
            diagnostics.reason = "lease_lost"
            diagnostics.reason_stage = diagnostics.last_stage
            return "lease_lost"
        code = (
            exc.code
            if exc.code in {"ATTACHMENT_UNAVAILABLE", "IMAGE_UNSUPPORTED", "INVALID_ATTACHMENT"}
            else "GENERATION_FAILED"
        )
        record_reason(code.lower())
        failure = FailurePayload(code=code, retryable=code != "IMAGE_UNSUPPORTED")
    except Exception as exc:
        record_exception(exc)
        failure = FailurePayload(code="GENERATION_FAILED", retryable=True)
    else:
        if (
            lease.regeneration_target is not None
            and reviewed.risk is None
            and (reviewed.answer is None or not reviewed.effective or reviewed.unanswered or reviewed.clarification)
        ):
            record_reason("generation_failed")
            failure = FailurePayload(code="GENERATION_FAILED", retryable=True)
    with stage("publish"):
        if failure is not None:
            committed = await repository.finish(lease, failure=failure)
        else:
            assert reviewed is not None
            committed = await repository.finish(
                lease,
                answer=reviewed.answer,
                advisory=reviewed.advisory,
                unanswered=reviewed.unanswered,
                effective=reviewed.effective,
                risk=reviewed.risk,
                clarification=reviewed.clarification,
            )
            if committed and reviewed.answer is not None:
                diagnostics.output_characters = len(reviewed.answer.text)
        if not committed:
            diagnostics.reason = "lease_lost"
            diagnostics.reason_stage = "publish"
            return "lease_lost"
    return "failed" if failure else "completed"
