"""Quarantine bay and resync tracker isolating malformed patent claims safely."""

from __future__ import annotations

from collections import Counter
import threading

from patent_claim_parser.malformed_claims.contracts import (
    QuarantineConfig,
    QuarantineErrorCode,
    QuarantineRecord,
    QuarantineReport,
    QuarantineSeverity,
    ResyncState,
)
from patent_claim_parser.offset_decoder.contracts import TextSpan
from patent_claim_parser.patent_repo.contracts import JurisdictionRuleVersion


class MalformedClaimBay:
    """Isolates malformed claim fragments, tracks resync anchors, and records stale rules."""

    def __init__(
        self,
        dossier_id: str,
        rule: JurisdictionRuleVersion,
        config: QuarantineConfig | None = None,
    ) -> None:
        self._dossier_id = dossier_id
        self._rule = rule
        self._config = config or QuarantineConfig()
        self._lock = threading.Lock()
        self._records: list[QuarantineRecord] = []
        self._counts: Counter[str] = Counter()
        self._next_id = 1
        self._dropped_overflow = 0
        self._in_resync = False
        self._skipped_fragments = 0
        self._resync_recoveries = 0
        self._last_anchor_claim: int | None = None
        self._stale_invalidated = False

    @property
    def dossier_id(self) -> str:
        return self._dossier_id

    @property
    def rule(self) -> JurisdictionRuleVersion:
        return self._rule

    @property
    def is_in_resync(self) -> bool:
        with self._lock:
            return self._in_resync

    @property
    def is_stale_invalidated(self) -> bool:
        with self._lock:
            return self._stale_invalidated

    def quarantine(
        self,
        code: QuarantineErrorCode,
        span: TextSpan,
        excerpt: str,
        detail: str,
        claim_number: int | None = None,
        severity: QuarantineSeverity = QuarantineSeverity.ERROR,
        enter_resync: bool = False,
        resync_recovered: bool = False,
    ) -> QuarantineRecord:
        """Record a malformed claim fragment or validation fault with bounded memory."""
        clipped = self._clip_excerpt(excerpt)
        with self._lock:
            record = QuarantineRecord(
                record_id=self._next_id,
                dossier_id=self._dossier_id,
                code=code,
                severity=severity,
                claim_number=claim_number,
                span=span,
                excerpt=clipped,
                detail=detail,
                jurisdiction=self._rule.jurisdiction,
                rule_version=self._rule.version,
                resync_recovered=resync_recovered,
            )
            self._next_id += 1
            self._counts[code.value] += 1
            if len(self._records) < self._config.max_records_per_dossier:
                self._records.append(record)
            else:
                self._dropped_overflow += 1
            if enter_resync:
                self._in_resync = True
            return record

    def note_skipped_fragment(self) -> None:
        """Count a skipped token or text fragment while searching for the next claim header."""
        with self._lock:
            if self._in_resync:
                self._skipped_fragments += 1

    def complete_resync(self, anchor_claim_number: int) -> bool:
        """Exit resync mode upon encountering a valid subsequent claim header."""
        with self._lock:
            if not self._in_resync:
                return False
            self._in_resync = False
            self._resync_recoveries += 1
            self._last_anchor_claim = anchor_claim_number
            if self._records:
                last = self._records[-1]
                self._records[-1] = QuarantineRecord(
                    record_id=last.record_id,
                    dossier_id=last.dossier_id,
                    code=last.code,
                    severity=last.severity,
                    claim_number=last.claim_number,
                    span=last.span,
                    excerpt=last.excerpt,
                    detail=last.detail,
                    jurisdiction=last.jurisdiction,
                    rule_version=last.rule_version,
                    resync_recovered=True,
                )
            return True

    def record_stale_rule_version(
        self,
        active_rule: JurisdictionRuleVersion,
        byte_cursor: int = 0,
        char_cursor: int = 0,
    ) -> QuarantineRecord:
        """Isolate a session whose pinned rule version was superseded by a newer update."""
        with self._lock:
            self._stale_invalidated = True
        span = TextSpan(
            byte_start=byte_cursor,
            byte_end=byte_cursor,
            char_start=char_cursor,
            char_end=char_cursor,
        )
        return self.quarantine(
            code=QuarantineErrorCode.STALE_RULE_VERSION,
            span=span,
            excerpt=f"{self._rule.jurisdiction}@v{self._rule.version} -> v{active_rule.version}",
            detail=(
                f"Session pinned to {self._rule.jurisdiction} rule v{self._rule.version} "
                f"(rev {self._rule.revision}) was invalidated by active rule "
                f"v{active_rule.version} (rev {active_rule.revision})"
            ),
            claim_number=None,
            severity=QuarantineSeverity.CRITICAL,
            enter_resync=False,
        )

    def has_code(self, code: QuarantineErrorCode) -> bool:
        with self._lock:
            return self._counts[code.value] > 0

    def report(self) -> QuarantineReport:
        """Build an immutable snapshot of all quarantined records and resync metrics."""
        with self._lock:
            state = ResyncState(
                in_resync=self._in_resync,
                skipped_fragments=self._skipped_fragments,
                resync_recoveries=self._resync_recoveries,
                last_anchor_claim=self._last_anchor_claim,
            )
            counts = dict(self._counts)
            # Expose the reversed-range fault under both the canonical and the
            # descriptive INVALID_RANGE alias so downstream consumers can key on either.
            if counts.get(QuarantineErrorCode.REVERSED_RANGE.value):
                counts.setdefault(
                    QuarantineErrorCode.INVALID_RANGE.value,
                    counts[QuarantineErrorCode.REVERSED_RANGE.value],
                )
            return QuarantineReport(
                dossier_id=self._dossier_id,
                total_records=sum(self._counts.values()),
                dropped_overflow_records=self._dropped_overflow,
                counts_by_code=counts,
                resync_state=state,
                records=tuple(self._records),
            )

    def _clip_excerpt(self, text: str) -> str:
        clean = " ".join(text.split())
        if len(clean) <= self._config.max_excerpt_chars:
            return clean
        return clean[: self._config.max_excerpt_chars - 3] + "..."
