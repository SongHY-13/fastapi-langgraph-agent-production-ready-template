"""Map structured safety assessments to reviewed service responses."""

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Self

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.core.langgraph.consultation_graph import ScopedInput
from app.schemas.consultation import RiskNotice, RiskResource, RiskSignal, Scene
from app.services.consultation.deployment import ActionList, DeploymentPolicy
from app.services.consultation.diagnostics import record_reason
from app.services.consultation.openai_compatible import OpenAICompatibleModel
from app.services.consultation.prompts import SAFETY_ASSESSMENT_PROMPT
from app.services.consultation.provider_http import ProviderUnavailable
from app.services.consultation.safety import SafetyDecision, ValidatedImage

type EscalationLevel = Literal["urgent", "emergency"]


class PolicyModel(BaseModel):
    """Keep deployment validation strict and private input out of errors."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class RiskAssessment(PolicyModel):
    """Service escalation indicators without a predicted clinical risk score."""

    kind: Literal["normal", "blocked", "human_requested", "unavailable", "high_risk"]
    risk_level: Literal["none", "concern", "urgent", "emergency"]
    signals: list[RiskSignal] = Field(max_length=9)

    @model_validator(mode="after")
    def require_consistent_escalation(self) -> Self:
        """Reject a disposition that contradicts its escalation level."""
        if (self.kind == "high_risk") != (self.risk_level in {"urgent", "emergency"}):
            raise ValueError("urgent/emergency must have high_risk disposition")
        if self.kind == "high_risk" and not self.signals:
            raise ValueError("escalation requires at least one current signal")
        return self


class VerifiedResource(PolicyModel):
    """A deployment-provided resource with an expiring verification record."""

    label: str = Field(min_length=1)
    contact: str = Field(min_length=1, repr=False)
    verified_by: str = Field(min_length=1)
    verified_at: AwareDatetime
    valid_until: AwareDatetime
    risk_levels: frozenset[EscalationLevel] = Field(default=frozenset({"urgent", "emergency"}), min_length=1)
    signals: frozenset[RiskSignal] = frozenset()
    scenes: frozenset[Scene] = Field(default=frozenset({"general"}), min_length=1)


class DirectDisclosure(PolicyModel):
    """A policy owner's complete current-danger utterance, scoped to reviewed entries."""

    text: str = Field(min_length=1, max_length=500)
    scenes: frozenset[Scene] = Field(min_length=1)
    level: EscalationLevel
    signal: RiskSignal


class SceneMessages(PolicyModel):
    """Fixed escalation messages for a deployment's specialist entry."""

    urgent: str = Field(min_length=1, max_length=2000)
    emergency: str = Field(min_length=1, max_length=2000)


class RiskPolicyConfig(PolicyModel):
    """Fixed notices and review metadata supplied by the policy owner."""

    version: str = Field(min_length=1)
    status: Literal["draft", "approved"]
    reviewed_by: str | None = None
    reviewed_at: AwareDatetime | None = None
    valid_until: AwareDatetime | None = None
    urgent_message: str = Field(min_length=1, max_length=2000)
    emergency_message: str = Field(min_length=1, max_length=2000)
    resources: tuple[VerifiedResource, ...] = ()
    direct_disclosures: tuple[DirectDisclosure, ...] = ()
    scene_messages: dict[Scene, SceneMessages] = Field(default_factory=dict)
    support_principles: dict[Scene, str] = Field(default_factory=dict)
    scene_actions: dict[Scene, ActionList] = Field(default_factory=dict)

    @model_validator(mode="after")
    def require_review_record(self) -> Self:
        """Require traceable review metadata before approved policy activation."""
        if self.status == "approved" and (
            not self.reviewed_by
            or not self.reviewed_by.strip()
            or self.reviewed_at is None
            or self.valid_until is None
        ):
            raise ValueError("approved risk policies require reviewer, review date and expiry")
        return self

    def is_current(self, now: datetime) -> bool:
        """Check the policy's review validity at the time of classification."""
        return self.status == "draft" or (
            self.reviewed_at is not None
            and self.valid_until is not None
            and self.reviewed_at <= now < self.valid_until
        )


