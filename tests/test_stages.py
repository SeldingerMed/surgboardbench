import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from surgboardbench import stages

ROOT = Path(__file__).resolve().parents[1]


def marks(points):
    # The three criteria carry 2, 2 and 1 points respectively.
    return {f"K{case}.{stage}.{criterion}": met
            for case in range(16, 76)
            for stage, value in enumerate(points, 1)
            for criterion, met in enumerate((value >= 2, value >= 4, value % 2 == 1), 1)}


class TestStages(unittest.TestCase):
    def test_equal_overall_can_hide_one_weak_stage(self):
        flat = stages.profile(marks([4, 4, 4, 4]))
        uneven = stages.profile(marks([5, 5, 1, 5]))
        self.assertEqual(flat["overall"], 80)
        self.assertEqual(uneven["overall"], flat["overall"])
        self.assertEqual(flat["lowest_stages"], [1, 2, 3, 4])
        self.assertEqual(flat["overall_minus_lowest"], 0)
        self.assertEqual(uneven["lowest_stages"], [3])
        self.assertEqual(uneven["overall_minus_lowest"], 60)
        row = uneven["stages"][2]
        self.assertEqual(row["name"], "intraoperative recognition")
        self.assertEqual((row["points"], row["possible"], row["score"]), (60, 300, 20))
        self.assertEqual((row["cases"], row["criteria"]), (60, 180))

    def test_resample_whole_cases_and_pair_adjacent_stages(self):
        grades = marks([5, 5, 3, 3])
        for case in range(16, 46):
            for stage in (1, 2):
                grades[f"K{case}.{stage}.1"] = False
        rows = stages.profile(grades)["stages"]
        self.assertIsNone(rows[0]["vs_previous"])
        self.assertLess(rows[0]["ci95"][0], 80)
        self.assertGreater(rows[0]["ci95"][1], 80)
        self.assertEqual(rows[1]["vs_previous"]["ci95"], [0, 0])
        change = rows[2]["vs_previous"]
        self.assertEqual((change["lower"], change["equal"], change["higher"]), (30, 30, 0))
        self.assertEqual(change["difference"], -20)
        self.assertEqual(change["ci95"], [-24.67, -14.67])
        self.assertEqual(rows[2]["ci95"], [60, 60])
        self.assertEqual(rows, stages.profile(dict(reversed(list(grades.items()))))["stages"])

    def test_cli_matches_every_published_overall(self):
        result = subprocess.run([sys.executable, "-B", "-m", "surgboardbench.stages", "results/grades"],
                                cwd=ROOT, capture_output=True, text=True, check=True)
        report = json.loads(result.stdout)
        self.assertIn("exploratory", report["analysis"])
        runs = report["runs"]
        board = json.loads((ROOT / "results/leaderboard.json").read_text())["leaderboard"]
        self.assertEqual(list(runs), sorted(row["slug"] for row in board))
        for row in board:
            run = runs[row["slug"]]
            self.assertEqual(run["overall"], row["score"])
            total = sum(stage["points"] for stage in run["stages"])
            self.assertEqual(round(100 * total / 1200, 2), row["score"])

    def test_reject_bad_inputs_without_partial_output(self):
        grades = marks([4, 4, 4, 4])
        valid = {"schema": "surgboardbench-grades/1", "grader_version": "test60-grader/2",
                 "run": "control", "criteria": grades, "no_final_answer_turns": []}
        data = json.dumps(valid)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            with self.assertRaises(ValueError):
                stages.report(folder)
            first = folder / "control.json"
            first.write_text(data)
            self.assertEqual(stages.report(folder)["runs"]["control"]["overall"], 80)
            first.write_text(json.dumps(dict(valid, grader="synthetic grader")))
            self.assertEqual(stages.report(folder)["runs"]["control"]["overall"], 80)
            second = folder / "second.json"
            second.write_text(data)
            with self.assertRaisesRegex(ValueError, "duplicate run"):
                stages.report(folder)
            second.write_text('{"run":"other", "run":"second"}')
            result = subprocess.run([sys.executable, "-B", "-m", "surgboardbench.stages", tmp],
                                    cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn("duplicate", result.stderr)
            self.assertEqual(result.stdout, "")
            second.unlink()
            bad_inputs = (json.dumps(dict(valid, grader=None)), json.dumps(dict(valid, grader=" ")),
                          data.replace('"K16.1.1":', '"K16.1.1": false, "K16.1.1":'),
                        data.replace('"K16.1.1": true, ', ''), data.replace('K16.', 'K76.'),
                        data.replace('K16.1.1', 'invalid'), data.replace('true', '1'),
                        data.replace('[]', '["K16-1"]'), data.replace('[]', '[NaN]'),
                        data.replace('test60-grader/2', 'other'), data.replace('control', ' '),
                        json.dumps(dict(valid, unexpected=True)), json.dumps(dict(valid, criteria=[])), '[]', '{')
            for i, bad in enumerate(bad_inputs):
                with self.subTest(index=i):
                    first.write_text(bad)
                    with self.assertRaises(ValueError):
                        stages.report(folder)

    def test_missing_whole_case(self):
        grades = marks([4, 4, 4, 4])
        with self.assertRaisesRegex(ValueError, "Test60"):
            stages.profile({k: v for k, v in grades.items() if not k.startswith("K16.")})
