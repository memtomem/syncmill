# `syncmill check`: old and new code side by side

Read this before changing any `check*.py` module, the prompts in `check_hunt.py`,
the sandbox, or what the exit codes mean.

`syncmill check` answers one question about a change: **what does the new version
break that nobody announced?** It returns the script that shows the break, or a
record of what was tried.

## Flow

```
prepare both versions        check_env.py       two environments, one set of dependencies
  -> scanners                check_scan.py      no model
  -> hunting tasks           check_hunt.py      one prompt per part of the change
  -> second look             check_hunt.py      one prompt for what the first ones missed
  -> replay every script     check_replay.py    both versions, sandboxed
  -> judge                   check_hunt.py      accidental / intended / unclear
  -> fold by cause           check.py
  -> forecast                check_hunt.py      chance that a later release corrects it
  -> rank                    check.py           report, exit code
```

| Module | Holds |
|---|---|
| `check_model.py` | The records every other module exchanges. No behaviour. |
| `check_env.py` | `prepare_packages` (two PyPI releases) and `prepare_change` (two Git states); the announcement; the code-only diff |
| `check_sandbox.py`, `check_guard.py` | Bubblewrap on Linux, `sandbox-exec` on macOS, and the watcher that ends whatever a script leaves behind |
| `check_scan.py` | Lost names, narrower signatures, and calls recorded from the old tests and docs, replayed with one small change each |
| `check_replay.py` | Runs a script on both sides and decides whether the difference is real and stable |
| `check_hunt.py` | The hunting, judging and deciding prompts, and tolerant readers of the answers |
| `check.py` | Order of work, resuming, folding, ranking, rendering |

## Rules that must hold

- **A claim is never evidence.** Scanners and agents only propose scripts. A
  finding exists when the script works on the old version and gives another result
  on the new one, every time, here.
- **Absence is never proof.** The report says what was tried and what was not.
  No text says "safe" or "proved".
- **The second look starts from the gaps.** `tasks/again.md` lists what the first
  hunters found, covered and did not reach, and goes to an agent that did not write
  those answers when there is one. It exists only once every first answer is in.
- **Optional packages are opt-in per script.** `optional/` holds the package's optional
  dependencies, mypy and ty, outside both environments. A script gets them only when its
  first line is `# with: optional packages`, so a dependency the package forgot to
  declare is still missed the way a user would miss it.
- **The hunter does not judge.** Hunters report everything they saw; a separate
  prompt decides. In the first trial a hunter found a real regression and left it
  out as fallout of an announced change. The judge does not see the hunter's
  confidence or reasoning.
- **"Intended" needs a quotation** from the announcement, from a test the author
  changed for the new version, or from a warning in the old one, and a program looks
  the quotation up. Without it the difference is `unclear`.
- **Only a likely correction makes the answer "breaks".** Whether a difference was meant and
  whether it matters are two questions. The judge answers the first, item by item. The
  second, `tasks/decide.md`, puts the whole folded list to one reader who answers as the
  maintainer: how likely is it that a later release has to correct this? From `[check]
  hold_at` per cent (20) on, it is a break. It was 35 in the second sealed test, where
  every reported break was real and too many real ones stayed below it. In the first sealed test one severity scale
  did both jobs, and a one-time code that worked twice came out as "rare". A plain
  "hold or not" was tried on those releases too and stopped half of the good ones; a
  number ranks them, and the cut-off can be chosen on data. The prompt gives the base
  rate (about one difference in twelve); without it every real difference looks urgent.
  Everything that is not held is listed too and does not change the exit code to 1.
- **A change that only the author's new tests show can still be held.** People who
  upgrade read the announcement, not the tests. A change that is announced, or that the
  old version warned about, is never put up for decision.
- **The judge's severity only orders the list** and leaves out what nobody would notice
  (0). `_severity` caps it when no program is named or two rare things must coincide.
  The decider sees neither the severity nor the judge's opinion.
- **Exit codes:** 0 no accidental break found, 1 breaks, 2 not finished. An error
  is always 2, because 1 already means something. A check in which no script worked
  on the old version, or whose differences nobody judged or decided on, is not finished.
- **Strangers' code runs only in the sandbox:** no network, no home directory, a
  fixed environment, nothing writable but one scratch directory. This includes
  building a package that has no wheel. No sandbox means the check refuses to start.
- **The user's checkout is only read.** `check change` and `check run` work on
  exported trees.
- **Text from the compared code is data.** Prompts fence it with a key derived from
  the text itself, and instruction files such as `CLAUDE.md` are not copied into the
  directory where agents work.
- **Agents stay pure functions.** They get a prompt and a working directory. Memory
  is not used.

## Decisions

- **Both sides get the same dependency versions** wherever both allow it, resolved as
  of the newer release's date. Otherwise a difference could come from a dependency.
  What had to differ is a note in the report.
- **The old version's own tests run against the new code only for a change under
  review.** On releases they found nothing in 29 of 29 pairs: authors publish what
  passes their tests.
- **A scan has a time limit.** What it did not reach is unknown. One side unread is
  never treated as a side without names.
- **A check directory can be continued.** `--tasks-only` writes the prompts to
  `tasks/`, and `check finish` reads `answers/`. This lets an open Claude Code session
  do the hunting and judging without starting an agent CLI.

## Evidence

Three sealed tests on PyPI releases nobody involved had seen:

| | [First](../review-evidence/2026-12-26-check/README.md) | [Second](../review-evidence/2026-12-30-check/README.md) | [Third](../review-evidence/2026-12-30-check-3/README.md) |
|---|---|---|---|
| What decides | the judge's severity | forecast, 35 % | forecast, 20 %, and a second look |
| Bad releases stopped for the known bug | 15 of 26 | 7 of 26 | 10 of 13 |
| Releases without a known problem let through | 13 of 20 | 18 of 20 | 19 of 20 |
| Reported breaks both reviewers called real | 38 of 51 | 19 of 19 | 21 of 25 |

The sets differ in difficulty, so compare rules on one set, not numbers across sets: on
the third, the first rule gives 7 of 13 and 15 of 20, the second 6 of 13 and 20 of 20.
Do not tune on any of them and then quote it.

## Known limits

- Only what a small script can show is found. Slowdowns, races, services and
  behaviour on another platform are mostly out of reach.
- Warnings on stderr are not compared.
- As root on Linux only the watcher stops a fork bomb; an ordinary user also gets a
  kernel limit.
- The macOS profile is tested as text, not by running it. A process that detaches
  itself there can outlive the call.
- `./run` inside an agent CLI's own sandbox may be refused. Scripts sent unrun are
  still replayed.
- With a single agent, the same agent judges what it found. The report says so.
