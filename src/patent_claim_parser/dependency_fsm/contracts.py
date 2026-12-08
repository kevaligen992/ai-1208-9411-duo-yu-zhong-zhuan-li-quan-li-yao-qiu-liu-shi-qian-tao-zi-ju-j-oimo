"""Data contracts for nested patent claim trees and sub-clause hierarchies."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from patent_claim_parser.offset_decoder.contracts import TextSpan


class ClaimKind(str, Enum):
    """Patent claim dependency classification."""

    INDEPENDENT = "INDEPENDENT"
    SINGLE_DEPENDENT = "SINGLE_DEPENDENT"
    MULTIPLE_DEPENDENT = "MULTIPLE_DEPENDENT"


class FsmState(str, Enum):
    """Active state of the incremental claim hierarchy state machine."""

    SEEKING_HEADER = "SEEKING_HEADER"
    IN_CLAIM = "IN_CLAIM"
    RESYNCING = "RESYNCING"
    FINALIZED = "FINALIZED"


@dataclass(frozen=True)
class SubClauseNode:
    """Nested enumerated or parenthetical sub-clause inside a patent claim."""

    label: str
    depth: int
    is_parenthetical: bool
    span: TextSpan
    text: str
    children: tuple[SubClauseNode, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "label": self.label,
            "depth": self.depth,
            "is_parenthetical": self.is_parenthetical,
            "span": self.span.to_dict(),
            "text": self.text,
            "children": [child.to_dict() for child in self.children],
        }


@dataclass(frozen=True)
class ClaimNode:
    """Parsed patent claim with exact dual offsets, references, and nested sub-clauses."""

    claim_number: int
    kind: ClaimKind
    language: str
    span: TextSpan
    header_span: TextSpan
    text: str
    referenced_claims: tuple[int, ...]
    reference_spans: tuple[TextSpan, ...]
    sub_clauses: tuple[SubClauseNode, ...]
    max_observed_depth: int
    rule_version: int
    has_terminal_punctuation: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "claim_number": self.claim_number,
            "kind": self.kind.value,
            "language": self.language,
            "span": self.span.to_dict(),
            "header_span": self.header_span.to_dict(),
            "text": self.text,
            "referenced_claims": list(self.referenced_claims),
            "reference_spans": [s.to_dict() for s in self.reference_spans],
            "sub_clauses": [sc.to_dict() for sc in self.sub_clauses],
            "max_observed_depth": self.max_observed_depth,
            "rule_version": self.rule_version,
            "has_terminal_punctuation": self.has_terminal_punctuation,
        }


@dataclass(frozen=True)
class ClaimTreeResult:
    """Complete parsed claim hierarchy built for one patent dossier."""

    dossier_id: str
    jurisdiction: str
    rule_version: int
    claims: tuple[ClaimNode, ...]
    independent_claim_numbers: tuple[int, ...]
    children_map: dict[int, tuple[int, ...]]
    max_observed_depth: int

    def to_dict(self) -> dict[str, object]:
        return {
            "dossier_id": self.dossier_id,
            "jurisdiction": self.jurisdiction,
            "rule_version": self.rule_version,
            "claims": [c.to_dict() for c in self.claims],
            "independent_claim_numbers": list(self.independent_claim_numbers),
            "children_map": {str(k): list(v) for k, v in self.children_map.items()},
            "max_observed_depth": self.max_observed_depth,
        }
