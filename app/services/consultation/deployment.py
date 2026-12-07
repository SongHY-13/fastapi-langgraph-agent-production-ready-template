"""Build a consultation runtime from explicit network and provider settings."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from importlib import import_module
from pathlib import Path
from typing import Annotated, Literal, cast

import httpx
from langfuse import Langfuse
from psycopg import AsyncConnection, Error
from psycopg.conninfo import make_conninfo
from pydantic import AfterValidator, Field, SecretStr, StringConstraints, TypeAdapter, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.config import Environment, settings
from app.core.langgraph.consultation_graph import InScope, RouteQuestion
from app.schemas.consultation import AnswerAction, Scene
from app.services.consultation.attachments import ImageResolver
from app.services.consultation.identity import authenticate_platform
from app.services.consultation.integration_fixture import build_integration_fixture
from app.services.consultation.network import LOOPBACK_NETWORKS, PlatformNetwork
from app.services.consultation.openai_compatible import OpenAICompatibleModel
from app.services.consultation.repository import ConsultationRepository
from app.services.consultation.retrieval import ApprovedDocument, RAGFlow, RetrievalScope
from app.services.consultation.runtime import ConsultationComponents, compose_consultation
from app.services.consultation.safety import ContextualSafetyClassifier, SafetyClassifier, SafetyGate, SceneSafetyClassifier


type Nonblank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def _validate_action_list(actions: tuple[AnswerAction, ...]) -> tuple[AnswerAction, ...]:
    if len({action.action_code for action in actions}) != len(actions):
        raise ValueError("consultation action codes must be unique within each scene")
    for action in actions:
        if not action.action_code.strip() or not action.label.strip():
            raise ValueError("consultation action codes and labels must be nonblank")
        if action.params.get("kind") == "prefill_message" and action.prefill_text is None:
            raise ValueError("consultation prefill actions require only a kind and nonblank message text")
    return actions


type ActionList = Annotated[tuple[AnswerAction, ...], AfterValidator(_validate_action_list)]


class ConsultationDeploymentSettings(BaseSettings):
    """Select a local fixture or explicitly configured real providers."""

    model_config = SettingsConfigDict(env_prefix="CONSULTATION_", hide_input_in_errors=True)

    mode: Literal["disabled", "fixture", "configured"] = "disabled"
    host: Nonblank = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    trusted_platform_cidrs: tuple[PlatformNetwork, ...] = Field(default=LOOPBACK_NETWORKS, min_length=1)
    worker_concurrency: int = Field(default=1, ge=1)


class ConfiguredProviders(BaseSettings):
    """Inputs required to enable the real consultation workflow."""

    model_config = SettingsConfigDict(env_prefix="CONSULTATION_", hide_input_in_errors=True)

    caller_id: Nonblank
    tenant_id: Nonblank
    policy_module: Nonblank
    model_base_url: Nonblank
    model_id: Nonblank
    model_api_key: SecretStr | None = None
    model_vision: bool = False
    model_json_mode: bool = False
    model_disable_thinking: bool = False
    model_qwen_disable_thinking: bool = False
    model_stream: bool = False
    model_timeout_seconds: float = Field(default=30, gt=0, le=300)
    model_max_tokens: int = Field(default=768, ge=1, le=32768)
    safety_max_output_tokens: int | None = Field(default=None, ge=1, le=32768)
    route_max_output_tokens: int | None = Field(default=None, ge=1, le=32768)
    draft_max_output_tokens: int | None = Field(default=None, ge=1, le=32768)
    review_max_output_tokens: int | None = Field(default=None, ge=1, le=32768)
    slow_stage_seconds: float = Field(default=5.0, gt=0, allow_inf_nan=False)
    reuse_text_safety: bool = True
    model_temperature: float | None = Field(default=None, ge=0, le=2)
    model_top_p: float | None = Field(default=None, ge=0, le=1)
    model_token_limit_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    ragflow_base_url: Nonblank
    ragflow_api_key: SecretStr
    ragflow_dataset_ids: tuple[Nonblank, ...] = Field(min_length=1)
    ragflow_rerank_id: Nonblank | None = None
    ragflow_timeout_seconds: float = Field(default=10, gt=0, le=300)
    catalog_path: Path
    published_version: Nonblank
    region: Nonblank | None = None
    allowed_actions: ActionList = ()
    scene_actions: dict[Scene, ActionList] = Field(default_factory=dict)
    legal_aid_action_code: Nonblank | None = None
    allow_insecure_provider_http: bool = False
    safety_timeout_seconds: float = Field(default=65, gt=0, le=610)
    worker_lease_seconds: int = Field(default=180, ge=2, le=3600)

    @model_validator(mode="after")
    def require_provider_budget(self) -> "ConfiguredProviders":
        """Reserve time for the configured provider calls."""
        if self.safety_timeout_seconds < 2 * self.model_timeout_seconds:
            raise ValueError("safety timeout must cover two model calls for image input")
        if (
            self.worker_lease_seconds
            <= self.safety_timeout_seconds + 3 * self.model_timeout_seconds + self.ragflow_timeout_seconds + 6
        ):
            raise ValueError("worker lease must cover safety, scope, draft, review and retrieval budgets")
        return self


@dataclass(frozen=True, slots=True)
class DeploymentPolicy:
    """Reviewed adapters supplied by the deployment's Python policy module."""

    classify: SafetyClassifier
    in_scope: InScope
    images: ImageResolver | None = None
    classify_with_context: ContextualSafetyClassifier | None = None
    route_question: RouteQuestion | None = None
    revision: Callable[[], str | None] | None = None
    classify_for_scene: SceneSafetyClassifier | None = None
    support_principles: dict[Scene, str] = field(default_factory=dict)
    scene_actions: dict[Scene, tuple[AnswerAction, ...]] = field(default_factory=dict)


