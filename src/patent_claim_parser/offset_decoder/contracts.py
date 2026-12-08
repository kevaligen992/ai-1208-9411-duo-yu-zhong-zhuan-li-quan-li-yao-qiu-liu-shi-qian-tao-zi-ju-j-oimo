"""Data contracts for incremental UTF-8 decoding with dual byte and codepoint offsets."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class DecodeAnomalyCode(str, Enum):
    """Typed errors recorded when malformed UTF-8 byte sequences appear."""

    INVALID_LEAD_BYTE = "INVALID_LEAD_BYTE"
    UNEXPECTED_CONTINUATION = "UNEXPECTED_CONTINUATION"
    TRUNCATED_MULTIBYTE = "TRUNCATED_MULTIBYTE"
    OVERLONG_ENCODING = "OVERLONG_ENCODING"
    SURROGATE_CODEPOINT = "SURROGATE_CODEPOINT"
    OUT_OF_RANGE_CODEPOINT = "OUT_OF_RANGE_CODEPOINT"


@dataclass(frozen=True)
class TextSpan:
    """Exact dual byte and Unicode codepoint interval [start, end)."""

    byte_start: int
    byte_end: int
    char_start: int
    char_end: int

    def __post_init__(self) -> None:
        if self.byte_start < 0 or self.byte_end < self.byte_start:
            raise ValueError(f"Invalid byte span: [{self.byte_start}, {self.byte_end})")
        if self.char_start < 0 or self.char_end < self.char_start:
            raise ValueError(f"Invalid char span: [{self.char_start}, {self.char_end})")

    def merge(self, other: TextSpan) -> TextSpan:
        """Return the minimal enclosing span covering self and other."""
        return TextSpan(
            byte_start=min(self.byte_start, other.byte_start),
            byte_end=max(self.byte_end, other.byte_end),
            char_start=min(self.char_start, other.char_start),
            char_end=max(self.char_end, other.char_end),
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_start": self.char_start,
            "char_end": self.char_end,
        }


@dataclass(frozen=True)
class DecodedChar:
    """Single decoded Unicode codepoint with exact source offsets."""

    char: str
    byte_start: int
    byte_end: int
    char_index: int
    is_combining: bool = False
    is_replacement: bool = False

    @property
    def span(self) -> TextSpan:
        return TextSpan(
            byte_start=self.byte_start,
            byte_end=self.byte_end,
            char_start=self.char_index,
            char_end=self.char_index + 1,
        )


@dataclass(frozen=True)
class DecodeAnomaly:
    """Malformed byte sequence isolated during incremental UTF-8 decoding."""

    code: DecodeAnomalyCode
    byte_start: int
    byte_end: int
    char_index: int
    raw_hex: str
    detail: str

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code.value,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_index": self.char_index,
            "raw_hex": self.raw_hex,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class DecodeStepResult:
    """Output emitted from feeding one byte chunk or EOF flush."""

    chars: tuple[DecodedChar, ...]
    anomalies: tuple[DecodeAnomaly, ...]
    bom_stripped: bool


@dataclass(frozen=True)
class DecoderSnapshot:
    """Serializable checkpoint of incremental decoder state."""

    total_bytes_consumed: int
    total_chars_emitted: int
    bom_detected: bool
    bom_resolved: bool
    pending_hex: str
    anomaly_count: int
