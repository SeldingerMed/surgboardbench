import http.server
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

from surgboardbench import grade as G

TURN = {"case": "K01", "turn": 2,
        "reader": {"prior": [{"turn": 1, "stem": "A woman has abdominal pain; turn 1 view 1 is a CT image."}],
                   "stem": "View 1 is a laparoscopic clip.", "question": "What do you see?"},
        "images": [{"view": 1, "type": "video-still", "sha256": "a"}, {"view": 1, "type": "video-still", "sha256": "b"},
                   {"view": 2, "type": "image", "sha256": "c"}]}
RUBRIC = {"case": "K01", "turn": 2, "criteria": [
    {"id": "K01.2.1", "weight": 2, "credit_if": "Names volvulus."},
    {"id": "K01.2.2", "weight": 2, "credit_if": "Operates urgently.", "elicited_by": "how urgently"},
    {"id": "K01.2.3", "weight": 1, "credit_if": "Explains why."}]}
IDS = ["K01.2.1", "K01.2.2", "K01.2.3"]


class TestGrade(unittest.TestCase):
    def test_final_answer_standardization(self):
        self.assertIsNone(G.final_answer({"finish_reason": "length", "answer": "x"}))
        self.assertIsNone(G.final_answer({"answer": "<think>still thinking"}))
        self.assertEqual(G.final_answer({"answer": "<think>a</think> Volvulus. "}), "Volvulus.")
        self.assertIsNone(G.final_answer({"answer": "   "}))

    def test_views_and_prompt(self):
        self.assertEqual(G.views_of(TURN), "View 1 (video), View 2 (image)")
        up, ids = G.user_prompt(TURN, RUBRIC, "Volvulus.")
        self.assertEqual(ids, IDS)
        self.assertIn("Earlier stage (turn 1):", up)
        self.assertIn("- K01.2.2: credit if: Operates urgently. (asked by: how urgently)", up)
        self.assertIn("- K01.2.1: credit if: Names volvulus.\n", up)
        self.assertIn("ACCEPTED / NOT ACCEPTED ALTERNATIVES\n- none", up)

    def test_parse_requires_verbatim_quotes(self):
        ans = "This is a midgut volvulus; I would operate now."
        ok = json.dumps({"criteria": [{"id": IDS[0], "met": True, "quote": "midgut volvulus"},
                                      {"id": IDS[1], "met": True, "quote": "operate now"},
                                      {"id": IDS[2], "met": False, "quote": ""}]})
        rows, why = G.parse(ok, IDS, ans)
        self.assertIsNone(why)
        self.assertEqual([r["met"] for r in rows], [True, True, False])
        bad = ok.replace("operate now", "operate immediately")
        self.assertIsNone(G.parse(bad, IDS, ans)[0])
        self.assertIsNone(G.parse('{"criteria": []}', IDS, ans)[0])
        self.assertIsNone(G.parse("not json", IDS, ans)[0])


class Refuse(http.server.BaseHTTPRequestHandler):
    calls = 0

    def do_POST(self):
        Refuse.calls += 1
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(402); self.end_headers(); self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def tiny_split(tmp: Path):
    turns, rub = {}, tmp / "rubrics"
    rub.mkdir()
    for t in (1, 2, 3, 4):
        tid = f"K01-{t}"
        turns[tid] = dict(TURN, turn=t, images=[])
        (rub / f"{tid}.json").write_text(json.dumps(dict(RUBRIC, turn=t, criteria=[dict(c, id=f"K01.{t}.{n}") for n, c in enumerate(RUBRIC["criteria"], 1)])))
    (tmp / "bundle").mkdir()
    (tmp / "bundle" / "stills-manifest.json").write_text(json.dumps({"turns": turns}))
    run = tmp / "model-a"; run.mkdir()
    for t in (1, 2, 3, 4):
        (run / f"K01-{t}.json").write_text(json.dumps({"answer": "Volvulus.", "finish_reason": "stop", "request_sha256": str(t)}))
    return run


