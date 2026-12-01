"""SurgBoardBench scoring (offline, no model calls).

Unit of analysis is the case. Each turn has three criteria weighted [2, 2, 1]; turn score = 100 * sum(weight * met) / 5.
Case score = mean of its four turns; model score = mean of the case scores (equal case weight). Uncertainty is a paired
case-resampling percentile bootstrap (10,000 replicates, seed 20261125, the same resamples for every model). Two
models are ordered only when the 95% interval of their paired case-level difference excludes zero.

Usage: python -m surgboardbench.score GRADES_DIR [--out result.json]
GRADES_DIR holds one <model>.json per run (written by `surgboardbench.grade collect`).
"""
import argparse, json, random, re, sys
from pathlib import Path

WEIGHTS = (2, 2, 1)
TURNS = (1, 2, 3, 4)
REPLICATES, SEED, LEVEL = 10000, 20261125, 0.95
CRIT_RE = re.compile(r"^(K\d{2})\.([1-4])\.([1-3])$")


def case_scores(criteria: dict) -> dict:
    bad = [k for k in criteria if not CRIT_RE.match(k)]
    if bad: raise ValueError(f"malformed criterion ids: {bad[:3]}")
    cases = sorted({CRIT_RE.match(k).group(1) for k in criteria}, key=lambda c: int(c[1:]))
    out = {}
    for c in cases:
        ts = []
        for t in TURNS:
            ids = [f"{c}.{t}.{n}" for n in (1, 2, 3)]
            if any(i not in criteria or type(criteria[i]) is not bool for i in ids): raise ValueError(f"missing grade {c}-{t}")
            ts.append(100.0 * sum(w for i, w in zip(ids, WEIGHTS) if criteria[i]) / sum(WEIGHTS))
        out[c] = sum(ts) / len(TURNS)
    if len(criteria) != 12 * len(cases): raise ValueError("unexpected criterion ids")
    return out


def _pct(xs, q):
    xs = sorted(xs)
    i = q * (len(xs) - 1)
    lo, hi = int(i), min(int(i) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (i - lo)


def score(runs: dict) -> dict:
    """runs: {model: {criterion_id: bool}} -> scores, intervals, pairwise comparisons and ranking groups."""
    if not runs: raise ValueError("no graded runs to score")
    cs = {m: case_scores(c) for m, c in runs.items()}
    cases = sorted(next(iter(cs.values())), key=lambda c: int(c[1:]))
    if any(sorted(v, key=lambda c: int(c[1:])) != cases for v in cs.values()): raise ValueError("runs cover different cases")
    rng = random.Random(SEED); n = len(cases)
    draws = [[rng.randrange(n) for _ in range(n)] for _ in range(REPLICATES)]
    vec = {m: [v[c] for c in cases] for m, v in cs.items()}
    boot = {m: [sum(v[i] for i in d) / n for d in draws] for m, v in vec.items()}
    a = (1 - LEVEL) / 2
    mean = {m: sum(v) / n for m, v in vec.items()}
    res = {"cases": n, "runs": [], "pairs": []}
    for m in sorted(vec, key=lambda m: -mean[m]):
        res["runs"].append({"model": m, "score": round(mean[m], 2),
                            "ci95": [round(_pct(boot[m], a), 2), round(_pct(boot[m], 1 - a), 2)]})
    ms = sorted(vec); better = {m: set() for m in ms}
    for i, x in enumerate(ms):
        for y in ms[i + 1:]:
            diff = [p - q for p, q in zip(boot[x], boot[y])]
            lo, hi = _pct(diff, a), _pct(diff, 1 - a)
            if lo > 0: better[x].add(y)
            if hi < 0: better[y].add(x)
            res["pairs"].append({"a": x, "b": y, "difference": round(mean[x] - mean[y], 2), "ci95": [round(lo, 2), round(hi, 2)],
                                 "verdict": f"{x} > {y}" if lo > 0 else f"{y} > {x}" if hi < 0 else "not distinguishable"})
    for r in res["runs"]: r["significantly_above"] = sorted(better[r["model"]])
    return res


def load_grades(d: Path) -> dict:
    out = {}
    for p in sorted(Path(d).glob("*.json")):
        if p.name.startswith("."): continue
        g = json.loads(p.read_text())
        if g["run"] in out: raise ValueError(f"duplicate run {g['run']} in {d}")
        out[g["run"]] = g["criteria"]
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("grades_dir"); ap.add_argument("--out")
    a = ap.parse_args(argv)
    res = score(load_grades(Path(a.grades_dir)))
    txt = json.dumps(res, indent=1) + "\n"
    if a.out: Path(a.out).write_text(txt)
    for r in res["runs"]: print(f"{r['model']:24s} {r['score']:6.2f}  [{r['ci95'][0]:.2f}, {r['ci95'][1]:.2f}]")


if __name__ == "__main__":
    sys.exit(main())
