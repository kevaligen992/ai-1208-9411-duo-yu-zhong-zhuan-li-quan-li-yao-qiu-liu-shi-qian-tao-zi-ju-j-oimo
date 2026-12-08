# System Architecture and Design

## Overview

`patent_claim_parser` parses streaming multilingual patent claim sets (Chinese, English, Japanese, and German) into structured independent/dependent claim trees with nested sub-clause spans and exact source byte/codepoint offsets.

The package is structured as eight independent domain modules arranged in a strict directed acyclic graph (DAG), coordinated by `runtime.py` and exposed over both CLI (`cli.py`) and HTTP (`server.py`).

## Module Dependency DAG

```text
Layer 0: dossier_intake | offset_decoder | patent_repo
Layer 1: clause_scanner (offset_decoder) | malformed_claims (offset_decoder, patent_repo)
Layer 2: dependency_fsm (offset_decoder, clause_scanner, patent_repo, malformed_claims)
Layer 3: antecedent_check (dependency_fsm, patent_repo, malformed_claims)
Layer 4: boundary_eval (offset_decoder, clause_scanner, dependency_fsm, antecedent_check, malformed_claims, patent_repo)
Top:     runtime -> cli, server
```

## Core Processing Pipeline

1. **Bounded Stream Intake (`dossier_intake`)**: Each patent dossier gets a dedicated bounded intake queue with monotonic sequence tracking, duplicate chunk suppression by `(seq, sha256)`, content-based replay of the terminal EOF packet under concurrent retries (exactly one effective finalization), and high-watermark backpressure signals when buffered bytes approach `max_buffer_bytes`.
2. **Incremental UTF-8 & Dual-Offset Decoding (`offset_decoder`)**: Raw bytes are decoded incrementally into `DecodedChar` items carrying exact `[byte_start, byte_end)` and `[char_start, char_end)` positions. Leading UTF-8 BOM (`0xEF 0xBB 0xBF`) is tracked separately so content offsets align cleanly against both raw byte slices and Unicode text indices. Invalid byte sequences emit recovery events rather than terminating the stream.
3. **Chunk-Invariant Clause Scanning (`clause_scanner`)**: The character-driven lexer buffers only the minimal lookahead required for line-start claim headers, multilingual dependency phrases, parenthetical markers, escaped string quotes, and clause delimiters. Feeding the same payload in 1-byte increments, random splits, or one contiguous buffer yields identical token streams and offsets.
4. **Claim Hierarchy & Sub-Clause State Machine (`dependency_fsm`)**: Consumes tokens to construct `ClaimNode` objects and nested `SubClauseNode` trees. Enforces `max_nesting_depth` and `max_claim_bytes` from the active `JurisdictionRuleVersion`. Structural violations route the offending claim into `malformed_claims` and advance to the next valid claim header boundary. Line-start numbers inside still-open parentheses are tracked as revisioned **tentative boundaries**; the enclosing close overturns them (merging the numbered segments as nested clauses and emitting `BoundaryRetraction` records with the affected reference conclusions), while EOF without closure confirms the resync anchor. Reversed reference ranges (`start > end`) quarantine the owning claim with `REVERSED_RANGE` and resume at the next header.
5. **Antecedent & Reference Validation (`antecedent_check`)**: Evaluates dependency references (single, list, and range references), checks antecedent basis across ancestor claims, rejects forward references and dependency cycles, and applies jurisdiction-specific multiple-dependent-on-multiple-dependent rules. Supports both `EARLY_EMIT` and `FULL_CLAIM_SET` emission policies and records `ValidationRetraction` entries for boundaries withdrawn by later text.
6. **Rule Version Propagation & Session Invalidation (`patent_repo` + `malformed_claims`)**: `patent_repo` persists jurisdiction rule versions in SQLite WAL mode with optimistic concurrency control (`revision`). When an operator updates a jurisdiction rule version via `POST /api/v1/jurisdictions`, active dossier sessions pinned to older revisions are invalidated in `patent_repo` and recorded in `malformed_claims`, preventing mixed-version validation results.
7. **Equivalence, Benchmark & Fuzz Verification (`boundary_eval`)**: Verifies 1-byte / random-cut / whole-text equivalence and exact source slice round-tripping, measures throughput/P95 latency/`tracemalloc` peak memory, and runs adversarial fuzz corpora.