type PolicyBuilder = Callable[[OpenAICompatibleModel, httpx.AsyncBaseTransport], DeploymentPolicy]
_CATALOG = TypeAdapter(tuple[ApprovedDocument, ...])


def _provider_url(value: str, *, has_key: bool, allow_insecure_http: bool = False) -> str:
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise ValueError("invalid consultation provider URL") from None
    if (
        url.scheme not in {"http", "https"}
        or not url.host
        or url.userinfo
        or "?" in value
        or "#" in value
        or (
            has_key
            and url.scheme == "http"
            and not allow_insecure_http
            and url.host not in {"127.0.0.1", "::1", "localhost"}
        )
    ):
        raise ValueError("invalid or insecure consultation provider URL")
    return str(url).rstrip("/")


async def _check_schema(dsn: str) -> None:
    try:
        async with asyncio.timeout(5), await AsyncConnection.connect(dsn) as connection:
            await connection.execute(
                """SELECT g.lease_token, g.replay_floor, g.is_current, g.regeneration_target,
                          g.turn_outcome, t.created_at, t.admission_safety, s.id, sessions.scene
                   FROM consultation_generations g, consultation_turns t, consultation_subscriptions s,
                        consultation_sessions sessions LIMIT 0"""
            )
    except (Error, TimeoutError):
        raise RuntimeError("consultation database unavailable or unmigrated; run alembic upgrade head") from None


