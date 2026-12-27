# Developer Pipeline Guide

khonliang-developer is the development lifecycle authority for the khonliang
workspace. It turns FRs into work units, work units into milestones/specs, and
implementation progress into durable state.

Researcher is the evidence and ingestion authority. Developer asks researcher
for paper/context evidence through the bus, but active FR state lives in
developer.

## Quick Start

- `next_work_unit(target="", max_frs=5)` — return the highest-ranked FR bundle.
- `prepare_development_handoff(...)` — produce a compact bundle, milestone,
  draft spec, and scope review for implementation.
- `run_tests(project, target="", detail="brief")` — run pytest and return a
  distilled digest.
- `create_session_checkpoint(fr_id, cwd, ...)` — capture durable work state
  before idle, exit, or handoff.
- `resume_session_checkpoint(checkpoint, cwd, ...)` — rebuild launch context
  and detect stale git/PR state.
- `audit_repo_hygiene(repo_path)` — inspect docs drift, stale paths, config
  hygiene, and test commands.
- `apply_repo_hygiene_plan(repo_path)` — write the generated audit artifact.
- `pr_ready(repo, pr_number)` — summarize GitHub review and merge readiness.
- `update_fr_status(fr_id, status, branch="", notes="")` — record lifecycle
  progress.
- `developer_guide()` — return this guide.

Use `detail="compact"` for tight agent loops, `detail="brief"` for normal
work, and `detail="full"` only when the caller explicitly needs body content.

### Runtime Availability

This guide is shared by two runtimes:

- Bus-native agent runtime: supports the broader developer workflow skills
  described in this guide, including `next_work_unit`,
  `prepare_development_handoff`, `run_tests`, `create_session_checkpoint`,
  `resume_session_checkpoint`, `audit_repo_hygiene`,
  `apply_repo_hygiene_plan`, `pr_ready`, `update_fr_status`, and the
  FR/milestone lifecycle operations below.
- Direct MCP compatibility server: supports only the compatibility tool subset:
  `read_spec`, `traverse_milestone`, `list_specs`, `health_check`, and
  `developer_guide`.

If you are connected through the direct MCP compatibility server, do not call
bus-native workflow skills unless that server explicitly registers them.

## FR Lifecycle

Developer owns FR storage and dependency state.

- `promote_fr` creates FRs in developer's store.
- `get_fr_local` and `list_frs_local` read developer-owned FRs.
- `update_fr`, `update_fr_status`, `set_fr_dependency`, and `merge_frs` mutate
  developer state.
- `migrate_frs_from_researcher` performs one-way migration of old researcher
  FRs while preserving IDs and redirects.

Old researcher FR IDs may still appear in papers, specs, or prior notes. Do
not discard those IDs. Migrate them into developer before executing against
them so references remain stable.

## Work Units And Milestones

Developer clusters ready FRs into implementation bundles:

- `work_units` lists ranked bundles.
- `next_work_unit` picks the highest-priority ready bundle.
- `propose_milestone_from_work_unit` persists a milestone for a bundle.
- `draft_spec_from_milestone` returns the deterministic draft spec.
- `review_milestone_scope` flags duplicate scope or review-only FRs.
- `prepare_development_handoff` combines those steps for a running session.

The target shape is:

```text
FR bundle -> milestone unit -> draft spec -> implementation -> tests -> PR -> completed FRs
```

Developer should give the coding session enough context to implement without
rediscovering the problem.

## Spec And Milestone Reading

- `list_specs(project)` discovers spec files under the configured project repo.
- `read_spec(path, detail="brief")` parses metadata, sections, and FR refs.
- `traverse_milestone(path)` walks milestone docs back to specs and FRs.

Specs use lightweight markdown metadata:

```markdown
# MS-01: Title

**FR:** `fr_developer_28a11ce2`
**Priority:** high
**Status:** approved
```

## Researcher Boundary

