"""Synthetic HTTP requests only. No keys, provider endpoints or benchmark inputs."""
import base64
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from surgboardbench import grade, run
from test_run import PNG, bundle
from test_grade import TURN, RUBRIC, IDS


URL = "https://example.invalid/v1/chat/completions"
MODELS = (("alpha", "a@1"), ("beta", "b@1"), ("gamma", "c@1"))


def quote(phase, identity, url, raw):
    return dict(input=1, images=2, output=3, reasoning=4, other=0)


class Stream(io.BytesIO):
    status = 200
    cutoff = False


def reply(text="ok", finish="stop"):
    stream = Stream(json.dumps({"choices": [{"message": {"content": text},
                                               "finish_reason": finish}]}).encode())
    stream.cutoff = finish == "length"
    return stream


class Dispatch(unittest.TestCase):
    def setUp(self):
        from surgboardbench import dispatch
        self.d = dispatch
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "ledger"
        clock = patch.object(dispatch, "time", return_value=101)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.window = dispatch.Window(start=100, stop=200, slots=2, budget=20, flight=20,
                                      models=MODELS, carry=(), exam_url=URL, grade_url=URL,
                                      grader="judge")

    def test_runner_bytes_and_precharge(self):
        ledger = self.d.create(self.path, self.window)
        pin = bundle(self.root)
        args = ["--bundle", str(self.root), "--pin", pin, "--model", "alpha",
                "--endpoint", URL.rsplit("/", 2)[0], "--turns", "K01-1", "--out"]
        with patch.object(urllib.request, "urlopen", return_value=reply()) as plain:
            self.assertEqual(run.main(args + [str(self.root / "plain")]), 0)
            expected = plain.call_args.args[0].data

        def observe(url, raw, headers, timeout, window, stopped):
            self.assertEqual(raw, expected)
            state = self.d.Ledger(self.path, self.window).snapshot()
            self.assertEqual(state["attempts"][0]["units"], 10)
            self.assertEqual(state["attempts"][0]["sha256"], hashlib.sha256(expected).hexdigest())
            self.assertTrue(state["attempts"][0]["pending"])
            return reply()

        self.addCleanup(setattr, run, "urllib", run.urllib)
        ledger.attach(run, "exam", "a@1", quote)
        with patch.object(self.d, "_post", side_effect=observe) as post:
            self.assertEqual(run.main(args + [str(self.root / "guarded")]), 0)
            post.assert_called_once()
        self.assertFalse(ledger.snapshot()["attempts"][0]["pending"])

    def transport(self, ledger, phase="exam", identity="a@1", pricing=quote):
        module = SimpleNamespace(urllib=urllib)
        ledger.attach(module, phase, identity, pricing)
        return module.urllib.request.urlopen

    def request(self, name="alpha", text="hello", url=URL, **extra):
        body = dict(model=name, messages=[dict(role="user", content=text)],
                    max_tokens=2, temperature=0)
        body.update(extra)
        return urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})

    def test_ambiguous_smoke_survives_restart_and_exhausts_slot(self):
        w = replace(self.window, slots=1)
        first = self.transport(self.d.create(self.path, w), "smoke")
        with patch.object(self.d, "_post", side_effect=TimeoutError) as post:
            with self.assertRaises(self.d.Refused):
                first(self.request(), timeout=1)
            post.assert_called_once()
        resumed = self.d.Ledger(self.path, w)
        with patch.object(self.d, "_post") as post:
            for phase, name, identity in [("smoke", "alpha", "a@1"), ("exam", "alpha", "a@1"),
                                          ("exam", "beta", "b@1")]:
                with self.assertRaises(self.d.Refused):
                    self.transport(resumed, phase, identity)(self.request(name), timeout=1)
            post.assert_not_called()
        self.assertTrue(resumed.snapshot()["attempts"][0]["pending"])

    def test_graded_retry_has_independent_ceiling_and_exact_bytes(self):
        ledger = self.d.create(self.path, self.window)
        grader = grade.Grader(SimpleNamespace(api_base=URL.rsplit("/", 2)[0], grader_model="judge",
                                              out=self.root, api_key_env="SYNTHETIC_UNUSED"))
        messages = [dict(role="user", content="x")]
        with patch.object(urllib.request, "urlopen", return_value=reply()) as plain:
            grader.call(messages, 16000)
            expected = plain.call_args.args[0].data
        self.addCleanup(setattr, grade, "urllib", grade.urllib)
        ledger.attach(grade, "grade", "a@1", quote)
        with patch.object(self.d, "_post", side_effect=[reply("", "length"), reply()]) as post:
            self.assertEqual(grader.call(messages, 16000)[0], "")
            self.assertEqual(post.call_args.args[1], expected)
            self.assertEqual(grader.call(messages, 32000)[0], "ok")
            with self.assertRaisesRegex(self.d.Refused, "budget"):
                grader.call([dict(role="user", content="another")], 16000)
            self.assertEqual(post.call_count, 2)
        self.assertEqual([r["units"] for r in ledger.snapshot()["attempts"]], [10, 10])

    def test_interrupted_grade_blocks_replay_even_with_changed_cap(self):
        ledger = self.d.create(self.path, self.window)
        send = self.transport(ledger, "grade")
        with patch.object(self.d, "_post", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                send(self.request("judge", response_format={"type": "json_object"}), timeout=1)
        with patch.object(self.d, "_post") as post:
            with self.assertRaisesRegex(self.d.Refused, "pending"):
                self.transport(self.d.Ledger(self.path, self.window), "grade")(
                    self.request("judge", max_tokens=4, response_format={"type": "json_object"}), timeout=1)
            post.assert_not_called()

    def test_racing_last_slot_or_last_units(self):
        for reason, limits in [("slot", dict(slots=2, carry=("c@1",))),
                               ("budget", dict(budget=10, flight=10))]:
            w = replace(self.window, **limits)
            ledger = self.d.create(self.root / reason, w)
            start = Barrier(2)

            def launch(pair):
                name, identity = pair
                send = self.transport(self.d.Ledger(ledger.path, w), identity=identity)
                start.wait(timeout=10)
                try:
                    send(self.request(name), timeout=1)
                    return "sent"
                except self.d.Refused as exc:
                    self.assertIn(reason, str(exc))
                    return "refused"

            with patch.object(self.d, "_post", return_value=reply()) as post, ThreadPoolExecutor(2) as pool:
                self.assertCountEqual(pool.map(launch, MODELS[:2]), ["sent", "refused"])
                post.assert_called_once()

    def test_inflight_then_spent_and_duplicate(self):
        w = replace(self.window, flight=10)
        ledger = self.d.create(self.path, w)
        send = self.transport(ledger)

        def nested(*args):
            with self.assertRaisesRegex(self.d.Refused, "in-flight"):
                send(self.request(text="second"), timeout=1)
            return reply()

        with patch.object(self.d, "_post", side_effect=nested) as post:
            send(self.request(), timeout=1)
            post.assert_called_once()
        with patch.object(self.d, "_post", return_value=reply()) as post:
            with self.assertRaisesRegex(self.d.Refused, "duplicate"):
                self.transport(ledger)(self.request(), timeout=1)
            send = self.transport(ledger)
            send(self.request(text="second"), timeout=1)
            with self.assertRaisesRegex(self.d.Refused, "budget"):
                send(self.request(text="third"), timeout=1)
            post.assert_called_once()

    def test_policy_is_closed(self):
        for changes in [dict(start=200), dict(stop=False), dict(slots=1.5), dict(budget=-1),
                        dict(flight=21), dict(models=MODELS + (("alias", "a@1"),)),
                        dict(models=(("alpha", "a@1"), ("ALPHA", "b@1"))),
                        dict(carry=("a@1", "a@1")), dict(carry=("a@1", "b@1", "c@1")),
                        dict(grader=""), dict(exam_url="http://example.invalid/chat/completions"),
                        dict(grade_url=URL + "?changed"), dict(models=list(MODELS))]:
            with self.subTest(changes=changes), self.assertRaises(self.d.Refused):
                replace(self.window, **changes)

    def test_bad_quotes_and_protocol_never_send(self):
        ledger = self.d.create(self.path, self.window)
        standard = quote(None, None, None, None)
        png = "data:image/png;base64," + base64.b64encode(PNG).decode()
        image = [dict(type="image_url", image_url=dict(url=png))]
        with patch.object(self.d, "_post") as post:
            for field in standard:
                for invalid in [-1, True, None, 0.1, "1"]:
                    def bad(*args):
                        return dict(standard, **{field: invalid})
                    with self.assertRaises(self.d.Refused):
                        self.transport(ledger, pricing=bad)(self.request(), timeout=1)
                with self.assertRaises(self.d.Refused):
                    self.transport(ledger, pricing=lambda *a: {k: v for k, v in standard.items() if k != field})(
                        self.request(), timeout=1)
            for costs, req in [(dict(standard, more=100), self.request()),
                               (dict(standard, images=0), self.request(text=image)),
                               (dict(standard, reasoning=0), self.request(reasoning={"enabled": True})),
                               (dict(standard, output=0), self.request()),
                               (dict(standard, input=0), self.request())]:
                with self.assertRaises(self.d.Refused):
                    self.transport(ledger, pricing=lambda *a: costs)(req, timeout=1)
            duplicate = self.request()
            duplicate.data = b'{"model":"beta",' + duplicate.data[1:]
            changed = self.request()
            changed.add_header("Host", "elsewhere.invalid")
            bad_method = self.request()
            bad_method.method = "GET"
            for req in [duplicate, changed, bad_method, self.request(url=URL + "/"),
                        self.request("beta"), self.request("alias"), self.request(n=2),
                        self.request(text=[]), self.request(max_tokens=True), self.request(max_tokens=0),
                        self.request(temperature=float("nan")), self.request(stream=True),
                        self.request(text=[dict(type="audio")]), self.request(messages=[])]:
                with self.assertRaises(self.d.Refused):
                    self.transport(ledger)(req, timeout=1)
            with self.assertRaises(self.d.Refused):
                self.transport(ledger, "grade")(self.request("alpha"), timeout=1)
            post.assert_not_called()
        self.assertEqual(ledger.snapshot()["attempts"], [])

    def test_rollover_or_changed_policy_cannot_reset(self):
        ledger = self.d.create(self.path, self.window)
        with self.assertRaises(FileExistsError):
            self.d.create(self.path, self.window)
        with patch.object(self.d, "_post") as post:
            self.clock.return_value = 200
            for window in [replace(self.window, start=200, stop=300), self.window]:
                with self.assertRaises(self.d.Refused):
                    self.transport(self.d.Ledger(self.path, window))(self.request(), timeout=1)
            self.clock.side_effect = [199, 200]
            with self.assertRaises(self.d.Refused):
                self.transport(ledger)(self.request(), timeout=1)
            post.assert_not_called()
        self.assertTrue(ledger.snapshot()["attempts"][0]["pending"])

    def test_storage_faults_never_dispatch(self):
        ledger = self.d.create(self.path, self.window)
        with patch.object(self.d, "_post") as post:
            for target, failure in [("fcntl.flock", OSError), ("fcntl.flock", None),
                                    ("os.replace", OSError), ("os.fsync", OSError)]:
                with patch(target, side_effect=failure), self.assertRaises(self.d.Refused):
                    self.transport(ledger)(self.request(), timeout=1)
            for raw in [b"{}", b"", b'["bad",{"attempts":[]}]']:
                (self.path / "state").write_bytes(raw)
                with self.assertRaises(self.d.Refused):
                    self.transport(ledger)(self.request(), timeout=1)
            (self.path / "state").unlink()
            with self.assertRaises(self.d.Refused):
                self.transport(ledger)(self.request(), timeout=1)
            post.assert_not_called()

    def test_grader_item_retry_on_wire_and_no_transport_replay(self):
        ledger = self.d.create(self.path, self.window)
        grader = grade.Grader(SimpleNamespace(api_base=URL.rsplit("/", 2)[0], grader_model="judge",
                                              out=self.root, api_key_env="SYNTHETIC_UNUSED"))
        verdict = json.dumps({"criteria": [dict(id=k, met=False, quote="", reason="no") for k in IDS]})
        self.addCleanup(setattr, grade, "urllib", grade.urllib)
        ledger.attach(grade, "grade", "a@1", quote)
        with patch("http.client.HTTPSConnection") as connect:
            http = connect.return_value
            http.getresponse.side_effect = [reply("", "length"), reply(verdict)]
            item = grader.item("synthetic", "turn", TURN, RUBRIC, {"answer": "test"})
            self.assertEqual(item["status"], "graded")
            requests = [call.args[2] for call in http.request.call_args_list]
            self.assertEqual([json.loads(raw)["max_tokens"] for raw in requests], [16000, 32000])
            self.assertEqual([r["sha256"] for r in ledger.snapshot()["attempts"]],
                             [hashlib.sha256(raw).hexdigest() for raw in requests])
            with self.assertRaises(self.d.Refused):
                grader.call([dict(role="user", content="outside budget")], 16000)
            self.assertEqual(http.request.call_count, 2)

    def test_ambiguous_reply_stops_before_retry_or_redirect(self):
        for code in (200, 307, 429, 502):
            ledger = self.d.create(self.root / str(code), self.window)
            send = self.transport(ledger)
            with patch("http.client.HTTPSConnection") as connect:
                response = Stream(b"{}")
                response.status = code
                connect.return_value.getresponse.return_value = response
                with self.assertRaises(self.d.Refused):
                    send(self.request(), timeout=1)
                with self.assertRaises(self.d.Refused):
                    send(self.request(), timeout=1)
                connect.return_value.request.assert_called_once()
            self.assertTrue(ledger.snapshot()["attempts"][0]["pending"])

    def test_definitive_refusal_is_not_resampled(self):
        ledger = self.d.create(self.path, self.window)
        send = self.transport(ledger)
        with patch("http.client.HTTPSConnection") as connect:
            response = Stream(b"denied")
            response.status = 403
            connect.return_value.getresponse.return_value = response
            with self.assertRaises(urllib.error.HTTPError) as refusal:
                send(self.request(), timeout=1)
            self.assertEqual(refusal.exception.code, 403)
            with self.assertRaises(self.d.Refused):
                send(self.request(), timeout=1)
            connect.return_value.request.assert_called_once()
        self.assertEqual(ledger.snapshot()["attempts"][0]["units"], 10)

    def test_window_closes_during_connect(self):
        ledger = self.d.create(self.path, self.window)
        send = self.transport(ledger)
        with patch("http.client.HTTPSConnection") as connect:
            connect.return_value.connect.side_effect = lambda: setattr(self.clock, "return_value", 201)
            with self.assertRaisesRegex(self.d.Refused, "window"):
                send(self.request(), timeout=1)
            connect.return_value.request.assert_not_called()
        self.assertTrue(ledger.snapshot()["attempts"][0]["pending"])

    def test_process_exit_at_transport_leaves_a_durable_claim(self):
        ledger = self.d.create(self.path, self.window)
        script = """
import os, sys
from pathlib import Path
from test_dispatch import Dispatch, MODELS
from surgboardbench import dispatch
case = Dispatch()
case.d = dispatch
dispatch.time = lambda: 101
from test_dispatch import URL
window = dispatch.Window(100, 200, 2, 20, 20, MODELS, (), URL, URL, "judge")
ledger = dispatch.Ledger(Path(sys.argv[1]), window)
def interrupt(*args):
    os._exit(23)
dispatch._post = interrupt
case.transport(ledger)(case.request(), timeout=1)
"""
        parent = Path(__file__).resolve().parents[1]
        result = subprocess.run([sys.executable, "-B", "-c",
                                 "import sys; sys.path.insert(0, 'tests')\n" + script, str(self.path)],
                                cwd=parent, timeout=20)
        self.assertEqual(result.returncode, 23)
        self.assertTrue(ledger.snapshot()["attempts"][0]["pending"])
        with patch.object(self.d, "_post") as post:
            with self.assertRaisesRegex(self.d.Refused, "pending"):
                self.transport(ledger)(self.request(), timeout=1)
            post.assert_not_called()

    def test_timeout_stops_queued_turns(self):
        ledger = self.d.create(self.path, self.window)
        self.addCleanup(setattr, run, "urllib", run.urllib)
        ledger.attach(run, "exam", "a@1", quote)
        args = ["--bundle", str(self.root), "--pin", bundle(self.root), "--model", "alpha",
                "--endpoint", URL.rsplit("/", 2)[0], "--out", str(self.root / "output")]
        with patch.object(self.d, "_post", side_effect=TimeoutError) as post:
            with self.assertRaises(self.d.Refused):
                run.main(args)
            post.assert_called_once()
        self.assertEqual(len(ledger.snapshot()["attempts"]), 1)

    def test_third_grader_attempt_only_after_confirmed_cutoffs(self):
        w = replace(self.window, budget=40)
        ledger = self.d.create(self.path, w)
        grader = grade.Grader(SimpleNamespace(api_base=URL.rsplit("/", 2)[0], grader_model="judge",
                                              out=self.root, api_key_env="SYNTHETIC_UNUSED"))
        self.addCleanup(setattr, grade, "urllib", grade.urllib)
        ledger.attach(grade, "grade", "a@1", quote)
        with patch("http.client.HTTPSConnection") as connect:
            http = connect.return_value
            http.getresponse.side_effect = [reply("", "length") for _ in range(3)]
            item = grader.item("synthetic", "turn", TURN, RUBRIC, {"answer": "test"})
            self.assertEqual(item["status"], "needs_audit")
            bodies = [call.args[2] for call in http.request.call_args_list]
            self.assertEqual([json.loads(raw)["max_tokens"] for raw in bodies], [16000, 32000, 32000])
            with self.assertRaises(self.d.Refused):
                grader.call(json.loads(bodies[-1])["messages"], 32000)
            self.assertEqual(http.request.call_count, 3)
        self.assertEqual(sum(row["units"] for row in ledger.snapshot()["attempts"]), 30)

    def test_credit_stop_retains_claim_and_disables_queued_grade(self):
        ledger = self.d.create(self.path, self.window)
        send = self.transport(ledger, "grade")
        req = self.request("judge", response_format={"type": "json_object"})
        with patch("http.client.HTTPSConnection") as connect:
            denied = Stream(b"no credit")
            denied.status = 402
            connect.return_value.getresponse.return_value = denied
            with self.assertRaises(urllib.error.HTTPError) as refusal:
                send(req, timeout=1)
            self.assertEqual(refusal.exception.code, 402)
            with self.assertRaisesRegex(self.d.Refused, "stopped"):
                send(self.request("judge", "another", response_format={"type": "json_object"}), timeout=1)
            with self.assertRaisesRegex(self.d.Refused, "duplicate"):
                self.transport(ledger, "grade")(req, timeout=1)
            connect.return_value.request.assert_called_once()

    def test_explicit_malformed_part_and_png_rejections(self):
        ledger = self.d.create(self.path, self.window)
        with patch.object(self.d, "_post") as post:
            for part in [None, {}, [], {"type": "text"}, {"type": "image_url", "image_url": None}]:
                with self.subTest(part=part), self.assertRaisesRegex(self.d.Refused, "invalid message"):
                    self.transport(ledger)(self.request(text=[part]), timeout=1)
            for payload in ["YQ==", "", "iVBORw0KGgo= "]:
                part = dict(type="image_url", image_url=dict(url="data:image/png;base64," + payload))
                with self.subTest(payload=payload), self.assertRaisesRegex(self.d.Refused, "invalid image"):
                    self.transport(ledger)(self.request(text=[part]), timeout=1)
            post.assert_not_called()
        self.assertEqual(ledger.snapshot()["attempts"], [])

    def test_high_cap_first_grade_is_not_a_retry_chain(self):
        ledger = self.d.create(self.path, self.window)
        req = self.request("judge", max_tokens=32000, response_format={"type": "json_object"})
        with patch("http.client.HTTPSConnection") as connect:
            http = connect.return_value
            http.getresponse.side_effect = [reply("", "length"), reply()]
            self.transport(ledger, "grade")(req, timeout=1)
            with self.assertRaisesRegex(self.d.Refused, "duplicate"):
                self.transport(ledger, "grade")(req, timeout=1)
            http.request.assert_called_once()

    def test_incomplete_stop_remains_pending(self):
        for i, message in enumerate([{}, {"content": None}, {"content": "  "}, {"content": []}]):
            ledger = self.d.create(self.root / str(i), self.window)
            choice = dict(finish_reason="stop", message=message)
            with patch("http.client.HTTPSConnection") as connect:
                http = connect.return_value
                http.getresponse.return_value = Stream(json.dumps(dict(choices=[choice])).encode())
                with self.assertRaises(self.d.Refused):
                    self.transport(ledger)(self.request(), timeout=1)
                http.request.assert_called_once()
            self.assertTrue(ledger.snapshot()["attempts"][0]["pending"])
