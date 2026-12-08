"""Bounded multi-application dossier stream intake with backpressure and deduplication."""

from __future__ import annotations

from collections import deque
import hashlib
import threading

from patent_claim_parser.dossier_intake.contracts import (
    BackpressureState,
    ChunkReceipt,
    DossierIntakeConfig,
    DossierStreamStats,
    IntakeError,
    IntakeErrorCode,
    IntakeSessionStatus,
    QueuedChunk,
)


class _DossierBuffer:
    """Thread-safe bounded queue for one patent dossier."""

    def __init__(self, dossier_id: str, jurisdiction: str, rule_version: int) -> None:
        self.lock = threading.Lock()
        self.queue: deque[QueuedChunk] = deque()
        self.stats = DossierStreamStats(
            dossier_id=dossier_id,
            jurisdiction=jurisdiction,
            rule_version=rule_version,
            status=IntakeSessionStatus.OPEN,
        )


class DossierIntakeManager:
    """Manages concurrent patent dossier streams with strict memory caps."""

    def __init__(self, config: DossierIntakeConfig | None = None) -> None:
        self._config = config or DossierIntakeConfig()
        self._registry_lock = threading.Lock()
        self._dossiers: dict[str, _DossierBuffer] = {}

    @property
    def config(self) -> DossierIntakeConfig:
        return self._config

    def open_dossier(
        self,
        dossier_id: str,
        jurisdiction: str,
        rule_version: int,
    ) -> DossierStreamStats:
        """Register a new dossier stream pinned to a jurisdiction rule version."""
        cleaned_id = dossier_id.strip()
        if not cleaned_id:
            raise IntakeError(
                IntakeErrorCode.DOSSIER_NOT_FOUND,
                "dossier_id must be non-empty",
                dossier_id=dossier_id,
            )
        with self._registry_lock:
            if cleaned_id in self._dossiers:
                raise IntakeError(
                    IntakeErrorCode.DOSSIER_ALREADY_EXISTS,
                    f"Dossier '{cleaned_id}' is already registered",
                    dossier_id=cleaned_id,
                )
            if len(self._dossiers) >= self._config.max_active_dossiers:
                self._evict_closed_locked()
                if len(self._dossiers) >= self._config.max_active_dossiers:
                    raise IntakeError(
                        IntakeErrorCode.BUFFER_CAPACITY_EXCEEDED,
                        "Maximum active dossiers reached",
                        dossier_id=cleaned_id,
                    )
            buf = _DossierBuffer(
                dossier_id=cleaned_id,
                jurisdiction=jurisdiction.upper(),
                rule_version=rule_version,
            )
            self._dossiers[cleaned_id] = buf
            return self._snapshot_stats(buf.stats)

    def ingest_chunk(
        self,
        dossier_id: str,
        payload: bytes,
        seq: int | None = None,
        is_eof: bool = False,
    ) -> ChunkReceipt:
        """Accept a raw byte chunk with sequence validation, deduplication, and backpressure."""
        buf = self._get_buffer(dossier_id)
        payload_len = len(payload)
        if payload_len > self._config.max_chunk_bytes:
            raise IntakeError(
                IntakeErrorCode.CHUNK_TOO_LARGE,
                f"Chunk size {payload_len} exceeds max_chunk_bytes {self._config.max_chunk_bytes}",
                dossier_id=dossier_id,
            )
        digest = hashlib.sha256(payload).hexdigest()

        with buf.lock:
            stats = buf.stats
            if stats.status == IntakeSessionStatus.INVALIDATED:
                raise IntakeError(
                    IntakeErrorCode.DOSSIER_INVALIDATED,
                    f"Dossier '{dossier_id}' was invalidated by a rule version change",
                    dossier_id=dossier_id,
                )

            expected_seq = stats.last_seq + 1
            effective_seq = expected_seq if seq is None else seq

            if effective_seq <= stats.last_seq:
                prior_hash = stats.seen_hashes.get(effective_seq)
                if prior_hash == digest:
                    stats.deduplicated_chunks += 1
                    bp = self._compute_backpressure(stats.buffered_bytes)
                    return ChunkReceipt(
                        dossier_id=dossier_id,
                        seq=effective_seq,
                        accepted_bytes=0,
                        buffered_bytes=stats.buffered_bytes,
                        deduplicated=True,
                        backpressure=bp,
                        status=stats.status,
                    )
                raise IntakeError(
                    IntakeErrorCode.DUPLICATE_SEQUENCE_CONFLICT,
                    f"Sequence {effective_seq} already seen with a different payload digest",
                    dossier_id=dossier_id,
                )

            if stats.status == IntakeSessionStatus.CLOSED_EOF:
                # A concurrent/retried last packet carries the same EOF payload: replay
                # the terminal acknowledgement exactly once instead of rejecting it. The
                # winning attempt is the only one that enqueues and finalizes the EOF.
                if is_eof and stats.eof_payload_sha256 == digest:
                    stats.deduplicated_chunks += 1
                    bp = self._compute_backpressure(stats.buffered_bytes)
                    return ChunkReceipt(
                        dossier_id=dossier_id,
                        seq=stats.eof_seq if stats.eof_seq is not None else effective_seq,
                        accepted_bytes=0,
                        buffered_bytes=stats.buffered_bytes,
                        deduplicated=True,
                        backpressure=bp,
                        status=stats.status,
                    )
                raise IntakeError(
                    IntakeErrorCode.DOSSIER_CLOSED,
                    f"Dossier '{dossier_id}' has already received EOF",
                    dossier_id=dossier_id,
                )

            if effective_seq != expected_seq:
                raise IntakeError(
                    IntakeErrorCode.OUT_OF_ORDER_SEQUENCE,
                    f"Expected sequence {expected_seq}, got {effective_seq}",
                    dossier_id=dossier_id,
                )

            projected = stats.buffered_bytes + payload_len
            if projected > self._config.max_buffer_bytes:
                stats.backpressure_events += 1
                stats.status = IntakeSessionStatus.PAUSED_BACKPRESSURE
                raise IntakeError(
                    IntakeErrorCode.BUFFER_CAPACITY_EXCEEDED,
                    f"Buffered bytes {projected} would exceed max_buffer_bytes "
                    f"{self._config.max_buffer_bytes}",
                    dossier_id=dossier_id,
                )

            chunk = QueuedChunk(
                dossier_id=dossier_id,
                seq=effective_seq,
                payload=payload,
                payload_sha256=digest,
                is_eof=is_eof,
            )
            buf.queue.append(chunk)
            stats.buffered_bytes = projected
            stats.total_ingested_bytes += payload_len
            if projected > stats.peak_buffered_bytes:
                stats.peak_buffered_bytes = projected
            stats.accepted_chunks += 1
            stats.last_seq = effective_seq
            stats.seen_hashes[effective_seq] = digest
            if len(stats.seen_hashes) > 4096:
                oldest_seq = min(stats.seen_hashes)
                del stats.seen_hashes[oldest_seq]
            if is_eof:
                stats.eof_seq = effective_seq
                stats.eof_payload_sha256 = digest

            bp = self._compute_backpressure(stats.buffered_bytes)
            if bp == BackpressureState.HIGH_WATERMARK:
                stats.backpressure_events += 1
                stats.status = (
                    IntakeSessionStatus.CLOSED_EOF
                    if is_eof
                    else IntakeSessionStatus.PAUSED_BACKPRESSURE
                )
            elif is_eof:
                stats.status = IntakeSessionStatus.CLOSED_EOF
            else:
                stats.status = IntakeSessionStatus.OPEN

            return ChunkReceipt(
                dossier_id=dossier_id,
                seq=effective_seq,
                accepted_bytes=payload_len,
                buffered_bytes=stats.buffered_bytes,
                deduplicated=False,
                backpressure=bp,
                status=stats.status,
            )

    def drain_chunks(self, dossier_id: str, max_chunks: int = 64) -> list[QueuedChunk]:
        """Pop up to max_chunks buffered items and relieve backpressure."""
        buf = self._get_buffer(dossier_id)
        drained: list[QueuedChunk] = []
        with buf.lock:
            count = 0
            while buf.queue and count < max_chunks:
                item = buf.queue.popleft()
                drained.append(item)
                buf.stats.buffered_bytes -= len(item.payload)
                buf.stats.total_drained_bytes += len(item.payload)
                count += 1
            if (
                buf.stats.status == IntakeSessionStatus.PAUSED_BACKPRESSURE
                and buf.stats.buffered_bytes < self._config.high_watermark_bytes
            ):
                buf.stats.status = IntakeSessionStatus.OPEN
        return drained

    def invalidate_jurisdiction_sessions(
        self,
        jurisdiction: str,
        min_rule_version: int,
    ) -> list[str]:
        """Invalidate all open sessions in a jurisdiction pinned to an older rule version."""
        target = jurisdiction.upper()
        invalidated: list[str] = []
        with self._registry_lock:
            buffers = list(self._dossiers.values())
        for buf in buffers:
            with buf.lock:
                if (
                    buf.stats.jurisdiction == target
                    and buf.stats.rule_version < min_rule_version
                    and buf.stats.status
                    in (IntakeSessionStatus.OPEN, IntakeSessionStatus.PAUSED_BACKPRESSURE)
                ):
                    buf.stats.status = IntakeSessionStatus.INVALIDATED
                    buf.queue.clear()
                    buf.stats.buffered_bytes = 0
                    invalidated.append(buf.stats.dossier_id)
        return invalidated

    def get_stats(self, dossier_id: str) -> DossierStreamStats:
        """Return a copy of current intake metrics for a dossier."""
        buf = self._get_buffer(dossier_id)
        with buf.lock:
            return self._snapshot_stats(buf.stats)

    def list_active_dossiers(self) -> list[str]:
        """List all registered dossier identifiers."""
        with self._registry_lock:
            return sorted(self._dossiers.keys())

    def _get_buffer(self, dossier_id: str) -> _DossierBuffer:
        with self._registry_lock:
            buf = self._dossiers.get(dossier_id)
        if buf is None:
            raise IntakeError(
                IntakeErrorCode.DOSSIER_NOT_FOUND,
                f"Dossier '{dossier_id}' not found",
                dossier_id=dossier_id,
            )
        return buf

    def _compute_backpressure(self, buffered_bytes: int) -> BackpressureState:
        if buffered_bytes >= self._config.high_watermark_bytes:
            return BackpressureState.HIGH_WATERMARK
        return BackpressureState.NORMAL

    def _evict_closed_locked(self) -> None:
        removable = [
            did
            for did, buf in self._dossiers.items()
            if buf.stats.status in (IntakeSessionStatus.CLOSED_EOF, IntakeSessionStatus.INVALIDATED)
            and not buf.queue
        ]
        for did in removable[: max(1, len(removable) // 2)]:
            del self._dossiers[did]

    @staticmethod
    def _snapshot_stats(stats: DossierStreamStats) -> DossierStreamStats:
        return DossierStreamStats(
            dossier_id=stats.dossier_id,
            jurisdiction=stats.jurisdiction,
            rule_version=stats.rule_version,
            status=stats.status,
            buffered_bytes=stats.buffered_bytes,
            total_ingested_bytes=stats.total_ingested_bytes,
            total_drained_bytes=stats.total_drained_bytes,
            peak_buffered_bytes=stats.peak_buffered_bytes,
            accepted_chunks=stats.accepted_chunks,
            deduplicated_chunks=stats.deduplicated_chunks,
            backpressure_events=stats.backpressure_events,
            last_seq=stats.last_seq,
            seen_hashes=dict(stats.seen_hashes),
            eof_seq=stats.eof_seq,
            eof_payload_sha256=stats.eof_payload_sha256,
        )
