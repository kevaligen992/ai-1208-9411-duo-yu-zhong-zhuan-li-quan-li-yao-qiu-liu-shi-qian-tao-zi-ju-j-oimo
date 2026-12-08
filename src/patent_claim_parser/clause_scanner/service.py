"""Chunk-invariant incremental multilingual patent claim clause scanner."""

from __future__ import annotations

import re
from typing import Sequence

from patent_claim_parser.clause_scanner.contracts import (
    ClauseToken,
    RangeReference,
    ReferenceTarget,
    ScannerConfig,
    ScannerSnapshot,
    TokenKind,
)
from patent_claim_parser.offset_decoder.contracts import DecodedChar, TextSpan

_CLAIM_HEADER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ja", re.compile(r"^[ \t]*請求項\s*(\d+)\s*[\.\、\：:]?[ \t]*")),
    ("zh", re.compile(r"^[ \t]*(?:权利要求|權利要求)\s*(\d+)\s*[\.\、\：:]?[ \t]*")),
    ("de", re.compile(r"^[ \t]*(?:Anspruch|ANSPRUCH)\s+(\d+)\s*[\.\:]?[ \t]*")),
    ("en", re.compile(r"^[ \t]*(?:Claim|CLAIM|claim)\s+(\d+)\s*[\.\:]?[ \t]*")),
    ("generic", re.compile(r"^[ \t]*(\d+)\s*[\.\、\)][ \t]*")),
)

_REF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "zh",
        re.compile(
            r"(?:如|根据|依据|按照)?(?:权利要求|权利请求|權利要求)\s*"
            r"(\d+(?:\s*(?:[至到\-~〜,，、]|或|和|及|与)\s*\d+)*)"
            r"(?:中?(?:任一项|任意一项|任何一项)?所述)?"
        ),
    ),
    (
        "ja",
        re.compile(
            r"請求項\s*"
            r"(\d+(?:\s*(?:[〜~\-－,，、]|または|又は|から|もしくは|および|及び)\s*\d+)*)"
            r"(?:の?(?:いずれか[一1]項)?に記載)?"
        ),
    ),
    (
        "de",
        re.compile(
            r"(?:nach|gemäß)\s+(?:einem\s+der\s+)?Anspr(?:uch|üche|üchen)\s+"
            r"(\d+(?:\s*(?:,|oder|und|bis|\-)\s*\d+)*)",
            re.IGNORECASE,
        ),
    ),
    (
        "en",
        re.compile(
            r"(?:according\s+to|as\s+claimed\s+in|as\s+defined\s+in|as\s+recited\s+in|of)\s+"
            r"(?:any\s+(?:one\s+)?of\s+)?claims?\s+"
            r"(\d+(?:\s*(?:,|or|and|to|\-)\s*\d+)*)",
            re.IGNORECASE,
        ),
    ),
)

_SUBCLAUSE_MARKER_RE = re.compile(
    r"^(?:\(|（)(i{1,3}|iv|vi{0,3}|ix|x|[a-z]|\d{1,2}|[一二三四五六七八九十]|[アイウエオ])(?:\)|）)"
)

_ROMAN_MARKERS = frozenset({"i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x"})
_RANGE_SEP_RE = re.compile(
    r"(\d+)\s*((?:to|bis|至|到|から|[〜~\-－]))\s*(\d+)",
    re.IGNORECASE,
)
# A forward range wider than this is still preserved as a complete RangeReference
# descriptor; only its expanded integer list is bounded to protect RAM.
_MAX_RANGE_EXPANSION = 100_000
_QUOTE_PAIRS = {'"': '"', "“": "”", "「": "」"}


def _span_from_chars(chars: Sequence[DecodedChar], start: int, end: int) -> TextSpan:
    first = chars[start]
    last = chars[end - 1]
    return TextSpan(
        byte_start=first.byte_start,
        byte_end=last.byte_end,
        char_start=first.char_index,
        char_end=last.char_index + 1,
    )


