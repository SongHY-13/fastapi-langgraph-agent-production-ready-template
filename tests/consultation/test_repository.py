"""Exercise consultation registration and trusted lookup."""

import asyncio
import json
import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, MockTransport, Request, Response
from psycopg import AsyncConnection
from pydantic import AnyUrl

from alembic import command
from alembic.config import Config
from app.api.v1.consultations import router
from app.services.consultation.generations import ConsultationRuntime, ReviewedGeneration, run_one
from app.schemas.consultation import (
    Answer,
    AnswerSource,
    GenerationCreate,
    ImageAttachment,
    PsychologyMetadata,
    RiskNotice,
)
from app.services.consultation.identity import PlatformPrincipal, PlatformAuthenticationRequired, authenticate_platform
from app.services.consultation.openai_compatible import OpenAICompatibleModel
from app.services.consultation.prompts import DRAFT_PROMPT, REVIEW_PROMPT, ROUTING_PROMPT, SAFETY_ASSESSMENT_PROMPT
from app.services.consultation.repository import (
    AdmissionContext,
    ConsultationRepository,
    GenerationLease,
    SubmissionPriority,
    RepositoryError,
    fingerprint,
)
from app.services.consultation.retrieval import ApprovedDocument, RAGFlow, RetrievalScope
from app.services.consultation.runtime import compose_consultation, start_consultation, stop_consultation
from app.services.consultation.safety import SafetyDecision, SafetyGate, ValidatedImage


def test_fingerprint_uses_stable_image_id() -> None:
    """Refreshed image credentials do not change request identity."""
    request = GenerationCreate(
        client_message_id="one",
        input_type="text",
        attachments=[ImageAttachment(file_id="a", media_type="image/png", content_base64="eA==")],
    )
    refreshed = request.model_copy(
        update={
            "attachments": [
                ImageAttachment(
                    file_id="a", media_type="image/png", read_url=AnyUrl("https://files.example.test/refreshed")
                )
            ]
        }
    )
    changed = request.model_copy(
        update={"attachments": [ImageAttachment(file_id="b", media_type="image/png", content_base64="eA==")]}
    )
    assert fingerprint(request) == fingerprint(refreshed)
    assert fingerprint(request) != fingerprint(changed)


def test_default_platform_authentication_fails_closed() -> None:
    """Reject an unverified authorization header."""
    with pytest.raises(PlatformAuthenticationRequired):
        authenticate_platform("Bearer unverified").send(None)


@dataclass(frozen=True)
class _IsolatedDatabase:
    dsn: str = field(repr=False)


@pytest.fixture
def isolated_dsn() -> Iterator[_IsolatedDatabase]:
    """Migrate the explicitly provided disposable database."""
    dsn = os.getenv("CONSULTATION_TEST_DSN")
    if not dsn:
        pytest.skip("CONSULTATION_TEST_DSN must point to a disposable PostgreSQL database")
    config = Config(
        "alembic.ini", attributes={"database_url": dsn.replace("postgresql://", "postgresql+psycopg://", 1)}
    )
    command.upgrade(config, "head")
    try:
        yield _IsolatedDatabase(dsn)
    finally:
        command.downgrade(config, "base")


def test_upgrade_preserves_old_scope_and_requires_worker_classification(isolated_dsn: _IsolatedDatabase) -> None:
    """Migrate a queued v0.4 turn and recover it using its original fingerprint."""
    config = Config(
        "alembic.ini",
        attributes={"database_url": isolated_dsn.dsn.replace("postgresql://", "postgresql+psycopg://", 1)},
    )
    request = GenerationCreate(client_message_id="message", text="test", input_type="text")

    async def seed_v04() -> None:
        async with await AsyncConnection.connect(isolated_dsn.dsn) as conn:
            await conn.execute(
                """INSERT INTO consultation_sessions(id, caller_id, tenant_id, subject_id, platform_session_id)
                   VALUES ('s', 'platform', 'tenant', 'subject', 'session')"""
            )
            await conn.execute(
                """INSERT INTO consultation_turns(id, session_id, client_message_id, fingerprint, input_type, text, attachments)
                   VALUES ('t', 's', 'message', %s, 'text', 'test', '[]')""",
                (fingerprint(request),),
            )
            await conn.execute(
                """INSERT INTO consultation_generations(id, session_id, turn_id, submission_key, priority, status, request_id)
                   VALUES ('g', 's', 't', 'initial', 'normal', 'queued', 'original')"""
            )

    async def recover() -> None:
        repo = ConsultationRepository(isolated_dsn.dsn)
        checker = AsyncMock()
        runtime = ConsultationRuntime(repo, authenticate_platform, checker)
        principal = PlatformPrincipal("platform", "tenant", "subject")
        assert (await runtime.submit(principal, "session", request, "replay")).generation_id == "g"
        checker.assert_not_awaited()
        lease = await repo.claim()
        assert lease and lease.scene == "general" and lease.reusable_safety("v5") is None
        with pytest.raises(RepositoryError, match="SCENE_CONFLICT"):
            await runtime.submit(principal, "session", request.model_copy(update={"scene": "home_psych"}), "conflict")

    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    command.downgrade(config, "consultation_current_v04")
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(seed_v04())
    command.upgrade(config, "head")
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(recover())


