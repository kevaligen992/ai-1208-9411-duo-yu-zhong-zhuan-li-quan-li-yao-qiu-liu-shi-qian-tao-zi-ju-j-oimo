"""Coordinator runtime wiring all eight patent claim parsing domain modules."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import threading

from patent_claim_parser.antecedent_check.contracts import EmitPolicy, ValidationReport
from patent_claim_parser.antecedent_check.service import AntecedentValidator
from patent_claim_parser.boundary_eval.service import BoundaryEvaluator
from patent_claim_parser.clause_scanner.service import IncrementalClauseScanner
from patent_claim_parser.dependency_fsm.contracts import ClaimTreeResult
from patent_claim_parser.dependency_fsm.service import PatentDependencyFSM
from patent_claim_parser.dossier_intake.contracts import (
    DossierIntakeConfig,
    IntakeError,
    IntakeErrorCode,
)
from patent_claim_parser.dossier_intake.service import DossierIntakeManager
from patent_claim_parser.malformed_claims.service import MalformedClaimBay
from patent_claim_parser.offset_decoder.service import IncrementalOffsetDecoder
from patent_claim_parser.patent_repo.contracts import (
    ClaimCommitRecord,
    JurisdictionRuleUpdate,
    JurisdictionRuleVersion,
)
from patent_claim_parser.patent_repo.service import PatentRepository


def _resolve_data_dir(data_dir: str | Path | None) -> Path:
    if data_dir is not None:
        return Path(data_dir)
    env_dir = os.environ.get("APP_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path("/tmp/patent_claim_parser_data")


def _load_fixture_dossiers() -> list[dict[str, str]]:
    candidates = [
        Path(__file__).resolve().parents[2] / "fixtures" / "sample_workload.json",
        Path("/app/fixtures/sample_workload.json"),
    ]
    for path in candidates:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            return list(data.get("dossiers", []))
    return [
        {
            "dossier_id": "CN202610018842.1",
            "jurisdiction": "CNIPA",
            "language": "zh",
            "text": (
                "1. 一种固态电池热管理装置，包括：(a) 复合相变外壳和(i) 微通道液冷板。\n"
                "2. 如权利要求1所述的固态电池热管理装置，所述微通道液冷板内置流量阀。\n"
            ),
        },
        {
            "dossier_id": "US18/442910",
            "jurisdiction": "USPTO",
            "language": "en",
            "text": (
                "1. A neural accelerator comprising: (a) a tensor core and (b) a controller.\n"
                "2. The accelerator according to claim 1, wherein said controller schedules ops.\n"
            ),
        },
    ]


@dataclass
class _DossierPipeline:
    dossier_id: str
    rule: JurisdictionRuleVersion
    decoder: IncrementalOffsetDecoder
    scanner: IncrementalClauseScanner
    bay: MalformedClaimBay
    fsm: PatentDependencyFSM
    validator: AntecedentValidator
    lock: threading.Lock
    invalidated: bool = False
    completed: bool = False
    commit_record: ClaimCommitRecord | None = None
    last_validation: ValidationReport | None = None


class PatentParserRuntime:
    """Orchestrates intake, decoding, scanning, FSM, validation, quarantine, and WAL storage."""

    def __init__(
        self,
        data_dir: str | Path | None = None,
        intake_config: DossierIntakeConfig | None = None,
    ) -> None:
        self._data_dir = _resolve_data_dir(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._repo = PatentRepository(self._data_dir / "patent_claims.db")
        self._intake = DossierIntakeManager(config=intake_config)
        self._evaluator = BoundaryEvaluator()
        self._pipelines: dict[str, _DossierPipeline] = {}
        self._lock = threading.RLock()

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def repository(self) -> PatentRepository:
        return self._repo

    @property
    def intake(self) -> DossierIntakeManager:
        return self._intake

    def close(self) -> None:
        self._repo.close()

    def health_status(self) -> dict[str, object]:
        rules = self._repo.list_jurisdiction_rules()
        with self._lock:
            active_count = len(self._pipelines)
        return {
            "status": "ok",
            "journal_mode": self._repo.get_journal_mode(),
            "active_dossiers": active_count,
            "jurisdictions": {r.jurisdiction: {"version": r.version, "revision": r.revision} for r in rules},
        }

    def create_dossier(
        self,
        dossier_id: str,
        jurisdiction: str = "CNIPA",
        emit_policy: str = "FULL_CLAIM_SET",
    ) -> dict[str, object]:
        """Initialize a streaming patent dossier session pinned to the active jurisdiction rule."""
        policy = EmitPolicy(emit_policy.upper())
        rule = self._repo.get_jurisdiction_rule(jurisdiction)
        self._intake.open_dossier(dossier_id, rule.jurisdiction, rule.version)

        bay = MalformedClaimBay(dossier_id=dossier_id, rule=rule)
        pipeline = _DossierPipeline(
            dossier_id=dossier_id,
            rule=rule,
            decoder=IncrementalOffsetDecoder(strip_leading_bom=True),
            scanner=IncrementalClauseScanner(),
            bay=bay,
            fsm=PatentDependencyFSM(dossier_id=dossier_id, rule=rule, quarantine_bay=bay),
            validator=AntecedentValidator(
                dossier_id=dossier_id,
                rule=rule,
                policy=policy,
                quarantine_bay=bay,
            ),
            lock=threading.Lock(),
        )
        with self._lock:
            self._pipelines[dossier_id] = pipeline

        checkpoint = self._repo.upsert_dossier_checkpoint(
            dossier_id=dossier_id,
            jurisdiction=rule.jurisdiction,
            pinned_version=rule.version,
            pinned_revision=rule.revision,
            status="OPEN",
            bytes_consumed=0,
            chars_emitted=0,
            last_chunk_seq=-1,
        )
        return {
            "dossier_id": dossier_id,
            "jurisdiction": rule.jurisdiction,
            "rule": rule.to_dict(),
            "emit_policy": policy.value,
            "checkpoint": checkpoint.to_dict(),
        }

    def ingest_chunk(
        self,
        dossier_id: str,
        payload: bytes,
        seq: int | None = None,
        is_eof: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Ingest one raw UTF-8 byte chunk into a dossier and advance the streaming pipeline."""
        pipeline = self._get_pipeline(dossier_id)
        with pipeline.lock:
            if pipeline.invalidated:
                raise IntakeError(
                    IntakeErrorCode.DOSSIER_INVALIDATED,
                    f"Dossier '{dossier_id}' was invalidated by a jurisdiction rule update",
                    dossier_id=dossier_id,
                )

            current_rule = self._repo.get_jurisdiction_rule(pipeline.rule.jurisdiction)
            if current_rule.version != pipeline.rule.version:
                pipeline.invalidated = True
                pipeline.bay.record_stale_rule_version(
                    active_rule=current_rule,
                    byte_cursor=pipeline.decoder.total_bytes_consumed,
                    char_cursor=pipeline.decoder.total_chars_emitted,
                )
                raise IntakeError(
                    IntakeErrorCode.DOSSIER_INVALIDATED,
                    f"Dossier '{dossier_id}' rule version v{pipeline.rule.version} superseded by v{current_rule.version}",
                    dossier_id=dossier_id,
                )

            receipt = self._intake.ingest_chunk(
                dossier_id=dossier_id,
                payload=payload,
                seq=seq,
                is_eof=is_eof,
            )

            drained = self._intake.drain_chunks(dossier_id=dossier_id, max_chunks=64)
            newly_emitted_claims: list[int] = []
            boundary_events: list[dict[str, object]] = []
            for item in drained:
                step = pipeline.decoder.feed(item.payload, is_eof=item.is_eof)
                tokens = pipeline.scanner.feed(step.chars, is_eof=item.is_eof)
                claims = pipeline.fsm.feed(tokens)
                for claim in claims:
                    emit_step = pipeline.validator.submit_claim(claim)
                    for emitted in emit_step.newly_emitted:
                        newly_emitted_claims.append(emitted.claim_number)
                for event in pipeline.fsm.drain_boundary_events():
                    boundary_events.append(event.to_dict())
                if item.is_eof:
                    pipeline.completed = True
                    _, fsm_retractions = pipeline.fsm.boundary_ledger()
                    pipeline.validator.attach_boundary_retractions(fsm_retractions)
                    pipeline.last_validation = pipeline.validator.finalize()

            status = "COMPLETED" if pipeline.completed else "STREAMING"
            checkpoint = self._repo.upsert_dossier_checkpoint(
                dossier_id=dossier_id,
                jurisdiction=pipeline.rule.jurisdiction,
                pinned_version=pipeline.rule.version,
                pinned_revision=pipeline.rule.revision,
                status=status,
                bytes_consumed=pipeline.decoder.total_bytes_consumed,
                chars_emitted=pipeline.decoder.total_chars_emitted,
                last_chunk_seq=receipt.seq,
            )

            commit_dict: dict[str, object] | None = None
            if pipeline.completed:
                tree = pipeline.fsm.build_tree()
                validation = pipeline.last_validation or pipeline.validator.finalize()
                quarantine = pipeline.bay.report()
                idem_key = idempotency_key or f"{dossier_id}:v{pipeline.rule.version}:commit"
                commit = self._repo.commit_claim_tree(
                    idempotency_key=idem_key,
                    dossier_id=dossier_id,
                    jurisdiction=pipeline.rule.jurisdiction,
                    rule_version=pipeline.rule.version,
                    claim_tree_payload={
                        "tree": tree.to_dict(),
                        "validation": validation.to_dict(),
                        "quarantine": quarantine.to_dict(),
                    },
                )
                pipeline.commit_record = commit
                commit_dict = commit.to_dict()

            return {
                "dossier_id": dossier_id,
                "seq": receipt.seq,
                "accepted_bytes": receipt.accepted_bytes,
                "deduplicated": receipt.deduplicated,
                "backpressure": receipt.backpressure.value,
                "status": status,
                "newly_emitted_claims": newly_emitted_claims,
                "boundary_events": boundary_events,
                "checkpoint": checkpoint.to_dict(),
                "commit": commit_dict,
            }

    def get_dossier_claims(self, dossier_id: str) -> dict[str, object]:
        """Return parsed claim hierarchy, dual offsets, validation findings, and quarantine data."""
        pipeline = self._get_pipeline(dossier_id)
        with pipeline.lock:
            tree: ClaimTreeResult = pipeline.fsm.build_tree()
            tree_dict = tree.to_dict()
            validation = (
                pipeline.last_validation
                if pipeline.last_validation is not None
                else pipeline.validator.finalize()
                if pipeline.completed
                else None
            )
            quarantine = pipeline.bay.report()
            checkpoint = self._repo.get_dossier_checkpoint(dossier_id)
            return {
                "dossier_id": dossier_id,
                "jurisdiction": pipeline.rule.jurisdiction,
                "rule_version": pipeline.rule.version,
                "invalidated": pipeline.invalidated,
                "completed": pipeline.completed,
                "bom_detected": pipeline.decoder.bom_detected,
                "tree": tree_dict,
                "boundary_decisions": tree_dict["boundary_decisions"],
                "retractions": tree_dict["retractions"],
                "tentative_claims": [
                    node.to_dict() for node in pipeline.fsm.snapshot_tentative_claims()
                ],
                "validation": validation.to_dict() if validation is not None else None,
                "quarantine": quarantine.to_dict(),
                "checkpoint": checkpoint.to_dict() if checkpoint is not None else None,
                "commit": pipeline.commit_record.to_dict() if pipeline.commit_record else None,
            }

    def update_jurisdiction_rule(self, update: JurisdictionRuleUpdate) -> dict[str, object]:
        """Update jurisdiction rules with optimistic locking and invalidate stale active dossiers."""
        new_rule, repo_invalidated = self._repo.update_jurisdiction_rule(update)
        intake_invalidated = self._intake.invalidate_jurisdiction_sessions(
            jurisdiction=new_rule.jurisdiction,
            min_rule_version=new_rule.version,
        )
        all_invalidated = sorted(set(repo_invalidated) | set(intake_invalidated))

        with self._lock:
            pipelines = list(self._pipelines.values())
        for pipe in pipelines:
            with pipe.lock:
                if (
                    pipe.rule.jurisdiction == new_rule.jurisdiction
                    and pipe.rule.version < new_rule.version
                    and not pipe.completed
                    and not pipe.invalidated
                ):
                    pipe.invalidated = True
                    pipe.bay.record_stale_rule_version(
                        active_rule=new_rule,
                        byte_cursor=pipe.decoder.total_bytes_consumed,
                        char_cursor=pipe.decoder.total_chars_emitted,
                    )
                    if pipe.dossier_id not in all_invalidated:
                        all_invalidated.append(pipe.dossier_id)

        all_invalidated.sort()
        return {
            "rule": new_rule.to_dict(),
            "invalidated_dossiers": all_invalidated,
        }

    def run_demo(self) -> dict[str, object]:
        """Run end-to-end multilingual demo with split-equivalence and rule propagation."""
        dossiers = _load_fixture_dossiers()
        results: list[dict[str, object]] = []
        equivalence_checks: list[dict[str, object]] = []

        for idx, item in enumerate(dossiers):
            did = f"demo-{idx + 1}-{item['dossier_id']}"
            jur = item["jurisdiction"]
            text = item["text"]
            raw = (b"\xef\xbb\xbf" if idx == 0 else b"") + text.encode("utf-8")

            self.create_dossier(did, jurisdiction=jur, emit_policy="FULL_CLAIM_SET")
            # Deliver in deliberately small 7-byte slices to split CJK/Kana/umlaut bytes.
            step_size = 7
            seq = 0
            for pos in range(0, len(raw), step_size):
                piece = raw[pos : pos + step_size]
                is_last = (pos + step_size) >= len(raw)
                self.ingest_chunk(did, piece, seq=seq, is_eof=is_last)
                seq += 1

            claim_view = self.get_dossier_claims(did)
            rule = self._repo.get_jurisdiction_rule(jur)
            eq_report = self._evaluator.verify_split_equivalence(raw, rule=rule, seed=42 + idx)
            equivalence_checks.append(
                {
                    "dossier_id": did,
                    "jurisdiction": jur,
                    "passed": eq_report.passed,
                    "spans_verified": eq_report.spans_verified,
                }
            )
            results.append(
                {
                    "dossier_id": did,
                    "jurisdiction": jur,
                    "claims_parsed": len(claim_view["tree"]["claims"]),
                    "is_valid": claim_view["validation"]["is_valid"],
                    "quarantined": claim_view["quarantine"]["total_records"],
                    "bom_detected": claim_view["bom_detected"],
                }
            )

        # Demonstrate cross-module jurisdiction rule update invalidating an in-flight dossier.
        stale_id = "demo-stale-cnipa"
        self.create_dossier(stale_id, jurisdiction="CNIPA")
        self.ingest_chunk(stale_id, "1. 一种测试装置，包括传感器。".encode("utf-8"), seq=0, is_eof=False)
        cnipa_rule = self._repo.get_jurisdiction_rule("CNIPA")
        rule_update = self.update_jurisdiction_rule(
            JurisdictionRuleUpdate(
                jurisdiction="CNIPA",
                expected_revision=cnipa_rule.revision,
                allow_multi_dep_on_multi_dep=True,
                max_nesting_depth=7,
            )
        )
        stale_view = self.get_dossier_claims(stale_id)

        return {
            "dossiers": results,
            "equivalence_checks": equivalence_checks,
            "rule_propagation": {
                "updated_rule": rule_update["rule"],
                "invalidated_dossiers": rule_update["invalidated_dossiers"],
                "stale_quarantine_codes": stale_view["quarantine"]["counts_by_code"],
            },
        }

    def run_bench(self, chunks: int = 1500) -> dict[str, object]:
        rule = self._repo.get_jurisdiction_rule("CNIPA")
        report = self._evaluator.run_benchmark(chunks=chunks, rule=rule)
        return report.to_dict()

    def run_fuzz(self, cases: int = 36, seed: int = 42) -> dict[str, object]:
        rule = self._repo.get_jurisdiction_rule("CNIPA")
        report = self._evaluator.run_multilingual_fuzz(cases=cases, seed=seed, rule=rule)
        return report.to_dict()

    def run_fault_replay(self, seed: int = 2611) -> dict[str, object]:
        """Replay the deterministic specification edge-case corpus."""
        return self._evaluator.run_fault_replay(seed=seed)

    def parse_text(
        self,
        text: str,
        jurisdiction: str = "CNIPA",
        emit_policy: str = "FULL_CLAIM_SET",
        split: str = "whole",
    ) -> dict[str, object]:
        """Parse a single in-memory multilingual text through the full pipeline.

        `split` selects the chunk partition used to prove streaming invariance:
        ``whole``, ``1byte``, ``7byte``, or ``random`` (deterministic).
        """
        import random as _random

        rule = self._repo.get_jurisdiction_rule(jurisdiction)
        raw = text.encode("utf-8")
        if split == "whole":
            chunks = [raw]
        elif split == "1byte":
            chunks = [raw[i : i + 1] for i in range(len(raw))]
        elif split == "7byte":
            chunks = [raw[i : i + 7] for i in range(0, len(raw), 7)]
        elif split == "random":
            rng = _random.Random(2611)
            chunks = []
            pos = 0
            while pos < len(raw):
                size = rng.randint(1, 13)
                chunks.append(raw[pos : pos + size])
                pos += size
        else:
            raise ValueError(f"unsupported split mode: {split}")

        tree, validation, quarantine, bom, decoded = self._evaluator.run_pipeline_on_chunks(
            chunks=chunks,
            rule=rule,
            policy=EmitPolicy(emit_policy.upper()),
            dossier_id=f"parse-{jurisdiction.lower()}",
        )
        offset_check = self._evaluator.verify_offsets(raw, decoded, tree)
        return {
            "jurisdiction": rule.jurisdiction,
            "split": split,
            "bom_detected": bom,
            "tree": tree.to_dict(),
            "validation": validation.to_dict(),
            "quarantine": quarantine.to_dict(),
            "offset_check": {
                "spans_checked": offset_check.spans_checked,
                "passed": offset_check.passed,
                "mismatches": list(offset_check.mismatches),
            },
        }

    def _get_pipeline(self, dossier_id: str) -> _DossierPipeline:
        with self._lock:
            pipeline = self._pipelines.get(dossier_id)
        if pipeline is None:
            raise IntakeError(
                IntakeErrorCode.DOSSIER_NOT_FOUND,
                f"Dossier '{dossier_id}' not found",
                dossier_id=dossier_id,
            )
        return pipeline
