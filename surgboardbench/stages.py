"""Exploratory V2 stage profiles from public Test60 marks, not a ranking."""
import argparse
from functools import lru_cache
import json
from pathlib import Path
import random

from . import score

NAMES = ("diagnosis", "operative decision", "intraoperative recognition", "postoperative management")
CASES = tuple(f"K{i}" for i in range(16, 76))
MAX_POINTS = sum(score.WEIGHTS)
FIELDS = {"schema", "run", "grader_version", "criteria", "no_final_answer_turns"}
TURNS = {f"{c}-{s}" for c in CASES for s in score.TURNS}


@lru_cache(maxsize=1)
def _draws():
    # All columns use the same case indices, as in the overall scorer.
    rng = random.Random(score.SEED)
    n = len(CASES)
    return tuple(tuple(rng.randrange(n) for _ in CASES) for _ in range(score.REPLICATES))


def _interval(totals):
    a = (1 - score.LEVEL) / 2
    return [round(100 * score._pct(totals, q) / (len(CASES) * MAX_POINTS), 2) for q in (a, 1 - a)]


def profile(criteria):
    try:
        case_scores = score.case_scores(criteria)
    except ValueError as exc:
        raise ValueError("invalid or incomplete Test60 criteria") from exc
    if tuple(case_scores) != CASES:
        raise ValueError("expected the complete Test60 case set")
    n = len(CASES)
    overall = sum(case_scores.values()) / n
    possible = n * MAX_POINTS
    previous = previous_totals = None
    rows = []
    for stage, name in zip(score.TURNS, NAMES):
        points = [sum(w for j, w in enumerate(score.WEIGHTS, 1) if criteria[f"{c}.{stage}.{j}"])
                  for c in CASES]
        totals = [sum(points[i] for i in draw) for draw in _draws()]
        change = None
        if previous is not None and previous_totals is not None:
            delta = [p - q for p, q in zip(points, previous)]
            # Subtract matched draws, not marginal interval endpoints.
            paired = [p - q for p, q in zip(totals, previous_totals)]
            change = {"difference": round(100 * sum(delta) / possible, 2), "ci95": _interval(paired),
                      "lower": sum(d < 0 for d in delta), "equal": delta.count(0),
                      "higher": sum(d > 0 for d in delta)}
        previous, previous_totals = points, totals
        rows.append({"stage": stage, "name": name, "cases": n, "criteria": n * len(score.WEIGHTS),
                     "points": sum(points), "possible": possible, "score": round(100 * sum(points) / possible, 2),
                     "ci95": _interval(totals), "vs_previous": change})
    lowest = min(r["points"] for r in rows)
    return {"overall": round(overall, 2),
            "lowest_stages": [r["stage"] for r in rows if r["points"] == lowest],
            "overall_minus_lowest": round(overall - 100 * lowest / possible, 2),
            "stages": rows}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def report(directory):
    runs = {}
    for path in sorted(directory.iterdir()):
        if path.name.startswith(".") or path.suffix != ".json":
            continue
        if not path.is_file() or path.is_symlink():
            raise ValueError("expected regular grade files")
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
        # collect writes five fields; the public projection adds a grader label.
        if (not isinstance(data, dict) or set(data) - {"grader"} != FIELDS
                or data.get("schema") != "surgboardbench-grades/1"
                or data.get("grader_version") != "test60-grader/2"
                or ("grader" in data and (not isinstance(data["grader"], str) or not data["grader"].strip()))
                or not isinstance(data.get("criteria"), dict)):
            raise ValueError("expected a public Test60 grade record")
        name = data.get("run")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("invalid run name")
        if name in runs:
            raise ValueError("duplicate run")
        if name != path.stem:
            raise ValueError("run must match the grade filename")
        criteria = data["criteria"]
        runs[name] = profile(criteria)
        missing = data.get("no_final_answer_turns")
        if (not isinstance(missing, list) or any(not isinstance(t, str) or t not in TURNS for t in missing)
                or len(set(missing)) != len(missing)
                or any(criteria[f"{t.replace('-', '.')}.{i}"] for t in missing for i in (1, 2, 3))):
            raise ValueError("invalid no-final-answer turns")
    if not runs:
        raise ValueError("no grade files")
    return {"analysis": "exploratory V2 development on Test60, not an official ranking",
            "bootstrap": {"unit": "case", "replicates": score.REPLICATES, "seed": score.SEED},
            "runs": dict(sorted(runs.items()))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grades_dir", type=Path)
    args = parser.parse_args()
    try:
        result = report(args.grades_dir)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
