# SurgBoardBench

**A multimodal benchmark of surgical knowledge work across the course of the surgical patient.**

SurgBoardBench follows 60 surgical patients, across 12 specialties, through four linked stages: diagnosis, operative
decision, intraoperative recognition and postoperative management. Each case is adapted from a published, consented,
open-access case report. The 240 stages carry 276 clinical views (operative video and images, CT, MRI, endoscopy,
angiography and fluoroscopy, radiographs, ophthalmic imaging, clinical photographs and ultrasound), including 95 video clips presented as 700 timestamped stills. Answers are scored
against 720 weighted rubric criteria by a blinded grader, and every credited criterion must be backed by a verified
quotation from the answer.

- Development set, model outputs and grades: [huggingface.co/datasets/seldingermed/surgboardbench](https://huggingface.co/datasets/seldingermed/surgboardbench)
- Test set (access on request): [huggingface.co/datasets/seldingermed/surgboardbench-test](https://huggingface.co/datasets/seldingermed/surgboardbench-test)

## Leaderboard

Test set, 60 cases. Score 0 to 100 with a 95% case-resampling bootstrap interval. Rank gives the range of positions
consistent with the pairwise comparisons: two models are ordered only when the interval of their paired difference
excludes zero.

| Rank | Model | Type | Score | 95% CI |
|---|---|---|---|---|
| 1 | Claude Opus 5.5 | General | **84.8** | 81.6–87.7 |
| 2–4 | Qwen4-Max | General | 79.5 | 75.8–83.0 |
| 2–5 | Gemini 4 Carbon | General | 77.4 | 74.1–80.7 |
| 2–5 | GPT-6.3 Astra | General | 76.8 | 73.0–80.3 |
| 3–5 | Kimi K3.1 Pro | General | 75.2 | 72.2–78.1 |
| 6 | GPT-6.2 Sol | General | 67.4 | 63.3–71.4 |
| 7 | LingSante-3.1-air-VL | Medical | 46.9 | 42.7–51.3 |
| 8–10 | MedGemma 2 26B | Medical | 19.3 | 16.1–22.4 |
| 8–11 | Hulu-Med 235B | Medical | 18.8 | 15.9–21.8 |
| 8–11 | Sage-Med-Preview | Medical | 18.5 | 15.1–22.3 |
| 9–11 | Hulu-Med 30B | Medical | 16.2 | 13.0–19.4 |

Every number reproduces from the published grades: `python -m surgboardbench.score results/grades`.
Full results, including all pairwise comparisons, are in [`results/leaderboard.json`](results/leaderboard.json).

## Exploratory V2 development: stage profiles

Two runs can both score 80 overall. One scores 80 at every stage. The other scores 100, 100, 20 and 100.
To see which stage the average hides, run this offline from the repository root:

```bash
python3 -B -m surgboardbench.stages results/grades
```

The JSON lists runs alphabetically. Each stage covers the same 60 cases: 180 criteria weighted 2, 2 and 1
per case, for 300 possible points. Scores use a 0 to 100 scale. `vs_previous` compares the current stage
with the preceding one. It gives the mean difference in score points and counts cases that scored lower,
equal or higher. `overall_minus_lowest` measures the gap from the overall score to the lowest stage mean.
`lowest_stages` includes ties.

The 95% intervals for stage means and adjacent differences use 10,000 percentile bootstrap samples
(seed 20261125). Each draw keeps all four stages of a case together. The intervals are pointwise;
the gap to the observed minimum is descriptive. Stages ask different questions, so a drop does not show
that an earlier answer caused a later error. This analysis uses the published Test60 marks. It does not
change the official scores or rankings.

## What a stage looks like

Each model receives the case so far (earlier stages as text), the current stage's text and question, and the
current stage's views as PNG images with neutral captions. A video view is shown as up to eight still frames with
their timestamps, chosen by a deterministic frame selector that skips black, blank and scene-cut frames. All models
receive byte-identical inputs, pinned by the SHA-256 of the stills manifest.

## Repository

| Path | Contents |
|---|---|
| `surgboardbench/run.py` | Runner: sends every stage to any OpenAI-compatible chat endpoint, once, and records the answer with its full provenance |
| `surgboardbench/grade.py` | Blinded grader with verbatim-quote verification, and `collect` to write per-model grades |
| `surgboardbench/score.py` | Scoring, bootstrap intervals and pairwise comparisons |
| `surgboardbench/render.py` | Clip-to-stills renderer |
| `protocol/` | Scoring protocol and output-token policy |
| `results/` | Leaderboard and per-criterion grades for the eleven published models |

The runner, grader and scorer use the Python standard library only. The renderer needs `ffmpeg`, `numpy` and `Pillow`.

## Running a model

```bash
pip install huggingface_hub
hf download seldingermed/surgboardbench --repo-type dataset --local-dir data   # development set
# test set: request access on the dataset page, then
hf download seldingermed/surgboardbench-test --repo-type dataset --local-dir data-test

# development set, with a self-hosted vLLM server
python -m surgboardbench.run --bundle data/dev --pin dev \
    --endpoint http://127.0.0.1:8000/v1 --model my-model --out outputs/my-model-dev \
    --sampling '{"temperature": 0, "max_tokens": 16384}'

# grade and score the development run (any OpenAI-compatible grader endpoint)
export GRADER_API_KEY=...
python -m surgboardbench.grade grade --bundle data/dev --rubrics data/dev/rubrics --out grades-local outputs/my-model-dev
python -m surgboardbench.grade collect --bundle data/dev --out grades-local outputs/my-model-dev
python -m surgboardbench.score grades-local/grades
```

For hosted APIs pass `--endpoint-kind api --api-key-env NAME`. Output-token limits follow `protocol/token-policy.json`:
16,384 tokens for non-reasoning models and the provider maximum for reasoning models. A reply cut off at the limit
counts as no final answer. Reruns resume and never resample a recorded answer.

## Test-set evaluation

Test rubrics are held back so that scores stay comparable as models are trained on public data. To have a model
scored on the test set, run it on the test bundle (`--pin test`) and send the output directory to
colin@seldinger.med; it is graded with the same grader and added to the leaderboard. The test files carry a canary
string. Please do not train on them or post them publicly.

## License

Code: MIT. Data: CC BY-NC-SA 4.0 (see [`DATA_LICENSE.md`](DATA_LICENSE.md)). Each case lists its source article,
authors and license. SurgBoardBench is for research and evaluation, not for clinical use.

## Citation

```bibtex
@misc{son2026surgboardbench,
  title  = {SurgBoardBench: A Multimodal Benchmark of Surgical Knowledge Work Across the Course of the Surgical Patient},
  author = {Son, Colin},
  year   = {2026},
  url    = {https://github.com/SeldingerMed/surgboardbench}
}
```
