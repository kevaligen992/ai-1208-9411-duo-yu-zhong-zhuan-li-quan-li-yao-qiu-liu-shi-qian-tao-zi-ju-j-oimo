"""Split-boundary equivalence verifier, tracemalloc benchmark, and multilingual fuzzer."""

from __future__ import annotations

from collections import Counter
import json
import random
import time
import tracemalloc
from typing import Sequence

from patent_claim_parser.antecedent_check.contracts import EmitPolicy, ValidationReport
from patent_claim_parser.antecedent_check.service import AntecedentValidator
from patent_claim_parser.boundary_eval.contracts import (
    BenchmarkReport,
    FuzzCaseResult,
    FuzzReport,
    OffsetCheckResult,
    SplitEquivalenceReport,
)
from patent_claim_parser.clause_scanner.service import IncrementalClauseScanner
from patent_claim_parser.dependency_fsm.contracts import ClaimTreeResult, SubClauseNode
from patent_claim_parser.dependency_fsm.service import PatentDependencyFSM
from patent_claim_parser.malformed_claims.contracts import QuarantineReport
from patent_claim_parser.malformed_claims.service import MalformedClaimBay
from patent_claim_parser.offset_decoder.contracts import TextSpan
from patent_claim_parser.offset_decoder.service import IncrementalOffsetDecoder
from patent_claim_parser.patent_repo.contracts import JurisdictionRuleVersion


def _default_rule() -> JurisdictionRuleVersion:
    return JurisdictionRuleVersion(
        jurisdiction="CNIPA",
        version=1,
        revision=1,
        allow_multi_dep_on_multi_dep=False,
        allow_forward_reference=False,
        max_nesting_depth=6,
        require_antecedent_basis=True,
        max_claim_bytes=32768,
        updated_at="2026-01-01T00:00:00.000+00:00",
    )


def _partition_random(raw: bytes, rng: random.Random) -> list[bytes]:
    if not raw:
        return [b""]
    chunks: list[bytes] = []
    pos = 0
    total = len(raw)
    while pos < total:
        size = rng.randint(1, 13)
        chunks.append(raw[pos : pos + size])
        pos += size
    return chunks


def _partition_mid_multibyte(raw: bytes) -> list[bytes]:
    """Deliberately slice inside every multi-byte UTF-8 sequence when possible."""
    if not raw:
        return [b""]
    chunks: list[bytes] = []
    pos = 0
    total = len(raw)
    while pos < total:
        b = raw[pos]
        if b >= 0xC0 and pos + 1 < total:
            # Cut right after the leading byte of a multi-byte sequence.
            chunks.append(raw[pos : pos + 1])
            pos += 1
        else:
            step = min(3, total - pos)
            chunks.append(raw[pos : pos + step])
            pos += step
    return chunks


def _collect_subclause_spans(nodes: Sequence[SubClauseNode], out: list[TextSpan]) -> None:
    for node in nodes:
        out.append(node.span)
        if node.children:
            _collect_subclause_spans(node.children, out)


