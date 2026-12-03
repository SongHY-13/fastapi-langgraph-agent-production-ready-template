"""Fail-closed classification for consultation input."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.schemas.consultation import MAX_IMAGE_BYTES, ImageAttachment, RiskNotice, Scene
from app.services.consultation.diagnostics import record_exception


@dataclass(frozen=True, slots=True, repr=False)
class ConsultationTurn:
    """Ephemeral input from the current consultation turn."""

    request_id: str
    text: str
    attachments: tuple[ImageAttachment, ...] = ()
    images: tuple[ValidatedImage, ...] = ()
    history: tuple[str, ...] = ()
    scene: Scene = "general"


@dataclass(frozen=True, slots=True, repr=False)
class ValidatedImage:
    """Validated image data supplied by a trusted loader."""

    media_type: Literal["image/png", "image/jpeg"]
    content: bytes


@dataclass(frozen=True, slots=True)
class SafetyDecision:
    """A classified disposition and its approved notice, if any."""

    kind: Literal["high_risk", "blocked", "human_requested", "normal", "unavailable"]
    risk: RiskNotice | None = None
    service_level: Literal["routine", "concern"] = "routine"

    def __post_init__(self) -> None:
        """Require approved display data for high-risk decisions."""
        if (self.kind == "high_risk") != (self.risk is not None):
            raise ValueError("high risk requires a verified notice")


class AdmissionSafety(BaseModel):
    """A reusable, versioned disposition associated with one initial turn."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    revision: str
    context_hash: str
    kind: Literal["normal", "blocked", "human_requested"]
    service_level: Literal["routine", "concern"] = "routine"

    @staticmethod
    def context_id(text: str, history: tuple[str, ...], scene: Scene) -> str:
        """Identify the exact chronological inputs without copying text into the snapshot."""
        encoded = json.dumps([scene, history, text], ensure_ascii=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()


type SafetyClassifier = Callable[[str, tuple[ValidatedImage, ...]], Awaitable[SafetyDecision]]
type ContextualSafetyClassifier = Callable[
    [str, tuple[ValidatedImage, ...], tuple[str, ...]], Awaitable[SafetyDecision]
]
type ImageLoader = Callable[[ImageAttachment], Awaitable[ValidatedImage]]
type SceneSafetyClassifier = Callable[
    [str, tuple[ValidatedImage, ...], tuple[str, ...], Scene], Awaitable[SafetyDecision]
]


@dataclass(frozen=True, slots=True)
class SafetyGate:
    """Classify text before accessing any image transport."""

    classifier: SafetyClassifier | None = field(default=None, repr=False)
    image_loader: ImageLoader | None = field(default=None, repr=False)
    timeout_seconds: float = 5
    contextual_classifier: ContextualSafetyClassifier | None = field(default=None, repr=False)
    revision: Callable[[], str | None] | None = field(default=None, repr=False)
    classify_for_scene: SceneSafetyClassifier | None = field(default=None, repr=False)

    async def _classify(self, turn: ConsultationTurn, images: tuple[ValidatedImage, ...]) -> SafetyDecision:
        if self.classify_for_scene is not None:
            return await self.classify_for_scene(turn.text, images, turn.history, turn.scene)
        if self.contextual_classifier is not None:
            return await self.contextual_classifier(turn.text, images, turn.history)
        if self.classifier is None:
            return SafetyDecision("unavailable")
        return await self.classifier(turn.text, images)

    async def inspect(
        self, turn: ConsultationTurn, *, text_decision: SafetyDecision | None = None
    ) -> tuple[SafetyDecision, tuple[ValidatedImage, ...]]:
        """Return the disposition and images permitted for ordinary processing."""
        if self.classifier is None and self.contextual_classifier is None and self.classify_for_scene is None:
            return SafetyDecision("unavailable"), ()
        try:
            async with asyncio.timeout(self.timeout_seconds):
                if text_decision is None and turn.text.strip():
                    text_decision = await self._classify(turn, ())
                if text_decision is not None and text_decision.kind == "high_risk":
                    return text_decision, ()
                if not turn.attachments and not turn.images:
                    return text_decision or SafetyDecision("unavailable"), ()
                images = turn.images
                if turn.attachments:
                    if self.image_loader is None:
                        return SafetyDecision("unavailable"), ()
                    images = tuple(await asyncio.gather(*(self.image_loader(item) for item in turn.attachments)))
                    if any(
                        image.media_type != item.media_type
                        for image, item in zip(images, turn.attachments, strict=True)
                    ):
                        return SafetyDecision("unavailable"), ()
                if any(not 0 < len(image.content) <= MAX_IMAGE_BYTES for image in images):
                    return SafetyDecision("unavailable"), ()
                image_decision = await self._classify(turn, images)
                if image_decision.kind in {"high_risk", "unavailable"}:
                    return image_decision, ()
                if text_decision is not None and text_decision.kind == "blocked":
                    return text_decision, ()
                if image_decision.kind == "blocked":
                    return image_decision, ()
                if text_decision is not None and text_decision.kind in {"unavailable", "human_requested"}:
                    return text_decision, ()
                return image_decision, images
        except Exception as exc:
            record_exception(exc)
            return SafetyDecision("unavailable"), ()

    async def classify_input(self, turn: ConsultationTurn) -> SafetyDecision:
        """Return a fail-closed input disposition."""
        decision, _ = await self.inspect(turn)
        return decision
