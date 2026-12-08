"""Data contracts and persistence exceptions for SQLite WAL patent repository."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class JurisdictionCode(str, Enum):
    """Supported patent examination jurisdictions."""

    CNIPA = "CNIPA"
    USPTO = "USPTO"
    EPO = "EPO"
    JPO = "JPO"


class RepoError(Exception):
    """Base error raised by PatentRepository."""


class OptimisticLockError(RepoError):
    """Raised when a jurisdiction rule update supplies a stale revision."""

    def __init__(self, jurisdiction: str, expected_revision: int, actual_revision: int) -> None:
        super().__init__(
            f"Optimistic lock conflict on {jurisdiction}: "
            f"expected revision {expected_revision}, actual {actual_revision}"
        )
        self.jurisdiction = jurisdiction
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision


class IdempotencyConflictError(RepoError):
    """Raised when an idempotency key is reused with a different claim payload."""

    def __init__(self, idempotency_key: str) -> None:
        super().__init__(
            f"Idempotency key '{idempotency_key}' was already committed with different content"
        )
        self.idempotency_key = idempotency_key


@dataclass(frozen=True)
class JurisdictionRuleVersion:
    """Immutable versioned examination rules governing claim parsing and validation."""

    jurisdiction: str
    version: int
    revision: int
    allow_multi_dep_on_multi_dep: bool
    allow_forward_reference: bool
    max_nesting_depth: int
    require_antecedent_basis: bool
    max_claim_bytes: int
    updated_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "jurisdiction": self.jurisdiction,
            "version": self.version,
            "revision": self.revision,
            "allow_multi_dep_on_multi_dep": self.allow_multi_dep_on_multi_dep,
            "allow_forward_reference": self.allow_forward_reference,
            "max_nesting_depth": self.max_nesting_depth,
            "require_antecedent_basis": self.require_antecedent_basis,
            "max_claim_bytes": self.max_claim_bytes,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class JurisdictionRuleUpdate:
    """Requested mutation to a jurisdiction's active examination rule."""

    jurisdiction: str
    expected_revision: int
    allow_multi_dep_on_multi_dep: bool
    allow_forward_reference: bool = False
    max_nesting_depth: int = 6
    require_antecedent_basis: bool = True
    max_claim_bytes: int = 32768

    def __post_init__(self) -> None:
        if self.expected_revision < 1:
            raise ValueError("expected_revision must be >= 1")
        if self.max_nesting_depth < 1 or self.max_nesting_depth > 32:
            raise ValueError("max_nesting_depth must be in [1, 32]")
        if self.max_claim_bytes < 256:
            raise ValueError("max_claim_bytes must be >= 256")


@dataclass(frozen=True)
class DossierCheckpoint:
    """Persistent state of a streaming patent dossier session."""

    dossier_id: str
    jurisdiction: str
    pinned_version: int
    pinned_revision: int
    status: str
    bytes_consumed: int
    chars_emitted: int
    last_chunk_seq: int
    updated_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "dossier_id": self.dossier_id,
            "jurisdiction": self.jurisdiction,
            "pinned_version": self.pinned_version,
            "pinned_revision": self.pinned_revision,
            "status": self.status,
            "bytes_consumed": self.bytes_consumed,
            "chars_emitted": self.chars_emitted,
            "last_chunk_seq": self.last_chunk_seq,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class ClaimCommitRecord:
    """Committed claim tree payload keyed by an idempotency token."""

    idempotency_key: str
    dossier_id: str
    jurisdiction: str
    rule_version: int
    payload_hash: str
    claim_tree_json: str
    committed_at: str
    replayed: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "idempotency_key": self.idempotency_key,
            "dossier_id": self.dossier_id,
            "jurisdiction": self.jurisdiction,
            "rule_version": self.rule_version,
            "payload_hash": self.payload_hash,
            "committed_at": self.committed_at,
            "replayed": self.replayed,
        }


@dataclass(frozen=True)
class SessionInvalidationRecord:
    """Audit entry written when a jurisdiction update invalidates an active dossier."""

    dossier_id: str
    jurisdiction: str
    old_version: int
    new_version: int
    reason: str
    invalidated_at: str
