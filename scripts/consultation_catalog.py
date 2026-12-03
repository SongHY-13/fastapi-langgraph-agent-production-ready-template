"""Preview RAGFlow inventory and build a new reviewed publication catalog."""

import argparse
import asyncio
import hashlib
import json
import os
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
from pydantic import TypeAdapter, ValidationError
from rich.console import Console
from rich.table import Table

from app.services.consultation.retrieval import ApprovedDocument


_PLACEHOLDER_DOMAINS = ("invalid", "example", "test", "localhost", "example.com", "example.org", "example.net")


@dataclass
class CatalogReport:
    """Keep the publication candidate separate from discovery results."""

    records: list[dict] = field(default_factory=list)
    rows: list[tuple[str, str, str]] = field(default_factory=list)
    blocked: bool = False

    def issue(self, label: str, reason: str, detail: str = "") -> None:
        """Record a difference that blocks publication."""
        self.rows.append((label, reason, detail))
        self.blocked = True


async def _inventory(client: httpx.AsyncClient, path: str, *, documents: bool = False) -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()
    page_size = 100
    page = 1
    while True:
        response = await client.get(path, params={"page": page, "page_size": page_size, "orderby": "create_time"})
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict) or body.get("code") != 0:
            raise ValueError("RAGFlow inventory request failed")
        data = body.get("data")
        rows = data.get("docs") if documents and isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise ValueError("unexpected inventory response")
        for item in rows:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                raise ValueError("invalid RAGFlow inventory row")
            identifier = item.get("id")
            if not isinstance(identifier, str) or not identifier or identifier in seen:
                raise ValueError("incomplete or inconsistent RAGFlow inventory")
            seen.add(identifier)
            items.append(item)
        if documents and isinstance(data, dict) and type(data.get("total")) is int:
            if len(items) == data["total"]:
                return items
            if not rows or len(items) > data["total"]:
                raise ValueError("incomplete RAGFlow document pages")
        elif len(rows) < page_size:
            return items
        page += 1


def _path_id(value: str) -> str:
    if value in {".", ".."}:
        raise ValueError("invalid RAGFlow identifier")
    return quote(value, safe="")


async def _digest(client: httpx.AsyncClient, path: str) -> str:
    digest = hashlib.sha256()
    async with client.stream("GET", path) as response:
        response.raise_for_status()
        if response.headers.get("content-type", "").split(";")[0] == "application/json":
            raise ValueError("RAGFlow returned JSON instead of the approved binary document")
        async for chunk in response.aiter_bytes():
            digest.update(chunk)
    return digest.hexdigest()


