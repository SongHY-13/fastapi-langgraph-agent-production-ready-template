"""Bounded RAGFlow search with independently approved source metadata."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.core.langgraph.consultation_graph import MAX_EVIDENCE_EXCERPT_CHARACTERS, Evidence, EvidenceBinding, ScopedInput
from app.schemas.consultation import Answer, AnswerSource, Scene
from app.services.consultation.diagnostics import record_exception
from app.services.consultation.provider_http import ProviderReason, ProviderUnavailable, bounded_request, parse_json


@dataclass(frozen=True, slots=True)
class RetrievalScope:
    """Trusted deployment dataset selection and optional verified region."""

    dataset_ids: tuple[str, ...]
    region: str | None = None
    scene: Scene = "general"


@dataclass(frozen=True, slots=True)
class ApprovedDocument:
    """Source metadata from the separately reviewed authority catalog."""

    source: AnswerSource
    dataset_id: str
    document_id: str
    published_version: str
    status: str
    jurisdiction: str | None
    effective_from: datetime | None
    effective_until: datetime | None
    scenes: tuple[Scene, ...] = ("general",)
    sha256: str | None = None

    @property
    def binding(self) -> EvidenceBinding:
        """Identify this catalog entry without exposing provider IDs to clients."""
        return EvidenceBinding(self.dataset_id, self.document_id, self.published_version, self.sha256)

    def __post_init__(self) -> None:
        """Require an unambiguous applicability interval on both preview and deployment."""
        if any(date is not None and date.utcoffset() is None for date in (self.effective_from, self.effective_until)):
            raise ValueError("catalog dates require a timezone")
        if self.effective_from is not None and self.effective_until is not None and self.effective_until <= self.effective_from:
            raise ValueError("catalog effective_until must follow effective_from")

    def applicable(self, scope: RetrievalScope, now: datetime, version: str) -> bool:
        """Check version, approval state, jurisdiction and effective dates."""
        return (
            self.dataset_id in scope.dataset_ids
            and scope.scene in self.scenes
            and self.published_version == version
            and self.status == "published"
            and self.source.effective_status == "effective"
            and (self.jurisdiction is None or (scope.region is not None and self.jurisdiction == scope.region))
            and (self.effective_from is None or self.effective_from <= now)
            and (self.effective_until is None or now < self.effective_until)
        )


type CatalogLoader = Callable[[], Awaitable[Sequence[ApprovedDocument]]]
type RevalidateSource = Callable[[str], Awaitable[bool]]


@dataclass(frozen=True, slots=True, repr=False)
class RetrievalResult:
    """Current excerpts or a stable retrieval outcome."""

    evidence: tuple[Evidence, ...] = ()
    status: str = "no_evidence"
    failure_reason: ProviderReason = "upstream_http_error"


@dataclass(slots=True)
class RAGFlow:
    """Default-off fixed-shape retrieval adapter."""

    transport: httpx.AsyncBaseTransport = field(repr=False)
    catalog: CatalogLoader = field(repr=False)
    base_url: str | None = None
    api_key: str | None = field(default=None, repr=False)
    published_version: str | None = None
    max_attempts: int = 1
    timeout: float = 4
    max_results: int = 5
    rerank_id: str | None = None

    async def retrieve(self, query: str, scope: RetrievalScope) -> RetrievalResult:
        """Search only catalog-approved current document IDs, then map chunks back to catalog."""
        if not query.strip() or not scope.dataset_ids:
            return RetrievalResult()
        if (
            not self.base_url
            or not self.api_key
            or not self.published_version
            or not 1 <= self.max_attempts <= 3
            or not 1 <= self.max_results <= 8
        ):
            return RetrievalResult(status="unavailable")
        try:
            catalog_docs = tuple(await self.catalog())
        except Exception as exc:
            record_exception(exc)
            return RetrievalResult(status="unavailable")
        now = datetime.now(UTC)
        approved = {
            (doc.dataset_id, doc.document_id): doc
            for doc in catalog_docs
            if self.published_version and doc.applicable(scope, now, self.published_version)
        }
        if not approved:
            return RetrievalResult()
        payload: dict[str, object] = {
            "question": query[:4000],
            "dataset_ids": list(scope.dataset_ids),
            "document_ids": list(dict.fromkeys(document_id for _, document_id in approved)),
            "page": 1,
            "page_size": self.max_results,
            "highlight": False,
            "include_knowledge_compilation": False,
        }
        if self.rerank_id is not None:
            payload["rerank_id"] = self.rerank_id
        url = self.base_url.rstrip("/") + "/api/v1/retrieval"

        @retry(
            retry=retry_if_exception_type(ProviderUnavailable),
            stop=stop_after_attempt(self.max_attempts),
            wait=wait_exponential(multiplier=0.1, min=0.1, max=0.4),
            reraise=True,
        )
        async def request() -> bytes:
            body, _ = await bounded_request(
                self.transport,
                "POST",
                url,
                headers={"Authorization": f"Bearer {self.api_key}"},
                payload=payload,
                timeout=self.timeout,
                max_bytes=128_000,
            )
            return body

        try:
            raw = parse_json(await request())
        except ProviderUnavailable as exc:
            return RetrievalResult(status="unavailable", failure_reason=exc.reason)
        if (
            not isinstance(raw, Mapping)
            or raw.get("code") != 0
            or not isinstance(raw.get("data"), Mapping)
            or not isinstance(raw["data"].get("chunks"), list)
        ):
            return RetrievalResult(status="unavailable")
        evidence: list[Evidence] = []
        for chunk in raw["data"]["chunks"][: self.max_results]:
            if not isinstance(chunk, Mapping):
                continue
            dataset_id = chunk.get("dataset_id")
            if not isinstance(dataset_id, str):
                continue
            doc = approved.get((dataset_id, str(chunk.get("document_id", ""))))
            excerpt = chunk.get("content")
            if (
                doc is None
                or not isinstance(excerpt, str)
                or not excerpt.strip()
                or len(excerpt) > MAX_EVIDENCE_EXCERPT_CHARACTERS
            ):
                continue
            evidence.append(Evidence(doc.source, excerpt, doc.binding))
        return RetrievalResult(tuple(evidence), "hit" if evidence else "no_evidence")

    async def __call__(self, scoped: ScopedInput, scope: RetrievalScope) -> tuple[Evidence, ...]:
        """Return workflow-compatible evidence tuple."""
        result = await self.retrieve(scoped.retrieval_query or scoped.text, scope)
        if result.status == "unavailable":
            raise ProviderUnavailable(result.failure_reason)
        return result.evidence

    async def verify_citations(self, answer: Answer, evidence: tuple[Evidence, ...], scope: RetrievalScope) -> bool:
        """Require fresh approval for each source after output review."""
        if self.published_version is None:
            return False
        now = datetime.now(UTC)
        current = {
            doc.source.source_id: doc
            for doc in await self.catalog()
            if doc.applicable(scope, now, self.published_version)
        }
        if not answer.sources or await verify_sources(answer, evidence) != answer.sources:
            return False
        for source in answer.sources:
            doc = current.get(source.source_id)
            if doc is None or doc.source != source:
                return False
            binding = doc.binding
            if any(
                item.binding is not None and item.binding != binding
                for item in evidence
                if item.source.source_id == source.source_id
            ):
                return False
        return True


async def verify_sources(
    answer: Answer, evidence: Sequence[Evidence], revalidate: RevalidateSource | None = None
) -> list[AnswerSource]:
    """Verify citations against this turn's evidence and optionally fresh catalog status."""
    trusted = {entry.source.source_id: entry.source for entry in evidence}
    verified: list[AnswerSource] = []
    for cited in answer.sources:
        source = trusted.get(cited.source_id)
        if source is None or cited != source or source.effective_status != "effective":
            continue
        if revalidate is not None:
            try:
                if not await revalidate(source.source_id):
                    continue
            except Exception:
                continue
        verified.append(source)
    return verified