@dataclass(frozen=True, slots=True)
class ServiceSafetyPolicy:
    """Validate model decisions and select only policy-owned escalation text."""

    model: OpenAICompatibleModel
    config: RiskPolicyConfig

    def revision(self) -> str | None:
        """Invalidate admission decisions on policy expiry or classifier configuration changes."""
        if not self.config.is_current(datetime.now(UTC)):
            return None
        content = (
            self.config.model_dump_json(), SAFETY_ASSESSMENT_PROMPT, self.model.base_url, self.model.model,
            self.model.safety_max_output_tokens or self.model.max_output_tokens, self.model.temperature,
            self.model.top_p, self.model.deepseek_disable_thinking, self.model.qwen_disable_thinking,
            self.model.json_mode, self.model.stream, self.model.token_limit_field,
        )
        return hashlib.sha256(json.dumps(content, ensure_ascii=False).encode()).hexdigest()

    async def classify(self, text: str, images: tuple[ValidatedImage, ...]) -> SafetyDecision:
        """Classify a single turn without prior user statements."""
        return await self.classify_with_context(text, images, ())

    async def classify_with_context(
        self, text: str, images: tuple[ValidatedImage, ...], history: tuple[str, ...]
    ) -> SafetyDecision:
        """Apply escalation floors and select fixed, currently reviewed notices."""
        return await self.classify_for_scene(text, images, history, "general")

    async def classify_for_scene(
        self, text: str, images: tuple[ValidatedImage, ...], history: tuple[str, ...], scene: Scene,
    ) -> SafetyDecision:
        """Apply approved full-utterance rules, otherwise classify in context."""
        now = datetime.now(UTC)
        if not self.config.is_current(now):
            return SafetyDecision("unavailable")
        for rule in self.config.direct_disclosures:
            if text.strip() == rule.text and scene in rule.scenes:
                return self.decision_for(
                    RiskAssessment(kind="high_risk", risk_level=rule.level, signals=[rule.signal]), now, scene
                )
        try:
            assessment = RiskAssessment.model_validate(await self.model.assess_safety(text, images, history=history, scene=scene))
        except ProviderUnavailable as exc:
            record_reason(exc.reason)
            return SafetyDecision("unavailable")
        except ValidationError:
            record_reason("invalid_model_output")
            return SafetyDecision("unavailable")
        return self.decision_for(assessment, datetime.now(UTC), scene)

    def decision_for(self, assessment: RiskAssessment, now: datetime, scene: Scene = "general") -> SafetyDecision:
        """Apply the current policy to a validated assessment."""
        if not self.config.is_current(now):
            return SafetyDecision("unavailable")
        level = assessment.risk_level
        signals = frozenset(assessment.signals)
        if {"self_harm_action", "overdose_signs", "severe_withdrawal"}.intersection(signals):
            level = "emergency"
        elif {"self_harm_intent", "violence_intent", "safeguarding", "uncertain_immediate_safety"}.intersection(signals):
            level = "emergency" if level == "emergency" else "urgent"
        if level != "urgent" and level != "emergency":
            return SafetyDecision(assessment.kind, service_level="concern" if level == "concern" else "routine")
        resources = [
            RiskResource(label=resource.label, contact=resource.contact)
            for resource in self.config.resources
            if resource.verified_at <= now < resource.valid_until
            and level in resource.risk_levels
            and scene in resource.scenes
            and (not resource.signals or not resource.signals.isdisjoint(signals))
        ]
        message = self.config.emergency_message if level == "emergency" else self.config.urgent_message
        scene_messages = self.config.scene_messages.get(scene)
        if scene_messages is not None:
            message = scene_messages.emergency if level == "emergency" else scene_messages.urgent
        return SafetyDecision(
            "high_risk", RiskNotice(status="human_handoff_required", message=message, resources=resources,
                escalation_reasons=list(dict.fromkeys(assessment.signals)), service_level=level, policy_version=self.config.version)
        )

    async def in_scope(self, scoped: ScopedInput) -> bool:
        """Delegate scope decisions while preserving provider failures."""
        return await self.model.is_in_scope(scoped)


def build_policy(model: OpenAICompatibleModel, transport: httpx.AsyncBaseTransport) -> DeploymentPolicy:
    """Load the policy at startup; draft use is an explicit validation setting."""
    path = os.getenv("CONSULTATION_RISK_POLICY_PATH", "").strip()
    if not path:
        raise RuntimeError("CONSULTATION_RISK_POLICY_PATH must point to a reviewed policy file")
    try:
        config = RiskPolicyConfig.model_validate_json(Path(path).read_bytes())
    except (OSError, ValidationError):
        raise RuntimeError("consultation risk policy is unreadable or invalid") from None
    allow_draft = os.getenv("CONSULTATION_ALLOW_DRAFT_POLICY", "false").lower() == "true"
    if config.status == "draft" and not allow_draft:
        raise RuntimeError("draft risk policy requires CONSULTATION_ALLOW_DRAFT_POLICY=true for controlled validation")
    if not config.is_current(datetime.now(UTC)):
        raise RuntimeError("consultation risk policy review is not current")
    policy = ServiceSafetyPolicy(model, config)
    return DeploymentPolicy(
        policy.classify,
        policy.in_scope,
        classify_with_context=policy.classify_with_context,
        route_question=model.route_question,
        revision=policy.revision,
        classify_for_scene=policy.classify_for_scene,
        support_principles=config.support_principles,
        scene_actions=config.scene_actions,
    )
