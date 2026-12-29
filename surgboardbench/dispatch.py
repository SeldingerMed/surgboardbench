"""Optional, single-host dispatch control for urllib chat runners. See docs/dispatch.md."""
import base64
import fcntl
import hashlib
import http.client
import io
import json
import math
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event
from time import time
from types import SimpleNamespace
from urllib.parse import urlsplit


class Refused(RuntimeError):
    """A stop, not a retryable transport failure."""


def _require(condition, reason):
    if not condition:
        raise Refused(reason)


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class Window:
    start: int
    stop: int
    slots: int
    budget: int
    flight: int
    models: tuple  # (wire name, canonical revision) pairs
    carry: tuple   # canonical revisions already attempted
    exam_url: str
    grade_url: str
    grader: str

    def __post_init__(self):
        _require(all(type(x) is int and x > 0 for x in (
            self.start, self.stop, self.slots, self.budget, self.flight))
            and self.start < self.stop and self.flight <= self.budget, "invalid limits")
        for url in (self.exam_url, self.grade_url):
            _require(type(url) is str and re.fullmatch(
                r"https://[A-Za-z0-9.-]+(?:/[A-Za-z0-9_-]+)*/chat/completions", url), "invalid URL")
        _require(type(self.models) is tuple and self.models and type(self.carry) is tuple
                 and all(type(p) is tuple and len(p) == 2 for p in self.models), "invalid roster")
        names, ids = zip(*self.models)
        for group in (names, ids, self.carry, (self.grader,)):
            _require(all(type(s) is str and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._@:/+-]*", s)
                         for s in group) and len(set(s.lower() for s in group)) == len(group),
                     "invalid or duplicate identity")
        _require(set(self.carry) <= set(ids) and len(self.carry) <= self.slots, "invalid carry-in")

    def check_time(self):
        _require(self.start <= time() < self.stop, "outside dispatch window")


def _unique(pairs):
    obj = dict(pairs)
    _require(len(pairs) == len(obj), "duplicate JSON key")
    return obj


def _validate(request, timeout, grading):
    _require(type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0
             and request.get_method() == "POST" and type(request.data) is bytes, "invalid request")
    headers = {k.lower(): v for k, v in request.header_items()}
    _require(headers.keys() <= {"content-type", "authorization"}
             and headers.get("content-type") == "application/json", "unexpected headers")
    body = json.loads(request.data.decode("utf-8"), object_pairs_hook=_unique)
    _require(type(body) is dict, "invalid request body")
    keys = {"model", "messages", "temperature", "max_tokens"}
    if grading:
        keys.add("response_format")
        _require(body.get("response_format") == {"type": "json_object"}, "invalid grader format")
    elif "reasoning" in body:
        keys.add("reasoning")
        flag = body["reasoning"]
        _require(type(flag) is dict and set(flag) == {"enabled"} and type(flag["enabled"]) is bool,
                 "invalid reasoning setting")
    _require(set(body) == keys and type(body["temperature"]) in (int, float)
             and body["temperature"] == 0 and type(body["max_tokens"]) is int
             and body["max_tokens"] > 0, "unsupported parameters")
    messages = body["messages"]
    _require(type(messages) is list and messages, "missing messages")
    images = False
    for msg in messages:
        _require(type(msg) is dict and set(msg) == {"role", "content"}
                 and msg["role"] in ("user", "system", "assistant"), "invalid message")
        content = msg["content"]
        if type(content) is str:
            _require(content.strip(), "empty content")
            continue
        if grading or type(content) is not list or not content:
            raise Refused("invalid content")
        for part in content:
            _require(type(part) is dict and part.get("type") in ("text", "image_url"),
                     "invalid message part")
            if part["type"] == "text":
                _require(set(part) == {"type", "text"} and type(part["text"]) is str
                         and part["text"].strip(), "invalid message text")
                continue
            image = part.get("image_url")
            _require(set(part) == {"type", "image_url"} and type(image) is dict
                     and set(image) == {"url"} and type(image["url"]) is str, "invalid message image")
            url = image["url"]
            _require(url.startswith("data:image/png;base64,"), "invalid image URL")
            try:
                data = base64.b64decode(url.split(",", 1)[1], validate=True)
            except ValueError as exc:
                raise Refused("invalid image encoding") from exc
            _require(data.startswith(b"\x89PNG\r\n\x1a\n"), "invalid image signature")
            images = True
    return body, images


