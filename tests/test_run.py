"""End-to-end runner test against a local mock OpenAI-compatible server and a synthetic two-case bundle."""
import base64
import hashlib
import http.server
import json
import tempfile
import threading
import unittest
from pathlib import Path

from surgboardbench import run as R

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5+hHgAHggJ/PchI7wAAAABJRU5ErkJggg==")


class Mock(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Mock.seen.append(body)
        out = json.dumps({"id": "x", "model": body["model"], "choices": [{"message": {"content": "Answer."}, "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": 10, "completion_tokens": 2}}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(out)

    def log_message(self, *a):
        pass


def bundle(d: Path) -> str:
    sha = hashlib.sha256(PNG).hexdigest()
    (d / "blobs").mkdir()
    (d / "blobs" / f"{sha}.png").write_bytes(PNG)
    turns = {}
    for c in ("K01", "K02"):
        for t in (1, 2, 3, 4):
            prior = [{"turn": p, "stem": f"stage {p}"} for p in range(1, t)]
            turns[f"{c}-{t}"] = {"case": c, "turn": t, "reader": {"prior": prior, "stem": f"stage {t}", "question": "What next?"},
                                 "images": [{"view": 1, "type": "image", "sha256": sha, "caption": "View 1"}] if t == 1 else []}
    raw = json.dumps({"schema": "surgboardbench-stills/1", "edition_sha256": "0" * 64, "turns": turns}).encode()
    (d / "stills-manifest.json").write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


class TestRun(unittest.TestCase):
    def test_run_and_resume(self):
        srv = http.server.HTTPServer(("127.0.0.1", 0), Mock)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp); b = tmp / "bundle"; b.mkdir()
            pin = bundle(b)
            args = ["--bundle", str(b), "--pin", pin, "--endpoint", f"http://127.0.0.1:{srv.server_port}/v1",
                    "--model", "mock", "--out", str(tmp / "out"), "--endpoint-kind", "mock"]
            self.assertEqual(R.main(args), 0)
            recs = sorted((tmp / "out").glob("K*.json"))
            self.assertEqual(len(recs), 8)
            r = json.loads((tmp / "out" / "K01-1.json").read_text())
            self.assertEqual((r["outcome"], r["answer"], r["n_images"]), ("answer", "Answer.", 1))
            first = Mock.seen[0]["messages"]
            self.assertEqual(first[0]["content"], R.SYSTEM_PROMPT)
            self.assertTrue(first[1]["content"][2]["image_url"]["url"].startswith("data:image/png;base64,"))
            n = len(Mock.seen)
            self.assertEqual(R.main(args), 0)          # resume: nothing is resent
            self.assertEqual(len(Mock.seen), n)
            man = json.loads((tmp / "out" / "run-manifest.json").read_text())
            self.assertEqual(man["records"], 8)
            (tmp / "out" / "K02-4.json").write_text("{trunc")   # malformed record: clear refusal, not a KeyError
            with self.assertRaises(SystemExit):
                R.main(args)
            with self.assertRaises(SystemExit):        # wrong pin refused
                R.main(args[:3] + ["0" * 64] + args[4:])
        srv.shutdown(); srv.server_close()


if __name__ == "__main__":
    unittest.main()