def test_grounded_initial_turn_uses_four_chat_calls_and_replay_uses_none(isolated_dsn: _IsolatedDatabase) -> None:
    """Exercise platform admission, durable claim, graph, and publication with a recording HTTP transport."""
    responses = {
        SAFETY_ASSESSMENT_PROMPT: {"kind": "normal", "risk_level": "none", "signals": []},
        ROUTING_PROMPT: {"kind": "answer", "missing": None, "retrieval_query": None, "medical": False},
        DRAFT_PROMPT: {"text": "Synthetic answer", "source_ids": ["source"], "medical": False},
        REVIEW_PROMPT: {"approved": True},
    }
    calls: list[str] = []

    drafts = asyncio.Barrier(3)
    release = asyncio.Event()
    concurrent = False

    async def respond(request: Request) -> Response:
        if request.url.path == "/api/v1/retrieval":
            chunk = {"dataset_id": "dataset", "document_id": "doc", "content": "Synthetic evidence"}
            return Response(200, json={"code": 0, "data": {"chunks": [chunk]}})
        prompt = json.loads(request.content)["messages"][0]["content"]
        calls.append(prompt)
        if concurrent and prompt == DRAFT_PROMPT:
            await drafts.wait()
            await release.wait()
        return Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(responses[prompt])}}]}
        )

    async def exercise() -> None:
        nonlocal concurrent
        repo = ConsultationRepository(isolated_dsn.dsn)
        transport = MockTransport(respond)
        model = OpenAICompatibleModel(transport, "https://model.invalid/v1", "synthetic")
        notice = RiskNotice(status="human_handoff_required", message="Review", resources=[])

        async def classify(text: str, images: tuple[ValidatedImage, ...]) -> SafetyDecision:
            if text == "Synthetic urgent disclosure":
                return SafetyDecision("high_risk", notice)
            return await model.classify(text, images)

        source = AnswerSource(
            source_id="source",
            title="Source",
            source_url=AnyUrl("https://example.test/source"),
            effective_status="effective",
        )
        doc = ApprovedDocument(source, "dataset", "doc", "v1", "published", None, None, None)
        components = compose_consultation(
            repository=repo,
            authenticate=authenticate_platform,
            safety=SafetyGate(classify, revision=lambda: "v1"),
            ragflow=RAGFlow(transport, AsyncMock(return_value=(doc,)), "https://catalog.invalid", "fixture", "v1"),
            retrieval_scope=RetrievalScope(("dataset",)),
            model=model,
            in_scope=model.is_in_scope,
            route_question=model.route_question,
            worker_concurrency=2,
        )
        principal = PlatformPrincipal("platform", "tenant", "subject")
        request = GenerationCreate(client_message_id="msg", text="Synthetic question", input_type="text")
        accepted = await components.runtime.submit(principal, "session", request, "first")
        assert await run_one(repo, components.workflow.run_lease)
        result = await repo.get(principal, accepted.generation_id)
        assert result.answer and result.answer.sources == [source]
        assert calls == [SAFETY_ASSESSMENT_PROMPT, ROUTING_PROMPT, DRAFT_PROMPT, REVIEW_PROMPT]
        replay = await components.runtime.submit(principal, "session", request, "again")
        assert replay.generation_id == accepted.generation_id and replay.status == "completed"
        assert await repo.claim() is None and len(calls) == 4

        concurrent = True
        ordinary = await components.runtime.submit(principal, "left", request, "left")
        interrupted = await components.runtime.submit(principal, "right", request, "right")
        app = FastAPI()
        await start_consultation(app, AsyncMock(return_value=components))
        try:
            async with asyncio.timeout(15):
                await drafts.wait()
                urgent = await components.runtime.submit(
                    principal,
                    "right",
                    request.model_copy(update={"client_message_id": "urgent", "text": "Synthetic urgent disclosure"}),
                    "urgent_request",
                )
                release.set()
                while (await repo.get(principal, ordinary.generation_id)).status != "completed":
                    await asyncio.sleep(0.02)
                cancelled = await repo.get(principal, interrupted.generation_id)
                assert cancelled.status == "cancelled" and cancelled.answer is None
                events, _ = await repo.read_events(principal, interrupted.generation_id, 0)
                assert [event.type for event in events] == ["generation.cancelled"]
                assert (await repo.get(principal, urgent.generation_id)).risk == notice
                assert calls.count(REVIEW_PROMPT) == 2
        finally:
            release.set()
            await stop_consultation(app)

    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(exercise())


