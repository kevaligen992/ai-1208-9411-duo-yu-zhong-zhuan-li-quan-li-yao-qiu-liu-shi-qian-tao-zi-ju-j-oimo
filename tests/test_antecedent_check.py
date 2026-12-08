"""Unit tests for antecedent basis, emit policy, and claim graph validation."""

from __future__ import annotations

import unittest

from patent_claim_parser.antecedent_check import (
    AntecedentValidator,
    EmitPolicy,
    ValidationFindingCode,
)
from patent_claim_parser.clause_scanner import IncrementalClauseScanner
from patent_claim_parser.dependency_fsm import PatentDependencyFSM
from patent_claim_parser.malformed_claims import MalformedClaimBay
from patent_claim_parser.offset_decoder import IncrementalOffsetDecoder
from patent_claim_parser.patent_repo import JurisdictionRuleVersion


def _make_rule(
    jurisdiction: str = "CNIPA",
    allow_multi: bool = False,
    allow_fwd: bool = False,
    version: int = 1,
) -> JurisdictionRuleVersion:
    return JurisdictionRuleVersion(
        jurisdiction=jurisdiction,
        version=version,
        revision=version,
        allow_multi_dep_on_multi_dep=allow_multi,
        allow_forward_reference=allow_fwd,
        max_nesting_depth=6,
        require_antecedent_basis=True,
        max_claim_bytes=32768,
        updated_at="2026-01-01T00:00:00.000+00:00",
    )


def _run_text(text: str, rule: JurisdictionRuleVersion, policy: EmitPolicy = EmitPolicy.FULL_CLAIM_SET):
    dec = IncrementalOffsetDecoder()
    sc = IncrementalClauseScanner()
    bay = MalformedClaimBay("D-ANT", rule)
    fsm = PatentDependencyFSM("D-ANT", rule, bay)
    val = AntecedentValidator("D-ANT", rule, policy=policy, quarantine_bay=bay)

    step = dec.feed(text.encode("utf-8"), is_eof=True)
    toks = sc.feed(step.chars, is_eof=True)
    steps = []
    for claim in fsm.feed(toks):
        steps.append(val.submit_claim(claim))
    return steps, val.finalize(), bay.report()


class TestAntecedentCheck(unittest.TestCase):
    def test_early_emit_vs_full_claim_set_policy(self) -> None:
        text = (
            "1. An apparatus comprising a thermal sensor and a controller.\n"
            "2. The apparatus according to claim 1, wherein said thermal sensor outputs heat data.\n"
        )
        rule = _make_rule("USPTO")

        early_steps, early_report, _ = _run_text(text, rule, policy=EmitPolicy.EARLY_EMIT)
        self.assertEqual([c.claim_number for c in early_steps[0].newly_emitted], [1])
        self.assertEqual([c.claim_number for c in early_steps[1].newly_emitted], [2])
        self.assertTrue(early_report.is_valid)

        full_steps, full_report, _ = _run_text(text, rule, policy=EmitPolicy.FULL_CLAIM_SET)
        self.assertEqual(full_steps[0].newly_emitted, ())
        self.assertEqual(full_steps[1].newly_emitted, ())
        self.assertEqual(full_steps[1].buffered_count, 2)
        self.assertEqual(full_report.emitted_claim_numbers, (1, 2))
        self.assertTrue(full_report.is_valid)

    def test_multi_dependent_on_multi_dependent_varies_by_jurisdiction_rule(self) -> None:
        text = (
            "1. A reactor comprising a chamber.\n"
            "2. The reactor according to claim 1, further comprising a valve.\n"
            "3. The reactor according to claim 1 or 2, wherein said chamber is sealed.\n"
            "4. The reactor according to claim 2 or 3, wherein said valve is ceramic.\n"
        )
        cnipa = _make_rule("CNIPA", allow_multi=False)
        _, cn_report, _ = _run_text(text, cnipa)
        self.assertFalse(cn_report.is_valid)
        self.assertIn(
            ValidationFindingCode.MULTI_DEP_CHAIN_FORBIDDEN,
            [f.code for f in cn_report.findings],
        )

        epo = _make_rule("EPO", allow_multi=True)
        _, ep_report, _ = _run_text(text, epo)
        self.assertTrue(ep_report.is_valid)

    def test_forward_reference_and_dangling_reference_rejected(self) -> None:
        text = (
            "1. A device according to claim 3 comprising a pump.\n"
            "2. The device according to claim 99.\n"
            "3. A base frame comprising a motor.\n"
        )
        _, report, bay_report = _run_text(text, _make_rule("USPTO", allow_fwd=False))
        codes = [f.code for f in report.findings]
        self.assertIn(ValidationFindingCode.FORWARD_REFERENCE, codes)
        self.assertIn(ValidationFindingCode.DANGLING_REFERENCE, codes)
        self.assertGreaterEqual(bay_report.total_records, 2)

    def test_cycle_and_self_reference_detected(self) -> None:
        text = (
            "1. A device according to claim 1.\n"
            "2. A unit according to claim 3.\n"
            "3. A unit according to claim 2.\n"
        )
        _, report, _ = _run_text(text, _make_rule("EPO", allow_fwd=True))
        codes = [f.code for f in report.findings]
        self.assertEqual(codes.count(ValidationFindingCode.CYCLIC_DEPENDENCY), 3)

    def test_multilingual_missing_antecedent_basis_detected(self) -> None:
        zh_text = (
            "1. 一种热交换器，包括导热板。\n"
            "2. 如权利要求1所述的热交换器，其特征在于，所述量子涡轮驱动流体。\n"
        )
        _, zh_report, _ = _run_text(zh_text, _make_rule("CNIPA"))
        self.assertFalse(zh_report.is_valid)
        self.assertEqual(zh_report.findings[0].code, ValidationFindingCode.MISSING_ANTECEDENT_BASIS)
        self.assertIn("量子涡轮", zh_report.findings[0].missing_term)

        en_text = (
            "1. A pump comprising a stator.\n"
            "2. The pump according to claim 1, wherein said flux capacitor boosts pressure.\n"
        )
        _, en_report, _ = _run_text(en_text, _make_rule("USPTO"))
        self.assertFalse(en_report.is_valid)
        self.assertEqual(en_report.findings[0].code, ValidationFindingCode.MISSING_ANTECEDENT_BASIS)

    def test_stale_rule_version_mismatch_flagged(self) -> None:
        rule_v1 = _make_rule("CNIPA", version=1)
        rule_v2 = _make_rule("CNIPA", version=2)
        dec = IncrementalOffsetDecoder()
        sc = IncrementalClauseScanner()
        bay = MalformedClaimBay("D-STALE", rule_v1)
        fsm = PatentDependencyFSM("D-STALE", rule_v1, bay)
        step = dec.feed("1. 一种装置，包括壳体。\n".encode("utf-8"), is_eof=True)
        claims = fsm.feed(sc.feed(step.chars, is_eof=True))

        val_v2 = AntecedentValidator("D-STALE", rule_v2, quarantine_bay=bay)
        val_v2.submit_claim(claims[0])
        report = val_v2.finalize()
        self.assertFalse(report.is_valid)
        self.assertIn(ValidationFindingCode.STALE_RULE_VERSION, [f.code for f in report.findings])


if __name__ == "__main__":
    unittest.main()
