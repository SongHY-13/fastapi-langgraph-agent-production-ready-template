"""Exercise the consultation summaries with synthetic private data."""

import asyncio
import json
import logging
from dataclasses import replace
from typing import Never
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import AnyUrl

from app.api.v1.consultations import router
from app.core.langgraph.consultation_graph import ConsultationWorkflow, Evidence, ScopedInput
from app.schemas.consultation import AnswerSource, GenerationCreate
from app.services.consultation.diagnostics import stage
from app.services.consultation.generations import ConsultationRuntime, run_one
from app.services.consultation.identity import PlatformPrincipal, authenticate_platform
from app.services.consultation.openai_compatible import OpenAICompatibleModel
from app.services.consultation.repository import (
    AdmissionContext,
    ConsultationRepository,
    GenerationLease,
    RepositoryError,
)
from app.services.consultation.safety import SafetyDecision, SafetyGate


PRIVATE = "private-canary-739"


@pytest.fixture(autouse=True)
def capture_info(caplog: pytest.LogCaptureFixture) -> None:
    """Capture the application's normal production summaries."""
    caplog.set_level(logging.INFO)


def test_rejected_admission_logs_server_request_id(caplog: pytest.LogCaptureFixture) -> None:
    """Correlate a validation error before a generation exists."""
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        response = client.post("/sessions/demo/generations", json={"text": PRIVATE})
    assert response.status_code == 422
    summaries = [line for line in caplog.messages if "consultation_admission_finished" in line]
    assert len(summaries) == 1
    assert response.json()["request_id"] in summaries[0] and "invalid_request" in summaries[0]
    assert PRIVATE not in caplog.text


def test_admission_timeout_records_stage_and_one_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Keep timeout provenance after safety falls back to unavailable."""

    async def slow_check(principal: PlatformPrincipal, session: str, request: GenerationCreate) -> None:
        await asyncio.sleep(0.05)
        raise TimeoutError(PRIVATE)

    repository = ConsultationRepository("unused")
    repository.prepare_submission = AsyncMock(return_value=AdmissionContext("general", ()))
    app = FastAPI()
    app.include_router(router)
    app.state.consultation_local_scope = ("p", "t")
    app.state.consultation_runtime = ConsultationRuntime(
        repository,
        authenticate_platform,
        slow_check,
        slow_stage_seconds=0.005,
    )
    with TestClient(app, client=("127.0.0.1", 1234)) as client:
        response = client.post(
            "/sessions/demo/generations",
            headers={"X-Consultation-Subject": PRIVATE},
            json={"client_message_id": "m", "input_type": "text", "text": PRIVATE},
        )
    assert response.status_code == 503
    warnings = [line for line in caplog.messages if "consultation_stage_slow" in line]
    assert len(warnings) == 1 and "admission_safety" in warnings[0]
    (summary,) = [line for line in caplog.messages if "consultation_admission_finished" in line]
    assert response.json()["request_id"] in summary and "timeout" in summary and "admission_safety_ms" in summary
    assert PRIVATE not in caplog.text


@pytest.mark.parametrize(
    ("mode", "reason", "failure_stage"),
    [
        ("empty", "no_evidence", "retrieval"),
        ("truncated", "output_truncated", "draft"),
        ("rejected", "review_rejected", "review"),
        ("timeout", "timeout", "review"),
        ("lost", "lease_lost", "publish"),
        ("unexpected", "unexpected_error", "retrieval"),
    ],
)
def test_worker_records_the_failure_before_fallback(
    mode: str, reason: str, failure_stage: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Preserve the provider or workflow reason when answering with safe fallback text."""

    def respond(request: httpx.Request) -> httpx.Response:
        data = json.loads(json.loads(request.content)["messages"][1]["content"])
        if "draft" in data:
            if mode == "timeout":
                raise httpx.ReadTimeout(PRIVATE)
            result = {"approved": mode != "rejected"}
        else:
            result = {"text": PRIVATE, "source_ids": ["s"], "medical": False}
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "length" if mode == "truncated" else "stop",
                        "message": {"content": json.dumps(result)},
                    }
                ]
            },
        )

    async def retrieve(scoped: ScopedInput) -> tuple[Evidence, ...]:
        if mode == "unexpected":
            raise RuntimeError(PRIVATE)
        source = AnswerSource(source_id="s", title=PRIVATE, source_url=AnyUrl("https://example.test"))
        return () if mode == "empty" else (Evidence(source, PRIVATE),)

    model = OpenAICompatibleModel(httpx.MockTransport(respond), "https://example.test/" + PRIVATE, "test")
    flow = ConsultationWorkflow(
        SafetyGate(AsyncMock(return_value=SafetyDecision("normal"))),
        retrieve,
        model.draft,
        model.review,
        AsyncMock(return_value=True),
        verify_citations=AsyncMock(return_value=True),
    )
    repository = ConsultationRepository("unused")
    lease = GenerationLease(
        "generation-one",
        "s",
        "t",
        PlatformPrincipal("p", "t", PRIVATE),
        PRIVATE,
        "text",
        [],
        "token",
        1,
        request_id="request-one",
    )
    repository.claim = AsyncMock(return_value=lease)
    repository.finish = AsyncMock(return_value=mode != "lost")
    assert asyncio.run(run_one(repository, flow.run_lease))
    (summary,) = [line for line in caplog.messages if "consultation_generation_finished" in line]
    assert "generation-one" in summary and "request-one" in summary
    assert reason in summary and failure_stage in summary
    assert "reason_stage" in summary and "model_calls" in summary
    if mode == "unexpected":
        assert len([line for line in caplog.messages if "consultation_unexpected_error" in line]) == 1
    assert PRIVATE not in caplog.text


def test_slow_wait_and_timing_do_not_cross_tasks(caplog: pytest.LogCaptureFixture) -> None:
    """Only the slow generation emits an alert."""

    async def run() -> None:
        lease = GenerationLease(
            "g-fast", "s", "t", PlatformPrincipal("p", "t", "u"), PRIVATE, "text", [], "token", 1, request_id="r-fast"
        )
        repo = ConsultationRepository("unused")
        repo.claim = AsyncMock(side_effect=[lease, replace(lease, generation_id="g-slow", request_id="r-slow")])
        repo.finish = AsyncMock(return_value=True)

        async def generate(job: GenerationLease) -> Never:
            with stage("draft"):
                await asyncio.sleep(0.05 if job.generation_id == "g-slow" else 0)
                raise RepositoryError("GENERATION_FAILED")

        await asyncio.gather(*(run_one(repo, generate, slow_stage_seconds=0.01) for _ in range(2)))
        await asyncio.sleep(0.02)

    asyncio.run(run())
    warnings = [line for line in caplog.messages if "consultation_stage_slow" in line]
    assert len(warnings) == 1 and "r-slow" in warnings[0] and "g-slow" in warnings[0]
    summaries = [line for line in caplog.messages if "consultation_generation_finished" in line]
    assert len(summaries) == 2
    assert all(("g-slow" in line) == ("r-slow" in line) for line in summaries)
