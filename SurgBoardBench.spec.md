# SurgBoardBench

An oral-board style benchmark of surgical reasoning over images and video stills: a runner that asks each model the staged questions, a grader that marks each answer against a rubric, and a scorer that turns the marks into a leaderboard.

## trust levels
- bundle (outside): the downloaded stills manifest and image files a run is asked from
- grader reply (outside): what the grading model sends back for one answer
- run record (outside): a contestant's saved answer for one stage, as read from disk
- grades: the per-criterion marks the grader's replies were accepted into
- leaderboard: scores, intervals and pairwise verdicts computed from the grades

## invariants
