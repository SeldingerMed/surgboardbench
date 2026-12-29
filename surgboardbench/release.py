"""Rebuild and stage Test60 leaderboard changes offline for independent review."""
import argparse
from pathlib import Path

from . import score
from .projections import batch, digest, document, encode, grades, pinned, plain, require, roster

SCORER = "9e024fb913e8e18cc2bfed4dc449449cfd7709678dc3a9f763684728b02b3f2e"
SCORING_TEXT = "d99fcbc8c8f8c8b1c121bb55642a1f1d0f20b3fe704657a11dede2a6001e69e0"


def rebuild(board, records, labels):
    # Match score.load_grades' filename order, including for tied means.
    runs = {s: records[s]["criteria"] for s in sorted(records, key=lambda s: s + ".json")}
    result = score.score(runs)
    rows = []
    for position, row in enumerate(result["runs"], 1):
        s = row["model"]
        rows.append({
            "position": position, "model": labels[s]["model"], "slug": s,
            "developer": labels[s]["developer"], "type": labels[s]["type"],
            "score": row["score"], "ci95": row["ci95"],
            "significantly_above": row["significantly_above"],
            "turns_without_final_answer": len(records[s]["no_final_answer_turns"]),
        })
    return {"benchmark": "SurgBoardBench test set (60 cases, 240 stages)",
            "grader": "deepseek/deepseek-v4-pro (test60-grader/2)", "scoring": board["scoring"],
            "leaderboard": rows, "pairs": result["pairs"]}


def prepare(args):
    plan = batch(args)
    pinned(Path(score.__file__), SCORER)
    require({p.name for p in plain(args.results).iterdir()} == {"grades", "leaderboard.json"},
            "unexpected results inventory")
    data = pinned(args.results / "leaderboard.json", plan["leaderboard"])
    board = document(data)
    require(board.keys() == {"benchmark", "grader", "scoring", "leaderboard", "pairs"}
            and isinstance(board["scoring"], str)
            and digest(board["scoring"].encode()) == SCORING_TEXT, "wrong protocol")
    old = grades(args.results / "grades", plan["grades"])
    labels, pins = roster(board["leaderboard"], plan["additions"])
    require(old and old.keys() == labels.keys() - pins.keys(), "invalid cohort")
    new = grades(args.new, pins)
    baseline = rebuild(board, old, labels)
    require(encode(baseline) == data, "baseline does not reproduce")
    combined = rebuild(board, {**old, **new}, labels) if new else baseline
    verify_old(baseline, combined, old)
    files = {"leaderboard.json": encode(combined)}
    for s, record in sorted(new.items()):
        raw = encode(record)
        require(digest(raw) == pins[s], "expected canonical grade encoding")
        files[f"grades/{s}.json"] = raw
    return files


def verify_old(baseline, combined, old):
    pairs = [r for r in combined["pairs"] if r["a"] in old and r["b"] in old]
    require(pairs == baseline["pairs"], "old pair changed")
    rows = []
    for row in combined["leaderboard"]:
        if row["slug"] in old:
            above = [s for s in row["significantly_above"] if s in old]
            rows.append(dict(row, position=len(rows) + 1, significantly_above=above))
    require(rows == baseline["leaderboard"], "old estimate or order changed")


def write_checked(path, data):
    with path.open("xb") as stream:
        stream.write(data)
    expected = digest(data)
    pinned(path, expected)
    return expected


def stage(args):
    parent = plain(args.out.parent)
    for source in (args.results, args.new):
        require(not any(source.samefile(p) for p in (parent, *parent.parents)),
                "output inside inputs")
    files = prepare(args)
    # An existing directory, even an empty one, is never a valid destination.
    args.out.mkdir(mode=0o700)
    inventory = {}
    for base in ("github/results", "hf"):
        root = args.out / base
        root.mkdir(parents=True)
        if len(files) > 1:
            (root / "grades").mkdir()
        for name, data in files.items():
            inventory[f"{base}/{name}"] = write_checked(root / name, data)
    manifest = {"github": args.github, "hf": args.hf, "batch_sha256": args.sha256,
                "scorer_sha256": SCORER, "files": inventory}
    print(write_checked(args.out / "manifest.json", encode(manifest)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("results", "new", "batch"):
        parser.add_argument(name, type=Path)
    for name in ("sha256", "github", "hf"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        stage(args)
    except (OSError, ValueError, RecursionError):
        parser.error("staging refused: check approved inputs, pins and fresh output root")


if __name__ == "__main__":
    main()