def test_scoped_concurrent_registration_survives_restart(isolated_dsn: _IsolatedDatabase) -> None:
    """Exercise race-safe admission and durable scoped results."""

    async def exercise() -> None:
        repository = ConsultationRepository(isolated_dsn.dsn)
        principal = PlatformPrincipal("platform", "tenant", "alice")
        request = GenerationCreate(client_message_id="one", input_type="text", text="Question")
        first, second = await asyncio.gather(
            *(repository.create_or_get(principal, "session", request) for _ in range(2))
        )
        assert first.generation_id == second.generation_id
        assert first.user_message_id == second.user_message_id
        restarted = ConsultationRepository(isolated_dsn.dsn)
        assert (await restarted.get(principal, first.generation_id)).status == "queued"
        for foreign in (
            PlatformPrincipal("platform", "tenant", "bob"),
            PlatformPrincipal("platform", "other", "alice"),
            PlatformPrincipal("other", "tenant", "alice"),
        ):
            with pytest.raises(RepositoryError, match="GENERATION_NOT_FOUND"):
                await restarted.get(foreign, first.generation_id)
        with pytest.raises(RepositoryError, match="IDEMPOTENCY_CONFLICT"):
            await restarted.create_or_get(principal, "session", request.model_copy(update={"text": "Changed"}))
        followup = request.model_copy(update={"client_message_id": "two"})
        with pytest.raises(RepositoryError, match="GENERATION_IN_PROGRESS"):
            await restarted.create_or_get(principal, "session", followup)
        notice = RiskNotice(status="human_handoff_required", message="Review", resources=[])
        risk = await restarted.create_or_get(
            principal,
            "session",
            followup,
            priority=SubmissionPriority.HIGH_RISK,
            risk=notice,
        )
        assert risk.generation_id != first.generation_id
        async with await AsyncConnection.connect(isolated_dsn.dsn) as conn:
            cursor = await conn.execute("SELECT count(*) FROM consultation_turns")
            assert await cursor.fetchone() == (2,)
            cursor = await conn.execute("SELECT count(*) FROM consultation_generations")
            assert await cursor.fetchone() == (2,)
            cursor = await conn.execute(
                "SELECT type FROM consultation_events WHERE generation_id = %s ORDER BY seq",
                (risk.generation_id,),
            )
            assert await cursor.fetchall() == [("risk.notice",), ("generation.completed",)]
        assert (await restarted.get(principal, first.generation_id)).status == "cancelled"
        assert (await restarted.get(principal, risk.generation_id)).risk == notice

    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(exercise())


