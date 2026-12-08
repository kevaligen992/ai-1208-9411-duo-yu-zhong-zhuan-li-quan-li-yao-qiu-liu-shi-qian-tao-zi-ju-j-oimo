"""Unit tests for split-boundary equivalence, offset verification, benchmark, and fuzzing."""

from __future__ import annotations

import unittest

from patent_claim_parser.boundary_eval import BoundaryEvaluator


class TestBoundaryEval(unittest.TestCase):
    def test_split_equivalence_with_bom_and_cjk_nested_clauses(self) -> None:
        text = (
            "1. 一种固态电池热管理装置，包括：(a) 复合相变外壳，具有(i) 微通道液冷板；"
            "(b) 温度传感器。\n"
            "2. 如权利要求1所述的固态电池热管理装置，其特征在于，所述温度传感器贴合所述微通道液冷板。\n"
            "3. 如权利要求1或2所述的固态电池热管理装置，其特征在于，还包括\"双层\"绝热腔。\n"
        )
        raw = b"\xef\xbb\xbf" + text.encode("utf-8")
        evaluator = BoundaryEvaluator()
        report = evaluator.verify_split_equivalence(raw, seed=7, random_trials=4)
        self.assertTrue(report.passed, msg=str(report.mismatches))
        self.assertTrue(report.bom_detected)
        self.assertEqual(report.claim_count, 3)
        self.assertGreaterEqual(report.spans_verified, 9)

    def test_split_equivalence_for_german_and_japanese_multibyte(self) -> None:
        text = (
            "請求項1 光計測装置であって、(a) レーザ発振器と、(b) 受光センサとを備える光計測装置。\n"
            "請求項2 請求項1に記載の光計測装置であって、前記受光センサが位相を取得する光計測装置。\n"
            "Anspruch 3. Gerät nach Anspruch 1 oder 2 mit Überdruckventil für Flüssigkeiten.\n"
        )
        raw = text.encode("utf-8")
        evaluator = BoundaryEvaluator()
        report = evaluator.verify_split_equivalence(raw, seed=19, random_trials=3)
        self.assertTrue(report.passed, msg=str(report.mismatches))
        self.assertEqual(report.claim_count, 3)

    def test_split_equivalence_holds_even_on_malformed_quarantined_stream(self) -> None:
        raw = (
            b"1. Broken \xff\xfe fragment.\n"
            b"2. Unclosed (clause without closing\n"
            b"3. Valid recovery apparatus comprising a lens.\n"
        )
        evaluator = BoundaryEvaluator()
        report = evaluator.verify_split_equivalence(raw, seed=31, random_trials=3)
        self.assertTrue(report.passed, msg=str(report.mismatches))
        self.assertEqual(report.claim_count, 1)

    def test_benchmark_measures_throughput_p95_and_bounded_memory(self) -> None:
        evaluator = BoundaryEvaluator()
        bench = evaluator.run_benchmark(chunks=300)
        self.assertEqual(bench.chunks_processed, 300)
        self.assertGreater(bench.claims_parsed, 100)
        self.assertGreater(bench.chunks_per_sec, 100.0)
        self.assertGreaterEqual(bench.p95_chunk_ms, bench.p50_chunk_ms)
        self.assertGreater(bench.peak_memory_bytes, 0)
        self.assertLess(bench.peak_memory_bytes, 64 * 1024 * 1024)

    def test_multilingual_fuzz_suite_passes_all_cases(self) -> None:
        evaluator = BoundaryEvaluator()
        fuzz = evaluator.run_multilingual_fuzz(cases=24, seed=42)
        self.assertEqual(fuzz.total_cases, 24)
        self.assertEqual(fuzz.passed_cases, 24, msg=str(fuzz.sample_failures))
        self.assertEqual(fuzz.equivalence_failures, 0)
        self.assertGreater(fuzz.total_quarantined, 0)
        self.assertIn("INVALID_UTF8_SEQUENCE", fuzz.counts_by_code)
        self.assertIn("MAX_DEPTH_EXCEEDED", fuzz.counts_by_code)

    def test_verify_offsets_detects_corrupted_raw_buffer(self) -> None:
        text = "1. A sensor comprising a photodiode.\n"
        raw = text.encode("utf-8")
        evaluator = BoundaryEvaluator()
        tree, _, _, _, decoded = evaluator.run_pipeline_on_chunks([raw])
        ok = evaluator.verify_offsets(raw, decoded, tree)
        self.assertTrue(ok.passed)
        bad = evaluator.verify_offsets(b"XXXX" + raw, decoded, tree)
        self.assertFalse(bad.passed)


if __name__ == "__main__":
    unittest.main()
