"""Unit tests for nested patent claim dependency state machine."""

from __future__ import annotations

import unittest

from patent_claim_parser.clause_scanner import IncrementalClauseScanner
from patent_claim_parser.dependency_fsm import ClaimKind, FsmState, PatentDependencyFSM
from patent_claim_parser.malformed_claims import MalformedClaimBay, QuarantineErrorCode
from patent_claim_parser.offset_decoder import IncrementalOffsetDecoder
from patent_claim_parser.patent_repo import JurisdictionRuleVersion


def _make_rule(max_depth: int = 4, max_bytes: int = 4096) -> JurisdictionRuleVersion:
    return JurisdictionRuleVersion(
        jurisdiction="CNIPA",
        version=1,
        revision=1,
        allow_multi_dep_on_multi_dep=False,
        allow_forward_reference=False,
        max_nesting_depth=max_depth,
        require_antecedent_basis=True,
        max_claim_bytes=max_bytes,
        updated_at="2026-01-01T00:00:00.000+00:00",
    )


def _parse_text(raw: bytes, rule: JurisdictionRuleVersion | None = None):
    active_rule = rule or _make_rule()
    dec = IncrementalOffsetDecoder()
    scanner = IncrementalClauseScanner()
    bay = MalformedClaimBay("D-FSM", active_rule)
    fsm = PatentDependencyFSM("D-FSM", active_rule, bay)
    emitted = []
    for i in range(0, len(raw), 5):
        last = (i + 5) >= len(raw)
        step = dec.feed(raw[i : i + 5], is_eof=last)
        toks = scanner.feed(step.chars, is_eof=last)
        emitted.extend(fsm.feed(toks))
    return fsm, fsm.build_tree(), bay.report(), emitted


class TestDependencyFSM(unittest.TestCase):
    def test_builds_independent_single_and_multiple_dependent_hierarchy(self) -> None:
        text = (
            "1. 一种装置，包括：(a) 壳体，包含(i) 内衬和(ii) 密封圈；(b) 控制器。\n"
            "2. 如权利要求1所述的装置，还包括传感器。\n"
            "3. 如权利要求1或2所述的装置，还包括显示器。\n"
        )
        fsm, tree, quar, emitted = _parse_text(text.encode("utf-8"))
        self.assertEqual(fsm.state, FsmState.FINALIZED)
        self.assertEqual(quar.total_records, 0)
        self.assertEqual(len(emitted), 3)
        self.assertEqual(tree.independent_claim_numbers, (1,))
        self.assertEqual(tree.claims[0].kind, ClaimKind.INDEPENDENT)
        self.assertEqual(tree.claims[1].kind, ClaimKind.SINGLE_DEPENDENT)
        self.assertEqual(tree.claims[2].kind, ClaimKind.MULTIPLE_DEPENDENT)
        self.assertEqual(tree.children_map[1], (2, 3))
        self.assertEqual(tree.children_map[2], (3,))

        # Verify nested sub-clause hierarchy: (a) -> [(i), (ii)], and sibling (b).
        sub = tree.claims[0].sub_clauses
        self.assertEqual([s.label for s in sub], ["a", "b"])
        self.assertEqual([c.label for c in sub[0].children], ["i", "ii"])
        self.assertEqual(tree.max_observed_depth, 2)

    def test_max_nesting_depth_quarantines_and_resyncs_next_claim(self) -> None:
        rule = _make_rule(max_depth=3)
        text = (
            "1. Broken claim with ((((too deep nested clause)))).\n"
            "2. A valid independent device comprising a housing.\n"
        )
        _, tree, quar, _ = _parse_text(text.encode("utf-8"), rule=rule)
        self.assertEqual([c.claim_number for c in tree.claims], [2])
        self.assertEqual(quar.counts_by_code.get(QuarantineErrorCode.MAX_DEPTH_EXCEEDED.value), 1)
        self.assertEqual(quar.resync_state.resync_recoveries, 1)
        self.assertTrue(quar.records[0].resync_recovered)

    def test_unclosed_parenthetical_subclause_quarantined_and_recovers(self) -> None:
        text = (
            "1. Apparatus with (unclosed parenthetical clause\n"
            "2. Independent sensor with a lens.\n"
        )
        _, tree, quar, _ = _parse_text(text.encode("utf-8"))
        self.assertEqual([c.claim_number for c in tree.claims], [2])
        self.assertEqual(quar.counts_by_code.get(QuarantineErrorCode.UNCLOSED_SUBCLAUSE.value), 1)
        self.assertEqual(quar.resync_state.resync_recoveries, 1)

    def test_truncated_eof_claim_quarantined(self) -> None:
        text = (
            "1. A valid base claim comprising a motor.\n"
            "2. The device according to claim 1, further comprising"
        )
        _, tree, quar, _ = _parse_text(text.encode("utf-8"))
        self.assertEqual([c.claim_number for c in tree.claims], [1])
        self.assertEqual(quar.counts_by_code.get(QuarantineErrorCode.TRUNCATED_EOF_CLAIM.value), 1)

    def test_max_claim_bytes_limit_enforced_with_resync(self) -> None:
        rule = _make_rule(max_bytes=64)
        text = (
            "1. " + ("oversized claim payload " * 10) + ".\n"
            "2. Short valid claim.\n"
        )
        _, tree, quar, _ = _parse_text(text.encode("utf-8"), rule=rule)
        self.assertEqual([c.claim_number for c in tree.claims], [2])
        self.assertEqual(quar.counts_by_code.get(QuarantineErrorCode.MAX_CLAIM_BYTES_EXCEEDED.value), 1)

    def test_leading_garbage_and_duplicate_claim_number_isolated(self) -> None:
        text = (
            "GARBAGE HEADER LINE\n"
            "1. First independent claim.\n"
            "1. Duplicate claim number content.\n"
            "2. Second valid claim according to claim 1.\n"
        )
        _, tree, quar, _ = _parse_text(text.encode("utf-8"))
        self.assertEqual([c.claim_number for c in tree.claims], [1, 2])
        self.assertEqual(quar.counts_by_code.get(QuarantineErrorCode.GARBLED_FRAGMENT.value), 1)
        self.assertEqual(quar.counts_by_code.get(QuarantineErrorCode.DUPLICATE_CLAIM_NUMBER.value), 1)


if __name__ == "__main__":
    unittest.main()
