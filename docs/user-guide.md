# syncmill User Guide

> A friendly, task-oriented guide to running syncmill. For the internal invariants, see
> [CLAUDE.md](../CLAUDE.md); for the per-module design rationale, see
> [docs/architecture/](architecture/README.md); for a quick reference, see the
> [README](../README.md). **한국어 안내서:** [user-guide.ko.md](user-guide.ko.md).

## Table of contents

- [What syncmill is](#what-syncmill-is)
- [Install](#install)
- [Your first run](#your-first-run)
- [Running real agents safely](#running-real-agents-safely)
- [Core concepts](#core-concepts)
- [Choosing a strategy](#choosing-a-strategy)
- [Native workflows (millflow)](#native-workflows-millflow)
- [Command reference](#command-reference)
- [Configuration](#configuration)
- [Optional features](#optional-features)
- [The work-board](#the-work-board)
- [Common workflows](#common-workflows)
- [Troubleshooting](#troubleshooting)

---

## What syncmill is

**syncmill runs one coding task through several AI coding agents at once** — Claude
Code, Codex CLI, and Kimi Code — and orchestrates how they cooperate or compete. It
gives them a **shared long-term memory** ([memtomem](https://pypi.org/project/memtomem/))
so what one agent learns is available to the others, and it runs every agent in an
**isolated git worktree**, so syncmill's agents never touch your real working tree.

You give syncmill a prompt; it picks the agents, runs them according to a
**strategy** you choose, and hands you back one result.

The whole system follows one rule: a central **Supervisor** is the only thing that
touches both the agents and the memory. The agents themselves are simple — *prompt
in, result out* — and know nothing about each other, the memory, or the Supervisor.

---

## Install

syncmill uses [uv](https://docs.astral.sh/uv/) and Python 3.12+. The supported
beginner path is a source checkout:

```bash
git clone https://github.com/memtomem/syncmill.git
cd syncmill
uv sync
export SYNCMILL_SRC="$PWD"
cd /path/to/my-project
```

Run Syncmill from the target Git repository while `--project` points to the
source checkout:

```bash
uv run --project "$SYNCMILL_SRC" syncmill <command>
```

### Prerequisites

1. **At least one agent CLI**, installed and logged in. syncmill shells out to the
   real binaries, so they must be on your `PATH` and authenticated:

   | Agent id   | Binary   | Tool                                                                  |
   |------------|----------|-----------------------------------------------------------------------|
   | `claude`   | `claude` | [Claude Code](https://claude.com/claude-code)                         |
   | `codex`    | `codex`  | Codex CLI                                                             |
   | `kimi-code`| `kimi`   | [Kimi Code](https://moonshotai.github.io/kimi-code/)                  |

   You don't need all three. A missing or logged-out agent simply fails, and (with
   the default `route` strategy) the next one runs instead.

2. **A memtomem embedding backend** *(optional but recommended)*. Shared memory needs
   an embedding backend. syncmill installs `memtomem[onnx,korean]`, so the local
   **ONNX** provider works out of the box; local **ollama** or an **OpenAI** key work
   too. The active provider is set in `~/.memtomem/config.json`. **If memory is
   unavailable, syncmill keeps working** — it just runs the agents without shared
   context and prints a yellow notice.

   A project initialized with `syncmill init` keeps its memory inside the
   repository, at `<repo>/.syncmill/memory`, as long as `[memory]` is left at
   its generated defaults. Only an uninitialized checkout falls back to
   memtomem's global database and memory directory. To point a project
   somewhere else, set both `memory.db_path` and `memory.memory_dir`; setting
   only the database path does not relocate the Markdown source files memtomem
   writes.

   P3 also provides an optional mem0 backend. Install it with
   `uv sync --project "$SYNCMILL_SRC" --extra mem0`, set
   `SYNCMILL_MEMORY__BACKEND=mem0`, and run `syncmill status`.
   It defaults to local Qdrant and multilingual FastEmbed under
   `~/.syncmill/mem0`; writes always use `infer=False`, so no LLM is called.
   First use downloads model assets, and anonymous mem0 telemetry is off by default.
   Embedded Qdrant holds an exclusive lock on its configured path, so only one
   process can use the default local store at a time. Concurrent runs, `serve`,
   and `status` should use a Qdrant server configured with
   `memory.mem0.config.vector_store.config.url`; Mem0 history still remains under
   `data_dir`. Mem0 reads its telemetry setting on the process's first `mem0`
   import, so set it before launch and restart the process to change it. If
   another library imports Mem0 first, that earlier setting wins for the process.

   A third option is LangGraph's persistent `AsyncSqliteStore`. Install it with
   `uv sync --project "$SYNCMILL_SRC" --extra langgraph`, set
   `SYNCMILL_MEMORY__BACKEND=langgraph`, and optionally set
   `SYNCMILL_MEMORY__LANGGRAPH__DB_PATH`. It stores verbatim text
   in `~/.syncmill/langgraph.db` by default and uses local multilingual FastEmbed;
   no LLM is called.

### Check your setup

```bash
uv run --project "$SYNCMILL_SRC" syncmill --version
uv run --project "$SYNCMILL_SRC" syncmill agents
```

### Try it offline first: `syncmill start --trial`

```bash
uv run --project "$SYNCMILL_SRC" syncmill start --trial          # about 5 seconds, no login
uv run --project "$SYNCMILL_SRC" syncmill start --trial --keep   # keep the folder to look around
```

The trial walks through the whole loop on a tiny demo repository whose test fails:
two fake agents each propose a fix in an isolated copy, both are verified with
`python -m unittest`, one passes and one does not, you see the passing change as a
diff, and it is applied only after you confirm. Everything happens in a temporary
folder with its own HOME and state, so no login, real provider, network or file of
yours is involved; the folder is removed afterwards unless you pass `--keep`.
Without a terminal, the trial applies the passing change on its own (it is the
trial's own demo repository).

`syncmill start` without `--trial` asks whether to try it or work on your own
project. On your project it:

- checks which agents are ready (the same check as `doctor`) and says why the others
  are not used;
- asks for the task and, with two or more ready agents, whether to run one agent or
  compare two (with one ready agent it is a single run);
- if `[gate] commands` is not set, suggests verification commands found in
  `pyproject.toml`, `package.json`, `Makefile`, `Cargo.toml` or `go.mod` (it only
  reads them), lets you type one or skip, and asks before saving it to `[gate]`;
- marks a verification command that looks unable to run here: its program is not on
  `PATH`, or `python -m pytest` would use syncmill's own virtual environment, which
  has no pytest. Such a suggestion is not the default, and choosing or typing such a command
  asks again. One already in `[gate]` only gets a warning on the screen below. No
  command is run for this, so no warning does not mean the command will pass;
- shows what will run — agents and timeouts, the most agent calls, the verification
  command, the repository (and any uncommitted changes it includes), the memory
  location, and a cost of "unknown" — and runs only after you confirm;
- after a single-agent run, offers the diff and asks before applying (re-verified
  when a gate is set);
- to compare, runs one [Room](#room--multi-cli-compare--apply) round with the two
  agents, lists the candidates with their verification result, lets you pick one
  that can be applied, shows its diff and asks before selecting and applying it.
  Rooms are off by default; `start` asks before turning them on in `syncmill.toml`,
  and runs a single agent instead if you say no.

Run `start` from the repository root, so that it and the commands it uses read
the same `syncmill.toml`.

```bash
uv run --project "$SYNCMILL_SRC" syncmill start                                  # guided
uv run --project "$SYNCMILL_SRC" syncmill start --task "Add type hints" --dry-run # the screen only
uv run --project "$SYNCMILL_SRC" syncmill start --task "Add type hints" -a codex --yes
```

Without a terminal, `start` never waits for an answer: it needs `--task`, and
`--yes` to run; the run (or the comparison) then prints the review and apply
commands. A comparison without a terminal also needs Rooms already on.

---

## Your first run

Initialize the target project, check provider readiness, and inspect the bounded
plan before making a paid/remote provider call:

```bash
uv run --project "$SYNCMILL_SRC" syncmill init
uv run --project "$SYNCMILL_SRC" syncmill doctor
uv run --project "$SYNCMILL_SRC" syncmill run --dry-run "Add type hints to main.py"
```

`init` creates `syncmill.toml`, `.syncmill/project.json`, and
`.syncmill/.gitignore` without staging them. The `project.json` marker is
machine-local identity and is Git-ignored by `init`: a marker that is tracked
by Git (or whose id is not a plain path token) is not trusted, and the project
falls back to a path-derived id. The default `doctor` succeeds when
at least one enabled provider is ready and reports the others as warnings. Use
`doctor --strict` when every enabled priority provider must be ready.
`doctor` also prints one line each for the quality gate, run reports and the
work-board — all off by default — with the setting that turns each on. These
lines are informational: an off feature never fails `doctor`, even with
`--strict`.

```bash
uv run --project "$SYNCMILL_SRC" syncmill run \
  "Add type hints to main.py and run the relevant checks" \
  --agent codex --timeout 120
```

The result remains an artifact until you inspect and explicitly apply it.

---

## Running real agents safely

The test suite is hermetic, but `syncmill run` is not a simulation. It launches the
real agent CLIs from your `PATH`, using your current shell environment and each
tool's logged-in account. Expect normal agent behavior: network access, provider
billing or quota usage, tool execution inside the agent workspace, and whatever
approval model that CLI uses in non-interactive mode.

syncmill still keeps the target repository isolated:

- syncmill snapshots HEAD plus tracked dirty and untracked files into a private
  control clone, then gives each agent a separate worktree. Ignored files stay
  excluded. Unsafe or non-Git states are blocked instead of falling back to an
  empty temporary directory.
- The final result prints the winning agent's text and `Files changed`, but syncmill
  does **not** merge or copy those changes back into your original working tree. To
  recover the winner's code, use the printed run id with `syncmill diff <run-id>`
  and `syncmill apply <run-id>`. The patch and manifest are always retained before
  worktree teardown; `--emit-patch` remains an optional compatibility copy.
- Worktrees are normally removed at the end of the run, while durable artifacts
  and apply receipts remain under
  `~/.syncmill/projects/<project-id>/runs/<run-id>/`. SIGKILL can skip teardown;
  the next normal run sweeps an owned killed-run workspace once its owner is dead.
  Recovery-marked workspaces remain for manual inspection, and PID reuse can
  delay dead-owner cleanup until the age backstop — a week by default, tunable
  with `[workspace] stale_seconds` (or `SYNCMILL_WORKSPACE__STALE_SECONDS`;
  minimum one hour). Shorten it only if leaked workspaces are costing you real
  disk: the backstop overrides a live PID, so a short window can delete a
  running run's workspace.
- Legacy `session start` is different: it runs the raw interactive agent in your
  current working tree, so its edits are real local edits. Prefer `session open
  --workspace isolated` for a persistent project-scoped worktree whose patch is
  checkpointed and reviewed before application.

### What each agent may do in its worktree

Isolation decides *where* an agent works. What it may do there is decided by each
CLI's own approval model, and the three are not the same:

| Agent | How syncmill runs it | What that means |
|-------|----------------------|-----------------|
| Codex | `sandbox_mode="workspace-write"`, `approval_policy="never"` | Codex's own sandbox lets it write in its worktree without asking. |
| Kimi Code | `--prompt` mode | Kimi approves its own tool calls in that mode. |
| Claude Code | no permission flag, unless you set one | Your Claude Code settings decide. |

The last row is the one that surprises people. With Claude Code settings that allow
nothing extra, a non-interactive claude is denied its file edits — and that need not
fail the run. Measured with Claude Code 2.1.354 and no user-level settings: the
`Write`, `Edit` and a `python3 -c …` call were all denied, claude explained what it
would have written, and the exit code was 0. syncmill then reports `Completed` with
no `Files changed` line. (In the same setup with `--max-turns 2`, the run ended at
its turn limit and failed instead.)

syncmill tells you when that happened. After the agent's text, the result names the
tool calls Claude Code reported as denied, and adds a second line when no patch was
captured and one of them was an edit:

```text
[syncmill] claude reported 3 denied tool calls: Bash 1, Edit 1, Write 1.
[syncmill] No patch was captured from this run. If it is not set yet, permission_mode = "acceptEdits" under [claude] in syncmill.toml (or SYNCMILL_CLAUDE__PERMISSION_MODE=acceptEdits) lets Claude Code accept file changes inside a run's working directory.
```

You have two ways to let claude edit. Allow the tools in Claude Code's own settings,
which also covers your interactive sessions; or opt in from syncmill, which covers
only what syncmill runs:

```toml
[claude]
permission_mode = "acceptEdits"
```

At a terminal, `syncmill start` offers to save exactly that after a single-agent run
that ended this way, then prints the command that runs the task again. `syncmill
doctor` shows whether it is set, and `start` shows it on the confirmation screen
before anything runs.

What the setting does and does not do:

- syncmill passes `--permission-mode acceptEdits` to claude on every call it
  orchestrates: runs, rooms, workflow nodes, `continue`, the judge and the decompose
  planner. Read-only workflow planning keeps its own `plan` mode. An interactive
  `session` is not affected.
- It is Claude Code's mode, not a boundary syncmill enforces. Measured with 2.1.354:
  it accepted the edit tools and file-system shell commands (`mkdir`, `touch`, a `>`
  redirect) inside the working directory, and still denied a write outside that
  directory and a `python3` command. Another version, or a managed policy, can differ.
- So claude can then write the change but may still be unable to run your tests. A
  [quality gate](#quality-gates) runs them for you after the agent finishes; or allow
  the specific commands in Claude Code's settings.
- A run that did produce a patch still gets the first line when something was denied.
- `acceptEdits` is the only value syncmill takes; a typo is a config error, not a
  failed run. The key on `[codex]` or `[kimi_code]` is also a config error: it could
  not take effect there.
- It is a project setting, like `[gate] commands`: a `syncmill.toml` you did not write
  can turn it on, which is why `start` shows it before running.
- Saving it edits `syncmill.toml`. Unless that file is git-ignored, a run made before
  the edit can no longer be applied (`apply` refuses a working tree that changed since
  the run), so apply or discard pending runs first, or set
  `SYNCMILL_CLAUDE__PERMISSION_MODE=acceptEdits` in the environment instead.

The lines describe the returned result's own agent call: the winner of the run. When
every agent failed, each attempt's line in `All agents failed:` names its own denied
tool calls. Denials in other calls of the same run (a losing candidate, a council
proposal, a decompose subtask) are not reported, and neither are those of a Room
candidate or a workflow node.

### A practical first real-agent run

Start with one forced agent and a short timeout. This proves authentication,
subprocess launch, worktree creation, result parsing, memory, and cleanup without
starting several paid/remote agents at once.

```bash
# 1. Confirm syncmill's view of your local setup (the project was already
#    initialized in "Your first run"; re-running init would report
#    "already initialized").
uv run --project "$SYNCMILL_SRC" syncmill doctor

# 2. Confirm the CLI you plan to use is available and authenticated.
command -v codex
codex --help

# 3. Run exactly one real agent against this repo.
uv run --project "$SYNCMILL_SRC" syncmill run \
  "Inspect this repo and summarize one low-risk improvement. Do not edit files." \
  --agent codex \
  --timeout 120
```

Successful output has this shape:

```text
[syncmill] Executing task 1a2b3c4d...
[syncmill] Agent: codex (forced, no fallback)
[syncmill] codex started (limit 2 min)

[codex] Completed in 42.1s
[syncmill] Unverified: no quality gate ran on this result. To check results, add commands under [gate] in syncmill.toml.

<agent output>
```

`Completed` means the agent finished, not that its work is correct. The
`Unverified` line says SyncMill ran no quality gate on it (the agent may have run tests
of its own); with a [quality gate](#quality-gates) you see `Quality gate: passed` there
instead. The exit code is the same either way.

If the agent edits files in its isolated worktree, syncmill adds a line like:

```text
[syncmill] Files changed: README.md, src/example.py
```

That line is an inventory of the winning worktree's diff, not an applied patch in
your original checkout. Review and apply the retained artifact explicitly:

```bash
uv run --project "$SYNCMILL_SRC" syncmill runs list
uv run --project "$SYNCMILL_SRC" syncmill runs show <run-id>    # one run's manifest
uv run --project "$SYNCMILL_SRC" syncmill diff <run-id>
uv run --project "$SYNCMILL_SRC" syncmill apply <run-id>
uv run --project "$SYNCMILL_SRC" syncmill discard <run-id>      # mark a pending run intentionally dropped
uv run --project "$SYNCMILL_SRC" syncmill runs prune --dry-run  # trim old terminal runs (pending ones are protected)
uv run --project "$SYNCMILL_SRC" syncmill recover [<run-id>]   # reconcile a standalone apply interrupted by a crash
uv run --project "$SYNCMILL_SRC" syncmill recover --list        # retained recovery workspaces
uv run --project "$SYNCMILL_SRC" syncmill recover --discard <workspace>   # the ONLY way to reclaim one
uv run --project "$SYNCMILL_SRC" syncmill continue <run-id> "Now add regression tests"
```

At a terminal, `diff` and `room diff` show control characters and bytes that
are not UTF-8 as escapes such as `\x1b` and `\xff`. Redirected or piped,
they write the stored patch byte for byte, so
`syncmill diff <run-id> > fix.patch` and `syncmill diff <run-id> | git apply`
get the exact patch.

`runs list` prints only the runs it could read; if a run directory's manifest is
corrupt or refused, a yellow stderr notice names it and its reason (the rows on
stdout stay script-parseable). Inspect it with `runs show <run-id>` — nothing is
repaired or deleted for you.

A recovery-retained workspace is exempt from every automatic sweep, so it holds
disk until you remove it: `recover --list` shows them by name, and
`recover --discard <workspace>` takes one of those names — not a run id — and is
the only thing that deletes one. The exemption is a marker file in the workspace. If
it could not be written, for example on a full disk, the error says
`Copy what you need now: a later run may delete it.` `runs prune` bounds the artifact
store itself, which a finished run also does automatically under
`[runs] keep_last`.

A patch cannot hold the files of a Git repository nested inside your project. If an
agent creates one with a commit (`git init`, a clone, some project generators), the run
fails with `the changes include a nested Git repository` and keeps its workspace. Copy
the files from the path in the error, or run the task again and ask for no nested
repository.

A patch holds only a pointer for a Git LFS file. SyncMill therefore copies the content an
agent wrote to your repository's LFS store (`.git/lfs/objects`) when it captures the patch,
before you apply anything. Your files, branches and index do not change. Two things to know:

- Apply before you run `git lfs prune`. No commit refers to the new content yet, so prune
  deletes it.
- Commit a new LFS rule in `.gitattributes` before you ask an agent for files it covers. If
  one change adds both, it fails with `came under Git LFS in this change but not in your
  repository`, and the files stay in the workspace the error names.

If `syncmill apply` (or a detached `apply --detach` worker) is killed mid-apply,
the run is left `applying`. `syncmill recover` reconciles it from the receipt,
patch digest, and source fingerprint: a completed apply is finished, an
untouched source is restored to `pending`, and anything undecidable is frozen to
`recovery_required` for you to inspect. A live apply (still holding the
repository apply lock) is never touched; room applies are recovered by
`room recover`. `apply` runs the same reconcile for its own run before retrying,
and the TUI Runs tab exposes it on `R`.

### Escalating from one agent to a real multi-agent run

Once one agent works, move up in this order:

```bash
# Fallback: cheaper than concurrent strategies because it stops at first success.
uv run --project "$SYNCMILL_SRC" syncmill run "Fix the smallest failing test and explain the change" -s route

# Head-to-head: all enabled agents run, so expect parallel billing/quota usage.
uv run --project "$SYNCMILL_SRC" syncmill run "Propose a robust CLI error-message cleanup" -s compete

# Live view for concurrent strategies, when tmux and an interactive terminal exist.
uv run --project "$SYNCMILL_SRC" syncmill run "Compare two approaches for config validation" -s compete --monitor
```

Use a quality gate before trusting a winner for implementation work:

```toml
[gate]
commands = ["pytest -q"]
timeout_seconds = 300
```

Then run:

```bash
uv run --project "$SYNCMILL_SRC" syncmill run "Fix the failing tests" --agent codex --timeout 600
```

The gate runs inside the agent's worktree. A passing gate means the isolated result
validated there; it still does not apply the diff to your original checkout.

A gate validates and does not contribute. Anything it writes, such as a test report or a
reformatted file, stays out of the candidate's patch, so use check modes
(`ruff format --check`, not `ruff format`). In a Room, a gate that changes the worktree
causes that member's checkout to be rebuilt from its patch. Ignored files, such as
installed dependencies, are then no longer in the checkout. The old working files are
copied first, which takes time and disk for a large checkout. A foreground command prints
where; a detached round does not, and `room show` lists the copies as `kept_checkouts` (or
says why it cannot, as `kept_checkouts_error`). The copy does not hold what was only
staged, commits an agent made in the checkout, or sockets, fifos and devices. The copies
stay until the room's workspaces are cleaned up by a `fresh` or `branch-from` round,
`room apply`, `room close` or `room prune`. To avoid the rebuild, have the gate write its
output to an ignored path.

### Real-agent troubleshooting checklist

| Symptom | Check |
|---------|-------|
| `CLI tool 'codex' not found in PATH` | Run `command -v codex` from the same shell where you run syncmill. |
| The agent fails immediately with auth text | Open that CLI directly and complete login/auth. |
| The run works in `uv run pytest` but not with a real agent | The tests use fakes; inspect the real CLI, account, network, and provider quota. |
| `Files changed` is printed but your repo is unchanged | Expected: review the printed run id with `syncmill diff <run-id>`, then use `syncmill apply <run-id>`. |
| `[claude] Completed`, there is no `Files changed` line, and the result ends with `claude reported … denied tool calls` | Claude Code denied those tool calls. When a file edit is among them, see [What each agent may do in its worktree](#what-each-agent-may-do-in-its-worktree). |
| A concurrent run is expensive or noisy | Use `--agent <id>` first, then `route`, then `compete`/`council`/`decompose`. |

---

## Core concepts

You only need five ideas to use syncmill well.

- **Agent** — a CLI coding tool (`claude` / `codex` / `kimi-code`) that syncmill runs
  as a subprocess. Each agent is identified by its id.

- **Priority order** — the default ordering of agents
  (`["claude", "codex", "kimi-code"]`). It's the fallback order for `route`, the
  stage order for `pipeline`, and the tie-break for who "wins" in `compete` /
  `council` / `decompose`. You can change it (see [Configuration](#configuration)).

- **Strategy** — *how* the agents are run. There are five (next section). The default
  is `route`.

- **Shared memory** — a knowledge base (`shared` namespace in memtomem) that the
  Supervisor reads before a run (to enrich the prompt) and writes after (to record
  the result). It's how agents "collaborate" without ever talking directly. Memory is
  **advisory**: if it breaks, the task still runs. With the default memtomem backend,
  a successful result first lands in its producer's `agent-runtime:<id>` namespace
  and is then copied to `shared` with `shared-from=<chunk-id>` provenance. Context
  for the next prompt is looked up in `shared` by relevance; the private original
  records provenance, and its content reaches later prompts through that `shared` copy.

- **Worktree** — a throwaway checkout under the run's private
  `~/.syncmill/workspaces/<run-id>/` snapshot. Your real working tree is not
  touched until an explicit `syncmill apply`; the durable patch lives in the
  separate project run store.

---

## Choosing a strategy

Pick the strategy with `-s` / `--strategy` (or set `default_strategy` in config).

| Strategy    | What it does                                                                                       | Reach for it when…                                                            |
|-------------|----------------------------------------------------------------------------------------------------|------------------------------------------------------------------------------|
| `route`     | Try agents in priority order; return the **first success**. *(default)*                             | You just want the task done by whoever can do it. Cheapest — stops early.     |
| `pipeline`  | Run agents as **sequential stages**; each builds on the previous via shared memory. Fail-fast.      | The task has natural phases ("implement, then test, then document").          |
| `compete`   | Run **every agent concurrently** in its own worktree; converge under the configured selection policy. | You want several independent attempts at the *same* task and an explicit winner policy (most useful with a quality gate).                         |
| `council`   | Agents **propose → critique (×rounds) → synthesize**, deliberating through shared memory.            | Hard design problems that benefit from agents reviewing each other's ideas.   |
| `decompose` | A planner **splits** the task into subtasks, agents run them concurrently, then **synthesize**.     | Big compound tasks that break cleanly into independent pieces.                |

### How each one works, in one line

- **`route`** — `claude` first; if it fails, `codex`; if that fails, `kimi-code`. If
  all fail, you get an aggregated error.
- **`pipeline`** — agents run one after another in a *single shared* worktree, each
  reading prior results from `shared` memory, so the chain builds on itself. If one
  stage breaks, the pipeline stops and tells you which.
- **`compete`** — all agents run at the same time, each in its *own* worktree, from the
  same enriched prompt. The default `verified` policy picks the first gate-passing
  completed candidate in **priority order** (deterministic — not whoever happens
  to finish first by the clock); `judge` can select a lower-priority verified candidate.
- **`council`** — every agent drafts a proposal; those that complete become the
  council *members*, who refine over `council.rounds` critique rounds (reading peers'
  proposals/critiques from `shared`) and then produce a final synthesis — the winner
  is picked under the same selection policy as `compete`.
- **`decompose`** — the top-priority agent plans a JSON list of subtasks; the subtasks
  are spread round-robin across agents and run concurrently; then every agent gets every
  subtask's result in its prompt and produces one integrated solution. Integration is by
  shared *knowledge*, not a file merge.

Pipeline stages, council proposals/critiques, and the normalized decompose plan/subtasks
carry `pipeline-stage`, `council-proposal`, `council-critique`, `decompose-plan`, and
`decompose-subtask` kind tags. Unified context search can rank them together, while an
advanced `tag_filter` query can retrieve one artifact class precisely. Decompose shares
the validated, capped plan that actually ran, never the planner's raw response.

Within one run, later phases don't depend on that search: each pipeline stage, council
critique round and synthesis, and decompose synthesis gets every earlier result of the
run directly in its prompt — in order, nothing dropped, results that did not complete
marked as gaps, long ones shortened within a 32 KiB budget.

> The concurrent strategies (`compete`, `council`, `decompose`) can be watched live
> with [`--monitor`](#live-monitoring---monitor).

`--selection verified` (the default) checks completed candidates in fixed priority
order until one passes the gate. `priority` checks only the highest-priority completed
candidate; if that candidate fails the gate, convergence fails. `judge` gates every
completed candidate and asks an agent to rank the verified set; judge failures fall
back to verified priority. Selection is inert for `route` and `pipeline`.

---

## Native workflows (millflow)

Use a native workflow when one goal needs a dependency graph of agent tasks
rather than one of the five fixed strategies. Planning and execution are
intentionally separate:

```bash
# 1. Plan only. No workflow node runs and the source checkout is unchanged.
uv run --project "$SYNCMILL_SRC" syncmill workflow plan \
  "Upgrade the auth subsystem, migrate callers, and add regression tests"

# Equivalent planning-only prompt alias. The prefix is exact and case-sensitive.
uv run --project "$SYNCMILL_SRC" syncmill run \
  "millflow: Upgrade the auth subsystem, migrate callers, and add regression tests"

# 2. Review the persisted DAG and its limits.
uv run --project "$SYNCMILL_SRC" syncmill workflow show <workflow-id>

# 3. Explicitly approve execution. On POSIX, foreground execution is owned by
# the same durable manager used by detached jobs.
uv run --project "$SYNCMILL_SRC" syncmill workflow run <workflow-id>

# Or detach and supervise it from another shell / the TUI Runs tab.
uv run --project "$SYNCMILL_SRC" syncmill workflow run <workflow-id> --detach
uv run --project "$SYNCMILL_SRC" syncmill workflow status <workflow-id> --watch
uv run --project "$SYNCMILL_SRC" syncmill workflow logs <workflow-id> --follow
```

The planner is Claude by default (Codex is also supported) and runs read-only in
a disposable snapshot. Its response must validate as strict JSON: unknown fields,
cycles, disconnected nodes, unavailable agents, and plans over the configured
call/depth bounds are rejected. SyncMill never executes provider-generated Python
or shell as workflow control code.

Ready DAG nodes run concurrently in separate worktrees (four at a time by default).
Only predecessor text outputs cross node boundaries, framed as untrusted data.
The final node starts from a fresh copy of the original snapshot and reconstructs
the integrated implementation; intermediate patches are retained for diagnosis
but are not exposed to `syncmill apply`. A successful final node — and the configured quality gate, if any — produces
one standard run artifact for the normal `diff` → explicit `apply` flow. The
artifact is always reviewable; it is applyable when the final node actually
changed something, and is recorded as `no_changes` when it did not.
Execution refuses if the source fingerprint changed after planning.

A workflow keeps the team it was created under. `run`, `resume` and `revise`
use it rather than whatever `default_team` says now, and a workflow created
with no team stays without one even if a `default_team` is set later. `--team`
overrides. A workflow created by an older version with no team stored cannot
tell "no team" from "not recorded", so it follows the current `default_team`.

Bounded means bounded *calls and retained bytes*: node count, depth, parallelism,
per-node timeouts, the whole-workflow deadline, agent output
(`workflow.max_output_bytes`), and the retained diff
(`workflow.max_patch_bytes`). It does not sandbox what an agent writes inside
its own worktree while running — a node that fills the disk is still able to.

```bash
syncmill workflow list
syncmill workflow status <workflow-id> --watch
syncmill workflow logs <workflow-id> --node <node-id> --follow
syncmill workflow resume <workflow-id> [--detach] [--team <name>]
syncmill workflow cancel <workflow-id>           # safe process-group stop
syncmill workflow cancel <workflow-id> --force   # after the 10-second grace
syncmill workflow prune --dry-run
```

### Reviewed plan documents

A plan does not have to come from the planner. It can be a JSON document you
wrote, edited or exported, and every workflow keeps the versions it went
through:

```bash
# Check a document against this project's agents and limits. Writes nothing.
syncmill workflow validate plan.json            # or - for stdin

# Store it as a new planned workflow. No provider is called.
syncmill workflow create --file plan.json

# Write any workflow's plan out as a document create/revise accept.
syncmill workflow export <workflow-id> --output plan.json   # default: stdout

# Store an edited plan as the next version. The original is not modified.
syncmill workflow revise <workflow-id> --file plan.json

# Every surviving version of that plan, oldest first.
syncmill workflow lineage <workflow-id>
```

The document is the same schema-v1 object the planner returns (`goal`,
`nodes`, `final_node`) and is treated as data only: no field is evaluated,
templated or run. It must be strict UTF-8 JSON without a byte order mark, at
most 8 MiB both as given and as exported, and nested at most 64 arrays and
objects deep; a duplicated key, `NaN`, any `schema_version` other than the
integer `1`, an unknown field or a value of the wrong type is refused rather
than repaired. `export` writes a canonical form in
which every non-printable character is escaped, so a file and stdout carry the
same bytes and importing it gives the same plan digest. `--output` creates a
new 0600 file and refuses an existing one (or a symlink) unless `--force` is
given, which replaces the path itself.

A revision is a new workflow with its own id, source fingerprint and execution
budget, a parent link and the next version number of its lineage; the
workflow it revises keeps its spec, attempts, results and usage. A workflow
that is running or being cancelled cannot be revised. Version numbers are
never handed out twice, even after `prune` removes the newest one. `revise`
uses the revised workflow's team unless `--team` is given.

A plan from a document has made no provider call, so its agent-call budget
covers node attempts only, while a planner plan's budget includes the planning
call. Running it is still an explicit `workflow run`, with the same preflight,
circuit breaker, gate and source-drift checks as any other workflow.

Only one lease owner can execute a workflow. A dead local owner is recoverable
immediately; a live local owner is never evicted by elapsed time. A remote owner's
heartbeat must expire (1800 seconds by default), and a legacy claim without
owner/heartbeat evidence requires explicit cancellation. Recovery is observed by
`status` or requested by `resume`; it is not a background timer. Resume preserves
the original absolute deadline, including downtime, and cumulative call/usage
totals. Immutable bundles identify the exact lease and attempt, and commit only
after both files are durable and hash checked.

New durable manifests use schema 3. Marked schema-1 call counts migrate exactly;
unmarked schema-1 and old schema-2 records remain inspectable and cancellable but
must be planned again to execute. Opening the store never rewrites an active
legacy owner. SyncMill supports macOS and Linux; detached jobs and process-group
control use POSIX facilities.

Workflow planner/worker subprocesses receive basic OS variables and only their
provider credential by default (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or
Kimi/Moonshot keys). Add extra credentials/proxy settings with an exact-name
per-agent `workflow_env_allowlist`; wildcard entries are rejected. A quality gate
on the final node is closed the same way: basic OS variables, that agent's
`workflow_env_allowlist` and `[gate] env_allowlist`, and no provider credential
unless one of those lists it. `syncmill apply --verify` of the workflow's final
artifact runs in that same environment, even after `workflow prune`; an artifact
from an earlier release, which does not record its final agent, gets only
`[gate] env_allowlist`, and verify prints a notice. This reduces ambient secret exposure but is not a
complete filesystem or network sandbox.

The default safety budget is 32 total provider calls including planning, DAG
depth 6, concurrency 4, a 60-minute cumulative deadline, 2 MiB prompt, 8 MiB
patch, 512 changed files, and private rolling logs. Configure it under
`[workflow]`, per-agent tables, or matching `SYNCMILL_...` environment variables.

A run claims its workflow and refreshes that claim while it works. If the owning
process dies, `resume` can take the claim over: an owner on this machine is
checked by process id, so a dead one is reclaimable at once, while an owner
elsewhere is only presumed gone after `workflow.lease_timeout_seconds` without a
refresh. A live owner is never taken over, however long its node runs — use
`workflow cancel` to release a claim you know is finished.

When both Toolgraph and `control_plan_enabled` are enabled, planning also freezes
a body-free control projection beside the workflow. Each `run` or `resume` gets a
new `wfx-...` execution id and must preflight those exact bytes before any
worktree starts; changing the Toolgraph identity mapping or candidate-tool surface
requires a new plan. `workflow show` reports the latest preflight, stop reason,
and trace receipt. Evidence lives under
`<workflow>/executions/<execution-id>/`; a resume represents reused results as
local checkpoint-read spans rather than pretending that cross-execution spans are
one trace. The SQLite checkpoint remains application-level recovery—it does not
claim infrastructure-level exactly-once delivery for external side effects.

---

## Command reference

Common commands include `run`, `agents`, `status`, `serve`, `dashboard`, `tui`, and the
`workflow`, `session`, `board`, and `team` groups. The complete, exact command reference is Click
help: run `uv run --project "$SYNCMILL_SRC" syncmill --help` or
`uv run --project "$SYNCMILL_SRC" syncmill <command> --help` any time; `uv run --project "$SYNCMILL_SRC" syncmill --version` prints the
installed version. (`team` is covered in [Team profiles](#team-profiles); `board` and
`dashboard` are summarized below and explained in [The work-board](#the-work-board).)

### `run` — execute a task

```bash
uv run --project "$SYNCMILL_SRC" syncmill run "<prompt>" [options]
```

| Option            | Short | Meaning                                                                                                   |
|-------------------|-------|-----------------------------------------------------------------------------------------------------------|
| `--agent`         | `-a`  | Force a single agent (no fallback).                                                                        |
| `--exclude`       | `-x`  | Exclude an agent from the run. **Repeatable.** (e.g. drive it interactively yourself.)                     |
| `--strategy`      | `-s`  | `route` (default) · `pipeline` · `compete` · `council` · `decompose`.                                      |
| `--timeout`       | `-t`  | Override the per-agent timeout, in seconds.                                                                |
| `--repo`          | `-r`  | Target repository root (default: current directory or `repo_root` from config).                           |
| `--capability`    | `-c`  | Capability hint. **Repeatable.** Routes an agent declaring a matching capability ahead of priority order. |
| `--team`          |       | Run with a named team profile (`[teams.<name>]`). See [Team profiles](#team-profiles).                    |
| `--monitor`       |       | Live tmux view of a concurrent run (one pane per agent). See [Live monitoring](#live-monitoring---monitor).|
| `--emit-patch`    |       | Also copy the retained winner patch to the selected file.                                               |
| `--dry-run`       |       | Validate and print the bounded run plan without starting an agent.                                      |
| `--selection`     |       | Concurrent convergence policy: `verified` (default), `priority`, or `judge`.                            |
| `--no-continue`   |       | Disable provider-native session continuation for this run.                                              |
| `--difficulty`    |       | Apply `low`/`medium`/`high` model routing or classify with `auto` in observe mode.                       |
| `--prompt-file`   |       | Read the prompt from a file, or `-` for stdin — multi-line prompts without shell quoting.               |

The prompt is a positional argument. To pass a prompt that starts with a dash, use
`--` first: `uv run --project "$SYNCMILL_SRC" syncmill run -- "--fix the flag parser"`.
For multi-line prompts, `--prompt-file task.md` (or `--prompt-file -` to read
stdin) avoids shell quoting entirely; it is mutually exclusive with the
positional prompt. `room create` and `room round` accept the same flag.

With `route` (the default) and `pipeline`, `run` and `continue` say on stderr which agent
started and its time limit. With `route` they also say why an agent did not win and who is
tried next:

```text
[syncmill] claude started (limit 45 min)
[syncmill] claude failed: usage limit reached; trying codex
[syncmill] codex started (limit 45 min)
```

The reason is the first non-blank line, cut at 200 characters, of the agent's own error or
of the [quality gate](#quality-gates) verdict, which names the failed gate command. So
either can end up in a CI log even when a later agent succeeds. An agent whose [circuit breaker](#circuit-breaker) is open is
named as skipped. Between these lines nothing is printed while an agent works; for the
concurrent strategies `--monitor` shows it live.

Ctrl-C stops the agents, exits 1 and applies nothing to your checkout. If agents had
workspaces, the message says where their working copies are and gives the
`syncmill recover --discard` command that deletes them. They stay until you delete them.
The command reads the repository root's configuration; if you ran from a subdirectory with
its own `syncmill.toml`, it may not find the workspace, and then deletes nothing. If the
message says to copy what you need now instead, syncmill could not mark the workspace as
kept, and a later run may delete it.

Detached background workers such as `apply --detach` and `room round --detach`
require POSIX process and file-locking primitives. Use foreground execution on
non-POSIX systems.

`apply --detach` and `room apply --detach`, and every `workflow run` or
`workflow resume` on POSIX, use a Unix socket under `XDG_RUNTIME_DIR` or the temporary
directory. If it cannot be set up, the command fails before starting anything and says
why. When the path is too long, set `XDG_RUNTIME_DIR` to a shorter, writable directory,
and set it for later commands too, so they can find the running job.
`detached ... job` means the job's manager came up: from then on the job's outcome,
success or failure, is in the TUI's Runs tab. A manager that exits before that fails the
command with its error. If it does not answer within 10 seconds, the line ends
`started; not confirmed within 10s` and the job may still be starting; check the Runs tab.
`room round --detach` waits the same way until its worker holds the room before it prints
`Room worker started: pid N`. A worker that exits first fails the command and shows the
last lines of its log. Each launch gets its own log under
`<runs root>/<project id>/rooms/worker-logs/`; the newest 20 are kept, and the log of a
worker that is still running is never removed.

### `check` — what does a change break?

```bash
syncmill check change                          # your working tree against HEAD
syncmill check change --base main --head topic # two Git states
syncmill check run <run-id>                    # a retained run, before `apply`
syncmill check package pyyaml 6.0.3 6.0.4      # two releases from PyPI
```

`check` installs the old and the new version side by side and runs the same small
scripts on both. Scanners look for names, arguments and behaviour that got lost. Your
agents read the change and write scripts for what a user might hit. Each script runs
again here, in a sandbox without network and without your home directory, and only a
difference that shows up every time counts. A second judgement, by another agent when
you have one, separates accidents from changes the author announced. A last question
asks, for each difference, how likely it is that a later release has to correct it. From
20% on it counts as a break (`hold_at` under `[check]`; lower is stricter).

The report starts with the answer. For each break it gives the script and both outputs.
Less likely ones are listed as smaller breaks and do not
change the answer; read them too. Then it lists what was tried and what was not. "No break found" describes what was
tried; it is not a proof.

| Exit code | Meaning |
|---|---|
| 0 | No accidental break found |
| 1 | At least one break |
| 2 | Not finished; the message says how to go on |

- `--agent claude` picks an agent (repeatable). `--agent none` runs the scanners alone
  and costs no agent calls.
- `--tasks-only` writes the prompts and stops. Answer them yourself or in an open
  Claude Code session, then run `syncmill check finish <check-dir>`.
- `--setup "CMD"` prepares an exported tree (`change` and `run`).
- `--json`, `--output FILE` and `--keep` control the report and the check directory.

A default check makes up to 8 hunting calls, one more for what those missed, plus the judging calls and one deciding call; `[check]` in
`syncmill.toml` sets the limits. It compares Python code. It needs
[uv](https://docs.astral.sh/uv/) and, on Linux, bubblewrap (`apt install bubblewrap`).

### `agents` — list registered agents

```bash
uv run --project "$SYNCMILL_SRC" syncmill agents
```

Shows agents in priority order with their enabled/disabled state and timeout, and
claude's turn limit.

### `strategies` — list orchestration strategies

```bash
uv run --project "$SYNCMILL_SRC" syncmill strategies
```

Prints the available strategies without starting a run — the values `--strategy`
accepts.

### `report list` / `report show` — recorded run envelopes

```bash
uv run --project "$SYNCMILL_SRC" syncmill report list
uv run --project "$SYNCMILL_SRC" syncmill report show <run-id>
```

Read-only viewers over `[integration.report] runs_dir`. They work while envelope
recording is disabled, so a tree recorded earlier stays readable after you turn
recording off.

### `status` — check memory

```bash
uv run --project "$SYNCMILL_SRC" syncmill status
```

Shows whether the selected memory backend is connected and its safe storage details.

### `serve` — read-only MCP gateway

Exposes syncmill's accumulated `shared` knowledge — and, when enabled, the
[work-board](#the-work-board) — to **external** MCP clients (Claude Code/Desktop,
Cursor, …) **read-only**. It's a one-way consumer surface — agents never touch MCP and
the Supervisor stays the sole writer; there is no write tool for memory or the board.
Six tools: `shared_search`, `shared_read`, `shared_stats` over shared knowledge, plus
`board_list`, `board_get`, `board_stats` over the work-board. The board tools are
always registered; with the board disabled they simply answer
`the work-board is not enabled on this server`. A backend failure on a call is
answered as `shared memory is currently unavailable` (or the board equivalent),
distinct from a chunk or item that is simply not there, which stays `not found`.

```bash
# stdio (default) — register with an MCP client, e.g. Claude Code:
claude mcp add syncmill-shared -- uv run --project "$SYNCMILL_SRC" syncmill serve

# HTTP for remote consumers — loopback by default, port 8000:
uv run --project "$SYNCMILL_SRC" syncmill serve --http                 # http://127.0.0.1:8000/mcp
uv run --project "$SYNCMILL_SRC" syncmill serve --http --port 8765     # custom port
```

| Option   | Default     | Meaning                                                             |
|----------|-------------|--------------------------------------------------------------------|
| `--http` | off (stdio) | Serve over HTTP (streamable-http) instead of stdio.                 |
| `--host` | `127.0.0.1` | Bind host for `--http`. A non-loopback host is warned about.        |
| `--port` | `8000`      | Bind port for `--http`.                                             |

> **Security:** HTTP serving has **no authentication**. Keep it on loopback, or put it
> behind a trusted network / authenticated proxy.

### `session` — durable interactive sessions

Run an agent's **interactive** REPL (the `claude` / `codex` / `kimi` you type into) in
a tmux session that **survives detach and reattaches by name** — so a long
collaboration outlives a closed terminal or dropped SSH. Every subcommand needs tmux;
`start` / `attach` also need an interactive terminal.

```bash
uv run --project "$SYNCMILL_SRC" syncmill session start [AGENT]   # launch (or reattach) + attach; default = first in priority
uv run --project "$SYNCMILL_SRC" syncmill session list            # active sessions + attached/detached state
uv run --project "$SYNCMILL_SRC" syncmill session attach TARGET   # reconnect (TARGET = agent id or full session name)
uv run --project "$SYNCMILL_SRC" syncmill session stop [TARGET]   # stop one session
uv run --project "$SYNCMILL_SRC" syncmill session stop --all      # stop all syncmill sessions
```

Detach with **`Ctrl-b d`** — the agent keeps running; `session attach` reconnects to
the *same* live session. See [Interactive collaboration](#interactive-collaboration)
for how this pairs with `run --exclude`.

For code-changing sessions, use the isolated form:

```bash
uv run --project "$SYNCMILL_SRC" syncmill session open codex --workspace isolated
uv run --project "$SYNCMILL_SRC" syncmill session isolated-list
uv run --project "$SYNCMILL_SRC" syncmill session attach-isolated <session-id>
uv run --project "$SYNCMILL_SRC" syncmill session checkpoint <session-id>
uv run --project "$SYNCMILL_SRC" syncmill session close <session-id>
```

The worktree persists across detach/attach. Before attachment, syncmill verifies
that tmux is still in the recorded worktree. A checkpoint exports the current diff
as a normal immutable run artifact for `runs list`, `diff`, and `apply`; closing the
session removes the isolated workspace. `--workspace direct` explicitly selects the
legacy current-working-tree behavior.

### `room` — multi-CLI Compare & Apply

Rooms run multiple unique providers concurrently in isolated, persistent worktrees
and stop at a review barrier. Enable them explicitly because one round may consume
quota from every member:

```bash
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room create "Refactor auth" -a claude -a codex [--goal GOAL]
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room round <room-id> --detach
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room candidates <room-id>
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room compare <room-id> [--round N | --all-rounds] [--json]
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room export <room-id> [--round N | --all-rounds] [--format markdown|json] [--include KIND:TARGET ... (--preview | --confirm TOKEN)] [--output FILE]
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room diff <candidate-id>
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room feedback add <candidate-id> --kind change|question [--file PATH] (--text TEXT | --text-file PATH)
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room feedback list <room-id> [--candidate <candidate-id>]
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room repair <candidate-id> [--prompt "what to change"] [--feedback ID ...] (--preview | --confirm TOKEN) [--cold]
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room feedback resolve <feedback-id> addressed|not-addressed|withdrawn [--on <candidate-id>]
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room feedback carry <feedback-id> --to <candidate-id>
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room select <room-id> <candidate-id> [--expected-revision N] [--expected-digest SHA256] [--rationale TEXT | --rationale-file PATH]
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room apply <room-id> --verify [--expected-revision N]
# after you have lived with the applied change: record whether you accept it
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room judge <room-id> accepted|rejected [--expected-digest SHA256] [--rationale TEXT | --rationale-file PATH]
# reuse what you learned in this project's later runs (needs the board)
SYNCMILL_ROOMS__ENABLED=true SYNCMILL_BOARD__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room promote <room-id> (--lesson TEXT | --lesson-file PATH) [--scope GOAL] [--supersedes ID]
# after a worker crash and lease expiry, or an interrupted apply
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room recover <room-id>
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room prune --dry-run
# inspect without changing anything
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room list
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room show <room-id>
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room rounds <room-id>
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room attach <room-id> [--round N]
# ends the room and reclaims its member workspaces — not an inspection command
SYNCMILL_ROOMS__ENABLED=true uv run --project "$SYNCMILL_SRC" syncmill room close <room-id>
```

`room list` / `room show` / `room rounds` are read-only views (`rounds` prints the
prompt each round actually ran), and `room attach` opens a read-only tmux viewer
with one pane per member. `room close` is **not** one of them: it ends the room
and cleans up its member workspaces, so run it only when you are finished with
every candidate it holds.

`room compare <room-id>` lays the candidates of one round side by side on recorded
evidence. It records nothing of its own: no selection, no event, no state change.
It does inherit two things from the commands around it. It opens the room store the
way every `room` command does (creating it or upgrading its schema if needed), and
its source check runs the same git fingerprint as `room apply`, which can refresh
the file-stat cache in your git index exactly as `git status` does, without
touching file contents, staged changes, or HEAD. Per candidate it shows the provider and state; the gate
verdict with each check (`passed` / `failed`, `not run` when the agent did not
complete, `no gate report` when none was recorded — a missing report is never shown
as a pass); duration; reported usage (`not reported` when the provider sent none,
never 0); patch size with binary and large flags; eligibility with its reason; and
the apply blockers it can see (source changed since the room started, an unreadable
artifact, a room state that cannot select). Changed files are split into those
common to every candidate and those only one candidate touched, with the
`room diff` command for each. The latest round is compared by default because the
candidates of one round share the same source and the same gate settings; `--round N`
picks another round and `--all-rounds` adds a cross-round summary.

Each round records, in the same write that creates it, the tree its candidates
actually started from and the gate settings it ran with. Compare shows them as the
round's `starting tree` and `gate settings`:

- `snapshot`: every member started from a fresh snapshot of the room's source.
  The lineage you asked for is shown too, because `continue-own` falls back to a
  snapshot when there are no retained worktrees.
- `snapshot plus candidate X's patch`: `--lineage branch-from`, with the base
  candidate's round and patch digest.
- `each member continues its own retained worktree; a common starting tree is not
  established`: `continue-own` reused every member's own worktree, so the candidates
  did not necessarily start from the same files. Each candidate then shows which
  earlier candidate's worktree it continued.
- Gate settings are the commands, the per-check timeout and the environment the
  gate ran with, or `none configured`. The environment is `inherited (no allowlist)`
  when `[gate] env_allowlist` was unset, `common variables only (empty allowlist)`
  for `[]`, or `common variables plus` the names it listed; rounds recorded before
  the allowlist existed read `environment not recorded`. `none configured` means
  the round ran without a gate; it does not mean anything passed. The candidates' gate reports are shown separately (`gate reports`) and
  checked against the settings: a report with other commands, or a missing report
  when a gate was configured, reads `CONTRADICT`; a report that cannot be read
  makes the check inconclusive.

Rounds started before this record existed read `not recorded` (round 1 is still
known to be a snapshot) and keep `timeout not recorded`. A record that does not
match the room (for example one naming another member's candidate) is reported as
unreadable rather than believed. Compare never says the members had the same prompt
or context; what each member was handed is recorded separately (below).

Each round also records, before any provider runs, the conversation every member
was handed, and compare shows it per candidate:

- The session: `cold`, or a resume (or `--fork`) of the member's stored provider
  session. It says "requested" because syncmill cannot see whether the provider
  actually resumed.
- The checkpoint: a member resuming after a completed round gets only its peers'
  outputs since that round; everyone else gets the full checkpoint. The record lists
  which earlier candidates' outputs went into the prompt, and says when older ones
  were left out to stay under the prompt size limit. Each output enters as an
  excerpt of at most 4,000 bytes.
- The shared-memory context: included, dropped for that member because the prompt
  would have been too long, or none found.
- The approved project lessons: the round line lists the ids the round selected,
  and each candidate says whether they were included, dropped for the prompt size
  limit, or none were selected. Rounds recorded before lessons reached rooms read
  `not recorded` here.

For sessions and memory the round line gives only counts (for example
`sessions: resume 1, cold 1`; it names the selected lesson ids, which are the same
for every member), because
members' checkpoints can differ even when their kinds match: a delta checkpoint
leaves out the member's own candidates, so two resuming members see different ones.
Every member also has its own provider conversation. A round
started before this record, or one that stopped before any provider ran, reads
`not recorded`. In `--json` the record is
`rounds[].conversation` and `candidates[].conversation`.

`--all-rounds` groups rounds by equal recorded gate settings (commands, timeout and
environment), lists rounds without a record on their own (older rounds with equal
commands and timeout but no recorded environment are grouped as `same commands and
timeout`, never `same settings`), and also shows the older grouping by the
commands seen in reports. A damaged candidate
stays in the list as `unreadable`; it is never silently dropped. `--json` prints the
same read model (`schema_version: 1`) without prompt, output, patch, or gate-output
text, except the selection rationale (your own words, below). The recorded lineage
and gate settings are in `rounds[].lineage`, `rounds[].gate_settings`,
`candidates[].starts_from` and `cross_round_settings`; the older fields
(`starting_tree`, `gate_profile`, `cross_round`) keep their previous values. An empty blocker list
is not a promise: `room select` and `room apply` each re-check the artifact.

Before it selects, `room select` reads the whole candidate artifact and refuses it when the patch
or output no longer matches its recorded digest, or the manifest no longer matches
the candidate's record. That check covers the bytes as they were at that moment;
`room apply` checks them again and applies only the bytes it verified. Two optional
flags fence the selection to what you reviewed: `--expected-revision N` refuses if
the room has changed since revision `N`, and `--expected-digest SHA256` refuses
unless the candidate's patch digest is exactly that value. Both values are in
`room compare --json` (`room.revision`, each `patch.sha256`). Without them, the
selection is made against whatever the room holds now, and the record says that no
revision was confirmed. `--rationale` (or `--rationale-file`) records why you chose
the candidate, up to 2000 UTF-8 bytes; control characters other than newline and
tab are refused rather than removed (a file with CRLF line endings is refused for
its carriage returns). The selection record (candidate, both digests,
the confirmed and the resulting revision, the rationale, CLI or TUI, the time) is
shown by `room compare` and the TUI. Each re-selection replaces it, and every
selection stays in `room show`'s event history. If a record no longer matches the
selected candidate, compare shows it as `INCONSISTENT` and `room apply` refuses
until you select again. A room selected before this record existed reads
`not recorded` and applies as before. `room apply --expected-revision N` fences an
apply the same way. The record is a consistency check on syncmill's own files, not
proof that someone reviewed the bytes: anyone who can rewrite the room database can
rewrite the record too.

`room judge <room-id> accepted|rejected` records whether you accept the change a
room **applied**. It is kept apart from the selection and the apply receipt: picking
a candidate is not approving it, and a successful apply says nothing about whether
the change was good, so syncmill never infers a verdict from either. Each judgment
names the applied candidate, its patch digest and the run that applied it
(`--expected-digest SHA256` refuses if the digest is not the one you reviewed), with
an optional `--rationale` under the same rules as a selection's. A later verdict
supersedes the earlier one, and both stay in the room's history; repeating the
current verdict with the same rationale changes nothing, so a retried command never
records twice. A judgment does not change the room's state or revision, works on a
closed room, and never reads or writes memory, so it is recorded even while the
memory backend is down. A room that has not applied anything refuses it.

`room compare`, `room export` and the TUI Compare view show the room's outcome under
its selection: `nothing selected`, `selected, not applied`, `applied ..., not
reviewed`, `ACCEPTED`/`REJECTED` (with who, when and why), or `unknown` with the
reason. Unknown means syncmill will not guess: an apply still running or awaiting
`room recover`, or a judgment record that no longer matches the candidate, digest
and run it names (an older verdict is never used in its place). The JSON form
carries it as `room.outcome`. Rooms applied before judgments existed read
`applied ..., not reviewed`; nothing is backfilled. `room prune` removes a room's
judgments with the room.

`room promote <room-id> --lesson TEXT` turns what you learned from a judged room
into a short **lesson** that this project's later runs reuse. Nothing is promoted on
its own: you write the lesson (up to 1000 UTF-8 bytes, under the rationale's
character rules), and the room must have an accepted or rejected verdict (a rejected
change teaches lessons too). Lessons are kept as board decisions, so promotion
needs the board (`SYNCMILL_BOARD__ENABLED=true`). Each lesson is bound to this
project and records the room, judgment, verdict, candidate, patch digest and apply
run it came from; `board decisions` shows that source under the lesson. Repeating
the same promotion returns the lesson it already made, even after that lesson was
superseded, so a retry never brings a retired lesson back. A scope is one line:
promotion refuses one with a line break, tab or other control character. A lesson
stored with such a scope before this check stays as it is (it still reaches board
items of exactly that goal), but repeating its promotion is refused, and only
`board decide --scope ... --supersedes ID` can replace it.

A lesson applies to the whole project by default: every `syncmill run` of this
project (and `start`, which runs it), every room round and every board item of
this project. With `--scope GOAL` it reaches only board items of that goal and
rounds of rooms created with `--goal GOAL`. The goal is matched exactly as typed,
spaces included: `--scope " api"` does not reach a room whose goal is `api`.
Lessons of other projects
never reach this one, and decisions written with `board decide` keep their old
reach (board runs only). Before a run starts, it lists the lessons it will put into
the prompt and where each came from; leave one out of a run with `--skip-lesson ID`,
all of them with `--no-lessons`, or replace one for good with
`board decide --supersedes ID "<new text>"` (or `room promote --supersedes ID`),
which keeps the replacement bound to the same project. At most 20 lessons and about
4000 bytes go into one run; the newest win, and the run names any it left out. An
unreadable board prints a warning and the run goes on without lessons.

Room rounds receive the same project-wide lessons, and a room created with
`room create --goal GOAL` (or the Goal field of the TUI create dialog) also gets
the lessons promoted for that goal; the list marks each of those `(goal GOAL)`.
A room's goal is fixed when the room is created; to work toward another goal,
close the room and create a new one. `start --compare` creates rooms without a
goal. Promoting a lesson for the whole project from a room that has a goal
prints the `room promote --scope=...` command that would limit it to that goal
instead; for a goal the terminal cannot show unchanged (a bidi control or a
Unicode line separator in it), it names the goal escaped and prints no command,
since a copied command would not reproduce it. `room round` (with or without
`--detach`) and `start --compare` list them before the round starts and take the
same `--skip-lesson ID` and `--no-lessons`; a detached worker uses exactly the
lessons that were listed. Every member gets them every round, after the peer
checkpoint and right before the task, so they are never mixed into the untrusted
peer reports. Checkpoint excerpts and the memory context shrink to make room for
them; only a round prompt within about 4 KB of the size limit leaves no room, and
then the list names them as left out and none are sent. A resumed provider
conversation keeps whatever earlier rounds sent it: leaving a lesson out stops it
being sent again, it cannot take it back. When a round would resume a conversation
in a room whose earlier rounds had lessons, the list adds a note pointing to
`--fresh-session`. The note reflects the room as of the listing: a round that
finishes before a detached worker starts is not taken into account. Rounds started from
the TUI send lessons too: the round dialog lists them with a checkbox each (unchecking is
`--skip-lesson`), names any left out by the budget, and refuses to start, instead of
dropping them, when the prompt leaves no room for the checked ones; the history note
appears in the dialog for the lineage you pick. `room compare` shows which lessons a round selected and, per
candidate, whether they were included.

`room apply --verify` runs the current `[gate]`, like every `--verify`, not the
settings the round recorded: replaying a record could give verify a wider
environment than you configure now. When the round's record does not show it ran
the same commands, timeout and environment, apply prints a
`[syncmill] verify: ...` line saying which differ, or that the round recorded no
settings, no environment (older rounds) or no gate at all. A detached apply prints
it to its job log. The line comes before any verify error and never blocks the
apply. With no `[gate] commands` configured at all, `--verify` refuses instead (see
[Optional features](#optional-features)).

`room export <room-id>` writes the same comparison as a review summary you can hand
to someone else. Apart from writing the `--output` file, it has the same side
effects as `room compare`.
`--format json` prints exactly the `room compare --json` document. The default
`--format markdown` covers the same evidence and the same qualifications: the room,
its revision, the source check and the time of the export; the selection record and
rationale; per round the starting tree, the recorded gate settings and the gate
commands seen in reports, a candidate table, each candidate's individual gate checks (result, exit
code, duration), the file overlap (up to 200 names per section), missing members,
warnings and damaged rounds; and with `--all-rounds` the cross-round gate summary. It
ends with "Recorded evidence only. Selection is not apply; apply re-verifies the
source and patch." Stored free text (the rationale, file names, gate commands,
warnings, reasons) goes only into fenced code blocks, and the other values have every
ASCII punctuation character backslash-escaped, so a file name or rationale cannot
turn into a heading, link or HTML when the summary is rendered (tested with
markdown-it's GFM preset with linkify on). By default the summary, like `--json`, has
no prompt, agent output, patch or gate-output text. `--output FILE` creates a new file
with mode 0600 and refuses a path that already exists, a symlink included; there is no
overwrite option. Without it the summary goes to stdout. The TUI has no export key;
it shows the same selection data.

To hand over raw content as well, name it with `--include` and confirm it in two
steps:

```bash
syncmill room export <room-id> --include patch:<candidate-id> --include gate-output:<candidate-id> --preview
syncmill room export <room-id> --include patch:<candidate-id> --include gate-output:<candidate-id> --confirm <token> --output review.md
```

`--include` takes `patch:`, `output:` or `gate-output:` with a full candidate id, or
`prompt:` with a round number, and can be repeated. A target outside the exported
round(s) is refused. `--preview` writes nothing. For each item it shows how the bytes
are vouched for (patch and output: their sha256 matches the SQLite candidate row;
gate output: one item per check, read from the manifest, which has no independent
digest; prompt: the round's database row, which is the prompt you wrote, not
everything a provider received), the full size and sha256, how many bytes will be
included (`--raw-max-bytes`, default 262144 per item), the first lines, a secrets
warning and a token. `--confirm` reads everything again and writes only when the
token comes out the same, so content, includes, round scope or cap that changed since
the preview are refused. Raw content is never redacted and may contain secrets. In
Markdown it is a display rendering in a final section (control characters and invalid
UTF-8 shown as escapes); with `--format json` a `raw_content` key carries each item's
bytes in base64, so its `sha256` can be checked when the item is not truncated.

All attempts—including failures, timeouts, partial patches, and bounded output—are
retained. Selection does not apply code. Apply fails closed on source drift or
candidate digest mismatch and then uses the standard run-artifact apply path. Later
rounds use `--lineage continue-own` by default; `fresh` resets member worktrees and
`branch-from --base-candidate <id>` seeds them from one eligible candidate. The
initial release supports up to three distinct providers, not duplicate instances of
one provider.

Each member's provider-native conversation is kept alive across rounds
(`claude --resume` / `codex exec resume` / `kimi --session`), so provider-side
prompt caches stay warm and a resumed member is sent only the *delta* — its
peers' new outputs — instead of the full cross-round checkpoint. Session
continuity follows the lineage: `continue-own` and `branch-from` resume each
member's conversation (branch-from swaps only the tree), while `fresh` starts
cold and clears the stored session ids. `--no-continue`-style continuation
config (`[conversations] enabled=false`) turns resumption off entirely, and
every member then receives the full checkpoint rather than a delta.
`room round --fresh-session` drops the stored session ids for one round,
and `room round --fork` (claude members only) forks the conversations instead
of continuing them in place. Session ids survive crashes and `room recover`.
To fix one candidate without running the other members again, use `room repair`.
Preview it, then confirm with the token the preview prints:

```bash
syncmill room repair <candidate-id> --prompt "what to change" --preview
syncmill room repair <candidate-id> --prompt "what to change" --confirm <token>
```

The preview starts nothing. It shows the member that will run (the one that produced
the candidate, one provider call), whether it resumes its conversation or starts cold,
and the verification commands. `--confirm` runs only if the room, the candidate, the
session, the settings and your options are still what the preview showed; otherwise it
asks you to preview again. The result is a new candidate in a new round, which counts
toward `max_rounds`. It is verified again and inherits no gate result, and you compare,
select and apply it yourself (`room compare <room-id> --round N`). Other members and
their candidates stay as they were, and your source is not touched.

- Only a member's newest completed candidate can be repaired, and only while the room
  is `awaiting_decision`. A candidate whose gate failed qualifies. A candidate that holds
  an embedded repository does not, because a patch cannot restore one.
- A failed repair leaves the original candidate repairable. A provider that cannot resume
  its conversation fails instead of quietly starting a new one: preview again with `--cold`.
- The checkout usually stays as it was. If a failed attempt changed it, it is rebuilt from
  the candidate's patch first. Its old files are copied before that and the command prints
  where; ignored files, such as installed dependencies, are then in the copy and not in
  the checkout, so a gate that relies on them can fail until the agent reinstalls them.
- A worktree that cannot be read as a patch, for example one holding a Git repository
  without a commit, is not rebuilt: the repair is refused and names the worktree.
- `--detach` and the TUI do not offer repair yet.

Instead of one prompt, you can write review feedback on the candidate first: change
requests, and questions you want answered, each optionally tied to a file the candidate
changed. A repair then sends every open request on that candidate, plus `--prompt` if you
give one; `--feedback ID` sends only the requests you name.

```bash
syncmill room feedback add <candidate-id> --kind change --file calc.py --text "keep the old name"
syncmill room feedback add <candidate-id> --kind question --text "why a second cache?"
syncmill room feedback list <room-id>
syncmill room repair <candidate-id> --preview
```

Writing feedback calls no provider and changes neither the room's state nor its revision.
Its text goes only to the repaired member's prompt: not to the round's stored prompt, the
room's event log or shared memory (an agent may still quote it in its own output).
`feedback list` shows each request's status, worked out from the records each time:

- `open`: not sent yet, or only sent by repairs that failed. The next repair sends it again.
- `sent`: a completed repair of this candidate received it.
- `addressed`, `not-addressed`, `withdrawn`: what you recorded with `feedback resolve`.
  Only you resolve a request; nothing reads an agent's output for a claim that it did.
  `addressed` and `not-addressed` name the later candidate of the same member you
  checked (`--on`).
- `unknown`: a record that cannot be trusted. It is never read as an older status. If
  the links between the room's feedback records are damaged (a record missing from the
  middle, a resolution pointing at the wrong request), every request in the room reads
  `unknown` and no more feedback can be written there.

A request stays on the candidate it was written for. Once a repair produced a newer
candidate, the old one cannot be repaired again: `feedback carry <id> --to <new-id>`
writes the request again on the new candidate as an open request, and keeps the file only
if the new candidate still changes it.

When a provider reports token usage, `room candidates` and the TUI candidate
views show it — e.g. `cache 85% (34.2k/40.1k)` — so you can see the cache
hit-rate per member per round.

Each round takes its own prompt (`room round <id> "next instruction"`, or
`--prompt-file`/`-` for multi-line input); omitting it reuses the room creation
prompt **with a visible warning**, and the round output echoes the prompt that
actually ran. `room rounds <id>` lists every round with its prompt, the TUI
room detail shows the creation prompt, and the candidate Details view shows the
round's prompt. In the TUI, `x` now opens a round modal — prompt (prefilled
with the previous all-member round's), lineage, and base candidate — instead of replaying
the creation prompt. Round prompts are also enriched with bounded shared-memory
context (the same best-effort enrichment `run`/`board` get — a broken memory
backend never blocks a round), and an **applied** candidate is written back to
shared memory tagged `room-result`, so later runs and rooms can recall it. `room recover` recovers an expired round lease only after its local
worker PID is gone. It also reconciles an `applying` room whose apply owner was
interrupted, preserving the durable run evidence and moving the room to an explicit
recovery state. It never recovers a live owner; retained worktrees and candidates
remain available for inspection.
`room prune` applies the configured count and age bounds only to terminal rooms;
start with `--dry-run` to inspect the exact ids.

### `board` — persistent work-board

Durable, structured records of team work. Requires `SYNCMILL_BOARD__ENABLED=true`
(see [The work-board](#the-work-board) for the concepts and a walkthrough).

```bash
uv run --project "$SYNCMILL_SRC" syncmill board add "<task>" [--goal <g>] [--depends-on <id>]... [--human-required]
uv run --project "$SYNCMILL_SRC" syncmill board import-review-candidates <report.json> [--goal <g>]
uv run --project "$SYNCMILL_SRC" syncmill board list [--state <s>] [--goal <g>]
uv run --project "$SYNCMILL_SRC" syncmill board show <id>
uv run --project "$SYNCMILL_SRC" syncmill board run [--id <id> | --loop] [--goal <g>] [-s <strategy>] [-a <agent>] [--team <name>]
uv run --project "$SYNCMILL_SRC" syncmill board update <id> [--state <s>] [--evidence <ref>] [--sign-off] [--note <text>] [--clear-human-required]
uv run --project "$SYNCMILL_SRC" syncmill board decide "<text>" [--scope <goal>] [--supersedes <id>]
uv run --project "$SYNCMILL_SRC" syncmill board decisions [--goal <g>]
uv run --project "$SYNCMILL_SRC" syncmill board stats
uv run --project "$SYNCMILL_SRC" syncmill board compact [--older-than <seconds>]
```

| Subcommand  | What it does                                                                                                                                                                                                        |
|-------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `add`       | Add a `planned` item. `--depends-on` (repeatable) keeps it undispatchable until every dependency is `done`; `--human-required` excludes it from auto-dispatch.                                                       |
| `import-review-candidates` | Import a Tracegraph v1 report as idempotent `review`, human-required items. It validates the complete batch first and never runs agents or changes policy. |
| `list`      | List items, optionally filtered by `--state` (`planned`/`running`/`blocked`/`review`/`done`) and/or `--goal`.                                                                                                        |
| `show`      | One item in full: state, evidence, handoff, and the append-only audit history.                                                                                                                                       |
| `run`       | Atomically claim an item (the next dispatchable one, or `--id`) and orchestrate it through the normal pipeline. `--loop` drains every dispatchable item (exits non-zero if any run failed); `--goal` scopes the claim to that goal and auto-applies the [team](#team-profiles) declaring it. `--id` is mutually exclusive with `--loop` and `--goal`. |
| `update`    | The **human path**: transition state, attach evidence, sign off, annotate. `--state done` **requires** `--evidence` or `--sign-off`; `running` can never be set by hand (it's owned by the claim).                    |
| `decide`    | Record a team decision agents must **not re-litigate** — injected in full into matching board runs (best-effort: a failed decisions read never blocks the item). `--scope` limits it to one goal (default: global); `--supersedes` retires an earlier decision. |
| `decisions` | List active (non-superseded) decisions, optionally for one goal (global + goal-scoped).                                                                                                                              |
| `stats`     | Team-health stats: duplicate work, stalls, false-done. See [Team-health stats](#team-health-stats-board-stats).                                                                                                      |
| `compact`   | Trim audit rows older than `--older-than` (default 30 days), folding their stats aggregates first so `board stats` is unchanged. Set `transitions_retain_seconds` under `[board]` to also trim automatically after each `board run` (off by default). |

### `dashboard` — live board TUI

A live terminal UI over the work-board: a polling item table, a detail pane, a stats
overlay, read-only run reports, and the human-path edits bound to keys. Requires the
board enabled **and** an interactive terminal — there is no fallback (like `session`,
the TUI *is* the feature).

```bash
uv run --project "$SYNCMILL_SRC" syncmill dashboard                # poll every 2s
uv run --project "$SYNCMILL_SRC" syncmill dashboard --refresh 0.5  # faster polling (minimum 0.5s)
```

| Key | Action                                                                    |
|-----|---------------------------------------------------------------------------|
| `r` | Refresh now.                                                              |
| `f` | Cycle the state filter.                                                   |
| `e` | Update the selected item (the `board update` form — done gate enforced).  |
| `u` | Unblock the selected item.                                                |
| `h` | Clear its human-required flag.                                            |
| `s` | Stats overlay (`board stats`).                                            |
| `t` | TEAM pane (see [Team profiles](#team-profiles)).                          |
| `p` | REPORT pane: recorded runs newest-first; `r` refreshes while it is open.   |
| `q` | Quit.                                                                     |

Every edit goes through the same rules as `board update`. The dashboard reads reports
from `[integration.report].runs_dir` even when recording is currently disabled; the
highlighted detail is identical to `report show`. It never touches agents or memory.

### `tui` — full board command center

`syncmill tui` is a separate seven-tab UI for **Board, Runs, Reports, Teams, Status,
Sessions, and Rooms**. Unlike `dashboard`, it still opens when the board is disabled
or broken;
the Board tab shows how to enable/fix it, while the other tabs remain usable.
Browsing and editing remain available on non-POSIX systems. Detached `x`/`g`
execution, reconnect, and Runs `k`/`K` control require POSIX `flock`, Unix sockets,
and process-group signals; use `syncmill board run` directly on non-POSIX systems.
The Korean [screen-by-screen TUI guide](tui-guide.ko.md) documents all eleven
normal screen states, empty/limited/degraded states, action boundaries, and
actual 120×40 renders.

```bash
uv run --project "$SYNCMILL_SRC" syncmill tui                # poll every 2s
uv run --project "$SYNCMILL_SRC" syncmill tui --refresh 0.5  # minimum 0.5s
uv run --project "$SYNCMILL_SRC" syncmill tui --tab rooms    # open on a specific tab
```

`--tab auto` (the default) opens the first available surface in the order
**Rooms → Board → Runs → Status** — a tab counts as available when its feature
is enabled and its store actually opened. An explicit `--tab` is always
honored; an unavailable choice shows that tab's usual limited-mode banner.

Use `1`–`7` to switch tabs; switching focuses the tab's list and updates the
action bar at the bottom, which shows only the active tab's live keys (plus
the always-available `r`/`?`/`q`). The Board tab adds/imports/updates items,
manages team decisions, and starts either the selected planned item (`x`) or a
goal/all queue (`g`). Starting a job requires an explicit cost/quota
confirmation. Targeted runs may bypass dependency and human-required queue
gates; the confirmation calls this out.

The Runs tab has two sub-views, toggled with `v`: **Operations** (the detached
TUI-managed jobs, as before) and **Artifacts** (the durable run artifacts
`syncmill runs list` shows). In Artifacts, `d` toggles between the summary and
the preserved diff, `g` applies a pending run via a durable detached worker
(same confirmation and fencing as the CLI `apply --detach`), and `k` discards
a pending run. A successful Sessions checkpoint (`c`) now lands directly on
Runs → Artifacts with the new run selected for review. A run directory the pane
could not read is counted in the status line (`DEGRADED: N unreadable`) rather
than hidden, and when none is readable the pane lists the names and reasons.

Creating a Room with `a` records its prompt and members but makes no provider
call; member calls and cost begin only when `x` starts a round. In Rooms, the
selected candidate has three views: `d` **Diff** (the digest-
bound patch, paged — press `d` again to load more of a truncated patch, with
binary content marked), `o` **Output** (state, error, and gate first, then the
bounded provider output), and `m` **Details** (round, attempt, duration, exit
code, per-check gate results, files, digests, and truncation state). A
completed candidate opens on Diff; a failed one opens on Output. `R` recovers
dead room workers/interrupted applies for the whole project via `room recover`,
and `k` closes the
selected room (candidates and receipts are preserved). The room pane shows its
outcome. `j` records your verdict on an applied room (`room judge`: you pick
accepted or rejected, add an optional rationale, and the verdict is bound to the
patch digest the dialog showed). `p` promotes a lesson from a judged room
(`room promote`, needs the board); the dialog shows the source the lesson will
record and refuses if the verdict changed while it was open. `x` lists the
project's approved lessons in the round dialog (see Rooms). These dialogs act on
the room they were opened for, even if the selection moves meanwhile. A verdict
recorded anywhere marks an open Compare or Details snapshot as changed.

Runs are owned by a detached manager, not Textual. Only one TUI-managed worker per
board is allowed, but ordinary external `board run` processes remain legal. Pressing
`q` closes only the UI. Reopen `syncmill tui` to reconnect to the worker and its
rolling local log. In Runs, `k` requests a cleanup-safe SIGINT; only after ten seconds
does `K` allow a separately confirmed force stop. Force stop can leave a board lease
or dirty isolated worktree that needs later inspection.

By default job state lives under `~/.syncmill/tui`, keeps 20 terminal jobs, and caps
each combined stdout/stderr log at 10 MiB. Override these with `[tui] state_dir`,
`keep_jobs`, and `log_max_bytes` (or `SYNCMILL_TUI__*`). The files are private to the
local user, but logs can still contain agent output—treat that directory as sensitive.

---

## Configuration

Config resolves from three layers, **highest priority first**:

1. **`SYNCMILL_*` environment variables** (nested fields use `__`).
2. **A project `syncmill.toml`** in the selected target Git root.
3. **Built-in defaults.**

So **env overrides the file, and the file overrides defaults** — every field stays
env-overridable. The CLI flags `--repo` / `--strategy` / `--timeout` override all
three for a single invocation.

> `--repo` means one of two things, by command. To `run` it names the repository
> to **work on**: it loads that project's `syncmill.toml` and pins `repo_root` to
> the path you passed, so the flag beats an exported `SYNCMILL_REPO_ROOT`. To the
> project commands (`diff`, `apply`, `runs *`, `room *`, `session open`,
> `doctor`, …) it names **which project's configuration to load**; that config's
> `repo_root` then resolves normally and may point at a different checkout, which
> is what lets one project direct work at another. Either way they resolve at the
> Git root of the path (defaulting to the current directory), so they work from a
> subdirectory. Commands that take no target (`agents`, `team list`,
> `report list`, `board *`, …) read `syncmill.toml` from the invocation directory
> itself and do not search upward. Invalid TOML or invalid project-state paths
> are reported instead of silently falling back to caller configuration.
>
> The one exception is the legacy `session start --repo`, which takes the path
> only as the interactive agent's working directory and resolves its own config
> (including `agent_priority`) from the invocation directory. `session open
> --workspace isolated` reads the target project's configuration.

### Environment variables

| Variable                            | Default                       | Meaning                                                   |
|-------------------------------------|-------------------------------|-----------------------------------------------------------|
| `SYNCMILL_AGENT_PRIORITY`           | `["claude","codex","kimi-code"]` | Agent order (JSON list).                                |
| `SYNCMILL_DEFAULT_STRATEGY`         | `route`                       | `route`·`pipeline`·`compete`·`council`·`decompose`.       |
| `SYNCMILL_REPO_ROOT`                | `.`                           | Default target repo.                                      |
| `SYNCMILL_MEMORY__BACKEND`          | `memtomem`                    | `memtomem`, optional `mem0`, or optional `langgraph`.     |
| `SYNCMILL_MEMORY__DB_PATH`          | `~/.memtomem/memtomem.db`     | memtomem SQLite path.                                     |
| `SYNCMILL_MEMORY__MEMORY_DIR`       | unset (memtomem default)       | Explicit memtomem Markdown directory; set with `DB_PATH` for isolation. |
| `SYNCMILL_MEMORY__MEM0__DATA_DIR`   | `~/.syncmill/mem0`            | Local mem0 history/embedded-Qdrant directory.             |
| `SYNCMILL_MEMORY__MEM0__TELEMETRY`  | `false`                       | Value used on the process's first `mem0` import.          |
| `SYNCMILL_MEMORY__LANGGRAPH__DB_PATH` | `~/.syncmill/langgraph.db`  | Persistent LangGraph SQLite store.                        |
| `SYNCMILL_CLAUDE__ENABLED`          | `true`                        | Enable/disable an agent.                                  |
| `SYNCMILL_CLAUDE__TIMEOUT_SECONDS`  | `2700`                        | Seconds one agent call may take.                          |
| `SYNCMILL_CLAUDE__MAX_TURNS`        | unset                         | Turn limit (`claude` only); unset passes none.            |
| `SYNCMILL_CLAUDE__PERMISSION_MODE`  | unset                         | `acceptEdits`: pass Claude Code that [permission mode](#what-each-agent-may-do-in-its-worktree) (`claude` only). |
| `SYNCMILL_COUNCIL__ROUNDS`          | `1`                           | Council critique rounds (≥1).                             |
| `SYNCMILL_DECOMPOSE__MAX_SUBTASKS`  | `8`                           | Max subtasks the decompose planner may produce (≥1).     |
| `SYNCMILL_MONITOR__ENABLED`         | `false`                       | Live tmux monitor for concurrent runs.                   |
| `SYNCMILL_MONITOR__SESSION_PREFIX`  | `syncmill`                    | tmux session-name prefix for monitored runs.             |
| `SYNCMILL_BOARD__ENABLED`           | `false`                       | The persistent [work-board](#the-work-board).            |
| `SYNCMILL_BOARD__DB_PATH`           | `~/.syncmill/board.db`        | Work-board SQLite path.                                  |
| `SYNCMILL_BOARD__LEASE_TIMEOUT_SECONDS` | `1800`                    | How long a claimed (`running`) item may sit before the next `board run` reclaims it to `planned` (≥1). |
| `SYNCMILL_BOARD__STALL_SECONDS`     | `3600`                        | Aging window for `board stats` stall signals (≥1; never affects dispatch). |
| `SYNCMILL_INTEGRATION__TRACE__ENABLED` | `false`                    | Write a body-free OTLP-JSON file for the run.             |
| `SYNCMILL_INTEGRATION__TRACE__EXPORTER` | `file`                     | Use `otlp-http` to also stream completed spans to Phoenix. |
| `SYNCMILL_INTEGRATION__TRACE__ENDPOINT` | unset                      | Phoenix endpoint; falls back to `PHOENIX_COLLECTOR_ENDPOINT`, then local Phoenix. |
| `SYNCMILL_INTEGRATION__TRACE__PROJECT_NAME` | unset                  | Phoenix project; falls back to `PHOENIX_PROJECT_NAME`, then `syncmill`. |

The per-agent sub-configs (`CLAUDE`, `CODEX`, `KIMI_CODE`) all accept `ENABLED`,
`TIMEOUT_SECONDS`, and `MAX_TURNS`; `PERMISSION_MODE` is accepted for `CLAUDE` only.
Note the hyphenated agent id `kimi-code` maps to
the **underscored** env prefix `SYNCMILL_KIMI_CODE__…`.

#### Choosing the limits

`timeout_seconds` bounds one agent call, not the whole run. `route` tries agents one
after another and `council` calls each agent once per phase, so those add up: three
agents that all hang can hold a `route` run for three times the limit. A workflow also
has its own deadline (`[workflow]`), which its nodes share. The default is 45 minutes
because tasks on a real repository, with its test suite, were measured at 25 to 35. Set the
limit above what the task needs, and lower it (`--timeout 300`) for a quick question.

`max_turns` limits claude's turns and is unset by default; the timeout still applies.
Set it if you want a second bound on cost. A run stopped by either limit names the
setting to raise.

#### Getting back the work of a stopped agent

When a `route`, `compete` or `pipeline` run fails, SyncMill keeps the edits of each agent
that a timeout or turn limit stopped. The error message ends with the command that shows
them; the number is the agent's place in the run:

```bash
syncmill diff <run-id> --stopped 1
```

This is unfinished work. The run still counts as failed and `syncmill apply` refuses it.
To use the edits, write them to a new private file outside the repository, read them, and
apply them yourself from the repository's root:

```bash
patch=$(mktemp)
syncmill diff <run-id> --stopped 1 > "$patch"
less "$patch"
git apply --check --whitespace=nowarn "$patch"
git apply --whitespace=nowarn "$patch"
```

This skips the check `syncmill apply` makes that your files have not changed since the run,
and the `[gate]` commands that `syncmill apply --verify` runs.

- The diff holds every file Git does not ignore, including temporary ones the agent had
  not removed yet. Check it for secrets before you share it.
- A `pipeline` diff includes the earlier stages' edits. A diff from `syncmill continue`
  includes the edits of the run it continued if those were still waiting to be applied,
  so apply one or the other, not both.
- It is removed with the failed run, by `runs prune` or the `[runs] keep_last` limit.
- If the edits cannot be saved as a diff (over 32 MiB, or the agent created a Git
  repository inside yours), the message gives the
  path of the kept workspace instead.
- Edits are still lost when another agent finished the task, in `council` and `decompose`,
  and in workflows.

### Stream traces to Phoenix

Install the optional exporter and enable the existing trace integration:

```bash
uv sync --project "$SYNCMILL_SRC" --extra phoenix
PHOENIX_API_KEY="..." \
SYNCMILL_INTEGRATION__TRACE__ENABLED=true \
SYNCMILL_INTEGRATION__TRACE__EXPORTER=otlp-http \
uv run --project "$SYNCMILL_SRC" syncmill run "Fix the failing test"
```

By default traces land in `{SYNCMILL_INTEGRATION__REPORT__RUNS_DIR}/{run_id}/`,
the same tree the run envelope uses. Each run best-effort retains the current run
plus the newest owned SyncMill run directories up to
`SYNCMILL_INTEGRATION__REPORT__KEEP_LAST`, even when report recording is off.
Unrelated directories are untouched and do not count toward the limit, so the
physical directory total can be higher. Retention bounds owned directory count,
not size; a failed removal is warned and skipped rather than retried. Lower
`keep_last` if traces are large and check warnings if an owned directory outlives
the limit. Point
`SYNCMILL_INTEGRATION__TRACE__DIR` at
your own directory and SyncMill never deletes inside it — a directory you chose
is yours to prune.

SyncMill still writes `trace.otlp.json` atomically for Tracegraph and additionally
batches completed, body-free spans to Phoenix. Streaming has no durable spool:
network errors and queue drops are warnings recorded in the run envelope's
`trace.stream` receipt, while the agent run and local trace continue. Put the
endpoint and project in `syncmill.toml` if desired, but keep credentials in
`PHOENIX_API_KEY`; they are never trace attributes.

### Migrate between memtomem and Mem0

Stop active memory users before migrating. Planning snapshots `shared` and
`agent-runtime:*`, rejects non-empty destination namespaces, and always excludes
ephemeral `board-run:*` data:

```bash
uv run --project "$SYNCMILL_SRC" syncmill memory migration plan --from memtomem --to mem0
# Any installed pair is supported: memtomem, mem0, or langgraph.
uv run --project "$SYNCMILL_SRC" syncmill memory migration plan --from mem0 --to langgraph
uv run --project "$SYNCMILL_SRC" syncmill memory migration apply <migration-id>
uv run --project "$SYNCMILL_SRC" syncmill memory migration verify <migration-id>
uv run --project "$SYNCMILL_SRC" syncmill memory migration rollback <migration-id> --yes
```

`~/.syncmill/migrations/` must be on a **local filesystem**. `apply`, `verify`,
and `rollback` serialize on a lock file there, and `flock` over a network mount
is emulated at best and silently local-only at worst — two hosts can then both
believe they hold it, both pass the empty-destination check, and each write its
own target ids. Whichever writes `state.json` last leaves the other's imported
rows untracked: invisible to `verify` and unreachable by `rollback`.

Use repeated `--namespace` options on `plan` for an exact custom selection.
Artifacts under `~/.syncmill/migrations/` contain the immutable snapshot and a
resumable, body-free state/receipt trail. The snapshot contains memory text in
plaintext and is never auto-purged; protect the directory and manually remove an
artifact only when its receipt is no longer needed. Apply copies data without
deleting the source or changing configuration; rollback refuses any migrated
target row that has changed since verification. The plan binds the artifact to
the resolved destination path or Qdrant endpoint, collection, and history DB.
Apply, verify, and rollback fail before opening the store when the current
destination differs. Legacy schema-v1 artifacts are deliberately not rebound
from the current configuration: re-plan unapplied work and recover already
applied legacy artifacts manually using the original destination settings.
For an applied v1 artifact, retain the artifact and use the target IDs in
`state.json` as the manual-recovery ledger. Mem0's history DB is deliberately
part of the destination binding because rollback records deletion there after
removing the Qdrant row.

### `syncmill.toml`

Drop a `syncmill.toml` in the target Git root for a checked-in project baseline.
Commands that take `--repo` find it from that root, so a subdirectory works;
commands that take no target read the invocation directory only and do not search
upward, so run those from the root.
Copy [`syncmill.toml.example`](../syncmill.toml.example) to get started:

```toml
agent_priority = ["claude", "codex", "kimi-code"]
default_strategy = "compete"
repo_root = "."

[claude]
timeout_seconds = 600
# max_turns = 100
# Optional, claude only: Claude Code's mode for accepting file changes in a run's
# working directory (see "What each agent may do in its worktree").
# permission_mode = "acceptEdits"

# Per-agent tables use the FIELD name, so kimi-code is the underscored [kimi_code].
[kimi_code]
timeout_seconds = 300

# Quality gates: each entry is one command; all must exit 0 (see Optional features).
[gate]
commands = ["pytest -q", "ruff check ."]

# Circuit breaker: off by default.
[breaker]
enabled = true
failure_threshold = 3

# Capability matching: keyed by the REAL agent id, so kimi-code keeps its hyphen.
[capabilities.agents]
codex = ["python", "refactor"]
kimi-code = ["rust"]

# Persistent work-board: off by default (see "The work-board").
[board]
enabled = true
db_path = "~/.syncmill/board.db"
lease_timeout_seconds = 1800
stall_seconds = 3600
transitions_retain_seconds = 0   # >= 1: auto-trim older audit rows after each board run
```

A few things to remember:

- **Env wins.** `SYNCMILL_DEFAULT_STRATEGY=route` overrides `default_strategy` in the
  file. Overriding one nested field (e.g. `SYNCMILL_CLAUDE__TIMEOUT_SECONDS`) leaves
  the rest of that `[claude]` table intact (sources deep-merge).
- **Naming split.** Per-agent tables use the *field* name (`[kimi_code]`, underscored),
  but `[capabilities.agents]` is keyed by the *real* agent id (`kimi-code`, with the
  hyphen).
- **Typo protection.** An unknown *top-level* key in the file is rejected with a clear
  error.

---

## Optional features

These are all **off by default** — enable them only when you want them.

### Quality gates

A gate validates an agent's work **after it finishes**, by running commands against
that agent's worktree. The result is accepted only if **every** command exits 0.

```toml
[gate]
commands = ["pytest -q", "ruff check ."]
timeout_seconds = 300
```

Each entry is one command (no shell — chain checks by adding entries, not `&&`). The
gate plugs into every strategy: `route` falls back to the next agent on failure,
`compete` / `council` / `decompose` downrank failers when picking a winner, and
`pipeline` fails the chain.

A gate runs code the agent may have written (its tests, a build script), so by
default it gets no wider environment than that agent. In a run or a room it inherits the same
environment the agents get, with Git routing and SyncMill's own run variables
removed. Set `env_allowlist` to close it: the gate then gets only basic OS variables
(such as `PATH`, `HOME`, locale and temporary directories) and the exact names you
list, so a private package index can stay while provider keys and other secrets go.
`[]` keeps just the basic variables, and `syncmill apply --verify` follows the same
setting.

`--verify` (`apply` and `room apply`) needs `[gate] commands`. With none configured
it refuses before anything is applied, with the source, the run or room state and
the run artifacts left as they were, instead of applying unverified. To apply
without a check, leave `--verify` off.

With no gate, SyncMill says so instead of implying a check. `run`, `continue` and
`board run --id` print `Unverified: no quality gate ran on this result`. In `compete`,
when at least two candidates completed and no judge verdict decided it, the next line is
`With no gate, the winner is the first completed candidate in priority order, not the
result of a comparison`. That says nothing about the other candidates: no gate ran on
their code either. `apply` without `--verify` prints `Unverified: this run recorded no
quality gate commands, and --verify was not used`, or `Verification not recorded`
when the run's manifest has no usable record of its gate, which includes runs a
workflow produced. `room apply` without `--verify` reads the candidate's own gate record,
as `room compare` does, and prints `Unverified: this candidate has no quality gate
report, and --verify was not used`, or `Verification not recorded` when that record
cannot be read. A detached apply prints these in the job's log (the TUI's Runs tab).
These lines change no exit code.

```toml
[gate]
commands = ["pytest -q"]
env_allowlist = ["UV_INDEX_URL"]  # unset: inherit the agents' environment
```

### Circuit breaker

The breaker remembers **repeated** failures **across runs**. After an agent fails
`failure_threshold` times in a row, its circuit **opens** and it's skipped for
`cooldown_seconds`, then gets one trial run; any success closes it.

```toml
[breaker]
enabled = true
failure_threshold = 3
cooldown_seconds = 300
state_path = "~/.syncmill/breaker.json"
```

State persists to `state_path` (that's how "N in a row" accumulates across separate
`syncmill run` invocations). A gate rejection does **not** trip the breaker — only an
agent that fails to *run* does.

### Capability matching

Tell syncmill which agents are good at what, then hint a task to route a matching agent
first — *over* the priority baseline. It never drops agents, only re-orders them.

```toml
[capabilities.agents]
codex = ["python", "refactor"]
kimi-code = ["rust"]
```

```bash
# This run prefers an agent declaring "python", else falls back to priority order:
uv run --project "$SYNCMILL_SRC" syncmill run "Optimize the data loader" -c python
```

`--capability` is repeatable and is a no-op under `--agent` (one forced agent has no
ordering to influence).

### Difficulty-based model routing (experimental)

Pick a cheaper or stronger **provider-internal model** per run, by task
difficulty. This never changes *which* agents run, their order, capability
matching, strategy topology, gates, breaker, or winner selection — only the
model flag each built-in provider CLI receives (`claude --model`, `codex -m`,
`kimi -m`).

You own the mapping. syncmill ships no model names, never validates a selector
against a provider catalog, and passes the string verbatim as one argv token:

```toml
[model_routing]
mode = "observe"          # off (default) | observe; enforce is reserved

[model_routing.models.low]
claude = "<your-cheap-claude-selector>"
codex = "<your-cheap-codex-selector>"
kimi-code = "<your-cheap-kimi-selector>"   # the real agent id, verbatim

[model_routing.models.high]
claude = "<your-strong-claude-selector>"
```

Three ways to use it:

- **Explicit tier** — `syncmill run --difficulty low "fix the typo"` applies
  the `low` mapping immediately, even with `mode = "off"` (the flag is an
  explicit request). Agents without a mapping for that tier keep their provider
  CLI default (the compact banner reports `N cli-default`); if *no* eligible
  agent has a mapping, the run fails up front — never a silent no-op.
- **Observe** — `mode = "observe"` (or a one-off `--difficulty auto`)
  classifies the prompt with the deterministic `prompt-complexity-v1` heuristic
  and records the recommendation in the run plan (visible in `--dry-run` JSON
  and the durable manifest under `plan.model_routing`) **without passing any
  model flag**. Collect observe data before trusting automatic routing.
  Routing currently applies to **direct `syncmill run` (and its monitored
  form) plus `syncmill continue` only** — board runs, TUI jobs, and rooms
  deliberately don't route yet, even under `mode = "observe"`.
- **Continuation** — `syncmill continue` keeps **selector affinity**: it
  resumes with the selector string the parent run actually used (or no flag,
  for observe/legacy parents), even if your config changed in between. There is
  no `--difficulty` on `continue`; start a new run to change model policy.

The classifier is a conservative structural heuristic (high-risk/broad-scope
markers in English and Korean, target counts, prompt size) — not a quality
model. Unknown languages and pure code default to `medium`. One decision is
made per top-level run; council rounds, decompose subtasks, retries, and route
fallbacks all share it.

Failure semantics worth knowing:

- A syntactically valid but **unavailable selector** is an ordinary provider
  failure: route falls back to the next agent, and the circuit breaker (if
  enabled) records it like any failure. Fix the mapping and wait the configured
  `cooldown_seconds`; the next half-open attempt runs, and a success closes and
  resets the breaker. Disable the breaker temporarily only if an immediate retry
  is necessary.
- A **corrupt** stored routing block on `continue` fails closed
  (`corrupt model routing metadata`) rather than guessing.
- Rollback is config-only (`mode = "off"` or delete the section), with two
  deliberate survivors: an explicit `--difficulty` flag still applies, and
  continuations of runs that stored a selector still resume with it.

The full contract — classifier rules, decision schema, and the calibration
gates `enforce` must pass — lives in the
[difficulty routing plan](difficulty-model-routing-plan.md).

### Team profiles

A **team profile** is a named, savable bundle — an ordered agent subset, an optional
capability map, and an optional strategy — so different kinds of work can run with
different lineups without editing env vars each time.

```toml
[teams.python-team]
agents = ["codex", "claude"]     # ordered subset -> this team's priority order
strategy = "compete"             # optional; omit to inherit default_strategy
goals = ["backend", "api"]       # board goals this team owns

[teams.python-team.capabilities] # optional; omit to keep [capabilities.agents]
codex = ["python"]
```

```bash
uv run --project "$SYNCMILL_SRC" syncmill team list                       # all configured teams
uv run --project "$SYNCMILL_SRC" syncmill team show python-team           # one profile, with agent status
uv run --project "$SYNCMILL_SRC" syncmill run "Fix the API" --team python-team
```

Selecting a team replaces the run's agent lineup (subset **and** order) and, when the
profile sets them, its capabilities and strategy. An explicit `--strategy` flag still
beats the profile. The table name is the verbatim team name (hyphens fine, like
`[capabilities.agents]` keys); the env form is JSON:
`SYNCMILL_TEAMS='{"python-team": {"agents": ["codex", "claude"]}}'`.

With [the work-board](#the-work-board) enabled, a team can **own goals**:
`syncmill board run --goal backend` scopes the claim to that goal *and* automatically
applies the team that declares it (an explicit `--team` wins over the mapping). A goal
may belong to at most one team — two teams declaring the same goal is a hard config
error.

Profiles can also be **written from the CLI** — `team save` creates or replaces a
`[teams.<name>]` table in the project `syncmill.toml`, preserving every comment
elsewhere in the file (the flags define the *full* profile, so re-saving a team
replaces its table wholesale):

```bash
uv run --project "$SYNCMILL_SRC" syncmill team save python-team -a codex -a claude -s compete -g backend -c codex=python,cli
uv run --project "$SYNCMILL_SRC" syncmill team use python-team    # persist default_team — applied when no --team is passed
uv run --project "$SYNCMILL_SRC" syncmill team use --clear        # remove the persisted default
```

`team use` writes a top-level `default_team` key: `run` and `board run` apply that
team automatically when you pass no `--team` (precedence: explicit `--team` >
goal→team mapping > `default_team`). A save that would leave the file invalid — for
example a goal already owned by another team, even one currently masked by an env
override — is rejected before anything is written.

The dashboard has a matching **TEAM pane**: press `t` in `syncmill dashboard` to
list the profiles (with the default marked), `e` to edit or compose one in a form,
and `u` to toggle the highlighted team as the default — the same validation and
comment-preserving writes as `team save` / `team use`.

### Strict Toolgraph preflight (preview)

Toolgraph integration is advisory by default. To enforce the selected Toolgraph
profile before agents start, enable reporting and configure a qualified ambient
tool surface:

```toml
[integration.report]
enabled = true

[integration.toolgraph]
enabled = true
mode = "strict"
profile = "review"
control_plan_enabled = true
# control_plan_command = ["toolgraph", "control-preflight"]
candidate_tools = ["memtomem::mem_search", "syncmill::shared_read"]
unknown_policy = "block"
drift_policy = "warn"
unavailable_policy = "block"

[integration.toolgraph.agent_map]
codex = "codex"
"kimi-code" = "kimi"
```

`profile` chooses Toolgraph's rejection rules; `mode` chooses whether SyncMill
enforces them. Strict checks every participating mapped identity. Unknown
identity/tool and unavailable Toolgraph block by default, while drift warns;
each category can be changed to `block` or `warn`. Invalid or request-mismatched
evidence always blocks. Each `candidate_tools` key is `server::tool` with no other
colon in either name; any other key stops the configuration from loading, in every
mode. This checks the configured ambient MCP surface, not
individual tool calls, and `graph_generation` is not a freshness timestamp.

`control_plan_enabled = true` replaces the legacy per-identity subprocess fan-out
with one body-free batch. SyncMill declares the selected strategy's nodes,
code/model-owned edges, validator presence, timeouts, maximum calls, parallelism,
and zero cycles; it never includes prompts, gate commands, outputs, patches,
model selectors, or repository paths. Toolgraph returns one collision-safe
`graph_state` for every principal/tool evaluation. SyncMill verifies the exact
plan digest and full coverage, then writes `control-plan.json` and
`control-preflight.json` beside the run envelope. In strict mode any topology
finding blocks before a worktree or agent starts. This is static preflight, not
durable execution, runtime graph-conformance proof, or per-tool-call mediation.

Native MillFlow plans use the same contract: their validated DAG is projected and
frozen at planning time, then the stored bytes—not a projection regenerated from
current settings—are checked for every run/resume. Per-execution evidence is kept
in the workflow store and the final applyable artifact references the frozen plan
digest.

Set `mode = "advisory"` or `enabled = false` to roll back immediately. Neither one
skips the check of the `candidate_tools` keys.

---

## The work-board

A single `syncmill run` preserves its patch and conversation but does not manage a
queue. The **work-board**
turns syncmill into a system with **durable, structured records of team work** — a
persistent queue of work items, each carrying a goal, task, state, dependencies,
verification evidence, and a handoff note, stored in its own SQLite database
(`~/.syncmill/board.db`). You plan items onto the board; `board run` claims the next
one and orchestrates it through the normal pipeline; humans review and sign off.

Two boundaries keep it safe:

- **Agents never touch the board.** The Supervisor renders the claimed item into the
  prompt and parses the agent's optional status block back out — the agents stay
  simple *prompt in, result out* functions.
- **State lives on the board; knowledge lives in shared memory.** After a board run, a
  sanitized summary of the result is written to `shared` (tagged
  `board-result:<item-id>`), so later runs — board or not — can find it. Like all
  memory writes this is best-effort: if shared memory is unavailable, the board still
  records the outcome and the CLI warns that the summary may not have reached `shared`.
  During the run itself, the agents' working notes go to a private per-run scratch
  area instead of `shared`. The board database records ownership of every scratch
  namespace when it claims an item. After an outcome or an empty claim, syncmill
  best-effort deletes up to 100 oldest eligible namespaces, then tombstones only
  deletions acknowledged by memory; failures remain eligible with retry backoff.
  The GC loop has a cooperative 30-second budget. The memtomem adapter locks owned
  legacy/native day files across all configured roots and removes files before rows.
  It refuses unprovable ownership, more than 256 source locks, or insufficient process
  descriptor headroom; incomplete deletion stays retryable. A normal live claim is protected.
  If stale recovery reclaims a merely slow run, that namespace gets one further lease
  interval of grace but can still be collected after the grace expires. Its fenced board
  write is already discarded, memory is advisory, and a later scratch write recreates the
  namespace. The exiting run reactivates its ledger row in a `finally` block so a late
  write can be retried by a later sweep; a process killed between that write and the
  finalizer can still leave residue. Scratch written before v0.1.3 may live in shared
  daily files without distinguishable namespace ownership and cannot be swept safely.
  Back up and review any such file before manual cleanup because removing it can also
  remove shared knowledge. See the [audit and recovery notes](improvement-roadmap-2026-09-08.ko.md).

The board is **off by default**. Enable it with `SYNCMILL_BOARD__ENABLED=true` (or
`[board] enabled = true` in `syncmill.toml`); without that, every `board` command
fails with:

```text
Error: the work-board is disabled — enable it with SYNCMILL_BOARD__ENABLED=true (or [board] enabled=true in syncmill.toml).
```

### Item states

An item moves `planned → running → (blocked | review) → done`:

| State     | Meaning                                                                                                                                  |
|-----------|-------------------------------------------------------------------------------------------------------------------------------------------|
| `planned` | Waiting. *Dispatchable* once every `--depends-on` dependency is `done` and it isn't marked `--human-required`. Items dispatch oldest-first. |
| `running` | Claimed by a `board run`. The claim is **atomic** — two concurrent runners can never grab the same item. You can't set `running` by hand; if the claiming run dies, the **next `board run`** reclaims the item to `planned` once `lease_timeout_seconds` (default 30 min) has passed. |
| `blocked` | The run failed or crashed, or the agent reported it can't proceed. A crash also flags the item human-required.                              |
| `review`  | Completed work or an imported finding is awaiting **human verification**.                                                                  |
| `done`    | Finished **and verified**.                                                                                                                  |

**`review` vs `done` is the load-bearing distinction.** Marking an item `done`
requires verification — a passing quality-gate result recorded during the run, a
`--evidence` reference, or a human `--sign-off`. A bare `board update <id> --state
done` is rejected:

```text
Error: cannot mark item <id> done without verification — attach passing evidence (--evidence) or a human sign-off (--sign-off)
```

Even an agent that *claims* it's done is only recorded as `review` unless the run
itself produced passing verification (e.g. a [quality gate](#quality-gates)).

### Importing Tracegraph review candidates

Tracegraph can export a body-free failure-pattern report containing only a run id,
versioned pattern id, qualified tool key, and normalized-artifact digest. Import it
without installing Tracegraph in SyncMill's environment:

```bash
uv run --project "$SYNCMILL_SRC" syncmill board import-review-candidates candidates.json
uv run --project "$SYNCMILL_SRC" syncmill board list --state review --goal tracegraph-review
uv run --project "$SYNCMILL_SRC" syncmill report show <run-id>  # optional, when the original report is retained
```

Each exact candidate gets a deterministic item id, so importing the same report
again skips the existing item without reopening it. The Tracegraph digest is stored
as **non-passing** evidence: it proves why review is needed, not that review is done.
Imported items are `human-required` and cannot be claimed by `board run`. Resolve one
through the existing human path:

```bash
uv run --project "$SYNCMILL_SRC" syncmill board update <id> --state done --sign-off \
  --clear-human-required --note "dismissed: false positive"
```

The `run_id` is only a join key to a retained SyncMill report. Import does not require
that report, invoke Toolgraph, reinterpret strict P3.1 decisions, or modify unknown,
drift, availability, breaker, capability, manifest, priority, or rerun policy.

### A lifecycle walkthrough

```bash
export SYNCMILL_BOARD__ENABLED=true

# Plan the work (the second item waits for the first).
uv run --project "$SYNCMILL_SRC" syncmill board add "Design the API schema" --goal backend
uv run --project "$SYNCMILL_SRC" syncmill board add "Implement the endpoints" --goal backend --depends-on <id-of-first>

# Record a constraint agents must respect (see Decisions below).
uv run --project "$SYNCMILL_SRC" syncmill board decide "REST only, no GraphQL" --scope backend

# Work the board: claim the next dispatchable item and orchestrate it.
uv run --project "$SYNCMILL_SRC" syncmill board run                 # one item
uv run --project "$SYNCMILL_SRC" syncmill board run --loop          # drain everything dispatchable
uv run --project "$SYNCMILL_SRC" syncmill board run --goal backend  # only this goal (auto-applies its team)

# Inspect: state, evidence, and the append-only audit history.
uv run --project "$SYNCMILL_SRC" syncmill board list --state review
uv run --project "$SYNCMILL_SRC" syncmill board show <id>

# Human review: promote verified work to done.
uv run --project "$SYNCMILL_SRC" syncmill board update <id> --state done --sign-off
uv run --project "$SYNCMILL_SRC" syncmill board update <id> --state done --evidence "https://ci.example.com/run/123"
```

A completed run lands in `review`; a failed one in `blocked`. `board run` accepts the
same `-s`/`--strategy`, `-a`/`--agent`, and `--team` selection as `run`. With a
[quality gate](#quality-gates) configured, a gate that passes during the run counts as
verification — so an agent that reports `"state": "done"` (see below) can land there
directly.

### Decisions — settle it once

`board decide` records a decision the team must **not re-litigate**. Active decisions
are injected **deterministically, in full**, into every board run whose item matches
the scope (global by default, or one goal via `--scope`) — never via fuzzy memory
recall. (The injection is advisory prompt enrichment: if the decisions can't be read,
the run proceeds without them rather than blocking the item.)

```bash
uv run --project "$SYNCMILL_SRC" syncmill board decide "Use uv, never pip"                      # global
uv run --project "$SYNCMILL_SRC" syncmill board decide "REST only, no GraphQL" --scope backend  # one goal
uv run --project "$SYNCMILL_SRC" syncmill board decisions --goal backend                        # what applies here
uv run --project "$SYNCMILL_SRC" syncmill board decide "GraphQL for the gateway only" --supersedes <id>
```

Superseding **retires** the old decision (it stops being injected) — nothing is
deleted, so the history stays auditable.

Lessons promoted from a judged room (`room promote`, see Rooms) are decisions too,
bound to one project: they show as `[project <id>]` in `board decisions` with the room
and verdict they came from, reach only that project's board items and runs, and a
`--supersedes` replacement stays bound to the same project.

### How agents report back

The item is rendered into the agent's prompt (goal, decisions, inputs, any handoff
note from prior work, then the task). The agent **may** end its output with one fenced
`syncmill-board` block — every field optional:

````text
```syncmill-board
{"state": "review", "handoff": "<note for whoever picks this up next>",
 "outputs": ["<artifact or file you produced>"], "human_required": false}
```
````

`"state": "blocked"` with a `"blocked_reason"` flags a dead end; `"human_required":
true` calls for a person. Requesting `"done"` only sticks when the run produced
passing verification — otherwise it's recorded as `review`. The block is advisory and
parsed defensively: a malformed block never fails a good run, and it's stripped before
the result summary is shared to memory.

### Team-health stats (`board stats`)

`board stats` computes team-health signals from the items and their audit history:

```text
items: 3
  by state:  done=1  planned=2
  reclaimed (stale-lease):  0
  redispatched (work redone):  0
  false-done (done, unverified):  0
  blocked > 3600s:  0
  human-required > 3600s:  0
  dropped handoffs > 3600s:  0
```

- **reclaimed (stale-lease)** — claims that died and were recovered to `planned`.
- **redispatched** — items claimed more than once, i.e. work that had to be redone.
- **false-done** — `done` items with no passing evidence (an integrity alarm; the done
  gate makes this impossible through normal paths).
- **blocked / human-required / dropped handoffs** — items sitting untouched past
  `stall_seconds` (default 1 h) in a state that needs attention.

### Watching and sharing the board

- **[`dashboard`](#dashboard--live-board-tui)** — a live TUI over the board, with the
  human-path edits on keys.
- **[`serve`](#serve--read-only-mcp-gateway)** — exposes `board_list` / `board_get` /
  `board_stats` read-only to external MCP clients alongside the shared-memory tools.

---

## Common workflows

### Live monitoring (`--monitor`)

Watch a **concurrent** run unfold live in tmux — one pane per agent, auto-attached:

```bash
uv run --project "$SYNCMILL_SRC" syncmill run "Design the caching layer" -s compete --monitor
```

It applies only to the concurrent strategies (`compete`, `council`, `decompose`). For a
sequential strategy, a non-interactive terminal, or a missing tmux, it prints a notice
and runs normally — the monitor is a convenience, never required. Detach with
`Ctrl-b d` to leave the run going in tmux; reattach with the printed `tmux attach -t …`.
Enable it persistently with `SYNCMILL_MONITOR__ENABLED=true`.

> Note: `claude` emits one final result blob (no live stream), so its pane fills at
> completion, while `codex` / `kimi-code` stream as they go.

### Interactive collaboration

You can drive **one agent yourself** (interactively) while syncmill orchestrates the
rest. This is useful because interactive use may be billed differently from programmatic
runs. The two sides meet **only through `shared` memory** — syncmill never invokes your
interactive agent.

```bash
# Terminal A: you drive claude interactively (durable tmux session)
uv run --project "$SYNCMILL_SRC" syncmill session start claude

# Terminal B: syncmill orchestrates the others
uv run --project "$SYNCMILL_SRC" syncmill run "Build the feature" --exclude claude
```

For general recall, **target the `shared` namespace explicitly**,
because the interactive agent's default namespace is cwd-scoped (which syncmill doesn't
read). `session start` prints the exact contract:

- **Write** so syncmill sees it: `mem_add(content=..., namespace="shared")`.
- **Read** syncmill's results: `mem_agent_search(query=..., include_shared=True)`.

**Both sides must point at the same memory store.** An initialized project that leaves
`[memory]` at its defaults has syncmill write to `<repo>/.syncmill/memory`, while an
unconfigured memtomem MCP server in the interactive session uses `~/.memtomem` — two
stores, and neither side sees the other's notes. For a project you collaborate on
interactively, point syncmill at memtomem's default store in `syncmill.toml` (set
**both** values):

```toml
[memory]
db_path = "~/.memtomem/memtomem.db"
memory_dir = "~/.memtomem/memories"
```

This project's syncmill records then live in the global memtomem store, shared with any
other project that uses it.

Follow-up phases require a matching artifact-kind tag on the shared note:

| Phase | Eligible tags (any one matches) |
|---|---|
| Pipeline stage 2 onward | `pipeline-stage` |
| Decompose subtask execution | `decompose-plan`, `decompose-subtask` |
| Decompose synthesis | `decompose-subtask` |
| Council first critique | `council-proposal` |
| Council later critiques and synthesis | `council-proposal`, `council-critique` |

Untagged notes and notes tagged only `task-result` or `board-result:*` remain
eligible in route/compete, rooms and initial strategy phases, but are excluded
from the filtered phases above. This also applies to the global `shared` side
of a board run's search. Matching tags make a note eligible, not guaranteed to
appear: relevance ranking and the 3,800-byte context budget still apply. Wider
result windows favor coverage over excerpt depth. A backend without tag-filter
support falls back to general recall and reports degraded memory status.
None of this limits the current run's own earlier results, which later phases receive
directly and in full.

Collaboration is via shared *knowledge*, not file merges: your interactive edits land in
your real working tree, while syncmill's agents work in isolated worktrees.

### Running a team off the board

Combine [the work-board](#the-work-board) and [team profiles](#team-profiles) to run a
standing team against a queue of goal-scoped work:

```bash
export SYNCMILL_BOARD__ENABLED=true

# One-time setup: a team that owns the "backend" goal, and a standing decision.
uv run --project "$SYNCMILL_SRC" syncmill team save python-team -a codex -a claude -s compete -g backend
uv run --project "$SYNCMILL_SRC" syncmill board decide "REST only, no GraphQL" --scope backend

# Plan the work.
uv run --project "$SYNCMILL_SRC" syncmill board add "Design the API schema" --goal backend
uv run --project "$SYNCMILL_SRC" syncmill board add "Implement the endpoints" --goal backend --depends-on <first-id>

# Terminal A: watch (and review) live.
uv run --project "$SYNCMILL_SRC" syncmill dashboard

# Terminal B: drain the backend queue — python-team is applied automatically.
uv run --project "$SYNCMILL_SRC" syncmill board run --loop --goal backend
```

Completed items land in `review`; promote them from the dashboard (`e`) or with
`board update <id> --state done --sign-off` once you've verified the work.

### Sharing memory with other tools (`serve`)

If you want an external MCP client (your editor, another Claude Code session) to
*read* syncmill's shared knowledge, run the gateway and register it — see
[`serve`](#serve--read-only-mcp-gateway) above.

---

## Troubleshooting

| Symptom                                                          | What it means / what to do                                                                                          |
|-----------------------------------------------------------------|--------------------------------------------------------------------------------------------------------------------|
| `memory unavailable — continuing without shared context`        | The selected backend could not initialize. For memtomem, check `~/.memtomem/config.json`; for mem0, install `syncmill[mem0]`, allow the first model download, and verify Qdrant/embedder dimensions. If local Qdrant says the storage folder is already accessed, stop the other process or configure a Qdrant server URL. The task still ran — use `syncmill status` to inspect. |
| An agent is skipped / "All agents failed:"                       | The binary may be missing, logged out, or disabled. Check `syncmill agents`; ensure the CLI is on `PATH` and authenticated. |
| `circuit breaker state unavailable`                             | The breaker's state file was unreadable; it tracked nothing this run but the task still ran. Check `state_path` permissions. |
| `unknown strategy: …`                                           | A bad `--strategy` or `SYNCMILL_DEFAULT_STRATEGY`. Valid: `route`, `pipeline`, `compete`, `council`, `decompose`.   |
| `--monitor` ran without the live view                           | `--monitor` needs a concurrent strategy, a real terminal (TTY), and tmux installed. The notice says which is missing. |
| `session needs tmux …`                                          | `session` *is* the tmux feature — install tmux (and run `start`/`attach` from a real terminal).                     |
| `the work-board is disabled — enable it with SYNCMILL_BOARD__ENABLED=true …` | Every `board` command (and `dashboard`) needs the board enabled — export the env var or set `[board] enabled = true` in `syncmill.toml`. |
| `cannot mark item … done without verification — …`              | The done gate: `done` means *done and verified*. Pass `--evidence <ref>` or `--sign-off` with `--state done`.        |
| `dashboard needs an interactive terminal (stdout is not a TTY).` | Run `syncmill dashboard` from a real terminal — like `session`, the TUI has no non-interactive fallback.            |
| A prompt starting with `-` is misparsed                         | Put `--` before it: `syncmill run -- "--fix the parser"`.                                                           |
| A retained `~/.syncmill/workspaces/<run-id>` directory          | It may belong to a live run, be intentionally recovery-marked, or be killed-run residue. Do not remove a live path. The next normal run sweeps owned killed residue once the owner is dead; recovery-marked paths stay for manual inspection. If a reused PID is holding residue, `[workspace] stale_seconds` sets the backstop (default a week, minimum an hour). |

---

*Want the internals?* The architecture and design invariants live in
[CLAUDE.md](../CLAUDE.md); the reasoning behind every strategy and module lives in
[docs/architecture/](architecture/README.md).