class BoundaryEvaluator:
    """Verifies split-invariance, dual offset exactness, latency, memory, and fuzz resilience."""

    def __init__(self, rule: JurisdictionRuleVersion | None = None) -> None:
        self._rule = rule or _default_rule()

    def run_pipeline_on_chunks(
        self,
        chunks: Sequence[bytes],
        rule: JurisdictionRuleVersion | None = None,
        policy: EmitPolicy = EmitPolicy.FULL_CLAIM_SET,
        dossier_id: str = "eval-dossier",
    ) -> tuple[ClaimTreeResult, ValidationReport, QuarantineReport, bool, str]:
        """Feed arbitrary byte chunks through decoder -> scanner -> FSM -> validator."""
        active_rule = rule or self._rule
        decoder = IncrementalOffsetDecoder(strip_leading_bom=True)
        scanner = IncrementalClauseScanner()
        bay = MalformedClaimBay(dossier_id=dossier_id, rule=active_rule)
        fsm = PatentDependencyFSM(dossier_id=dossier_id, rule=active_rule, quarantine_bay=bay)
        validator = AntecedentValidator(
            dossier_id=dossier_id,
            rule=active_rule,
            policy=policy,
            quarantine_bay=bay,
        )

        decoded_chars: list[str] = []
        total = len(chunks)
        if total == 0:
            step = decoder.feed(b"", is_eof=True)
            tokens = scanner.feed(step.chars, is_eof=True)
            for claim in fsm.feed(tokens):
                validator.submit_claim(claim)
        else:
            for idx, chunk in enumerate(chunks):
                is_last = idx == total - 1
                step = decoder.feed(chunk, is_eof=is_last)
                for dc in step.chars:
                    decoded_chars.append(dc.char)
                tokens = scanner.feed(step.chars, is_eof=is_last)
                for claim in fsm.feed(tokens):
                    validator.submit_claim(claim)

        tree = fsm.build_tree()
        validation = validator.finalize()
        quarantine = bay.report()
        return tree, validation, quarantine, decoder.bom_detected, "".join(decoded_chars)

    def verify_offsets(
        self,
        raw_bytes: bytes,
        decoded_text: str,
        tree: ClaimTreeResult,
    ) -> OffsetCheckResult:
        """Verify raw_bytes[b0:b1].decode('utf-8') == decoded_text[c0:c1] for every span."""
        spans: list[TextSpan] = []
        for claim in tree.claims:
            spans.append(claim.span)
            spans.append(claim.header_span)
            spans.extend(claim.reference_spans)
            _collect_subclause_spans(claim.sub_clauses, spans)

        mismatches: list[str] = []
        for sp in spans:
            try:
                byte_slice = raw_bytes[sp.byte_start : sp.byte_end].decode("utf-8")
            except UnicodeDecodeError as exc:
                mismatches.append(f"Span {sp.to_dict()} invalid UTF-8 byte slice: {exc}")
                continue
            char_slice = decoded_text[sp.char_start : sp.char_end]
            if byte_slice != char_slice:
                mismatches.append(
                    f"Span {sp.to_dict()} mismatch: bytes={byte_slice!r} vs chars={char_slice!r}"
                )
        return OffsetCheckResult(spans_checked=len(spans), mismatches=tuple(mismatches))

    def verify_split_equivalence(
        self,
        raw_bytes: bytes,
        rule: JurisdictionRuleVersion | None = None,
        seed: int = 42,
        random_trials: int = 4,
    ) -> SplitEquivalenceReport:
        """Prove whole, 1-byte, mid-UTF8, and random splits yield bit-identical outputs."""
        active_rule = rule or self._rule
        modes: list[tuple[str, list[bytes]]] = [
            ("whole", [raw_bytes]),
            ("1-byte", [raw_bytes[i : i + 1] for i in range(len(raw_bytes))]),
            ("mid-multibyte", _partition_mid_multibyte(raw_bytes)),
        ]
        rng = random.Random(seed)
        for t in range(random_trials):
            modes.append((f"random-{t}", _partition_random(raw_bytes, rng)))

        baseline_canonical = ""
        baseline_tree: ClaimTreeResult | None = None
        baseline_bom = False
        baseline_text = ""
        mismatches: list[str] = []

        for mode_name, chunks in modes:
            tree, val, quar, bom, decoded_text = self.run_pipeline_on_chunks(
                chunks=chunks,
                rule=active_rule,
                dossier_id="split-eval",
            )
            canonical = json.dumps(
                {
                    "tree": tree.to_dict(),
                    "validation": val.to_dict(),
                    "quarantine": quar.to_dict(),
                    "bom": bom,
                },
                sort_keys=True,
                ensure_ascii=False,
            )
            if not baseline_canonical:
                baseline_canonical = canonical
                baseline_tree = tree
                baseline_bom = bom
                baseline_text = decoded_text
            elif canonical != baseline_canonical:
                mismatches.append(f"Mode '{mode_name}' diverged from 'whole' baseline")

        offset_check = (
            self.verify_offsets(raw_bytes, baseline_text, baseline_tree)
            if baseline_tree is not None
            else OffsetCheckResult(spans_checked=0, mismatches=())
        )
        mismatches.extend(offset_check.mismatches)

        return SplitEquivalenceReport(
            passed=(len(mismatches) == 0),
            modes_checked=tuple(name for name, _ in modes),
            claim_count=len(baseline_tree.claims) if baseline_tree is not None else 0,
            spans_verified=offset_check.spans_checked,
            bom_detected=baseline_bom,
            mismatches=tuple(mismatches),
        )

    def run_benchmark(
        self,
        chunks: int = 1500,
        rule: JurisdictionRuleVersion | None = None,
    ) -> BenchmarkReport:
        """Measure streaming throughput, chunk P50/P95 latency, and peak memory with tracemalloc."""
        active_rule = rule or self._rule
        target_chunks = max(20, chunks)

        templates = [
            (
                "{n}. 一种电化学传感器，包括：(a) 纳米多孔电极，具有(i) 导电基底；"
                "以及(b) 信号调理电路。\n"
            ),
            (
                "{n}. A photonic routing switch comprising: (a) an optical waveguide with "
                "(i) a silicon phase shifter; and (b) a thermal controller.\n"
            ),
            (
                "請求項{n} 磁気共鳴装置であって、(a) 超伝導コイルと、(b) 受信アンプとを備える装置。\n"
            ),
            (
                "Anspruch {n}. Eine Wärmepumpe mit: (a) einem Verdichter und "
                "(b) einem Druckventil für Überdruck.\n"
            ),
        ]

        claim_chunks: list[bytes] = []
        claim_num = 1
        while len(claim_chunks) < target_chunks:
            tmpl = templates[(claim_num - 1) % len(templates)]
            raw = tmpl.format(n=claim_num).encode("utf-8")
            mid = max(1, len(raw) // 2)
            claim_chunks.append(raw[:mid])
            if len(claim_chunks) < target_chunks:
                claim_chunks.append(raw[mid:])
            claim_num += 1

        # Ensure final chunk ends a complete sentence so EOF does not quarantine tail.
        claim_chunks[-1] = claim_chunks[-1] + b"\n"

        tracemalloc.start()
        try:
            decoder = IncrementalOffsetDecoder(strip_leading_bom=True)
            scanner = IncrementalClauseScanner()
            bay = MalformedClaimBay(dossier_id="bench-dossier", rule=active_rule)
            fsm = PatentDependencyFSM(dossier_id="bench-dossier", rule=active_rule, quarantine_bay=bay)
            validator = AntecedentValidator(
                dossier_id="bench-dossier",
                rule=active_rule,
                policy=EmitPolicy.EARLY_EMIT,
                quarantine_bay=bay,
            )

            latencies_ms: list[float] = []
            total_bytes = 0
            t_start = time.perf_counter()
            last_idx = len(claim_chunks) - 1
            for idx, chunk in enumerate(claim_chunks):
                is_last = idx == last_idx
                c0 = time.perf_counter()
                step = decoder.feed(chunk, is_eof=is_last)
                tokens = scanner.feed(step.chars, is_eof=is_last)
                for claim in fsm.feed(tokens):
                    validator.submit_claim(claim)
                latencies_ms.append((time.perf_counter() - c0) * 1000.0)
                total_bytes += len(chunk)

            tree = fsm.build_tree()
            validator.finalize()
            elapsed_ms = max(0.001, (time.perf_counter() - t_start) * 1000.0)
            current_mem, peak_mem = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        sorted_lat = sorted(latencies_ms)
        p50_idx = int(0.50 * (len(sorted_lat) - 1))
        p95_idx = int(0.95 * (len(sorted_lat) - 1))
        elapsed_sec = elapsed_ms / 1000.0

        return BenchmarkReport(
            chunks_processed=len(claim_chunks),
            total_bytes=total_bytes,
            claims_parsed=len(tree.claims),
            elapsed_ms=elapsed_ms,
            chunks_per_sec=len(claim_chunks) / elapsed_sec,
            bytes_per_sec=total_bytes / elapsed_sec,
            p50_chunk_ms=sorted_lat[p50_idx],
            p95_chunk_ms=sorted_lat[p95_idx],
            peak_memory_bytes=peak_mem,
            current_memory_bytes=current_mem,
        )

    def run_multilingual_fuzz(
        self,
        cases: int = 36,
        seed: int = 42,
        rule: JurisdictionRuleVersion | None = None,
    ) -> FuzzReport:
        """Run deterministic multilingual & malformed-stream fuzz scenarios."""
        active_rule = rule or self._rule
        rng = random.Random(seed)
        counts: Counter[str] = Counter()
        passed = 0
        eq_failures = 0
        total_quarantined = 0
        failures: list[str] = []

        for idx in range(cases):
            res = self._run_single_fuzz_case(idx, rng, active_rule)
            if res.passed:
                passed += 1
            else:
                if "equivalence" in res.detail:
                    eq_failures += 1
                if len(failures) < 10:
                    failures.append(f"case#{idx}({res.category}): {res.detail}")
            total_quarantined += res.quarantined_count
            for code in res.error_codes:
                counts[code] += 1

        return FuzzReport(
            seed=seed,
            total_cases=cases,
            passed_cases=passed,
            equivalence_failures=eq_failures,
            total_quarantined=total_quarantined,
            counts_by_code=dict(counts),
            sample_failures=tuple(failures),
        )

    def _run_single_fuzz_case(
        self,
        case_id: int,
        rng: random.Random,
        rule: JurisdictionRuleVersion,
    ) -> FuzzCaseResult:
        cat_idx = case_id % 6

        if cat_idx == 0:
            # BOM + multilingual + 4-byte emoji/CJK + combining mark split equivalence.
            payload = (
                b"\xef\xbb\xbf"
                + (
                    "1. 一种带有e\u0301标记与𠀀符号的装置，包括：(a) 壳体和(i) 传感器。\n"
                    "2. 如权利要求1所述的装置，其特征在于，所述传感器耦合至所述壳体。\n"
                    "Anspruch 3. Gerät nach Anspruch 1 oder 2 mit Überdruckventil.\n"
                ).encode("utf-8")
            )
            eq = self.verify_split_equivalence(payload, rule=rule, seed=case_id + 10, random_trials=2)
            return FuzzCaseResult(
                case_id=case_id,
                category="bom_multilingual_split",
                passed=eq.passed and eq.bom_detected and eq.claim_count == 3,
                claims_parsed=eq.claim_count,
                quarantined_count=0,
                error_codes=(),
                detail="ok" if eq.passed else f"equivalence mismatch: {eq.mismatches[:1]}",
            )

        if cat_idx == 1:
            # Corrupted UTF-8 bytes inside claim 1 followed by valid claim 2.
            bad_seq = rng.choice([b"\xff\xfe", b"\x80\xbf", b"\xc0\xaf", b"\xe6\x9d"])
            payload = (
                b"1. A sensor "
                + bad_seq
                + b" broken fragment.\n"
                + "2. 一种独立的光学模块，包括发射器。\n".encode("utf-8")
            )
            tree, _, quar, _, _ = self.run_pipeline_on_chunks(
                _partition_random(payload, rng), rule=rule
            )
            codes = tuple(r.code.value for r in quar.records)
            ok = (
                len(tree.claims) == 1
                and tree.claims[0].claim_number == 2
                and "INVALID_UTF8_SEQUENCE" in codes
            )
            return FuzzCaseResult(
                case_id=case_id,
                category="invalid_utf8_resync",
                passed=ok,
                claims_parsed=len(tree.claims),
                quarantined_count=quar.total_records,
                error_codes=codes,
                detail="ok" if ok else "failed to isolate invalid UTF-8 and recover claim 2",
            )

        if cat_idx == 2:
            # Deep nesting bomb exceeding max_nesting_depth followed by valid claim 2.
            depth = rule.max_nesting_depth + rng.randint(2, 6)
            payload = (
                f"1. Device with {'(' * depth}nested{')' * depth}.\n"
                "2. A valid recovery apparatus comprising a frame.\n"
            ).encode("utf-8")
            tree, _, quar, _, _ = self.run_pipeline_on_chunks(
                _partition_random(payload, rng), rule=rule
            )
            codes = tuple(r.code.value for r in quar.records)
            ok = (
                len(tree.claims) == 1
                and tree.claims[0].claim_number == 2
                and "MAX_DEPTH_EXCEEDED" in codes
            )
            return FuzzCaseResult(
                case_id=case_id,
                category="deep_nesting_bomb",
                passed=ok,
                claims_parsed=len(tree.claims),
                quarantined_count=quar.total_records,
                error_codes=codes,
                detail="ok" if ok else "failed to quarantine deep nesting bomb",
            )

        if cat_idx == 3:
            # Unclosed sub-clause in claim 1 + truncated EOF claim 2.
            payload = (
                "1. An apparatus with (unclosed sub-clause without end\n"
                "2. A truncated claim without terminal punctuation"
            ).encode("utf-8")
            tree, _, quar, _, _ = self.run_pipeline_on_chunks(
                _partition_random(payload, rng), rule=rule
            )
            codes = tuple(r.code.value for r in quar.records)
            ok = "UNCLOSED_SUBCLAUSE" in codes and "TRUNCATED_EOF_CLAIM" in codes
            return FuzzCaseResult(
                case_id=case_id,
                category="unclosed_and_truncated_eof",
                passed=ok,
                claims_parsed=len(tree.claims),
                quarantined_count=quar.total_records,
                error_codes=codes,
                detail="ok" if ok else f"missing expected quarantine codes: {codes}",
            )

        if cat_idx == 4:
            # Cyclic & multi-dep-on-multi-dep graph violations.
            payload = (
                "1. A base module comprising a valve.\n"
                "2. The module according to claim 1 or 3.\n"
                "3. The module according to claim 1 or 2.\n"
            ).encode("utf-8")
            tree, val, quar, _, _ = self.run_pipeline_on_chunks(
                _partition_random(payload, rng), rule=rule
            )
            codes = tuple(f.code.value for f in val.findings)
            ok = (
                not val.is_valid
                and "CYCLIC_DEPENDENCY" in codes
                and "FORWARD_REFERENCE" in codes
            )
            return FuzzCaseResult(
                case_id=case_id,
                category="graph_cycle_and_forward_ref",
                passed=ok,
                claims_parsed=len(tree.claims),
                quarantined_count=quar.total_records,
                error_codes=codes,
                detail="ok" if ok else f"unexpected validation codes: {codes}",
            )

        # cat_idx == 5: Escaped quotes with embedded fake parens & semicolons under random splits.
        payload = (
            '1. A compiler tokenizing "quoted \\"(not a clause; )\\" literal" and (a) an AST node.\n'
            "2. The compiler according to claim 1, wherein said AST node stores metadata.\n"
        ).encode("utf-8")
        eq = self.verify_split_equivalence(payload, rule=rule, seed=case_id + 99, random_trials=2)
        return FuzzCaseResult(
            case_id=case_id,
            category="escaped_quotes_split",
            passed=eq.passed and eq.claim_count == 2,
            claims_parsed=eq.claim_count,
            quarantined_count=0,
            error_codes=(),
            detail="ok" if eq.passed else f"equivalence failure on escaped quotes: {eq.mismatches}",
        )