Developer uses researcher for evidence/context only:

- `get_paper_context(query)` asks researcher through the bus.
- Spec evaluation can compare decisions against corpus context.
- Researcher should not be the active FR lifecycle owner.

If a task requires ingestion, paper fetching, RSS, or idea distillation, route
that to researcher. If a task requires FR status, work planning, Git/GitHub, or
implementation handoff, keep it in developer.

## Git, GitHub, And Tests

Developer exposes native Git skills for status, diff, branches, staging,
commits, and checkout operations. It also exposes PR readiness checks and pytest
digests.

Prefer `run_tests` over raw pytest output in long LLM sessions. Raw logs should
be stored as artifacts or files; the prompt should receive a compact failure
summary and a reference.

### Laptop sessions on the development host

1. Register the root of an existing non-bare checkout with `dev_repos_register`.
2. Call `workspace_create(repo, branch, base="main")` and keep both its
   workspace ID and absolute path.
3. Use `workspace_read`, `workspace_list_files`, `workspace_patch`, and
   `workspace_write` with the workspace ID. Use `workspace_command` for
   inspection and static checks; use `workspace_run(workspace, check="act")`
   for CI checks. Set the MCP timeout above the configured runner timeout
   plus transport overhead (e.g. 960s for a 900s check).
4. Pass the absolute workspace path as `cwd` to `git_pr_commit_push`, then
   call `maybe_update_pr` from the clean worktree. Set `set_upstream=true` on
   the first push. Use `workspace_status` and `workspace_remove` to inspect
   and clean up the worktree. By default `workspace_remove` also deletes its
   local branch if it has no upstream and either still points at the commit
   from workspace creation or is fully merged into the registered default
   branch. Pass `delete_branch=false` to keep it. The result reports whether
   the branch was deleted or why it was kept.

Git skills, `review_staged_diff`, and session checkpoints require `cwd` inside
a registered source repo or a verified linked worktree under the host
workspace root; other locations return `cwd_not_allowed`. Git invoked from
a host worktree disables hooks, filesystem monitors, configured filter
drivers, and system Git config. Global credential helpers and URL rewrites
remain available.
`git_commit` requires `allow_main=true` on main or master.

### Command tiers

| Tier / backend | Use | Boundary |
| --- | --- | --- |
| 0 / `workspace_command` | Canned Git inspection, Ruff checks, and bytecode compilation | Validated arguments; the defaults do not execute repository code. Commands run locally, not in a sandbox. |
| 1 / `systemd` | `workspace_run` or `run_tests` for checks that execute repository code | The runner isolates filesystem writes, processes, and loopback/Unix sockets, and limits resources and runtime. Outbound Internet may be allowed by the check catalog. |
| 1 / `none` | Explicit compatibility mode, without a runner socket | Minimal environment and timeout only. Repository code still has the agent account's filesystem and network access. Use only with trusted callers and repositories. |
| 2 / gateway | Everything not in tiers 0 or 1 | Submit a gateway `shell_exec` plan for approval. Approved commands run as the operator account without the tier 1 sandbox. |

Use `workspace_command_list()` to see configured commands, including commands
unavailable because their executable was missing when the config loaded.
The default `workspace_command(workspace, command, args=[])` catalog accepts:

- `git_status`, `ruff_format_check`: no arguments.
- `git_diff`: no arguments, `["--stat"]`, `["--cached"]`, or one relative path.
- `git_log`: no arguments or `["-n", "N"]` with a positive integer.
- `git_show`: one lowercase 7–40 digit hexadecimal commit ID or `HEAD~N`.
- `ruff_check`, `compileall`: optional workspace-relative paths; defaults to the worktree.

Use `workspace_run(workspace, check="venv_setup")` to prepare a fresh
worktree before running `pytest`. This systemd-only check creates `.venv`
and installs the project in editable mode with the `test` extra. It needs
outbound network access in the runner catalog. To use another extra, pass
`extra_args=["name"]` with a name matching `[a-z0-9][a-z0-9_-]*`.

