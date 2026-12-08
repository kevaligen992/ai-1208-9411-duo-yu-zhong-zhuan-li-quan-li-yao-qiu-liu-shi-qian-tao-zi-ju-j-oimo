"""Data contracts for malformed claim quarantine and stream resynchronization."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from patent_claim_parser.offset_decoder.contracts import TextSpan


class QuarantineErrorCode(str, Enum):
    """Typed fault classifications recorded in the quarantine bay."""

    INVALID_UTF8_SEQUENCE = "INVALID_UTF8_SEQUENCE"
    UNCLOSED_SUBCLAUSE = "UNCLOSED_SUBCLAUSE"
    STRAY_CLOSE_PAREN = "STRAY_CLOSE_PAREN"
    MAX_DEPTH_EXCEEDED = "MAX_DEPTH_EXCEEDED"
    MAX_CLAIM_BYTES_EXCEEDED = "MAX_CLAIM_BYTES_EXCEEDED"
    TRUNCATED_EOF_CLAIM = "TRUNCATED_EOF_CLAIM"
    GARBLED_FRAGMENT = "GARBLED_FRAGMENT"
    DUPLICATE_CLAIM_NUMBER = "DUPLICATE_CLAIM_NUMBER"
    REVERSED_RANGE = "REVERSED_RANGE"
    INVALID_RANGE = "INVALID_RANGE"
    FORWARD_REFERENCE = "FORWARD_REFERENCE"
    DANGLING_REFERENCE = "DANGLING_REFERENCE"
    CYCLIC_DEPENDENCY = "CYCLIC_DEPENDENCY"
    MULTI_DEP_CHAIN_FORBIDDEN = "MULTI_DEP_CHAIN_FORBIDDEN"
    MISSING_ANTECEDENT_BASIS = "MISSING_ANTECEDENT_BASIS"
    STALE_RULE_VERSION = "STALE_RULE_VERSION"


class QuarantineSeverity(str, Enum):
    """Severity of a quarantined claim fault."""

    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


@dataclass(frozen=True)
class QuarantineConfig:
    """Bounded retention limits for quarantined claim fragments."""

    max_records_per_dossier: int = 512
    max_excerpt_chars: int = 160

    def __post_init__(self) -> None:
        if self.max_records_per_dossier < 1:
            raise ValueError("max_records_per_dossier must be >= 1")
        if self.max_excerpt_chars < 16:
            raise ValueError("max_excerpt_chars must be >= 16")


@dataclass(frozen=True)
class QuarantineRecord:
    """Immutable record of an isolated malformed fragment or rule violation."""

    record_id: int
    dossier_id: str
    code: QuarantineErrorCode
    severity: QuarantineSeverity
    claim_number: int | None
    span: TextSpan
    excerpt: str
    detail: str
    jurisdiction: str
    rule_version: int
    resync_recovered: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "record_id": self.record_id,
            "dossier_id": self.dossier_id,
            "code": self.code.value,
            "severity": self.severity.value,
            "claim_number": self.claim_number,
            "span": self.span.to_dict(),
            "excerpt": self.excerpt,
            "detail": self.detail,
            "jurisdiction": self.jurisdiction,
            "rule_version": self.rule_version,
            "resync_recovered": self.resync_recovered,
        }


@dataclass(frozen=True)
class ResyncState:
    """Tracks stream resynchronization status after isolating a malformed claim."""

    in_resync: bool
    skipped_fragments: int
    resync_recoveries: int
    last_anchor_claim: int | None


@dataclass(frozen=True)
class QuarantineReport:
    """Aggregated quarantine findings for a dossier."""

    dossier_id: str
    total_records: int
    dropped_overflow_records: int
    counts_by_code: dict[str, int]
    resync_state: ResyncState
    records: tuple[QuarantineRecord, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "dossier_id": self.dossier_id,
            "total_records": self.total_records,
            "dropped_overflow_records": self.dropped_overflow_records,
            "counts_by_code": dict(self.counts_by_code),
            "resync_state": {
                "in_resync": self.resync_state.in_resync,
                "skipped_fragments": self.resync_state.skipped_fragments,
                "resync_recoveries": self.resync_state.resync_recoveries,
                "last_anchor_claim": self.resync_state.last_anchor_claim,
            },
            "records": [r.to_dict() for r in self.records],
        }
