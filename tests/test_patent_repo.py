"""Unit tests for SQLite WAL patent repository, optimistic locking, and idempotency."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from patent_claim_parser.patent_repo import (
    IdempotencyConflictError,
    JurisdictionRuleUpdate,
    OptimisticLockError,
    PatentRepository,
    RepoError,
)


class TestPatentRepo(unittest.TestCase):
    def test_wal_mode_and_seeded_jurisdictions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = PatentRepository(Path(tmp) / "claims.db")
            try:
                self.assertEqual(repo.get_journal_mode(), "wal")
                rules = {r.jurisdiction: r for r in repo.list_jurisdiction_rules()}
                self.assertEqual(set(rules.keys()), {"CNIPA", "USPTO", "EPO", "JPO"})
                self.assertFalse(rules["CNIPA"].allow_multi_dep_on_multi_dep)
                self.assertTrue(rules["EPO"].allow_multi_dep_on_multi_dep)
            finally:
                repo.close()

    def test_optimistic_lock_rejects_stale_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = PatentRepository(Path(tmp) / "claims.db")
            try:
                r1 = repo.get_jurisdiction_rule("CNIPA")
                self.assertEqual(r1.revision, 1)
                r2, _ = repo.update_jurisdiction_rule(
                    JurisdictionRuleUpdate(
                        jurisdiction="CNIPA",
                        expected_revision=1,
                        allow_multi_dep_on_multi_dep=True,
                        max_nesting_depth=7,
                    )
                )
                self.assertEqual(r2.version, 2)
                self.assertEqual(r2.revision, 2)
                self.assertTrue(r2.allow_multi_dep_on_multi_dep)

                with self.assertRaises(OptimisticLockError) as ctx:
                    repo.update_jurisdiction_rule(
                        JurisdictionRuleUpdate(
                            jurisdiction="CNIPA",
                            expected_revision=1,
                            allow_multi_dep_on_multi_dep=False,
                        )
                    )
                self.assertEqual(ctx.exception.actual_revision, 2)
            finally:
                repo.close()

    def test_rule_update_invalidates_open_stale_sessions_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = PatentRepository(Path(tmp) / "claims.db")
            try:
                repo.upsert_dossier_checkpoint("CN-OPEN", "CNIPA", 1, 1, "STREAMING", 40, 20, 1)
                repo.upsert_dossier_checkpoint("CN-DONE", "CNIPA", 1, 1, "COMPLETED", 80, 40, 2)
                repo.upsert_dossier_checkpoint("US-OPEN", "USPTO", 1, 1, "OPEN", 0, 0, -1)

                new_rule, invalidated = repo.update_jurisdiction_rule(
                    JurisdictionRuleUpdate(
                        jurisdiction="CNIPA",
                        expected_revision=1,
                        allow_multi_dep_on_multi_dep=True,
                    )
                )
                self.assertEqual(new_rule.version, 2)
                self.assertEqual(invalidated, ["CN-OPEN"])
                self.assertEqual(repo.get_dossier_checkpoint("CN-OPEN").status, "INVALIDATED")
                self.assertEqual(repo.get_dossier_checkpoint("CN-DONE").status, "COMPLETED")
                self.assertEqual(repo.get_dossier_checkpoint("US-OPEN").status, "OPEN")

                audits = repo.list_invalidations("CN-OPEN")
                self.assertEqual(len(audits), 1)
                self.assertEqual((audits[0].old_version, audits[0].new_version), (1, 2))
            finally:
                repo.close()

    def test_idempotent_claim_commit_replay_and_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = PatentRepository(Path(tmp) / "claims.db")
            try:
                payload = {"claims": [{"num": 1, "kind": "INDEPENDENT"}]}
                first = repo.commit_claim_tree("key-1", "D1", "USPTO", 1, payload)
                self.assertFalse(first.replayed)

                replay = repo.commit_claim_tree("key-1", "D1", "USPTO", 1, payload)
                self.assertTrue(replay.replayed)
                self.assertEqual(replay.payload_hash, first.payload_hash)

                with self.assertRaises(IdempotencyConflictError):
                    repo.commit_claim_tree("key-1", "D1", "USPTO", 1, {"claims": [{"num": 99}]})
            finally:
                repo.close()

    def test_checkpoint_upsert_persists_across_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "persist.db"
            repo1 = PatentRepository(db_file)
            repo1.upsert_dossier_checkpoint("D-PERSIST", "JPO", 1, 1, "STREAMING", 256, 100, 4)
            repo1.commit_claim_tree("k-persist", "D-PERSIST", "JPO", 1, {"count": 2})
            repo1.close()

            repo2 = PatentRepository(db_file)
            try:
                cp = repo2.get_dossier_checkpoint("D-PERSIST")
                self.assertIsNotNone(cp)
                self.assertEqual((cp.bytes_consumed, cp.chars_emitted, cp.last_chunk_seq), (256, 100, 4))
                latest = repo2.get_latest_commit("D-PERSIST")
                self.assertIsNotNone(latest)
                self.assertEqual(latest.idempotency_key, "k-persist")
            finally:
                repo2.close()

    def test_unknown_jurisdiction_raises_repo_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = PatentRepository(Path(tmp) / "claims.db")
            try:
                with self.assertRaises(RepoError):
                    repo.get_jurisdiction_rule("WIPO_UNKNOWN")
            finally:
                repo.close()


if __name__ == "__main__":
    unittest.main()
