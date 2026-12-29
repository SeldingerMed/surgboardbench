"""Read the closed, public Test60 grade and batch formats. No private run inputs."""
import hashlib
import json
import math
import re
from pathlib import Path


TURNS = {f"K{case}-{stage}" for case in range(16, 76) for stage in range(1, 5)}
MARKS = {turn.replace("-", ".") + f".{i}" for turn in TURNS for i in (1, 2, 3)}
HEADER = {
    "schema": "surgboardbench-grades/1",
    "grader_version": "test60-grader/2",
    "grader": "deepseek/deepseek-v4-pro, temperature 0",
}
LABELS = {"slug", "model", "developer", "type"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(data):
    return (json.dumps(data, indent=1, allow_nan=False) + "\n").encode()


def _unique(items):
    obj = dict(items)
    require(len(obj) == len(items), "duplicate JSON key")
    return obj


def _reject_number(_):
    raise ValueError("invalid JSON number")


def _finite(token):
    value = float(token)
    require(math.isfinite(value), "invalid JSON number")
    return value


def document(raw):
    obj = json.loads(raw.decode(), object_pairs_hook=_unique, parse_float=_finite,
                     parse_constant=_reject_number)
    require(type(obj) is dict, "expected object")
    return obj


def plain(path):
    path = Path.cwd() / path
    try:
        resolved = path.resolve(strict=True)
    except RuntimeError as exc:  # pathlib symlink loops before Python 3.13
        raise ValueError("linked path") from exc
    require(resolved == path, "noncanonical or linked path")
    return path


def pinned(path, expected):
    require(plain(path).is_file(), "expected regular file")
    with path.open("rb") as stream:
        data = stream.read(16 * 1024 * 1024 + 1)
    require(len(data) <= 16 * 1024 * 1024, "oversized input")
    require(digest(data) == expected, "digest mismatch")
    return data


def slug(value: str) -> str:
    require(isinstance(value, str) and len(value) <= 80
            and re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*", value), "invalid slug")
    return value


def grade(raw, run):
    obj = document(raw)
    require(obj.keys() == HEADER.keys() | {"run", "no_final_answer_turns", "criteria"}
            and all(obj[k] == v for k, v in HEADER.items()) and obj["run"] == run,
            "wrong grade schema, identity or grader")
    marks = obj["criteria"]
    absent: list[str] = obj["no_final_answer_turns"]
    require(type(marks) is dict and marks.keys() == MARKS
            and all(type(v) is bool for v in marks.values()), "invalid criterion grid")
    require(type(absent) is list and all(isinstance(t, str) and t in TURNS for t in absent)
            and len(set(absent)) == len(absent), "invalid missing answers")
    for turn in absent:
        require(not any(marks[turn.replace("-", ".") + f".{i}"] for i in (1, 2, 3)),
                "credit without final answer")
    return obj


def grades(directory: Path, pins: dict[str, str]):
    require(type(pins) is dict and {p.name for p in plain(directory).iterdir()}
            == {slug(s) + ".json" for s in pins}, "grade inventory mismatch")
    return {s: grade(pinned(directory / (s + ".json"), h), s) for s, h in pins.items()}


def _check_hash(value):
    require(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value), "invalid SHA-256")


def batch(args):
    _check_hash(args.sha256)
    obj = document(pinned(args.batch, args.sha256))
    require(obj.keys() == {"github", "hf", "leaderboard", "grades", "additions"},
            "unexpected batch fields")
    for name in ("github", "hf"):
        parent = getattr(args, name)
        require(re.fullmatch("[a-f0-9]{40}", parent) and obj[name] == parent,
                "wrong parent revision")
    require(type(obj["additions"]) is list and len(obj["additions"]) <= 3, "invalid batch size")
    _check_hash(obj["leaderboard"])
    require(type(obj["grades"]) is dict, "invalid grade pins")
    for name, pin in obj["grades"].items():
        slug(name)
        _check_hash(pin)
    for row in obj["additions"]:
        require(type(row) is dict and row.keys() == LABELS | {"sha256"}, "invalid entrant fields")
        _check_hash(row["sha256"])
    return obj


def roster(rows: list[dict], additions: list[dict]):
    labels, names, pins = {}, set(), {}
    require(type(rows) is list, "invalid published roster")
    for group, fresh in ((rows, False), (additions, True)):
        for row in group:
            require(type(row) is dict and LABELS <= row.keys(),
                    "invalid entrant fields")
            s = slug(row["slug"])
            for field in ("developer", "model"):
                label = row[field]
                require(isinstance(label, str) and len(label) <= 80
                        and re.fullmatch(r"[A-Za-z0-9]+(?:[ .+-][A-Za-z0-9]+)*", label),
                        "invalid display label")
            require(row["type"] in ("General", "Medical"), "unknown type")
            name = row["model"].casefold()
            require(s not in labels and name not in names, "duplicate entrant")
            labels[s] = row
            names.add(name)
            if fresh:
                pins[s] = row["sha256"]
    return labels, pins
