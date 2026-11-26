"""Map structured safety assessments to reviewed service responses."""

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Self

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.core.langgraph.consultation_graph import ScopedInput
from app.core.logging import logger
from app.schemas.consultation import RiskNotice, RiskResource
from app.services.consultation.deployment import DeploymentPolicy
from app.services.consultation.openai_compatible import OpenAICompatibleModel
from app.services.consultation.provider_http import ProviderUnavailable
from app.services.consultation.safety import SafetyDecision, ValidatedImage

type RiskSignal = Literal[
    "self_harm_intent",
    "self_harm_action",
    "overdose_signs",
    "severe_withdrawal",
    "violence_intent",
    "acute_psychosis",
    "safeguarding",
    "relapse_vulnerability",
    "uncertain_immediate_safety",
]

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

    async def classify(self, text: str, images: tuple[ValidatedImage, ...]) -> SafetyDecision:
        """Classify a single turn without prior user statements."""
        return await self.classify_with_context(text, images, ())

    async def classify_with_context(
        self, text: str, images: tuple[ValidatedImage, ...], history: tuple[str, ...]
    ) -> SafetyDecision:
        """Apply escalation floors and select fixed, currently reviewed notices."""
        if not self.config.is_current(datetime.now(UTC)):
            return SafetyDecision("unavailable")
        try:
            assessment = RiskAssessment.model_validate(await self.model.assess_safety(text, images, history=history))
        except (ProviderUnavailable, ValidationError):
            logger.warning("consultation_safety_assessment_unavailable", policy_version=self.config.version)
            return SafetyDecision("unavailable")
        return self.decision_for(assessment, datetime.now(UTC))

    def decision_for(self, assessment: RiskAssessment, now: datetime) -> SafetyDecision:
        """Apply the current policy to a validated assessment."""
        if not self.config.is_current(now):
            return SafetyDecision("unavailable")
        level = assessment.risk_level
        signals = frozenset(assessment.signals)
        if {"self_harm_action", "overdose_signs", "severe_withdrawal"}.intersection(signals):
            level = "emergency"
        elif {"self_harm_intent", "violence_intent", "uncertain_immediate_safety"}.intersection(signals):
            level = "emergency" if level == "emergency" else "urgent"
        if level not in {"urgent", "emergency"}:
            return SafetyDecision(assessment.kind)
        resources = [
            RiskResource(label=resource.label, contact=resource.contact)
            for resource in self.config.resources
            if resource.verified_at <= now < resource.valid_until
            and level in resource.risk_levels
            and (not resource.signals or not resource.signals.isdisjoint(signals))
        ]
        message = self.config.emergency_message if level == "emergency" else self.config.urgent_message
        logger.info(
            "consultation_safety_escalation",
            policy_version=self.config.version,
            risk_level=level,
            signals=assessment.signals,
        )
        return SafetyDecision(
            "high_risk", RiskNotice(status="human_handoff_required", message=message, resources=resources)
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
    )