@asynccontextmanager
async def consultation_deployment(
    deployment: ConsultationDeploymentSettings,
) -> AsyncIterator[tuple[ConsultationComponents, tuple[str, str]]]:
    """Own provider transports until after the application worker has stopped."""
    if deployment.mode == "disabled":
        raise RuntimeError("consultation deployment mode is disabled")
    # BaseSettings reads required values from the process environment.
    providers = ConfiguredProviders() if deployment.mode == "configured" else None  # pyright: ignore[reportCallIssue]
    if deployment.mode == "fixture" and (
        settings.ENVIRONMENT not in {Environment.DEVELOPMENT, Environment.TEST}
        or not settings.POSTGRES_DB.endswith("_integration")
    ):
        raise RuntimeError("consultation fixture requires development/test and a dedicated *_integration database")
    dsn = make_conninfo(
        host=settings.POSTGRES_HOST,
        port=settings.POSTGRES_PORT,
        dbname=settings.POSTGRES_DB,
        user=settings.POSTGRES_USER,
        password=settings.POSTGRES_PASSWORD,
        connect_timeout=4,
    )
    await _check_schema(dsn)
    repository = ConsultationRepository(dsn)
    if providers is None:
        yield replace(build_integration_fixture(repository), worker_concurrency=deployment.worker_concurrency), (
            "integration-platform", "integration-tenant"
        )
        return

    catalog_path = providers.catalog_path.absolute()

    async def load_catalog() -> tuple[ApprovedDocument, ...]:
        try:
            documents = _CATALOG.validate_json(await asyncio.to_thread(catalog_path.read_bytes))
        except (OSError, ValidationError):
            raise RuntimeError("consultation publication catalog is unreadable or invalid") from None
        if any(doc.status == "published" and doc.source.effective_status != "effective" for doc in documents):
            raise RuntimeError("published consultation sources require effective_status=effective")
        sources = {(doc.published_version, doc.source.source_id) for doc in documents}
        bindings = {(doc.published_version, doc.dataset_id, doc.document_id) for doc in documents}
        if len(sources) != len(documents) or len(bindings) != len(documents):
            raise RuntimeError("consultation publication catalog has duplicate sources or document bindings in one release")
        return documents

    await load_catalog()
    trace_client = None
    if settings.LANGFUSE_TRACING_ENABLED:
        if not settings.LANGFUSE_PUBLIC_KEY or not settings.LANGFUSE_SECRET_KEY:
            raise RuntimeError("enabled consultation tracing requires Langfuse credentials")
        trace_client = Langfuse(
            public_key=settings.LANGFUSE_PUBLIC_KEY,
            secret_key=settings.LANGFUSE_SECRET_KEY,
            host=settings.LANGFUSE_HOST,
            environment=settings.ENVIRONMENT.value,
        )
    async with AsyncExitStack() as resources, httpx.AsyncHTTPTransport(trust_env=False) as transport:
        if trace_client is not None:
            resources.push_async_callback(asyncio.to_thread, trace_client.flush)
        model_key = providers.model_api_key.get_secret_value() if providers.model_api_key else None
        ragflow_key = providers.ragflow_api_key.get_secret_value()
        if not ragflow_key.strip():
            raise ValueError("consultation RAGFlow key must be nonblank")
        scene_actions = providers.scene_actions.copy()
        if "allowed_actions" in providers.model_fields_set:
            scene_actions.setdefault("general", providers.allowed_actions)
        model = OpenAICompatibleModel(
            transport,
            _provider_url(
                providers.model_base_url,
                has_key=bool(model_key),
                allow_insecure_http=providers.allow_insecure_provider_http,
            ),
            providers.model_id,
            api_key=model_key,
            vision_approved=providers.model_vision,
            json_mode=providers.model_json_mode,
            deepseek_disable_thinking=providers.model_disable_thinking,
            qwen_disable_thinking=providers.model_qwen_disable_thinking,
            stream=providers.model_stream,
            timeout_seconds=providers.model_timeout_seconds,
            max_output_tokens=providers.model_max_tokens,
            safety_max_output_tokens=providers.safety_max_output_tokens,
            route_max_output_tokens=providers.route_max_output_tokens,
            draft_max_output_tokens=providers.draft_max_output_tokens,
            review_max_output_tokens=providers.review_max_output_tokens,
            scene_actions=scene_actions,
            temperature=providers.model_temperature,
            top_p=providers.model_top_p,
            trace_client=trace_client,
            token_limit_field=providers.model_token_limit_field,
            allowed_actions=providers.allowed_actions,
        )
        builder = getattr(import_module(providers.policy_module), "build_policy", None)
        if not callable(builder):
            raise RuntimeError("consultation policy module must define build_policy")
        policy = cast(PolicyBuilder, builder)(model, transport)
        if not isinstance(policy, DeploymentPolicy) or not callable(policy.classify) or not callable(policy.in_scope):
            raise RuntimeError("consultation policy module must supply reviewed safety and scope adapters")
        # Keep the model instance already bound to the policy's routing and safety callbacks.
        for scene, actions in policy.scene_actions.items():
            scene_actions.setdefault(scene, actions)
        if providers.legal_aid_action_code is not None:
            legal_actions = [
                action
                for actions in scene_actions.values()
                for action in actions
                if action.action_code == providers.legal_aid_action_code
            ]
            if not legal_actions or any(action.prefill_text is not None for action in legal_actions):
                raise ValueError("consultation legal aid action must be an allowlisted platform action")
        ragflow = RAGFlow(
            transport,
            load_catalog,
            base_url=_provider_url(
                providers.ragflow_base_url,
                has_key=True,
                allow_insecure_http=providers.allow_insecure_provider_http,
            ),
            api_key=ragflow_key,
            published_version=providers.published_version,
            rerank_id=providers.ragflow_rerank_id,
            timeout=providers.ragflow_timeout_seconds,
        )
        components = compose_consultation(
            repository=repository,
            authenticate=authenticate_platform,
            safety=SafetyGate(
                policy.classify,
                timeout_seconds=providers.safety_timeout_seconds,
                contextual_classifier=policy.classify_with_context,
                classify_for_scene=policy.classify_for_scene,
                revision=policy.revision if providers.reuse_text_safety else None,
            ),
            ragflow=ragflow,
            retrieval_scope=RetrievalScope(providers.ragflow_dataset_ids, providers.region),
            model=model,
            in_scope=policy.in_scope,
            route_question=policy.route_question,
            legal_aid_action_code=providers.legal_aid_action_code,
            image_resolver=policy.images,
            lease_seconds=providers.worker_lease_seconds,
            worker_concurrency=deployment.worker_concurrency,
            slow_stage_seconds=providers.slow_stage_seconds,
            support_principles=policy.support_principles,
        )
        yield components, (providers.caller_id, providers.tenant_id)
