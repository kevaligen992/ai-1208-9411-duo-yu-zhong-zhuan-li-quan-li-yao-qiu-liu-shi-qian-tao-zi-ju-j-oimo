"""Unit tests for chunk-invariant multilingual patent clause scanner."""

from __future__ import annotations

import unittest

from patent_claim_parser.clause_scanner import (
    IncrementalClauseScanner,
    ScannerConfig,
    TokenKind,
)
from patent_claim_parser.offset_decoder import IncrementalOffsetDecoder


def _scan_with_step(raw: bytes, step_size: int) -> list:
    dec = IncrementalOffsetDecoder(strip_leading_bom=True)
    scanner = IncrementalClauseScanner()
    tokens = []
    for i in range(0, len(raw), step_size):
        chunk = raw[i : i + step_size]
        is_last = (i + step_size) >= len(raw)
        step = dec.feed(chunk, is_eof=is_last)
        tokens.extend(scanner.feed(step.chars, is_eof=is_last))
    return tokens


class TestClauseScanner(unittest.TestCase):
    def test_multilingual_headers_and_reference_phrases(self) -> None:
        text = (
            "1. 一种装置。\n"
            "2. 如权利要求1或3所述的装置。\n"
            "Claim 3. Apparatus according to claims 1 to 3.\n"
            "請求項4 請求項1または2に記載の装置。\n"
            "Anspruch 5. Gerät nach Anspruch 1 bis 3.\n"
        )
        raw = text.encode("utf-8")
        tokens = _scan_with_step(raw, len(raw))
        headers = [t for t in tokens if t.kind == TokenKind.CLAIM_HEADER]
        self.assertEqual([h.claim_number for h in headers], [1, 2, 3, 4, 5])

        refs = [t for t in tokens if t.kind == TokenKind.REF_PHRASE]
        self.assertEqual(len(refs), 4)
        self.assertEqual(refs[0].reference.claim_numbers, (1, 3))
        self.assertEqual(refs[1].reference.claim_numbers, (1, 2, 3))
        self.assertEqual(refs[2].reference.claim_numbers, (1, 2))
        self.assertEqual(refs[3].reference.claim_numbers, (1, 2, 3))

    def test_one_byte_vs_whole_token_equivalence_with_exact_offsets(self) -> None:
        text = (
            "1. 一种装置，包括：(a) 外壳和(i) 微通道板；(b) 传感器。\n"
            "2. 如权利要求1所述的装置，其特征在于，\"带(假括号; )的\"结构。\n"
        )
        raw = b"\xef\xbb\xbf" + text.encode("utf-8")
        whole = _scan_with_step(raw, len(raw))
        one_byte = _scan_with_step(raw, 1)
        seven_byte = _scan_with_step(raw, 7)

        self.assertEqual([t.to_dict() for t in whole], [t.to_dict() for t in one_byte])
        self.assertEqual([t.to_dict() for t in whole], [t.to_dict() for t in seven_byte])

        for tok in whole:
            if tok.kind == TokenKind.EOF:
                continue
            self.assertEqual(
                raw[tok.span.byte_start : tok.span.byte_end].decode("utf-8"),
                tok.lexeme,
            )

    def test_escaped_quotes_shield_delimiters(self) -> None:
        text = '1. Method handling "alpha \\"(not paren; )\\" beta" and (a) step one.\n'
        raw = text.encode("utf-8")
        tokens = _scan_with_step(raw, 3)
        quoted = [t for t in tokens if t.kind == TokenKind.QUOTED_TERM]
        self.assertEqual(len(quoted), 1)
        self.assertIn("(not paren; )", quoted[0].lexeme)
        markers = [t for t in tokens if t.kind == TokenKind.SUBCLAUSE_MARKER]
        self.assertEqual([m.marker_label for m in markers], ["a"])
        parens = [t for t in tokens if t.kind in (TokenKind.PAREN_OPEN, TokenKind.PAREN_CLOSE)]
        self.assertEqual(parens, [])

    def test_subclause_markers_vs_parenthetical_clauses(self) -> None:
        text = "1. System with (a) module having (i) core and (extra detail) here.\n"
        tokens = _scan_with_step(text.encode("utf-8"), 2)
        markers = [(t.marker_label, t.marker_rank) for t in tokens if t.kind == TokenKind.SUBCLAUSE_MARKER]
        self.assertEqual(markers, [("a", 1), ("i", 2)])
        opens = [t for t in tokens if t.kind == TokenKind.PAREN_OPEN]
        closes = [t for t in tokens if t.kind == TokenKind.PAREN_CLOSE]
        self.assertEqual(len(opens), 1)
        self.assertEqual(len(closes), 1)

    def test_decimal_numbers_not_split_as_period_end(self) -> None:
        text = "1. A sensor operating at 3.14 volts and 2.5 amps.\n"
        tokens = _scan_with_step(text.encode("utf-8"), 4)
        periods = [t for t in tokens if t.kind == TokenKind.PERIOD_END]
        self.assertEqual(len(periods), 1)
        self.assertEqual(periods[0].span.char_end, len(text) - 1)

    def test_bounded_line_cap_flush_is_split_invariant(self) -> None:
        long_line = "1. " + ("word " * 40) + "end."
        raw = long_line.encode("utf-8")
        cfg = ScannerConfig(max_line_chars=64, max_quote_chars=32)

        def _run(step_sz: int) -> list[dict]:
            dec = IncrementalOffsetDecoder()
            sc = IncrementalClauseScanner(config=cfg)
            out = []
            for idx in range(0, len(raw), step_sz):
                last = (idx + step_sz) >= len(raw)
                st = dec.feed(raw[idx : idx + step_sz], is_eof=last)
                out.extend(t.to_dict() for t in sc.feed(st.chars, is_eof=last))
            return out

        self.assertEqual(_run(len(raw)), _run(1))
        self.assertEqual(_run(len(raw)), _run(5))


if __name__ == "__main__":
    unittest.main()
