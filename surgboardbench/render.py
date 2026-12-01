"""SurgBoardBench renderer: one deterministic set of still frames per clip, shared by every model.

The benchmark gives no native video to any model. Each clip view of a turn becomes K = min(8, (16 - n_img) // n_clip)
PNG stills, so no turn carries more than 16 images. Still i (0-based) targets t = (i + 0.5) / K of the clip; a target
frame that is black, blank (flat) or adjacent to a scene cut is nudged to the nearest good frame (searched first inside
its own 1/K segment, then the whole clip), never reusing a frame. Requires ffmpeg/ffprobe, numpy and Pillow.

Usage: python -m surgboardbench.render CLIP.mp4 --k 8 --out DIR   (writes DIR/blobs/<sha256>.png and prints the selection)
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image

SCHEMA = "test60-stills/1"
MAX_IMAGES = 16          # per-request image cap shared by every examinee
MAX_K = 8
EDGE_CAP = 1024          # longest edge of a still, px (downscale only)
THUMB_W = 64             # analysis thumbnail width for frame-quality tests
BLACK_MEAN = 16.0        # gray mean below this AND std below BLACK_STD = black frame
BLACK_STD = 12.0         # (dark-background content such as echo sectors keeps std ~20 and is not black)
BLANK_STD = 6.0          # gray std below this = blank / flat frame
CUT_ABS = 25.0           # mean |diff| to the previous thumbnail above max(CUT_ABS, CUT_REL * median) = scene cut
CUT_REL = 4.0
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"
PARAMS = {"black_std": BLACK_STD, "max_images": MAX_IMAGES, "max_k": MAX_K, "edge_cap": EDGE_CAP, "thumb_w": THUMB_W,
          "black_mean": BLACK_MEAN, "blank_std": BLANK_STD, "cut_abs": CUT_ABS, "cut_rel": CUT_REL,
          "target": "(i+0.5)/K of duration", "png": "Pillow RGB, compress_level=9, no metadata"}


def hs(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def jb(obj) -> bytes:
    return (json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=False) + "\n").encode("utf-8")


def k_for(n_img: int, n_clip: int) -> int:
    if n_clip == 0:
        return 0
    k = min(MAX_K, (MAX_IMAGES - n_img) // n_clip)
    if k < 1:
        raise ValueError(f"no room for clip stills: {n_img} images + {n_clip} clips exceed the {MAX_IMAGES}-image cap")
    return k


def caption_image(n: int) -> str:
    return f"View {n}"


def caption_still(n: int, k: int, K: int, t: float, dur: float) -> str:
    return f"View {n} (video), still {k} of {K}, t = {t:.1f} s of {dur:.1f} s"


def tool_versions() -> dict:
    ff = subprocess.run([FFMPEG, "-version"], capture_output=True, text=True, check=True,
                        stdin=subprocess.DEVNULL).stdout.splitlines()[0]
    import PIL
    return {"ffmpeg": ff, "pillow": PIL.__version__, "numpy": np.__version__, "python": sys.version.split()[0]}


def probe(path: Path) -> dict:
    out = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height,duration,start_time:frame=best_effort_timestamp_time",
                          "-of", "json", str(path)], capture_output=True, text=True, check=True, timeout=300,
                         stdin=subprocess.DEVNULL).stdout
    d = json.loads(out)
    if not d.get("streams"):
        raise ValueError(f"{path.name}: no video stream")
    st = d["streams"][0]
    w, h = int(st["width"]), int(st["height"])
    start = float(st.get("start_time") or 0.0)
    if any("best_effort_timestamp_time" not in f for f in d.get("frames", [])):
        raise ValueError(f"{path.name}: frames without timestamps")
    times = [float(f["best_effort_timestamp_time"]) - start for f in d.get("frames", [])]
    dur = float(st["duration"]) if st.get("duration") not in (None, "N/A") else None
    if dur is None or dur <= 0:
        raise ValueError("clip without a positive stream duration")
    return {"w": w, "h": h, "times": times, "duration": dur}


def frames(path: Path, w: int, h: int):
    """Yield every decoded frame (passthrough timing, no drops/dups) as an HxWx3 uint8 array."""
    cmd = [FFMPEG, "-v", "error", "-nostdin", "-threads", "1", "-i", str(path), "-map", "0:v:0", "-fps_mode",
           "passthrough", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    n = w * h * 3
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
        while True:
            buf = p.stdout.read(n)
            if not buf:
                break
            if len(buf) != n:
                raise ValueError("short frame read")
            yield np.frombuffer(buf, np.uint8).reshape(h, w, 3)
        err = p.stderr.read()
        if p.wait() != 0:
            raise RuntimeError(f"ffmpeg decode failed: {err[:200]!r}")


def thumb(frame: np.ndarray) -> np.ndarray:
    g = (frame[..., 0].astype(np.int32) * 299 + frame[..., 1].astype(np.int32) * 587
         + frame[..., 2].astype(np.int32) * 114) // 1000
    s = max(1, frame.shape[1] // THUMB_W)
    return g[::s, ::s].astype(np.uint8)    # values 0..255; uint8 keeps a long clip's thumbs small (mean/std use float64)


def frame_quality(thumbs: list[np.ndarray]) -> dict:
    means = [float(t.mean()) for t in thumbs]
    stds = [float(t.std()) for t in thumbs]
    diffs = [0.0] + [float(np.abs(thumbs[j].astype(np.int16) - thumbs[j - 1]).mean()) for j in range(1, len(thumbs))]
    med = float(np.median(diffs[1:])) if len(diffs) > 1 else 0.0
    thr = max(CUT_ABS, CUT_REL * med)
    bad = set()
    for j in range(len(thumbs)):
        if (means[j] < BLACK_MEAN and stds[j] < BLACK_STD) or stds[j] < BLANK_STD:
            bad.add(j)
        if j >= 1 and diffs[j] > thr:      # cut between j-1 and j: both boundary frames are suspect
            bad.update((j - 1, j))
    return {"bad": bad, "means": means, "stds": stds, "cut_threshold": thr}


def select_frames(times: list[float], dur: float, K: int, bad: set[int]) -> list[dict]:
    n = len(times)
    if K > n:
        raise ValueError(f"clip has {n} frames, fewer than the {K} distinct stills requested")
    chosen, out = set(), []
    for i in range(K):
        target = (i + 0.5) / K * dur
        j0 = min(range(n), key=lambda j: (round(abs(times[j] - target), 9), j))  # exact ties -> earlier frame
        lo_t, hi_t = i / K * dur, (i + 1) / K * dur
        seg = [j for j in range(n) if lo_t <= times[j] < hi_t] or [j0]
        pick, how = None, "target"
        for scope, pool in (("segment", set(seg)), ("clip", set(range(n)))):
            for off in range(n):
                for j in ((j0,) if off == 0 else (j0 - off, j0 + off)):
                    if 0 <= j < n and j in pool and j not in bad and j not in chosen:
                        pick = j
                        break
                if pick is not None:
                    break
            if pick is not None:
                how = "target" if pick == j0 else f"nudged-{scope}"
                break
        if pick is None:   # no clean unused frame anywhere: keep the nearest unused frame and say so
            pick = next(j for off in range(n) for j in ((j0,) if off == 0 else (j0 - off, j0 + off))
                        if 0 <= j < n and j not in chosen)
            how = "unclean-fallback"
        chosen.add(pick)
        out.append({"i": i, "target_s": round(target, 4), "frame": pick, "t_s": round(times[pick], 4), "how": how})
    return out


def png_bytes(frame: np.ndarray) -> bytes:
    im = Image.fromarray(frame)
    w, h = im.size
    if max(w, h) > EDGE_CAP:
        s = EDGE_CAP / max(w, h)
        im = im.resize((max(1, round(w * s)), max(1, round(h * s))), Image.LANCZOS)
    bio = io.BytesIO()
    im.save(bio, format="PNG", compress_level=9)
    raw = bio.getvalue()
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG")
    return raw


def render_clip(path: Path, K: int, out: Path | None = None) -> tuple[list[dict], list, dict]:
    """Select and encode K stills. With out=None returns PNG bytes; with out set, writes each PNG to
    out/blobs/<sha256>.png and returns the sha256 strings instead (keeps the caller's memory small)."""
    pr = probe(path)
    thumbs = [thumb(f) for f in frames(path, pr["w"], pr["h"])]
    if len(thumbs) != len(pr["times"]) or not thumbs:
        raise ValueError("decoded frame count differs from probed frame count")
    q = frame_quality(thumbs)
    sel = select_frames(pr["times"], pr["duration"], K, q["bad"])
    want = {s["frame"]: None for s in sel}
    for j, f in enumerate(frames(path, pr["w"], pr["h"])):
        if j in want:
            raw = png_bytes(f)
            if out is None:
                want[j] = raw
            else:
                _put_blob(out, raw)
                want[j] = hs(raw)
    pngs = [want[s["frame"]] for s in sel]
    info = {"frames": len(thumbs), "duration_s": pr["duration"], "width": pr["w"], "height": pr["h"],
            "bad_frames": len(q["bad"]), "cut_threshold": round(q["cut_threshold"], 3)}
    return sel, pngs, info


def _put_blob(out: Path, raw: bytes) -> None:
    p = out / "blobs" / f"{hs(raw)}.png"
    if p.exists():
        if p.read_bytes() != raw:
            raise ValueError("blob collision")
        return
    tmp = p.with_name("." + p.name + ".part")
    tmp.write_bytes(raw)
    os.replace(tmp, p)


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Render K stills from one clip")
    ap.add_argument("clip"); ap.add_argument("--k", type=int, default=MAX_K); ap.add_argument("--out", required=True)
    ap.add_argument("--view", type=int, default=1, help="view number used in the still captions")
    a = ap.parse_args(argv)
    (Path(a.out) / "blobs").mkdir(parents=True, exist_ok=True)
    sel, shas, info = render_clip(Path(a.clip), a.k, Path(a.out))
    for s, sha in zip(sel, shas):
        s["sha256"] = sha
        s["caption"] = caption_still(a.view, s["i"] + 1, a.k, s["t_s"], info["duration_s"])
    print(json.dumps({"clip": info, "stills": sel}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
