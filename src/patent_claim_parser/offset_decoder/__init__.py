"""Incremental UTF-8 and BOM decoder tracking exact dual byte and codepoint offsets."""

from patent_claim_parser.offset_decoder.contracts import (
    DecodeAnomaly,
    DecodeAnomalyCode,
    DecodedChar,
    DecoderSnapshot,
    DecodeStepResult,
    TextSpan,
)
from patent_claim_parser.offset_decoder.service import IncrementalOffsetDecoder

__all__ = [
    "DecodeAnomaly",
    "DecodeAnomalyCode",
    "DecodedChar",
    "DecoderSnapshot",
    "DecodeStepResult",
    "IncrementalOffsetDecoder",
    "TextSpan",
]