def test_safety_history_includes_risk_turns_and_stays_in_user_scope(isolated_dsn: _IsolatedDatabase) -> None:
    """Current safety assessment can see prior risk statements across a restart."""

    async def exercise() -> None:
        repository = ConsultationRepository(isolated_dsn.dsn)
        alice = PlatformPrincipal("platform", "tenant", "alice")
        bob = PlatformPrincipal("platform", "tenant", "bob")
        notice = RiskNotice(status="human_handoff_required", message="Synthetic notice", resources=[])
        await repository.create_or_get(
            alice,
            "session",
            GenerationCreate(client_message_id="risk", input_type="text", text="prior risk statement"),
            priority=SubmissionPriority.HIGH_RISK,
            risk=notice,
        )
        restarted = ConsultationRepository(isolated_dsn.dsn)
        assert await restarted.safety_context(alice, "session") == ("prior risk statement",)
        assert await restarted.safety_context(bob, "session") == ()
        await restarted.create_or_get(
            alice, "session", GenerationCreate(client_message_id="next", input_type="text", text="brief followup")
        )
        lease = await restarted.claim(lease_seconds=30)
        assert lease is not None and lease.safety_history == ("prior risk statement",)
        assert lease.history == ()

    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(exercise())


def test_scene_bound_admission_replay_and_safety_provenance(isolated_dsn: _IsolatedDatabase) -> None:
    """Race initial submissions, then recover answer metadata, scene and scoped safety across restarts."""

    async def exercise() -> None:
        principal = PlatformPrincipal("platform", "tenant", "alice")
        repository = ConsultationRepository(isolated_dsn.dsn)
        barrier = asyncio.Barrier(2)
        calls = 0

        async def classify(
            _principal: PlatformPrincipal, request: GenerationCreate, context: AdmissionContext
        ) -> tuple[SafetyDecision, str]:
            nonlocal calls
            calls += 1
            assert context.scene == "home_psych"
            if request.client_message_id == "one":
                await asyncio.wait_for(barrier.wait(), timeout=5)
                return SafetyDecision("normal", service_level="concern"), "revision-1"
            assert context.history == ("first",)
            return SafetyDecision("human_requested"), "revision-1"

        runtime = ConsultationRuntime(repository, authenticate_platform, AsyncMock(), assess_admission=classify)
        request = GenerationCreate(client_message_id="one", input_type="text", text="first", scene="home_psych")
        first, second = await asyncio.gather(
            *(runtime.submit(principal, "session", request, key) for key in ("a", "b"))
        )
        assert first.generation_id == second.generation_id
        assert calls == 2
        restarted = replace(runtime, repository=ConsultationRepository(isolated_dsn.dsn))
        replay = await restarted.submit(principal, "session", request.model_copy(update={"scene": None}), "replay")
        assert replay.generation_id == first.generation_id and replay.request_id == "replay"
        with pytest.raises(RepositoryError, match="IDEMPOTENCY_CONFLICT"):
            await restarted.submit(principal, "session", request.model_copy(update={"text": "different"}), "bad")
        with pytest.raises(RepositoryError, match="SCENE_CONFLICT"):
            await restarted.submit(principal, "session", request.model_copy(update={"scene": "youth_psych"}), "bad")
        assert calls == 2
        lease = await restarted.repository.claim()
        assert lease is not None and lease.scene == "home_psych"
        assert lease.reusable_safety("revision-1") == SafetyDecision("normal", service_level="concern")
        assert lease.reusable_safety("revision-2") is None
        assert replace(lease, safety_history=("changed",)).reusable_safety("revision-1") is None
        assert replace(lease, attachments=[{"file_id": "test"}]).reusable_safety("revision-1") is None
        assert replace(lease, admission_safety=None).reusable_safety("revision-1") is None
        psychology = PsychologyMetadata(intent="support", service_level="concern", recommended_codes=[])
        answer = Answer(answer_id="a", text="fixture", actions=[], followups=[], sources=[], psychology=psychology)
        assert await restarted.repository.finish(lease, answer=answer)
        assert (await repository.get(principal, first.generation_id)).answer == answer
        events, _ = await repository.read_events(principal, first.generation_id, 0)
        assert any(event.type == "answer.metadata" and event.payload.psychology == psychology for event in events)
        await restarted.submit(
            principal,
            "session",
            GenerationCreate(client_message_id="two", input_type="text", text="follow-up"),
            "next",
        )
        followup = await repository.claim()
        assert followup and followup.scene == "home_psych"
        assert followup.history == (("first", "fixture"),)
        assert followup.reusable_safety("revision-1") == SafetyDecision("human_requested")

    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(exercise())


