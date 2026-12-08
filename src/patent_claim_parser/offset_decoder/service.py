"""Incremental RFC 3629 UTF-8 decoder with BOM handling and exact dual offsets."""

from __future__ import annotations

import unicodedata

from patent_claim_parser.offset_decoder.contracts import (
    DecodeAnomaly,
    DecodeAnomalyCode,
    DecodedChar,
    DecoderSnapshot,
    DecodeStepResult,
)

_UTF8_BOM = b"\xef\xbb\xbf"
_REPLACEMENT = "\ufffd"


class IncrementalOffsetDecoder:
    """Decodes arbitrary byte slices into DecodedChar items without losing dual offsets."""

    def __init__(self, strip_leading_bom: bool = True) -> None:
        self._strip_leading_bom = strip_leading_bom
        self._bom_resolved = not strip_leading_bom
        self._bom_detected = False
        self._bom_probe = bytearray()
        self._pending = bytearray()
        self._pending_start_byte = 0
        self._expected_len = 0
        self._byte_cursor = 0
        self._char_cursor = 0
        self._anomaly_count = 0

    @property
    def bom_detected(self) -> bool:
        return self._bom_detected

    @property
    def total_bytes_consumed(self) -> int:
        return self._byte_cursor

    @property
    def total_chars_emitted(self) -> int:
        return self._char_cursor

    def snapshot(self) -> DecoderSnapshot:
        """Capture current decoder offsets and pending sequence state."""
        return DecoderSnapshot(
            total_bytes_consumed=self._byte_cursor,
            total_chars_emitted=self._char_cursor,
            bom_detected=self._bom_detected,
            bom_resolved=self._bom_resolved,
            pending_hex=(bytes(self._bom_probe) + bytes(self._pending)).hex(),
            anomaly_count=self._anomaly_count,
        )

    def feed(self, data: bytes, is_eof: bool = False) -> DecodeStepResult:
        """Incrementally decode a chunk of bytes and optionally flush truncated tail at EOF."""
        chars: list[DecodedChar] = []
        anomalies: list[DecodeAnomaly] = []
        bom_stripped_now = False

        idx = 0
        length = len(data)

        if not self._bom_resolved:
            while idx < length and len(self._bom_probe) < 3:
                self._bom_probe.append(data[idx])
                idx += 1
                probe_len = len(self._bom_probe)
                if self._bom_probe != _UTF8_BOM[:probe_len]:
                    self._bom_resolved = True
                    buffered = bytes(self._bom_probe)
                    self._bom_probe.clear()
                    self._decode_bytes(buffered, chars, anomalies)
                    break
                if probe_len == 3:
                    self._bom_resolved = True
                    self._bom_detected = True
                    self._bom_probe.clear()
                    self._byte_cursor += 3
                    bom_stripped_now = True
                    break

        if self._bom_resolved and idx < length:
            self._decode_bytes(data[idx:], chars, anomalies)

        if is_eof:
            if not self._bom_resolved and self._bom_probe:
                self._bom_resolved = True
                buffered = bytes(self._bom_probe)
                self._bom_probe.clear()
                self._decode_bytes(buffered, chars, anomalies)
            elif not self._bom_resolved:
                self._bom_resolved = True

            if self._pending:
                self._emit_anomaly(
                    code=DecodeAnomalyCode.TRUNCATED_MULTIBYTE,
                    byte_start=self._pending_start_byte,
                    byte_end=self._pending_start_byte + len(self._pending),
                    raw=bytes(self._pending),
                    detail="Truncated multi-byte UTF-8 sequence at EOF",
                    chars=chars,
                    anomalies=anomalies,
                )
                self._pending.clear()
                self._expected_len = 0

        return DecodeStepResult(
            chars=tuple(chars),
            anomalies=tuple(anomalies),
            bom_stripped=bom_stripped_now,
        )

    def _decode_bytes(
        self,
        chunk: bytes,
        chars: list[DecodedChar],
        anomalies: list[DecodeAnomaly],
    ) -> None:
        i = 0
        n = len(chunk)
        while i < n:
            b = chunk[i]
            if self._expected_len == 0:
                if b <= 0x7F:
                    ch = chr(b)
                    chars.append(
                        DecodedChar(
                            char=ch,
                            byte_start=self._byte_cursor,
                            byte_end=self._byte_cursor + 1,
                            char_index=self._char_cursor,
                            is_combining=False,
                            is_replacement=False,
                        )
                    )
                    self._byte_cursor += 1
                    self._char_cursor += 1
                    i += 1
                    continue

                if 0x80 <= b <= 0xBF:
                    self._emit_anomaly(
                        code=DecodeAnomalyCode.UNEXPECTED_CONTINUATION,
                        byte_start=self._byte_cursor,
                        byte_end=self._byte_cursor + 1,
                        raw=bytes([b]),
                        detail=f"Unexpected UTF-8 continuation byte 0x{b:02x}",
                        chars=chars,
                        anomalies=anomalies,
                    )
                    self._byte_cursor += 1
                    i += 1
                    continue

                if 0xC2 <= b <= 0xDF:
                    self._expected_len = 2
                elif 0xE0 <= b <= 0xEF:
                    self._expected_len = 3
                elif 0xF0 <= b <= 0xF4:
                    self._expected_len = 4
                else:
                    code = (
                        DecodeAnomalyCode.OVERLONG_ENCODING
                        if b in (0xC0, 0xC1)
                        else DecodeAnomalyCode.INVALID_LEAD_BYTE
                    )
                    self._emit_anomaly(
                        code=code,
                        byte_start=self._byte_cursor,
                        byte_end=self._byte_cursor + 1,
                        raw=bytes([b]),
                        detail=f"Invalid UTF-8 leading byte 0x{b:02x}",
                        chars=chars,
                        anomalies=anomalies,
                    )
                    self._byte_cursor += 1
                    i += 1
                    continue

                self._pending_start_byte = self._byte_cursor
                self._pending.append(b)
                self._byte_cursor += 1
                i += 1
                continue

            # Collecting continuation bytes for an in-progress multi-byte sequence.
            if 0x80 <= b <= 0xBF:
                self._pending.append(b)
                self._byte_cursor += 1
                i += 1
                if len(self._pending) == self._expected_len:
                    self._finalize_multibyte(chars, anomalies)
            else:
                # Current byte cannot continue pending sequence; flush pending and reprocess b.
                self._emit_anomaly(
                    code=DecodeAnomalyCode.TRUNCATED_MULTIBYTE,
                    byte_start=self._pending_start_byte,
                    byte_end=self._pending_start_byte + len(self._pending),
                    raw=bytes(self._pending),
                    detail="Interrupted multi-byte UTF-8 sequence before completion",
                    chars=chars,
                    anomalies=anomalies,
                )
                self._pending.clear()
                self._expected_len = 0

    def _finalize_multibyte(
        self,
        chars: list[DecodedChar],
        anomalies: list[DecodeAnomaly],
    ) -> None:
        raw = bytes(self._pending)
        start = self._pending_start_byte
        end = start + len(raw)
        self._pending.clear()
        expected = self._expected_len
        self._expected_len = 0

        if expected == 2:
            cp = ((raw[0] & 0x1F) << 6) | (raw[1] & 0x3F)
            if cp < 0x80:
                self._emit_anomaly(
                    DecodeAnomalyCode.OVERLONG_ENCODING,
                    start,
                    end,
                    raw,
                    "Overlong 2-byte UTF-8 encoding",
                    chars,
                    anomalies,
                )
                return
        elif expected == 3:
            cp = ((raw[0] & 0x0F) << 12) | ((raw[1] & 0x3F) << 6) | (raw[2] & 0x3F)
            if cp < 0x800:
                self._emit_anomaly(
                    DecodeAnomalyCode.OVERLONG_ENCODING,
                    start,
                    end,
                    raw,
                    "Overlong 3-byte UTF-8 encoding",
                    chars,
                    anomalies,
                )
                return
            if 0xD800 <= cp <= 0xDFFF:
                self._emit_anomaly(
                    DecodeAnomalyCode.SURROGATE_CODEPOINT,
                    start,
                    end,
                    raw,
                    f"UTF-16 surrogate codepoint U+{cp:04X} is illegal in UTF-8",
                    chars,
                    anomalies,
                )
                return
        else:
            cp = (
                ((raw[0] & 0x07) << 18)
                | ((raw[1] & 0x3F) << 12)
                | ((raw[2] & 0x3F) << 6)
                | (raw[3] & 0x3F)
            )
            if cp < 0x10000:
                self._emit_anomaly(
                    DecodeAnomalyCode.OVERLONG_ENCODING,
                    start,
                    end,
                    raw,
                    "Overlong 4-byte UTF-8 encoding",
                    chars,
                    anomalies,
                )
                return
            if cp > 0x10FFFF:
                self._emit_anomaly(
                    DecodeAnomalyCode.OUT_OF_RANGE_CODEPOINT,
                    start,
                    end,
                    raw,
                    f"Codepoint U+{cp:X} exceeds Unicode maximum U+10FFFF",
                    chars,
                    anomalies,
                )
                return

        ch = chr(cp)
        chars.append(
            DecodedChar(
                char=ch,
                byte_start=start,
                byte_end=end,
                char_index=self._char_cursor,
                is_combining=(unicodedata.combining(ch) != 0),
                is_replacement=False,
            )
        )
        self._char_cursor += 1

    def _emit_anomaly(
        self,
        code: DecodeAnomalyCode,
        byte_start: int,
        byte_end: int,
        raw: bytes,
        detail: str,
        chars: list[DecodedChar],
        anomalies: list[DecodeAnomaly],
    ) -> None:
        self._anomaly_count += 1
        anomalies.append(
            DecodeAnomaly(
                code=code,
                byte_start=byte_start,
                byte_end=byte_end,
                char_index=self._char_cursor,
                raw_hex=raw.hex(),
                detail=detail,
            )
        )
        chars.append(
            DecodedChar(
                char=_REPLACEMENT,
                byte_start=byte_start,
                byte_end=byte_end,
                char_index=self._char_cursor,
                is_combining=False,
                is_replacement=True,
            )
        )
        self._char_cursor += 1
