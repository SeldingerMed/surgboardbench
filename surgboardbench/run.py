#!/usr/bin/env python3
"""SurgBoardBench runner: send every turn of a split to one OpenAI-compatible chat endpoint, once.

Stdlib only, so the same file runs next to a self-hosted vLLM/SGLang server or against a hosted API
(pass --api-key-env; the key is read from the environment and never written).

Evidence: a hash-pinned stills bundle (stills-manifest.json + blobs/), holding the reader text and the ordered
images with neutral captions. Every model therefore receives identical bytes for a turn. One request per turn,
dispatched in canonical order (first case, turn 1 .. last case, turn 4); with --concurrency > 1 several turns are in flight at once, which
changes nothing about any single request. Only transport failures (connection errors, timeouts, HTTP 408/409/429/5xx)
are retried; a completed answer, or a deterministic refusal by the server (other 4xx), is written once and never
resampled. Re-running resumes: turns whose record already exists are skipped after their binding is re-checked.

Output: <out>/<case>-<turn>.json per turn and <out>/run-manifest.json. Logs carry ids, counts and timings only, never
clinical text.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCHEMA = "surgboardbench-answer/1"
RUN_SCHEMA = "surgboardbench-run/1"
PROMPT_VERSION = "test60-prompt/1"   # unchanged: the prompt every published model received
SYSTEM_PROMPT = (
    "You are a clinician answering examination questions about a surgical case that is presented in stages. "
    "Use the clinical information given and every image provided. A video view is shown as a series of still frames "
    "with their timestamps. Answer the question directly and specifically."
)
RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}
TURNS = (1, 2, 3, 4)
PINS = {  # sha256 of the released stills manifests
    "dev": "67fcb7c66aa1f1e10295ab381767a598ba4c91c04f8c92a77f60c45d8214d0b0",
    "test": "48c17b2d143eafddaf8797b79dc65568f50a1b52a5e2ef053a25e96f8c42bba6",
}


def hs(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def cj(obj) -> bytes:
    """Canonical JSON bytes for hashing."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def load_bundle(bundle: Path, pin: str) -> dict:
    mb = (bundle / "stills-manifest.json").read_bytes()
    if hs(mb) != PINS.get(pin, pin):
        raise SystemExit("stills manifest hash mismatch")
    m = json.loads(mb)
    if m.get("schema") not in ("test60-stills/1", "surgboardbench-stills/1") or len(m["turns"]) != 4 * len(cases(m)):
        raise SystemExit("unexpected stills manifest")
    return m


def cases(m: dict) -> list:
    return sorted({t["case"] for t in m["turns"].values()}, key=lambda c: int(c[1:]))


def user_text_blocks(reader: dict) -> tuple[str, str]:
    lines = []
    if reader["prior"]:
        lines.append("Earlier information in this case (images from earlier stages are not shown again):")
        for p in reader["prior"]:
            lines.append(f"Stage {p['turn']}: {p['stem']}")
        lines.append("")
        lines.append("Current information:")
    else:
        lines.append("Case information:")
    lines.append(reader["stem"])
    head = "\n".join(lines)
    tail = f"Question: {reader['question']}"
    return head, tail


def build_messages(turn: dict, image_url) -> list:
    """image_url(sha256) -> the url value placed in the request (a data: URL, or a hash ref for prompt hashing)."""
    head, tail = user_text_blocks(turn["reader"])
    if not turn["images"]:
        content = head + "\n\n" + tail
    else:
        content = [{"type": "text", "text": head + "\n\nViews provided for the current information:"}]
        for it in turn["images"]:
            content.append({"type": "text", "text": it["caption"]})
            content.append({"type": "image_url", "image_url": {"url": image_url(it["sha256"])}})
        content.append({"type": "text", "text": tail})
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": content}]


