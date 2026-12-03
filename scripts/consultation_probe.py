"""Measure one synthetic consultation from submission through SSE and durable lookup."""

import argparse
import asyncio
from collections.abc import AsyncIterator
from time import monotonic
from uuid import uuid4

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError
from rich.console import Console

from app.schemas.consultation import GenerationAccepted, GenerationCreate, GenerationEvent, GenerationResult, Scene

_EVENT = TypeAdapter(GenerationEvent)


class Sample(BaseModel):
    """Client measurements in milliseconds from the start of this submission."""

    scene: Scene
    stage: str = "admission"
    status: str = "pending"
    http_status: int | None = None
    generation_id: str | None = None
    request_id: str | None = None
    accepted_ms: int | None = None
    first_event: str | None = None
    first_content_ms: int | None = None
    terminal_ms: int | None = None
    elapsed_ms: int = 0


async def _events(response: httpx.Response) -> AsyncIterator[GenerationEvent]:
    data: list[str] = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
        elif not line and data:
            yield _EVENT.validate_json("\n".join(data))
            data.clear()


def _matches_result(events: list[GenerationEvent], result: GenerationResult) -> bool:
    terminal = events[-1]
    if terminal.type != f"generation.{result.status}":
        return False
    answer = result.answer
    if terminal.type == "generation.completed" and (
        terminal.payload.answer_id != (answer.answer_id if answer else None) or terminal.payload.advisory != result.advisory
    ):
        return False
    notices = [event.payload for event in events if event.type == "risk.notice"]
    metadata = [event.payload.model_dump() for event in events if event.type == "answer.metadata"]
    deltas = [event.payload for event in events if event.type == "answer.delta"]
    return (
        notices == ([result.risk] if result.risk else [])
        and metadata == ([answer.model_dump(exclude={"text"})] if answer else [])
        and all(answer is not None and delta.answer_id == answer.answer_id for delta in deltas)
        and "".join(delta.text for delta in deltas) == (answer.text if answer else "")
    )


async def measure(client: httpx.AsyncClient, question: str, scene: Scene, timeout: float) -> Sample:
    """Submit a fresh session, time delivered events and check the same task's result."""
    sample = Sample(scene=scene)
    request = GenerationCreate(client_message_id=uuid4().hex, input_type="text", text=question, scene=scene)
    started = monotonic()

    def elapsed() -> int:
        return round((monotonic() - started) * 1000)

    try:
        async with asyncio.timeout(timeout):
            response = await client.post(f"sessions/{uuid4().hex}/generations", json=request.model_dump(mode="json"))
            response.raise_for_status()
            if response.status_code != 202:
                raise ValueError("unexpected admission status")
            sample.accepted_ms = elapsed()
            accepted = GenerationAccepted.model_validate_json(response.content)
            sample.generation_id = accepted.generation_id
            sample.request_id = accepted.request_id
            path = f"generations/{accepted.generation_id}"
            sample.stage = "stream"
            events: list[GenerationEvent] = []
            async with client.stream("GET", f"{path}/events") as stream:
                stream.raise_for_status()
                async for event in _events(stream):
                    if event.generation_id != accepted.generation_id or event.seq != len(events) + 1:
                        raise ValueError("mismatched task or event sequence")
                    events.append(event)
                    if sample.first_content_ms is None and (
                        event.type == "risk.notice" or (event.type == "answer.delta" and event.payload.text)
                    ):
                        sample.first_content_ms = elapsed()
                        sample.first_event = event.type
                    if event.type.startswith("generation."):
                        sample.terminal_ms = elapsed()
                        break
            sample.stage = "lookup"
            response = await client.get(path)
            response.raise_for_status()
            result = GenerationResult.model_validate_json(response.content)
            if sample.terminal_ms is None:
                sample.status = "stream_incomplete"
            elif not _matches_result(events, result):
                sample.status = "result_mismatch"
            else:
                sample.status = result.status
    except httpx.HTTPStatusError as exc:
        sample.http_status = exc.response.status_code
        sample.status = "http_error"
    except (TimeoutError, httpx.TimeoutException):
        sample.status = "timeout"
    except httpx.RequestError:
        sample.status = "transport_error"
    except (ValidationError, ValueError):
        sample.status = "invalid_response"
    sample.elapsed_ms = elapsed()
    return sample


async def _run(args: argparse.Namespace) -> int:
    async with httpx.AsyncClient(
        base_url=args.base_url.rstrip("/") + "/",
        headers={"X-Consultation-Subject": args.subject},
        trust_env=False,
        timeout=None,
    ) as client:
        sample = await measure(client, args.question, args.scene, args.timeout)
    Console().print_json(sample.model_dump_json(), indent=None)
    return 0 if sample.status == "completed" else 1


def main() -> int:
    """Print a single JSON timing record for a platform-authorized synthetic request."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="consultation API root including /api/v1/consultations")
    parser.add_argument("--subject", required=True, help="authorized synthetic platform subject")
    parser.add_argument("--question", required=True, help="synthetic acceptance question")
    parser.add_argument("--scene", default="general", choices=("general", "home_psych", "youth_psych"))
    parser.add_argument("--timeout", type=float, default=240, help="total deadline in seconds")
    args = parser.parse_args()
    if not args.question.strip() or not 0 < args.timeout < float("inf"):
        parser.error("supply a nonempty question and a positive finite timeout")
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
