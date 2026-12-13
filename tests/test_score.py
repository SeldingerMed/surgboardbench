from pathlib import Path
import json
import unittest

from surgboardbench import score as S

ROOT = Path(__file__).resolve().parent.parent


class TestScore(unittest.TestCase):
    def test_turn_and_case_scores(self):
        crit = {}
        for t in (1, 2, 3, 4):
            for n, met in zip((1, 2, 3), (True, False, True)):
                crit[f"K16.{t}.{n}"] = met
        self.assertEqual(S.case_scores(crit), {"K16": 60.0})

    def test_missing_grade_rejected(self):
        crit = {f"K16.{t}.{n}": True for t in (1, 2, 3, 4) for n in (1, 2, 3)}
        del crit["K16.4.3"]
        with self.assertRaises(ValueError):
            S.case_scores(crit)

    def test_no_runs_is_a_clear_error(self):
        with self.assertRaises(ValueError):
            S.score({})

    def test_malformed_id_rejected(self):
        with self.assertRaises(ValueError):
            S.case_scores({"bogus": True})

    def test_readme_leaderboard(self):
        from decimal import Decimal, ROUND_HALF_UP

        def display(value):
            return str(Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))

        rows = json.loads((ROOT / "results/leaderboard.json").read_text())["leaderboard"]
        expected = []
        for i, row in enumerate(rows):
            first = 1 + sum(row["slug"] in other["significantly_above"] for other in rows)
            last = len(rows) - len(row["significantly_above"])
            rank = str(first) if first == last else f"{first}–{last}"
            score = display(row["score"])
            interval = "–".join(map(display, row["ci95"]))
            if i == 0:
                score = f"**{score}**"
            expected.append(f"| {rank} | {row['model']} | {row['type']} | {score} | {interval} |")
        section = (ROOT / "README.md").read_text().split("## Leaderboard\n", 1)[1].split("\n## ", 1)[0]
        self.assertEqual([line for line in section.splitlines() if line.startswith("|")][2:], expected)

    def test_leaderboard_reproduces_from_published_grades(self):
        res = S.score(S.load_grades(ROOT / "results" / "grades"))
        lb = json.loads((ROOT / "results" / "leaderboard.json").read_text())
        got = [(r["model"], r["score"], r["ci95"], r["significantly_above"]) for r in res["runs"]]
        want = [(r["slug"], r["score"], r["ci95"], r["significantly_above"]) for r in lb["leaderboard"]]
        self.assertEqual(got, want)
        self.assertEqual(res["pairs"], lb["pairs"])


if __name__ == "__main__":
    unittest.main()
