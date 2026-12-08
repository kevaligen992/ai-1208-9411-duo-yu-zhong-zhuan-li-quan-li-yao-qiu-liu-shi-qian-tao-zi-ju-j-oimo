"""Data contracts for incremental multilingual patent clause scanning."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from patent_claim_parser.offset_decoder.contracts import TextSpan


class TokenKind(str, Enum):
    """Typed lexical tokens emitted by IncrementalClauseScanner."""

    CLAIM_HEADER = "CLAIM_HEADER"
    REF_PHRASE = "REF_PHRASE"
    SUBCLAUSE_MARKER = "SUBCLAUSE_MARKER"
    PAREN_OPEN = "PAREN_OPEN"
    PAREN_CLOSE = "PAREN_CLOSE"
    SEMICOLON = "SEMICOLON"
    PERIOD_END = "PERIOD_END"
    QUOTED_TERM = "QUOTED_TERM"
    TEXT_SEGMENT = "TEXT_SEGMENT"
    NEWLINE = "NEWLINE"
    REPLACEMENT_CHAR = "REPLACEMENT_CHAR"
    EOF = "EOF"


@dataclass(frozen=True)
class ReferenceTarget:
    """Parsed claim dependency reference targets extracted from a REF_PHRASE token."""

    claim_numbers: tuple[int, ...]
    is_multiple: bool
    is_range: bool
    language: str


@dataclass(frozen=True)
class ScannerConfig:
    """Bounded memory configuration for incremental scanning."""

    max_line_chars: int = 8192
    max_quote_chars: int = 2048

    def __post_init__(self) -> None:
        if self.max_line_chars < 64:
            raise ValueError("max_line_chars must be >= 64")
        if self.max_quote_chars < 16:
            raise ValueError("max_quote_chars must be >= 16")


@dataclass(frozen=True)
class ClauseToken:
    """Lexical token with exact dual byte/codepoint span and structured metadata."""

    kind: TokenKind
    lexeme: str
    span: TextSpan
    claim_number: int | None = None
    language: str = ""
    marker_label: str = ""
    marker_rank: int = 0
    reference: ReferenceTarget | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "kind": self.kind.value,
            "lexeme": self.lexeme,
            "span": self.span.to_dict(),
        }
        if self.claim_number is not None:
            data["claim_number"] = self.claim_number
        if self.language:
            data["language"] = self.language
        if self.marker_label:
            data["marker_label"] = self.marker_label
            data["marker_rank"] = self.marker_rank
        if self.reference is not None:
            data["reference"] = {
                "claim_numbers": list(self.reference.claim_numbers),
                "is_multiple": self.reference.is_multiple,
                "is_range": self.reference.is_range,
                "language": self.reference.language,
            }
        return data


@dataclass(frozen=True)
class ScannerSnapshot:
    """Serializable state summary of IncrementalClauseScanner."""

    buffered_chars: int
    tokens_emitted: int
    lines_scanned: int
    eof_emitted: bool