async def discover_catalog(client: httpx.AsyncClient, records: list[dict], release: str) -> CatalogReport:
    """Compare approved business records with the selected libraries' actual documents."""
    if not release.strip() or not records:
        raise ValueError("a release version and review records are required")
    catalog = TypeAdapter(list[ApprovedDocument]).validate_python(records)
    ids = [item.source.source_id for item in catalog]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate business source ID")
    libraries = await _inventory(client, "/api/v1/datasets")
    report = CatalogReport()
    inventories: dict[str, list[dict]] = {}
    bound: set[tuple[str, str]] = set()
    for item, original in zip(catalog, records, strict=True):
        label = item.source.source_id
        if item.status != "published":
            report.rows.append((label, item.status, "excluded from retrieval"))
            report.records.append({**original, "published_version": release})
            continue
        host = (item.source.source_url.host or "").lower().rstrip(".")
        if item.source.effective_status != "effective" or any(
            host == domain or host.endswith("." + domain) for domain in _PLACEHOLDER_DOMAINS
        ):
            report.issue(label, "verify origin or effective status")
            continue
        logical = original.get("logical_dataset")
        matches = [lib for lib in libraries if (lib["name"] == logical if logical else lib["id"] == item.dataset_id)]
        if len(matches) != 1:
            report.issue(label, "missing or ambiguous library")
            continue
        library = matches[0]
        dataset = library["id"]
        if dataset not in inventories:
            inventories[dataset] = await _inventory(
                client, f"/api/v1/datasets/{_path_id(dataset)}/documents", documents=True
            )
        filename = original.get("filename")
        matches = [
            doc
            for doc in inventories[dataset]
            if (doc["name"] == filename if filename else doc["id"] == item.document_id)
        ]
        if len(matches) != 1:
            report.issue(label, "missing or ambiguous document")
            continue
        doc = matches[0]
        key = dataset, doc["id"]
        if key in bound:
            report.issue(label, "document bound twice")
            continue
        bound.add(key)
        if str(doc.get("run", "")).upper() not in {"DONE", "3"} or int(doc.get("chunk_count") or 0) < 1:
            report.issue(label, "parsing incomplete")
            continue
        digest = await _digest(client, f"/api/v1/datasets/{_path_id(dataset)}/documents/{_path_id(doc['id'])}")
        if original.get("sha256") != digest:
            report.issue(label, "review original and confirm SHA-256", f"{library['name']} / {doc['name']} / {digest}")
            continue
        report.records.append(
            {
                **original,
                "published_version": release,
                "logical_dataset": library["name"],
                "filename": doc["name"],
                "sha256": digest,
                "dataset_id": dataset,
                "document_id": doc["id"],
            }
        )
        report.rows.append(
            (
                label,
                "verified" if key == (item.dataset_id, item.document_id) else "rebound",
                f"{library['name']} / {doc['name']}",
            )
        )
    for dataset, documents in inventories.items():
        for doc in documents:
            if (dataset, doc["id"]) not in bound:
                report.rows.append((doc["name"], "unlisted", "requires business review"))
    return report


def write_candidate(report: CatalogReport, path: Path) -> None:
    """Create a separate candidate only after all active entries match."""
    if report.blocked:
        raise ValueError("resolve review differences before writing")
    serialized = json.dumps(report.records, ensure_ascii=False, indent=2) + "\n"
    with path.open("x", encoding="utf-8") as stream:
        stream.write(serialized)


async def _run(args: argparse.Namespace, console: Console) -> int:
    base = os.environ.get("CONSULTATION_RAGFLOW_BASE_URL", "")
    token = os.environ.get("CONSULTATION_RAGFLOW_API_KEY")
    url = urlsplit(base)
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
        or not token
    ):
        raise ValueError("configure a valid RAGFlow endpoint and API credential")
    if (
        url.scheme == "http"
        and url.hostname not in {"localhost", "::1", "127.0.0.1"}
        and os.getenv("CONSULTATION_ALLOW_INSECURE_PROVIDER_HTTP", "").lower() != "true"
    ):
        raise ValueError("remote RAGFlow HTTP requires explicit deployment opt-in")
    records = json.loads(args.catalog.read_text(encoding="utf-8"))
    async with httpx.AsyncClient(
        base_url=base,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
        trust_env=False,
        follow_redirects=False,
    ) as client:
        report = await discover_catalog(client, records, args.release)
    table = Table("Source", "Result", "Details")
    for row in report.rows:
        table.add_row(*row)
    console.print(table)
    if report.blocked:
        return 2
    if args.output:
        write_candidate(report, args.output)
    counts = Counter(item["dataset_id"] for item in report.records if item["status"] == "published")
    console.print("Candidate dataset IDs", sorted(counts))
    return 0


def main() -> int:
    """Preview the catalog or write an explicitly named candidate."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", required=True, type=Path, help="reviewed records or an existing catalog")
    parser.add_argument("--release", required=True)
    parser.add_argument("--output", type=Path, help="create a new candidate (default is read-only preview)")
    args = parser.parse_args()
    console = Console(markup=False)
    try:
        return asyncio.run(_run(args, console))
    except (OSError, ValueError, TypeError, ValidationError, httpx.HTTPError) as exc:
        console.print("Catalog operation failed", type(exc).__name__, style="red")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
