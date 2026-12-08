"""Incremental state machine assembling multilingual nested patent claim trees."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

from patent_claim_parser.clause_scanner.contracts import ClauseToken, TokenKind
from patent_claim_parser.dependency_fsm.contracts import (
    BoundaryDecision,
    BoundaryEvent,
    BoundaryEventType,
    BoundaryRetraction,
    BoundaryStatus,
    ClaimKind,
    ClaimNode,
    ClaimTreeResult,
    FsmState,
    SubClauseNode,
)
from patent_claim_parser.malformed_claims.contracts import (
    QuarantineErrorCode,
    QuarantineSeverity,
)
from patent_claim_parser.malformed_claims.service import MalformedClaimBay
from patent_claim_parser.offset_decoder.contracts import TextSpan
from patent_claim_parser.patent_repo.contracts import JurisdictionRuleVersion


@dataclass
class _OpenSubClause:
    label: str
    depth: int
    rank: int
    is_parenthetical: bool
    start_span: TextSpan
    last_span: TextSpan
    parts: list[str] = field(default_factory=list)
    children: list[SubClauseNode] = field(default_factory=list)
    boundary_revisions: list[int] = field(default_factory=list)

    def freeze(self) -> SubClauseNode:
        return SubClauseNode(
            label=self.label,
            depth=self.depth,
            is_parenthetical=self.is_parenthetical,
            span=self.start_span.merge(self.last_span),
            text="".join(self.parts).strip(),
            children=tuple(self.children),
        )


@dataclass
class _ActiveClaim:
    claim_number: int
    language: str
    header_span: TextSpan
    last_span: TextSpan
    parts: list[str] = field(default_factory=list)
    referenced_claims: list[int] = field(default_factory=list)
    reference_spans: list[TextSpan] = field(default_factory=list)
    is_multiple_ref: bool = False
    sub_clauses: list[SubClauseNode] = field(default_factory=list)
    enum_stack: list[_OpenSubClause] = field(default_factory=list)
    paren_stack: list[_OpenSubClause] = field(default_factory=list)
    max_depth: int = 0
    has_terminal_punctuation: bool = False
    has_body_content: bool = False
    has_utf8_corruption: bool = False
    last_rank1_label: str = ""
    byte_size: int = 0
    is_tentative: bool = False
    boundary_revision: int = 0
    tentative_parent: int | None = None


@dataclass
class _TentativeRegion:
    """An open parenthesis group that contains one or more line-start numbered candidates."""

    region_id: int
    owner: _ActiveClaim
    paren: _OpenSubClause
    candidates: list[_ActiveClaim] = field(default_factory=list)


@dataclass
class _BoundaryEntry:
    revision: int
    candidate_claim_number: int
    status: BoundaryStatus
    reason: str
    header_span: TextSpan
    span: TextSpan
    enclosing_claim_number: int | None
    parenthesis_span: TextSpan | None
    retraction: BoundaryRetraction | None = None

    def to_decision(self) -> BoundaryDecision:
        return BoundaryDecision(
            revision=self.revision,
            candidate_claim_number=self.candidate_claim_number,
            status=self.status,
            reason=self.reason,
            header_span=self.header_span,
            span=self.span,
            enclosing_claim_number=self.enclosing_claim_number,
            parenthesis_span=self.parenthesis_span,
            retraction=self.retraction,
        )


def _detect_language(header_lang: str, text: str) -> str:
    if header_lang in ("zh", "en", "ja", "de"):
        return header_lang
    for ch in text:
        code = ord(ch)
        if 0x3040 <= code <= 0x30FF:
            return "ja"
    for ch in text:
        code = ord(ch)
        if 0x4E00 <= code <= 0x9FFF:
            return "zh"
    if any(ch in text for ch in ("ä", "ö", "ü", "ß", "Ä", "Ö", "Ü")):
        return "de"
    return "en"


class PatentDependencyFSM:
    """Builds independent/dependent patent claim trees incrementally from ClauseTokens."""

    def __init__(
        self,
        dossier_id: str,
        rule: JurisdictionRuleVersion,
        quarantine_bay: MalformedClaimBay,
    ) -> None:
        self._dossier_id = dossier_id
        self._rule = rule
        self._bay = quarantine_bay
        self._state = FsmState.SEEKING_HEADER
        self._active: _ActiveClaim | None = None
        self._claims: list[ClaimNode] = []
        self._seen_claim_numbers: set[int] = set()
        self._leading_garbage_tokens: list[ClauseToken] = []
        self._max_observed_depth = 0
        # Tentative boundary ledger: line-start numbers inside still-open parentheses
        # are provisional boundaries that may be confirmed or overturned by later text.
        self._boundary_revision_seq = 0
        self._region_seq = 0
        self._tentative_regions: list[_TentativeRegion] = []
        self._boundary_entries: dict[int, _BoundaryEntry] = {}
        self._retractions: list[BoundaryRetraction] = []
        self._event_queue: list[BoundaryEvent] = []

    @property
    def state(self) -> FsmState:
        return self._state

    @property
    def rule(self) -> JurisdictionRuleVersion:
        return self._rule

    def drain_boundary_events(self) -> list[BoundaryEvent]:
        """Return and clear boundary lifecycle events produced since the last drain."""
        events = self._event_queue
        self._event_queue = []
        return events

    def boundary_ledger(self) -> tuple[tuple[BoundaryDecision, ...], tuple[BoundaryRetraction, ...]]:
        """Materialize the current boundary decisions and retractions in revision order."""
        decisions = tuple(
            self._boundary_entries[rev].to_decision()
            for rev in sorted(self._boundary_entries)
        )
        return decisions, tuple(self._retractions)

    def snapshot_tentative_claims(self) -> tuple[ClaimNode, ...]:
        """Return non-mutating snapshots of currently provisional boundary candidates.

        These are the early, locatable clause trees handed to reviewers while a
        line-start number inside an open parenthesis is still unresolved.
        """
        nodes: list[ClaimNode] = []
        seen_ids: set[int] = set()
        for region in self._tentative_regions:
            for candidate in region.candidates:
                if id(candidate) in seen_ids:
                    continue
                seen_ids.add(id(candidate))
                nodes.append(self._build_provisional_node(candidate))
        active = self._active
        if (
            active is not None
            and active.is_tentative
            and id(active) not in seen_ids
        ):
            nodes.append(self._build_provisional_node(active))
        return tuple(nodes)

    def _build_provisional_node(self, claim: _ActiveClaim) -> ClaimNode:
        """Assemble a ClaimNode snapshot without mutating the active FSM stacks."""
        full_span = claim.header_span.merge(claim.last_span)
        full_text = "".join(claim.parts).strip()
        sub_clauses = list(claim.sub_clauses)
        for open_enum in claim.enum_stack:
            sub_clauses.append(open_enum.freeze())
        if not claim.referenced_claims:
            kind = ClaimKind.INDEPENDENT
        elif claim.is_multiple_ref or len(claim.referenced_claims) > 1:
            kind = ClaimKind.MULTIPLE_DEPENDENT
        else:
            kind = ClaimKind.SINGLE_DEPENDENT
        return ClaimNode(
            claim_number=claim.claim_number,
            kind=kind,
            language=_detect_language(claim.language, full_text),
            span=full_span,
            header_span=claim.header_span,
            text=full_text,
            referenced_claims=tuple(claim.referenced_claims),
            reference_spans=tuple(claim.reference_spans),
            sub_clauses=tuple(sub_clauses),
            max_observed_depth=claim.max_depth,
            rule_version=self._rule.version,
            has_terminal_punctuation=claim.has_terminal_punctuation,
        )

    def feed(self, tokens: Sequence[ClauseToken]) -> list[ClaimNode]:
        """Consume scanned tokens and return any claims newly finalized during this step."""
        emitted: list[ClaimNode] = []
        for tok in tokens:
            if self._state == FsmState.FINALIZED:
                break

            if tok.kind == TokenKind.EOF:
                self._flush_leading_garbage()
                self._resolve_tentative_at_eof()
                if self._active is not None:
                    node = self._finalize_active_claim(at_eof=True)
                    if node is not None:
                        emitted.append(node)
                self._state = FsmState.FINALIZED
                break

            if tok.kind == TokenKind.CLAIM_HEADER:
                self._flush_leading_garbage()
                if self._state == FsmState.RESYNCING:
                    if self._bay.is_in_resync:
                        self._bay.complete_resync(tok.claim_number or 0)
                    self._start_claim(tok)
                    continue

                if self._active is not None:
                    enclosing = self._ambiguous_enclosing_paren()
                    if enclosing is not None:
                        owner, paren = enclosing
                        self._open_tentative_boundary(tok, owner, paren)
                        continue
                    node = self._finalize_active_claim(at_eof=False)
                    if node is not None:
                        emitted.append(node)
                if self._bay.is_in_resync:
                    self._bay.complete_resync(tok.claim_number or 0)
                self._start_claim(tok)
                continue

            if self._state == FsmState.RESYNCING:
                self._bay.note_skipped_fragment()
                continue

            if self._state == FsmState.SEEKING_HEADER:
                if tok.kind != TokenKind.NEWLINE and tok.lexeme.strip():
                    self._leading_garbage_tokens.append(tok)
                continue

            # State is IN_CLAIM.
            self._consume_claim_token(tok)

        return emitted

    def build_tree(self) -> ClaimTreeResult:
        """Assemble the complete claim hierarchy snapshot."""
        independents: list[int] = []
        children_map: dict[int, list[int]] = {c.claim_number: [] for c in self._claims}
        for claim in self._claims:
            if claim.kind == ClaimKind.INDEPENDENT:
                independents.append(claim.claim_number)
            for parent_num in claim.referenced_claims:
                if parent_num in children_map and claim.claim_number not in children_map[parent_num]:
                    children_map[parent_num].append(claim.claim_number)
        frozen_map = {k: tuple(v) for k, v in sorted(children_map.items())}
        decisions, retractions = self.boundary_ledger()
        return ClaimTreeResult(
            dossier_id=self._dossier_id,
            jurisdiction=self._rule.jurisdiction,
            rule_version=self._rule.version,
            claims=tuple(self._claims),
            independent_claim_numbers=tuple(independents),
            children_map=frozen_map,
            max_observed_depth=self._max_observed_depth,
            boundary_decisions=decisions,
            retractions=retractions,
        )

    def _begin_claim(
        self,
        tok: ClauseToken,
        *,
        tentative: bool = False,
        revision: int = 0,
        tentative_parent: int | None = None,
    ) -> _ActiveClaim:
        num = tok.claim_number or 0
        claim = _ActiveClaim(
            claim_number=num,
            language=tok.language,
            header_span=tok.span,
            last_span=tok.span,
            parts=[tok.lexeme],
            byte_size=tok.span.byte_end - tok.span.byte_start,
            is_tentative=tentative,
            boundary_revision=revision,
            tentative_parent=tentative_parent,
        )
        self._active = claim
        self._state = FsmState.IN_CLAIM
        return claim

    def _start_claim(self, tok: ClauseToken) -> None:
        num = tok.claim_number or 0
        if num in self._seen_claim_numbers:
            self._bay.quarantine(
                code=QuarantineErrorCode.DUPLICATE_CLAIM_NUMBER,
                span=tok.span,
                excerpt=tok.lexeme,
                detail=f"Duplicate claim number {num} encountered; entering resync",
                claim_number=num,
                severity=QuarantineSeverity.ERROR,
                enter_resync=True,
            )
            self._active = None
            self._state = FsmState.RESYNCING
            return

        self._begin_claim(tok)

    # ------------------------------------------------------------------
    # Tentative boundary arbitration for line-start numbers inside parens
    # ------------------------------------------------------------------

    def _ambiguous_enclosing_paren(self) -> tuple[_ActiveClaim, _OpenSubClause] | None:
        """Return the still-open parenthesis group that encloses the current header.

        A line-start claim-shaped number encountered while a parenthesis group is
        open may be either a new claim header or a numbered item inside that group.
        The decision is kept tentative until later text resolves the boundary.
        """
        claim = self._active
        if claim is None:
            return None
        if claim.paren_stack:
            return claim, claim.paren_stack[-1]
        if claim.is_tentative and self._tentative_regions:
            region = self._tentative_regions[-1]
            if region.candidates and region.candidates[-1] is claim:
                paren = region.paren
                if paren in region.owner.paren_stack:
                    return region.owner, paren
        return None

    def _open_tentative_boundary(
        self,
        tok: ClauseToken,
        owner: _ActiveClaim,
        paren: _OpenSubClause,
    ) -> None:
        """Create a provisional claim boundary for an embedded line-start number."""
        # A sibling numbered line in the same open group: absorb the previous
        # tentative segment into the parenthesis node before starting the next one.
        if (
            self._active is not None
            and self._active.is_tentative
            and self._active is not owner
            and self._tentative_regions
            and self._tentative_regions[-1].paren is paren
            and self._tentative_regions[-1].candidates
            and self._tentative_regions[-1].candidates[-1] is self._active
        ):
            # Seal the previous sibling segment into the parenthesis node; it remains
            # tracked in the region's candidate list for the eventual retraction ledger.
            self._absorb_candidate_into_paren(self._active, paren)

        revision = self._boundary_revision_seq + 1
        self._boundary_revision_seq = revision

        region: _TentativeRegion | None = None
        for existing in reversed(self._tentative_regions):
            if existing.paren is paren and existing.owner is owner:
                region = existing
                break
        if region is None:
            self._region_seq += 1
            region = _TentativeRegion(region_id=self._region_seq, owner=owner, paren=paren)
            self._tentative_regions.append(region)
        paren.boundary_revisions.append(revision)

        candidate = self._begin_claim(
            tok,
            tentative=True,
            revision=revision,
            tentative_parent=owner.claim_number,
        )
        region.candidates.append(candidate)

        entry = _BoundaryEntry(
            revision=revision,
            candidate_claim_number=candidate.claim_number,
            status=BoundaryStatus.TENTATIVE,
            reason="LINE_START_NUMBER_INSIDE_OPEN_PAREN",
            header_span=tok.span,
            span=tok.span,
            enclosing_claim_number=owner.claim_number,
            parenthesis_span=paren.start_span.merge(paren.last_span),
        )
        self._boundary_entries[revision] = entry
        self._event_queue.append(
            BoundaryEvent(
                type=BoundaryEventType.TENTATIVE_CREATED,
                revision=revision,
                decision=entry.to_decision(),
            )
        )

    def _absorb_candidate_into_paren(
        self,
        candidate: _ActiveClaim,
        paren: _OpenSubClause,
    ) -> SubClauseNode:
        """Freeze a tentative candidate as a numbered sub-clause inside the paren group."""
        while candidate.enum_stack:
            closed = candidate.enum_stack.pop()
            candidate.sub_clauses.append(closed.freeze())
        node = SubClauseNode(
            label=str(candidate.claim_number),
            depth=paren.depth + 1,
            is_parenthetical=False,
            span=candidate.header_span.merge(candidate.last_span),
            text="".join(candidate.parts).strip(),
            children=tuple(candidate.sub_clauses),
        )
        paren.children.append(node)
        body = node.text
        if body:
            paren.parts.append(" " + body)
            paren.last_span = candidate.last_span
        return node

    def _overturn_region_at_close(self, close_tok: ClauseToken) -> None:
        """Later text closed the enclosing paren: withdraw every tentative boundary in it."""
        if not self._tentative_regions:
            return
        region = self._tentative_regions.pop()
        paren = region.paren
        owner = region.owner
        active_candidate = self._active
        if (
            active_candidate is not None
            and active_candidate.is_tentative
            and region.candidates
            and region.candidates[-1] is active_candidate
            and not active_candidate.paren_stack
        ):
            self._absorb_candidate_into_paren(active_candidate, paren)

        for candidate in region.candidates:
            revision = candidate.boundary_revision
            entry = self._boundary_entries.get(revision)
            if entry is None:
                continue
            span = candidate.header_span.merge(candidate.last_span)
            retraction = BoundaryRetraction(
                revision=revision,
                candidate_claim_number=candidate.claim_number,
                merged_into_claim=owner.claim_number,
                reason="ENCLOSING_PAREN_CLOSED_LATER_BOUNDARY_OVERTURNED",
                span=span,
                header_span=candidate.header_span,
                embedded_label=str(candidate.claim_number),
                withdrawn_referenced_claims=tuple(candidate.referenced_claims),
                withdrawn_reference_spans=tuple(candidate.reference_spans),
            )
            entry.status = BoundaryStatus.OVERTURNED
            entry.reason = retraction.reason
            entry.span = span
            entry.retraction = retraction
            self._retractions.append(retraction)
            self._event_queue.append(
                BoundaryEvent(
                    type=BoundaryEventType.BOUNDARY_RETRACTED,
                    revision=revision,
                    decision=entry.to_decision(),
                    retraction=retraction,
                )
            )

        # Restore the enclosing claim as the active token sink; the caller reprocesses
        # the closing parenthesis token through the normal close path.
        self._active = owner

    def _resolve_tentative_at_eof(self) -> None:
        """Resolve unresolved tentative regions at EOF without the overturning close.

        The enclosing claim with the unclosed parenthesis is quarantined exactly as the
        historical resync behavior requires; the last tentative candidate remains active
        so the normal EOF finalization promotes (or truncates) it as the next claim.
        """
        anchor_number: int | None = None
        while self._tentative_regions:
            region = self._tentative_regions.pop()
            owner = region.owner
            last_candidate = region.candidates[-1] if region.candidates else None
            if last_candidate is not None:
                anchor_number = last_candidate.claim_number
            if region.paren in owner.paren_stack:
                full_span = owner.header_span.merge(owner.last_span)
                self._bay.quarantine(
                    code=QuarantineErrorCode.UNCLOSED_SUBCLAUSE,
                    span=full_span,
                    excerpt="".join(owner.parts)[:120],
                    detail=(
                        f"Claim {owner.claim_number} ended with "
                        f"{len(owner.paren_stack)} unclosed parenthetical sub-clause(s); "
                        f"line-start number {anchor_number} treated as the resync anchor"
                    ),
                    claim_number=owner.claim_number,
                    severity=QuarantineSeverity.ERROR,
                    enter_resync=True,
                )
                self._bay.complete_resync(anchor_number or owner.claim_number)
            for candidate in region.candidates:
                entry = self._boundary_entries.get(candidate.boundary_revision)
                if entry is None:
                    continue
                if candidate is last_candidate:
                    entry.status = BoundaryStatus.CONFIRMED
                    entry.reason = "EOF_BOUNDARY_UPHELD"
                    entry.span = candidate.header_span.merge(candidate.last_span)
                    self._event_queue.append(
                        BoundaryEvent(
                            type=BoundaryEventType.BOUNDARY_CONFIRMED,
                            revision=candidate.boundary_revision,
                            decision=entry.to_decision(),
                        )
                    )
                else:
                    # Earlier sibling segments were absorbed into the unclosed group; the
                    # owning claim is quarantined, so those provisional boundaries lapse.
                    entry.status = BoundaryStatus.OVERTURNED
                    entry.reason = "EOF_UNCLOSED_GROUP_SUPERSEDES_EMBEDDED_NUMBER"
                    entry.span = candidate.header_span.merge(candidate.last_span)
                    retraction = BoundaryRetraction(
                        revision=candidate.boundary_revision,
                        candidate_claim_number=candidate.claim_number,
                        merged_into_claim=owner.claim_number,
                        reason=entry.reason,
                        span=entry.span,
                        header_span=candidate.header_span,
                        embedded_label=str(candidate.claim_number),
                        withdrawn_referenced_claims=tuple(candidate.referenced_claims),
                        withdrawn_reference_spans=tuple(candidate.reference_spans),
                    )
                    entry.retraction = retraction
                    self._retractions.append(retraction)
                    self._event_queue.append(
                        BoundaryEvent(
                            type=BoundaryEventType.BOUNDARY_RETRACTED,
                            revision=candidate.boundary_revision,
                            decision=entry.to_decision(),
                            retraction=retraction,
                        )
                    )
        # The current active claim is the innermost last candidate; keep it for EOF finalize.
        if self._active is not None and self._active.is_tentative:
            entry = self._boundary_entries.get(self._active.boundary_revision)
            if entry is not None and entry.status == BoundaryStatus.TENTATIVE:
                entry.status = BoundaryStatus.CONFIRMED
                entry.reason = "EOF_BOUNDARY_UPHELD"
                entry.span = self._active.header_span.merge(self._active.last_span)
                self._event_queue.append(
                    BoundaryEvent(
                        type=BoundaryEventType.BOUNDARY_CONFIRMED,
                        revision=self._active.boundary_revision,
                        decision=entry.to_decision(),
                    )
                )

    def _consume_claim_token(self, tok: ClauseToken) -> None:
        claim = self._active
        if claim is None:
            return

        # A closing parenthesis while the active claim is a tentative segment with no
        # own open group resolves the enclosing tentative region: the close proves the
        # line-start numbers were embedded items. Resolve before the token is absorbed
        # into the candidate, then reprocess the close on the restored owner claim.
        if (
            tok.kind == TokenKind.PAREN_CLOSE
            and claim.is_tentative
            and not claim.paren_stack
            and self._tentative_regions
        ):
            region = self._tentative_regions[-1]
            if (
                region.candidates
                and region.candidates[-1] is claim
                and region.paren in region.owner.paren_stack
            ):
                self._overturn_region_at_close(tok)
                self._consume_claim_token(tok)
                return

        claim.byte_size = tok.span.byte_end - claim.header_span.byte_start
        if claim.byte_size > self._rule.max_claim_bytes:
            self._bay.quarantine(
                code=QuarantineErrorCode.MAX_CLAIM_BYTES_EXCEEDED,
                span=claim.header_span.merge(tok.span),
                excerpt="".join(claim.parts)[:120],
                detail=(
                    f"Claim {claim.claim_number} size {claim.byte_size} exceeds "
                    f"max_claim_bytes {self._rule.max_claim_bytes}"
                ),
                claim_number=claim.claim_number,
                severity=QuarantineSeverity.ERROR,
                enter_resync=True,
            )
            self._active = None
            self._state = FsmState.RESYNCING
            return

        if tok.kind == TokenKind.NEWLINE:
            claim.parts.append(" ")
            return

        if tok.kind == TokenKind.REPLACEMENT_CHAR:
            claim.has_utf8_corruption = True
            claim.last_span = tok.span
            claim.parts.append(tok.lexeme)
            self._bay.quarantine(
                code=QuarantineErrorCode.INVALID_UTF8_SEQUENCE,
                span=tok.span,
                excerpt="".join(claim.parts)[-80:],
                detail=f"Malformed UTF-8 byte sequence inside claim {claim.claim_number}",
                claim_number=claim.claim_number,
                severity=QuarantineSeverity.ERROR,
                enter_resync=False,
            )
            return

        if tok.lexeme.strip():
            claim.has_body_content = True
            claim.last_span = tok.span
        if len(claim.parts) == 1 and not tok.lexeme.startswith(" "):
            # Preserve readable separation between header and first body token.
            if tok.span.byte_start > claim.header_span.byte_end:
                claim.parts.append(" ")
        claim.parts.append(tok.lexeme)

        if tok.kind == TokenKind.REF_PHRASE and tok.reference is not None:
            if tok.reference.has_reversed_range:
                self._quarantine_reversed_range(claim, tok)
                return
            claim.reference_spans.append(tok.span)
            if tok.language in ("zh", "en", "ja", "de"):
                claim.language = tok.language
            if tok.reference.is_multiple:
                claim.is_multiple_ref = True
            for ref_num in tok.reference.claim_numbers:
                if ref_num not in claim.referenced_claims:
                    claim.referenced_claims.append(ref_num)
            self._append_to_open_subclauses(claim, tok)
            return

        if tok.kind == TokenKind.SUBCLAUSE_MARKER:
            rank = tok.marker_rank
            if tok.marker_label == "i" and claim.last_rank1_label == "h":
                rank = 1
            while claim.enum_stack and claim.enum_stack[-1].rank >= rank:
                closed = claim.enum_stack.pop()
                self._attach_subclause(claim, closed.freeze())
            if rank == 1:
                claim.last_rank1_label = tok.marker_label
            depth = len(claim.enum_stack) + len(claim.paren_stack) + 1
            if not self._check_depth(claim, depth, tok.span):
                return
            claim.enum_stack.append(
                _OpenSubClause(
                    label=tok.marker_label,
                    depth=depth,
                    rank=rank,
                    is_parenthetical=False,
                    start_span=tok.span,
                    last_span=tok.span,
                    parts=[tok.lexeme],
                )
            )
            return

        if tok.kind == TokenKind.PAREN_OPEN:
            depth = len(claim.enum_stack) + len(claim.paren_stack) + 1
            if not self._check_depth(claim, depth, tok.span):
                return
            claim.paren_stack.append(
                _OpenSubClause(
                    label=f"paren_{depth}",
                    depth=depth,
                    rank=10 + depth,
                    is_parenthetical=True,
                    start_span=tok.span,
                    last_span=tok.span,
                    parts=[tok.lexeme],
                )
            )
            return

        if tok.kind == TokenKind.PAREN_CLOSE:
            if not claim.paren_stack:
                self._bay.quarantine(
                    code=QuarantineErrorCode.STRAY_CLOSE_PAREN,
                    span=tok.span,
                    excerpt="".join(claim.parts)[-80:],
                    detail=f"Unmatched closing parenthesis in claim {claim.claim_number}",
                    claim_number=claim.claim_number,
                    severity=QuarantineSeverity.WARNING,
                    enter_resync=False,
                )
                return
            closed = claim.paren_stack.pop()
            closed.parts.append(tok.lexeme)
            closed.last_span = tok.span
            self._attach_subclause(claim, closed.freeze())
            return

        if tok.kind == TokenKind.SEMICOLON:
            if not claim.paren_stack:
                while claim.enum_stack:
                    closed = claim.enum_stack.pop()
                    self._attach_subclause(claim, closed.freeze())
            else:
                self._append_to_open_subclauses(claim, tok)
            return

        if tok.kind == TokenKind.PERIOD_END:
            claim.has_terminal_punctuation = True
            if not claim.paren_stack:
                while claim.enum_stack:
                    closed = claim.enum_stack.pop()
                    self._attach_subclause(claim, closed.freeze())
            else:
                self._append_to_open_subclauses(claim, tok)
            return

        self._append_to_open_subclauses(claim, tok)

    def _check_depth(self, claim: _ActiveClaim, depth: int, span: TextSpan) -> bool:
        if depth > claim.max_depth:
            claim.max_depth = depth
        if depth > self._max_observed_depth:
            self._max_observed_depth = depth
        if depth > self._rule.max_nesting_depth:
            self._bay.quarantine(
                code=QuarantineErrorCode.MAX_DEPTH_EXCEEDED,
                span=claim.header_span.merge(span),
                excerpt="".join(claim.parts)[:120],
                detail=(
                    f"Claim {claim.claim_number} nesting depth {depth} exceeds "
                    f"jurisdiction limit {self._rule.max_nesting_depth}"
                ),
                claim_number=claim.claim_number,
                severity=QuarantineSeverity.ERROR,
                enter_resync=True,
            )
            self._active = None
            self._state = FsmState.RESYNCING
            return False
        return True

    def _quarantine_reversed_range(self, claim: _ActiveClaim, tok: ClauseToken) -> None:
        """Isolate the claim carrying a reversed (start > end) reference range.

        The malformed claim is quarantined and the FSM resyncs at the next valid claim
        header so subsequent claims keep being reviewed normally.
        """
        target = tok.reference
        assert target is not None
        bad_ranges = [rng for rng in target.ranges if rng.reversed]
        range_desc = "; ".join(f"{rng.start}{rng.separator or '..'}{rng.end}" for rng in bad_ranges)
        self._bay.quarantine(
            code=QuarantineErrorCode.REVERSED_RANGE,
            span=claim.header_span.merge(tok.span),
            excerpt="".join(claim.parts)[:120],
            detail=(
                f"Claim {claim.claim_number} contains a reversed reference range "
                f"[{range_desc}] (lower bound greater than upper bound); claim isolated, "
                f"review continues at the next claim boundary"
            ),
            claim_number=claim.claim_number,
            severity=QuarantineSeverity.ERROR,
            enter_resync=True,
        )
        # Abandon any tentative boundary chain attached to this claim.
        self._tentative_regions.clear()
        self._active = None
        self._state = FsmState.RESYNCING

    def _append_to_open_subclauses(self, claim: _ActiveClaim, tok: ClauseToken) -> None:
        if claim.paren_stack:
            top = claim.paren_stack[-1]
            top.parts.append(tok.lexeme)
            top.last_span = tok.span
        elif claim.enum_stack:
            top = claim.enum_stack[-1]
            top.parts.append(tok.lexeme)
            top.last_span = tok.span

    def _attach_subclause(self, claim: _ActiveClaim, node: SubClauseNode) -> None:
        if claim.paren_stack:
            claim.paren_stack[-1].children.append(node)
        elif claim.enum_stack:
            claim.enum_stack[-1].children.append(node)
        else:
            claim.sub_clauses.append(node)

    def _finalize_active_claim(self, at_eof: bool) -> ClaimNode | None:
        claim = self._active
        self._active = None
        if claim is None:
            return None

        full_span = claim.header_span.merge(claim.last_span)
        full_text = "".join(claim.parts).strip()

        if claim.has_utf8_corruption:
            self._bay.quarantine(
                code=QuarantineErrorCode.GARBLED_FRAGMENT,
                span=full_span,
                excerpt=full_text,
                detail=f"Claim {claim.claim_number} isolated due to corrupted UTF-8 bytes",
                claim_number=claim.claim_number,
                severity=QuarantineSeverity.ERROR,
                enter_resync=False,
            )
            return None

        if claim.paren_stack:
            self._bay.quarantine(
                code=QuarantineErrorCode.UNCLOSED_SUBCLAUSE,
                span=full_span,
                excerpt=full_text,
                detail=(
                    f"Claim {claim.claim_number} ended with "
                    f"{len(claim.paren_stack)} unclosed parenthetical sub-clause(s)"
                ),
                claim_number=claim.claim_number,
                severity=QuarantineSeverity.ERROR,
                enter_resync=not at_eof,
            )
            return None

        while claim.enum_stack:
            closed = claim.enum_stack.pop()
            self._attach_subclause(claim, closed.freeze())

        if at_eof and (not claim.has_body_content or not claim.has_terminal_punctuation):
            self._bay.quarantine(
                code=QuarantineErrorCode.TRUNCATED_EOF_CLAIM,
                span=full_span,
                excerpt=full_text,
                detail=f"Claim {claim.claim_number} reached EOF without terminal punctuation",
                claim_number=claim.claim_number,
                severity=QuarantineSeverity.ERROR,
                enter_resync=False,
            )
            return None

        if not claim.has_body_content:
            self._bay.quarantine(
                code=QuarantineErrorCode.GARBLED_FRAGMENT,
                span=full_span,
                excerpt=full_text,
                detail=f"Claim {claim.claim_number} has empty body",
                claim_number=claim.claim_number,
                severity=QuarantineSeverity.WARNING,
                enter_resync=False,
            )
            return None

        if not claim.referenced_claims:
            kind = ClaimKind.INDEPENDENT
        elif claim.is_multiple_ref or len(claim.referenced_claims) > 1:
            kind = ClaimKind.MULTIPLE_DEPENDENT
        else:
            kind = ClaimKind.SINGLE_DEPENDENT

        lang = _detect_language(claim.language, full_text)
        node = ClaimNode(
            claim_number=claim.claim_number,
            kind=kind,
            language=lang,
            span=full_span,
            header_span=claim.header_span,
            text=full_text,
            referenced_claims=tuple(claim.referenced_claims),
            reference_spans=tuple(claim.reference_spans),
            sub_clauses=tuple(claim.sub_clauses),
            max_observed_depth=claim.max_depth,
            rule_version=self._rule.version,
            has_terminal_punctuation=claim.has_terminal_punctuation,
        )
        self._seen_claim_numbers.add(node.claim_number)
        self._claims.append(node)
        return node

    def _flush_leading_garbage(self) -> None:
        if not self._leading_garbage_tokens:
            return
        first = self._leading_garbage_tokens[0]
        last = self._leading_garbage_tokens[-1]
        excerpt = "".join(t.lexeme for t in self._leading_garbage_tokens).strip()
        self._leading_garbage_tokens = []
        if excerpt:
            self._bay.quarantine(
                code=QuarantineErrorCode.GARBLED_FRAGMENT,
                span=first.span.merge(last.span),
                excerpt=excerpt,
                detail="Unexpected text before first valid claim header; resyncing at claim header",
                claim_number=None,
                severity=QuarantineSeverity.WARNING,
                enter_resync=True,
            )
