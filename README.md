> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# patent_claim_parser

Multilingual streaming patent claim nested-clause parser and exact UTF-8 byte/codepoint offset restorer implemented using Python 3.11 standard library modules only.

## Capabilities

- **Streaming UTF-8 & BOM Decoding (`offset_decoder`)**: Incrementally decodes split 2/3/4-byte UTF-8 sequences (CJK, Kana, German umlauts, combining marks) while maintaining exact dual byte offsets and Unicode codepoint offsets.
- **Multilingual Clause Scanning (`clause_scanner`)**: Tokenizes claim headers (`1.`, `Claim 1.`, `請求項1`, `Anspruch 1`), dependent reference clauses (`如权利要求1或2所述`, `according to claim 1 or 2`, `請求項1または2に記載`, `nach Anspruch 1 oder 2`), nested parenthetical sub-clauses `(a) ... (i) ...`, semicolons, and escaped quotes invariant to arbitrary chunk splits. Numeric ranges (`1至120`, `claims 1 to 65`) are retained as complete `RangeReference` descriptors with fully expanded members; reversed ranges (`10至2`) are flagged.
- **Nested Claim Tree State Machine (`dependency_fsm`)**: Builds independent/dependent claim trees and sub-clause hierarchies with bounded nesting depth and bounded claim sizes. A line-start number encountered inside an still-open parenthesis is opened as a **tentative boundary** (`BoundaryDecision`); early reviewers receive the provisional locatable tree via boundary events/snapshots. When later text closes the enclosing group the boundary is **overturned**, the numbered segment is merged as a nested sub-clause, and a `BoundaryRetraction` records the withdrawn reference conclusions (`withdrawn_referenced_claims` / spans). Reversed-range claims are quarantined with `REVERSED_RANGE` (`INVALID_RANGE` alias) and the FSM resyncs at the next claim header so later claims continue.
- **Antecedent & Graph Validation (`antecedent_check`)**: Supports `EARLY_EMIT` and `FULL_CLAIM_SET` modes, checks antecedent basis, blocks forward references and cycles, and enforces jurisdiction-specific multiple-dependent-on-multiple-dependent rules.
- **Quarantine & Resync Bay (`malformed_claims`)**: Isolates unclosed nested clauses, garbled UTF-8 fragments, truncated EOF claims, cyclic references, and stale rule sessions while recovering at the next valid claim boundary.
- **SQLite WAL Persistence (`patent_repo`)**: Persists versioned jurisdiction examination rules (`CNIPA`, `USPTO`, `EPO`, `JPO`) with optimistic locking, idempotent claim-tree commits, dossier checkpoints, and stale session invalidation logs.
- **Intake Backpressure (`dossier_intake`)**: Manages concurrent patent dossier streams with bounded buffers, high-watermark backpressure, and idempotent sequence tracking.
- **Boundary Verification & Benchmarks (`boundary_eval`)**: Verifies 1-byte vs random-cut vs whole-text equivalence and exact offset invariants, runs throughput/P95/`tracemalloc` benchmarks, and executes multilingual fuzzing.

## Quick Start

### Run Unit Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### Run CLI Commands

```bash
PYTHONPATH=src python3 -m patent_claim_parser.cli demo
PYTHONPATH=src python3 -m patent_claim_parser.cli run --text "1. A device comprising a sensor." --split 1byte
PYTHONPATH=src python3 -m patent_claim_parser.cli run -i path/to/claim.txt --jurisdiction CNIPA
PYTHONPATH=src python3 -m patent_claim_parser.cli fault-replay --seed 2611
PYTHONPATH=src python3 -m patent_claim_parser.cli bench --chunks 1500
PYTHONPATH=src python3 -m patent_claim_parser.cli fuzz --seed 42 --cases 40
PYTHONPATH=src python3 -m patent_claim_parser.cli serve --host 0.0.0.0 --port 8000
```

`run` parses one text (file via `--input`, inline via `--text`, or stdin) through the full
decoder→scanner→FSM→validator pipeline and returns the locatable clause tree, boundary
decisions/retractions, quarantine report, and dual-offset check. `fault-replay` replays the
deterministic specification corpus: tentative parenthetical boundaries that are later
overturned (with retracted reference conclusions), complete long ranges, reversed-range
isolation with continued review, multilingual variants, and concurrent last-packet retry
exactly-once semantics.

### Run via Docker Compose

```bash
docker compose up -d --build
curl -fsS http://127.0.0.1:18310/healthz
curl -fsS http://127.0.0.1:18310/routes
```

## HTTP API Routes

- `GET /healthz`: Service health and repository status
- `GET /routes`: Registered HTTP endpoints
- `POST /api/v1/dossiers`: Create a streaming patent dossier session pinned to an active jurisdiction rule version
- `POST /api/v1/dossiers/<id>/chunks`: Ingest a UTF-8 or base64 byte chunk (optional `is_eof: true`)
- `GET /api/v1/dossiers/<id>/claims`: Fetch parsed claim tree, validation findings, offsets, and quarantine report
- `POST /api/v1/jurisdictions`: Update a jurisdiction rule version (optimistic lock on `expected_revision`) and invalidate stale sessions
