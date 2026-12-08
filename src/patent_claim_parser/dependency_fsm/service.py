"""Incremental state machine assembling multilingual nested patent claim trees."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

from patent_claim_parser.clause_scanner.contracts import ClauseToken, TokenKind
from patent_claim_parser.dependency_fsm.contracts import (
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

    @property
    def state(self) -> FsmState:
        return self._state

    @property
    def rule(self) -> JurisdictionRuleVersion:
        return self._rule

    def feed(self, tokens: Sequence[ClauseToken]) -> list[ClaimNode]:
        """Consume scanned tokens and return any claims newly finalized during this step."""
        emitted: list[ClaimNode] = []
        for tok in tokens:
            if self._state == FsmState.FINALIZED:
                break

            if tok.kind == TokenKind.EOF:
                self._flush_leading_garbage()
                if self._active is not None:
                    node = self._finalize_active_claim(at_eof=True)
                    if node is not None:
                        emitted.append(node)
                self._state = FsmState.FINALIZED
                break

            if tok.kind == TokenKind.CLAIM_HEADER:
                self._flush_leading_garbage()
                if self._state != FsmState.RESYNCING and self._active is not None:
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
        return ClaimTreeResult(
            dossier_id=self._dossier_id,
            jurisdiction=self._rule.jurisdiction,
            rule_version=self._rule.version,
            claims=tuple(self._claims),
            independent_claim_numbers=tuple(independents),
            children_map=frozen_map,
            max_observed_depth=self._max_observed_depth,
        )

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

        self._active = _ActiveClaim(
            claim_number=num,
            language=tok.language,
            header_span=tok.span,
            last_span=tok.span,
            parts=[tok.lexeme],
            byte_size=tok.span.byte_end - tok.span.byte_start,
        )
        self._state = FsmState.IN_CLAIM

    def _consume_claim_token(self, tok: ClauseToken) -> None:
        claim = self._active
        if claim is None:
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
