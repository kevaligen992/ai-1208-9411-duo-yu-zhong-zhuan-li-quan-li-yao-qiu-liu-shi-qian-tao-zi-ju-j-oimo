"""Unit tests for malformed claim quarantine and resync bay."""

from __future__ import annotations

import unittest

from patent_claim_parser.malformed_claims import (
    MalformedClaimBay,
    QuarantineConfig,
    QuarantineErrorCode,
    QuarantineSeverity,
)
from patent_claim_parser.offset_decoder import TextSpan
from patent_claim_parser.patent_repo import JurisdictionRuleVersion


def _rule(version: int = 1) -> JurisdictionRuleVersion:
    return JurisdictionRuleVersion(
        jurisdiction="CNIPA",
        version=version,
        revision=version,
        allow_multi_dep_on_multi_dep=False,
        allow_forward_reference=False,
        max_nesting_depth=6,
        require_antecedent_basis=True,
        max_claim_bytes=32768,
        updated_at="2026-01-01T00:00:00.000+00:00",
    )


class TestMalformedClaims(unittest.TestCase):
    def test_quarantine_records_counts_and_clipping(self) -> None:
        bay = MalformedClaimBay("D-Q1", _rule(), QuarantineConfig(max_excerpt_chars=32))
        rec = bay.quarantine(
            code=QuarantineErrorCode.UNCLOSED_SUBCLAUSE,
            span=TextSpan(0, 50, 0, 40),
            excerpt="1. " + ("very long malformed claim text " * 5),
            detail="Missing closing paren",
            claim_number=1,
            severity=QuarantineSeverity.ERROR,
        )
        self.assertEqual(rec.record_id, 1)
        self.assertLessEqual(len(rec.excerpt), 32)
        self.assertTrue(rec.excerpt.endswith("..."))
        self.assertTrue(bay.has_code(QuarantineErrorCode.UNCLOSED_SUBCLAUSE))

    def test_resync_enter_skip_and_recovery_lifecycle(self) -> None:
        bay = MalformedClaimBay("D-Q2", _rule())
        self.assertFalse(bay.is_in_resync)
        bay.quarantine(
            code=QuarantineErrorCode.MAX_DEPTH_EXCEEDED,
            span=TextSpan(0, 20, 0, 20),
            excerpt="1. ((((((",
            detail="Depth limit reached",
            claim_number=1,
            enter_resync=True,
        )
        self.assertTrue(bay.is_in_resync)
        bay.note_skipped_fragment()
        bay.note_skipped_fragment()
        recovered = bay.complete_resync(anchor_claim_number=2)
        self.assertTrue(recovered)
        self.assertFalse(bay.is_in_resync)

        report = bay.report()
        self.assertEqual(report.resync_state.skipped_fragments, 2)
        self.assertEqual(report.resync_state.resync_recoveries, 1)
        self.assertEqual(report.resync_state.last_anchor_claim, 2)
        self.assertTrue(report.records[0].resync_recovered)

    def test_bounded_retention_tracks_overflow_counts(self) -> None:
        bay = MalformedClaimBay("D-Q3", _rule(), QuarantineConfig(max_records_per_dossier=3))
        for i in range(7):
            bay.quarantine(
                code=QuarantineErrorCode.GARBLED_FRAGMENT,
                span=TextSpan(i, i + 1, i, i + 1),
                excerpt=f"bad-{i}",
                detail="garbled",
            )
        report = bay.report()
        self.assertEqual(len(report.records), 3)
        self.assertEqual(report.total_records, 7)
        self.assertEqual(report.dropped_overflow_records, 4)
        self.assertEqual(report.counts_by_code[QuarantineErrorCode.GARBLED_FRAGMENT.value], 7)

    def test_record_stale_rule_version_marks_invalidated(self) -> None:
        bay = MalformedClaimBay("D-Q4", _rule(version=1))
        self.assertFalse(bay.is_stale_invalidated)
        rec = bay.record_stale_rule_version(_rule(version=2), byte_cursor=120, char_cursor=45)
        self.assertTrue(bay.is_stale_invalidated)
        self.assertEqual(rec.code, QuarantineErrorCode.STALE_RULE_VERSION)
        self.assertEqual(rec.severity, QuarantineSeverity.CRITICAL)
        self.assertEqual(rec.span.byte_start, 120)
        self.assertEqual(rec.span.char_start, 45)

    def test_complete_resync_noop_when_not_in_resync(self) -> None:
        bay = MalformedClaimBay("D-Q5", _rule())
        self.assertFalse(bay.complete_resync(anchor_claim_number=5))
        report = bay.report()
        self.assertEqual(report.resync_state.resync_recoveries, 0)

    def test_report_serialization_structure(self) -> None:
        bay = MalformedClaimBay("D-Q6", _rule())
        bay.quarantine(
            code=QuarantineErrorCode.INVALID_UTF8_SEQUENCE,
            span=TextSpan(10, 12, 8, 9),
            excerpt="bad-bytes",
            detail="truncated utf8",
            claim_number=3,
        )
        as_dict = bay.report().to_dict()
        self.assertEqual(as_dict["dossier_id"], "D-Q6")
        self.assertEqual(as_dict["total_records"], 1)
        self.assertEqual(as_dict["records"][0]["code"], "INVALID_UTF8_SEQUENCE")
        self.assertEqual(as_dict["records"][0]["claim_number"], 3)


if __name__ == "__main__":
    unittest.main()
