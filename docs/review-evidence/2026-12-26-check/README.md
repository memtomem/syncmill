# `syncmill check`: first sealed test, 2026-12-26

What `syncmill check package` found in 46 PyPI releases it had never seen. Read
the limits before quoting a number.

## Set-up

- **Checker:** commit `7fbceac`, frozen before the answers were opened. `[check]
  max_tasks = 4`; everything else at its default. Hunting and judging were done by
  Claude agents through `--tasks-only` and `check finish`, a separate agent for each.
- **26 bad releases** (NEW released 2026-10-15 to 2026-12-17): a later release fixed
  something NEW broke, confirmed by a script that is right on OLD, wrong on NEW and
  right on FIX. 25 independent causes.
- **20 releases with no known problem**, at least three weeks old.
- Another agent built the set. The answers were encrypted until every report was final
  (SHA-256 of the answers `666d19db...`, of the 46 reports `64f3cce4...`).

## Result

| Measure, declared in advance | Result | Goal |
|---|---|---|
| Bad release stopped, known bug among the breaks | 15 of 26 | 24 |
| Release with no known problem let through | 13 of 20 | 19 |

**Neither goal was reached.** More detail:

- The known bug is somewhere in the report in **22 of 26**: 13 as a break, 6 as a
  smaller break, 2 as an open difference, 1 called intended. Two graders working apart
  agreed on all 26.
- 20 of 26 bad releases were stopped, counting breaks other than the known one.
- 52 breaks were reported in all. For 15, the newest release behaves like the old
  version again. Two sceptical reviewers, who saw neither the group nor the later
  release, both called 38 of 51 real (one break was not reviewed; for one item a
  reviewer saw a later version by accident).
- Of the 7 releases stopped without a known problem, 4 contain a break both reviewers
  called real. The other 3 are false alarms.

## The 26 known bugs

| Package | Old to new | Where the known bug was |
|---|---|---|
| pip-licenses | 5.5.5 to 6.0.0 | break |
| pymdown-extensions | 12.3 to 13.0 | break |
| django-import-export | 4.4.2 to 4.4.3 | smaller break |
| pip-licenses | 5.5.5 to 6.0.1 | break |
| sqlalchemy | 2.1.6 to 2.1.7 | smaller break |
| pyotp | 2.11.1 to 2.11.2 | break |
| regex | 2026.9.29 to 2026.11.7 | break |
| pybase64 | 1.5.2 to 1.5.3 | break |
| turbohtml | 1.15.12 to 1.16.0 | **not found** |
| importlib-metadata | 9.0.1 to 9.1.0 | break |
| httpx2 | 2.16.0 to 2.16.1 | smaller break |
| jello | 1.6.1 to 2.0.0 | **not found** |
| watchdog | 6.0.0 to 7.0.0 | break |
| markdown | 3.11.3 to 3.11.4 | smaller break |
| django-allauth | 65.19.7 to 65.20.0 | smaller break |
| pg8000 | 1.31.6 to 1.31.7 | smaller break |
| panel-material-ui | 0.16.5 to 0.16.6 | called intended |
| flax | 0.12.10 to 0.12.11 | open difference |
| flask-security | 5.8.3 to 5.8.4 | break |
| reflex-base | 0.12.0 to 0.12.1 | **not found** |
| niquests | 3.21.3 to 3.21.4 | break |
| netcdf4 | 1.7.4 to 1.7.5 | break |
| flask-security | 5.9.2 to 5.9.3 | break |
| pyfakefs | 6.2.0 to 6.3.0 | break |
| cmdstanpy | 1.3.0 to 1.3.1 | open difference |
| progressbar2 | 4.6.0 to 4.7.0 | **not found** |

## What it shows

Finding works better than deciding. Six known bugs were judged too rare to stop a
release, among them a one-time code that could be used twice (django-allauth) and
type aliases that made imports fail (httpx2). Rarity is the wrong measure for
security, data loss and import failures. Lowering `fail_severity` to 1 does not solve
it: all 26 bad releases would be stopped, and 17 of the 20 others too.

## Limits

- One run per release, one vendor's agents. No baseline was run: neither a single
  agent reading the diff nor the published tools.
- "No known problem" means no report was found, not that there is none.
- The set favours packages that ship a readable changelog in their source archive.
- One agent did all hunting tasks of a release, which costs less than the default of
  one call per task. Roughly 200,000 to 400,000 tokens per release, judging included.
- One release (flax) needed three attempts to install. One was replayed too early and
  judged again from the hunter's final answers.
- Changes made to the checker after `7fbceac` (security and reliability fixes) are not
  covered by these numbers. This set is now known and cannot serve as a sealed test
  again.
