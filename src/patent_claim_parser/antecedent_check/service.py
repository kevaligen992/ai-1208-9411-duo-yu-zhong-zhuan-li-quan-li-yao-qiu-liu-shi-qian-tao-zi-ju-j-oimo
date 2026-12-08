"""Antecedent basis, cycle, forward-ref, and multi-dependent validation service."""

from __future__ import annotations

import re

from patent_claim_parser.antecedent_check.contracts import (
    EarlyEmitStep,
    EmitPolicy,
    ValidationFinding,
    ValidationFindingCode,
    ValidationReport,
    ValidationRetraction,
)
from patent_claim_parser.dependency_fsm.contracts import ClaimKind, ClaimNode
from patent_claim_parser.malformed_claims.contracts import (
    QuarantineErrorCode,
    QuarantineSeverity,
)
from patent_claim_parser.malformed_claims.service import MalformedClaimBay
from patent_claim_parser.patent_repo.contracts import JurisdictionRuleVersion

_EN_BACKREF_RE = re.compile(
    r"\b(?:said|wherein\s+the|to\s+the|of\s+the)\s+([a-z][a-z0-9\-]*(?:\s+[a-z][a-z0-9\-]*){0,3})",
    re.IGNORECASE,
)
_ZH_BACKREF_RE = re.compile(r"所述([\u4e00-\u9fff]{2,10})")
_JA_BACKREF_RE = re.compile(r"前記([\u3040-\u30ff\u4e00-\u9fff]{2,10})")
_DE_BACKREF_RE = re.compile(r"\b(?:der|die|das)\s+genannte[nrsm]?\s+([A-ZÄÖÜ][A-Za-zÄÖÜäöüß\-]{2,30})")

_ZH_STOP_BREAK = re.compile(r"[的与和及在为向由从将于把并或且，。；：、（）\(\)]")
_JA_STOP_BREAK = re.compile(r"[がをのはにでとへやも、。；：（）\(\)]")
_EN_TAIL_STOPS = frozenset(
    {
        "comprising",
        "wherein",
        "configured",
        "coupled",
        "connected",
        "having",
        "prefetches",
        "includes",
        "is",
        "are",
        "to",
        "for",
        "of",
        "in",
        "on",
        "by",
        "with",
        "and",
        "or",
        "that",
        "which",
    }
)
_EN_GENERIC_NOUNS = frozenset({"claim", "claims", "method", "apparatus", "system", "device", "output"})

_FINDING_TO_QUARANTINE: dict[ValidationFindingCode, QuarantineErrorCode] = {
    ValidationFindingCode.FORWARD_REFERENCE: QuarantineErrorCode.FORWARD_REFERENCE,
    ValidationFindingCode.DANGLING_REFERENCE: QuarantineErrorCode.DANGLING_REFERENCE,
    ValidationFindingCode.CYCLIC_DEPENDENCY: QuarantineErrorCode.CYCLIC_DEPENDENCY,
    ValidationFindingCode.MULTI_DEP_CHAIN_FORBIDDEN: QuarantineErrorCode.MULTI_DEP_CHAIN_FORBIDDEN,
    ValidationFindingCode.MISSING_ANTECEDENT_BASIS: QuarantineErrorCode.MISSING_ANTECEDENT_BASIS,
    ValidationFindingCode.STALE_RULE_VERSION: QuarantineErrorCode.STALE_RULE_VERSION,
}


def _extract_backrefs(claim: ClaimNode) -> list[tuple[int, str]]:
    """Return list of (char_offset_in_claim_text, normalized_term) definite back-references."""
    results: list[tuple[int, str]] = []
    text = claim.text

    if claim.language == "zh":
        for m in _ZH_BACKREF_RE.finditer(text):
            raw = m.group(1)
            parts = _ZH_STOP_BREAK.split(raw)
            term = parts[0].strip() if parts else ""
            if len(term) >= 2:
                results.append((m.start(), term))
        return results

    if claim.language == "ja":
        for m in _JA_BACKREF_RE.finditer(text):
            raw = m.group(1)
            parts = _JA_STOP_BREAK.split(raw)
            term = parts[0].strip() if parts else ""
            if len(term) >= 2:
                results.append((m.start(), term))
        return results

    if claim.language == "de":
        for m in _DE_BACKREF_RE.finditer(text):
            term = m.group(1).strip()
            if len(term) >= 3:
                results.append((m.start(), term))
        return results

    # English default
    for m in _EN_BACKREF_RE.finditer(text):
        words = m.group(1).strip().split()
        cleaned: list[str] = []
        for w in words:
            lw = w.lower().strip(".,;:()")
            if not lw or lw in _EN_TAIL_STOPS:
                break
            cleaned.append(lw)
        if not cleaned:
            continue
        if len(cleaned) == 1 and cleaned[0] in _EN_GENERIC_NOUNS:
            continue
        results.append((m.start(), " ".join(cleaned)))
    return results


