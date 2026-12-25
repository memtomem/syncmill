# Artifact filesystem boundary (#166)

> Design record for `artifacts.py`, moved verbatim from `CLAUDE.md`. `CLAUDE.md` keeps a
> short rule list for this topic; this file holds the full reasoning, history and test map.

`ArtifactStore` uses descriptor-relative `ArtifactIO` operations beneath the
canonical configured state root. Project/run IDs must be single components;
UUID-only names are not required. Directories below that root must not be
symlinks, and artifact files must be regular, singly linked files. Reads, atomic
writes, receipts, locks, and pruning share this boundary. Open directory handles
are reused within an operation and their identities rechecked before use;
public reads release their own run handles on return, including inside a held
apply lock. Mutation helpers retain their handles through the complete operation.

An explicit manifest `run_id` or `project_id` must match its location. Missing
legacy identity fields remain readable without migration or read-time writes.
Unsafe access raises `ArtifactError`; listings continue to omit invalid records, and `list_detailed` reports each omitted directory or symlink entry as a `SkippedRun` (the raw name plus a fixed reason category — never a path or manifest content; render names through `printable_name`, since run ids may carry control characters) so `runs list`/`conversations list` (a stderr notice) and the TUI Artifacts pane (`DEGRADED: N unreadable`) never present a corrupt-only store as a healthy empty one (#170). A skipped entry is never repaired, reset or pruned, and a runs root replaced mid-enumeration (`ESTALE` on the root) still raises instead of being misfiled as per-run damage.
Use `read_result` for result sidecars instead of reopening `RunArtifact.path`.
Apply/check/rollback pass the same digest-verified patch bytes to Git over stdin,
including non-UTF8 data, rather than reopening a mutable patch path. Every
`git apply` argv comes from `worktree.git_apply_argv`, which fixes
`--whitespace=nowarn` so the user's `apply.whitespace` can neither rewrite the
bytes (`fix`) nor refuse them (`error`); working-tree conversions such as
`core.autocrlf` still apply, as to any checkout of that repository. Existing
CAS, lock ordering, rollback and manual-recovery semantics remain in force.

A failed run may also hold `stopped-<n>.patch`: the unfinished diff of attempt `n`,
which a timeout or turn limit cut short. It is never the run's result. `winner.patch`
stays empty, the state stays `failed`, and apply and continue refuse the run as before.
`keep_stopped` writes the file and its manifest entry (`stopped_work`: index, agent,
digest, size, file count) under one non-blocking apply lock, and only for a `failed`
run; `stopped_patch` derives the file name from the index and checks size and digest.
Listings do not read the key, so a damaged entry cannot hide a run. The Supervisor
captures after the failed run is saved, from worktrees the strategy noted
(`WorktreePool.note_stopped`; route, compete and pipeline only). When a diff cannot be
kept (capture error, a nested Git repository, over 32 MiB, no time left, busy lock, run pruned meanwhile) it
retains the workspace instead. Either outcome is appended to the returned error text,
which `run`, `continue` and a monitored run show and a board item stores as its
blocked reason; the stored
`result.json` keeps the original error.

The configured state root and its ancestors are trusted. This boundary prevents
path traversal and symlink redirection; it is not a sandbox against an actor
with the same OS credentials who can mutate files or relocate open directories.
If the runs directory is removed/replaced, restart the TUI or reopen the store
after restoring the intended directory. Identity mismatches never silently adopt
a new directory. Supported platforms remain macOS and Linux.
