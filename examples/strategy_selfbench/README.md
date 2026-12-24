# strategy_selfbench — solo vs compete vs decompose, measured

The strategies ship; their relative win rate is folklore. External evidence
(CooperBench and kin) says naive agent collaboration can roughly halve success
rates on equal total work. This smoke bench measures where syncmill's own
strategies sit on that curve, in this repo's grading style: **no LLM judge** —
every task carries a deterministic `check` script, and the verdict is whether
it runs to completion and exits cleanly.

## Layout

- `tasks.jsonl` — 8 small, self-contained Python tasks. Each line carries the
  agent-facing `prompt`, a `reference` solution (used only to validate the
  grader, never shown to agents), and the `check` script.
- `run_selfbench.py` — validator, dry-run planner, and runner/aggregator.
- `tests/test_strategy_selfbench_example.py` — the harness's own contract, run
  by CI (no agents, no syncmill invocation). One test runs real syncmill with a
  fake agent binary: `SYNCMILL_TEST_SELFBENCH_REAL=1`.

## Use

```bash
# 1. prove the corpus is sound (CI-safe: no agents, no network)
python examples/strategy_selfbench/run_selfbench.py --validate-checks

# 2. print the shell-quoted invocation for every cell (paste one to reproduce it)
python examples/strategy_selfbench/run_selfbench.py --dry-run

# 3. the real thing (needs the dev setup + configured agents; ~24 agent runs)
python examples/strategy_selfbench/run_selfbench.py --arms solo,compete,decompose
#    re-running the same command resumes: completed cells are skipped
#    an agent CLI you do not have installed: add --disable-agent kimi-code
#    agents that are logged in, or allowed to edit, only through your home
#    directory: add --ambient-home (see "The agents' home" below)
```

Results land in `results.jsonl` (one row per task × arm with its `outcome`,
`success` and `wall_s`) plus a printed win-rate table. Rows are appended **as each run
finishes**, so an interrupted sweep still leaves everything it completed —
a full sweep is 24 agent runs and can take hours. The table reads a partial
file: a cell that never ran prints `.`, and each arm's rate divides by the
runs that arm actually completed, not by the corpus size. Grading is
deterministic; wall-clock appears only as measurement data.

Each cell gets one outcome. `pass`, `wrong-answer`, `timeout` and
`strategy-failed` are scored. `infrastructure-error` is counted in its own
column and left out of the rate, because it is not a strategy losing. The
outcome comes from evidence the harness collects itself, never from reading
stderr:

- **Launch receipts.** Each agent binary on the cell's PATH is a shim that
  records its pid and then execs the real CLI, so the agent keeps the pid,
  signals and exit status syncmill sees. No receipt means no agent ran. A
  compete cell must launch every enabled agent and a solo cell its pinned one.
- **syncmill's run record.** The `manifest.json` every run writes says whether
  it finished (`pending` is graded, `no_changes` is a `wrong-answer`, `failed`
  is `strategy-failed`) or did not (`running`, `recovery_required`).
- **The deadline.** A cell past `--timeout` is a scored `timeout` only if an
  agent's process group is still alive at that moment; if every agent had
  already exited, syncmill stalled after them and the cell is infrastructure.

Three infrastructure errors in a row stop the sweep, keeping the rows already
written: a launcher that breaks mid-sweep is caught the same way as one that
never started. The lineup is part of the experiment: every agent binary
syncmill would enable must be installed, and `--disable-agent ID` leaves one
out of every cell and records that in the header.