class AntecedentValidator:
    """Validates claim dependency graphs, multi-dep chains, and antecedent basis."""

    def __init__(
        self,
        dossier_id: str,
        rule: JurisdictionRuleVersion,
        policy: EmitPolicy = EmitPolicy.FULL_CLAIM_SET,
        quarantine_bay: MalformedClaimBay | None = None,
    ) -> None:
        self._dossier_id = dossier_id
        self._rule = rule
        self._policy = policy
        self._bay = quarantine_bay
        self._claims: dict[int, ClaimNode] = {}
        self._order: list[int] = []
        self._emitted_nums: set[int] = set()
        self._emitted_claims: list[ClaimNode] = []
        self._findings: list[ValidationFinding] = []
        self._recorded_keys: set[tuple[int, str, int | None, str]] = set()
        self._retractions: list[ValidationRetraction] = []
        self._finalized = False

    @property
    def policy(self) -> EmitPolicy:
        return self._policy

    @property
    def rule(self) -> JurisdictionRuleVersion:
        return self._rule

    def attach_boundary_retractions(self, retractions: object) -> None:
        """Record boundary retractions produced by the FSM so the final report can
        state which reference conclusions were withdrawn when a boundary was overturned."""
        for raw in retractions or ():
            item = ValidationRetraction(
                boundary_revision=int(getattr(raw, "revision", 0) or 0),
                claim_number=int(getattr(raw, "candidate_claim_number", 0) or 0),
                merged_into_claim=int(getattr(raw, "merged_into_claim", 0) or 0),
                reason=str(getattr(raw, "reason", "")),
                withdrawn_referenced_claims=tuple(
                    int(n) for n in getattr(raw, "withdrawn_referenced_claims", ())
                ),
            )
            if item not in self._retractions:
                self._retractions.append(item)

    def retract_boundary(self, boundary_revision: int, reason: str = "") -> ValidationRetraction | None:
        """Withdraw findings emitted for a tentative boundary revision.

        Used by streaming consumers that submitted provisional claims early: findings
        tagged with the revision are removed from the report and the withdrawal is logged.
        """
        removed = [f for f in self._findings if f.boundary_revision == boundary_revision]
        if removed:
            self._findings = [f for f in self._findings if f.boundary_revision != boundary_revision]
        retraction = ValidationRetraction(
            boundary_revision=boundary_revision,
            claim_number=removed[0].claim_number if removed else 0,
            merged_into_claim=0,
            reason=reason or "BOUNDARY_RETRACTED",
            withdrawn_referenced_claims=tuple(
                {f.referenced_claim for f in removed if f.referenced_claim is not None}
            ),
        )
        if retraction not in self._retractions:
            self._retractions.append(retraction)
        return retraction

    def submit_claim(self, claim: ClaimNode) -> EarlyEmitStep:
        """Register a newly parsed claim and optionally emit it immediately under EARLY_EMIT."""
        self._claims[claim.claim_number] = claim
        if claim.claim_number not in self._order:
            self._order.append(claim.claim_number)

        step_findings: list[ValidationFinding] = []
        newly_emitted: list[ClaimNode] = []

        if claim.rule_version != self._rule.version:
            self._record_finding(
                ValidationFinding(
                    claim_number=claim.claim_number,
                    code=ValidationFindingCode.STALE_RULE_VERSION,
                    detail=(
                        f"Claim {claim.claim_number} parsed under rule v{claim.rule_version}, "
                        f"expected v{self._rule.version}"
                    ),
                ),
                claim,
                step_findings,
            )

        if self._policy == EmitPolicy.EARLY_EMIT:
            can_emit_now = True
            for ref in claim.referenced_claims:
                if ref == claim.claim_number:
                    self._record_finding(
                        ValidationFinding(
                            claim_number=claim.claim_number,
                            code=ValidationFindingCode.CYCLIC_DEPENDENCY,
                            detail=f"Claim {claim.claim_number} references itself",
                            referenced_claim=ref,
                        ),
                        claim,
                        step_findings,
                    )
                    can_emit_now = False
                elif ref > claim.claim_number and not self._rule.allow_forward_reference:
                    self._record_finding(
                        ValidationFinding(
                            claim_number=claim.claim_number,
                            code=ValidationFindingCode.FORWARD_REFERENCE,
                            detail=(
                                f"Claim {claim.claim_number} has forbidden forward reference "
                                f"to claim {ref}"
                            ),
                            referenced_claim=ref,
                        ),
                        claim,
                        step_findings,
                    )
                    can_emit_now = False
                elif ref not in self._claims:
                    can_emit_now = False

            if can_emit_now and claim.claim_number not in self._emitted_nums:
                self._validate_single_claim_rules(claim, step_findings)
                if not step_findings:
                    self._emitted_nums.add(claim.claim_number)
                    self._emitted_claims.append(claim)
                    newly_emitted.append(claim)

        buffered = len(self._claims) - len(self._emitted_nums)
        return EarlyEmitStep(
            policy=self._policy,
            newly_emitted=tuple(newly_emitted),
            findings=tuple(step_findings),
            buffered_count=max(0, buffered),
        )

    def finalize(self) -> ValidationReport:
        """Run full-claim-set graph validation (cycles, dangling refs, multi-dep, antecedents)."""
        if not self._finalized:
            self._run_full_validation()
            self._finalized = True

        dep_order = self._topological_order()
        return ValidationReport(
            dossier_id=self._dossier_id,
            jurisdiction=self._rule.jurisdiction,
            rule_version=self._rule.version,
            policy=self._policy,
            is_valid=(len(self._findings) == 0),
            emitted_claim_numbers=tuple(c.claim_number for c in self._emitted_claims),
            findings=tuple(self._findings),
            dependency_order=tuple(dep_order),
            retractions=tuple(self._retractions),
        )

    def _run_full_validation(self) -> None:
        cycle_nodes = self._detect_cycles()
        for num in self._order:
            claim = self._claims[num]
            claim_findings: list[ValidationFinding] = []

            if num in cycle_nodes and num not in claim.referenced_claims:
                self._record_finding(
                    ValidationFinding(
                        claim_number=num,
                        code=ValidationFindingCode.CYCLIC_DEPENDENCY,
                        detail=f"Claim {num} participates in a cyclic dependency chain",
                    ),
                    claim,
                    claim_findings,
                )

            for ref in claim.referenced_claims:
                if ref == num:
                    self._record_finding(
                        ValidationFinding(
                            claim_number=num,
                            code=ValidationFindingCode.CYCLIC_DEPENDENCY,
                            detail=f"Claim {num} references itself",
                            referenced_claim=ref,
                        ),
                        claim,
                        claim_findings,
                    )
                    continue
                if ref > num and not self._rule.allow_forward_reference:
                    self._record_finding(
                        ValidationFinding(
                            claim_number=num,
                            code=ValidationFindingCode.FORWARD_REFERENCE,
                            detail=f"Claim {num} references higher-numbered claim {ref}",
                            referenced_claim=ref,
                        ),
                        claim,
                        claim_findings,
                    )
                if ref not in self._claims:
                    self._record_finding(
                        ValidationFinding(
                            claim_number=num,
                            code=ValidationFindingCode.DANGLING_REFERENCE,
                            detail=f"Claim {num} references non-existent claim {ref}",
                            referenced_claim=ref,
                        ),
                        claim,
                        claim_findings,
                    )

            self._validate_single_claim_rules(claim, claim_findings)

            if num not in self._emitted_nums and not self._has_error_for_claim(num):
                self._emitted_nums.add(num)
                self._emitted_claims.append(claim)

    def _validate_single_claim_rules(
        self,
        claim: ClaimNode,
        step_findings: list[ValidationFinding],
    ) -> None:
        if (
            not self._rule.allow_multi_dep_on_multi_dep
            and claim.kind == ClaimKind.MULTIPLE_DEPENDENT
        ):
            for ref in claim.referenced_claims:
                parent = self._claims.get(ref)
                if parent is not None and parent.kind == ClaimKind.MULTIPLE_DEPENDENT:
                    self._record_finding(
                        ValidationFinding(
                            claim_number=claim.claim_number,
                            code=ValidationFindingCode.MULTI_DEP_CHAIN_FORBIDDEN,
                            detail=(
                                f"Multiple-dependent claim {claim.claim_number} may not depend "
                                f"on multiple-dependent claim {ref} under "
                                f"{self._rule.jurisdiction} v{self._rule.version}"
                            ),
                            referenced_claim=ref,
                        ),
                        claim,
                        step_findings,
                    )

        if self._rule.require_antecedent_basis:
            ancestors = self._collect_ancestors(claim.claim_number)
            ancestor_corpus = "\n".join(self._claims[a].text for a in ancestors if a in self._claims)
            ancestor_lower = ancestor_corpus.lower()
            for pos, term in _extract_backrefs(claim):
                prior_in_same = claim.text[:pos]
                if not self._term_has_antecedent(
                    term=term,
                    language=claim.language,
                    prior_same_claim=prior_in_same,
                    ancestor_corpus=ancestor_corpus,
                    ancestor_lower=ancestor_lower,
                ):
                    self._record_finding(
                        ValidationFinding(
                            claim_number=claim.claim_number,
                            code=ValidationFindingCode.MISSING_ANTECEDENT_BASIS,
                            detail=(
                                f"Claim {claim.claim_number} refers to '{term}' "
                                f"without antecedent basis in claim or ancestors"
                            ),
                            missing_term=term,
                        ),
                        claim,
                        step_findings,
                    )

    @staticmethod
    def _term_has_antecedent(
        term: str,
        language: str,
        prior_same_claim: str,
        ancestor_corpus: str,
        ancestor_lower: str,
    ) -> bool:
        if language in ("zh", "ja"):
            if term in prior_same_claim or term in ancestor_corpus:
                return True
            if len(term) >= 3:
                # Allow compound suffix/prefix match for long CJK technical nouns.
                for sub_len in range(len(term) - 1, 1, -1):
                    prefix = term[:sub_len]
                    suffix = term[-sub_len:]
                    if (
                        prefix in prior_same_claim
                        or prefix in ancestor_corpus
                        or suffix in prior_same_claim
                        or suffix in ancestor_corpus
                    ):
                        return True
            return False

        if language == "de":
            t_low = term.lower()
            return t_low in prior_same_claim.lower() or t_low in ancestor_lower

        t_low = term.lower()
        prior_low = prior_same_claim.lower()
        if t_low in prior_low or t_low in ancestor_lower:
            return True
        words = t_low.split()
        if len(words) >= 2:
            for length in range(len(words) - 1, 1, -1):
                prefix = " ".join(words[:length])
                if prefix in prior_low or prefix in ancestor_lower:
                    return True
            head_pair = " ".join(words[-2:])
            if head_pair in prior_low or head_pair in ancestor_lower:
                return True
        return False

    def _collect_ancestors(self, claim_number: int) -> list[int]:
        visited: set[int] = set()
        stack = list(self._claims[claim_number].referenced_claims)
        ancestors: list[int] = []
        while stack:
            curr = stack.pop()
            if curr == claim_number or curr in visited:
                continue
            visited.add(curr)
            if curr in self._claims:
                ancestors.append(curr)
                stack.extend(self._claims[curr].referenced_claims)
        return ancestors

    def _detect_cycles(self) -> set[int]:
        color: dict[int, int] = {n: 0 for n in self._claims}
        in_cycle: set[int] = set()
        path: list[int] = []

        def _dfs(node: int) -> None:
            color[node] = 1
            path.append(node)
            for nxt in self._claims[node].referenced_claims:
                if nxt not in self._claims:
                    continue
                if color[nxt] == 1:
                    idx = path.index(nxt)
                    in_cycle.update(path[idx:])
                elif color[nxt] == 0:
                    _dfs(nxt)
            path.pop()
            color[node] = 2

        for num in self._order:
            if color[num] == 0:
                _dfs(num)
        return in_cycle

    def _topological_order(self) -> list[int]:
        indegree: dict[int, int] = {n: 0 for n in self._order}
        dependents: dict[int, list[int]] = {n: [] for n in self._order}
        for num in self._order:
            for parent in self._claims[num].referenced_claims:
                if parent in self._claims and parent != num:
                    dependents[parent].append(num)
                    indegree[num] += 1
        ready = sorted(n for n, deg in indegree.items() if deg == 0)
        ordered: list[int] = []
        while ready:
            curr = ready.pop(0)
            ordered.append(curr)
            for child in dependents[curr]:
                indegree[child] -= 1
                if indegree[child] == 0:
                    ready.append(child)
                    ready.sort()
        return ordered

    def _has_error_for_claim(self, claim_number: int) -> bool:
        return any(f.claim_number == claim_number for f in self._findings)

    def _record_finding(
        self,
        finding: ValidationFinding,
        claim: ClaimNode,
        step_findings: list[ValidationFinding],
    ) -> None:
        key = (
            finding.claim_number,
            finding.code.value,
            finding.referenced_claim,
            finding.missing_term,
        )
        if key in self._recorded_keys:
            return
        self._recorded_keys.add(key)
        self._findings.append(finding)
        step_findings.append(finding)
        if self._bay is not None:
            q_code = _FINDING_TO_QUARANTINE[finding.code]
            self._bay.quarantine(
                code=q_code,
                span=claim.span,
                excerpt=claim.text,
                detail=finding.detail,
                claim_number=claim.claim_number,
                severity=QuarantineSeverity.ERROR,
                enter_resync=False,
            )
