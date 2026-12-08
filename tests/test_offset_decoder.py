"""Unit tests for incremental UTF-8 / BOM dual-offset decoder."""

from __future__ import annotations

import unittest

from patent_claim_parser.offset_decoder import (
    DecodeAnomalyCode,
    IncrementalOffsetDecoder,
    TextSpan,
)


class TestOffsetDecoder(unittest.TestCase):
    def test_one_byte_split_across_multilingual_cjk_kana_umlaut_and_4byte(self) -> None:
        text = "权請ü𠀀e\u0301"
        raw = text.encode("utf-8")
        dec = IncrementalOffsetDecoder(strip_leading_bom=True)
        chars = []
        for idx in range(len(raw)):
            step = dec.feed(raw[idx : idx + 1], is_eof=(idx == len(raw) - 1))
            self.assertEqual(step.anomalies, ())
            chars.extend(step.chars)

        self.assertEqual("".join(c.char for c in chars), text)
        for c in chars:
            self.assertEqual(raw[c.byte_start : c.byte_end].decode("utf-8"), text[c.char_index])
        self.assertTrue(chars[-1].is_combining)
        self.assertEqual(dec.total_bytes_consumed, len(raw))
        self.assertEqual(dec.total_chars_emitted, len(text))

    def test_split_leading_utf8_bom_tracks_exact_byte_and_char_offsets(self) -> None:
        content = "1. 权利要求。"
        raw = b"\xef\xbb\xbf" + content.encode("utf-8")
        dec = IncrementalOffsetDecoder(strip_leading_bom=True)
        emitted = []
        bom_events = 0
        for i in range(len(raw)):
            step = dec.feed(raw[i : i + 1], is_eof=(i == len(raw) - 1))
            if step.bom_stripped:
                bom_events += 1
            emitted.extend(step.chars)

        self.assertTrue(dec.bom_detected)
        self.assertEqual(bom_events, 1)
        self.assertEqual("".join(c.char for c in emitted), content)
        self.assertEqual(emitted[0].byte_start, 3)
        self.assertEqual(emitted[0].char_index, 0)
        for c in emitted:
            self.assertEqual(raw[c.byte_start : c.byte_end].decode("utf-8"), content[c.char_index])

    def test_non_bom_ef_prefix_is_decoded_normally(self) -> None:
        # Fullwidth exclamation '！' starts with 0xEF 0xBC 0x81 (same first byte as BOM).
        text = "！测试"
        raw = text.encode("utf-8")
        dec = IncrementalOffsetDecoder(strip_leading_bom=True)
        chars = []
        for b in raw:
            chars.extend(dec.feed(bytes([b])).chars)
        chars.extend(dec.feed(b"", is_eof=True).chars)
        self.assertFalse(dec.bom_detected)
        self.assertEqual("".join(c.char for c in chars), text)
        self.assertEqual(chars[0].byte_start, 0)
        self.assertEqual(chars[0].byte_end, 3)

    def test_invalid_utf8_overlong_surrogate_and_unexpected_continuation(self) -> None:
        # 0xC0 0xAF (overlong '/'), 0xED 0xA0 0x80 (surrogate U+D800), 0x80 (stray continuation)
        raw = b"A\xc0\xafB\xed\xa0\x80C\x80D"
        dec = IncrementalOffsetDecoder(strip_leading_bom=False)
        step = dec.feed(raw, is_eof=True)
        codes = [a.code for a in step.anomalies]
        self.assertIn(DecodeAnomalyCode.OVERLONG_ENCODING, codes)
        self.assertIn(DecodeAnomalyCode.SURROGATE_CODEPOINT, codes)
        self.assertIn(DecodeAnomalyCode.UNEXPECTED_CONTINUATION, codes)
        valid_chars = [c.char for c in step.chars if not c.is_replacement]
        self.assertEqual("".join(valid_chars), "ABCD")

    def test_truncated_multibyte_at_eof_emits_anomaly(self) -> None:
        raw = "权".encode("utf-8")[:2]  # Incomplete 3-byte sequence.
        dec = IncrementalOffsetDecoder(strip_leading_bom=True)
        s1 = dec.feed(raw[:1], is_eof=False)
        self.assertEqual(s1.chars, ())
        s2 = dec.feed(raw[1:], is_eof=True)
        self.assertEqual(len(s2.anomalies), 1)
        self.assertEqual(s2.anomalies[0].code, DecodeAnomalyCode.TRUNCATED_MULTIBYTE)
        self.assertEqual(s2.anomalies[0].byte_start, 0)
        self.assertEqual(s2.anomalies[0].byte_end, 2)
        self.assertTrue(s2.chars[0].is_replacement)

    def test_text_span_merge_and_snapshot(self) -> None:
        dec = IncrementalOffsetDecoder()
        dec.feed("Ü".encode("utf-8")[:1], is_eof=False)
        snap = dec.snapshot()
        self.assertEqual(snap.total_bytes_consumed, 1)
        self.assertEqual(snap.total_chars_emitted, 0)
        self.assertEqual(snap.pending_hex, "c3")

        s1 = TextSpan(3, 6, 0, 1)
        s2 = TextSpan(10, 15, 3, 5)
        merged = s1.merge(s2)
        self.assertEqual((merged.byte_start, merged.byte_end, merged.char_start, merged.char_end), (3, 15, 0, 5))


if __name__ == "__main__":
    unittest.main()