A failed run whose record names an environment cause is infrastructure, not
`strategy-failed`: every agent was refused by its provider (rejected
credentials, a rate limit, a provider-side error) or could not be launched.
syncmill records that cause (`failure_kind` in the run's `manifest.json`) only
from the agent CLI's own structured error, and only when every attempt failed
the same way. An agent timeout is not an environment cause and stays scored.

What this cannot see: a provider refusal syncmill does not recognize (today it
reads Claude's; Codex and Kimi refusals stay unclassified), or one beside an
agent that failed for another reason, is still scored, under whatever outcome
the run then reaches. A deadline that lands between
two agent phases reads as no agent running, an agent that has exited but not
yet been reaped by syncmill reads as still running, and a launch that fails
inside syncmill before the shim starts, in a strategy other than solo or
compete, leaves no trace.

The file opens with an experiment header: a digest of the loaded corpus, the
argv of every arm in `ARMS`, `--timeout`, the grader's timeout and the
launcher, the agents left out with `--disable-agent`, and, for an
`--ambient-home` sweep, that mode. A resume must
match it exactly, so editing a task's check, an arm,
or the timeout and re-running into the same file is refused rather than
reported with the old cells' verdicts. Use a new `--out` for the new
experiment. A file written before the header existed is refused the same way,
since nothing records what produced it. Selecting a different subset of arms
is still a resume. The header does not cover everything a verdict depends
on: a new agent CLI version or model behind the same argv, a change to
syncmill itself, to the grading wrapper, or to the Python that runs the checks
all resume as the same experiment. So does a change to what your home holds
under `--ambient-home`: the header records the mode, not the settings.

A check that hangs grades as a failure, not as a crash — agent-written code
loops sometimes, and one such task used to end the whole sweep. A launcher that
cannot start syncmill at all is caught by a probe before the first cell, not
recorded as losses: recorded as them it produced a table of honest-looking
zeros.

`--timeout` here bounds a whole cell (default 900 seconds) and is separate from
syncmill's own per-agent `timeout_seconds`, which is longer. Raise it for tasks
bigger than this corpus.

A cell that runs past `--timeout`, or a sweep you stop with Ctrl-C, gets
SIGINT first. syncmill starts every agent in a session of its own, so only
syncmill can stop them, and SIGINT is the signal it handles. The cell then has
15 seconds before its process group is killed. An interrupted cell writes no
row, so the resume runs it again from scratch. A launcher that ignores SIGINT
still leaves its agents running after that kill; only a container prevents it.

A pass is a receipt. The check body runs inside a trusted wrapper, and the
receipt lands only after that body returns normally. That stops the accidental
passes exit status allowed: a module whose import raises `SystemExit(0)`, or
one that prints `ok`, used to pass every task. The receipt is not a boundary
against the graded code. Its path is removed from the environment and kept
outside the work directory, but code that walks the interpreter's frames can
still read it.

A pass also needs a clean exit. Whatever runs after the body counts against
it: an `atexit` hook that exits non-zero, or a thread that keeps the interpreter
from shutting down before the timeout. That can understate a strategy in rare
cases. The receipt alone would be worse, because a body that forks can hand its
pass to the child while the parent fails.

Grading runs agent-written Python. It gets a scratch `HOME`, an allowlisted
environment with no credentials in it, and its own process group so a fork that
outlives the timeout is killed with its children — but **this is not a sandbox**:
the code can still reach the filesystem and the network. Run the sweep with
agents you would already trust to write into this repo, or put the whole thing
in a container.

Each cell runs with its own `HOME`, `XDG_CONFIG_HOME` and `XDG_STATE_HOME` and
its own syncmill/memtomem state directories. That is not only hygiene: syncmill
copies a successful result — prompt and output included — into the shared
namespace, and the sweep runs one prompt through three arms in a row, so on the
ambient store the second arm can retrieve the first arm's answer. Ambient
`SYNCMILL_*` and `MEMTOMEM_*` variables are dropped. The rest of your
environment is passed through: provider credentials, since without them no
agent runs, and with them everything else you have exported, including a
variable that points an agent at its own configuration (`CODEX_HOME`,
`CLAUDE_CONFIG_DIR`) or cache.

## The agents' home

A scratch home suits agents that take everything from the environment. A
developer's usually do not: the CLIs keep a subscription login under the home,
and Claude Code takes its permission to edit from `~/.claude/settings.json`:
syncmill passes it a permission mode only when `[claude] permission_mode` is
set, and a sweep, which drops `SYNCMILL_*` variables and writes no
`syncmill.toml`, never sets it. On a scratch home the first
shows as agents that exit as not logged in, and the second as a Claude that
authenticates with an API key and is then refused every write, so each cell is
scored `wrong-answer` ("completed without changes"). Neither table says
anything about a strategy.

`--ambient-home` runs the agents on the home the sweep was started from. The
wrapper that launches each agent restores exactly `HOME`, `XDG_CONFIG_HOME` and
`XDG_STATE_HOME` (unsetting the last two if you have none, or an empty one) and nothing else.
The three must be absolute paths, since each agent starts in its own worktree.
syncmill itself keeps the scratch home in both modes, so its memtomem
configuration, its state and its own git commands do not read yours.

What it costs: the agents run with whatever your home configures for them —
global instructions, hooks, plugins, MCP servers — and write their session
history, and any memory those tools keep, back into it. All of that persists
across cells and arms, so the arms are only as independent as your setup
leaves them, and the agents' own git commands read your global git config.

A results file belongs to one mode. Resuming an isolated file with
`--ambient-home`, or the reverse, is refused; files written before the flag
existed are isolated ones and resume as before.

## Reading the numbers honestly

Eight tasks is a smoke corpus, not a benchmark: it can tell you "decompose
lost to solo here, look closer", never "strategy X is better in general".
Grow the corpus (and re-run `--validate-checks` — every grader must pass its
reference AND fail the empty seed) before believing small deltas. If an arm
beats solo here, the interesting question is *why*; if it loses, that is the
CooperBench result reproducing locally, and worth a design note.
