"""Per-admission and per-lease timings. Only server IDs, categories and counts leave this module."""

import asyncio
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal

from app.core.logging import logger
from app.services.consultation.provider_http import ProviderUnavailable


type Stage = Literal[
    "admission_safety", "worker_safety", "route", "retrieval", "draft", "review", "citation_check", "publish"
]
_REASONS = frozenset(
    {
        "timeout",
        "upstream_http_error",
        "invalid_model_output",
        "output_truncated",
        "no_evidence",
        "review_rejected",
        "citation_revoked",
        "lease_lost",
        "unexpected_error",
        "service_unavailable",
        "generation_failed",
        "image_unsupported",
        "attachment_unavailable",
        "invalid_attachment",
    }
)


def _elapsed_ms(start: float) -> int:
    return round((monotonic() - start) * 1000)


@dataclass(slots=True)
class Diagnostics:
    """Counters shared by the async children of a single execution."""

    request_id: str
    slow_stage_seconds: float
    generation_id: str | None = None
    version: int | None = None
    started: float = field(default_factory=monotonic)
    durations: dict[Stage, int] = field(default_factory=dict)
    last_stage: Stage | None = None
    reason: str | None = None
    reason_stage: Stage | None = None
    model_calls: int = 0
    tokens: dict[str, int] = field(default_factory=dict)
    retrieved_chunks: int | None = None
    output_characters: int | None = None
    safety_reused: bool = False
    replay: bool = False
    unexpected_logged: bool = False

    def ids(self) -> dict[str, object]:
        """Return server-generated correlation fields available at this point."""
        fields: dict[str, object] = {"request_id": self.request_id}
        if self.generation_id is not None:
            fields["generation_id"] = self.generation_id
        if self.version is not None:
            fields["execution_version"] = self.version
        return fields

    def summary(self) -> dict[str, object]:
        """Serialize elapsed times, controlled reasons and numeric counts."""
        fields = {
            **self.ids(),
            **{f"{key}_ms": value for key, value in self.durations.items()},
            **self.tokens,
            "model_calls": self.model_calls,
            "elapsed_ms": _elapsed_ms(self.started),
        }
        fields.update(
            {
                key: value
                for key, value in {
                    "last_stage": self.last_stage,
                    "reason": self.reason,
                    "reason_stage": self.reason_stage,
                    "retrieved_chunks": self.retrieved_chunks,
                    "output_characters": self.output_characters,
                }.items()
                if value is not None
            }
        )
        return fields


_current: ContextVar[Diagnostics | None] = ContextVar("consultation_diagnostics", default=None)


@contextmanager
def diagnostic_scope(diagnostics: Diagnostics) -> Iterator[None]:
    """Install isolated counters until this request or worker exits."""
    token = _current.set(diagnostics)
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def stage(name: Stage) -> Iterator[None]:
    """Time a stage and warn once while the operation is still in flight."""
    run = _current.get()
    if run is None:
        yield
        return
    started = monotonic()
    run.last_stage = name

    def warn() -> None:
        logger.warning("consultation_stage_slow", stage=name, waited_ms=_elapsed_ms(started), **run.ids())

    timer = asyncio.get_running_loop().call_later(run.slow_stage_seconds, warn)
    try:
        yield
    except (ProviderUnavailable, TimeoutError) as exc:
        record_exception(exc)
        raise
    finally:
        timer.cancel()
        elapsed = _elapsed_ms(started)
        run.durations[name] = run.durations.get(name, 0) + elapsed
        logger.debug("consultation_stage_finished", stage=name, elapsed_ms=elapsed, **run.ids())


def record_reason(reason: str) -> None:
    """Keep the cause nearest the failure before an adapter applies a fallback."""
    run = _current.get()
    if run is not None and run.reason is None:
        run.reason = reason if reason in _REASONS else "unexpected_error"
        run.reason_stage = run.last_stage


def record_exception(exc: BaseException) -> None:
    """Record a provider failure or emit one redacted unexpected error per run."""
    if isinstance(exc, ProviderUnavailable):
        record_reason(exc.reason)
        return
    if isinstance(exc, TimeoutError):
        record_reason("timeout")
        return
    record_reason("unexpected_error")
    run = _current.get()
    if run is not None:
        if run.unexpected_logged:
            return
        run.unexpected_logged = True
    # Raw exceptions, their chained causes and traceback source lines can
    # contain SQL parameters, validation input, credentials or provider URLs.
    # Both structlog and stdlib Logger.exception inspect the active exception.
    # Supplying a redacted exc_info tuple only to structlog leaves the raw
    # exception visible to the stdlib handler.
    try:
        raise RuntimeError("consultation operation failed") from None
    except RuntimeError:
        logger.exception(
            "consultation_unexpected_error",
            stage=run.last_stage if run else None,
            **(run.ids() if run else {}),
        )


def record_safety_reused() -> None:
    """Mark a worker that skipped model classification."""
    run = _current.get()
    if run is not None:
        run.safety_reused = True


def record_replay() -> None:
    """Mark a committed idempotent replay."""
    run = _current.get()
    if run is not None:
        run.replay = True


def record_retrieval(count: int) -> None:
    """Retain the number of approved passages returned."""
    run = _current.get()
    if run is not None:
        run.retrieved_chunks = count


def record_model_call() -> None:
    """Count an attempted HTTP call to a chat model."""
    run = _current.get()
    if run is not None:
        run.model_calls += 1


def record_usage(usage: object) -> None:
    """Accumulate only integer token counters reported by the provider."""
    run = _current.get()
    if run is not None and isinstance(usage, Mapping):
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(key)
            if type(value) is int and value >= 0:
                run.tokens[key] = run.tokens.get(key, 0) + value