For other tier 1 checks, pytest accepts relative paths or node IDs, `-x`,
and `-k <expression>`; act accepts `-j <job>` and defaults to `-j test` with
`systemd`. `run_tests` applies the same pytest argument schema and returns
a digest. With `systemd`, pass `workspace=<workspace ID>` if the
configured `project.repo` is not already a linked worktree under
`host_workspace_root`. The runner catalog sets execution timeouts;
`run_tests(timeout_s=...)` only changes the local compatibility timeout.
A configured runner that is unavailable never triggers local execution.

## PR Review Iteration Loop

Captured 2026-05-03 from a 13+9-pass cross-vendor (Claude → Copilot)
dogfood on khonliang-bus#28 + khonliang-researcher#37. Six gotchas
must be true or each pass wastes round-trips.

1. **Filter comments by `created_at`, not `commit_id`.** GitHub
   re-anchors prior threads to the new HEAD when the target lines
   are unchanged, so `commit_id == HEAD` returns every still-active
   thread (~20 on a deep PR), not the 3-5 new ones from the latest
   review. Use `select(.created_at > "<prior-push-time>")`.
2. **Two API calls per pass, not one.** `pulls/N/comments` returns
   inline-diff threads only. The PR-thread (where Copilot posts a
   "nothing more to say" saturation message) lives at
   `issues/N/comments`. Skipping the second call misses
   saturation events entirely.
3. **`gh api .../comments` does NOT paginate by default** — pass
   `--paginate`. The default is the GitHub API's per-page limit
   (30 items); a deep PR with 30+ comments silently returns only
   the first page otherwise.
4. **Saturation has two shapes.** (a) The literal "nothing more to
   say" issue-thread comment; (b) the same findings restated across
   passes with no genuinely new ones (post-defer-receipt
   restatements). Both signal admin-merge — but (b) requires that
   you've actually filed the deferral receipts, not just promised to.
5. **Verify deferral claims with file-evidence before merge.** If
   you write "FR for X is already filed" in a PR comment, check
   first. Use `file_bug` (NOT `draft_fr_from_request` — that
   hallucinates scope at the time of writing) to capture a
   verifiable `bug_id` at deferral time, then paste the id in the
   PR thread response. Real-world failure: a pass-9 PR comment
   claimed "FRs already filed" — none existed; cross-check at
   pass-10 caught it; four `bug_*` ids filed retroactively before
   admin-merge.
6. **Bus-event filter axis** for `bus_wait_for_event`:
   `response.event.payload.summary.{repo, pr_number, review_state,
   review_author, delivery_id}`. Three topics needed:
   `github.pull_request_review.submitted`,
   `github.pull_request_review_comment.created`,
   `github.issue_comment.created`. Skipping the third misses
   saturation events. `cursor=now` (`fr_bus_3db58f0b`) skips
   backlog replay; an older bus build silently no-ops the field
   so a fresh subscriber still replays the full history.

Bus-API call shape gotchas surfaced by the same dogfood:
- `/v1/request` ``operation`` field is the SKILL NAME itself,
  not `"skill"` / `"call"` / `"invoke"`. The first three return
  `unknown operation: <x>`; only the actual skill name dispatches.
- `list_frs` only filters on `status`, `target`, and
  `include_all`. The richer filter set (including `project`)
  lives on `list_frs_local`. Neither variant takes a free-text
  / keyword filter (`q=...`, `keyword=...`) — those are silently
  dropped and the full result set comes back. Filter locally on
  the returned FR list when the supported fields aren't enough.
- `draft_fr_from_request` hallucinates scope (e.g. produced six
  identical "Touches typing_extensions.py" lines). Use `file_bug`
  for deferral receipts; promote to FR only via a separate path
  once the receipt is honest.

## Session Checkpoints

