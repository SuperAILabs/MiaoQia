"""evidence 的公开接口（其他子系统唯一可导入的部分）。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol, runtime_checkable, Callable

NAME = "evidence"

SNAPSHOT_CREATED = "evidence.snapshot.created.v1"
EXTRACTION_REVISED = "evidence.extraction.revised.v1"
EXTRACTION_RETRACTED = "evidence.extraction.retracted.v1"
TOPIC = "public.evidence"


@dataclass(frozen=True)
class Revision:
    """一次解析修订（GetExtraction）：快照与来源对象、解析器与领域包、质量状态与解析出的领域字段（不含公共字段）。"""

    id: str
    snapshot_ref: str
    source_id: str
    source_key: str
    observed_at: datetime
    rights_tags: tuple[str, ...]
    pack_id: str
    pack_version: str
    extractor: str
    quality_status: str
    facts: tuple[dict, ...]
    snapshot_seq: int = 0
    published_on: date | None = None
    is_effective_head: bool = False


@runtime_checkable
class SnapshotURLReader(Protocol):
    """Optional lightweight source_url lookup without loading document store bytes."""

    def snapshot_source_url(self, snapshot_ref: str, *, deadline=None) -> str | None: ...


class Extractions(Protocol):
    """解析修订的读取。修订不可变；不存在时返回 None。"""

    def revision(self, revision_ref: str) -> Revision | None: ...


@dataclass(frozen=True)
class ResolvedEvidence:
    id: str
    display_level: str
    snapshot_ref: str | None = None
    source_id: str | None = None
    source_key: str | None = None
    observed_at: datetime | None = None
    locator: dict | None = None
    snippet: str | None = None
    context: str | None = None
    derivation: dict | None = None
    source_url: str | None = None
    record_key: str | None = None
    record_value: str | None = None


@dataclass(frozen=True)
class SnapshotRead:
    """Full-access owner read with verified raw and normalized object hashes."""
    id: str
    source_id: str
    source_key: str
    rights_tags: tuple[str, ...]
    raw_sha256: str
    raw: bytes
    document: dict


class EvidenceResolver(Protocol):
    def resolve(self, evidence_ref: str) -> ResolvedEvidence | None: ...

    def snapshot(self, snapshot_ref: str) -> SnapshotRead | None: ...


class Enrichments(Protocol):
    """已验证不可变结果的读取；无权返回None，完整性错误拒绝，当前权限每次重验。"""
    def require_full(self, rights_tags: list[str]) -> None: ...

    def get(self, run_key: str) -> dict | None: ...

    def requirements(self, run_key: str) -> Closure: ...

    def require_full_requirements(self, closure: Closure) -> None: ...


@dataclass(frozen=True)
class Recipe:
    """部署单元明确装配的单字段recipe；输出重建函数不接收调用方补丁。"""
    id: str
    path: str
    transform_id: str
    reference: dict
    content: dict
    transform: Callable
    outputs: Callable
    test_recipe: bool = False


from .provenance import Closure, ReferenceInput, Unbound, ProvenanceIntegrityError


class SourceRequirements(Protocol):
    """Metadata-only owner proof; immutable references resolve current approved binding."""
    def snapshot(self, snapshot_ref: str) -> Closure: ...
    def revision(self, revision_ref: str, snapshot_ref: str) -> Closure: ...
    def evidence(self, evidence_ref: str) -> Closure: ...
    def reference(self, name: str, version: str) -> Closure: ...
    def recorded(self, kind: str, key: str) -> Closure: ...
    def resolve(self, closure: Closure) -> tuple: ...