def test_admission_rechecks_history_and_inherited_scene_before_slot_check(isolated_dsn: _IsolatedDatabase) -> None:
    """A slow first classification can race scene binding and a preceding risk disclosure."""

    async def exercise() -> None:
        repository = ConsultationRepository(isolated_dsn.dsn)
        principal = PlatformPrincipal("platform", "tenant", "alice")
        started = asyncio.Event()
        release = asyncio.Event()
        contexts: list[AdmissionContext] = []
        notice = RiskNotice(status="human_handoff_required", message="Synthetic", resources=[])

        async def classify(
            _principal: PlatformPrincipal, _request: GenerationCreate, context: AdmissionContext
        ) -> tuple[SafetyDecision, str]:
            contexts.append(context)
            if not context.history:
                started.set()
                await asyncio.wait_for(release.wait(), timeout=5)
                return SafetyDecision("normal"), "revision"
            return SafetyDecision("high_risk", notice), "revision"

        runtime = ConsultationRuntime(repository, authenticate_platform, AsyncMock(), assess_admission=classify)
        pending = asyncio.create_task(
            runtime.submit(
                principal,
                "session",
                GenerationCreate(client_message_id="slow", input_type="text", text="follow-up"),
                "r2",
            )
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        first = await repository.create_or_get(
            principal,
            "session",
            GenerationCreate(client_message_id="first", input_type="text", text="first", scene="youth_psych"),
        )
        release.set()
        risk = await pending
        assert contexts == [AdmissionContext("general", ()), AdmissionContext("youth_psych", ("first",))]
        assert (await repository.get(principal, first.generation_id)).status == "cancelled"
        result = await repository.get(principal, risk.generation_id)
        assert result.status == "completed" and result.risk == notice and result.answer is None
        assert await repository.claim() is None

    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(exercise())


def test_durable_delivery_and_cancel_race(isolated_dsn: _IsolatedDatabase) -> None:
    """Verify lease recovery, scoped SSE replay and one terminal event using PostgreSQL."""

    async def exercise() -> None:
        repository = ConsultationRepository(isolated_dsn.dsn)
        principal = PlatformPrincipal("platform", "tenant", "alice")
        foreign = PlatformPrincipal("platform", "tenant", "bob")

        async def authenticate(authorization: str | None) -> PlatformPrincipal:
            if authorization == "test-alice":
                return principal
            if authorization == "test-bob":
                return foreign
            raise PlatformAuthenticationRequired

        async def check_admission(_principal: PlatformPrincipal, _session: str, _body: GenerationCreate) -> None:
            return None

        app = FastAPI()
        app.include_router(router)
        app.state.consultation_runtime = ConsultationRuntime(repository, authenticate, check_admission)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            headers = {"Authorization": "test-alice"}
            post = await client.post(
                "/sessions/session/generations",
                headers=headers,
                json={
                    "client_message_id": "one",
                    "text": "question",
                    "input_type": "text",
                },
            )
            assert post.status_code == 202
            generation_id = post.json()["generation_id"]
            path = f"/generations/{generation_id}"
            first = await repository.claim()
            assert first is not None
            async with await AsyncConnection.connect(isolated_dsn.dsn) as conn:
                await conn.execute(
                    "UPDATE consultation_generations SET lease_until = now() WHERE id = %s", (generation_id,)
                )
            restarted = ConsultationRepository(isolated_dsn.dsn)
            second = await restarted.claim()
            assert second is not None and second.version > first.version
            answer = Answer(answer_id="answer", text="Reviewed", sources=[], actions=[], followups=[])
            assert not await repository.finish(first, answer=answer)
            assert await restarted.finish(second, answer=answer)
            assert (await client.get(path + "/events", headers={"Authorization": "test-bob"})).status_code == 404
            replay = await client.get(path + "/events", headers=headers)
            assert replay.status_code == 200
            assert replay.headers["x-subscription-id"]
            assert [line for line in replay.text.splitlines() if line.startswith("event:")] == [
                "event: answer.delta",
                "event: answer.metadata",
                "event: generation.completed",
            ]
            resume = await client.get(path + "/events?after_seq=2", headers=headers)
            assert "event: generation.completed" in resume.text
            assert "event: answer." not in resume.text
            lookup = await client.get(path, headers=headers)
            assert lookup.json()["answer"] == answer.model_dump()
            selected = await restarted.open_subscription(principal, generation_id, 0)
            other = await restarted.open_subscription(principal, generation_id, 0)
            stopped = await client.post(path + "/cancel", headers=headers, json={"subscription_id": selected})
            assert stopped.json()["status"] == "completed"
            assert stopped.json()["delivery_status"] == "aborted"
            assert await restarted.subscription_is_open(generation_id, other)
            assert not await restarted.subscription_is_open(generation_id, selected)
            async with await AsyncConnection.connect(isolated_dsn.dsn) as conn:
                await conn.execute("DELETE FROM consultation_events WHERE generation_id = %s", (generation_id,))
                await conn.execute(
                    "UPDATE consultation_generations SET replay_floor = 3 WHERE id = %s", (generation_id,)
                )
            expired = await client.get(path + "/events", headers=headers)
            assert expired.status_code == 410
            assert expired.json()["code"] == "EVENT_HISTORY_EXPIRED"
            assert (await client.get(path, headers=headers)).json()["status"] == "completed"

            next_task = await repository.create_or_get(
                principal, "session", GenerationCreate(client_message_id="two", input_type="text", text="Next")
            )
            lease = await repository.claim()
            assert lease is not None
            await asyncio.gather(
                restarted.finish(lease, answer=answer),
                repository.cancel(principal, next_task.generation_id, None, "request"),
            )
            events, closed = await restarted.read_events(principal, next_task.generation_id, 0)
            assert closed
            assert sum(event.type.startswith("generation.") for event in events) == 1

    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(exercise())


def test_worker_risk_and_advisory_outcomes(isolated_dsn: _IsolatedDatabase) -> None:
    """Publish only reviewed output and count only finalized unanswered turns."""

    async def exercise() -> None:
        repository = ConsultationRepository(isolated_dsn.dsn)
        principal = PlatformPrincipal("platform", "tenant", "alice")
        reply = Answer(answer_id="reviewed", text="Reviewed", sources=[], actions=[], followups=[])

        async def register(key: str, question: str = "Question") -> str:
            result = await repository.create_or_get(
                principal, "session", GenerationCreate(client_message_id=key, input_type="text", text=question)
            )
            return result.generation_id

        first = await register("one")
        lease = await repository.claim()
        assert lease and lease.generation_id == first
        assert await repository.finish(lease, answer=reply, unanswered=True, effective=False)
        assert (await repository.get(principal, first)).advisory is None
        assert await register("one") == first

        cancelled = await register("cancelled")
        lease = await repository.claim()
        assert lease and lease.generation_id == cancelled
        await repository.cancel(principal, cancelled, None, "request")
        assert not await repository.finish(lease, answer=reply, unanswered=True, effective=False)

        clarification = await register("clarify", "我想办一下")
        clarifying_answer = Answer(
            answer_id="clarification", text="您具体想办什么？", sources=[], actions=[], followups=[]
        )

        async def clarify(_lease: GenerationLease) -> ReviewedGeneration:
            return ReviewedGeneration(clarifying_answer, effective=False, clarification=True)

        assert await run_one(repository, clarify)
        restarted = ConsultationRepository(isolated_dsn.dsn)
        clarified = await restarted.get(principal, clarification)
        assert clarified.status == "completed" and clarified.answer == clarifying_answer and clarified.advisory is None
        with pytest.raises(RepositoryError, match="REGENERATION_NOT_ALLOWED"):
            await restarted.regenerate(
                principal, "session", clarifying_answer.answer_id, "key", [], request_id="request"
            )

        second = await register("two", "申请入所")
        lease = await restarted.claim()
        assert lease and lease.generation_id == second
        assert lease.history == (("我想办一下", "您具体想办什么？"),)
        assert await repository.finish(lease, answer=reply, unanswered=True, effective=False)
        result = await repository.get(principal, second)
        assert result.advisory and result.advisory.reason == "consecutive_unanswered"

        third = await register("three")
        lease = await repository.claim()
        assert lease and lease.generation_id == third
        notice = RiskNotice(status="human_handoff_required", message="Platform attention required", resources=[])
        assert await repository.finish(lease, risk=notice)
        result = await repository.get(principal, third)
        assert result.risk == notice and result.answer is None
        events, closed = await repository.read_events(principal, third, 0)
        assert closed
        assert [event.type for event in events] == ["risk.notice", "generation.completed"]

    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        runner.run(exercise())
