"""Exercise the offline handoff against released marks and fabricated additions."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from surgboardbench import score

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results"
GITHUB, HF = "1" * 40, "2" * 40


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.results = self.root / "base"
        shutil.copytree(RESULTS, self.results)
        self.new = self.root / "new"
        self.new.mkdir()
        self.batch = self.root / "batch.json"
        self.out = self.root / "stage"
        self.board = self.results / "leaderboard.json"
        self.base = json.loads(self.board.read_bytes())
        self.plan = {
            "github": GITHUB, "hf": HF, "leaderboard": digest(self.board),
            "grades": {p.stem: digest(p) for p in (self.results / "grades").glob("*.json")},
            "additions": [],
        }

    def invoke(self, *, pin=None, github=GITHUB):
        self.batch.write_text(json.dumps(self.plan))
        return subprocess.run([
            sys.executable, "-B", "-m", "surgboardbench.release", str(self.results),
            str(self.new), str(self.batch), "--sha256", pin or digest(self.batch),
            "--github", github, "--hf", HF, "--out", str(self.out),
        ], cwd=ROOT, capture_output=True, text=True, timeout=60)

    def test_rebuild_matches_both_destinations_byte_for_byte(self):
        proc = self.invoke()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for name in ("github/results/leaderboard.json", "hf/leaderboard.json"):
            self.assertEqual((self.out / name).read_bytes(), self.board.read_bytes())

    def entrant(self, name="fiction-1", met=True):
        marks = {f"K{c}.{s}.{n}": met for c in range(16, 76)
                 for s in range(1, 5) for n in range(1, 4)}
        obj = {"schema": "surgboardbench-grades/1", "run": name,
               "grader_version": "test60-grader/2", "grader": "deepseek/deepseek-v4-pro, temperature 0",
               "no_final_answer_turns": [] if met else ["K16-1"], "criteria": marks}
        path = self.new / (name + ".json")
        path.write_text(json.dumps(obj, indent=1) + "\n")
        self.plan["additions"].append({"model": name.title(), "slug": name, "developer": "Example",
                                       "type": "General", "sha256": digest(path)})
        return path

    def test_additive_batches(self):
        old = set(self.plan["grades"])
        for count, name in enumerate(("fiction-1", "fiction-2", "fiction-1-a"), 1):
            self.entrant(name, count != 2)
            self.out = self.root / str(count)
            proc = self.invoke()
            self.assertEqual(proc.returncode, 0, proc.stderr)
            merged = self.out / "github/results"
            board = json.loads((merged / "leaderboard.json").read_bytes())
            runs = score.load_grades(self.results / "grades")
            runs.update(score.load_grades(merged / "grades"))
            expected = score.score(dict(sorted(runs.items(), key=lambda p: p[0] + ".json")))
            self.assertEqual(len(runs), len(old) + count)
            self.assertEqual(len(board["pairs"]), len(runs) * (len(runs) - 1) // 2)
            self.assertEqual(board["pairs"], expected["pairs"])
            self.assertEqual([r for r in board["pairs"] if r["a"] in old and r["b"] in old],
                             self.base["pairs"])
            rows = board["leaderboard"]
            self.assertEqual(len(rows), len(runs))
            self.assertEqual(rows[0]["score"], 100)
            if count >= 2:
                self.assertEqual(rows[-1]["turns_without_final_answer"], 1)
            for i, (row, run) in enumerate(zip(rows, expected["runs"]), 1):
                self.assertEqual(row["position"], i)
                self.assertEqual(row["slug"], run["model"])
                for key in ("score", "ci95", "significantly_above"):
                    self.assertEqual(row[key], run[key])
            self.assertEqual(digest(self.board), self.plan["leaderboard"])
            for s in old:
                self.assertEqual(digest(self.results / "grades" / (s + ".json")), self.plan["grades"][s])

    def test_review_inventory_and_repeatability(self):
        path = self.entrant()
        outputs = []
        for run in ("first", "second"):
            self.out = self.root / run
            proc = self.invoke()
            self.assertEqual(proc.returncode, 0, proc.stderr)
            outputs.append({p.relative_to(self.out).as_posix(): digest(p)
                            for p in self.out.rglob("*") if p.is_file()})
            self.assertIn("manifest.json", outputs[-1])
            self.assertEqual(proc.stdout.strip(), outputs[-1]["manifest.json"])
            manifest = json.loads((self.out / "manifest.json").read_bytes())
            self.assertEqual(manifest["batch_sha256"], digest(self.batch))
            self.assertEqual(manifest["github"], GITHUB)
            self.assertEqual(manifest["hf"], HF)
            expected = {f"{dest}/{suffix}" for dest in ("github/results", "hf")
                        for suffix in ("leaderboard.json", "grades/fiction-1.json")}
            self.assertEqual(set(outputs[-1]), expected | {"manifest.json"})
            self.assertEqual(manifest["files"], {k: outputs[-1][k] for k in expected})
            self.assertEqual(outputs[-1]["hf/grades/fiction-1.json"], digest(path))
            for k in ("leaderboard.json", "grades/fiction-1.json"):
                self.assertEqual(outputs[-1]["hf/" + k], outputs[-1]["github/results/" + k])
        self.assertEqual(*outputs)
        self.refused(fresh=False)
        self.assertEqual(digest(self.out / "manifest.json"), outputs[-1]["manifest.json"])

    def refused(self, *, fresh=True, **kwargs):
        proc = self.invoke(**kwargs)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("staging refused", proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertNotIn("withheld", proc.stderr)
        if fresh:
            self.assertFalse(self.out.exists())

    def test_refuse_nested_or_linked_staging(self):
        for parent in (self.results, self.results / "grades", self.new):
            self.out = parent / "output"
            self.refused()
        link = self.root / "link"
        link.symlink_to(self.root, target_is_directory=True)
        self.out = link / "output"
        self.refused()

    def test_grade_rejections_even_when_rehashed(self):
        path = self.entrant()
        raw = path.read_text()
        for before, after in [
                ('"run":', '"thoughts": "withheld", "run":'),
                ('"criteria":', '"raw": {}, "criteria":'),
                ('"criteria":', '"criteria": {}, "criteria":'),
                ('"K16.1.1": true,', ''), ('"K16.1.1"', '"K01.1.1"'),
                ('"K16.1.1"', '"K16.1.2"'), ('"K16.1.1"', '"K16.1.1\\n"'),
                ('true', '1'), ('true', 'NaN'), ('true', '1e999'), ('true', 'null'),
                ('true', '{"reason": "withheld"}'), ('[]', '["K16-1"]'),
                ('[]', '["K16-1", "K16-1"]'), ('[]', '["K01-1"]'),
                ('fiction-1', 'other'), ('test60-grader/2', 'test60-grader/1'),
                ('temperature 0', 'temperature 1'), ('grades/1', 'grades/2')]:
            with self.subTest(change=after):
                self.assertIn(before, raw)
                path.write_text(raw.replace(before, after, 1))
                self.plan["additions"][0]["sha256"] = digest(path)
                self.refused()

    def test_stale_and_unlisted_inputs(self):
        path = self.entrant()
        self.refused(pin="0" * 64)
        self.refused(github="a" * 40)
        original = path.read_bytes()
        path.write_bytes(original.replace(b"true", b"false", 1))
        self.refused()
        path.unlink()
        self.refused()
        other = self.root / "copy.json"
        other.write_bytes(original)
        path.symlink_to(other)
        self.refused()
        path.unlink()
        path.write_bytes(original)
        (self.new / ".withheld").touch()
        self.refused()

    def test_reject_batch_fields_and_collisions(self):
        self.entrant()
        item, = self.plan["additions"]
        for changes in ({"model": self.base["leaderboard"][0]["model"].lower()},
                        {"developer": "../withheld"}, {"slug": "../withheld"}, {"type": "other"},
                        {"score": 99}, {"reason": "withheld"}, {"model": "x\ny"}):
            self.plan["additions"] = [dict(item, **changes)]
            self.refused()
        self.plan["additions"] = [item, item]
        self.refused()
        self.plan["additions"] = [item]
        for i in range(2, 5):
            self.entrant(f"fiction-{i}")
        self.refused()

    def test_old_bytes_and_derived_fields(self):
        old = next((self.results / "grades").glob("*.json"))
        data = old.read_bytes()
        old.write_bytes(data + b" ")
        self.refused()
        old.write_bytes(data)
        for row, field, wrong in [("leaderboard", "score", -1), ("pairs", "verdict", "stale"),
                                  ("leaderboard", "position", True), ("pairs", "ci95", [0, 0]),
                                  ("leaderboard", "quotes", "withheld")]:
            obj = json.loads((RESULTS / "leaderboard.json").read_bytes())
            obj[row][0][field] = wrong
            self.board.write_text(json.dumps(obj, indent=1) + "\n")
            self.plan["leaderboard"] = digest(self.board)
            self.refused()
    def test_no_stale_results_or_unknown_batch_fields(self):
        self.plan["result"] = {"score": 0}
        self.refused()
        del self.plan["result"]
        (self.results / "result.json").write_text("{}")
        self.refused()

    def test_unchanged_old_pair_and_estimate_guards(self):
        from surgboardbench.release import verify_old
        for group, field in (("pairs", "difference"), ("leaderboard", "score")):
            changed = json.loads(self.board.read_bytes())
            changed[group][0][field] = -999
            with self.assertRaises(ValueError):
                verify_old(self.base, changed, self.plan["grades"])

    def test_cannot_replace_a_prior_run(self):
        self.entrant(next(iter(self.plan["grades"])))
        self.refused()

    def test_old_nonanswer_edit_cannot_hide_behind_same_score(self):
        row = next(r for r in self.base["leaderboard"] if r["turns_without_final_answer"] > 0)
        path = self.results / "grades" / (row["slug"] + ".json")
        grade = json.loads(path.read_bytes())
        grade["no_final_answer_turns"].pop()
        path.write_text(json.dumps(grade, indent=1) + "\n")
        self.refused()
        self.plan["grades"][row["slug"]] = digest(path)
        self.refused()
    def test_parser_rejects_overflow_before_projection(self):
        from surgboardbench.projections import document
        for value in (b"1e999", b"-1e999", b"NaN", b"Infinity"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "JSON number"):
                document(b'{"nested": [' + value + b'] }')

    def test_batch_rejects_bad_digest_before_reading_results(self):
        from argparse import Namespace
        from surgboardbench.projections import batch
        self.entrant()
        for obj, key in [(self.plan, "leaderboard"), (self.plan["grades"], next(iter(self.plan["grades"]))),
                         (self.plan["additions"][0], "sha256")]:
            original = obj[key]
            for invalid in (None, "A" * 64, "0" * 63, "0" * 64 + "\n"):
                obj[key] = invalid
                self.batch.write_text(json.dumps(self.plan))
                with self.subTest(key=key, invalid=invalid), self.assertRaisesRegex(ValueError, "SHA-256"):
                    batch(Namespace(batch=self.batch, sha256=digest(self.batch), github=GITHUB, hf=HF))
            obj[key] = original

    def test_malformed_roster_is_an_input_error(self):
        for bad in ({}, {"scoring": None}, dict(self.base, leaderboard=[{}])):
            self.board.write_text(json.dumps(bad))
            self.plan["leaderboard"] = digest(self.board)
            self.refused()
