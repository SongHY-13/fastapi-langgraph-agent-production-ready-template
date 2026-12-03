"""Exercise the client timing probe with incomplete streams and durable risk notices."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from scripts.consultation_probe import measure


@pytest.mark.parametrize(
    ("stream_case", "expected"),
    [("complete", "completed"), ("no_terminal", "stream_incomplete"), ("no_notice", "result_mismatch")],
)
def test_risk_probe_requires_stream_and_lookup_agreement(stream_case: str, expected: str) -> None:
    """Ignore heartbeats and compare the risk delivered over SSE with the recovered task."""
    risk = {"status": "human_handoff_required", "message": "private test notice", "resources": []}

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                202, json={"status": "completed", "generation_id": "g", "user_message_id": "u", "request_id": "r"}
            )
        if request.url.path.endswith("/events"):
            frames = ": heartbeat\n\n"
            events = []
            if stream_case != "no_notice":
                events.append(("risk.notice", risk))
            if stream_case != "no_terminal":
                events.append(("generation.completed", {"answer_id": None, "advisory": None}))
            for seq, (kind, payload) in enumerate(events, start=1):
                event = dict(generation_id="g", request_id="r", seq=seq, event_id=str(seq), type=kind, payload=payload)
                frames += "data: " + json.dumps(event) + "\n\n"
            return httpx.Response(200, text=frames, headers={"content-type": "text/event-stream"})
        assert request.url.path == "/generations/g"
        return httpx.Response(
            200, json={"status": "completed", "answer": None, "risk": risk, "advisory": None, "request_id": "lookup"}
        )

    async def run() -> None:
        async with httpx.AsyncClient(base_url="http://fixture", transport=httpx.MockTransport(respond)) as client:
            sample = await measure(client, "private test question", "youth_psych", 5)
        assert sample.status == expected
        assert sample.first_event == (None if stream_case == "no_notice" else "risk.notice")
        assert "private" not in sample.model_dump_json()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["none", "missing_metadata", "wrong_card", "delta_id", "terminal_id", "advisory"])
def test_probe_checks_the_whole_reviewed_answer(change: str) -> None:
    """A matching body alone cannot verify the answer metadata and handoff state."""
    mock = Path(__file__).resolve().parents[2] / "docs/zh-CN/mock/consultation-v04.json"
    case = json.loads(mock.read_text(encoding="utf-8"))["youth_psych"]
    events = case["events"]
    delta, metadata, terminal = events
    if change == "missing_metadata":
        events.remove(metadata)
    elif change == "wrong_card":
        metadata["payload"]["actions"] = []
    elif change == "delta_id":
        delta["payload"]["answer_id"] = "wrong"
    elif change == "terminal_id":
        terminal["payload"]["answer_id"] = "wrong"
    elif change == "advisory":
        terminal["payload"]["advisory"] = {"code": "human_handoff_suggested", "reason": "user_requested"}

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json=case["accepted"])
        if request.url.path.endswith("/events"):
            frames = "".join("data: " + json.dumps({**event, "seq": i}) + "\n\n" for i, event in enumerate(events, 1))
            return httpx.Response(200, text=frames)
        return httpx.Response(200, json=case["result"])

    async def run() -> None:
        async with httpx.AsyncClient(base_url="http://fixture", transport=httpx.MockTransport(respond)) as client:
            sample = await measure(client, "synthetic", "youth_psych", 5)
        assert sample.status == ("completed" if change == "none" else "result_mismatch")

    asyncio.run(run())