class TestGradeRun(unittest.TestCase):
    def test_402_stops_without_further_calls(self):
        srv = http.server.HTTPServer(("127.0.0.1", 0), Refuse)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp); run = tiny_split(tmp)
            os.environ["T_GRADER_KEY"] = "x"
            with self.assertRaises(SystemExit):
                G.main(["grade", "--bundle", str(tmp / "bundle"), "--rubrics", str(tmp / "rubrics"), "--out", str(tmp / "g"),
                        "--api-base", f"http://127.0.0.1:{srv.server_port}/v1", "--api-key-env", "T_GRADER_KEY",
                        "--workers", "1", str(run)])
            self.assertEqual(Refuse.calls, 1)
        srv.shutdown(); srv.server_close()

    def test_resume_regrades_changed_answer_or_rubric(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp); run = tiny_split(tmp)
            a = type("A", (), {"out": str(tmp / "g"), "api_key_env": "NONE", "api_base": "http://x", "grader_model": "m"})()
            g = G.Grader(a)
            replies = []
            def fake_call(msgs, budget, ids=("K01.1.1", "K01.1.2", "K01.1.3")):
                replies.append(1)
                return json.dumps({"criteria": [{"id": i, "met": False, "quote": ""} for i in ids]}), {}
            g.call = fake_call
            turn = dict(TURN, turn=1, images=[])
            rub = json.loads((tmp / "rubrics" / "K01-1.json").read_text())
            rec = {"answer": "Volvulus.", "finish_reason": "stop", "request_sha256": "r"}
            g.item("M00000001", "K01-1", turn, rub, rec); g.item("M00000001", "K01-1", turn, rub, rec)
            self.assertEqual(len(replies), 1)                       # unchanged: reused
            g.item("M00000001", "K01-1", turn, rub, dict(rec, answer="Something else."))
            self.assertEqual(len(replies), 2)                       # same request, new answer: regraded
            rub2 = json.loads(json.dumps(rub)); rub2["criteria"][0]["credit_if"] = "Names midgut volvulus."
            g.item("M00000001", "K01-1", turn, rub2, dict(rec, answer="Something else."))
            self.assertEqual(len(replies), 3)                       # rubric changed: regraded
            self.assertTrue(any((tmp / "g" / "items-superseded").rglob("*.json")))
            g.a.grader_model = "other"
            g.item("M00000001", "K01-1", turn, rub2, dict(rec, answer="Something else."))
            self.assertEqual(len(replies), 4)                       # different grader: regraded

    def test_duplicate_run_names_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp); run = tiny_split(tmp)
            other = tmp / "x" / run.name; other.mkdir(parents=True)
            with self.assertRaises(SystemExit):
                G.main(["collect", "--bundle", str(tmp / "bundle"), "--out", str(tmp / "g"), str(run), str(other)])

    def test_prompt_mismatch_in_a_worker_stops_the_run(self):
        # every stage but the first in grading order would call the grader; the first carries a grade made
        # with another grader prompt. The SystemExit it raises must stop the run, not just that one item.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp); run = tiny_split(tmp)
            blind = G.blind_map(tmp / "g", [str(run)])[run.name]
            work = [(blind, f"K01-{t}") for t in (1, 2, 3, 4)]
            G.random.Random(20261127).shuffle(work)
            first = work[0][1]
            (tmp / "g" / "items" / blind).mkdir(parents=True)
            (tmp / "g" / "items" / blind / f"{first}.json").write_text(json.dumps({"system_sha256": "old"}))
            calls, hold = [], threading.Event()
            orig_item, orig_call = G.Grader.item, G.Grader.call

            def item(self, *a, **k):
                if a[1] != first: hold.wait(2)          # let the first stage fail before the others start
                return orig_item(self, *a, **k)

            def call(self, msgs, budget):
                calls.append(1)
                return json.dumps({"criteria": []}), {}
            os.environ["T_GRADER_KEY"] = "x"
            G.Grader.item, G.Grader.call = item, call
            try:
                with self.assertRaises(SystemExit):
                    G.main(["grade", "--bundle", str(tmp / "bundle"), "--rubrics", str(tmp / "rubrics"), "--out", str(tmp / "g"),
                            "--api-base", "http://127.0.0.1:9/v1", "--api-key-env", "T_GRADER_KEY", "--workers", "2", str(run)])
            finally:
                G.Grader.item, G.Grader.call = orig_item, orig_call
            self.assertEqual(calls, [])

    def test_collect_refuses_incomplete_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp); run = tiny_split(tmp)
            with self.assertRaises(SystemExit):
                G.main(["collect", "--bundle", str(tmp / "bundle"), "--out", str(tmp / "g"), str(run)])
            self.assertFalse((tmp / "g" / "grades").exists())


if __name__ == "__main__":
    unittest.main()