def _units(costs, images, reasoning):
    _require(type(costs) is dict and set(costs) == {"input", "images", "output", "reasoning", "other"}
             and all(type(v) is int and v >= 0 for v in costs.values())
             and costs["input"] and costs["output"] and (not images or costs["images"])
             and (not reasoning or costs["reasoning"]), "missing or invalid upper bound")
    return sum(costs.values())


@contextmanager
def _locked(path):
    # Lock the permanent directory, never the inode replaced by a commit.
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        probe = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise Refused("no exclusive lock")
        finally:
            os.close(probe)
        yield fd
    finally:
        os.close(fd)


def _commit(path, fd, state):
    data = _encode([_sha(_encode(state)), state])
    with tempfile.NamedTemporaryFile(dir=path, delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
        if sys.platform == "darwin":
            fcntl.fcntl(f, fcntl.F_FULLFSYNC)
    os.replace(f.name, path / "state")
    os.fsync(fd)
    _require((path / "state").read_bytes() == data, "commit mismatch")


def create(path, window):
    """Provision once. Opening an existing ledger must never create or reset it."""
    ledger = Ledger(path, window)
    ledger.path.mkdir(mode=0o700)
    with _locked(ledger.path) as fd:
        _commit(ledger.path, fd, {"policy": ledger.policy, "attempts": []})
        parent = os.open(ledger.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    return ledger


@dataclass(frozen=True)
class Ledger:
    path: Path
    window: Window

    def __post_init__(self):
        path = Path(self.path).absolute()
        _require(path.resolve() == path and type(self.window) is Window, "invalid ledger binding")
        object.__setattr__(self, "path", path)

    @property
    def policy(self):
        return _sha(_encode([1, asdict(self.window)]))

    def _read(self):
        path = self.path / "state"
        _require(path.resolve() == path and path.is_file(), "invalid state path")
        data = path.read_bytes()
        checksum, state = json.loads(data)
        _require(data == _encode([checksum, state]) and checksum == _sha(_encode(state))
                 and state["policy"] == self.policy, "ledger corruption or policy mismatch")
        return state

    def snapshot(self):
        with _locked(self.path):
            return self._read()

    def _reserve(self, attempt):
        with _locked(self.path) as fd:
            state = self._read()
            self.window.check_time()
            rows = state["attempts"]
            identities = set(self.window.carry) | {r["identity"] for r in rows}
            identities.add(attempt["identity"])
            _require(len(identities) <= self.window.slots, "no contestant slot")
            prior = [r for r in rows if r["operation"] == attempt["operation"]]
            if prior:
                last = prior[-1]
                _require(not last["pending"], "pending request; reconcile before proceeding")
                after_smoke = last["phase"] == "smoke" and attempt["phase"] == "exam"
                retry = (attempt["phase"] == "grade" and attempt["cap"] == 32000
                         and [r["cap"] for r in prior] in ([16000], [16000, 32000])
                         and all(r["phase"] == "grade" and r["cutoff"] for r in prior))
                _require(after_smoke or retry, "duplicate request")
            rows.append(attempt)
            _require(sum(r["units"] for r in rows) <= self.window.budget, "budget exhausted")
            _require(sum(r["units"] for r in rows if r["pending"]) <= self.window.flight,
                     "in-flight limit")
            _commit(self.path, fd, state)
            return len(rows) - 1

    def _received(self, index, attempt, cutoff):
        with _locked(self.path) as fd:
            state = self._read()
            row = state["attempts"][index]
            _require(row == attempt, "reservation mismatch")
            row["cutoff"] = cutoff
            row["pending"] = False  # Never reduce the total charge, even after success.
            _commit(self.path, fd, state)

    def attach(self, module, phase, identity, quote):
        """Bind only this module, before starting workers in a dedicated process."""
        _require(module.urllib is urllib, "transport already replaced")

        stopped = Event()

        def send(request, *, timeout):
            _require(not stopped.is_set(), "dispatch stopped")
            try:
                result = self._send(request, timeout, phase, identity, quote, stopped)
            except BaseException as exc:
                stopped.set()  # The executor may still have many turns queued.
                if isinstance(exc, Refused) or not isinstance(exc, Exception):
                    raise
                # Never let runners retry a storage fault or lost response.
                raise Refused("dispatch stopped; check request and ledger") from exc
            if isinstance(result, urllib.error.HTTPError):
                if result.code == 402 or phase == "grade":
                    stopped.set()
                raise result
            return result

        module.urllib = SimpleNamespace(error=urllib.error, request=SimpleNamespace(
            Request=urllib.request.Request, urlopen=send))

    def _send(self, request, timeout, phase, identity, quote, stopped):
        raw, url = request.data, request.full_url
        body, images = _validate(request, timeout, phase == "grade")
        w = self.window
        _require(identity in dict(w.models).values(), "unknown contestant")
        if phase == "grade":
            _require(body["model"] == w.grader and url == w.grade_url, "wrong grader")
        else:
            _require(phase in ("exam", "smoke") and url == w.exam_url
                     and dict(w.models).get(body["model"]) == identity, "wrong contestant")
        costs = quote(phase, identity, url, raw)
        units = _units(costs, images, body.get("reasoning", {}).get("enabled"))
        # Bind retries to the prompt, even across smoke/exam and cap changes.
        grading = phase == "grade"
        operation = _sha(_encode([identity, grading, body["messages"]]))
        attempt = dict(phase=phase, identity=identity, sha256=_sha(raw), units=units,
                       pending=True, operation=operation, cap=body["max_tokens"])
        index = self._reserve(attempt)
        w.check_time()
        _require(not stopped.is_set(), "dispatch stopped")
        response = _post(url, raw, dict(request.header_items()), timeout, w, stopped)
        cutoff = not isinstance(response, urllib.error.HTTPError) and response.cutoff
        self._received(index, attempt, cutoff)
        return response


class _Reply(io.BytesIO):
    status = 200
    cutoff = False


def _post(url, raw, headers, timeout, window, stopped):
    """One POST, no redirect, proxy, reconnect or response streaming."""
    target = urlsplit(url)
    conn = http.client.HTTPSConnection(target.hostname, target.port, timeout=timeout)
    try:
        conn.connect()
        window.check_time()
        _require(not stopped.is_set(), "dispatch stopped")
        conn.request("POST", target.path, raw, headers)
        with conn.getresponse() as response:
            data = response.read()
            if response.status in (402, 403):
                # Keep credit stops and deterministic refusals visible to the runner.
                return urllib.error.HTTPError(url, response.status, "refused", {}, io.BytesIO(data))
            _require(response.status == 200, "HTTP %d; reservation retained" % response.status)
            result = json.loads(data, object_pairs_hook=_unique)
            choices = result.get("choices") if type(result) is dict else None
            if type(choices) is not list or len(choices) != 1 or type(choices[0]) is not dict:
                raise Refused("ambiguous response")
            reason, message = choices[0].get("finish_reason"), choices[0].get("message")
            _require(reason in ("stop", "length", "content_filter") and type(message) is dict,
                     "ambiguous response")
            content = message.get("content")
            if reason == "length":
                _require(content is None or type(content) is str, "invalid cutoff")
            else:
                _require(type(content) is str and content.strip(), "incomplete response")
            reply = _Reply(data)
            reply.cutoff = reason == "length"
            return reply
    finally:
        conn.close()
