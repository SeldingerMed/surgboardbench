# Reserve capacity before chat requests

`dispatch` is an opt-in Python adapter for `run` and `grade`. The normal CLIs do
not install it. Use a dedicated process per contestant and phase. All workers
must use the same ledger directory on the same host. A direct CLI invocation,
a separate probe or another HTTP client bypasses the adapter.

## Provision once

Use a resolved, symlink-free path on a local POSIX filesystem with exclusive
directory `flock`, atomic same-directory replacement and durable file and directory sync. Keep the
parent private and stable. Do not use sync folders, network filesystems or
mounts with unverified locking or durability. The adapter checks lock exclusion,
syncs and reads back each commit. Its checksum detects accidental corruption,
not malicious edits, rollback or replacement of the directory.

Build one `dispatch.Window` with these required arguments:

- `start`, `stop`: positive integer Unix seconds, start inclusive, stop exclusive.
  Use a trusted clock and allow time to drain before the real deadline.
- `slots`: maximum distinct contestants. `models` is a tuple of `(wire_name,
  canonical_revision)` pairs. Verify the mapping externally and allow only one
  stable name per revision. `carry` is a tuple of canonical revisions from this
  roster already counted against the limit, including failed starts.
- `budget`, `flight`: remaining total and simultaneous liability limits, in one
  integer unit. Deduct other commitments and earlier charges before provisioning.
- `exam_url`, `grade_url`: exact HTTPS URLs ending in `/chat/completions`.
  Use a DNS name without an explicit port and path segments containing only
  ASCII letters, digits, underscores or hyphens. No query or fragment.
  `grader` is the fixed grader wire name.

Call `dispatch.create(directory, window)` once in the coordinator, **not** at
worker startup. The directory must not exist. Preserve the window arguments.
Opening a ledger with different limits, endpoints or identities fails on use.
If creation is interrupted, preserve the directory and any temporary files.
Do not recreate it or promote a temporary file. Verify initialization and
reconcile prior attempts before permitting any worker to start.

## Bind the transport before starting any workers

```python
from surgboardbench import dispatch, run

ledger = dispatch.Ledger(directory, window)
ledger.attach(run, "exam", canonical_revision, quote)
run.main(arguments)
```

Use `"smoke"` for the initial check. For grading, attach the `grade` module
with `"grade"` before invoking its grading routine. Verify the input run belongs
to that contestant: a blinded grader request cannot prove the mapping. The
adapter replaces only the module's `urllib` binding, not the process-wide
opener. It accepts the runners' non-streaming, temperature-zero JSON POSTs
with explicit `max_tokens`, inline PNG inputs, optional `reasoning.enabled`
for exams and JSON-object responses for grading. Additional sampling or
extra-body keys are rejected. It sends the original body bytes directly,
without redirects or proxy discovery.

Supply a trusted, offline `quote(phase, canonical_revision, url, raw_bytes)`.
Validate the exact request against approved model, route, price and input
bounds, including the actual image count and resolution, framing, output cap,
implicit reasoning, fees and any provider-side retries. Return a plain dict
with exactly `input`, `images`, `output`, `reasoning`, `other`: nonnegative
integer cost ceilings rounded up separately. Input and output must be positive,
as must images when present and explicitly enabled reasoning. Use an explicit
zero only for a verified absent charge. Raise on missing, stale or unbounded
pricing. The adapter checks the shape and sum, not the truth of the quote.

## Stop and reconcile

The first admitted attempt claims one slot per contestant. Every attempt
consumes its full quoted charge for the window, even on failure. Only a
recognized complete reply or HTTP 402/403 releases in-flight capacity, never
the total charge. `ledger.snapshot()["attempts"]` contains identifiers, hashes,
charges and pending flags, not bodies or headers. Treat the ledger as private.

A timeout, ambiguous HTTP response or interrupted write is a stop. Pending
attempts still count against both limits. The same contestant and message list
cannot be replayed while pending, even by switching from smoke to exam or
changing the grader cap. After a completed smoke the exam needs its own
reservation. Only a confirmed `length` cutoff on the grader's 16000-token
attempt permits a 32000-token retry. A second cutoff permits one final
32000-token attempt for those messages. Each retry and each
corrected prompt is charged separately. Other repeats are refused, even if two
items have identical messages. A credit stop or access refusal preserves HTTP
402/403 and blocks a repeat of that grading request for the window, even if
credit is restored. No timeout, 429 or 5xx transport retries are enabled.

A dispatch exception stops queued calls on that attachment. It cannot cancel
requests already sent or stop other processes. An exam 403 remains a recorded
refusal; the adapter does not stop subsequent turns for that status.

Stop all producers on a fault. Reconcile pending and completed attempts with
provider and local records before resuming. Do not edit, reset, relabel or
replay uncertain work. There is no automatic refund, rollover or cross-window
deduplication. Before a new window, drain workers, verify both sets of limits,
exclude unresolved work and account for carried contestants and liabilities.
If any of those checks fails, leave dispatch stopped.
