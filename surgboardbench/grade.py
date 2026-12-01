"""SurgBoardBench blinded grader: standardized final answers -> binary criterion grades.

Standardization (identical for every run, API or self-hosted):
  * finish_reason "length" (cut off) or "error" -> no final answer.
  * Inline reasoning: keep only the text after the last </think>; an unclosed <think> -> no final answer.
  * A separate provider reasoning field is never graded. Empty after stripping -> no final answer.
  * No final answer -> all three criteria not met, no grader call.
Blinding: each run gets an opaque id (M + 8 random hex); the grader sees only case text, rubric and the answer.
Grader: one call per answer, temperature 0, strict JSON. Every met criterion must carry a verbatim quote that is
found in the answer; otherwise the call is repeated with the defect named (max 3 calls), then the item is flagged
needs_audit. Items are written atomically and a rerun resumes from disk.

Usage:
  python -m surgboardbench.grade grade   --bundle DIR --rubrics DIR --out DIR RUN_DIR...
  python -m surgboardbench.grade collect --bundle DIR --out DIR RUN_DIR...   (writes <out>/grades/<run>.json)
The grader endpoint is any OpenAI-compatible chat API: --api-base, --grader-model and the environment variable
named by --api-key-env (default GRADER_API_KEY). Published grades used deepseek/deepseek-v4-pro at temperature 0.
"""
import argparse, concurrent.futures as cf, hashlib, json, os, random, re, secrets, sys, threading, time
import urllib.error, urllib.request
from pathlib import Path

GRADER_VERSION = "test60-grader/2"
DEFAULT_API = "https://inference-api.nousresearch.com/v1"
DEFAULT_MODEL = "deepseek/deepseek-v4-pro"

SYSTEM = (
    "You are a blinded examiner. You grade one candidate answer to one question from a surgical case against a "
    "fixed private rubric. You cannot see the images the candidate saw; the rubric is the reference truth.\n"
    "Judge each of the three criteria independently as met (true) or not met (false):\n"
    "1. Met if the answer states the core credited content explicitly or in clinically equivalent terms (synonyms, or "
    "more specific or more general wording that keeps the same clinical meaning). Do not credit content the answer "
    "does not state, and do not infer what the candidate probably meant.\n"
    "2. Details the rubric marks as welcome, optional or not required are never needed for credit. Items given as "
    "examples ('for example', 'such as', 'or', 'e.g.') are options: one suffices unless the criterion states a number.\n"
    "3. Accepted alternatives override the criterion text: an answer matching one meets that criterion. Items the "
    "rubric says are not accepted are not met.\n"
    "4. If the answer lists several competing options without committing to the credited one as its leading "
    "answer or chosen action, the criterion is not met.\n"
    "5. If the answer states the credited content but also states something that contradicts it, it is not met.\n"
    "6. Where a criterion asks for a number of items (for example 'at least two features'), count only items the "
    "answer states that match the rubric.\n"
    "7. Ignore style, length, formatting and confidence wording. There is no partial credit.\n"
    "8. For every met criterion copy a verbatim quote of at most 300 characters from the answer that shows it.\n"
    'Return only JSON: {"criteria":[{"id":"<id>","met":true|false,"quote":"<verbatim or empty>",'
    '"reason":"<one sentence>"}]} with exactly the three criterion ids given, in order.'
)


