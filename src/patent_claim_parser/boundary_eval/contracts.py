"""Data contracts for split equivalence, offset verification, benchmarking, and fuzzing."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class OffsetCheckResult:
    """Result of verifying byte vs Unicode codepoint slice identity on parsed spans."""

    spans_checked: int
    mismatches: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return len(self.mismatches) == 0


@dataclass(frozen=True)
class SplitEquivalenceReport:
    """Comparison across whole-buffer, 1-byte, mid-UTF8, and random chunk splits."""

    passed: bool
    modes_checked: tuple[str, ...]
    claim_count: int
    spans_verified: int
    bom_detected: bool
    mismatches: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "modes_checked": list(self.modes_checked),
            "claim_count": self.claim_count,
            "spans_verified": self.spans_verified,
            "bom_detected": self.bom_detected,
            "mismatches": list(self.mismatches),
        }


@dataclass(frozen=True)
class BenchmarkReport:
    """Throughput, latency percentile, and tracemalloc peak memory metrics."""

    chunks_processed: int
    total_bytes: int
    claims_parsed: int
    elapsed_ms: float
    chunks_per_sec: float
    bytes_per_sec: float
    p50_chunk_ms: float
    p95_chunk_ms: float
    peak_memory_bytes: int
    current_memory_bytes: int

    def to_dict(self) -> dict[str, object]:
        return {
            "chunks_processed": self.chunks_processed,
            "total_bytes": self.total_bytes,
            "claims_parsed": self.claims_parsed,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "chunks_per_sec": round(self.chunks_per_sec, 2),
            "bytes_per_sec": round(self.bytes_per_sec, 2),
            "p50_chunk_ms": round(self.p50_chunk_ms, 4),
            "p95_chunk_ms": round(self.p95_chunk_ms, 4),
            "peak_memory_bytes": self.peak_memory_bytes,
            "current_memory_bytes": self.current_memory_bytes,
        }


@dataclass(frozen=True)
class FuzzCaseResult:
    """Outcome of a single adversarial fuzz test case."""

    case_id: int
    category: str
    passed: bool
    claims_parsed: int
    quarantined_count: int
    error_codes: tuple[str, ...]
    detail: str


@dataclass(frozen=True)
class FuzzReport:
    """Aggregated report produced by multilingual fuzz execution."""

    seed: int
    total_cases: int
    passed_cases: int
    equivalence_failures: int
    total_quarantined: int
    counts_by_code: dict[str, int]
    sample_failures: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "seed": self.seed,
            "total_cases": self.total_cases,
            "passed_cases": self.passed_cases,
            "equivalence_failures": self.equivalence_failures,
            "total_quarantined": self.total_quarantined,
            "counts_by_code": dict(self.counts_by_code),
            "sample_failures": list(self.sample_failures),
        }
