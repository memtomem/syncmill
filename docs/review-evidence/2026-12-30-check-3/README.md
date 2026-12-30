# `syncmill check`: third sealed test, 2026-12-30

After the [second test](../2026-12-30-check/README.md) the checker got optional
dependencies and two type checkers, a second look at what the first hunters missed, and
a lower cut-off (`hold_at` 20 instead of 35). This is what it did on 33 releases nobody
involved had seen. Read the limits before quoting a number.

## Set-up

- **Checker:** commit `96eca94`, `[check] max_tasks = 4`, everything else at its default. Tuned
  on the 92 releases of the first two tests.
- **13 bad releases** (a later release fixed something NEW broke, confirmed by a script
  that is right on OLD, wrong on NEW and right on FIX) and **20 with no known problem**.
  Both groups share one date window and similar change sizes, so neither gives the
  answer away. The aim was 26 bad releases; the builder ran out of confirmed ones.
- Another agent built the set. Answers were encrypted until every report was final
  (SHA-256 of the answers `3538ca09...`, of the list of report digests `64a2c1e5...`).
- Claude agents did the work through `--tasks-only` and `check finish`, a separate one for
  each step. No report had to be repeated.

## Result

| Measure, declared in advance | Result | Goal |
|---|---|---|
| Bad release stopped, known bug among the breaks | 10 of 13 (77 %) | 90 % |
| Release with no known problem let through | 19 of 20 (95 %) | 95 % |
| Reported breaks both sceptical reviewers called real | 21 of 25 (84 %) | 80 % |

Two of three goals were reached.

- The known bug is in the report for **13 of 13**: 10 as a break, 3 as an open
  difference. Two graders working apart agreed on all 13.
- The one release stopped without a known problem has a break both reviewers called real.
- On the same reports, round two's cut-off (35) would have stopped 7 of 13, 6 of them for
  the known bug, and let 20 of 20 through. Round one's rule: 7 of 13 and 15 of 20.
- For 12 of the 25 breaks the newest release behaves like OLD again.

## What it shows

- **The lower cut-off is what helped.** All 13 known bugs were found by the first
  hunters. The second look found none that they had missed; it gave 4 of the 25 breaks,
  3 of them called real by both reviewers. On the open releases it had found 5 of 11
  bugs that two rounds had missed, so it may matter more on harder sets.
- **This set was easier to search than the second one**, where 8 of 26 bugs were never
  found. The builder says bugs that are easy to spot may be over-represented. Do not
  read the step from 7 of 26 to 10 of 13 as the size of the improvement.
- Two of the three bugs that got through were judged severity 0, which means "nobody
  would notice", and so never reached the forecast.

## The 13 known bugs

| Package | Old to new | Where the known bug was |
|---|---|---|
| extract-msg | 0.57.1 to 0.58.0 | break |
| reportlab | 5.0.1 to 5.1.0 | open difference |
| aioprecioscarburantes | 0.5.0 to 0.6.0 | break |
| cibuildwheel | 4.3.3 to 4.3.4 | open difference |
| stcal | 1.21.0 to 1.22.0 | break |
| pypdfium2 | 5.15.0 to 5.15.1 | break |
| pyinfra | 3.11.1 to 3.11.2 | break |
| pypdf | 6.21.1 to 6.21.2 | break |
| pyshp | 3.1.8 to 3.1.9 | break |
| pipdeptree | 4.2.10 to 4.2.11 | break |
| particle | 1.0.1 to 1.1.0 | break |
| flake8-bugbear | 26.11.9 to 26.11.16 | open difference |
| django-codenerix | 6.2.0 to 6.3.0 | break |

## Limits

- 13 bad releases: one more or less moves the first number by 8 points. The 95 % interval
  for 10 of 13 is about 46 % to 95 %.
- One run per release, one vendor's agents, no baseline.
- "No known problem" means no report was found, not that there is none.
- One release (clickhouse-connect-core) ended as "not finished" because it was too large
  to scan in time. It counts as let through.
- A reviewer saw a hunter's notes for one of the 25 breaks by accident.
- This set is now known and cannot serve as a sealed test again.
