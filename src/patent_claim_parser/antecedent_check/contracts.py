"""Data contracts for patent claim antecedent basis and dependency graph validation."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from patent_claim_parser.dependency_fsm.contracts import ClaimNode


class EmitPolicy(str, Enum):
    """Controls whether claims are emitted incrementally or buffered until full-set validation."""

    EARLY_EMIT = "EARLY_EMIT"
    FULL_CLAIM_SET = "FULL_CLAIM_SET"


class ValidationFindingCode(str, Enum):
    """Typed diagnostic codes produced by AntecedentValidator."""

    FORWARD_REFERENCE = "FORWARD_REFERENCE"
    DANGLING_REFERENCE = "DANGLING_REFERENCE"
    CYCLIC_DEPENDENCY = "CYCLIC_DEPENDENCY"
    MULTI_DEP_CHAIN_FORBIDDEN = "MULTI_DEP_CHAIN_FORBIDDEN"
    MISSING_ANTECEDENT_BASIS = "MISSING_ANTECEDENT_BASIS"
    STALE_RULE_VERSION = "STALE_RULE_VERSION"


@dataclass(frozen=True)
class ValidationFinding:
    """Single validation violation associated with a specific claim."""

    claim_number: int
    code: ValidationFindingCode
    detail: str
    referenced_claim: int | None = None
    missing_term: str = ""
    boundary_revision: int = 0

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "claim_number": self.claim_number,
            "code": self.code.value,
            "detail": self.detail,
        }
        if self.referenced_claim is not None:
            data["referenced_claim"] = self.referenced_claim
        if self.missing_term:
            data["missing_term"] = self.missing_term
        if self.boundary_revision:
            data["boundary_revision"] = self.boundary_revision
        return data


@dataclass(frozen=True)
class ValidationRetraction:
    """A reference conclusion withdrawn because a later text overturned its boundary."""

    boundary_revision: int
    claim_number: int
    merged_into_claim: int
    reason: str
    withdrawn_referenced_claims: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "boundary_revision": self.boundary_revision,
            "claim_number": self.claim_number,
            "merged_into_claim": self.merged_into_claim,
            "reason": self.reason,
            "withdrawn_referenced_claims": list(self.withdrawn_referenced_claims),
        }


@dataclass(frozen=True)
class EarlyEmitStep:
    """Result returned when submitting one newly parsed claim to AntecedentValidator."""

    policy: EmitPolicy
    newly_emitted: tuple[ClaimNode, ...]
    findings: tuple[ValidationFinding, ...]
    buffered_count: int


@dataclass(frozen=True)
class ValidationReport:
    """Final validation report for an entire patent claim set."""

    dossier_id: str
    jurisdiction: str
    rule_version: int
    policy: EmitPolicy
    is_valid: bool
    emitted_claim_numbers: tuple[int, ...]
    findings: tuple[ValidationFinding, ...]
    dependency_order: tuple[int, ...]
    retractions: tuple[ValidationRetraction, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "dossier_id": self.dossier_id,
            "jurisdiction": self.jurisdiction,
            "rule_version": self.rule_version,
            "policy": self.policy.value,
            "is_valid": self.is_valid,
            "emitted_claim_numbers": list(self.emitted_claim_numbers),
            "findings": [f.to_dict() for f in self.findings],
            "dependency_order": list(self.dependency_order),
            "retractions": [r.to_dict() for r in self.retractions],
        }