def _parse_reference_numbers(expr: str, language: str) -> ReferenceTarget:
    numbers: list[int] = []
    seen: set[int] = set()
    is_range = False
    ranges: list[RangeReference] = []

    def _add(num: int) -> None:
        if num > 0 and num not in seen:
            seen.add(num)
            numbers.append(num)

    for m in _RANGE_SEP_RE.finditer(expr):
        lo = int(m.group(1))
        separator = m.group(2) or ""
        hi = int(m.group(3))
        is_range = True
        reversed_range = lo > hi
        ranges.append(
            RangeReference(
                start=lo,
                end=hi,
                separator=separator,
                reversed=reversed_range,
            )
        )
        if reversed_range:
            # A reversed (start > end) range is malformed: keep both endpoints for
            # locatability; the FSM isolates the owning claim instead of expanding it.
            _add(lo)
            _add(hi)
        elif hi - lo <= _MAX_RANGE_EXPANSION:
            # Long forward ranges are preserved complete: every member is retained.
            for val in range(lo, hi + 1):
                _add(val)
        else:
            _add(lo)
            _add(hi)
    remaining = _RANGE_SEP_RE.sub(" ", expr)
    for num_str in re.findall(r"\d+", remaining):
        _add(int(num_str))

    return ReferenceTarget(
        claim_numbers=tuple(numbers),
        is_multiple=(len(numbers) > 1 or is_range),
        is_range=is_range,
        language=language,
        ranges=tuple(ranges),
    )


def _classify_marker_rank(label: str) -> int:
    if label in _ROMAN_MARKERS and len(label) >= 2:
        return 2
    if label == "i":
        return 2
    if label.isdigit():
        return 2
    return 1


