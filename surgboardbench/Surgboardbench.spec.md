# Benchmark code

The four programs of the benchmark: the runner (run.py), the grader (grade.py), the scorer (score.py) and the renderer that picks video stills (render.py).

## entrances
- grader reply: one reply from the grading model is parsed into marks for one answer
  handler: parse in surgboardbench/grade.py
  trust: grader reply
- bundle: the stills manifest is read and checked against its pinned hash before any question is asked
  handler: load_bundle in surgboardbench/run.py
  trust: bundle
- run record: a saved answer is read back when a run or a grading resumes
  handler: Grader in surgboardbench/grade.py
  trust: run record

## invariants
- met needs a verbatim quote: A criterion is marked met only when the grader's quote for it appears word for word in the answer.
  over: a reply whose quote for a met criterion changes one word of the answer
  via: test_parse_requires_verbatim_quotes
  because: a mark with no words of the answer behind it cannot be audited, and a grader that invents a quote would hand out credit the answer never earned
  crossing: grader reply -> grades
  entrances: grader reply
  refuted: dropped the check that the quote's words are in the answer, then the check that the reply marks exactly the rubric's criteria -> test_parse_requires_verbatim_quotes went red each time (2026-12-05)
  kinds: none
- no credit stops the grading: A grader that answers 402 stops the run after that one call.
  over: a grader endpoint that answers every request with 402
  via: test_402_stops_without_further_calls
  because: every further call after the credit is gone fails the same way, and retrying turns one refusal into hundreds of failed paid requests
  refuted: stopped treating 402 as the end of the run -> test_402_stops_without_further_calls went red (2026-12-05)
  kinds: none
- a changed answer is graded again: A saved grade is reused only when the answer, the rubric and the grader are the ones it was made with.
  over: the same stage regraded after its answer changed, then its rubric, then the grading model
  via: test_resume_regrades_changed_answer_or_rubric
  because: a reused grade for a different answer or rubric puts a mark on the leaderboard that nobody gave to that answer
  crossing: run record -> grades
  entrances: run record
  refuted: dropped the prompt hash comparison, then the grader comparison -> test_resume_regrades_changed_answer_or_rubric went red each time (2026-12-05)
  kinds: none
- one failed item stops the run: A grade made with another grader prompt stops the whole grading run before any further grader call.
  over: a run whose first stage in grading order carries a grade made with another prompt
  via: test_prompt_mismatch_in_a_worker_stops_the_run
  because: a paid run that carries on past a failed item spends the rest of its budget on grades that will be thrown away
  refuted: dropped the refusal of a grade made with another prompt, then the stop flag set when an item fails -> test_prompt_mismatch_in_a_worker_stops_the_run went red each time (2026-12-05)
  kinds: none
- an incomplete run is not collected: Grades are collected only for a run whose every stage has been graded.
  over: a run with no graded stage
  via: test_collect_refuses_incomplete_run
  because: a grades file with stages missing would be scored as if the model had been graded on all of them
  refuted: dropped the refusal of a run with ungraded stages -> test_collect_refuses_incomplete_run went red (2026-12-05)
  kinds: none
- run names are distinct: Two run folders with the same name are refused.
  over: two folders named alike under different parents
  via: test_duplicate_run_names_refused
  because: the folder name becomes the model name, so two alike would write over each other's grades
  kinds: none
- a missing grade is refused: A case is scored only when every one of its twelve criteria has a mark.
  over: a case with one criterion removed
  via: test_missing_grade_rejected
  because: a criterion with no mark would count as not met and lower a model's score for something the grader never judged
  refuted: dropped the refusal of a stage with a criterion missing -> test_missing_grade_rejected went red (2026-12-05)
  kinds: none
- the leaderboard reproduces: Scoring the published grades gives the published leaderboard, every score, interval and pairwise verdict.
  over: the grades and the leaderboard under results/
  via: test_leaderboard_reproduces_from_published_grades
  because: the leaderboard is what the paper and the dataset card quote, and it must be recomputable by anyone from the released grades
  refuted: changed the criterion weights, then the bootstrap seed -> test_leaderboard_reproduces_from_published_grades went red each time (2026-12-05)
  kinds: none
- a run stays with its bundle: A run is refused when the stills manifest does not match its pinned hash.
  over: a finished run asked again with a wrong pin
  via: test_run_and_resume
  because: answers asked from another edition of the questions would be mixed into one run and scored as one model
  crossing: bundle -> grades
  entrances: bundle
  kinds: none
- an unreadable saved record is refused: A saved record that cannot be read stops the run instead of being asked again.
  over: a saved record cut off mid-file
  via: test_run_and_resume
  because: asking again would silently replace an answer that was already paid for and may already have been graded
  refuted: treated an unreadable record as absent -> test_run_and_resume went red (2026-12-05)
  kinds: none
