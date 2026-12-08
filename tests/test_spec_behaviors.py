"""Regression tests for the 2611 specification: tentative boundary arbitration,
retraction of affected reference conclusions, complete long ranges, reversed-range
isolation with continued review, exactly-once concurrent EOF retry, and split/offset
invariance with performance guards.
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest

from patent_claim_parser.boundary_eval import BoundaryEvaluator
from patent_claim_parser.clause_scanner import IncrementalClauseScanner
from patent_claim_parser.cli import main as cli_main
from patent_claim_parser.dependency_fsm import BoundaryStatus
from patent_claim_parser.dossier_intake import (
    DossierIntakeManager,
    DossierIntakeConfig,
)
from patent_claim_parser.malformed_claims import QuarantineErrorCode
from patent_claim_parser.offset_decoder import IncrementalOffsetDecoder
from patent_claim_parser.patent_repo import JurisdictionRuleVersion
from patent_claim_parser.runtime import PatentParserRuntime


def _rule(jurisdiction: str = "CNIPA") -> JurisdictionRuleVersion:
    return JurisdictionRuleVersion(
        jurisdiction=jurisdiction,
        version=1,
        revision=1,
        allow_multi_dep_on_multi_dep=(jurisdiction == "EPO"),
        allow_forward_reference=False,
        max_nesting_depth=8 if jurisdiction == "EPO" else 6,
        require_antecedent_basis=True,
        max_claim_bytes=49152 if jurisdiction == "EPO" else 32768,
        updated_at="2026-01-01T00:00:00.000+00:00",
    )


def _scan_refs(raw: bytes):
    dec = IncrementalOffsetDecoder()
    scanner = IncrementalClauseScanner()
    step = dec.feed(raw, is_eof=True)
    tokens = scanner.feed(step.chars, is_eof=True)
    return [t for t in tokens if t.kind.value == "REF_PHRASE"]


def _parse(text: str, rule: JurisdictionRuleVersion | None = None, splits: int | None = None):
    evaluator = BoundaryEvaluator(rule or _rule())
    raw = text.encode("utf-8")
    if splits is None:
        chunks = [raw]
    else:
        chunks = [raw[i : i + splits] for i in range(0, len(raw), splits)]
    return evaluator.run_pipeline_on_chunks(chunks, rule=rule or _rule())


class TestRangeHandling(unittest.TestCase):
    def test_long_forward_range_is_preserved_complete(self) -> None:
        text = "1. 一种基础装置。\n2. 如权利要求1至120所述的装置。\n"
        refs = _scan_refs(text.encode("utf-8"))
        self.assertEqual(len(refs), 1)
        target = refs[0].reference
        self.assertIsNotNone(target)
        self.assertTrue(target.is_range)
        self.assertEqual(len(target.claim_numbers), 120)
        self.assertEqual(target.claim_numbers[0], 1)
        self.assertEqual(target.claim_numbers[-1], 120)
        self.assertEqual(len(target.ranges), 1)
        self.assertEqual((target.ranges[0].start, target.ranges[0].end), (1, 120))
        self.assertFalse(target.ranges[0].reversed)
        self.assertFalse(target.has_reversed_range)

    def test_long_range_beyond_legacy_expansion_cap_stays_complete(self) -> None:
        text = "Claim 1. Base.\nClaim 2. Apparatus according to claims 1 to 65.\n"
        refs = _scan_refs(text.encode("utf-8"))
        target = refs[0].reference
        self.assertEqual(len(target.claim_numbers), 65)
        self.assertEqual(target.claim_numbers[-1], 65)
        self.assertEqual(target.ranges[0].end, 65)

    def test_reversed_range_quarantines_only_bad_claim_and_review_continues(self) -> None:
        text = (
            "1. 一种基础装置，包括传感器。\n"
            "2. 如权利要求10至2所述的装置，包括错误范围。\n"
            "3. 如权利要求1所述的装置，包括控制器。\n"
        )
        tree, validation, quarantine, _, _ = _parse(text)
        self.assertEqual([c.claim_number for c in tree.claims], [1, 3])
        self.assertEqual(tree.claims[1].referenced_claims, (1,))
        counts = quarantine.counts_by_code
        self.assertGreaterEqual(counts.get(QuarantineErrorCode.REVERSED_RANGE.value, 0), 1)
        # The INVALID_RANGE alias key is exposed for downstream keying.
        self.assertEqual(
            counts.get(QuarantineErrorCode.INVALID_RANGE.value),
            counts[QuarantineErrorCode.REVERSED_RANGE.value],
        )
        self.assertEqual(quarantine.resync_state.resync_recoveries, 1)
        self.assertTrue(quarantine.records[-1].resync_recovered or
                        any(r.resync_recovered for r in quarantine.records))
        # The bad claim never reached graph validation, so no cascade findings.
        bad_findings = [f for f in validation.findings if f.claim_number == 2]
        self.assertEqual(bad_findings, [])
        self.assertTrue(validation.is_valid)

    def test_reversed_range_detected_in_token_metadata(self) -> None:
        refs = _scan_refs("2. 如权利要求10至2所述。\n".encode("utf-8"))
        target = refs[0].reference
        self.assertTrue(target.has_reversed_range)
        self.assertTrue(target.ranges[0].reversed)
        self.assertEqual((target.ranges[0].start, target.ranges[0].end), (10, 2))


class TestTentativeBoundaryRetraction(unittest.TestCase):
    ZH_OVERTURNED = (
        "1. 一种多语专利审查装置，包括：(接收分段送审的文本\n"
        "2. 根据权利要求1所述的子句树生成步骤\n"
        "3. 输出可定位原文的子句树\n"
        ")\n"
        "2. 如权利要求1所述的审查装置，其特征在于，还包括边界撤回模块。\n"
    )

    def test_overturned_boundary_merges_clauses_and_retracts_reference(self) -> None:
        tree, validation, quarantine, _, decoded = _parse(self.ZH_OVERTURNED)
        self.assertEqual([c.claim_number for c in tree.claims], [1, 2])
        self.assertEqual(tree.claims[1].referenced_claims, (1,))
        self.assertEqual(quarantine.total_records, 0)
        self.assertTrue(validation.is_valid)

        c1 = tree.claims[0]
        paren = next(n for n in c1.sub_clauses if n.is_parenthetical)
        self.assertEqual([c.label for c in paren.children], ["2", "3"])
        self.assertEqual([d.status for d in tree.boundary_decisions],
                         [BoundaryStatus.OVERTURNED.value, BoundaryStatus.OVERTURNED.value])
        self.assertEqual(len(tree.retractions), 2)
        retract_ref = next(r for r in tree.retractions if r.withdrawn_referenced_claims)
        self.assertEqual(retract_ref.withdrawn_referenced_claims, (1,))
        self.assertEqual(retract_ref.merged_into_claim, 1)
        self.assertTrue(retract_ref.withdrawn_reference_spans)

        # Every span round-trips against the raw bytes / decoded text.
        evaluator = BoundaryEvaluator(_rule())
        check = evaluator.verify_offsets(self.ZH_OVERTURNED.encode("utf-8"), decoded, tree)
        self.assertTrue(check.passed, msg=str(check.mismatches))

    def test_overturned_fixture_is_split_invariant_with_dual_offsets(self) -> None:
        evaluator = BoundaryEvaluator(_rule())
        report = evaluator.verify_split_equivalence(
            self.ZH_OVERTURNED.encode("utf-8"), rule=_rule(), seed=123, random_trials=5
        )
        self.assertTrue(report.passed, msg=str(report.mismatches))
        self.assertEqual(report.claim_count, 2)

    def test_never_closed_paren_keeps_resync_outcome_and_confirms_anchor(self) -> None:
        text = (
            "1. Apparatus with (unclosed parenthetical clause\n"
            "2. Independent sensor with a lens.\n"
        )
        tree, _, quarantine, _, _ = _parse(text)
        self.assertEqual([c.claim_number for c in tree.claims], [2])
        self.assertEqual(
            quarantine.counts_by_code.get(QuarantineErrorCode.UNCLOSED_SUBCLAUSE.value), 1
        )
        self.assertEqual(quarantine.resync_state.resync_recoveries, 1)
        self.assertTrue(quarantine.records[0].resync_recovered)
        confirmed = [d for d in tree.boundary_decisions
                     if d.status == BoundaryStatus.CONFIRMED.value]
        self.assertTrue(confirmed)

    def test_multilingual_overturned_boundaries(self) -> None:
        cases = {
            "en": (
                "1. A review apparatus comprising: (receiving segmented text\n"
                "2. building a clause tree locatable to the source\n"
                ")\n"
                "2. The apparatus according to claim 1, further comprising a module.\n"
            ),
            "ja": (
                "請求項1 審査装置であって、(分割テキストを受け取り\n"
                "2. 原文を特定できる子句木を構築し\n"
                ")\n"
                "請求項2 請求項1に記載の審査装置であって、撤回モジュールを備える。\n"
            ),
            "de": (
                "Anspruch 1. Eine Prüfvorrichtung mit: (empfangene Segmenttexte\n"
                "2. einen auf den Originaltext verweisenden Klauselbaum\n"
                ")\n"
                "Anspruch 2. Vorrichtung nach Anspruch 1, mit einem Rückzugsmodul.\n"
            ),
        }
        for lang, text in cases.items():
            with self.subTest(language=lang):
                rule = _rule("EPO" if lang == "de" else ("JPO" if lang == "ja" else "USPTO"))
                tree, _, quarantine, _, _ = _parse(text, rule=rule)
                self.assertEqual([c.claim_number for c in tree.claims], [1, 2], msg=lang)
                self.assertGreaterEqual(len(tree.retractions), 1, msg=lang)
                self.assertEqual(quarantine.total_records, 0, msg=lang)
                report = BoundaryEvaluator(rule).verify_split_equivalence(
                    text.encode("utf-8"), rule=rule, seed=99, random_trials=3
                )
                self.assertTrue(report.passed, msg=f"{lang}: {report.mismatches}")

    def test_live_tentative_snapshot_is_locatable_before_resolution(self) -> None:
        from patent_claim_parser.clause_scanner import IncrementalClauseScanner
        from patent_claim_parser.dependency_fsm import PatentDependencyFSM
        from patent_claim_parser.malformed_claims import MalformedClaimBay

        rule = _rule()
        partial = (
            "1. 一种装置，包括：(接收分段送审的文本\n"
            "2. 根据权利要求1所述的子句树步骤\n"
        )
        raw = partial.encode("utf-8")
        dec = IncrementalOffsetDecoder()
        scanner = IncrementalClauseScanner()
        bay = MalformedClaimBay("TENT-LIVE", rule)
        fsm = PatentDependencyFSM("TENT-LIVE", rule, bay)
        step = dec.feed(raw, is_eof=False)
        tokens = scanner.feed(step.chars, is_eof=False)
        fsm.feed(tokens)
        tentative = fsm.snapshot_tentative_claims()
        self.assertEqual([c.claim_number for c in tentative], [2])
        self.assertEqual(tentative[0].referenced_claims, (1,))
        # Snapshot must not mutate FSM state: ledger still TENTATIVE and no claim finalized.
        self.assertEqual(fsm.build_tree().claims, ())
        decisions, _ = fsm.boundary_ledger()
        self.assertEqual(decisions[0].status, BoundaryStatus.TENTATIVE)
        # Span round-trips to the exact source substring of the provisional clause.
        node = tentative[0]
        sliced = raw[node.span.byte_start : node.span.byte_end].decode("utf-8")
        self.assertEqual(sliced, node.text)
        self.assertEqual(
            raw[node.span.byte_start : node.span.byte_end].decode("utf-8"),
            "2. 根据权利要求1所述的子句树步骤",
        )

    def test_runtime_chunked_delivery_exposes_events_and_retractions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = PatentParserRuntime(data_dir=tmp)
            try:
                rt.create_dossier("TENT-RT", jurisdiction="CNIPA")
                raw = self.ZH_OVERTURNED.encode("utf-8")
                seq = 0
                events_seen: list[dict] = []
                for pos in range(0, len(raw), 9):
                    piece = raw[pos : pos + 9]
                    is_last = pos + 9 >= len(raw)
                    ack = rt.ingest_chunk(
                        "TENT-RT", piece, seq=seq, is_eof=is_last
                    )
                    events_seen.extend(ack.get("boundary_events", []))
                    seq += 1
                self.assertTrue(any(e["type"] == "TENTATIVE_CREATED" for e in events_seen))
                self.assertTrue(any(e["type"] == "BOUNDARY_RETRACTED" for e in events_seen))

                view = rt.get_dossier_claims("TENT-RT")
                self.assertEqual([c["claim_number"] for c in view["tree"]["claims"]], [1, 2])
                self.assertEqual(len(view["retractions"]), 2)
                self.assertTrue(view["validation"]["is_valid"])
                # The committed payload carries the ledger as well.
                commit = rt.repository.get_latest_commit("TENT-RT")
                self.assertIsNotNone(commit)
                payload = json.loads(commit.claim_tree_json)
                self.assertEqual(len(payload["tree"]["retractions"]), 2)
            finally:
                rt.close()


class TestConcurrentEofRetry(unittest.TestCase):
    def test_runtime_concurrent_last_packet_retry_effects_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = PatentParserRuntime(data_dir=tmp)
            try:
                rt.create_dossier("EOF-CONC", jurisdiction="CNIPA")
                body = (
                    "1. 一种固态电池装置，包括壳体和传感器。\n"
                    "2. 如权利要求1所述的装置，包括控制器。\n"
                ).encode("utf-8")
                cut = len(body) // 2
                rt.ingest_chunk("EOF-CONC", body[:cut], seq=0, is_eof=False)

                n = 12
                outcomes: list[dict] = []
                errors: list[Exception] = []
                barrier = threading.Barrier(n)

                def worker(i: int) -> None:
                    barrier.wait()
                    try:
                        res = rt.ingest_chunk(
                            "EOF-CONC", body[cut:], seq=1, is_eof=True,
                            idempotency_key="eof-conc-key",
                        )
                        outcomes.append({"i": i, "dedup": res["deduplicated"],
                                         "replayed": (res.get("commit") or {}).get("replayed")})
                    except Exception as exc:  # pragma: no cover - asserted below
                        errors.append(exc)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=30)
                    self.assertFalse(t.is_alive())

                self.assertEqual(errors, [])
                self.assertEqual(len(outcomes), n)
                winners = [o for o in outcomes if not o["dedup"]]
                self.assertEqual(len(winners), 1)
                rows = rt.repository._conn.execute(
                    "SELECT COUNT(*) FROM claim_commits WHERE dossier_id = ?",
                    ("EOF-CONC",),
                ).fetchone()[0]
                self.assertEqual(int(rows), 1)
                view = rt.get_dossier_claims("EOF-CONC")
                self.assertEqual([c["claim_number"] for c in view["tree"]["claims"]], [1, 2])
            finally:
                rt.close()

    def test_intake_concurrent_eof_content_replay_without_seq(self) -> None:
        mgr = DossierIntakeManager(DossierIntakeConfig())
        mgr.open_dossier("EOF-RAW", "CNIPA", rule_version=1)
        payload = b"1. Claim one.\n2. Claim two according to claim 1.\n"
        mgr.ingest_chunk("EOF-RAW", payload[:20], seq=0)
        n = 8
        receipts: list[bool] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(n)

        def worker() -> None:
            barrier.wait()
            try:
                r = mgr.ingest_chunk("EOF-RAW", payload[20:], is_eof=True)  # no seq
                receipts.append(r.deduplicated)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(len(receipts), n)
        self.assertEqual(sum(1 for d in receipts if not d), 1)
        stats = mgr.get_stats("EOF-RAW")
        self.assertEqual(stats.accepted_chunks, 2)
        self.assertEqual(stats.status.value, "CLOSED_EOF")


class TestCliSpecCommands(unittest.TestCase):
    def test_fault_replay_cli_passes_all_scenarios(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["fault-replay", "--seed", "2611"])
        self.assertEqual(rc, 0, msg=buf.getvalue()[:500])
        report = json.loads(buf.getvalue())
        self.assertTrue(report["all_passed"])
        self.assertEqual(report["failed_cases"], 0)
        self.assertGreaterEqual(report["total_cases"], 8)

    def test_run_cli_returns_locatable_tree(self) -> None:
        text = (
            "1. 装置，包括：(内部编号\n"
            "2. 被推翻的暂定子句\n"
            ")\n"
            "2. 如权利要求1所述的装置。\n"
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["run", "--text", text, "--split", "1byte", "--jurisdiction", "CNIPA"])
        self.assertEqual(rc, 0, msg=buf.getvalue()[:500])
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["offset_check"]["passed"])
        self.assertEqual([c["claim_number"] for c in payload["tree"]["claims"]], [1, 2])
        self.assertEqual(len(payload["tree"]["retractions"]), 1)


if __name__ == "__main__":
    unittest.main()
