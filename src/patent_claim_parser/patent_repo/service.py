"""SQLite WAL repository for versioned jurisdiction rules and claim-tree commits."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading

from patent_claim_parser.patent_repo.contracts import (
    ClaimCommitRecord,
    DossierCheckpoint,
    IdempotencyConflictError,
    JurisdictionRuleUpdate,
    JurisdictionRuleVersion,
    OptimisticLockError,
    RepoError,
    SessionInvalidationRecord,
)

_DEFAULT_RULES: tuple[tuple[str, bool, bool, int, bool, int], ...] = (
    ("CNIPA", False, False, 6, True, 32768),
    ("USPTO", False, False, 6, True, 32768),
    ("EPO", True, False, 8, True, 49152),
    ("JPO", False, False, 6, True, 32768),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class PatentRepository:
    """Thread-safe SQLite WAL repository with optimistic locking and idempotent commits."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else ""

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jurisdiction_rules (
                    jurisdiction TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    revision INTEGER NOT NULL,
                    allow_multi_dep_on_multi_dep INTEGER NOT NULL,
                    allow_forward_reference INTEGER NOT NULL,
                    max_nesting_depth INTEGER NOT NULL,
                    require_antecedent_basis INTEGER NOT NULL,
                    max_claim_bytes INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dossier_sessions (
                    dossier_id TEXT PRIMARY KEY,
                    jurisdiction TEXT NOT NULL,
                    pinned_version INTEGER NOT NULL,
                    pinned_revision INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    bytes_consumed INTEGER NOT NULL,
                    chars_emitted INTEGER NOT NULL,
                    last_chunk_seq INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS claim_commits (
                    idempotency_key TEXT PRIMARY KEY,
                    dossier_id TEXT NOT NULL,
                    jurisdiction TEXT NOT NULL,
                    rule_version INTEGER NOT NULL,
                    payload_hash TEXT NOT NULL,
                    claim_tree_json TEXT NOT NULL,
                    committed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS invalidation_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dossier_id TEXT NOT NULL,
                    jurisdiction TEXT NOT NULL,
                    old_version INTEGER NOT NULL,
                    new_version INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    invalidated_at TEXT NOT NULL
                );
                """
            )
            now = _utc_now()
            for jur, multi_dep, fwd, depth, antec, max_bytes in _DEFAULT_RULES:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO jurisdiction_rules (
                        jurisdiction, version, revision,
                        allow_multi_dep_on_multi_dep, allow_forward_reference,
                        max_nesting_depth, require_antecedent_basis,
                        max_claim_bytes, updated_at
                    ) VALUES (?, 1, 1, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        jur,
                        int(multi_dep),
                        int(fwd),
                        depth,
                        int(antec),
                        max_bytes,
                        now,
                    ),
                )

    def get_jurisdiction_rule(self, jurisdiction: str) -> JurisdictionRuleVersion:
        """Load the currently active rule version for a jurisdiction."""
        key = jurisdiction.strip().upper()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jurisdiction_rules WHERE jurisdiction = ?",
                (key,),
            ).fetchone()
        if row is None:
            raise RepoError(f"Unknown jurisdiction: {jurisdiction}")
        return self._row_to_rule(row)

    def list_jurisdiction_rules(self) -> list[JurisdictionRuleVersion]:
        """Return all persisted jurisdiction rules ordered by name."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jurisdiction_rules ORDER BY jurisdiction ASC"
            ).fetchall()
        return [self._row_to_rule(r) for r in rows]

    def update_jurisdiction_rule(
        self,
        update: JurisdictionRuleUpdate,
    ) -> tuple[JurisdictionRuleVersion, list[str]]:
        """Atomically update a jurisdiction rule with optimistic lock and invalidate stale sessions."""
        key = update.jurisdiction.strip().upper()
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM jurisdiction_rules WHERE jurisdiction = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    raise RepoError(f"Unknown jurisdiction: {update.jurisdiction}")
                actual_revision = int(row["revision"])
                if actual_revision != update.expected_revision:
                    raise OptimisticLockError(key, update.expected_revision, actual_revision)

                new_version = int(row["version"]) + 1
                new_revision = actual_revision + 1
                cursor = self._conn.execute(
                    """
                    UPDATE jurisdiction_rules
                    SET version = ?,
                        revision = ?,
                        allow_multi_dep_on_multi_dep = ?,
                        allow_forward_reference = ?,
                        max_nesting_depth = ?,
                        require_antecedent_basis = ?,
                        max_claim_bytes = ?,
                        updated_at = ?
                    WHERE jurisdiction = ? AND revision = ?
                    """,
                    (
                        new_version,
                        new_revision,
                        int(update.allow_multi_dep_on_multi_dep),
                        int(update.allow_forward_reference),
                        update.max_nesting_depth,
                        int(update.require_antecedent_basis),
                        update.max_claim_bytes,
                        now,
                        key,
                        update.expected_revision,
                    ),
                )
                if cursor.rowcount != 1:
                    raise OptimisticLockError(key, update.expected_revision, actual_revision)

                stale_rows = self._conn.execute(
                    """
                    SELECT dossier_id, pinned_version
                    FROM dossier_sessions
                    WHERE jurisdiction = ?
                      AND pinned_version < ?
                      AND status IN ('OPEN', 'STREAMING')
                    """,
                    (key, new_version),
                ).fetchall()

                invalidated_ids: list[str] = []
                for srow in stale_rows:
                    did = str(srow["dossier_id"])
                    old_ver = int(srow["pinned_version"])
                    self._conn.execute(
                        """
                        UPDATE dossier_sessions
                        SET status = 'INVALIDATED', updated_at = ?
                        WHERE dossier_id = ?
                        """,
                        (now, did),
                    )
                    self._conn.execute(
                        """
                        INSERT INTO invalidation_audit (
                            dossier_id, jurisdiction, old_version, new_version,
                            reason, invalidated_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            did,
                            key,
                            old_ver,
                            new_version,
                            "Jurisdiction examination rule updated",
                            now,
                        ),
                    )
                    invalidated_ids.append(did)

                updated_row = self._conn.execute(
                    "SELECT * FROM jurisdiction_rules WHERE jurisdiction = ?",
                    (key,),
                ).fetchone()
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        return self._row_to_rule(updated_row), invalidated_ids

    def upsert_dossier_checkpoint(
        self,
        dossier_id: str,
        jurisdiction: str,
        pinned_version: int,
        pinned_revision: int,
        status: str,
        bytes_consumed: int,
        chars_emitted: int,
        last_chunk_seq: int,
    ) -> DossierCheckpoint:
        """Persist or update a streaming dossier checkpoint."""
        now = _utc_now()
        jur = jurisdiction.strip().upper()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO dossier_sessions (
                        dossier_id, jurisdiction, pinned_version, pinned_revision,
                        status, bytes_consumed, chars_emitted, last_chunk_seq, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(dossier_id) DO UPDATE SET
                        status = excluded.status,
                        bytes_consumed = excluded.bytes_consumed,
                        chars_emitted = excluded.chars_emitted,
                        last_chunk_seq = excluded.last_chunk_seq,
                        updated_at = excluded.updated_at
                    """,
                    (
                        dossier_id,
                        jur,
                        pinned_version,
                        pinned_revision,
                        status,
                        bytes_consumed,
                        chars_emitted,
                        last_chunk_seq,
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return DossierCheckpoint(
            dossier_id=dossier_id,
            jurisdiction=jur,
            pinned_version=pinned_version,
            pinned_revision=pinned_revision,
            status=status,
            bytes_consumed=bytes_consumed,
            chars_emitted=chars_emitted,
            last_chunk_seq=last_chunk_seq,
            updated_at=now,
        )

    def get_dossier_checkpoint(self, dossier_id: str) -> DossierCheckpoint | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM dossier_sessions WHERE dossier_id = ?",
                (dossier_id,),
            ).fetchone()
        if row is None:
            return None
        return DossierCheckpoint(
            dossier_id=str(row["dossier_id"]),
            jurisdiction=str(row["jurisdiction"]),
            pinned_version=int(row["pinned_version"]),
            pinned_revision=int(row["pinned_revision"]),
            status=str(row["status"]),
            bytes_consumed=int(row["bytes_consumed"]),
            chars_emitted=int(row["chars_emitted"]),
            last_chunk_seq=int(row["last_chunk_seq"]),
            updated_at=str(row["updated_at"]),
        )

    def commit_claim_tree(
        self,
        idempotency_key: str,
        dossier_id: str,
        jurisdiction: str,
        rule_version: int,
        claim_tree_payload: dict[str, object],
    ) -> ClaimCommitRecord:
        """Idempotently commit a parsed claim tree keyed by idempotency_key."""
        canonical_json = json.dumps(claim_tree_payload, sort_keys=True, ensure_ascii=False)
        payload_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
        now = _utc_now()
        jur = jurisdiction.strip().upper()

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM claim_commits WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    if str(existing["payload_hash"]) != payload_hash:
                        raise IdempotencyConflictError(idempotency_key)
                    self._conn.execute("COMMIT")
                    return ClaimCommitRecord(
                        idempotency_key=str(existing["idempotency_key"]),
                        dossier_id=str(existing["dossier_id"]),
                        jurisdiction=str(existing["jurisdiction"]),
                        rule_version=int(existing["rule_version"]),
                        payload_hash=str(existing["payload_hash"]),
                        claim_tree_json=str(existing["claim_tree_json"]),
                        committed_at=str(existing["committed_at"]),
                        replayed=True,
                    )

                self._conn.execute(
                    """
                    INSERT INTO claim_commits (
                        idempotency_key, dossier_id, jurisdiction,
                        rule_version, payload_hash, claim_tree_json, committed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        idempotency_key,
                        dossier_id,
                        jur,
                        rule_version,
                        payload_hash,
                        canonical_json,
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        return ClaimCommitRecord(
            idempotency_key=idempotency_key,
            dossier_id=dossier_id,
            jurisdiction=jur,
            rule_version=rule_version,
            payload_hash=payload_hash,
            claim_tree_json=canonical_json,
            committed_at=now,
            replayed=False,
        )

    def get_latest_commit(self, dossier_id: str) -> ClaimCommitRecord | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM claim_commits
                WHERE dossier_id = ?
                ORDER BY committed_at DESC
                LIMIT 1
                """,
                (dossier_id,),
            ).fetchone()
        if row is None:
            return None
        return ClaimCommitRecord(
            idempotency_key=str(row["idempotency_key"]),
            dossier_id=str(row["dossier_id"]),
            jurisdiction=str(row["jurisdiction"]),
            rule_version=int(row["rule_version"]),
            payload_hash=str(row["payload_hash"]),
            claim_tree_json=str(row["claim_tree_json"]),
            committed_at=str(row["committed_at"]),
            replayed=False,
        )

    def list_invalidations(self, dossier_id: str | None = None) -> list[SessionInvalidationRecord]:
        with self._lock:
            if dossier_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM invalidation_audit WHERE dossier_id = ? ORDER BY id ASC",
                    (dossier_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM invalidation_audit ORDER BY id ASC"
                ).fetchall()
        return [
            SessionInvalidationRecord(
                dossier_id=str(r["dossier_id"]),
                jurisdiction=str(r["jurisdiction"]),
                old_version=int(r["old_version"]),
                new_version=int(r["new_version"]),
                reason=str(r["reason"]),
                invalidated_at=str(r["invalidated_at"]),
            )
            for r in rows
        ]

    @staticmethod
    def _row_to_rule(row: sqlite3.Row) -> JurisdictionRuleVersion:
        return JurisdictionRuleVersion(
            jurisdiction=str(row["jurisdiction"]),
            version=int(row["version"]),
            revision=int(row["revision"]),
            allow_multi_dep_on_multi_dep=bool(row["allow_multi_dep_on_multi_dep"]),
            allow_forward_reference=bool(row["allow_forward_reference"]),
            max_nesting_depth=int(row["max_nesting_depth"]),
            require_antecedent_basis=bool(row["require_antecedent_basis"]),
            max_claim_bytes=int(row["max_claim_bytes"]),
            updated_at=str(row["updated_at"]),
        )
