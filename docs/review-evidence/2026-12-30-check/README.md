# `syncmill check`: second sealed test, 2026-12-30

After the [first test](../2026-12-26-check/README.md) the last step was replaced: the
judge now only says whether a difference was meant, and a forecast says how likely a
later release has to correct it. This is what the new version did on 46 releases nobody
involved had seen. Read the limits before quoting a number.

## Set-up

- **Checker:** commit `4a5add5`, `[check] max_tasks = 4`, `hold_at = 35`. The prompts
  and the cut-off were tuned on the 46 releases of the first test only.
- **26 bad releases** (NEW released 2026-10-16 to 2026-12-23): a later release fixed
  something NEW broke, confirmed by a script that is right on OLD, wrong on NEW and
  right on FIX. **20 releases with no known problem** (2026-10-15 to 2026-12-01).
- Another agent built the set. Answers were encrypted until every report was final
  (SHA-256 of the answers `12891e02...`, of the list of report digests `8f8ccbe8...`,
  of the protocol before the run `3cc2df73...`).
- Hunting, judging and forecasting were done by Claude agents through `--tasks-only`
  and `check finish`, a separate agent for each step.

## Result

| Measure, declared in advance | Result | Goal |
|---|---|---|
| Bad release stopped, known bug among the breaks or smaller breaks | 7 of 26 | 24 |
| Release with no known problem let through | 18 of 20 | 19 |

**Neither goal was reached.** The new step makes the checker quiet and right, not
complete:

- **All 19 reported breaks are real** to both sceptical reviewers, who worked apart. In
  the first test it was 38 of 51. The 2 releases stopped without a known problem have
  real breaks too, so there was no false alarm.
- The old rule (accidental, severity 2 or more), applied to the same findings, would
  have stopped 13 bad releases for the known bug and let 7 of the 20 others through.
- 8 of 26 bad releases were stopped for any reason. The known bug is somewhere in the
  report in 18 of 26: 7 as a break, 6 as a smaller break, 2 as an open difference, 3
  called intended. Two graders working apart agreed on all 26.
- For 5 of the 7 bugs caught, a replay on the newest release behaves like OLD again;
  for the other 2 the graders matched cause and symptom.
- Without the 8 bad releases newer than 1 December, which their date could have given
  away: 5 of 18.

## Other cut-offs

`hold_at` moves the balance. Stopped means for any break. The first set was used for
tuning, so only the right-hand column is a test, and of those only 35 and 15 were
declared in advance.

| `hold_at` | First set: bad stopped / others let through | This set: bad stopped / others let through |
|---|---|---|
| 15 | 24 of 26 / 9 of 20 | 16 of 26 / 12 of 20 |
| 20 | 22 / 13 | 16 / 17 |
| 25 | 20 / 14 | 12 / 18 |
| 35 (default) | 17 / 19 | 8 / 18 |
| 50 | 8 / 19 | 6 / 19 |

## The 26 known bugs

| Package | Old to new | Where the known bug was |
|---|---|---|
| plone-app-querystring | 3.0.0 to 3.1.0 | smaller break |
| pydantic-zarr | 0.10.0 to 0.11.0 | smaller break |
| sphinx-autodoc-typehints | 3.14.0 to 3.15.0 | smaller break |
| jc | 1.26.3 to 1.27.0 | **not found** |
| sip | 6.17.3 to 6.17.4 | smaller break |
| camel-converter | 6.0.0 to 6.0.1 | open difference |
| mujoco | 3.17.0 to 4.0.0 | **not found** |
| selectolax | 1.0.0 to 1.0.1 | smaller break |
| clearml | 2.3.0 to 2.4.0 | **not found** |
| solara-ui | 1.66.3 to 1.66.4 | **not found** |
| tox | 4.67.4 to 4.67.5 | break |
| configargparse | 1.9.0 to 1.10.0 | smaller break |
| pyicloud | 2026.12.0 to 2026.12.1 | called intended |
| virtualenv | 21.14.8 to 21.14.9 | open difference |
| urllib3-future | 2.25.902 to 2.25.903 | break |
| hypothesis | 6.170.0 to 6.170.1 | break |
| wtforms | 3.2.2 to 3.3.0 | break |
| pandas | 3.0.6 to 3.1.0 | **not found** |
| pylsqpack | 1.0.0 to 1.1.0 | called intended |
| pex | 2.107.3 to 2.107.4 | **not found** |
| cmd2 | 4.4.3 to 4.4.4 | **not found** |
| scipy-stubs | 1.18.1.1 to 1.18.1.2 | **not found** |
| parsedatetime | 2.6.1 to 2.7 | break |
| zarr-metadata | 0.5.0 to 0.6.0 | called intended |
| bluetooth-auto-recovery | 1.6.4 to 1.7.0 | break |
| piqp | 0.7.0 to 0.8.0 | break |

## What it shows

- **Deciding is no longer the source of false alarms; it is too shy.** Forecasts for
  bugs that did get fixed were often 10 to 30 %. The prompt's base rate keeps it sober
  and also holds it down.
- **Finding is now the bigger gap:** 8 of 26 bugs were never found, against 4 in the
  first test. Two of them show only in a type checker, one needs a cloud storage library.
- 3 bugs were called intended because the author had written the new behaviour on
  purpose and later took it back.

## Limits

- One run per release, one vendor's agents. No baseline was run: neither a single agent
  reading the diff nor the published tools.
- "No known problem" means no report was found, not that there is none.
- Nine of the 26 fix notes were read through search results, not at their source.
- Two releases (simplejson, scipy-stubs) ended as "not finished" because a scan failed.
  They count as let through and as not stopped.
- Three releases met faults in the checker, fixed during the run without touching how it
  hunts, judges or forecasts: a folder named `*.py` (solara-ui), a test directory copied
  once per file (pandas), and answers set aside when a prompt held a carriage return
  (scrapy, which got its judge's original answers back and a new blind forecast after
  the answers were opened).
- Some judges ran short scripts of their own on the two versions, and one hunter and one
  judge used the changelog inside mujoco's wheel.
- Roughly 300,000 tokens per release for all three steps.
- This set is now known and cannot serve as a sealed test again.