class IncrementalClauseScanner:
    """Streams DecodedChar items and produces chunk-invariant ClauseToken sequences."""

    def __init__(self, config: ScannerConfig | None = None) -> None:
        self._config = config or ScannerConfig()
        self._line_buf: list[DecodedChar] = []
        self._at_line_start = True
        self._tokens_emitted = 0
        self._lines_scanned = 0
        self._eof_emitted = False

    def snapshot(self) -> ScannerSnapshot:
        return ScannerSnapshot(
            buffered_chars=len(self._line_buf),
            tokens_emitted=self._tokens_emitted,
            lines_scanned=self._lines_scanned,
            eof_emitted=self._eof_emitted,
        )

    def feed(
        self,
        chars: Sequence[DecodedChar],
        is_eof: bool = False,
    ) -> list[ClauseToken]:
        """Consume decoded characters and emit tokens on deterministic line/cap boundaries."""
        tokens: list[ClauseToken] = []
        for dch in chars:
            if dch.char == "\r":
                continue
            self._line_buf.append(dch)
            if dch.char == "\n":
                line_items = self._line_buf[:-1]
                nl_item = self._line_buf[-1]
                self._line_buf = []
                if line_items:
                    self._scan_segment(line_items, self._at_line_start, tokens)
                tokens.append(
                    ClauseToken(
                        kind=TokenKind.NEWLINE,
                        lexeme="\n",
                        span=nl_item.span,
                    )
                )
                self._at_line_start = True
                self._lines_scanned += 1
            elif len(self._line_buf) >= self._config.max_line_chars:
                # Deterministic flush at fixed cap keeps RAM O(1) and preserves split invariance.
                segment = self._line_buf
                self._line_buf = []
                self._scan_segment(segment, self._at_line_start, tokens)
                self._at_line_start = False

        if is_eof and not self._eof_emitted:
            if self._line_buf:
                segment = self._line_buf
                self._line_buf = []
                self._scan_segment(segment, self._at_line_start, tokens)
                self._at_line_start = False
            eof_byte = tokens[-1].span.byte_end if tokens else 0
            eof_char = tokens[-1].span.char_end if tokens else 0
            tokens.append(
                ClauseToken(
                    kind=TokenKind.EOF,
                    lexeme="",
                    span=TextSpan(eof_byte, eof_byte, eof_char, eof_char),
                )
            )
            self._eof_emitted = True

        self._tokens_emitted += len(tokens)
        return tokens

    def _scan_segment(
        self,
        chars: list[DecodedChar],
        allow_header: bool,
        out: list[ClauseToken],
    ) -> None:
        text = "".join(c.char for c in chars)
        pos = 0
        length = len(chars)

        if allow_header:
            for lang, pat in _CLAIM_HEADER_PATTERNS:
                m = pat.match(text)
                if m is not None:
                    end = m.end()
                    header_start = 0
                    while header_start < end and text[header_start] in (" ", "\t"):
                        header_start += 1
                    header_end = end
                    while header_end > header_start and text[header_end - 1] in (" ", "\t"):
                        header_end -= 1
                    if header_end > header_start:
                        out.append(
                            ClauseToken(
                                kind=TokenKind.CLAIM_HEADER,
                                lexeme=text[header_start:header_end],
                                span=_span_from_chars(chars, header_start, header_end),
                                claim_number=int(m.group(1)),
                                language=lang,
                            )
                        )
                    pos = end
                    break

        text_start: int | None = None

        def _flush_text(up_to: int) -> None:
            nonlocal text_start
            if text_start is not None and up_to > text_start:
                out.append(
                    ClauseToken(
                        kind=TokenKind.TEXT_SEGMENT,
                        lexeme=text[text_start:up_to],
                        span=_span_from_chars(chars, text_start, up_to),
                    )
                )
            text_start = None

        while pos < length:
            dch = chars[pos]
            ch = dch.char

            if dch.is_replacement:
                _flush_text(pos)
                out.append(
                    ClauseToken(
                        kind=TokenKind.REPLACEMENT_CHAR,
                        lexeme=ch,
                        span=dch.span,
                    )
                )
                pos += 1
                continue

            if ch in _QUOTE_PAIRS:
                closing = _QUOTE_PAIRS[ch]
                q_end = self._scan_quote_end(text, pos, closing)
                if q_end is not None:
                    _flush_text(pos)
                    out.append(
                        ClauseToken(
                            kind=TokenKind.QUOTED_TERM,
                            lexeme=text[pos:q_end],
                            span=_span_from_chars(chars, pos, q_end),
                        )
                    )
                    pos = q_end
                    continue

            ref_match = self._match_reference_at(text, pos)
            if ref_match is not None:
                lang, end_pos, target = ref_match
                _flush_text(pos)
                out.append(
                    ClauseToken(
                        kind=TokenKind.REF_PHRASE,
                        lexeme=text[pos:end_pos],
                        span=_span_from_chars(chars, pos, end_pos),
                        language=lang,
                        reference=target,
                    )
                )
                pos = end_pos
                continue

            if ch in ("(", "（"):
                m = _SUBCLAUSE_MARKER_RE.match(text[pos:])
                if m is not None:
                    label = m.group(1)
                    end_pos = pos + m.end()
                    _flush_text(pos)
                    out.append(
                        ClauseToken(
                            kind=TokenKind.SUBCLAUSE_MARKER,
                            lexeme=text[pos:end_pos],
                            span=_span_from_chars(chars, pos, end_pos),
                            marker_label=label,
                            marker_rank=_classify_marker_rank(label),
                        )
                    )
                    pos = end_pos
                    continue
                _flush_text(pos)
                out.append(
                    ClauseToken(
                        kind=TokenKind.PAREN_OPEN,
                        lexeme=ch,
                        span=dch.span,
                    )
                )
                pos += 1
                continue

            if ch in (")", "）"):
                _flush_text(pos)
                out.append(
                    ClauseToken(
                        kind=TokenKind.PAREN_CLOSE,
                        lexeme=ch,
                        span=dch.span,
                    )
                )
                pos += 1
                continue

            if ch in (";", "；"):
                _flush_text(pos)
                out.append(
                    ClauseToken(
                        kind=TokenKind.SEMICOLON,
                        lexeme=ch,
                        span=dch.span,
                    )
                )
                pos += 1
                continue

            if ch in (".", "。"):
                is_decimal = (
                    ch == "."
                    and pos > 0
                    and pos + 1 < length
                    and text[pos - 1].isdigit()
                    and text[pos + 1].isdigit()
                )
                if not is_decimal:
                    _flush_text(pos)
                    out.append(
                        ClauseToken(
                            kind=TokenKind.PERIOD_END,
                            lexeme=ch,
                            span=dch.span,
                        )
                    )
                    pos += 1
                    continue

            if text_start is None:
                text_start = pos
            pos += 1

        _flush_text(length)

    def _scan_quote_end(self, text: str, start: int, closing: str) -> int | None:
        limit = min(len(text), start + self._config.max_quote_chars)
        i = start + 1
        while i < limit:
            ch = text[i]
            if ch == "\\" and closing == '"' and i + 1 < limit:
                i += 2
                continue
            if ch == closing:
                return i + 1
            i += 1
        return None

    @staticmethod
    def _match_reference_at(
        text: str,
        pos: int,
    ) -> tuple[str, int, ReferenceTarget] | None:
        ch = text[pos]
        if ch not in ("如", "根", "依", "按", "权", "權", "請", "n", "N", "g", "G", "a", "A", "o", "O"):
            return None
        for lang, pat in _REF_PATTERNS:
            m = pat.match(text, pos)
            if m is not None:
                target = _parse_reference_numbers(m.group(1), lang)
                if target.claim_numbers:
                    return lang, m.end(), target
        return None
