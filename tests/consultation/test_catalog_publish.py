"""Portable approval records survive reimport without trusting file names."""

import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from scripts.consultation_catalog import discover_catalog, write_candidate


def record() -> dict:
    """Build a synthetic reviewed source."""
    return {
        "source": {
            "source_id": "source1",
            "title": "Doc",
            "source_url": "https://agency.gov/doc",
            "effective_status": "effective",
        },
        "logical_dataset": "library",
        "filename": "doc.pdf",
        "sha256": hashlib.sha256(b"original").hexdigest(),
        "dataset_id": "old",
        "document_id": "old_doc",
        "status": "published",
        "published_version": "prior",
        "jurisdiction": None,
        "effective_from": None,
        "effective_until": None,
    }


def discover(records: list[dict], *, changed: bool = False, duplicate: bool = False):
    """Run inventory discovery against a synthetic deployment."""

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer synthetic"
        path = request.url.path
        if path.endswith("/datasets"):
            return httpx.Response(200, json={"code": 0, "data": [{"name": "library", "id": "new"}]})
        if path.endswith("/documents"):
            docs = [{"id": "new_doc", "name": "doc.pdf", "run": "DONE", "chunk_count": 2}]
            if duplicate:
                docs.append({**docs[0], "id": "other"})
            return httpx.Response(200, json={"code": 0, "data": {"docs": docs, "total": len(docs)}})
        assert path.endswith("/documents/new_doc")
        return httpx.Response(200, content=b"changed" if changed else b"original")

    async def run():
        async with httpx.AsyncClient(
            base_url="https://rag.test",
            transport=httpx.MockTransport(handle),
            headers={"Authorization": "Bearer synthetic"},
        ) as client:
            return await discover_catalog(client, records, "release2")

    return asyncio.run(run())


def test_rebind_only_verified_content_and_preserve_approval(tmp_path: Path) -> None:
    """Only matching original bytes permit migration to new IDs."""
    report = discover([record()])
    target = tmp_path / "candidate.json"
    write_candidate(report, target)
    saved = json.loads(target.read_text(encoding="utf-8"))[0]
    assert (saved["dataset_id"], saved["document_id"], saved["source"]["source_id"]) == ("new", "new_doc", "source1")
    assert saved["published_version"] == "release2"
    with pytest.raises(FileExistsError):
        write_candidate(report, target)


@pytest.mark.parametrize("case", ["changed", "duplicate", "unverified", "placeholder"])
def test_unverified_document_cannot_be_published(case: str, tmp_path: Path) -> None:
    """Block candidates with ambiguous or unverified evidence."""
    entry = record()
    if case == "unverified":
        del entry["sha256"]
    if case == "placeholder":
        entry["source"]["source_url"] = "https://source.example.invalid/doc"
    report = discover([entry], changed=case == "changed", duplicate=case == "duplicate")
    with pytest.raises(ValueError):
        write_candidate(report, tmp_path / "bad.json")
    assert not (tmp_path / "bad.json").exists()


@pytest.mark.parametrize("failure", ["", "missing", "denied"])
def test_paginated_discovery(failure: str) -> None:
    """Read past the first document page and fail closed on incomplete inventory."""
    pages: list[int] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/datasets"):
            return httpx.Response(200, json={"code": 0, "data": [{"name": "library", "id": "new"}]})
        if request.url.path.endswith("/documents"):
            page = int(request.url.params["page"])
            pages.append(page)
            if page == 2 and failure == "denied":
                return httpx.Response(403)
            docs = (
                [{"id": "unlisted", "name": "other"}]
                if page == 1
                else [{"id": "new_doc", "name": "doc.pdf", "run": "DONE", "chunk_count": 1}]
            )
            if page == 2 and failure == "missing":
                docs = []
            return httpx.Response(200, json={"code": 0, "data": {"docs": docs, "total": 2}})
        return httpx.Response(200, content=b"original")

    async def run() -> None:
        async with httpx.AsyncClient(base_url="https://rag.test", transport=httpx.MockTransport(handle)) as client:
            report = await discover_catalog(client, [record()], "release2")
            assert not report.blocked
            assert report.records[0]["document_id"] == "new_doc"

    if failure:
        with pytest.raises(httpx.HTTPStatusError if failure == "denied" else ValueError):
            asyncio.run(run())
    else:
        asyncio.run(run())
    assert pages == [1, 2]


def test_candidate_preserves_withdrawal_and_active_file(tmp_path: Path) -> None:
    """Repeat previews and candidate generation leave the active version untouched."""
    active = tmp_path / "active.json"
    entry = record()
    entry["status"] = "revoked"
    active.write_text(json.dumps([entry]), encoding="utf-8")
    original = active.read_bytes()
    report = discover([entry])
    assert report == discover([entry])
    write_candidate(report, tmp_path / "candidate.json")
    assert report.records[0]["status"] == "revoked"
    assert active.read_bytes() == original


@pytest.mark.parametrize("host", ["example.com", "a.example.org", "example.net", "source.example", "c.test", "localhost"])
def test_example_origin_blocks_candidate(host: str) -> None:
    """A correct checksum cannot turn a placeholder URL into an approved public source."""
    entry = record()
    entry["source"]["source_url"] = f"https://{host}/doc"
    assert discover([entry]).blocked


@pytest.mark.parametrize("end", ["2026-02-01T00:00:00", "2025-02-01T00:00:00Z"])
def test_invalid_effective_interval_blocks_preview(end: str) -> None:
    """Reject ambiguous times or inverted validity ranges before generating a candidate."""
    entry = {**record(), "effective_from": "2026-01-01T00:00:00Z", "effective_until": end}
    with pytest.raises(ValueError):
        discover([entry])
