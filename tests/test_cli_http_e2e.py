"""End-to-end tests covering PatentParserRuntime, CLI subcommands, and HTTP API server."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from patent_claim_parser.cli import main as cli_main
from patent_claim_parser.dossier_intake import IntakeError, IntakeErrorCode
from patent_claim_parser.patent_repo import JurisdictionRuleUpdate
from patent_claim_parser.runtime import PatentParserRuntime
from patent_claim_parser.server import create_http_server


def _http_json(
    url: str,
    method: str = "GET",
    body: dict | None = None,
) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestCliHttpE2E(unittest.TestCase):
    def test_cli_demo_bench_and_fuzz_return_valid_json(self) -> None:
        for argv, required_key in [
            (["demo"], "dossiers"),
            (["bench", "--chunks", "120"], "peak_memory_bytes"),
            (["fuzz", "--cases", "12", "--seed", "11"], "passed_cases"),
        ]:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(argv)
            self.assertEqual(rc, 0, msg=f"CLI {argv} failed")
            parsed = json.loads(buf.getvalue())
            self.assertIn(required_key, parsed)

    def test_runtime_rule_propagation_invalidates_stale_session_and_quarantines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = PatentParserRuntime(data_dir=tmp)
            try:
                rt.create_dossier("CN-PROP", jurisdiction="CNIPA")
                rt.ingest_chunk("CN-PROP", "1. 一种装置，包括外壳。".encode("utf-8"), seq=0, is_eof=False)

                rule_v1 = rt.repository.get_jurisdiction_rule("CNIPA")
                res = rt.update_jurisdiction_rule(
                    JurisdictionRuleUpdate(
                        jurisdiction="CNIPA",
                        expected_revision=rule_v1.revision,
                        allow_multi_dep_on_multi_dep=True,
                        max_nesting_depth=8,
                    )
                )
                self.assertEqual(res["rule"]["version"], 2)
                self.assertEqual(res["invalidated_dossiers"], ["CN-PROP"])

                with self.assertRaises(IntakeError) as ctx:
                    rt.ingest_chunk("CN-PROP", "\n".encode("utf-8"), seq=1, is_eof=True)
                self.assertEqual(ctx.exception.code, IntakeErrorCode.DOSSIER_INVALIDATED)

                view = rt.get_dossier_claims("CN-PROP")
                self.assertTrue(view["invalidated"])
                self.assertEqual(view["quarantine"]["counts_by_code"]["STALE_RULE_VERSION"], 1)
            finally:
                rt.close()

    def test_http_healthz_routes_and_streaming_dossier_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = PatentParserRuntime(data_dir=tmp)
            server = create_http_server("127.0.0.1", 0, rt)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                st, health = _http_json(f"{base}/healthz")
                self.assertEqual(st, 200)
                self.assertEqual(health["status"], "ok")
                self.assertEqual(health["journal_mode"], "wal")

                st, routes = _http_json(f"{base}/routes")
                self.assertEqual(st, 200)
                self.assertGreaterEqual(len(routes["routes"]), 6)

                st, created = _http_json(
                    f"{base}/api/v1/dossiers",
                    method="POST",
                    body={"dossier_id": "HTTP-ZH-1", "jurisdiction": "CNIPA"},
                )
                self.assertEqual(st, 201)
                self.assertEqual(created["rule"]["version"], 1)

                full_raw = b"\xef\xbb\xbf" + (
                    "1. 一种固态电池装置，包括：(a) 壳体和(i) 导热板。\n"
                    "2. 如权利要求1所述的固态电池装置，所述导热板连接所述壳体。\n"
                ).encode("utf-8")
                # Split directly inside multi-byte UTF-8 sequence and BOM.
                cuts = [full_raw[:2], full_raw[2:19], full_raw[19:]]
                for idx, piece in enumerate(cuts):
                    st, ack = _http_json(
                        f"{base}/api/v1/dossiers/HTTP-ZH-1/chunks",
                        method="POST",
                        body={
                            "chunk_b64": base64.b64encode(piece).decode("ascii"),
                            "seq": idx,
                            "is_eof": (idx == len(cuts) - 1),
                        },
                    )
                    self.assertEqual(st, 200)
                    self.assertEqual(ack["seq"], idx)

                st, claims_resp = _http_json(f"{base}/api/v1/dossiers/HTTP-ZH-1/claims")
                self.assertEqual(st, 200)
                self.assertTrue(claims_resp["bom_detected"])
                self.assertTrue(claims_resp["validation"]["is_valid"])
                self.assertEqual(len(claims_resp["tree"]["claims"]), 2)
                c1_span = claims_resp["tree"]["claims"][0]["span"]
                self.assertEqual(c1_span["byte_start"], 3)
                self.assertEqual(c1_span["char_start"], 0)
            finally:
                server.shutdown()
                server.server_close()
                rt.close()

    def test_http_jurisdiction_optimistic_lock_and_stale_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = PatentParserRuntime(data_dir=tmp)
            server = create_http_server("127.0.0.1", 0, rt)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                _http_json(
                    f"{base}/api/v1/dossiers",
                    method="POST",
                    body={"dossier_id": "HTTP-STALE", "jurisdiction": "USPTO"},
                )
                _http_json(
                    f"{base}/api/v1/dossiers/HTTP-STALE/chunks",
                    method="POST",
                    body={"text": "1. A base module comprising a clock.", "seq": 0, "is_eof": False},
                )

                st, updated = _http_json(
                    f"{base}/api/v1/jurisdictions",
                    method="POST",
                    body={
                        "jurisdiction": "USPTO",
                        "expected_revision": 1,
                        "allow_multi_dep_on_multi_dep": True,
                        "max_nesting_depth": 7,
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(updated["rule"]["revision"], 2)
                self.assertEqual(updated["invalidated_dossiers"], ["HTTP-STALE"])

                # Reusing stale revision 1 triggers 409 Conflict.
                st_conflict, err = _http_json(
                    f"{base}/api/v1/jurisdictions",
                    method="POST",
                    body={
                        "jurisdiction": "USPTO",
                        "expected_revision": 1,
                        "allow_multi_dep_on_multi_dep": False,
                    },
                )
                self.assertEqual(st_conflict, 409)
                self.assertEqual(err["error"], "optimistic_lock_conflict")

                # Subsequent chunk to invalidated dossier returns 409 Conflict.
                st_stale, err_stale = _http_json(
                    f"{base}/api/v1/dossiers/HTTP-STALE/chunks",
                    method="POST",
                    body={"text": "\n", "seq": 1, "is_eof": True},
                )
                self.assertEqual(st_stale, 409)
                self.assertEqual(err_stale["error"], "DOSSIER_INVALIDATED")
            finally:
                server.shutdown()
                server.server_close()
                rt.close()

    def test_http_not_found_and_bad_request_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = PatentParserRuntime(data_dir=tmp)
            server = create_http_server("127.0.0.1", 0, rt)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                st, _ = _http_json(f"{base}/api/v1/dossiers/MISSING/claims")
                self.assertEqual(st, 404)

                st, _ = _http_json(f"{base}/unknown/path")
                self.assertEqual(st, 404)

                st, _ = _http_json(f"{base}/api/v1/dossiers", method="POST", body={"dossier_id": ""})
                self.assertEqual(st, 400)
            finally:
                server.shutdown()
                server.server_close()
                rt.close()

    def test_runtime_idempotent_chunk_replay_after_eof(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = PatentParserRuntime(data_dir=tmp)
            try:
                rt.create_dossier("IDEM-1", jurisdiction="EPO")
                payload = "Anspruch 1. Eine Pumpe mit Ventil.\n".encode("utf-8")
                first = rt.ingest_chunk("IDEM-1", payload, seq=0, is_eof=True, idempotency_key="commit-idem-1")
                self.assertFalse(first["deduplicated"])
                self.assertFalse(first["commit"]["replayed"])

                replay = rt.ingest_chunk("IDEM-1", payload, seq=0, is_eof=True, idempotency_key="commit-idem-1")
                self.assertTrue(replay["deduplicated"])
                self.assertTrue(replay["commit"]["replayed"])
            finally:
                rt.close()


if __name__ == "__main__":
    unittest.main()
