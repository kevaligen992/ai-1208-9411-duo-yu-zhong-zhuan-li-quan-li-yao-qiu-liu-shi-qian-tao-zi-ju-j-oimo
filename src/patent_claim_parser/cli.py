"""Command-line entry point for patent_claim_parser (demo, bench, fuzz, serve)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile

from patent_claim_parser.runtime import PatentParserRuntime
from patent_claim_parser.server import serve_forever


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="patent_claim_parser",
        description="Multilingual streaming patent claim nested-clause parser CLI",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Optional writable directory for SQLite WAL persistence",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run end-to-end multilingual demo and rule propagation check")

    run_cmd = sub.add_parser(
        "run",
        help="Parse a text file (or stdin) and return the locatable clause tree as JSON",
    )
    run_cmd.add_argument("--input", "-i", default=None, help="Path to a UTF-8 patent text file")
    run_cmd.add_argument("--text", "-t", default=None, help="Inline patent text")
    run_cmd.add_argument("--jurisdiction", "-j", default="CNIPA", help="Jurisdiction rule set")
    run_cmd.add_argument(
        "--emit-policy",
        default="FULL_CLAIM_SET",
        choices=["FULL_CLAIM_SET", "EARLY_EMIT"],
        help="Validation emission policy",
    )
    run_cmd.add_argument(
        "--split",
        default="whole",
        choices=["whole", "1byte", "7byte", "random"],
        help="Chunk partition used to exercise the streaming pipeline",
    )

    fault_cmd = sub.add_parser(
        "fault-replay",
        help="Replay deterministic boundary/range/EOF concurrency adversarial scenarios",
    )
    fault_cmd.add_argument("--seed", type=int, default=2611, help="Deterministic seed")

    bench_cmd = sub.add_parser(
        "bench",
        help="Run streaming throughput, P95 latency, and tracemalloc memory benchmark",
    )
    bench_cmd.add_argument(
        "--chunks",
        type=int,
        default=1500,
        help="Number of streaming chunks to benchmark (default: 1500)",
    )
    bench_cmd.add_argument(
        "--items",
        type=int,
        default=None,
        help="Alias for --chunks",
    )

    fuzz_cmd = sub.add_parser(
        "fuzz",
        help="Run multilingual split-equivalence and malformed-stream fuzz suite",
    )
    fuzz_cmd.add_argument("--cases", type=int, default=36, help="Number of fuzz cases (default: 36)")
    fuzz_cmd.add_argument("--seed", type=int, default=42, help="Deterministic PRNG seed (default: 42)")

    serve_cmd = sub.add_parser("serve", help="Start the standard-library HTTP API server")
    serve_cmd.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    serve_cmd.add_argument("--port", type=int, default=8000, help="Listen port (default: 8000)")

    return parser


def _print_json(data: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "serve":
        serve_forever(host=args.host, port=args.port, data_dir=args.data_dir)
        return 0

    if args.data_dir is not None:
        runtime = PatentParserRuntime(data_dir=Path(args.data_dir))
        try:
            return _dispatch_command(args, runtime)
        finally:
            runtime.close()

    with tempfile.TemporaryDirectory(prefix="patent_claim_cli_") as tmp_dir:
        runtime = PatentParserRuntime(data_dir=tmp_dir)
        try:
            return _dispatch_command(args, runtime)
        finally:
            runtime.close()


def _dispatch_command(args: argparse.Namespace, runtime: PatentParserRuntime) -> int:
    if args.command == "demo":
        payload = runtime.run_demo()
        _print_json(payload)
        return 0

    if args.command == "run":
        if args.text is not None:
            text = args.text
        elif args.input is not None:
            text = Path(args.input).read_text(encoding="utf-8")
        else:
            text = sys.stdin.read()
        payload = runtime.parse_text(
            text,
            jurisdiction=args.jurisdiction,
            emit_policy=args.emit_policy,
            split=args.split,
        )
        _print_json(payload)
        return 0 if payload["offset_check"]["passed"] else 1

    if args.command == "fault-replay":
        payload = runtime.run_fault_replay(seed=args.seed)
        _print_json(payload)
        return 0 if payload["all_passed"] else 1

    if args.command == "bench":
        chunk_count = args.items if args.items is not None else args.chunks
        payload = runtime.run_bench(chunks=chunk_count)
        _print_json(payload)
        return 0

    if args.command == "fuzz":
        payload = runtime.run_fuzz(cases=args.cases, seed=args.seed)
        _print_json(payload)
        return 0 if payload["passed_cases"] == payload["total_cases"] else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
