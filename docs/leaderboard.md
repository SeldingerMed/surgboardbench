# Stage a Test60 leaderboard update

Use `surgboardbench.release` to check a published leaderboard or add up to three runs offline. It rebuilds the old leaderboard from public marks before it scores the larger cohort. A successful run writes two matching sets of files for review. It never publishes them.

## Prepare the handoff

1. Pin the current commits of `SeldingerMed/surgboardbench` on GitHub and `seldingermed/surgboardbench` on Hugging Face. Compare the leaderboard and **every** grade file at both revisions, including the file lists and SHA-256 digests. Stop on disagreement. Reconcile any interrupted release before preparing another batch.
2. In the authorized private environment, verify each model identity and revision, aliases, eligibility, run configuration, frozen bundle and request hashes. Reproduce each prompt hash. Match each final answer to its grade using the answer, rubric and grader prompt hashes, blind map, grader identity and settings. Check refusals and missing answers separately. Resolve every audit and compare all marks and scores to the frozen run. Keep those records private.
3. Export only the approved grade projection for each new run. Check the projection against its source again after redaction. `grade collect` supplies five fields. Add `grader` only after confirming the actual grader and temperature from the private records. Never infer provenance from the marks. Keep answers, explanations, quotes, reasoning, raw responses and private metadata out of this handoff.
4. On verified storage, use a clean checkout and isolated, single-writer scratch space. Use real paths without symlinks. `results/` contains only `leaderboard.json` and `grades/`. Each grade directory must contain exactly the listed `<slug>.json` files, without sidecars. Put new grades in a separate directory. Leave it empty for a baseline check.

Each grade has exactly these fields:

- `schema`: `surgboardbench-grades/1`; `run`: the file stem.
- `grader_version`: `test60-grader/2`; `grader`: `deepseek/deepseek-v4-pro, temperature 0`.
- `no_final_answer_turns`: unique stage IDs such as `K16-1`. All three marks for each listed stage must be false.
- `criteria`: one Boolean per `case.stage.criterion` from `K16.1.1` through `K75.4.3` (60 cases, four stages, three criteria). Encode new grades as UTF-8 using Python `json.dumps(record, indent=1) + "\n"`.

## Pin the inputs

Prepare a separate `batch.json` with exactly five fields. Use lowercase hexadecimal for commit IDs (40 characters) and SHA-256 digests (64 characters). Hash file bytes, including the final newline.

| Field | Value |
| --- | --- |
| `github`, `hf` | Respective parent commit IDs |
| `leaderboard` | SHA-256 of the common published leaderboard |
| `grades` | Object mapping every published slug to its grade file SHA-256 |
| `additions` | Array of new entries, or `[]` for a baseline check |

Each entry contains only `slug`, `model`, `developer`, `type` (`General` or `Medical`) and `sha256` (the new grade file digest). Use lowercase ASCII letters and digits separated by single dots or hyphens for slugs. Display names use ASCII letters and digits with single spaces, dots, plus signs or hyphens between groups. Limit each label to 80 characters. Use distinct slugs and model names. Check aliases manually.

Have an independent reviewer verify the exact batch, including display text, against the pinned public files and private derivation. Obtain its SHA-256 from the signed review record, not from the incoming directory. The program checks integrity against that digest. It cannot authenticate the review or discover whether either parent has moved.

## Run and review

From the pinned checkout, supply the independently checked values and a nonexistent output directory outside the inputs. Its parent must already exist.

```sh
python3 -B -m surgboardbench.release results "$NEW_GRADES" "$BATCH" \
  --sha256 "$REVIEWED_SHA256" --github "$GITHUB_PARENT" --hf "$HF_PARENT" \
  --out "$FRESH_ROOT"
```

The command checks the scorer source digest and requires byte-for-byte reproduction of the previous leaderboard. It recalculates positions and comparisons. Filtering back to the original cohort must recover the same order, scores, intervals and pair decisions. The JSON position is a row number. The displayed rank range comes from the pairwise comparisons.

Use only a successful exit with the printed SHA-256 of `manifest.json`. On failure, quarantine any partial directory and start with a new one. Keep the manifest private. It binds the parents, batch and scorer to the exact paths and digests below. Only new grades appear in this update.

| Destination | Paths under the fresh root |
| --- | --- |
| GitHub | `github/results/leaderboard.json`, `github/results/grades/<slug>.json` |
| Hugging Face | `hf/leaderboard.json`, `hf/grades/<slug>.json` |

## Before a separate release

- Verify the inventory and each digest. In a disposable checkout, overlay only the listed GitHub files. Run `python3 -B -m surgboardbench.score results/grades` and compare every row and pair with the candidate. Update the README rank table, cards, charts and versioned code links separately. Inspect the rendered pages and images. Keep the original surgeon validation cohort fixed.
- Review any answer-only dataset exports separately against the frozen records and recompute their manifests after redaction. Check rights, attribution, secrets and leakage on the entire proposed change. Require independent signed review of the exact final bytes and release authorization. Never upload the staging directory wholesale.
- Recheck both parents. If either moved, reconcile and repeat the checks. Run `python3 -B -m unittest discover -s tests -v` with the updated table. Require passing repository CI and review on the exact proposed commit before merging. Use a parent-pinned dataset commit with an explicit path list.
- After publication, read both public heads anonymously. Check commit lineage against both reviewed parents, compare the served files with the approved hashes and verify roster, pairs, links and continued test access restrictions. If one side failed, reconcile that side against the reviewed release before proceeding.
