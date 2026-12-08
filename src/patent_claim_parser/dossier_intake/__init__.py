"""Bounded multi-application patent dossier stream intake module."""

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
from patent_claim_parser.dossier_intake.service import DossierIntakeManager

__all__ = [
    "BackpressureState",
    "ChunkReceipt",
    "DossierIntakeConfig",
    "DossierIntakeManager",
    "DossierStreamStats",
    "IntakeError",
    "IntakeErrorCode",
    "IntakeSessionStatus",
    "QueuedChunk",
]
