# Functional Specification

## Data Model

### Dual Offset Span (`TextSpan`)

Every parsed claim, dependent reference phrase, and nested sub-clause records four integer offsets:

- `byte_start`: Inclusive UTF-8 byte offset in the raw input stream.
- `byte_end`: Exclusive UTF-8 byte offset in the raw input stream.
- `char_start`: Inclusive Unicode codepoint offset after optional leading BOM.
- `char_end`: Exclusive Unicode codepoint offset after optional leading BOM.

For any valid non-corrupted span, slicing the raw input bytes at `[byte_start:byte_end]` and decoding as UTF-8 equals slicing the decoded content string at `[char_start:char_end]`.

### Supported Claim Syntax

| Language | Claim Header Examples | Dependency Reference Examples | Sub-Clause Markers |
| --- | --- | --- | --- |
| Chinese (`zh`) | `1.`, `权利要求1.` | `如权利要求1所述`, `根据权利要求1或2`, `如权利要求1至3` | `(a)`, `(i)`, `（1）`, `（一）` |
| English (`en`) | `1.`, `Claim 1.` | `according to claim 1`, `of claim 1 or 2`, `of claims 1 to 3` | `(a)`, `(b)`, `(i)`, `(ii)` |
| Japanese (`ja`) | `請求項1`, `1.` | `請求項1に記載`, `請求項1または2に記載`, `請求項1〜3` | `(a)`, `(1)`, `（ア）` |
| German (`de`) | `Anspruch 1.`, `1.` | `nach Anspruch 1`, `nach Anspruch 1 oder 2`, `nach Anspruch 1 bis 3` | `(a)`, `(i)` |

### Jurisdiction Examination Rules

Each jurisdiction (`CNIPA`, `USPTO`, `EPO`, `JPO`) stores an immutable revisioned rule record in SQLite WAL:

- `jurisdiction`: Jurisdiction code.
- `version`: Monotonically increasing rule version integer.
- `revision`: Optimistic locking counter incremented on every update.
- `allow_multi_dep_on_multi_dep`: Boolean governing whether a multiple-dependent claim may depend on another multiple-dependent claim.
- `allow_forward_reference`: Boolean governing whether claim `N` may reference claim `M > N`.
- `max_nesting_depth`: Maximum allowed nested sub-clause parenthesis depth.
- `require_antecedent_basis`: Enables antecedent term checks for definite back-references (`the`, `said`, `所述`, `前記`, `der genannte`).
- `max_claim_bytes`: Hard byte cap for a single claim before quarantine.

## Error & Quarantine Codes

- `INVALID_UTF8_SEQUENCE`: Malformed UTF-8 bytes isolated during incremental decoding.
- `UNCLOSED_SUBCLAUSE`: Claim ended or hit EOF with unclosed parenthetical nesting.
- `MAX_DEPTH_EXCEEDED`: Nested sub-clause depth exceeded the active jurisdiction rule limit.
- `MAX_CLAIM_BYTES_EXCEEDED`: Single claim exceeded configured byte limit.
- `TRUNCATED_EOF_CLAIM`: Stream ended mid-claim without terminal punctuation or closure.
- `GARBLED_FRAGMENT`: Unparseable leading text or invalid claim header fragment before resync.
- `FORWARD_REFERENCE`: Claim references a higher-numbered claim when forbidden.
- `DANGLING_REFERENCE`: Claim references a non-existent claim number.
- `CYCLIC_DEPENDENCY`: Self-reference or mutual dependency cycle detected.
- `MULTI_DEP_CHAIN_FORBIDDEN`: Multiple-dependent claim references another multiple-dependent claim under a strict jurisdiction.
- `MISSING_ANTECEDENT_BASIS`: Definite back-reference term not introduced in the claim or its ancestor chain.
- `STALE_RULE_VERSION`: Active dossier rule version was superseded by a jurisdiction update.

## Persistence & Concurrency Contracts

- SQLite runs with `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=NORMAL`.
- Jurisdiction rule updates require `expected_revision` matching the stored revision; mismatches fail with HTTP `409 Conflict` (`OptimisticLockError`).
- Claim-tree commits require an `idempotency_key`: identical `(idempotency_key, payload_hash)` replays return the prior committed record; identical key with divergent payload fails with `IdempotencyConflictError`.
- Updating a jurisdiction rule automatically invalidates active sessions pinned to older revisions.