Use checkpoints to make external LLM sessions disposable.

- `create_session_checkpoint` captures FR/work-unit metadata, branch/head,
  changed files, optional PR readiness, token/cache hygiene findings, agent
  state, and next actions.
- `resume_session_checkpoint` compares that checkpoint with current git/PR
  state and returns a compact launch briefing plus stale-state reasons.

Checkpoint before a long idle break, handoff, or context clear. Resume from the
checkpoint instead of rebuilding from raw conversation history.

## Repo Hygiene

Use repo hygiene skills before broad cleanup or documentation refresh work.

- `audit_repo_hygiene` returns compact sections: `repo_inventory`,
  `deprecated_paths`, `docs_drift`, `cleanup_plan`, `test_plan`, and
  `artifact_hints`.
- `apply_repo_hygiene_plan` writes a durable markdown audit artifact into the
  target repo. It intentionally does not delete files or rewrite README/code by
  itself.

Treat the generated audit as the implementation plan. Apply code deletion,
README edits, or config changes in focused commits with tests and review.

PR review policy for this workspace:

- Always tag `@copilot` in a PR comment when requesting review.
- Read Copilot review/comments before merging.
- Address review findings before merge.
- If branch policy blocks despite a clear Copilot pass, use the repository's
  normal admin path only after confirming the review text is clear.

## Configuration

Launch developer with an absolute config path:

```bash
.venv/bin/python -m developer.agent --id developer-primary --bus http://localhost:8787 --config /abs/path/config.yaml
```

`config.yaml` contains:

- `db_path` — developer's own SQLite file.
- `workspace_root` — parent directory for local repos; not a Git allowlist.
- `host_workspace_root` — absolute worktree directory, owned and writable by
  the developer agent user (default `~/.local/share/khonliang/workspaces`).
- `workspace_commands` — operator-defined tier 0 argv catalog. Use absolute
  executable paths that resolve under a trusted directory and never execute
  repository code.
- `trusted_exec_dirs` — absolute directories used to find default tier 0 tools
  and validate all tier 0 executables. Defaults to `/usr/local/bin`, `/usr/bin`,
  and `/bin`. Do not add repository directories or repository virtualenvs.
- `workspace_commands_enabled` / `workspace_checks_enabled` — independently
  enable tier 0 and tier 1 (both enabled by default).
- `check_backend` / `sandbox_socket` — select `systemd` with an absolute
  socket path, or `none` without a socket. Without an explicit backend, tier 1
  is unavailable unless the config has the legacy `workspace_checks` key
  and no `sandbox_socket` key; only that legacy configuration selects `none`.
  Unisolated execution logs a one-time warning.
- `workspace_checks` — local `workspace_run` argv catalog (default `pytest`
  and `act`). The runner's own catalog applies in systemd mode.
- `workspace_check_timeout_s` — local workspace command/check timeout; in
  systemd mode, developer allows this much time plus transport overhead for
  the runner's reply. Set it at least as high as the runner's longest check.
- `projects` — repo and spec directory paths.
- `models` — model names reserved for evaluation and review workflows.
- `bus` — bus endpoint used by the native agent and researcher client.
- `researcher_mcp` — compatibility connection block for direct MCP paths.

Relative paths other than `host_workspace_root`, `sandbox_socket`, and
`trusted_exec_dirs` are resolved against the config file directory. The
pipeline refuses to start if stores point at a database other than
developer's configured database.

## Context Economy

Developer should reduce context pressure, not add to it.

- Return compact structured summaries by default.
- Put large command output, test logs, specs, diffs, and handoffs in artifacts
  or durable files.
- Checkpoint long-running sessions before idle breaks and resume from the
  checkpoint in a fresh external LLM process.
- Return artifact IDs, file paths, or short digests to the LLM session.
- Keep external LLM sessions disposable: they should start, request the current
  bundle/state, work, publish progress, and exit.