class Examiner:
    def __init__(self, a):
        self.a = a
        self.bundle = Path(a.bundle)
        self.pin = PINS.get(a.pin, a.pin)
        self.m = load_bundle(self.bundle, a.pin)
        self.out = Path(a.out)
        self.meta = json.loads(Path(a.model_meta).read_text()) if a.model_meta else {}
        self.sampling = json.loads(a.sampling)
        self.extra = json.loads(a.extra_body) if a.extra_body else {}
        self.key = os.environ.get(a.api_key_env, "") if a.api_key_env else ""
        if a.api_key_env and not self.key:
            raise SystemExit(f"environment variable {a.api_key_env} is empty")
        self.lock = threading.Lock()
        self._b64 = {}

    def data_url(self, sha: str) -> str:
        raw = (self.bundle / "blobs" / f"{sha}.png").read_bytes()
        if hs(raw) != sha:
            raise SystemExit("blob hash mismatch")
        return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")

    def binding(self) -> dict:
        return {"stills_manifest_sha256": self.pin, "edition_sha256": self.m["edition_sha256"],
                "runner_sha256": hs(Path(__file__).read_bytes()), "prompt_version": PROMPT_VERSION, "system_prompt_sha256": hs(SYSTEM_PROMPT.encode()),
                "model": self.a.model, "sampling": self.sampling, "extra_body": self.extra}

    def turn_ids(self):
        ids = [f"{c}-{t}" for c in cases(self.m) for t in TURNS]
        if self.a.turns:
            want = set(self.a.turns.split(","))
            ids = [i for i in ids if i in want]
        return ids

    def existing_ok(self, tid: str, prompt_hash: str) -> bool:
        p = self.out / f"{tid}.json"
        if not p.exists():
            return False
        try:
            r = json.loads(p.read_text())
        except ValueError:
            raise SystemExit(f"{p}: malformed record; move it aside to re-request this turn")
        b = self.binding()
        if r.get("prompt_sha256") != prompt_hash or any((r.get("binding") or {}).get(k) != v for k, v in b.items()):
            raise SystemExit(f"{tid}: existing record was produced under a different binding; refusing to mix runs")
        return True

    def one(self, tid: str) -> dict:
        turn = self.m["turns"][tid]
        ref_msgs = build_messages(turn, lambda s: "sha256:" + s)
        prompt_hash = hs(cj(ref_msgs))
        if self.existing_ok(tid, prompt_hash):
            return {"tid": tid, "status": "skipped"}
        body = {"model": self.a.model, "messages": build_messages(turn, self.data_url), **self.sampling, **self.extra}
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_hash = hs(raw)
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = "Bearer " + self.key
        attempts, transport = 0, []
        while True:
            attempts += 1
            t0 = time.time()
            try:
                rq = urllib.request.Request(self.a.endpoint.rstrip("/") + "/chat/completions", data=raw,
                                            headers=headers, method="POST")
                with urllib.request.urlopen(rq, timeout=self.a.timeout) as resp:
                    status, rb = resp.status, resp.read()
            except urllib.error.HTTPError as e:
                status, rb = e.code, e.read()
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                status, rb = None, type(e).__name__.encode()
            latency = time.time() - t0
            if status is None or status in RETRY_STATUS:
                transport.append({"attempt": attempts, "status": status, "error": rb[:80].decode("utf-8", "replace")
                                  if status is None else None, "latency_s": round(latency, 2)})
                if attempts >= self.a.max_attempts:
                    self.log(f"{tid} transport-failed after {attempts} attempts (not written; rerun resumes)")
                    return {"tid": tid, "status": "transport-failed"}
                time.sleep(min(60, 2 ** attempts))
                continue
            break
        rec = {"schema": SCHEMA, "turn_id": tid, "case": turn["case"], "turn": turn["turn"],
               "binding": self.binding(), "model_meta": self.meta, "prompt_sha256": prompt_hash,
               "request_sha256": req_hash, "request_bytes": len(raw), "n_images": len(turn["images"]),
               "image_sha256": [it["sha256"] for it in turn["images"]],
               "http_status": status, "attempts": attempts, "transport_failures": transport,
               "latency_s": round(latency, 3), "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        try:
            r = json.loads(rb)
        except ValueError:
            r = None
        if status == 200 and isinstance(r, dict) and r.get("choices"):
            ch = r["choices"][0]
            msg = ch.get("message") or {}
            rec.update(outcome="answer", answer=msg.get("content"),
                       reasoning=msg.get("reasoning_content") or msg.get("reasoning"),
                       finish_reason=ch.get("finish_reason"), usage=r.get("usage"),
                       response_id=r.get("id"), response_model=r.get("model"),
                       system_fingerprint=r.get("system_fingerprint"))
        else:
            rec.update(outcome="server-refused", error_body=(rb[:2000].decode("utf-8", "replace")))
        self.write(tid, rec)
        u = rec.get("usage") or {}
        self.log(f"{tid} {rec['outcome']} http={status} finish={rec.get('finish_reason')} "
                 f"in={u.get('prompt_tokens')} out={u.get('completion_tokens')} {latency:.1f}s")
        return {"tid": tid, "status": rec["outcome"]}

    def write(self, tid: str, rec: dict) -> None:
        p = self.out / f"{tid}.json"
        tmp = p.with_name("." + p.name + ".part")
        tmp.write_text(json.dumps(rec, indent=1, ensure_ascii=False) + "\n")
        os.replace(tmp, p)

    def log(self, s: str) -> None:
        with self.lock:
            print(time.strftime("%H:%M:%S"), s, flush=True)

    def run(self) -> int:
        self.out.mkdir(parents=True, exist_ok=True)
        ids = self.turn_ids()
        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with ThreadPoolExecutor(max_workers=self.a.concurrency) as ex:
            results = list(ex.map(self.one, ids))   # submitted in canonical order
        failed = [r["tid"] for r in results if r["status"] == "transport-failed"]
        write_manifest(self.out, self.binding(), self.meta, extra={
            "started_at": started, "concurrency": self.a.concurrency, "endpoint_kind": self.a.endpoint_kind,
            "requested_turns": len(ids), "transport_failed": failed})
        self.log(f"done: {len(ids) - len(failed)}/{len(ids)} recorded, {len(failed)} transport-failed")
        return 1 if failed else 0


def write_manifest(out: Path, binding: dict, meta: dict, extra: dict) -> dict:
    files, outcomes, finishes, tok_in, tok_out = {}, {}, {}, 0, 0
    for p in sorted(out.glob("K*-*.json")):
        b = p.read_bytes()
        r = json.loads(b)
        files[p.name] = hs(b)
        outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
        fr = str(r.get("finish_reason"))
        finishes[fr] = finishes.get(fr, 0) + 1
        u = r.get("usage") or {}
        tok_in += u.get("prompt_tokens") or 0
        tok_out += u.get("completion_tokens") or 0
    man = {"schema": RUN_SCHEMA, "binding": binding, "model_meta": meta, "system_prompt": SYSTEM_PROMPT,
           "records": len(files), "outcomes": outcomes, "finish_reasons": finishes,
           "prompt_tokens": tok_in, "completion_tokens": tok_out, "files": files,
           "written_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **extra}
    (out / "run-manifest.json").write_text(json.dumps(man, indent=1, ensure_ascii=False) + "\n")
    return man


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bundle", required=True, help="stills dir: stills-manifest.json + blobs/")
    ap.add_argument("--pin", required=True, help="'dev', 'test' or the sha256 of stills-manifest.json")
    ap.add_argument("--endpoint", required=True, help="OpenAI-compatible base URL, e.g. http://127.0.0.1:8000/v1")
    ap.add_argument("--model", required=True, help="model name sent in the request")
    ap.add_argument("--out", required=True, help="output dir, e.g. outputs/<model-slug>")
    ap.add_argument("--model-meta", help="JSON file: model id, weights revision, serving command, engine version")
    ap.add_argument("--sampling", default='{"temperature": 0, "max_tokens": 16384}')
    ap.add_argument("--extra-body", default="", help="JSON merged into the body, e.g. chat_template_kwargs")
    ap.add_argument("--api-key-env", default="", help="name of the env var holding the API key (never written)")
    ap.add_argument("--endpoint-kind", default="self-hosted", choices=["self-hosted", "api", "mock"])
    ap.add_argument("--concurrency", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=1800)
    ap.add_argument("--max-attempts", type=int, default=6)
    ap.add_argument("--turns", default="", help="comma list of turn ids (dry runs only)")
    return Examiner(ap.parse_args(argv)).run()


if __name__ == "__main__":
    sys.exit(main())
