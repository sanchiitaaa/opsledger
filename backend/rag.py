"""Section-level BM25 policy retrieval with bidirectional supersession expansion."""

from __future__ import annotations

import re
from collections import defaultdict, deque
from collections.abc import Iterable
from pathlib import Path
from typing import Literal

from rank_bm25 import BM25Okapi

from backend.models import AppliedRule, StrictModel

ChunkStatus = Literal["current", "partly_superseded", "superseded"]

_HEADING_RE = re.compile(r"^##\s+Section\s+(\d+\.\d+)\s*-\s*(.+?)\s*$", re.MULTILINE)
_SUPERSEDES_LINE_RE = re.compile(r"^supersedes:\s*(.+?)\s*$", re.IGNORECASE)
_SUPERSEDES_ITEM_RE = re.compile(r"^([A-Za-z0-9_.-]+#\d+\.\d+)(\s*\(partial\))?$", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")


class PolicyChunk(StrictModel):
    """Single section-level policy chunk with supersession metadata."""

    chunk_id: str
    doc: str
    section: str
    title: str
    effective_date: str
    supersedes: list[str]
    superseded_by: list[str]
    status: ChunkStatus
    text: str


class RetrievedChunk(StrictModel):
    """BM25 retrieval hit or supersession-expanded chunk."""

    chunk: PolicyChunk
    score: float
    expanded_from: str | None = None


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _parse_front_matter(raw: str, filename: str) -> tuple[dict[str, str], str]:
    """Parse minimal YAML front matter (doc, effective_date)."""
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError(f"Policy file '{filename}' is missing YAML front matter.")
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise ValueError(f"Policy file '{filename}' has unterminated YAML front matter.")

    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        meta[key.strip()] = value.strip()

    if "doc" not in meta or "effective_date" not in meta:
        raise ValueError(
            f"Policy file '{filename}' front matter must include 'doc' and 'effective_date'."
        )
    body = "\n".join(lines[end_idx + 1 :])
    return meta, body


def _parse_policy_file(path: Path) -> list[tuple[PolicyChunk, list[tuple[str, bool]]]]:
    raw = path.read_text(encoding="utf-8")
    meta, body = _parse_front_matter(raw, path.name)
    doc = meta["doc"]
    effective_date = meta["effective_date"]
    if doc != path.name:
        raise ValueError(f"Policy front matter doc '{doc}' does not match filename '{path.name}'.")

    matches = list(_HEADING_RE.finditer(body))
    if not matches:
        raise ValueError(f"Policy file '{path.name}' contains no '## Section X.Y - Title' headings.")

    parsed: list[tuple[PolicyChunk, list[tuple[str, bool]]]] = []
    for i, match in enumerate(matches):
        section = match.group(1)
        title = match.group(2).strip()
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        section_body = body[start:end].strip()

        supersedes_links: list[tuple[str, bool]] = []
        content_lines: list[str] = []
        for line in section_body.splitlines():
            sup_match = _SUPERSEDES_LINE_RE.match(line.strip())
            if sup_match:
                for raw_item in sup_match.group(1).split(","):
                    item = raw_item.strip()
                    if not item:
                        continue
                    item_match = _SUPERSEDES_ITEM_RE.match(item)
                    if not item_match:
                        raise ValueError(
                            f"Invalid supersedes entry '{item}' in {doc}#{section}."
                        )
                    supersedes_links.append(
                        (item_match.group(1), item_match.group(2) is not None)
                    )
                continue
            content_lines.append(line)

        text = "\n".join(content_lines).strip()
        chunk = PolicyChunk(
            chunk_id=f"{doc}#{section}",
            doc=doc,
            section=section,
            title=title,
            effective_date=effective_date,
            supersedes=[target for target, _is_partial in supersedes_links],
            superseded_by=[],
            status="current",
            text=text,
        )
        parsed.append((chunk, supersedes_links))
    return parsed


class PolicyIndex:
    """BM25 index over section-level policy chunks with supersession graph expansion."""

    def __init__(self, policies_dir: Path) -> None:
        self.policies_dir = Path(policies_dir)
        if not self.policies_dir.exists():
            raise RuntimeError(f"Policies directory '{self.policies_dir}' does not exist.")

        files = sorted(self.policies_dir.glob("*.md"))
        if not files:
            raise RuntimeError(f"No policy markdown files found in '{self.policies_dir}'.")

        raw_chunks: list[tuple[PolicyChunk, list[tuple[str, bool]]]] = []
        for path in files:
            raw_chunks.extend(_parse_policy_file(path))

        ids = [chunk.chunk_id for chunk, _ in raw_chunks]
        if len(ids) != len(set(ids)):
            raise RuntimeError("Duplicate policy chunk IDs detected while indexing policies/.")
        valid_ids = set(ids)

        full_superseded_by: dict[str, set[str]] = defaultdict(set)
        partial_superseded_by: dict[str, set[str]] = defaultdict(set)
        self._neighbors: dict[str, set[str]] = defaultdict(set)

        for chunk, links in raw_chunks:
            for target_id, is_partial in links:
                if target_id not in valid_ids:
                    raise RuntimeError(
                        f"Policy {chunk.chunk_id} declares supersedes target '{target_id}' "
                        "which does not exist."
                    )
                self._neighbors[chunk.chunk_id].add(target_id)
                self._neighbors[target_id].add(chunk.chunk_id)
                if is_partial:
                    partial_superseded_by[target_id].add(chunk.chunk_id)
                else:
                    full_superseded_by[target_id].add(chunk.chunk_id)

        self.chunks: list[PolicyChunk] = []
        self.chunks_by_id: dict[str, PolicyChunk] = {}
        for chunk, _ in raw_chunks:
            full_list = sorted(full_superseded_by[chunk.chunk_id])
            partial_list = sorted(partial_superseded_by[chunk.chunk_id])
            superseded_by = sorted(set(full_list) | set(partial_list))
            if full_list:
                status: ChunkStatus = "superseded"
            elif partial_list:
                status = "partly_superseded"
            else:
                status = "current"

            finalized = chunk.model_copy(
                update={"superseded_by": superseded_by, "status": status}
            )
            self.chunks.append(finalized)
            self.chunks_by_id[finalized.chunk_id] = finalized

        self._corpus_tokens = [
            _tokenize(f"{c.doc} {c.section} {c.title} {c.text}") for c in self.chunks
        ]
        self._bm25 = BM25Okapi(self._corpus_tokens)

    def validate_rule_citations(self, required_citations: Iterable[tuple[str, str, str]]) -> None:
        """Fail loudly if any engine rule-to-citation entry points to a missing section."""
        missing: list[str] = []
        for rule_id, doc, section in required_citations:
            chunk_id = f"{doc}#{section}"
            if chunk_id not in self.chunks_by_id:
                missing.append(f"{rule_id} -> {chunk_id}")
        if missing:
            raise RuntimeError(
                "Engine rule-to-citation map references missing policy sections: "
                + ", ".join(missing)
            )

    def get_chunk(self, doc: str, section: str) -> PolicyChunk | None:
        """Fetch a policy chunk by doc filename and section number."""
        return self.chunks_by_id.get(f"{doc}#{section}")

    def search(self, query: str, top_k: int = 5) -> list[RetrievedChunk]:
        """Run BM25 retrieval (top_k) and expand along supersession links in both directions."""
        query_tokens = _tokenize(query)
        if not query_tokens:
            return []

        raw_scores = self._bm25.get_scores(query_tokens)
        score_by_id = {
            chunk.chunk_id: round(float(score), 4)
            for chunk, score in zip(self.chunks, raw_scores, strict=True)
        }
        ranked = sorted(
            ((chunk, score_by_id[chunk.chunk_id]) for chunk in self.chunks),
            key=lambda pair: pair[1],
            reverse=True,
        )
        direct_hits = [(chunk, score) for chunk, score in ranked[:top_k] if score > 0.0]
        if not direct_hits:
            return []

        results: list[RetrievedChunk] = []
        seen: set[str] = set()
        queue: deque[tuple[str, str]] = deque()

        for chunk, score in direct_hits:
            seen.add(chunk.chunk_id)
            results.append(RetrievedChunk(chunk=chunk, score=score, expanded_from=None))
            for neighbor_id in sorted(self._neighbors[chunk.chunk_id]):
                if neighbor_id not in seen:
                    queue.append((neighbor_id, chunk.chunk_id))

        while queue:
            neighbor_id, source_id = queue.popleft()
            if neighbor_id in seen:
                continue
            seen.add(neighbor_id)
            neighbor_chunk = self.chunks_by_id[neighbor_id]
            results.append(
                RetrievedChunk(
                    chunk=neighbor_chunk,
                    score=score_by_id[neighbor_id],
                    expanded_from=source_id,
                )
            )
            for next_id in sorted(self._neighbors[neighbor_id]):
                if next_id not in seen:
                    queue.append((next_id, neighbor_id))

        return results

    def supersession_notes_for_rules(self, applied_rules: list[AppliedRule]) -> list[str]:
        """Describe older rules replaced by any of the supplied applied rules."""
        notes: list[str] = []
        seen_pairs: set[tuple[str, str]] = set()
        for rule in applied_rules:
            chunk = self.get_chunk(rule.doc, rule.section)
            if chunk is None or not chunk.supersedes:
                continue
            for old_id in chunk.supersedes:
                pair = (chunk.chunk_id, old_id)
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                old_chunk = self.chunks_by_id.get(old_id)
                if old_chunk is None:
                    continue
                qualifier = (
                    "partly replaced" if old_chunk.status == "partly_superseded" else "replaced"
                )
                notes.append(
                    f"[{chunk.doc} §{chunk.section}] {qualifier} "
                    f"[{old_chunk.doc} §{old_chunk.section}] ({old_chunk.title})."
                )
        return notes
