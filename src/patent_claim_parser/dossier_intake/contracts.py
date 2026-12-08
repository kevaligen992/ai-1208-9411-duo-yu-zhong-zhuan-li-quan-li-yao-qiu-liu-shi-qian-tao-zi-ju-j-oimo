"""Data contracts and errors for bounded patent dossier stream intake."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class IntakeSessionStatus(str, Enum):
    """Lifecycle status of an active dossier intake stream."""

    OPEN = "OPEN"
    PAUSED_BACKPRESSURE = "PAUSED_BACKPRESSURE"
    CLOSED_EOF = "CLOSED_EOF"
    INVALIDATED = "INVALIDATED"


class BackpressureState(str, Enum):
    """Water-level state for bounded memory intake buffers."""

    NORMAL = "NORMAL"
    HIGH_WATERMARK = "HIGH_WATERMARK"
    REJECTED_FULL = "REJECTED_FULL"


class IntakeErrorCode(str, Enum):
    """Typed failure codes raised during dossier intake."""

    DOSSIER_NOT_FOUND = "DOSSIER_NOT_FOUND"
    DOSSIER_ALREADY_EXISTS = "DOSSIER_ALREADY_EXISTS"
    DOSSIER_CLOSED = "DOSSIER_CLOSED"
    DOSSIER_INVALIDATED = "DOSSIER_INVALIDATED"
    CHUNK_TOO_LARGE = "CHUNK_TOO_LARGE"
    BUFFER_CAPACITY_EXCEEDED = "BUFFER_CAPACITY_EXCEEDED"
    OUT_OF_ORDER_SEQUENCE = "OUT_OF_ORDER_SEQUENCE"
    DUPLICATE_SEQUENCE_CONFLICT = "DUPLICATE_SEQUENCE_CONFLICT"


class IntakeError(Exception):
    """Structured error raised by DossierIntakeManager."""

    def __init__(self, code: IntakeErrorCode, message: str, dossier_id: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.dossier_id = dossier_id


@dataclass(frozen=True)
class DossierIntakeConfig:
    """Memory and chunk limits for bounded stream intake."""

    max_buffer_bytes: int = 65536
    high_watermark_ratio: float = 0.8
    max_chunk_bytes: int = 16384
    max_active_dossiers: int = 512

    def __post_init__(self) -> None:
        if self.max_buffer_bytes <= 0:
            raise ValueError("max_buffer_bytes must be positive")
        if self.max_chunk_bytes <= 0:
            raise ValueError("max_chunk_bytes must be positive")
        if not (0.1 <= self.high_watermark_ratio <= 1.0):
            raise ValueError("high_watermark_ratio must be in [0.1, 1.0]")
        if self.max_active_dossiers <= 0:
            raise ValueError("max_active_dossiers must be positive")

    @property
    def high_watermark_bytes(self) -> int:
        return max(1, int(self.max_buffer_bytes * self.high_watermark_ratio))


@dataclass(frozen=True)
class QueuedChunk:
    """Single accepted chunk queued for downstream decoding."""

    dossier_id: str
    seq: int
    payload: bytes
    payload_sha256: str
    is_eof: bool


@dataclass(frozen=True)
class ChunkReceipt:
    """Acknowledgement returned to caller on chunk ingestion."""

    dossier_id: str
    seq: int
    accepted_bytes: int
    buffered_bytes: int
    deduplicated: bool
    backpressure: BackpressureState
    status: IntakeSessionStatus


@dataclass
class DossierStreamStats:
    """Runtime metrics snapshot for a dossier intake buffer."""

    dossier_id: str
    jurisdiction: str
    rule_version: int
    status: IntakeSessionStatus
    buffered_bytes: int = 0
    total_ingested_bytes: int = 0
    total_drained_bytes: int = 0
    peak_buffered_bytes: int = 0
    accepted_chunks: int = 0
    deduplicated_chunks: int = 0
    backpressure_events: int = 0
    last_seq: int = -1
    seen_hashes: dict[int, str] = field(default_factory=dict)
    eof_seq: int | None = None
    eof_payload_sha256: str | None = None