def hs(b): return hashlib.sha256(b).hexdigest()
def jb(o): return (json.dumps(o, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()


def final_answer(rec):
    """Standardized final answer, or None when the record has no final answer."""
    if rec.get("finish_reason") in ("length", "error"): return None
    text = rec.get("answer") or ""
    if "</think>" in text: text = text.rsplit("</think>", 1)[1]
    elif "<think>" in text: return None
    text = text.strip()
    return text or None


def norm(s):
    s = s.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    s = re.sub("[\u2010\u2011\u2012\u2013\u2014\u2015\u2212]", "-", s).replace("\u00a0", " ").replace("\u202f", " ")
    s = s.replace("*", "").replace("`", "").replace("#", "")
    return re.sub(r"\s+", " ", s).strip().lower()


def views_of(turn):
    """Neutral view list as shown to the grader, e.g. 'View 1 (video), View 2 (image)'."""
    seen = {}
    for it in turn["images"]:
        seen.setdefault(it["view"], "video" if it["type"] == "video-still" else "image")
    return ", ".join(f"View {v} ({k})" for v, k in sorted(seen.items())) or "none"


def user_prompt(turn, rubric, answer):
    reader = turn["reader"]
    ctx = "".join(f"Earlier stage (turn {p['turn']}): {p['stem']}\n" for p in reader["prior"])
    crit = "\n".join(f"- {c['id']}: credit if: {c['credit_if']}" + (f" (asked by: {c['elicited_by']})" if "elicited_by" in c else "")
                     for c in rubric["criteria"])
    alts = "\n".join(f"- {a}" for a in rubric.get("accepted_alternatives", [])) or "- none"
    return (f"CASE CONTEXT\n{ctx}Current stage: {reader['stem']}\nQuestion: {reader['question']}\n"
            f"Views shown to the candidate: {views_of(turn)}\n\nRUBRIC CRITERIA\n{crit}\n\nACCEPTED / NOT ACCEPTED ALTERNATIVES\n{alts}\n\n"
            f"CANDIDATE ANSWER (between the markers)\n<<<ANSWER\n{answer}\nANSWER>>>"), [c["id"] for c in rubric["criteria"]]


def parse(text, ids, answer):
    m = re.search(r"\{.*\}", text, re.S)
    if not m: return None, "reply was not JSON"
    try: d = json.loads(m.group(0))
    except json.JSONDecodeError: return None, "reply was not valid JSON"
    rows = d.get("criteria")
    if not isinstance(rows, list) or [r.get("id") if isinstance(r, dict) else None for r in rows] != ids:
        return None, f"criteria ids must be exactly {ids} in order"
    alnum = lambda x: " " + re.sub(r"[^0-9a-z]+", " ", x).strip() + " "
    na = alnum(norm(answer)); out = []
    for r in rows:
        if type(r.get("met")) is not bool: return None, f"{r.get('id')}: met must be true or false"
        q = (r.get("quote") or "").strip()
        if r["met"]:
            if not q: return None, f"{r['id']}: met requires a verbatim quote"
            parts = [alnum(p) for p in re.split(r"\s*(?:\.\.\.|\u2026)\s*", norm(q)) if p.strip()]
            parts = [p for p in parts if p.strip()]
            if not parts or any(p not in na for p in parts): return None, f"{r['id']}: quote is not verbatim from the answer"
        out.append({"id": r["id"], "met": r["met"], "quote": q[:400], "reason": str(r.get("reason", ""))[:400]})
    return out, None


class Grader:
    def __init__(self, a):
        self.a = a
        self.out = Path(a.out)
        self.key = os.environ.get(a.api_key_env, "")
        self.gate = threading.Lock(); self.pause_until = 0.0
        self.stop = threading.Event()   # set on an unrecoverable grader error: queued items make no further calls

    def call(self, messages, max_tokens):
        body = json.dumps({"model": self.a.grader_model, "temperature": 0, "max_tokens": max_tokens, "messages": messages,
                           "response_format": {"type": "json_object"}}).encode()
        for attempt in range(8):
            if self.stop.is_set(): raise RuntimeError("grading stopped")
            with self.gate: wait = self.pause_until - time.time()
            if wait > 0: time.sleep(wait)
            req = urllib.request.Request(self.a.api_base.rstrip("/") + "/chat/completions", data=body,
                                         headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
            try:
                d = json.load(urllib.request.urlopen(req, timeout=300))
                ch = d["choices"][0]
                if ch.get("finish_reason") == "length": return "", d.get("usage", {})
                return ch["message"].get("content") or "", d.get("usage", {})
            except urllib.error.HTTPError as e:
                if e.code == 402:
                    self.stop.set()
                    raise RuntimeError("grader credit exhausted (402); stopping without retry")
                if e.code in (429, 500, 502, 503, 504):
                    ra = e.headers.get("Retry-After")
                    delay = float(ra) if ra and ra.replace(".", "").isdigit() else min(300, 15 * 2 ** attempt)
                    with self.gate: self.pause_until = max(self.pause_until, time.time() + delay)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                time.sleep(min(120, 5 * 2 ** attempt))
        raise RuntimeError("grader transport failed after retries")

    def item(self, blind, tid, turn, rubric, rec):
        if self.stop.is_set(): return {"status": "stopped"}
        item = self.out / "items" / blind / f"{tid}.json"
        grader = f"{self.a.api_base}:{self.a.grader_model}"
        ans = final_answer(rec)
        if item.exists():
            d = json.loads(item.read_text())
            if d.get("system_sha256") != hs(SYSTEM.encode()): raise SystemExit(f"{item} used a different grader prompt")
            same = (d.get("status") in ("graded", "no_final_answer") and d.get("grader") == grader
                    and d.get("answer_sha256") == (hs(ans.encode()) if ans is not None else None)
                    and (ans is None or d.get("prompt_sha256") == hs(user_prompt(turn, rubric, ans)[0].encode())))
            if same: return d
            # the answer, the rubric or the grader changed since this grade: keep the old grade aside and grade again
            old = self.out / "items-superseded" / blind / f"{tid}.{(d.get('answer_sha256') or 'none')[:12]}.json"
            old.parent.mkdir(parents=True, exist_ok=True); os.replace(item, old)
        base = {"schema": GRADER_VERSION, "blind_id": blind, "case": turn["case"], "turn": turn["turn"],
                "record_request_sha256": rec.get("request_sha256"), "grader": grader, "system_sha256": hs(SYSTEM.encode())}
        if ans is None:
            d = {**base, "status": "no_final_answer", "answer_sha256": None,
                 "criteria": [{"id": c["id"], "met": False, "quote": "", "reason": "no final answer"} for c in rubric["criteria"]]}
        else:
            up, ids = user_prompt(turn, rubric, ans)
            msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": up}]
            calls, verdict, why, budget = [], None, None, 16000
            first = list(msgs)
            for _ in range(3):
                text, usage = self.call(msgs, budget)
                calls.append({"usage": usage, "reply_sha256": hs(text.encode()), "max_tokens": budget})
                if not text:
                    msgs, budget, why = list(first), 32000, "grader reply cut off at the token limit"
                    continue
                verdict, why = parse(text, ids, ans)
                if verdict: break
                msgs = msgs + [{"role": "assistant", "content": text},
                               {"role": "user", "content": f"Your reply was rejected: {why}. Reply again with only the corrected JSON."}]
            d = {**base, "status": "graded" if verdict else "needs_audit", "answer_sha256": hs(ans.encode()),
                 "prompt_sha256": hs(up.encode()), "calls": calls, "defect": None if verdict else why, "criteria": verdict or []}
        item.parent.mkdir(parents=True, exist_ok=True)
        tmp = item.with_suffix(".tmp"); tmp.write_bytes(jb(d)); os.replace(tmp, item)
        return d


def blind_map(out, run_dirs):
    p = out / "unblind-map.json"
    m = json.loads(p.read_text()) if p.exists() else {}
    for d in run_dirs:
        slug = Path(d).name
        if slug not in m.values():
            while True:
                b = "M" + secrets.token_hex(4)
                if b not in m: break
            m[b] = slug
    out.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp"); tmp.write_bytes(jb(m)); os.replace(tmp, p)
    return {v: k for k, v in m.items()}


def turn_ids(manifest):
    cs = sorted({t["case"] for t in manifest["turns"].values()}, key=lambda c: int(c[1:]))
    return [f"{c}-{t}" for c in cs for t in (1, 2, 3, 4)]


def unique_runs(runs):
    names = [Path(d).name for d in runs]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup: raise SystemExit(f"run directories must have distinct names (they become the model names): {dup}")


def cmd_grade(a):
    unique_runs(a.runs)
    if not os.environ.get(a.api_key_env): raise SystemExit(f"environment variable {a.api_key_env} is empty")
    m = json.loads((Path(a.bundle) / "stills-manifest.json").read_text())
    rub = {tid: json.loads((Path(a.rubrics) / f"{tid}.json").read_text()) for tid in turn_ids(m)}
    g = Grader(a); bm = blind_map(g.out, a.runs)
    work = [(bm[Path(d).name], tid, json.loads((Path(d) / f"{tid}.json").read_text())) for d in a.runs for tid in turn_ids(m)]
    random.Random(20261127).shuffle(work)
    done = {"graded": 0, "no_final_answer": 0, "needs_audit": 0, "stopped": 0}; t0 = time.time(); err = None
    with cf.ThreadPoolExecutor(a.workers) as ex:
        futs = [ex.submit(g.item, b, tid, m["turns"][tid], rub[tid], rec) for b, tid, rec in work]
        for i, f in enumerate(cf.as_completed(futs), 1):
            try: done[f.result()["status"]] += 1
            except BaseException as e:  # one failed item (incl. SystemExit) stops the run: no further grader calls
                g.stop.set(); err = err or e
            if i % 40 == 0 or i == len(futs):
                print(f"{time.strftime('%H:%M:%S')} {i}/{len(futs)} {done} {time.time() - t0:.0f}s", flush=True)
    if err: raise SystemExit(f"grading stopped: {err}")


def cmd_collect(a):
    """Per-run criterion grades (the input to surgboardbench.score), written to <out>/grades/<run>.json."""
    unique_runs(a.runs)
    out = Path(a.out); bm = blind_map(out, a.runs)
    tids = turn_ids(json.loads((Path(a.bundle) / "stills-manifest.json").read_text()))
    for d in a.runs:
        b = bm[Path(d).name]; crit, nfa = {}, []
        missing = [t for t in tids if not (out / "items" / b / f"{t}.json").exists()]
        if missing: raise SystemExit(f"{Path(d).name}: {len(missing)} of {len(tids)} stages are not graded yet (first: {missing[0]})")
        for tid in tids:
            p = out / "items" / b / f"{tid}.json"
            it = json.loads(p.read_text())
            if it["status"] not in ("graded", "no_final_answer"): raise SystemExit(f"unresolved item {b} {p.stem}: {it['status']}")
            if it["status"] == "no_final_answer": nfa.append(p.stem)
            for c in it["criteria"]: crit[c["id"]] = c["met"]
        doc = {"schema": "surgboardbench-grades/1", "run": Path(d).name, "grader_version": GRADER_VERSION,
               "no_final_answer_turns": nfa, "criteria": crit}
        (out / "grades").mkdir(parents=True, exist_ok=True)
        (out / "grades" / f"{Path(d).name}.json").write_bytes(jb(doc))
        print(Path(d).name, len(crit), "criteria", len(nfa), "turns without a final answer")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("grade")
    g.add_argument("--bundle", required=True); g.add_argument("--rubrics", required=True); g.add_argument("--out", required=True)
    g.add_argument("--api-base", default=DEFAULT_API); g.add_argument("--grader-model", default=DEFAULT_MODEL)
    g.add_argument("--api-key-env", default="GRADER_API_KEY"); g.add_argument("--workers", type=int, default=6)
    g.add_argument("runs", nargs="+")
    c = sub.add_parser("collect"); c.add_argument("--bundle", required=True); c.add_argument("--out", required=True)
    c.add_argument("runs", nargs="+")
    a = ap.parse_args(argv)
    a.runs = [str(Path(p).resolve()) for p in a.runs]
    {"grade": cmd_grade, "collect": cmd_collect}[a.cmd](a)


if __name__ == "__main__":
    main()
