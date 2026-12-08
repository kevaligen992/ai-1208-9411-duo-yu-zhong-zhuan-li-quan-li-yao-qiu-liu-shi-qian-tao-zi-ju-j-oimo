"""Unit tests for bounded multi-application dossier intake."""

from __future__ import annotations

import threading
import unittest

from patent_claim_parser.dossier_intake import (
    BackpressureState,
    DossierIntakeConfig,
    DossierIntakeManager,
    IntakeError,
    IntakeErrorCode,
    IntakeSessionStatus,
)


class TestDossierIntake(unittest.TestCase):
    def test_open_ingest_and_drain_lifecycle(self) -> None:
        mgr = DossierIntakeManager(DossierIntakeConfig(max_buffer_bytes=128, max_chunk_bytes=64))
        stats = mgr.open_dossier("CN-001", "CNIPA", rule_version=1)
        self.assertEqual(stats.status, IntakeSessionStatus.OPEN)

        r0 = mgr.ingest_chunk("CN-001", b"1. Hello ", seq=0)
        r1 = mgr.ingest_chunk("CN-001", b"world.", seq=1, is_eof=True)
        self.assertEqual(r0.accepted_bytes, 9)
        self.assertEqual(r1.status, IntakeSessionStatus.CLOSED_EOF)

        drained = mgr.drain_chunks("CN-001")
        self.assertEqual(len(drained), 2)
        self.assertEqual(b"".join(c.payload for c in drained), b"1. Hello world.")
        after = mgr.get_stats("CN-001")
        self.assertEqual(after.buffered_bytes, 0)
        self.assertEqual(after.total_drained_bytes, 15)

    def test_backpressure_high_watermark_and_capacity_rejection(self) -> None:
        cfg = DossierIntakeConfig(max_buffer_bytes=100, high_watermark_ratio=0.8, max_chunk_bytes=60)
        mgr = DossierIntakeManager(cfg)
        mgr.open_dossier("BP-1", "USPTO", rule_version=1)

        r0 = mgr.ingest_chunk("BP-1", b"a" * 50, seq=0)
        self.assertEqual(r0.backpressure, BackpressureState.NORMAL)

        r1 = mgr.ingest_chunk("BP-1", b"b" * 35, seq=1)
        self.assertEqual(r1.backpressure, BackpressureState.HIGH_WATERMARK)
        self.assertEqual(r1.status, IntakeSessionStatus.PAUSED_BACKPRESSURE)

        with self.assertRaises(IntakeError) as ctx:
            mgr.ingest_chunk("BP-1", b"c" * 20, seq=2)
        self.assertEqual(ctx.exception.code, IntakeErrorCode.BUFFER_CAPACITY_EXCEEDED)

        mgr.drain_chunks("BP-1", max_chunks=1)
        self.assertEqual(mgr.get_stats("BP-1").status, IntakeSessionStatus.OPEN)

    def test_chunk_too_large_rejected(self) -> None:
        mgr = DossierIntakeManager(DossierIntakeConfig(max_buffer_bytes=1024, max_chunk_bytes=16))
        mgr.open_dossier("BIG-1", "EPO", rule_version=1)
        with self.assertRaises(IntakeError) as ctx:
            mgr.ingest_chunk("BIG-1", b"x" * 17, seq=0)
        self.assertEqual(ctx.exception.code, IntakeErrorCode.CHUNK_TOO_LARGE)

    def test_idempotent_duplicate_chunk_and_conflict(self) -> None:
        mgr = DossierIntakeManager()
        mgr.open_dossier("DUP-1", "CNIPA", rule_version=1)
        first = mgr.ingest_chunk("DUP-1", b"1. Claim text.", seq=0)
        self.assertFalse(first.deduplicated)

        replay = mgr.ingest_chunk("DUP-1", b"1. Claim text.", seq=0)
        self.assertTrue(replay.deduplicated)
        self.assertEqual(replay.accepted_bytes, 0)
        self.assertEqual(mgr.get_stats("DUP-1").deduplicated_chunks, 1)

        with self.assertRaises(IntakeError) as ctx:
            mgr.ingest_chunk("DUP-1", b"1. Tampered.", seq=0)
        self.assertEqual(ctx.exception.code, IntakeErrorCode.DUPLICATE_SEQUENCE_CONFLICT)

    def test_out_of_order_sequence_rejected(self) -> None:
        mgr = DossierIntakeManager()
        mgr.open_dossier("SEQ-1", "JPO", rule_version=1)
        mgr.ingest_chunk("SEQ-1", b"chunk0", seq=0)
        with self.assertRaises(IntakeError) as ctx:
            mgr.ingest_chunk("SEQ-1", b"chunk2", seq=2)
        self.assertEqual(ctx.exception.code, IntakeErrorCode.OUT_OF_ORDER_SEQUENCE)

    def test_invalidate_jurisdiction_sessions_and_concurrent_dossiers(self) -> None:
        mgr = DossierIntakeManager()
        mgr.open_dossier("CN-OLD", "CNIPA", rule_version=1)
        mgr.open_dossier("CN-NEW", "CNIPA", rule_version=2)
        mgr.open_dossier("EP-OLD", "EPO", rule_version=1)

        invalidated = mgr.invalidate_jurisdiction_sessions("CNIPA", min_rule_version=2)
        self.assertEqual(invalidated, ["CN-OLD"])
        self.assertEqual(mgr.get_stats("CN-OLD").status, IntakeSessionStatus.INVALIDATED)
        self.assertEqual(mgr.get_stats("CN-NEW").status, IntakeSessionStatus.OPEN)
        self.assertEqual(mgr.get_stats("EP-OLD").status, IntakeSessionStatus.OPEN)

        with self.assertRaises(IntakeError) as ctx:
            mgr.ingest_chunk("CN-OLD", b"late", seq=0)
        self.assertEqual(ctx.exception.code, IntakeErrorCode.DOSSIER_INVALIDATED)

        errors: list[Exception] = []

        def _worker(did: str) -> None:
            try:
                mgr.open_dossier(did, "USPTO", rule_version=1)
                for s in range(5):
                    mgr.ingest_chunk(did, f"part-{s}".encode("utf-8"), seq=s)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(f"CONC-{i}",)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
