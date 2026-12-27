"""Developer as a native bus agent.

Not a from_mcp wrapper — proper @handler methods returning structured
dicts. The MCP server (developer.server) still exists for direct Claude
connections; this agent is the bus-native path.

Declares collaborative skills with the researcher agent so the bus
exposes cross-agent workflows as single tools.

Usage::

    python -m developer.agent --id developer-primary --bus http://localhost:8787 --config config.yaml
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional

from khonliang_bus import (
    BaseAgent,
    Collaboration,
    Skill,
    Welcome,
    WelcomeEntryPoint,
    handler,
)

from developer import fr_drafting
from developer import integration_scan
from developer import project_ecosystem as _project_ecosystem
from developer.git_client import GitClient, GitClientError
from developer.project_store import DEFAULT_PROJECT, ProjectDuplicateError
from developer.workspaces import (
    WorkspaceError,
    Workspaces,
    require_sandbox_workspace,
)


_PAPER_STRUCK_TOPIC = "research.paper.struck"


_WORKSPACE_ID = {
    "type": "string", "required": True, "description": "ID from workspace_create or workspace_list",
}
_WORKSPACE_PATH = {
    "type": "string", "required": True, "description": "Workspace-relative file path",
}
_WORKSPACE_SKILLS = {
    "create": ("Create a host worktree from a registered dev repo", {
        "repo": {"type": "string", "required": True, "description": "Registered dev_repos slug"},
        "branch": {"type": "string", "required": True},
        "base": {"type": "string", "default": "main"},
    }),
    "list": ("List host worktrees, optionally filtered by registered repo slug", {
        "repo": {"type": "string"},
    }),
    "remove": ("Remove a host worktree; force is required if dirty", {
        "workspace": _WORKSPACE_ID,
        "force": {"type": "boolean", "default": False},
        "delete_branch": {"type": "boolean", "default": True,
                          "description": "Delete the local branch only if it has no upstream and is merged or unchanged from creation"},
    }),
    "read": ("Read up to 512 KiB of UTF-8 text with one-based line numbers", {
        "workspace": _WORKSPACE_ID,
        "path": _WORKSPACE_PATH,
        "start_line": {"type": "integer", "default": 1},
        "end_line": {"type": "integer", "description": "Inclusive last line"},
    }),
    "write": ("Create or overwrite up to 512 KiB of UTF-8 text", {
        "workspace": _WORKSPACE_ID,
        "path": _WORKSPACE_PATH,
        "content": {"type": "string", "required": True},
    }),
    "patch": ("Replace exact text only when the occurrence count matches", {
        "workspace": _WORKSPACE_ID,
        "path": _WORKSPACE_PATH,
        "old": {"type": "string", "required": True},
        "new": {"type": "string", "required": True},
        "count": {"type": "integer", "default": 1},
    }),
    "list_files": ("List workspace-relative files, optionally matching a glob", {
        "workspace": _WORKSPACE_ID,
        "glob": {"type": "string", "default": "**/*"},
    }),
    "command_list": ("List configured tier 0 commands and their availability", {}),
    "command": ("Run a tier 0 canned command without executing repository code", {
        "workspace": _WORKSPACE_ID,
        "command": {"type": "string", "required": True},
        "args": {
            "type": "array", "items": {"type": "string"},
            "description": "Command-specific arguments; see developer_guide",
        },
    }),
    "run": ("Run a tier 1 check (pytest, act, or sandboxed venv_setup) using the configured backend. "
            "For MCP, set mcp_timeout above the check timeout (e.g. 960s for the default).", {
        "workspace": _WORKSPACE_ID,
        "check": {"type": "string", "required": True},
        "extra_args": {
            "type": "array", "items": {"type": "string"},
            "description": "pytest: -x, -k <expression>, relative paths; act: -j <job>; "
                           "venv_setup: optional extras name (default test)",
        },
    }),
    "status": ("Get Git status, branch, and ahead/behind for a host worktree", {
        "workspace": _WORKSPACE_ID,
    }),
}
_WORKSPACE_ARG_TYPES = {"string": str, "integer": int, "boolean": bool, "array": list}


# Forward reference — `_parse_json_dict` is defined further down in this
# module (lifecycle skills land ahead of it in source order). Imported via
# late name-lookup at call time, so the forward reference is fine.


def _parse_repos_arg(raw):
    """Accept comma-list, JSON list, or already-materialized list.

    Strict on JSON-shaped input: any string whose first non-space char is
    ``[`` or ``{`` is parsed as JSON. If decoding fails OR the decoded
    value isn't a list, raises :class:`ValueError`. Silently CSV-splitting
    a JSON object like ``{"path":"/x"}`` would persist a garbage path.
    """

    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        # Any JSON-shaped string is parsed strictly; both '[...]' and
        # '{...}' must decode to a list or we raise. Prevents a JSON
        # object from silently falling through to CSV and producing a
        # single-element list with the raw object string as a path.
        if s.startswith("[") or s.startswith("{"):
            try:
                parsed = json.loads(s)
            except json.JSONDecodeError as e:
                raise ValueError(f"repos is not valid JSON: {e}") from e
            if not isinstance(parsed, list):
                raise ValueError(
                    f"repos JSON must be a list (got {type(parsed).__name__})"
                )
            return parsed
        # Comma-separated path list fallback (non-JSON-shaped string).
        return [piece.strip() for piece in s.split(",") if piece.strip()]
    # Explicitly reject a dict — ProjectStore.create iterates its arg, and
    # iterating a dict yields the keys as "paths", persisting garbage.
    if isinstance(raw, dict):
        raise ValueError(
            "repos must be a list of paths / dicts, not a bare dict "
            "(pass a JSON list or wrap in [...])"
        )
    # Unknown shape — delegate rejection to ProjectStore.create() which
    # raises TypeError for non-str/dict/RepoRef entries.
    return raw


# (Removed duplicate `_parse_json_object_arg` — use `_parse_json_dict`
# defined later in this file. That helper returns either a parsed dict
# or a one-key {"error": "..."} dict; handlers translate the error-shape
# into the structured {error: ...} response path. One JSON-object-parse
# convention for the whole module.)

logger = logging.getLogger(__name__)

# Mirrors store's read-side clamp (khonliang-store store/local_store.py
# HARD_MAX_CHARS=20000) so run_tests can flag at write time whether a
# caller reading the artifact back via the default artifact_get will hit
# truncation, without importing the store package as a dependency.
_STORE_READ_CAP_CHARS = 20_000


def _unwrap(envelope: Any) -> Any:
    """Pull the inner payload from a bus request envelope.

    ``self.request`` wraps a handler's result as ``{"result": <payload>}``;
    error/transport envelopes arrive flat. Return the inner ``result`` when
    present, otherwise the envelope itself, so store callers see one shape.
    """
    if isinstance(envelope, dict):
        return envelope.get("result", envelope)
    return envelope


def workflow_guides() -> list[dict[str, Any]]:
    """Canonical multi-step workflows surfaced by ``welcome``
    (fr_khonliang-developer_fa644d9c).

    Every ``skills`` / ``related_skills`` entry must name a skill in
    developer's own registry (enforced by a unit test). ``notes`` add
    pointers to repository docs or code and describe relevant skill behavior.
    Built fresh per call so a caller mutating the payload cannot leak into
    later responses.
    """
    return [
        {
            "name": "feature_cycle",
            "summary": (
                "FR -> milestone -> branch -> implement -> pre-push review "
                "-> PR -> Copilot review loop -> merge"
            ),
            "steps": [
                {"do": "Pick or file an FR",
                 "skills": ["promote_fr", "next_fr_local", "work_units"]},
                {"do": "Bundle into milestone + draft spec",
                 "skills": ["propose_milestone_from_work_unit",
                            "draft_spec_from_milestone"]},
                {"do": "Branch + implement",
                 "skills": ["git_create_branch", "git_checkout", "run_tests"]},
                {"do": "Stage explicit paths, then pre-push review of the "
                       "staged diff (gate on zero concerns)",
                 "skills": ["git_stage", "review_staged_diff"],
                 "notes": "review_staged_diff sends the raw git diff --cached "
                          "output to reviewer.review_diff."},
                {"do": "Commit the reviewed staged diff with an "
                       "Agent-Reviewed-by trailer; push",
                 "skills": ["git_commit", "git_push"]},
                {"do": "Confirm a clean worktree (maybe_update_pr commits "
                       "ANY leftover changes, bypassing review), then open "
                       "the PR; it requests Copilot review on create",
                 "skills": ["git_status", "maybe_update_pr"]},
                {"do": "Wait for Copilot review (event-driven); if an "
                       "existing PR was reused with no review pending, "
                       "request one first",
                 "skills": ["request_copilot_review", "watch_pr_fleet",
                            "pr_fleet_status"],
                 "notes": "watch_pr_fleet publishes pr.* bus events on "
                          "transitions; pr_fleet_status gives a snapshot."},
                {"do": "Read review -> fix immediately -> stage + re-review "
                       "-> commit + push -> re-request",
                 "skills": ["git_stage", "review_staged_diff", "git_commit",
                            "git_push", "request_copilot_review"],
                 "notes": "In each round, fix review findings immediately, "
                          "stage the fixes, and re-run the staged pre-push "
                          "review before pushing."},
                {"do": "Iterate until saturation, then merge",
                 "skills": ["pr_ready", "merge_pr"],
                 "notes": "See detect_saturation in developer/pr_review_rounds.py "
                          "for clean, no-review, and open-findings criteria."},
            ],
            "related_skills": ["review_milestone_scope", "audit_repo_hygiene",
                               "prepare_development_handoff",
                               "git_pr_commit_push"],
        },
        {
            "name": "laptop_host_workspace",
            "summary": "Edit and check a server-hosted worktree from a laptop session",
            "steps": [
                {"do": "Create a worktree from a registered dev repo",
                 "skills": ["workspace_create"]},
                {"do": "Read and edit files using the returned workspace ID",
                 "skills": ["workspace_read", "workspace_patch", "workspace_write"]},
                {"do": "Run the configured act check",
                 "skills": ["workspace_run"],
                 "notes": "Pass check=act and set the MCP tool's mcp_timeout "
                          "above the configured check timeout (default 900s)."},
                {"do": "Commit explicit paths and push the feature branch",
                 "skills": ["git_pr_commit_push"],
                 "notes": "Use the absolute path from workspace_create as cwd; "
                          "set set_upstream=true when first pushing the branch."},
                {"do": "Open or update the PR from the clean worktree",
                 "skills": ["maybe_update_pr"]},
            ],
            "related_skills": ["workspace_list", "workspace_list_files",
                               "workspace_status", "workspace_remove", "workspace_command_list"],
        },
        {
            "name": "bug_triage",
            "summary": "File -> triage -> then one of: escalate to FR, "
                       "fix + close, or close as wontfix",
            "steps": [
                {"do": "File the bug (or promote a dogfood observation)",
                 "skills": ["file_bug", "triage_dogfood"]},
                {"do": "Inspect + triage severity/status",
                 "skills": ["list_bugs", "get_bug", "triage_bug"]},
                {"do": "Option A: escalate to an FR when it needs feature "
                       "work (triage_bug escalate_to_fr=true)",
                 "skills": ["triage_bug", "link_bug_fr", "promote_fr"]},
                {"do": "Option B: fix via feature_cycle, record the PR, "
                       "close as fixed once merged",
                 "skills": ["link_bug_pr", "close_bug"]},
                {"do": "Option C: close as wontfix (no PR)",
                 "skills": ["close_bug"]},
            ],
            "related_skills": ["dogfood_triage_queue", "log_dogfood",
                               "update_bug_status"],
        },
    ]


class DeveloperAgent(BaseAgent):
    agent_type = "developer"
    module_name = "developer.agent"

    # Cold-start orientation surface (fr_khonliang-bus-lib_6a82732c).
    # Read by an ephemeral external LLM session via the welcome skill —
    # tells it what this agent owns, where to drill in, and what to
    # delegate to siblings. Editorial fields only; auto-derived fields
    # (identity, skill catalog) come from BaseAgent.
    WELCOME = Welcome(
        role="development lifecycle authority",
        mission=(
            "Owns FR / spec / milestone / work-unit lifecycle, git + PR "
            "operations, and dispatch to Claude. Researcher feeds context; "
            "reviewer reviews; store persists artifacts; this agent "
            "orchestrates the development cycle end-to-end."
        ),
        not_responsible_for=[
            "paper / RSS / GitHub ingestion (researcher)",
            "verdict rendering on diffs (reviewer)",
            "artifact storage backend (store)",
            "corpus classification + taxonomy (librarian)",
        ],
        delegates_to={
            "researcher": "evidence + concept retrieval via brief_on / find_relevant",
            "reviewer": "code review via review_diff / review_pr",
            "store": "large-payload artifact_create / artifact_get",
            "librarian": "corpus health + taxonomy + classification",
        },
        entry_points=[
            WelcomeEntryPoint(
                skill="draft_fr_from_request",
                when_to_use="any feature-extension request — produces a promote-ready FR draft with corpus motivation and code evidence",
            ),
            WelcomeEntryPoint(
                skill="next_work_unit",
                when_to_use="what's queued next; bundles related FRs by concept and dependency",
            ),
            WelcomeEntryPoint(
                skill="prepare_development_handoff",
                when_to_use="load context (spec + evidence + worktree) for an in-progress milestone",
            ),
            WelcomeEntryPoint(
                skill="workspace_create",
                when_to_use="create a host-side worktree for editing and checking from a laptop session",
            ),
            WelcomeEntryPoint(
                skill="git_pr_commit_push",
                when_to_use="canonical safe path for stage + commit + push gated on branch match",
            ),
            WelcomeEntryPoint(
                skill="log_dogfood",
                when_to_use="capture a friction / UX observation cheap (<100ms local write); triage later",
            ),
            WelcomeEntryPoint(
                skill="file_bug",
                when_to_use="record a deferral receipt with a verifiable bug_id when a PR review surfaces a finding that's real but out of scope — see developer_guide \"PR Review Iteration Loop\" for the cross-check rule",
            ),
        ],
        guide_skill="developer_guide",
    )

    @handler("welcome")
    async def handle_welcome(self, args: dict) -> dict:
        """BaseAgent welcome plus developer's ``workflow_guides``
        (fr_khonliang-developer_fa644d9c).

        Guides ride along at ``brief`` and ``full``; ``compact`` stays
        identity-only and error responses pass through untouched.
        Overriding here (not ``_compose_welcome``) means the welcome
        auto-published at ``start()`` carries the guides too.
        """
        out = await super().handle_welcome(args)
        if "error" in out:
            return out
        detail = str(args.get("detail") or "brief").strip().lower()
        if detail != "compact":
            out["workflow_guides"] = workflow_guides()
        return out

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._pipeline = None  # lazy init
        self._catalog_skills = None  # lazy init — see `catalog_skills` property
        # Lazy-initialized PR watcher registry (see pr_watcher.py). Kept
        # lazy so agents that never call watch_pr_fleet don't pay the
        # SQLite-schema-init cost, and so tests that replace the
        # registry factory can do so before the first skill call.
        self._pr_watcher_registry = None
        self._paper_event_task: asyncio.Task | None = None
        self._paper_event_subscriber_id = f"{self.agent_id}-paper-events"
        # Version is set by BaseAgent.__init__ via khonliang_bus.resolve_version
        # (pyproject walk → importlib.metadata → default). We used to duplicate
        # the metadata lookup here with a hardcoded "0.1.0" fallback, but that
        # both shadowed BaseAgent's fresher on-disk read AND drifted silently
        # when pyproject was bumped without touching this string.

    @property
    def pipeline(self):
        if self._pipeline is None:
            from developer.config import Config
            from developer.pipeline import Pipeline
            config = Config.load(self.config_path)
            self._pipeline = Pipeline.from_config(config)
        return self._pipeline

    @property
    def catalog_skills(self):
        """Lazily construct the :class:`librarian_lib.CatalogSkills` wrapper.

        Mirrors :attr:`pipeline`'s own lazy-init pattern rather than
        multiple-inheriting ``CatalogSkills`` directly: ``CatalogSkills.
        __init__`` needs the pipeline's ``SelfCatalog`` instance, which
        isn't constructed until first ``self.pipeline`` access (config
        load + store wiring). A plain composed property sidesteps any
        ``__init__``-ordering fight with ``BaseAgent``'s own constructor.
        """
        if self._catalog_skills is None:
            from librarian_lib import CatalogSkills
            self._catalog_skills = CatalogSkills(catalog=self.pipeline.catalog)
        return self._catalog_skills

    @property
    def pr_watcher_registry(self):
        """Lazily construct the PR watcher registry.

        Tied to the pipeline's ``db_path`` so the watcher tables live
        alongside FRs / milestones in developer.db. Publish is bound to
        :meth:`BaseAgent.publish`; when the agent isn't bus-connected
        (tests, dry runs) publish raises ``RuntimeError`` and the
        watcher swallows it via its internal try/except — a real run
        with a real bus is where events actually flow.
        """
        if self._pr_watcher_registry is None:
            from developer.pr_watcher import PRWatcherRegistry, PRWatcherStore
            store = PRWatcherStore(str(self.pipeline.config.db_path))
            self._pr_watcher_registry = PRWatcherRegistry(
                store=store, publish=self.publish,
                on_merged=self._sync_fr_status_on_merge,
            )
        return self._pr_watcher_registry

    async def _sync_fr_status_on_merge(
        self, repo: str, pr_number: int, title: str, *,
        body: str = "", merged_at: str = "",
    ) -> None:
        """Auto-advance any FR named in a merged PR's title to 'completed',
        and record the merge as a reverse link on the FR (fr_developer_cfe3001c).

        fr_developer_c7d5f22b: the FR store previously had no way to
        learn a PR merged, so callers repeatedly picked up FRs that
        were already-shipped ("open" in the store, merged on GitHub).
        Fired by :class:`PRWatcherRegistry` exactly once per merge
        (dedupe lives in the watcher). Best-effort — an illegal
        transition (FR already terminal, unknown id, typo'd id) is
        reported as a gap rather than raised, since this runs off the
        background poll loop, not a caller-facing handler.

        Uses 'completed', not 'merged' (Copilot review on PR #84):
        FR_STATUS_MERGED is the FR-to-FR merge/redirect terminal state
        — FRStore._record_capability maps it to an "abandoned"
        capability and dependents never unblock (only 'completed'
        does). A PR shipping means the work exists, so 'completed' is
        the correct terminal state.

        Reverse-link population is a *separate* invariant from status
        completion and deliberately uses the opposite redirect policy:
        ``add_linked_pr`` resolves through ``follow_redirect=True`` so
        the link lands on the terminal FR (with ``redirected_from`` set
        when a redirect fired) — a merged-away FR shouldn't accumulate
        new PR references. Status completion stays ``follow_redirect=
        False`` (unchanged, see ``_advance_fr_to_completed``): those are
        independent concerns and mixing them would let one source FR's
        completion mark a whole consolidated target as shipped.

        Status completion is TITLE-ONLY, deliberately narrower than
        reverse-link population (Codex R11 on PR #93): a PR body
        commonly mentions FR ids that this PR does NOT close — related
        work, dependencies ("depends on fr_x"), checklists — so
        scanning the whole body for auto-completion would wrongly mark
        unrelated FRs 'completed' and unblock their dependents on a
        merely-mentioned reference. Reverse-link tracking has no such
        side effect (it's just "this PR touched this FR" metadata), so
        it's fine to be broader and cover body mentions too.
        """
        from developer.pr_watcher import extract_fr_ids
        from developer.fr_store import FRError

        notes = f"auto-synced: {repo}#{pr_number} merged"
        title_fr_ids = extract_fr_ids(title)
        linked_fr_ids = title_fr_ids
        if body:
            linked_fr_ids = list(dict.fromkeys(title_fr_ids + extract_fr_ids(body)))
        for fr_id in title_fr_ids:
            try:
                self._advance_fr_to_completed(fr_id, notes)
            except FRError as e:
                await self._safe_report_gap(
                    "pr_watcher.on_merged", f"{fr_id} ({repo}#{pr_number}): {e}",
                )
        for fr_id in linked_fr_ids:
            pr_entry = {
                "repo": repo,
                "number": pr_number,
                "state": "merged",
                # GitHub's actual merge timestamp (ISO8601), not this
                # hook's run time — a delayed sync (restart, retry,
                # watcher backlog) would otherwise record the wrong
                # chronology (Codex R7 on PR #93). Falls back to None
                # when unavailable (e.g. a legacy 3-arg on_merged
                # caller that doesn't supply merged_at at all).
                "merged_at": merged_at or None,
            }
            try:
                fr = self.pipeline.frs.add_linked_pr(fr_id, pr_entry)
            except FRError as e:
                await self._safe_report_gap(
                    "pr_watcher.on_merged.linked_prs",
                    f"{fr_id} ({repo}#{pr_number}): {e}",
                )
                continue
            # Milestone.linked_prs is the union of PRs touching any
            # CURRENTLY bundled FR. fr.linked_milestones is historical
            # (an FR removed from a bundle keeps the pointer for audit
            # — see MilestoneStore.update_frs), so recompute from each
            # milestone's actual fr_ids rather than blindly attaching
            # this PR — a milestone that no longer bundles fr_id must
            # not gain it (Codex R4 on PR #93).
            for milestone_id in fr.linked_milestones:
                try:
                    self.pipeline.milestones.sync_linked_prs(
                        self.pipeline.frs, milestone_id,
                    )
                except Exception as e:
                    await self._safe_report_gap(
                        "pr_watcher.on_merged.milestone_linked_prs",
                        f"{milestone_id} <- {fr_id} ({repo}#{pr_number}): {e}",
                    )

    def _advance_fr_to_completed(self, fr_id: str, notes: str) -> None:
        """Move ``fr_id`` to 'completed', hopping through 'in_progress'
        first if needed.

        'completed' is only reachable from 'in_progress' (see
        ALLOWED_TRANSITIONS in fr_store.py) — an FR merged straight
        from 'open'/'planned' (never explicitly marked in_progress)
        needs the intermediate hop. Branches on the FR's current status
        rather than catch-and-retry (Copilot review on PR #84): a
        blanket ``except FRError`` around the first attempt would also
        swallow "unknown fr id" / already-terminal errors and retry
        with 'in_progress', reporting a confusing "archived ->
        in_progress" failure for what's really an "archived ->
        completed" refusal. Only open/planned get the hop; every other
        status (in_progress, already-completed, or any terminal state)
        attempts 'completed' directly, so a refusal names the real
        target status.

        ``follow_redirect=False`` deliberately (Codex review on PR #84):
        a PR title can still name an FR id that was later merged into a
        larger consolidated FR via ``merge_frs``. Following the
        redirect here would let one source FR's completion mark the
        WHOLE merged target as 'completed' — potentially unblocking
        dependents even though the target's combined scope hasn't
        actually shipped. A non-merged FR's record is identical either
        way (``get`` only redirects when status is already
        FR_STATUS_MERGED), so this changes nothing for the normal path.
        """
        from developer.fr_store import (
            FR_STATUS_COMPLETED,
            FR_STATUS_IN_PROGRESS,
            FR_STATUS_MERGED,
            FR_STATUS_OPEN,
            FR_STATUS_PLANNED,
            FRError,
        )

        fr = self.pipeline.frs.get(fr_id, follow_redirect=False)
        if fr is None:
            raise FRError(f"unknown fr id: {fr_id}")
        if fr.status == FR_STATUS_MERGED:
            raise FRError(
                f"{fr_id} was merged into {fr.merged_into!r} — refusing to "
                "complete the merge target on behalf of one redirected "
                "source FR"
            )
        if fr.status == FR_STATUS_COMPLETED:
            # Codex review on PR #84: a crash-retry (the watcher died
            # after this call completed the FR but before
            # pr_watcher_merge_sync.synced_at got marked) would
            # otherwise reach update_status(COMPLETED) again.
            # FRStore.update_status appends a notes_history entry even
            # for a same-status call, so an unconditional retry would
            # spam a duplicate audit line every time the crash-retry
            # fires. Already done — nothing left to do.
            return
        if fr.status in (FR_STATUS_OPEN, FR_STATUS_PLANNED):
            self.pipeline.frs.update_status(fr_id, FR_STATUS_IN_PROGRESS, notes=notes)
        self.pipeline.frs.update_status(fr_id, FR_STATUS_COMPLETED, notes=notes)

    async def start(self):
        """Rehydrate persisted PR watchers, then run the normal agent loop.

        :meth:`BaseAgent.start` connects to the bus and blocks on the
        message loop, so rehydration runs as a background task that
        waits for the connector to register before spawning watchers —
        ``publish`` needs a live connector or the watcher's first
        event fails. If rehydration itself raises we log and continue;
        a failed rehydrate must not prevent the agent from starting.
        """
        if self._pr_watcher_registry is None:
            # Touch the property so the registry exists in memory before
            # the background task tries to use it. Safe to do here:
            # pipeline (and DB path) is already resolvable by this point
            # in the normal launch path.
            try:
                _ = self.pr_watcher_registry
            except Exception as e:
                logger.warning(
                    "developer agent: pr watcher registry init failed; "
                    "rehydration skipped: %s", e,
                )
        rehydrate_task = None
        if self._pr_watcher_registry is not None:
            rehydrate_task = asyncio.create_task(
                self._rehydrate_pr_watchers_when_ready(),
                name="pr_watcher_rehydrate",
            )
        self._paper_event_task = asyncio.create_task(
            self._watch_paper_events(), name="paper_events",
        )
        try:
            await super().start()
        finally:
            await self._stop_paper_events()
            # Ensure the rehydrate task never outlives the agent.
            if rehydrate_task is not None and not rehydrate_task.done():
                rehydrate_task.cancel()
                try:
                    await rehydrate_task
                except (asyncio.CancelledError, Exception):
                    pass

    async def _wait_for_paper_event(self) -> dict[str, Any]:
        response = await self._http.post(
            f"{self.bus_url}/v1/wait",
            json={
                "topics": [_PAPER_STRUCK_TOPIC],
                "subscriber_id": self._paper_event_subscriber_id,
                "timeout": 30,
                "ack_on_return": False,
            },
            timeout=35,
        )
        response.raise_for_status()
        return response.json()

    async def _handle_paper_event(self, event: dict[str, Any]) -> None:
        if event.get("topic") != _PAPER_STRUCK_TOPIC:
            return
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return
        entry_id = payload.get("entry_id")
        if not isinstance(entry_id, str) or not entry_id:
            return
        note = f"backing paper {entry_id} ({payload.get('title', '')}) struck from researcher corpus"
        if requested_by := payload.get("requested_by"):
            note += f" by {requested_by}"
        self.pipeline.frs.remove_backing_paper(entry_id, notes=note)

    async def _watch_paper_events(self) -> None:
        while True:
            try:
                result = await self._wait_for_paper_event()
                if result.get("status") == "matched":
                    event = result["event"]
                    # A partial update is safe to retry: removed references are skipped.
                    await self._handle_paper_event(event)
                    response = await self._http.post(
                        f"{self.bus_url}/v1/ack",
                        json={
                            "subscriber_id": self._paper_event_subscriber_id,
                            "message_id": event["id"],
                            "topic": event["topic"],
                        },
                    )
                    response.raise_for_status()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("developer paper-event watcher failed")
                await asyncio.sleep(2)

    async def _stop_paper_events(self) -> None:
        task = self._paper_event_task
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            finally:
                self._paper_event_task = None

    async def _rehydrate_pr_watchers_when_ready(self) -> None:
        """Wait until the bus connector is registered, then rehydrate.

        Split out so :meth:`start` stays a thin wrapper. The poll-until-
        connected loop avoids racing registration — a watcher that
        publishes before ``_connector.connected`` would hit the
        ``RuntimeError("Cannot publish ...")`` branch in BaseAgent.
        Backoff is bounded: 15s of waiting is plenty for a healthy
        bus; past that we assume a broken bus and skip rehydration
        (the agent's heartbeat/reconnect path will surface the
        breakage separately).
        """
        deadline = 15.0
        waited = 0.0
        step = 0.1
        while waited < deadline:
            connector = getattr(self, "_connector", None)
            if connector is not None and getattr(connector, "connected", False):
                break
            await asyncio.sleep(step)
            waited += step
        else:
            logger.warning(
                "developer agent: connector not ready within %.1fs; "
                "skipping pr watcher rehydration", deadline,
            )
            return
        try:
            spawned = await self._pr_watcher_registry.rehydrate()
        except Exception as e:
            logger.warning("developer agent: pr watcher rehydrate failed: %s", e)
            return
        if spawned:
            logger.info(
                "developer agent: rehydrated %d pr watcher(s): %s",
                len(spawned), ", ".join(spawned),
            )

    async def shutdown(self):
        """Cancel live PR watchers before disconnecting from the bus.

        Overrides :meth:`BaseAgent.shutdown` so watchers get a clean
        stop path on SIGTERM/SIGINT. Persistent state (registry + dedupe
        rows) is left intact, so a restart inherits the watchers via
        the DB rather than losing state on every signal.
        """
        await self._stop_paper_events()
        if self._pr_watcher_registry is not None:
            try:
                # Use a dedicated in-memory cancel so we don't DELETE the
                # DB rows — we want the watchers to come back after
                # restart. Iterate a snapshot of live handles and cancel
                # their tasks without removing from the store.
                live_handles = list(self._pr_watcher_registry._watchers.values())
                for live in live_handles:
                    live.stop_event.set()
                # Collect any tasks we end up cancelling so we can await
                # them together at the end — missing the await was the
                # previous bug (tasks logged "Task was destroyed but it
                # is pending" during shutdown).
                cancelled: list[asyncio.Task] = []
                for live in live_handles:
                    try:
                        await asyncio.wait_for(live.task, timeout=3.0)
                    except asyncio.TimeoutError:
                        live.task.cancel()
                        cancelled.append(live.task)
                    except asyncio.CancelledError:
                        # Task already cancelled elsewhere — nothing to
                        # do; it's already done.
                        pass
                    except Exception:
                        # Task raised a non-cancellation exception while
                        # running; it's finished, no await needed.
                        pass
                if cancelled:
                    await asyncio.gather(*cancelled, return_exceptions=True)
            except Exception as e:
                logger.warning("developer agent: pr watcher shutdown failed: %s", e)
        await super().shutdown()

    def register_skills(self):
        return [
            Skill("read_spec", "Parse a spec file — metadata, sections, FR references",
                  {"path": {"type": "string", "required": True}, "detail": {"type": "string", "default": "brief"}},
                  since="0.1.0"),
            Skill("list_specs", "Discover spec files for a project",
                  {"project": {"type": "string", "required": True}},
                  since="0.1.0"),
            Skill("traverse_milestone", "Walk milestone → specs → FRs with evidence chain",
                  {"path": {"type": "string", "required": True}},
                  since="0.1.0"),
            Skill("health_check", "DB, workspace, and bus configuration status",
                  since="0.1.0"),
            Skill("developer_guide", "Development workflow guide",
                  since="0.1.0"),
            # Read-only project introspection (fr_developer_5564b81f).
            # Heuristic path today (walks pyproject.toml + sibling repos);
            # real project records come later (gated on fr_developer_5d0a8711).
            Skill("project_ecosystem",
                  "Introspect a project's ecosystem — discover repos, roles, "
                  "ecosystem deps, and live agents (read-only).",
                  {"start_dir": {"type": "string", "default": "",
                                 "description": "repo path to anchor discovery; defaults to the configured developer repo (falls back to cwd)"},
                   "sibling_prefix": {"type": "string", "default": "",
                                      "description": "override heuristic prefix; derived from install-name if empty"},
                   "domain": {"type": "string", "default": "generic"},
                   "detail": {"type": "string", "default": "brief",
                              "description": "compact / brief / full"},
                   "include_live": {"type": "boolean", "default": True,
                                    "description": "overlay live-agent state from /v1/services"}},
                  since="0.18.0"),
            # Cold-start entry skill (fr_developer_41d50a99). Composes
            # developer-local FR/spec/milestone/repo context into one
            # briefing so an ephemeral external LLM makes one call
            # instead of scanning the codebase or corpus stores itself.
            Skill("compose_extension_briefing",
                  "Compose a single briefing (related FRs/specs/milestones, "
                  "repo context) for a natural-language feature-extension "
                  "request — a cold-start entry point so callers stop "
                  "researching and start acting.",
                  {"request": {"type": "string", "required": True,
                               "description": "natural-language feature-extension ask"},
                   "project": {"type": "string", "default": "",
                               "description": "project slug; empty = cross-project FR/milestone view"},
                   "detail": {"type": "string", "default": "brief",
                              "description": "compact / brief / full"}},
                  since="0.21.0"),
            # Project lifecycle (fr_developer_5d0a8711 Phase 2). Thin
            # wrappers over ProjectStore; cross-store migration (adding
            # `project` dimension to FR / milestone / spec / bug / dogfood)
            # lands in Phase 3.
            Skill("project_init",
                  "Register a new project: name, repos, optional domain + config.",
                  {"slug": {"type": "string", "required": True,
                            "description": "unique project slug (1-64 chars; lowercase a-z0-9_-; must start with a letter or digit)"},
                   "repos": {"type": "string", "required": True,
                             "description": "comma-separated repo paths, or JSON array of repo objects ({path, role, install_name}); bare JSON objects are rejected — wrap in an array"},
                   "name": {"type": "string", "default": ""},
                   "domain": {"type": "string", "default": "generic"},
                   "config": {"type": "string", "default": "",
                              "description": "optional JSON object with project-scoped config overrides"}},
                  since="0.19.0"),
            Skill("list_projects",
                  "List registered projects. Filters retired by default.",
                  {"include_retired": {"type": "boolean", "default": False},
                   "detail": {"type": "string", "default": "brief",
                              "description": "compact / brief / full"}},
                  since="0.19.0"),
            Skill("get_project",
                  "Look up a project by slug. Returns null when missing.",
                  {"slug": {"type": "string", "required": True}},
                  since="0.19.0"),
            # Read-only reconcile audit — first slice of repo_init
            # (fr_khonliang-developer_e1666c62). Reports which canonical
            # repo defaults are present/missing; mutates nothing.
            Skill("repo_init_audit",
                  "Read-only audit of an existing GitHub repo + clean local clone "
                  "against the canonical khonliang repo defaults (branch protection, "
                  "squash-only, bus webhook, project registration, Copilot CODEOWNERS, "
                  "README/.gitignore). Refuses when the local tree differs from HEAD.",
                  {"remote_url": {"type": "string", "required": True,
                                  "description": "https://github.com/<owner>/<repo> (SSH remotes accepted)"},
                   "local_dir": {"type": "string", "required": True,
                                 "description": "absolute path to a clone of remote_url; must match HEAD"},
                   "template": {"type": "string", "default": "python",
                                "description": "python | docs | go | empty"},
                   "project_slug": {"type": "string", "default": "khonliang"},
                   "default_branch": {"type": "string", "default": "main"},
                   "install_webhook": {"type": "boolean", "default": True},
                   "enforce_pr_workflow": {"type": "boolean", "default": True},
                   "register_project": {"type": "boolean", "default": True},
                   "enable_copilot_review": {"type": "boolean", "default": True}},
                  since="0.26.0"),
            # Pre-push reviewer orchestration (fr_developer_6ecd0c01).
            # Owns the "capture raw diff → route to reviewer" plumbing so
            # callers can't short-cut by handing the reviewer a description
            # instead of the actual bytes.
            Skill("review_staged_diff",
                  "Review the currently-staged diff via reviewer.review_diff (raw bytes, not summary).",
                  {"cwd": {"type": "string", "required": True,
                           "description": "repo path; the diff is captured via `git diff --cached` here"},
                   "backend": {"type": "string", "default": "",
                               "description": "reviewer backend override (e.g. ollama, claude_cli)"},
                   "model": {"type": "string", "default": "",
                             "description": "reviewer model override"},
                   "severity_floor": {"type": "string", "default": "",
                                      "description": "minimum severity (nit|note|warn|concern|blocker); reviewer's default applies when unset"},
                   "context": {"type": "string", "default": "",
                               "description": "optional context string; default includes cwd + current branch"},
                   "fast": {"type": "boolean", "default": True,
                            "description": "pre-push quick-gate (default true): the reviewer pins its fast local tier for a large diff instead of escalating to Claude — the cross-vendor review adds depth. Set false for a full-rigor local pass."},
                   "timeout_s": {"type": "number", "default": 120.0,
                                 "description": "bus request timeout in seconds"}},
                  since="0.20.0"),
            # Cross-agent skills (use self.request() via bus-lib)
            Skill("get_fr", "Look up an FR from developer's FR store",
                  {"fr_id": {"type": "string", "required": True}},
                  since="0.2.0"),
            Skill("list_frs", "List FRs from developer's FR store",
                  {"target": {"type": "string", "default": ""},
                   "status": {"type": "string", "default": ""},
                   "include_all": {"type": "boolean", "default": False}},
                  since="0.2.0"),
            Skill("get_paper_context", "Get research evidence for a query via researcher",
                  {"query": {"type": "string", "required": True}},
                  since="0.2.0"),
            Skill("fr_candidates_from_concepts",
                  "Generate promote-ready FR candidates from researcher concept bundles",
                  {"target": {"type": "string", "default": "developer"},
                   "max_concepts": {"type": "integer", "default": 8},
                   "min_score": {"type": "number", "default": 0.0},
                   "detail": {"type": "string", "default": "brief"},
                   "timeout_s": {"type": "number", "default": 90}},
                  since="0.9.0"),
            # Symmetric partner to fr_candidates_from_concepts — turns a
            # merged feature into ranked ecosystem-adoption proposals.
            # MVP covers 4 of 5 scan sources; source-code grep across
            # dev repos is deferred until a `dev_repos` registry lands
            # (fr_developer_82fe7309).
            Skill("suggest_integration_points",
                  "Scan the ecosystem for adoption sites of a merged feature "
                  "(FR / PR / skill). Returns ranked candidates by signal.",
                  {"source": {"type": "object", "required": True,
                              "description": "{'kind':'fr'|'pr'|'skill','id':str}"},
                   "detail": {"type": "string", "default": "brief",
                              "description": "brief / compact / full"},
                   "audience": {"type": "string", "default": "",
                                "description": "optional filter, e.g. 'builder'"},
                   "top_n": {"type": "integer", "default": 20,
                             "description": "max candidates returned in brief"}},
                  since="0.17.0"),
            Skill("distill_integration_points",
                  "Re-project a prior suggest_integration_points scan artifact "
                  "without rescanning. Filter by signal / top_n / detail.",
                  {"scan_id": {"type": "string", "required": True},
                   "top_n": {"type": "integer", "default": 20},
                   "signal": {"type": "string", "default": "",
                              "description": "optional signal filter"},
                   "detail": {"type": "string", "default": "brief"}},
                  since="0.17.0"),
            # Developer-owned FR work planning
            Skill("next_work_unit", "Get the highest-ranked developer FR work unit",
                  {"target": {"type": "string", "default": ""},
                   "max_frs": {"type": "integer", "default": 5,
                               "description": "maximum FRs per returned implementation bundle"}},
                  since="0.2.0"),
            Skill("work_units",
                  "List developer-owned FR work units ranked by importance. "
                  "Returns ``{work_units: [{name, frs, ...}], source, count, "
                  "max_frs, cluster_by}``.",
                  {"target": {"type": "string", "default": ""},
                   "max_frs": {"type": "integer", "default": 5,
                               "description": "maximum FRs per implementation bundle"},
                   "cluster_by": {"type": "string", "default": "alpha",
                                  "description": "within-(target,concept) grouping strategy: "
                                                 "``alpha`` (default; sort by fr_id and slice into max_frs "
                                                 "chunks — pre-existing behavior), or ``title_prefix`` "
                                                 "(``fr_developer_c6789cdd``; parse a leading phase code "
                                                 "like ``A1:``, ``B5 -`` from each FR's title and group by "
                                                 "the letter so deliberately-structured batches don't get "
                                                 "sliced across phases). Uncoded FRs in title_prefix mode "
                                                 "fall into a synthetic last bucket with the legacy alpha "
                                                 "slicing."}},
                  since="0.2.0"),
            Skill("propose_milestone_from_work_unit",
                  "Create a durable milestone from a provided or top-ranked work unit. "
                  "Returns ``{milestone: {id, title, target, status, fr_ids, "
                  "draft_spec, project, ...}}``; the new milestone id is at "
                  "``result.milestone.id`` (NOT ``result.id`` / "
                  "``result.milestone_id``). On error: ``{error: <message>}``.",
                  {"target": {"type": "string", "default": ""},
                   "title": {"type": "string", "default": ""},
                   "summary": {"type": "string", "default": ""},
                   "work_unit": {"type": "string", "default": "",
                                 "description": "optional JSON work unit; omitted uses next_work_unit"},
                   "project": {"type": "string", "default": "",
                               "description": f"project slug (Phase 3); empty preserves existing on re-propose, defaults to {DEFAULT_PROJECT!r} for new milestones"}},
                  since="0.8.0"),
            Skill("get_milestone", "Look up a developer milestone by id",
                  {"milestone_id": {"type": "string", "required": True}},
                  since="0.8.0"),
            Skill("list_milestones", "List developer milestones",
                  {"target": {"type": "string", "default": ""},
                   "status": {"type": "string", "default": ""},
                   "include_archived": {"type": "boolean", "default": False},
                   "project": {"type": "string", "default": "",
                               "description": "project slug to filter by (Phase 3); empty returns all projects"}},
                  since="0.8.0"),
            Skill("draft_spec_from_milestone", "Return the milestone's deterministic draft spec",
                  {"milestone_id": {"type": "string", "required": True}},
                  since="0.8.0"),
            Skill("review_milestone_scope",
                  "Flag duplicate or review-term FRs before implementing a milestone",
                  {"milestone_id": {"type": "string", "required": True},
                   "review_terms": {"type": "string", "default": "AutoGen,GRA"}},
                  since="0.8.0"),
            # Milestone lifecycle mutations (fr_developer_91a5a072).
            Skill("update_milestone_status",
                  "Advance a milestone's lifecycle status "
                  "(proposed/planned/in_progress/completed/abandoned). "
                  "'archived' is a legacy on-disk synonym for 'abandoned' — "
                  "still accepted for older records but new work should use 'abandoned'. "
                  "Use supersede_milestone for the 'superseded' transition "
                  "(requires a superseded_by pointer that this skill cannot supply).",
                  {"milestone_id": {"type": "string", "required": True},
                   "status": {"type": "string", "required": True},
                   "notes": {"type": "string", "default": ""},
                   "force": {"type": "boolean", "default": False,
                             "description": "allow any transition not in the forward graph "
                             "(including backward edges between active states and rollback "
                             "from terminal states)"}},
                  since="0.16.0"),
            Skill("supersede_milestone",
                  "Mark one milestone as superseded by another. Does not cascade to FRs. "
                  "Returns ``{milestone: {id, status, superseded_by, ...}}`` for "
                  "the superseded milestone (the ``superseded_id`` arg, now in "
                  "``superseded`` status); the superseding milestone id appears "
                  "at ``result.milestone.superseded_by``. On error: "
                  "``{error: <message>}``.",
                  {"superseded_id": {"type": "string", "required": True},
                   "superseded_by_id": {"type": "string", "required": True},
                   "rationale": {"type": "string", "default": ""}},
                  since="0.16.0"),
            Skill("update_milestone_frs",
                  "Add or remove FRs from a proposed milestone's bundle",
                  {"milestone_id": {"type": "string", "required": True},
                   "add_fr_ids": {"type": "string", "default": "",
                                  "description": "comma-separated FR ids to add"},
                   "remove_fr_ids": {"type": "string", "default": "",
                                     "description": "comma-separated FR ids to remove"},
                   "notes": {"type": "string", "default": ""}},
                  since="0.16.0"),
            Skill("delete_milestone",
                  "Hard-delete a milestone. Refuses if any bundled FR is in_progress "
                  "or if notes_history has non-seed entries (use supersede instead).",
                  {"milestone_id": {"type": "string", "required": True},
                   "reason": {"type": "string", "default": ""}},
                  since="0.16.0"),
            Skill("audit_link_integrity",
                  "Read-only scan of FR <-> milestone reverse links. Flags "
                  "milestones whose fr_ids has no matching linked_milestones "
                  "entry on the (redirect-resolved) FR, and reverse links "
                  "stranded on an FR that's since been merged away.",
                  {"project": {"type": "string", "default": "",
                               "description": "empty = every project"}},
                  since="0.23.0"),
            Skill("repair_link_integrity",
                  "Reconcile mismatches audit_link_integrity flags. Defaults "
                  "to dry_run=True (report only) — pass dry_run=false to "
                  "actually write the repairs.",
                  {"project": {"type": "string", "default": "",
                               "description": "empty = every project"},
                   "dry_run": {"type": "boolean", "default": True}},
                  since="0.23.0"),
            Skill("migrate_frs_from_researcher",
                  "One-way migration of researcher-owned FRs into developer's store",
                  {"source_db": {"type": "string", "required": True},
                   "apply": {"type": "boolean", "default": False}},
                  since="0.10.0"),
            Skill("normalize_legacy_fr_descriptions",
                  "Tier 1 mechanical slice of fr_developer_68b4db12: scans "
                  "every FR (all projects, all statuses) for a legacy "
                  "embedded-JSON description blob, extracts the clean "
                  "title/description/priority/backing_papers, and preserves "
                  "the original blob in raw_description for reversibility. "
                  "Defaults to apply=false (dry-run report only).",
                  {"apply": {"type": "boolean", "default": False}},
                  since="0.25.0"),
            Skill("prepare_development_handoff",
                  "Return a compact bundle → milestone → draft spec handoff "
                  "for implementation. Three modes: pass ``milestone_id`` to "
                  "attach to an existing milestone (use-existing — does NOT "
                  "create a duplicate); pass ``work_unit`` to propose / "
                  "re-propose from JSON; or omit both to auto-pick the "
                  "top-ranked next_work_unit. ``milestone_id`` and "
                  "``work_unit`` are mutually exclusive. "
                  "Returns ``{status: 'ready'|'needs_review', source, "
                  "milestone: {id, ...}, work_unit, scope_review, draft_spec, "
                  "suggested_next_actions, [remaining_work_units]}``; the new "
                  "milestone id is at ``result.milestone.id`` (NOT "
                  "``result.id`` / ``result.milestone_id``). On error: "
                  "``{error: <message>}``.",
                  {"target": {"type": "string", "default": ""},
                   "title": {"type": "string", "default": ""},
                   "summary": {"type": "string", "default": ""},
                   "milestone_id": {"type": "string", "default": "",
                                    "description": "use an existing milestone instead of "
                                                   "proposing a new one (fr_developer_9f179e61). "
                                                   "Mutually exclusive with work_unit."},
                   "work_unit": {"type": "string", "default": "",
                                 "description": "optional JSON work unit; omitted uses next_work_unit. "
                                                "Mutually exclusive with milestone_id."},
                   "project": {"type": "string", "default": "",
                               "description": f"project slug (Phase 3); empty preserves existing on re-propose, "
                                              f"defaults to {DEFAULT_PROJECT!r} for new milestones. "
                                              f"Same semantics as propose_milestone_from_work_unit; "
                                              f"ignored in milestone_id mode (the existing milestone's "
                                              f"project is preserved)."},
                   "review_terms": {"type": "string", "default": "AutoGen,GRA"}},
                  since="0.10.0"),
            Skill("create_session_checkpoint",
                  "Create a compact checkpoint for disposable external LLM sessions",
                  {"fr_id": {"type": "string", "default": ""},
                   "cwd": {"type": "string", "required": True},
                   "repo": {"type": "string", "default": ""},
                   "pr_number": {"type": "integer", "default": 0},
                   "work_unit": {"type": "string", "default": "",
                                 "description": "optional JSON work unit"},
                   "context_tokens": {"type": "integer", "default": 0},
                   "context_limit": {"type": "integer", "default": 0},
                   "idle_minutes": {"type": "number", "default": 0},
                   "tests": {"type": "string", "default": "",
                             "description": "optional JSON test digest"},
                   "evidence_query": {"type": "string", "default": ""},
                   "next_actions": {"type": "string", "default": ""},
                   "summary": {"type": "string", "default": "",
                               "description": "free-text session summary, persisted verbatim "
                                              "into the checkpoint and surfaced in the resume "
                                              "briefing"},
                   "open_items": {"type": "string", "default": "",
                                  "description": "comma-separated (or list) of unfinished "
                                                 "threads for the next session to pick up"}},
                  since="0.12.0"),
            Skill("resume_session_checkpoint",
                  "Build a launch briefing from a checkpoint and detect stale git/PR state",
                  {"checkpoint": {"type": "string", "required": True},
                   "cwd": {"type": "string", "required": True},
                   "repo": {"type": "string", "default": ""},
                   "pr_number": {"type": "integer", "default": 0}},
                  since="0.12.0"),
            Skill("audit_repo_hygiene",
                  "Audit a repo for stale paths, docs drift, config hygiene, and test plan",
                  {"repo_path": {"type": "string", "required": True},
                   "include_text_scan": {"type": "boolean", "default": True},
                   "max_text_files": {"type": "integer", "default": 120}},
                  since="0.13.0"),
            Skill("apply_repo_hygiene_plan",
                  "Write the generated repo hygiene audit artifact into the target repo",
                  {"repo_path": {"type": "string", "required": True},
                   "audit_path": {"type": "string", "default": "docs/repo-hygiene-audit.md"},
                   "overwrite": {"type": "boolean", "default": True},
                   "include_text_scan": {"type": "boolean", "default": True},
                   "max_text_files": {"type": "integer", "default": 120}},
                  since="0.13.0"),
            # Test run + distill (token-arbitrage: pay local pytest cost once,
            # serve cheap digest to Claude instead of raw pytest output)
            Skill("run_tests", "Run project pytest suite and return a distilled digest",
                  {"project": {"type": "string", "required": True},
                   "target": {"type": "string", "default": "", "description": "Relative pytest path or node ID"},
                   "workspace": {"type": "string", "description": "Linked workspace ID for the configured project repo"},
                   "extra_args": {"type": "array", "items": {"type": "string"},
                                  "description": "pytest -x, -k <expression>, or relative paths"},
                   "detail": {"type": "string", "default": "brief"},
                   "timeout_s": {"type": "number", "default": 300, "description": "Local mode only"}},
                  since="0.3.0"),
            Skill("pr_ready", "Classify GitHub PR review and merge readiness",
                  {"repo": {"type": "string", "required": True,
                            "description": "GitHub repo in owner/name form"},
                   "pr_number": {"type": "integer", "required": True}},
                  since="0.11.0"),
            # Developer-owned FR lifecycle. Researcher is no longer an FR
            # authority; migrate old researcher FR ids into developer before
            # executing against them so external references keep working.
            Skill("promote_fr", "Create a new FR in developer's store. "
                  "Returns lifecycle fields by default; pass detail='full' "
                  "to get the public FR dict back (skips a verify round-trip).",
                  {"target": {"type": "string", "required": True},
                   "title": {"type": "string", "required": True},
                   "description": {"type": "string", "required": True},
                   "priority": {"type": "string", "default": "medium"},
                   "concept": {"type": "string", "default": ""},
                   "classification": {"type": "string", "default": "app"},
                   "backing_papers": {"type": "string", "default": ""},
                   "project": {"type": "string", "default": "",
                               "description": f"TARGET project slug (Phase 3); empty defaults to {DEFAULT_PROJECT!r}"},
                   "origin_project": {"type": "string", "default": "",
                                      "description": "cross-project filing (fr_developer_b053cf8b): "
                                      "the project whose workflow surfaced this FR, when it differs "
                                      "from 'project'. Empty = same-project filing (the common case)."},
                   "detail": {"type": "string", "default": "brief",
                              "description": "'brief' (legacy minimal shape) or 'full' (public FR dict)"}},
                  since="0.4.0"),
            # fr_developer_232574cd — request → draft FR with corpus + code
            # enrichment. Never auto-promotes; caller calls promote_fr
            # with the returned `draft` after review/edit.
            Skill("draft_fr_from_request",
                  "Compose a promote-ready draft FR from a free-form request "
                  "with corpus motivation (researcher.brief_on) and local "
                  "code evidence. Never auto-promotes — returns a draft for "
                  "the caller to inspect, edit, and pass through promote_fr.",
                  {"request": {"type": "string", "required": True,
                               "description": "1-paragraph natural-language request"},
                   "target": {"type": "string", "default": "",
                              "description": "agent / repo slug the FR is for"},
                   "repo_hints": {"type": "string", "default": "",
                                  "description": "list of relative paths (preferred) or comma-separated string to bias the code scan"},
                   "priority": {"type": "string", "default": "",
                                "description": "high / medium / low; inferred from request when empty"},
                   "classification": {"type": "string", "default": "",
                                      "description": "app / library / infra; inferred from target+request when empty"},
                   "brief_timeout_s": {"type": "number", "default": 60.0}},
                  since="0.20.0"),
            Skill("update_fr_status", "Advance an FR's lifecycle status",
                  {"fr_id": {"type": "string", "required": True},
                   "status": {"type": "string", "required": True},
                   "branch": {"type": "string", "default": ""},
                   "notes": {"type": "string", "default": ""}},
                  since="0.4.0"),
            Skill("set_fr_dependency", "Set an FR's depends_on list (replaces prior deps)",
                  {"fr_id": {"type": "string", "required": True},
                   "depends_on": {"type": "string", "required": True}},
                  since="0.4.0"),
            Skill("merge_frs", "Merge multiple FRs into a new one. Old FRs go "
                  "to terminal 'merged' state; dep edges redirect to the new FR.",
                  {"source_ids": {"type": "string", "required": True,
                                  "description": "comma-separated FR ids"},
                   "title": {"type": "string", "required": True},
                   "description": {"type": "string", "required": True},
                   "priority": {"type": "string", "default": ""},
                   "concept": {"type": "string", "default": ""},
                   "classification": {"type": "string", "default": "app"},
                   "merge_note": {"type": "string", "default": ""},
                   "merge_roles": {"type": "string", "default": "",
                                   "description": "optional; 'id1=role1,id2=role2'"}},
                  since="0.5.0"),
            Skill("get_fr_local", "Look up an FR from developer's own store "
                  "(follows merge redirects by default)",
                  {"fr_id": {"type": "string", "required": True},
                   "follow_redirect": {"type": "boolean", "default": True}},
                  since="0.4.0"),
            Skill("list_frs_local", "List FRs from developer's own store. "
                  "Default filters out terminal states.",
                  {"target": {"type": "string", "default": ""},
                   "status": {"type": "string", "default": ""},
                   "include_all": {"type": "boolean", "default": False},
                   "project": {"type": "string", "default": "",
                               "description": "TARGET project slug to filter by (Phase 3); empty returns all projects"}},
                  since="0.4.0"),
            # fr_developer_b053cf8b: "what have I asked other projects for?"
            # — the origin-side complement to list_frs_local's `project`
            # filter (which already covers the target-side "what's been
            # filed against my project" case, so no separate
            # list_frs_by_target skill — it'd just be list_frs_local(project=X)).
            Skill("list_frs_by_origin",
                  "List FRs filed FROM a given origin project, regardless "
                  "of which project's store they landed in (cross-project "
                  "filing, fr_developer_b053cf8b).",
                  {"origin_project": {"type": "string", "required": True},
                   "status": {"type": "string", "default": ""},
                   "include_all": {"type": "boolean", "default": False}},
                  since="0.24.0"),
            Skill("update_fr", "Edit an existing FR's content fields in "
                  "place. Terminal FRs are immutable. Unsupported args are "
                  "rejected — status/branch changes go through "
                  "update_fr_status.",
                  {"fr_id": {"type": "string", "required": True},
                   "title": {"type": "string", "default": ""},
                   "description": {"type": "string", "default": ""},
                   "priority": {"type": "string", "default": ""},
                   "concept": {"type": "string", "default": ""},
                   "classification": {"type": "string", "default": ""},
                   "backing_papers": {"type": "string", "default": "__NOCHANGE__",
                                      "description": "comma-separated; '__NOCHANGE__' keeps existing, empty string clears"},
                   "notes": {"type": "string", "default": ""}},
                  since="0.6.0"),
            Skill("next_fr_local", "Pick the highest-priority open/planned FR "
                  "whose deps are completed. Always returns an object: "
                  "``{fr: {id, ...}}`` on hit, "
                  "``{fr: null, reason: ...}`` when no FR qualifies (the "
                  "``reason`` carries the active scope so the caller knows "
                  "which filters narrowed the search).",
                  {"target": {"type": "string", "default": ""},
                   "project": {"type": "string", "default": "",
                               "description": "project slug to scope the search (Phase 3); empty returns all projects"},
                   "concept": {"type": "string", "default": "",
                               "description": "concept tag to scope the search (fr_developer_39a58719); "
                                              "empty returns all concepts. Useful when building one "
                                              "cluster — bypasses unrelated cross-project FRs"},
                   "milestone_id": {"type": "string", "default": "",
                                    "description": "restrict search to FRs in this milestone's bundle "
                                                   "(fr_developer_39a58719). Empty disables the filter; "
                                                   "an unknown id returns ``{fr: null, reason: ...}``"}},
                  since="0.6.0"),
            *(Skill(f"workspace_{name}", description, params)
              for name, (description, params) in _WORKSPACE_SKILLS.items()),
            # Native git operations (fr_developer_e778b9bf). Each takes an
            # allowlisted `cwd`; destructive ops require explicit flags.
            Skill("git_status", "Working-tree status for a repo",
                  {"cwd": {"type": "string", "required": True}},
                  since="0.5.0"),
            Skill("git_log", "Recent commits for a repo",
                  {"cwd": {"type": "string", "required": True},
                   "ref": {"type": "string", "default": "HEAD"},
                   "limit": {"type": "integer", "default": 20}},
                  since="0.5.0"),
            Skill("git_diff", "Diff working-tree vs ref, or between two refs",
                  {"cwd": {"type": "string", "required": True},
                   "ref_a": {"type": "string", "default": "HEAD"},
                   "ref_b": {"type": "string", "default": ""}},
                  since="0.5.0"),
            Skill("git_branches", "List local and/or remote branches",
                  {"cwd": {"type": "string", "required": True},
                   "local": {"type": "boolean", "default": True},
                   "remote": {"type": "boolean", "default": False}},
                  since="0.5.0"),
            Skill("git_commit", "Commit staged changes",
                  {"cwd": {"type": "string", "required": True},
                   "message": {"type": "string", "required": True},
                   "allow_main": {"type": "boolean", "default": False,
                                  "description": "explicitly allow a commit on main or master"},
                   "co_authors": {"type": "string", "default": "",
                                  "description": "comma-separated Name <email> list"},
                   "branch_hint": {"type": "string", "default": "",
                                   "description": "if set, refuse the commit when the "
                                   "cwd's current branch doesn't match — catches "
                                   "wrong-cwd composition where the message names a "
                                   "different branch than where it lands"}},
                  since="0.5.0"),
            Skill("git_stage", "Stage paths for commit",
                  {"cwd": {"type": "string", "required": True},
                   "paths": {"type": "string", "required": True,
                             "description": "comma-separated paths"},
                   "allow_all": {"type": "boolean", "default": False,
                                 "description": "opt in to the wildcard "
                                 "pathspec '.'; refused by default so a "
                                 "wrong-cwd add doesn't capture unrelated "
                                 "files. CLI flags (-A/--all/-u/--update) "
                                 "are refused unconditionally — they are "
                                 "git command-line switches, not pathspecs"}},
                  since="0.7.0"),
            Skill("git_unstage", "Unstage paths while keeping working-tree changes",
                  {"cwd": {"type": "string", "required": True},
                   "paths": {"type": "string", "required": True,
                             "description": "comma-separated paths"}},
                  since="0.7.0"),
            Skill("git_checkout", "Checkout a ref or create and switch to a new branch",
                  {"cwd": {"type": "string", "required": True},
                   "ref": {"type": "string", "required": True},
                   "new_branch": {"type": "boolean", "default": False}},
                  since="0.7.0"),
            Skill("git_create_branch", "Create a local branch without switching",
                  {"cwd": {"type": "string", "required": True},
                   "name": {"type": "string", "required": True},
                   "base": {"type": "string", "default": ""}},
                  since="0.7.0"),
            Skill("git_delete_branch", "Delete a local branch; force requires explicit flag",
                  {"cwd": {"type": "string", "required": True},
                   "name": {"type": "string", "required": True},
                   "force": {"type": "boolean", "default": False}},
                  since="0.7.0"),
            Skill("git_fetch", "Fetch from a remote",
                  {"cwd": {"type": "string", "required": True},
                   "remote": {"type": "string", "default": "origin"}},
                  since="0.7.0"),
            Skill("git_pull", "Pull into the current branch, ff-only by default",
                  {"cwd": {"type": "string", "required": True},
                   "remote": {"type": "string", "default": ""},
                   "branch": {"type": "string", "default": ""},
                   "ff_only": {"type": "boolean", "default": True}},
                  since="0.7.0"),
            Skill("git_push", "Push a branch to a remote",
                  {"cwd": {"type": "string", "required": True},
                   "remote": {"type": "string", "default": "origin"},
                   "branch": {"type": "string", "default": ""},
                   "force": {"type": "boolean", "default": False},
                   "set_upstream": {"type": "boolean", "default": False},
                   "allow_main": {"type": "boolean", "default": False,
                                  "description": "refuse-by-default for pushes "
                                  "to protected branches (main/master); pass True "
                                  "for the rare cases where direct-push is "
                                  "intentional"}},
                  since="0.7.0"),
            # fr_developer_44fc7dde: composite stage+commit+push gated on
            # the cwd's branch matching the caller's expectation. Refuses
            # protected-branch targets and wildcard staging — the canonical
            # mutation primitive that the PR-automation loop
            # (fr_developer_35fe69af) will consume.
            Skill("git_pr_commit_push",
                  "Stage explicit paths, commit, push — gated on branch match",
                  {"cwd": {"type": "string", "required": True},
                   "branch": {"type": "string", "required": True,
                              "description": "the branch the caller expects to "
                              "be on; refuses if cwd is on a different branch"},
                   "message": {"type": "string", "required": True},
                   "paths": {"type": "string", "required": True,
                             "description": "comma-separated explicit paths to "
                             "stage; wildcards refused"},
                   "remote": {"type": "string", "default": "origin"},
                   "co_authors": {"type": "string", "default": "",
                                  "description": "comma-separated Name <email> list"},
                   "set_upstream": {"type": "boolean", "default": False}},
                  since="0.16.0"),
            # PR-iteration composites (fr_developer_35fe69af): the three
            # self-contained pieces of "push → request review → watch →
            # merge" that don't need scheduler/event-subscription infra.
            # See developer/pr_review_loop.py for scoping notes on the
            # deferred schedule_pr_review_loop / dispatch_fix_subagent.
            Skill("request_copilot_review",
                  "Idempotent GraphQL requestReviews wrapper targeting "
                  "Copilot's bot id. No-op if already requested.",
                  {"repo": {"type": "string", "required": True,
                             "description": "GitHub repo in owner/name form"},
                   "pr_number": {"type": "integer", "required": True}},
                  since="0.21.0"),
            Skill("maybe_update_pr",
                  "Single-call sync: stage+commit uncommitted changes, "
                  "push, create the PR if none exists, request Copilot "
                  "review when code materially changed.",
                  {"cwd": {"type": "string", "required": True},
                   "branch": {"type": "string", "required": True},
                   "commit_message": {"type": "string", "default": "",
                                       "description": "used for both the commit "
                                       "message (if committing) and the PR "
                                       "title (if creating); a default is "
                                       "generated when omitted"},
                   "auto_request_review": {"type": "boolean", "default": True},
                   "remote": {"type": "string", "default": "origin"},
                   "base": {"type": "string", "default": "main"},
                   "pr_body": {"type": "string", "default": ""}},
                  since="0.21.0"),
            Skill("merge_pr",
                  "Squash-merge a PR, delete its branch, and record the "
                  "merge via the same FR auto-completion hook the PR "
                  "watcher uses.",
                  {"pr_url": {"type": "string", "required": True},
                   "delete_branch": {"type": "boolean", "default": True},
                   "merge_method": {"type": "string", "default": "squash"}},
                  since="0.21.0"),
            Skill("git_show", "Resolve and summarize a commit",
                  {"cwd": {"type": "string", "required": True},
                   "ref": {"type": "string", "required": True}},
                  since="0.7.0"),
            Skill("git_rev_parse", "Resolve a ref to its full SHA",
                  {"cwd": {"type": "string", "required": True},
                   "ref": {"type": "string", "required": True}},
                  since="0.7.0"),
            # Long-running PR fleet watcher (fr_developer_6c8ec260). Spawns
            # a background poll loop and returns the watcher id immediately;
            # pr.* bus events fire on every transition.
            Skill("watch_pr_fleet",
                  "Start a long-running PR watcher; publishes pr.* bus events on transitions",
                  {"repos": {"type": "string", "required": True,
                             "description": "comma-separated owner/name list"},
                   "pr_numbers": {"type": "string", "default": "",
                                  "description": "optional comma-separated PR numbers; "
                                  "omitted watches all open PRs in each repo"},
                   "interval_s": {"type": "integer", "default": 60}},
                  since="0.14.0"),
            Skill("list_pr_watchers",
                  "List active PR watchers with their poll metadata",
                  {},
                  since="0.14.0"),
            Skill("stop_pr_watcher",
                  "Stop a PR watcher by id and clean its persistent state",
                  {"watcher_id": {"type": "string", "required": True}},
                  since="0.14.0"),
            # fr_developer_fafb36f1: one-shot snapshot of the fleet
            # (every active watcher's PRs in the compact shape used by
            # the pr.fleet_digest event). No polling, no subscription —
            # just a read. Distinct from list_pr_watchers in that the
            # response also projects every PR's current state, not just
            # the watcher metadata.
            Skill("pr_fleet_status",
                  "One-shot snapshot of every active PR watcher's fleet",
                  {"watcher_id": {"type": "string", "default": "",
                                  "description": "optional — scope to a single watcher"}},
                  since="0.15.0"),
            # Tracking-infrastructure (Phase 1 of fr_developer_f669bd33 +
            # fr_developer_1324440c). CRUD-only slice: triage promotion,
            # report_gap integration, and GH-issue ingest land in Phase 2.
            Skill("file_bug", "File a new bug in developer's bug store",
                  {"target": {"type": "string", "required": True},
                   "title": {"type": "string", "required": True},
                   "description": {"type": "string", "required": True},
                   "reproduction": {"type": "string", "default": ""},
                   "observed_entity": {"type": "string", "default": ""},
                   "severity": {"type": "string", "default": "medium"},
                   "reporter": {"type": "string", "default": ""},
                   "project": {"type": "string", "default": "",
                               "description": f"project slug (Phase 3); empty defaults to {DEFAULT_PROJECT!r}"}},
                  since="0.15.0"),
            Skill("list_bugs", "List bugs. Default filters terminal statuses.",
                  {"target": {"type": "string", "default": ""},
                   "severity_min": {"type": "string", "default": ""},
                   "status": {"type": "string", "default": "open,triaged,in_progress",
                              "description": "comma-separated names or 'all'"},
                   "detail": {"type": "string", "default": "brief"},
                   "project": {"type": "string", "default": "",
                               "description": "project slug to filter by (Phase 3); empty returns all projects"}},
                  since="0.15.0"),
            Skill("get_bug", "Look up a bug by id",
                  {"bug_id": {"type": "string", "required": True},
                   "detail": {"type": "string", "default": "brief"}},
                  since="0.15.0"),
            Skill("update_bug_status", "Advance a bug's lifecycle status",
                  {"bug_id": {"type": "string", "required": True},
                   "status": {"type": "string", "required": True},
                   "notes": {"type": "string", "default": ""}},
                  since="0.15.0"),
            Skill("link_bug_pr", "Record the PR URL fixing this bug",
                  {"bug_id": {"type": "string", "required": True},
                   "pr_url": {"type": "string", "required": True}},
                  since="0.15.0"),
            Skill("close_bug", "Terminal-close a bug as fixed or wontfix",
                  {"bug_id": {"type": "string", "required": True},
                   "resolution": {"type": "string", "required": True,
                                  "description": "'fixed' or 'wontfix'"}},
                  since="0.15.0"),
            Skill("log_dogfood", "Cheap local capture of a friction/UX observation. "
                  "Pass the body as `observation` (required, non-empty). "
                  "No LLM / embedding / network calls — <100ms local write.",
                  {"observation": {"type": "string", "required": True},
                   "kind": {"type": "string", "default": "friction",
                            "description": "friction / bug / ux / docs / other"},
                   "target": {"type": "string", "default": ""},
                   "context": {"type": "string", "default": ""},
                   "reporter": {"type": "string", "default": ""},
                   "project": {"type": "string", "default": "",
                               "description": f"project slug (Phase 3); empty defaults to {DEFAULT_PROJECT!r}"}},
                  since="0.15.0"),
            Skill("list_dogfood", "List dogfood observations, newest first. "
                  "Default filters terminal statuses.",
                  {"kind": {"type": "string", "default": ""},
                   "target": {"type": "string", "default": ""},
                   "since": {"type": "string", "default": ""},
                   "status": {"type": "string", "default": "observed,triaged",
                              "description": "comma-separated names or 'all'"},
                   "limit": {"type": "integer", "default": 20},
                   "detail": {"type": "string", "default": "brief"},
                   "project": {"type": "string", "default": "",
                               "description": "project slug to filter by (Phase 3); empty returns all projects"}},
                  since="0.15.0"),
            Skill("get_dogfood", "Look up a dogfood observation by id",
                  {"dog_id": {"type": "string", "required": True},
                   "detail": {"type": "string", "default": "brief"}},
                  since="0.15.0"),
            # Tracking-infrastructure Phase 2A (fr_developer_f669bd33 +
            # fr_developer_1324440c): triage loop. Phase 2B (GH issue
            # ingest, fr_developer_47271f34) is a separate follow-up PR.
            Skill("triage_bug", "Triage a bug: optionally update severity/status "
                  "and optionally escalate to a new FR (idempotent).",
                  {"bug_id": {"type": "string", "required": True},
                   "severity": {"type": "string", "default": "",
                                "description": "optional new severity"},
                   "status": {"type": "string", "default": "",
                              "description": "optional new status (non-terminal only)"},
                   "escalate_to_fr": {"type": "boolean", "default": False,
                                      "description": "if true, create a companion FR "
                                      "via promote_fr and wire linked_frs"},
                   "notes": {"type": "string", "default": ""}},
                  since="0.16.0"),
            Skill("link_bug_fr", "Manually attach an existing FR to a bug. "
                  "Idempotent: re-linking the same pair is a no-op.",
                  {"bug_id": {"type": "string", "required": True},
                   "fr_id": {"type": "string", "required": True}},
                  since="0.16.0"),
            Skill("triage_dogfood", "Triage a dogfood observation. Promotion "
                  "preserves the original observation verbatim.",
                  {"dog_id": {"type": "string", "required": True},
                   "action": {"type": "string", "required": True,
                              "description": "'promote_to_bug' / 'promote_to_fr' / "
                              "'dismiss' / 'mark_duplicate'"},
                   "target_id": {"type": "string", "default": "",
                                 "description": "required for mark_duplicate — "
                                 "the dog_id to de-duplicate against"},
                   "notes": {"type": "string", "default": ""}},
                  since="0.16.0"),
            Skill("dogfood_triage_queue", "Ranked queue of observed-status "
                  "dogfood entries for a periodic triage session.",
                  {"limit": {"type": "integer", "default": 10},
                   "detail": {"type": "string", "default": "compact"}},
                  since="0.16.0"),
            Skill("report_gap", "Report a capability gap (bus telemetry). "
                  "Pass bug=true to also file a BugStore entry for the same "
                  "gap; returns the new bug_id alongside the telemetry ack.",
                  {"operation": {"type": "string", "required": True},
                   "reason": {"type": "string", "required": True},
                   "bug": {"type": "boolean", "default": False},
                   "severity": {"type": "string", "default": "medium",
                                "description": "severity for the filed bug (when bug=true)"},
                   "target": {"type": "string", "default": "",
                              "description": "optional bug target override; defaults "
                              "to the agent's own type"}},
                  since="0.16.0"),
            # -- dev-repo registry (fr_developer_5f3dc62e) --
            Skill("dev_repos_register",
                  "Idempotent upsert of a dev-lifecycle repo registry entry "
                  "(distinct from researcher's ingestion-focused repo registry).",
                  {"project": {"type": "string", "required": True,
                               "description": "canonical project slug"},
                   "repo_path": {"type": "string", "required": True,
                                 "description": "root of an existing non-bare Git checkout"},
                   "default_branch": {"type": "string", "default": "main"},
                   "remote_url": {"type": "string", "default": ""},
                   "test_command": {"type": "string", "default": ""},
                   "compile_command": {"type": "string", "default": ""},
                   "reviewer_convention": {"type": "string", "default": ""},
                   "owning_agents": {"type": "string", "default": "",
                                      "description": "comma-separated (or list) "
                                      "of bus agent_ids"}},
                  since="0.17.0"),
            Skill("dev_repos_list", "List registered dev repos, optionally scoped.",
                  {"scope": {"type": "string", "default": "",
                              "description": "comma-separated (or list) of "
                              "project slugs to filter to; empty = all"}},
                  since="0.17.0"),
            Skill("dev_repos_get", "Fetch a single registered dev repo by project slug.",
                  {"project": {"type": "string", "required": True}},
                  since="0.17.0"),
            Skill("dev_repos_resolve_target",
                  "Resolve an FR's target field to its registered dev repo.",
                  {"fr_id": {"type": "string", "required": True}},
                  since="0.17.0"),
            Skill("git_status_all",
                  "Aggregate working-tree status across every registered dev repo.",
                  {"scope": {"type": "string", "default": "",
                              "description": "comma-separated (or list) of "
                              "project slugs to filter to; empty = all"}},
                  since="0.17.0"),
            Skill("audit_repo_hygiene_all",
                  "Run audit_repo_hygiene across every registered dev repo and "
                  "cache the disposition on each registry entry.",
                  {"scope": {"type": "string", "default": "",
                              "description": "comma-separated (or list) of "
                              "project slugs to filter to; empty = all"},
                   "include_text_scan": {"type": "boolean", "default": True},
                   "max_text_files": {"type": "integer", "default": 120}},
                  since="0.17.0"),
            # SelfCatalog federation read surface (fr_developer_cadd38f3).
            # Thin wrappers over librarian_lib.CatalogSkills, delegating to
            # `self.catalog_skills` (lazy — mirrors `self.pipeline`) rather
            # than multiple-inheriting CatalogSkills directly, since
            # CatalogSkills.__init__ needs the pipeline's catalog which
            # isn't available until first pipeline access.
            Skill("catalog_query",
                  "Structured query over developer's own SelfCatalog index cards "
                  "(FR/bug/milestone/dogfood). Project-scoped by default.",
                  {"project": {"type": "string", "required": True},
                   "filters": {"type": "object", "default": None,
                               "description": "column filters (kind, record_id, "
                                              "schema_version, embedding_status), "
                                              "date bounds (updated_after / "
                                              "updated_before), or facet key matches"},
                   "jmespath_expr": {"type": "string", "default": "",
                                      "description": "optional jmespath expression "
                                                      "over the row dicts"},
                   "fields": {"type": "array", "default": None,
                              "description": "optional projection of row keys"},
                   "limit": {"type": "integer", "default": 100},
                   "scope": {"type": "string", "default": "project",
                             "description": "'project' (default) or 'all_projects'"}},
                  since="0.22.0"),
            Skill("catalog_search",
                  "Similarity search over developer's own SelfCatalog index-card "
                  "text (LIKE fallback unless embeddings are populated).",
                  {"project": {"type": "string", "required": True},
                   "query_text": {"type": "string", "default": ""},
                   "limit": {"type": "integer", "default": 20},
                   "query_vector": {"type": "string", "default": "",
                                     "description": "base64-encoded raw float32 "
                                                     "vector bytes; omit for "
                                                     "text fallback"}},
                  since="0.22.0"),
            Skill("catalog_stats",
                  "SelfCatalog health counters (by kind/status, spec versions, "
                  "embedding backlog).",
                  {"project": {"type": "string", "default": "",
                               "description": "empty = across every project"}},
                  since="0.22.0"),
            Skill("list_since",
                  "SelfCatalog records updated after a cutoff timestamp, oldest "
                  "first — librarian resync primitive.",
                  {"project": {"type": "string", "required": True},
                   "since_ts": {"type": "number", "required": True},
                   "limit": {"type": "integer", "default": 100}},
                  since="0.22.0"),
        ]

    def register_collaborations(self):
        return [
            Collaboration(
                "evaluate_spec_against_corpus",
                "Evaluate a spec against research evidence via researcher",
                requires={"researcher": ">=0.1.0"},
                steps=[
                    {"call": "developer.read_spec", "args": {"path": "{{args.path}}"}, "output": "spec"},
                    {"call": "researcher.find_relevant", "args": {"query": "{{spec.title}}"}, "output": "papers"},
                    {"call": "researcher.paper_context", "args": {"query": "{{spec.title}}"}, "output": "evidence"},
                ],
            ),
        ]

    # -- handlers --

    @handler("read_spec")
    async def handle_read_spec(self, args):
        path = args.get("path", "")
        detail = args.get("detail", "brief")

        try:
            doc = self.pipeline.specs.read(path)
            summary = self.pipeline.specs.summarize(path)
        except Exception as e:
            await self.report_gap("read_spec", f"Failed to read or summarize {path}: {e}")
            raise

        result = {
            "path": doc.path,
            "title": summary.title,
            "fr": summary.fr,
            "priority": summary.priority,
            "class": summary.class_,
            "status": summary.status,
            "sections": list(doc.sections.keys()),
            "references": doc.references,
            "section_count": len(doc.sections),
        }
        if detail == "full":
            result["text"] = doc.text
        return result

    @handler("list_specs")
    async def handle_list_specs(self, args):
        project = args.get("project", "")
        try:
            specs = self.pipeline.specs.list_specs(project)
        except Exception as e:
            await self.report_gap("list_specs", f"Failed to list specs for {project}: {e}")
            raise
        return {
            "project": project,
            "count": len(specs),
            "specs": [
                {
                    "path": s.path,
                    "title": s.title,
                    "fr": s.fr,
                    "status": s.status,
                    "priority": s.priority,
                }
                for s in specs
            ],
        }

    @handler("traverse_milestone")
    async def handle_traverse_milestone(self, args):
        path = args.get("path", "")
        try:
            chain = await self.pipeline.specs.traverse_milestone(path)
        except Exception as e:
            await self.report_gap("traverse_milestone", f"Failed to traverse {path}: {e}")
            raise

        return {
            "milestone_path": chain.milestone_path,
            "title": chain.milestone_summary.title,
            "fr": chain.milestone_summary.fr,
            "status": chain.milestone_summary.status,
            "specs": [
                {"path": s.path, "title": s.title, "fr": s.fr}
                for s in chain.specs
            ],
            "frs": [
                {"fr_id": f.fr_id, "resolved": f.resolved}
                for f in chain.frs
            ],
            "unresolved_links": chain.unresolved_links,
        }

    @handler("health_check")
    async def handle_health_check(self, args):
        try:
            config = self.pipeline.config
            db_path = Path(config.db_path)
            db_size = db_path.stat().st_size if db_path.exists() else 0
            workspace_ok = config.workspace_root.exists()
        except Exception as e:
            await self.report_gap("health_check", f"Failed to check health: {e}")
            raise
        return {
            "db_path": str(db_path),
            "db_size_bytes": db_size,
            "workspace_root": str(config.workspace_root),
            "workspace_exists": workspace_ok,
            "projects": len(config.projects),
            "bus_url": self.bus_url,
            "agent_id": self.agent_id,
        }

    @handler("developer_guide")
    async def handle_developer_guide(self, args):
        return {"guide": self.pipeline.developer_guide_text}

    # ------------------------------------------------------------------
    # Project lifecycle (fr_developer_5d0a8711 Phase 2)
    # ------------------------------------------------------------------

    @handler("project_init")
    async def handle_project_init(self, args):
        """Create a new project record via ProjectStore.

        Accepts ``repos`` as either a comma-separated string of paths or a
        JSON-encoded list of dicts. ``config`` is an optional JSON object
        (string) for per-project overrides. Other fields flow straight
        through to :meth:`ProjectStore.create`.
        """

        slug = str(args.get("slug") or "").strip()
        if not slug:
            return {"error": "slug is required"}

        name = str(args.get("name") or "").strip() or None
        domain = str(args.get("domain") or "generic").strip() or "generic"

        # Argument-shape parsing may raise ValueError — route it through
        # the structured-error response path alongside downstream store
        # validation errors, so callers see one consistent error shape.
        #
        # Config parsing is inlined here (rather than using the shared
        # `_parse_json_dict`) so a legitimate config value like
        # `{"error": "warn"}` cannot collide with the helper's
        # one-key `{"error": ...}` parse-failure sentinel. All other
        # `_parse_json_dict` callers work with opaque dicts where that
        # collision is vanishingly unlikely; config is user-facing and
        # `"error"` is a plausible key name.
        try:
            repos = _parse_repos_arg(args.get("repos"))
            # Skill schema marks `repos` required; enforce at least one
            # repo after normalization. Empty list → {error}, consistent
            # with the docs and the project-as-1..N-repos contract.
            if not repos:
                return {"error": "repos is required (provide at least one path)"}
            raw_config = args.get("config")
            if raw_config in (None, "", {}):
                config = {}
            elif isinstance(raw_config, dict):
                config = raw_config
            elif isinstance(raw_config, str):
                try:
                    config = json.loads(raw_config)
                except json.JSONDecodeError as e:
                    raise ValueError(f"config must be a JSON object: {e.msg}") from e
                if not isinstance(config, dict):
                    raise ValueError("config must be a JSON object")
            else:
                raise TypeError("config must be a JSON object or JSON-encoded object string")
            project = self.pipeline.projects.create(
                slug=slug,
                repos=repos,
                name=name,
                domain=domain,
                config=config,
            )
        except ProjectDuplicateError as e:
            return {"error": f"duplicate: {e}"}
        except (ValueError, TypeError) as e:
            return {"error": f"invalid argument: {e}"}

        return project.to_dict()

    @handler("list_projects")
    async def handle_list_projects(self, args):
        # Use `_bool_arg` for string-boolean safety: `"false"`, `"no"`,
        # `"0"`, and empty string all correctly stay falsey. Naive
        # `bool(args.get(...))` would treat any non-empty string as True.
        include_retired = _bool_arg(args, "include_retired", default=False)
        # Normalize + clamp detail — match project_ecosystem's behavior so
        # `' FULL '` → `'full'` and unknown values fall back to `'brief'`
        # instead of silently producing the brief shape for unrecognized
        # inputs. Keeps the brief/compact/full contract consistent
        # across project-scoped skills.
        detail = str(args.get("detail") or "brief").strip().lower()
        if detail not in {"compact", "brief", "full"}:
            detail = "brief"

        projects = self.pipeline.projects.list(include_retired=include_retired)

        if detail == "compact":
            return {
                "count": len(projects),
                "slugs": [p.slug for p in projects],
            }
        # brief + full share a base shape; full adds the repos[] array.
        rows = []
        for p in projects:
            row = {
                "slug": p.slug,
                "name": p.name or p.slug,
                "domain": p.domain,
                "status": p.status,
                "repo_count": len(p.repos),
            }
            if detail == "full":
                row["repos"] = [r.to_dict() for r in p.repos]
                row["config"] = dict(p.config)
                row["created_at"] = p.created_at
                row["updated_at"] = p.updated_at
            rows.append(row)
        return {"count": len(rows), "projects": rows}

    @handler("get_project")
    async def handle_get_project(self, args):
        slug = str(args.get("slug") or "").strip()
        if not slug:
            return {"error": "slug is required"}
        try:
            project = self.pipeline.projects.get(slug)
        except ValueError as e:
            return {"error": f"invalid argument: {e}"}
        if project is None:
            return {"project": None}
        return {"project": project.to_dict()}

    @handler("repo_init_audit")
    async def handle_repo_init_audit(self, args):
        """Read-only reconcile audit (fr_khonliang-developer_e1666c62).

        GitHub reads go through :meth:`_github_client`; the webhook check
        calls the bus ``/v1/webhooks/manage/audit`` route. Nothing is
        written anywhere.
        """
        from developer.repo_init import RepoInitError, audit_repo

        remote_url = str(args.get("remote_url") or "").strip()
        local_dir = str(args.get("local_dir") or "").strip()
        if not remote_url or not local_dir:
            return {"error": "remote_url and local_dir are required"}
        try:
            return await audit_repo(
                remote_url=remote_url,
                local_dir=local_dir,
                github=self._github_client(),
                webhook_audit=self._bus_webhook_audit,
                projects=self.pipeline.projects,
                project_slug=str(args.get("project_slug") or "khonliang").strip(),
                default_branch=str(args.get("default_branch") or "main").strip(),
                template=str(args.get("template") or "python").strip().lower(),
                install_webhook=_bool_arg(args, "install_webhook", default=True),
                enforce_pr_workflow=_bool_arg(args, "enforce_pr_workflow", default=True),
                register_project=_bool_arg(args, "register_project", default=True),
                enable_copilot_review=_bool_arg(args, "enable_copilot_review", default=True),
            )
        except RepoInitError as e:
            return {"error": str(e)}

    async def _bus_webhook_audit(self, repo: str) -> dict:
        """POST the bus's read-only webhook audit route for ``repo``.

        FastAPI errors arrive as ``{"detail": ...}`` with a non-2xx code;
        any non-2xx is normalized to ``{"error": ...}`` so
        :func:`audit_repo` reports the check as ``unknown`` rather than
        trusting the body.
        """
        response = await self._http.post(
            f"{self.bus_url.rstrip('/')}/v1/webhooks/manage/audit",
            json={"repo": repo},
        )
        try:
            body = response.json()
        except ValueError:
            body = None
        if not 200 <= response.status_code < 300:
            detail = body.get("detail") if isinstance(body, dict) else None
            return {"error": f"HTTP {response.status_code}: {detail or 'bus error'}"}
        if not isinstance(body, dict):
            return {"error": f"HTTP {response.status_code}: non-JSON-object response"}
        return body

    # ------------------------------------------------------------------
    # Pre-push review orchestration (fr_developer_6ecd0c01)
    # ------------------------------------------------------------------

    @handler("review_staged_diff")
    async def handle_review_staged_diff(self, args):
        """Review staged changes against the reviewer agent.

        Captures ``git diff --cached`` locally and routes the raw bytes
        to ``reviewer.review_diff`` via ``self.request``. Closes the
        structural gap where pre-push reviewers were being handed
        descriptive summaries instead of actual diff bytes — the caller
        never touches the diff string, so they can't substitute a
        description by accident.
        """
        cwd = args.get("cwd", "")
        if not cwd:
            return {"error": "cwd is required"}
        try:
            client = self._git_client(cwd)
            diff = client.diff_staged()
        except GitClientError as e:
            await self._safe_report_gap("review_staged_diff", str(e))
            return {"error": str(e)}
        if not diff.strip():
            return {"error": "no staged changes to review (git diff --cached returned empty)"}

        # Forward only the tunables that callers explicitly set. An empty
        # string is "unset" (bus string args default to "") — the reviewer
        # has its own config-derived defaults for backend/model/severity.
        forwarded: dict = {"diff": diff}
        for key in ("backend", "model", "severity_floor", "context"):
            raw = args.get(key)
            if isinstance(raw, str) and raw.strip():
                forwarded[key] = raw.strip()

        # `fast`: the pre-push gate is a quick local sanity pass by definition, so
        # default it TRUE — the reviewer then pins the fast resident local tier
        # (fr_khonliang-reviewer_92d810fa) for a large diff instead of escalating
        # to Claude/Kimi; the authoritative cross-vendor review supplies the depth.
        # Opt out with `fast=false` for a full-rigor local pass. Two boundary
        # cases: an ABSENT flag OR the bus's empty-string "unset" sentinel must
        # yield the documented True default (``_bool_arg`` alone maps "" → False,
        # which would silently disable the gate for transports that serialize
        # unset optional booleans as ""); a real string boolean
        # ("false"/"0"/"no"/"off") must actually opt out (a bare isinstance check
        # would miss those). Treat empty/whitespace as unset, else parse.
        raw_fast = args.get("fast")
        if raw_fast is None or (isinstance(raw_fast, str) and not raw_fast.strip()):
            forwarded["fast"] = True
        else:
            forwarded["fast"] = _bool_arg(args, "fast", default=True)

        # Provide a default context line with repo + branch so the
        # reviewer has anchoring info even when the caller didn't set
        # `context`. Branch fetch is best-effort; don't fail the review
        # if git can't determine HEAD.
        if "context" not in forwarded:
            try:
                branch = client.current_branch()
            except GitClientError:
                branch = "(unknown branch)"
            forwarded["context"] = f"pre-push review of staged changes in {cwd} on {branch}"

        # Validate timeout explicitly. `_float_arg` swallows bad input and
        # treats numeric 0 as "unset" (because of its `or default` pattern),
        # which would either mask caller mistakes or pipe a non-positive
        # timeout into self.request(). Mirror handle_fr_candidates_from_concepts'
        # validation shape so callers see one consistent error surface.
        import math
        raw_timeout = args.get("timeout_s", 120.0)
        try:
            timeout_s = float(raw_timeout) if raw_timeout not in (None, "") else 120.0
        except (TypeError, ValueError):
            message = f"timeout_s must be a number, got {raw_timeout!r}"
            await self._safe_report_gap("review_staged_diff", message)
            return {"error": message}
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            message = f"timeout_s must be a positive finite number, got {raw_timeout!r}"
            await self._safe_report_gap("review_staged_diff", message)
            return {"error": message}

        # Only degrade a timeout to the ollama review-skipped shape when we can
        # PROVE the review routed to the ollama fast tier: `fast` is on (the
        # reviewer's fast_tier_gate pins ollama for any pr_diff regardless of size)
        # AND the caller didn't override `backend`. Otherwise the timeout may have
        # come from Claude/Kimi/Codex (fast=false size-routes to claude/kimi; an
        # explicit backend goes wherever the caller said), and labeling it
        # `backend="ollama"` would let sign_off_trailer mis-skip a timeout that
        # should stay blocking. In those cases the timeout stays an honest hard
        # error — we don't fake a backend we can't vouch for.
        can_skip_timeout = forwarded.get("fast") is True and not forwarded.get("backend")

        try:
            response = await self.request(
                agent_type="reviewer",
                operation="review_diff",
                args=forwarded,
                timeout=timeout_s,
            )
        except Exception as e:
            # A *timeout* on the provable ollama fast-tier path degrades to a
            # non-blocking review-skipped result rather than a hard error that
            # blocks the commit — the reviewer's sign_off_trailer maps our
            # backend_timeout result to review-skipped
            # (fr_khonliang-developer_96f5b3df). Non-timeout failures (reviewer
            # down, connection refused) stay honest hard errors.
            if _is_timeout_error(e) and can_skip_timeout:
                await self._safe_report_gap(
                    "review_staged_diff",
                    f"reviewer request timed out after {timeout_s}s; "
                    "degraded to review-skipped",
                )
                return _review_skipped_result(timeout_s, forwarded.get("model", ""))
            await self._safe_report_gap(
                "review_staged_diff", f"reviewer request failed: {e}",
            )
            return {"error": f"reviewer request failed: {e}"}

        result = response.get("result") if isinstance(response, dict) else None
        if result:
            return result

        # The bus enforces the caller `timeout` server-side and returns a
        # ``{"error": "timeout ...", "trace_id": ...}`` envelope (no ``result``)
        # when the reviewer exceeds it — the DOMINANT timeout path, since the bus
        # budget (timeout_s) fires before httpx's read timeout (timeout_s + 5).
        # Degrade that to review-skipped too, same as the exception path above.
        err_text = str(response.get("error", "")) if isinstance(response, dict) else ""
        if _is_timeout_error(err_text) and can_skip_timeout:
            await self._safe_report_gap(
                "review_staged_diff",
                f"reviewer request timed out after {timeout_s}s (bus); "
                "degraded to review-skipped",
            )
            return _review_skipped_result(timeout_s, forwarded.get("model", ""))
        return {"error": "no result from reviewer"}

    @handler("project_ecosystem")
    async def handle_project_ecosystem(self, args):
        """Heuristic ecosystem introspection, with optional live-agent overlay.

        No dependency on project records — walks pyproject.toml and sibling
        repos to infer shape. When project records land
        (fr_developer_5d0a8711), this handler will prefer them and fall back
        to heuristics.
        """

        from pathlib import Path

        # Normalize + validate detail. Unknown values silently fall through
        # to an undocumented response shape today; default instead.
        allowed_detail = {"compact", "brief", "full"}
        detail = str(args.get("detail") or "brief").strip().lower()
        if detail not in allowed_detail:
            detail = "brief"

        # Strip whitespace on the free-form string args so values like
        # "   " don't become literal path / prefix / domain inputs. For
        # `domain`, a whitespace-only arg falls back to the default
        # (matches the schema's stated `default: generic`).
        start_dir_arg = str(args.get("start_dir") or "").strip()
        sibling_prefix = str(args.get("sibling_prefix") or "").strip() or None
        domain = str(args.get("domain") or "generic").strip() or "generic"
        # Use `_bool_arg` for string-bool safety; naive bool() treats
        # "false" / "0" as truthy and would fire bus fetches unintended.
        include_live = _bool_arg(args, "include_live", default=True)

        # Resolve the starting dir: explicit arg wins. Otherwise prefer the
        # configured developer repo, falling back to cwd if it is not configured.
        if start_dir_arg:
            start_dir = Path(start_dir_arg)
        else:
            start_dir = None
            try:
                projects = getattr(self.pipeline.config, "projects", None) or {}
                developer_project = projects.get("developer") if isinstance(projects, dict) else None
                repo = getattr(developer_project, "repo", None)
                if repo:
                    start_dir = Path(repo)
            except Exception:
                start_dir = None
            if start_dir is None:
                start_dir = Path.cwd()

        services_payload = None
        if include_live and getattr(self, "bus_url", None):
            # Reuse the agent's existing async HTTP client (same one
            # `_fetch_remote_skills` uses). Avoids spawning threads per
            # call and keeps httpx/timeout/error-shape handling consistent.
            # Failure is non-fatal — degrades to empty overlay.
            client = getattr(self, "_http", None)
            if client is not None:
                try:
                    # Explicit 3s timeout per the PR's stated contract —
                    # don't inherit whatever default `self._http` happens
                    # to carry, which may be generous (or absent) and let
                    # this skill hang longer than advertised. Timeout is
                    # non-fatal just like HTTP 5xx / connect errors.
                    response = await client.get(
                        f"{self.bus_url.rstrip('/')}/v1/services",
                        timeout=3.0,
                    )
                    response.raise_for_status()
                    services_payload = response.json()
                except Exception as e:
                    logger.debug("project_ecosystem live-overlay fetch failed: %s", e)

        view = _project_ecosystem.build_view(
            start_dir,
            sibling_prefix=sibling_prefix,
            domain=domain,
            services_payload=services_payload,
        )
        return view.to_dict(detail=detail)

    @handler("compose_extension_briefing")
    async def handle_compose_extension_briefing(self, args):
        """Cold-start entry skill: compose one briefing for a feature-extension ask.

        fr_developer_41d50a99. Goal: an ephemeral external LLM (Claude/
        Copilot/Codex/GPT) makes ONE call here instead of scanning the
        codebase or researcher/librarian stores itself. This handler is
        pure COMPOSITION over developer-local stores already owned by
        this repo (FR store, milestone store, spec reader, repo
        introspection) — it deliberately does not re-implement corpus
        search and does not make a live bus call into researcher/
        librarian for cross-agent context; that gap is surfaced via
        ``research_corpus_context`` + ``gaps`` for a follow-up FR to wire.
        """
        allowed_detail = {"compact", "brief", "full"}
        detail = str(args.get("detail") or "brief").strip().lower()
        if detail not in allowed_detail:
            detail = "brief"

        request = str(args.get("request") or "").strip()
        if not request:
            return {"error": "request is required"}

        project_raw = str(args.get("project") or "").strip()
        # None = cross-project view for FR/milestone stores (matches
        # list_frs_local / list_milestones semantics elsewhere in this
        # file). Specs need a concrete project (SpecReader.list_specs
        # keys off config.projects), so that lookup resolves separately
        # below with a fallback to the first configured project.
        fr_project = project_raw or None

        keywords = _extract_briefing_keywords(request)
        gaps: list[str] = []

        try:
            # include_all=True: a request extending an already-shipped
            # feature needs its completed/archived FR to surface too —
            # this skill's whole promise is "stop researching, here's
            # everything," so terminal-status FRs must not be dropped
            # pre-fetch. Keyword ranking (with its score-based cap)
            # naturally deprioritizes stale noise without excluding it
            # outright (Codex review finding on PR #86).
            frs = self.pipeline.frs.list(
                status=None, include_all=True, project=fr_project,
            )
        except Exception as e:
            await self.report_gap("compose_extension_briefing", f"FR lookup failed: {e}")
            frs = []
        related_frs = _rank_briefing_items(
            frs,
            keywords,
            text_fn=lambda f: f"{f.title} {f.description}",
            to_dict=lambda f, score: {
                "id": f.id,
                "title": f.title,
                "status": f.status,
                "priority": f.priority,
                "target": f.target,
                "project": f.project,
                "score": score,
            },
        )

        try:
            # include_archived=True mirrors the FR fix above: an
            # abandoned/archived milestone for the same feature is
            # exactly the prior planning context an "extend existing
            # work" request needs (Codex review round 2 on PR #86).
            milestones = self.pipeline.milestones.list(
                project=fr_project, include_archived=True,
            )
        except Exception as e:
            await self.report_gap("compose_extension_briefing", f"milestone lookup failed: {e}")
            milestones = []
        related_milestones = _rank_briefing_items(
            milestones,
            keywords,
            text_fn=lambda m: f"{m.title} {m.summary}",
            to_dict=lambda m, score: {
                "id": m.id,
                "title": m.title,
                "status": m.status,
                "target": m.target,
                "project": m.project,
                "score": score,
            },
        )

        # SpecReader.list_specs needs a project key that exists in
        # config.projects (repo + specs_dir), which is a different
        # namespace than the FR/milestone `project` field. When the
        # caller scoped to one project, look at only that project's
        # specs_dir. When the caller left `project` empty (an
        # explicitly cross-project briefing, per fr_project=None
        # above), spec discovery must cover every configured project
        # too — restricting to just the first one silently drops specs
        # under any other project (Codex review finding on PR #86).
        configured_projects = getattr(self.pipeline.config, "projects", {}) or {}
        if project_raw:
            if project_raw in configured_projects:
                spec_projects = [project_raw]
            else:
                # Unknown project slug (typo, or an FR-only project with
                # no specs_dir configured) — do NOT substitute an
                # arbitrary configured project. That would silently mix
                # an unrelated repo's specs/repo_context into a briefing
                # that still echoes the caller's requested project,
                # pointing an external LLM at the wrong codebase (Codex
                # review round 2 on PR #86). Return no specs and say so.
                spec_projects = []
                gaps.append(
                    f"project '{project_raw}' has no configured specs_dir; "
                    "spec search skipped (not substituting an unrelated project)"
                )
        else:
            spec_projects = list(configured_projects)
            # A cross-project briefing fetched FRs/milestones for EVERY
            # project in the store, including FR-only projects that
            # never got a config.projects entry (no specs_dir/repo).
            # Those still contribute to related_frs/related_milestones
            # above but are invisible to spec/repo_context — surface
            # that gap explicitly rather than letting the response look
            # complete (Codex review round 4 on PR #86).
            # Scope this to items that actually matched the request
            # (related_frs/related_milestones), not every FR/milestone
            # in the store — otherwise an unrelated stray project in
            # the database pollutes every cross-project briefing with
            # a spurious "missing context" gap (Codex review round 7
            # on PR #86).
            fr_and_milestone_projects = {
                f.get("project") for f in related_frs
            } | {
                m.get("project") for m in related_milestones
            }
            unconfigured = sorted(
                p for p in fr_and_milestone_projects
                if p and p not in configured_projects
            )
            if unconfigured:
                gaps.append(
                    f"FRs/milestones exist for project(s) {unconfigured} "
                    "with no configured specs_dir; spec/repo context "
                    "skipped for them"
                )

        specs: list = []
        for proj_key in spec_projects:
            try:
                specs.extend(self.pipeline.specs.list_specs(proj_key))
            except Exception as e:
                await self.report_gap(
                    "compose_extension_briefing", f"spec lookup failed for {proj_key}: {e}",
                )
        related_specs = _rank_briefing_items(
            specs,
            keywords,
            text_fn=lambda s: f"{s.title} {s.fr}",
            to_dict=lambda s, score: {
                "path": s.path,
                "title": s.title,
                "fr": s.fr,
                "status": s.status,
                "score": score,
            },
        )

        # Repo context: reuse project_ecosystem's heuristic discovery,
        # no live-agent overlay (no bus call from inside this skill —
        # keeps this handler's cost bounded to local filesystem reads).
        #
        # Must stay honest about which repo(s) it describes (Codex
        # review round 3 on PR #86):
        #   - unconfigured project (spec_projects empty because the
        #     caller's project slug isn't in config.projects): do NOT
        #     fall back to cwd — that silently describes an unrelated
        #     repo while echoing the caller's requested project.
        #   - single scoped project: describe exactly that repo.
        #   - cross-project (0 or 1 project alone can't represent an
        #     N-project view): describe every configured project,
        #     tagged, rather than picking the first one arbitrarily.
        repo_context: dict[str, Any]
        if detail == "compact":
            # The compact response shape never includes repo_context
            # (see the compact-projection block below) — building it
            # anyway forces a filesystem scan of every configured repo
            # for the cheapest, most latency-sensitive detail level,
            # for output nobody sees (Codex review round 7 on PR #86).
            repo_context = {}
        elif project_raw and not spec_projects:
            repo_context = {
                "available": False,
                "note": f"project '{project_raw}' is not configured; repo context skipped",
            }
        elif len(spec_projects) == 1:
            try:
                proj_cfg = configured_projects.get(spec_projects[0])
                repo = getattr(proj_cfg, "repo", None)
                start_dir = Path(repo) if repo else Path.cwd()
                view = _project_ecosystem.build_view(start_dir, domain="generic")
                # Thread the caller's requested `detail` through, not a
                # hardcoded "compact" — a brief/full request was
                # silently getting compact ecosystem data regardless of
                # what it asked for (Codex review round 6 on PR #86).
                repo_context = view.to_dict(detail=detail)
            except Exception as e:
                await self.report_gap("compose_extension_briefing", f"repo context failed: {e}")
                repo_context = {"error": str(e)}
        else:
            # Cross-project briefing: no single repo speaks for the
            # whole response, so describe each configured project
            # instead of arbitrarily anchoring on the first one.
            by_project: dict[str, Any] = {}
            for proj_key in spec_projects:
                try:
                    proj_cfg = configured_projects.get(proj_key)
                    repo = getattr(proj_cfg, "repo", None)
                    start_dir = Path(repo) if repo else Path.cwd()
                    view = _project_ecosystem.build_view(start_dir, domain="generic")
                    by_project[proj_key] = view.to_dict(detail=detail)
                except Exception as e:
                    await self.report_gap(
                        "compose_extension_briefing", f"repo context failed for {proj_key}: {e}",
                    )
                    by_project[proj_key] = {"error": str(e)}
            repo_context = {"cross_project": True, "projects": by_project}

        # Cross-agent corpus context (researcher's KnowledgeStore/concept
        # graph, librarian's classification/neighborhoods) is explicitly
        # OUT of scope for this FR — composition stays developer-local.
        # This is the documented placeholder a future FR wires a bus call
        # into, per fr_developer_41d50a99's stated scope boundary.
        research_corpus_context = {
            "available": False,
            "note": (
                "researcher/librarian corpus context not wired into this "
                "skill yet (fr_developer_41d50a99 scoped this to "
                "developer-local stores only); a follow-up FR should add "
                "a bus call for cross-agent evidence."
            ),
        }
        gaps.append(
            "no live researcher/librarian corpus lookup — see "
            "research_corpus_context"
        )

        result = {
            "request": request,
            "project": project_raw or fr_project or "",
            "related_frs": related_frs,
            "related_specs": related_specs,
            "related_milestones": related_milestones,
            "repo_context": repo_context,
            "research_corpus_context": research_corpus_context,
            "gaps": gaps,
            "detail": detail,
        }
        if detail == "compact":
            result = {
                "request": request,
                "project": result["project"],
                "related_fr_ids": [f["id"] for f in related_frs],
                "related_spec_paths": [s["path"] for s in related_specs],
                "related_milestone_ids": [m["id"] for m in related_milestones],
                "gap_count": len(gaps),
                "detail": detail,
            }
        return result

    # -- researcher evidence/concept skills (via bus-lib self.request) --

    @handler("get_fr")
    async def handle_get_fr(self, args):
        return await self.handle_get_fr_local(args)

    @handler("list_frs")
    async def handle_list_frs(self, args):
        return await self.handle_list_frs_local(args)

    @handler("get_paper_context")
    async def handle_get_paper_context(self, args):
        query = args.get("query", "")
        try:
            result = await self.request(
                agent_type="researcher",
                operation="paper_context",
                args={"query": query, "detail": "full"},
            )
        except Exception as e:
            await self.report_gap("get_paper_context", f"Bus request failed for {query!r}: {e}")
            raise
        return (result and result.get("result")) or {"error": "no result from researcher"}

    @handler("fr_candidates_from_concepts")
    async def handle_fr_candidates_from_concepts(self, args):
        """Turn researcher concept bundles into developer-owned FR candidates."""
        target = str(args.get("target") or "developer").strip() or "developer"
        max_concepts = int(args.get("max_concepts") or 8)
        min_score = float(args.get("min_score") or 0.0)
        detail = args.get("detail", "brief")
        raw_timeout_s = args.get("timeout_s", 90)
        try:
            timeout_s = float(raw_timeout_s)
        except (TypeError, ValueError):
            message = f"timeout_s must be a number, got {raw_timeout_s!r}"
            await self._safe_report_gap("fr_candidates_from_concepts", message)
            return {"error": message}
        if timeout_s <= 0:
            message = f"timeout_s must be greater than 0, got {raw_timeout_s!r}"
            await self._safe_report_gap("fr_candidates_from_concepts", message)
            return {"error": message}
        try:
            result = await self.request(
                agent_type="researcher",
                operation="synergize_concepts",
                args={
                    "detail": detail,
                    "max_concepts": max_concepts,
                    "min_score": min_score,
                },
                timeout=timeout_s,
            )
        except Exception as e:
            await self.report_gap(
                "fr_candidates_from_concepts",
                f"Failed to get concept bundles: {e}",
            )
            raise

        raw = (result and result.get("result")) or {}
        text = raw.get("result", "") if isinstance(raw, dict) else str(raw)
        bundles = _parse_concept_bundles(text)
        existing = self.pipeline.frs.list(target=target or None, include_all=True)
        candidates = [
            _candidate_from_concept_bundle(bundle, target=target, existing=existing)
            for bundle in bundles
        ]
        return {
            "source": "researcher.synergize_concepts",
            "target": target,
            "bundle_count": len(bundles),
            "candidate_count": len(candidates),
            "new_count": sum(1 for c in candidates if c["status"] == "new_candidate"),
            "existing_match_count": sum(1 for c in candidates if c["existing_matches"]),
            "candidates": candidates,
        }

    # -- integration-point scanning (fr_developer_82fe7309) --

    @handler("suggest_integration_points")
    async def handle_suggest_integration_points(self, args):
        """Scan the ecosystem for adoption sites of a merged feature.

        Symmetric partner to ``fr_candidates_from_concepts`` — that skill
        turns concept bundles into new-FR proposals; this one turns merged
        features into integration proposals. MVP covers 4 of 5 documented
        scan sources (FR store, agent-registered skills, bus events without
        subscribers, FR-body keyword mentions). Source-code grep across dev
        repos is deferred.
        """
        source = args.get("source")
        if not isinstance(source, dict):
            msg = f"source must be an object with 'kind' and 'id', got {type(source).__name__}"
            await self._safe_report_gap("suggest_integration_points", msg)
            return {"error": msg}

        kind = str(source.get("kind") or "").strip().lower()
        source_id = str(source.get("id") or "").strip()
        if kind not in ("fr", "pr", "skill"):
            msg = f"source.kind must be 'fr', 'pr', or 'skill', got {kind!r}"
            await self._safe_report_gap("suggest_integration_points", msg)
            return {"error": msg}
        if not source_id:
            msg = "source.id is required"
            await self._safe_report_gap("suggest_integration_points", msg)
            return {"error": msg}

        detail = str(args.get("detail") or "brief").strip() or "brief"
        audience = str(args.get("audience") or "").strip()
        try:
            top_n = int(args.get("top_n") or 20)
        except (TypeError, ValueError):
            top_n = 20
        top_n = max(1, top_n)

        # Resolve the feature surface. Each branch raises a descriptive
        # error that we surface verbatim rather than mapping to a generic
        # "invalid source" — callers want to know which field broke.
        # For ``kind == "skill"`` the registry is fetched here as a
        # side-effect of resolution and threaded through to ``scan_agent_skills``
        # below to avoid a second bus round-trip. PR #46 Copilot R7 finding #4.
        try:
            surface, prefetched_registry = await self._resolve_feature_surface(
                kind, source_id,
            )
        except (ValueError, LookupError) as e:
            msg = str(e)
            await self._safe_report_gap("suggest_integration_points", msg)
            return {"error": msg}

        # Gather candidates from the four active scan sources. Each scan
        # is independent — a failure in the bus-skills lookup mustn't
        # stop FR-store scanning. We accumulate and rank the survivors.
        candidates: list[integration_scan.IntegrationCandidate] = []

        try:
            existing = self.pipeline.frs.list(include_all=True)
        except Exception as e:
            logger.warning("suggest_integration_points: fr_store.list failed: %s", e)
            existing = []
        candidates.extend(integration_scan.scan_fr_store(surface, existing))

        if prefetched_registry is not None:
            remote_skills = prefetched_registry
        else:
            try:
                remote_skills = await self._fetch_remote_skills()
            except Exception as e:
                logger.warning(
                    "suggest_integration_points: bus skill fetch failed: %s", e,
                )
                remote_skills = []
        skill_candidates = integration_scan.scan_agent_skills(surface, remote_skills)
        # Defensive self-reference filter. ``scan_agent_skills`` already
        # excludes the source's own ``(agent_id, skill_name)`` pair when
        # the source is itself a skill, but any future scan source that
        # emits skill_callsite candidates could miss this gate. Filter
        # here against the authoritative source identity so a scan can
        # never recommend the feature replace itself. PR #46 Copilot R5.
        if kind == "skill" and "." in source_id:
            src_agent, src_skill = source_id.split(".", 1)
            skill_candidates = [
                c for c in skill_candidates
                if not (
                    c.metadata.get("agent_id") == src_agent
                    and c.metadata.get("skill_name") == src_skill
                )
            ]
        candidates.extend(skill_candidates)

        try:
            subscribers = await self._fetch_subscriber_counts(surface.new_events)
        except Exception as e:
            logger.warning("suggest_integration_points: subscriber fetch failed: %s", e)
            subscribers = {}
        candidates.extend(integration_scan.scan_event_subscribers(surface, subscribers))

        # Audience filter is applied post-scan: the metadata on each
        # candidate may carry an 'audience' hint (e.g. from FR tags).
        # MVP keeps this simple — filter out candidates whose metadata
        # carries an explicit audience that doesn't match. Candidates
        # without an audience tag pass through unfiltered.
        if audience:
            candidates = [
                c for c in candidates
                if not c.metadata.get("audience")
                or c.metadata.get("audience") == audience
            ]

        ranked = integration_scan.rank_candidates(candidates)

        # Best-effort LLM rationales for the top slice — cap at the
        # module's MAX_LLM_RATIONALES to keep the budget bounded even
        # if a caller passes a huge top_n.
        rationale_cap = min(top_n, integration_scan.MAX_LLM_RATIONALES)
        rationale_fn = getattr(self, "_llm_rationale", None)
        llm_calls = await integration_scan.apply_llm_rationales(
            ranked, surface, rationale_fn, top_n=rationale_cap,
        )

        # Persist the full scan artifact so distill_integration_points
        # can re-project without rescanning. Storage uses the local
        # knowledge store with a 'scan_integration' tag — keeps the
        # pattern consistent with FR / milestone storage.
        scan_id = integration_scan.compute_scan_id({"kind": kind, "id": source_id})
        persistence_error: Optional[str] = None
        try:
            self._store_integration_scan(
                scan_id=scan_id,
                source={"kind": kind, "id": source_id},
                surface=surface,
                ranked=ranked,
                audience=audience,
            )
        except Exception as e:
            logger.warning("suggest_integration_points: artifact write failed: %s", e)
            persistence_error = str(e)

        extra: dict[str, Any] = {"llm_rationale_calls": llm_calls}
        # Signal persistence failure explicitly so callers can't accidentally
        # call ``distill_integration_points`` on an id that won't resolve.
        # We still return the computed scan id (as ``scan_id_unpersisted``)
        # so the value isn't lost, but ``scan_id`` itself is nulled — the
        # live-scan result is still fully available in ``top_candidates``.
        # PR #46 Copilot R3 finding #4.
        if persistence_error is not None:
            return self._project_scan_response(
                scan_id="",  # distill will not resolve — signal via explicit empty
                source={"kind": kind, "id": source_id, "surface": surface.to_public_dict()},
                ranked=ranked,
                top_n=top_n,
                detail=detail,
                extra={
                    **extra,
                    "persistence_error": persistence_error,
                    "scan_id_unpersisted": scan_id,
                },
            )

        return self._project_scan_response(
            scan_id=scan_id,
            source={"kind": kind, "id": source_id, "surface": surface.to_public_dict()},
            ranked=ranked,
            top_n=top_n,
            detail=detail,
            extra=extra,
        )

    @handler("distill_integration_points")
    async def handle_distill_integration_points(self, args):
        """Re-project a stored scan artifact without rescanning.

        ``scan_id`` is the id returned by ``suggest_integration_points``.
        Filtering is pure re-ranking — no new scan, no bus requests,
        no LLM calls. The same artifact id is echoed back unchanged.
        """
        scan_id = str(args.get("scan_id") or "").strip()
        if not scan_id:
            return {"error": "scan_id is required"}
        try:
            top_n = int(args.get("top_n") or 20)
        except (TypeError, ValueError):
            top_n = 20
        top_n = max(1, top_n)
        signal = str(args.get("signal") or "").strip()
        detail = str(args.get("detail") or "brief").strip() or "brief"

        entry = self.pipeline.knowledge.get(scan_id)
        if entry is None:
            msg = f"scan artifact not found: {scan_id!r}"
            await self._safe_report_gap("distill_integration_points", msg)
            return {"error": msg}

        # Artifact-type gate: refuse to distill entries that weren't
        # produced by ``suggest_integration_points``. The caller could
        # pass any KnowledgeEntry id whose content happens to parse as
        # JSON; without this check we'd return a misleading
        # ``from_artifact`` response instead of a clear error. PR #46
        # Copilot R4 finding #1.
        tags = getattr(entry, "tags", None) or []
        if "scan_integration" not in tags:
            msg = f"not an integration-scan artifact: {scan_id}"
            await self._safe_report_gap("distill_integration_points", msg)
            return {"error": msg}

        try:
            payload = json.loads(entry.content)
        except (ValueError, TypeError) as e:
            msg = f"scan artifact {scan_id!r} is malformed: {e}"
            await self._safe_report_gap("distill_integration_points", msg)
            return {"error": msg}

        # Defensive shape validation — older / truncated / hand-edited
        # KnowledgeEntry rows must not crash the handler. Each gate
        # surfaces a specific error so a caller can diagnose without
        # pulling the raw artifact.
        if not isinstance(payload, dict):
            msg = (
                f"scan artifact {scan_id!r} malformed: payload is "
                f"{type(payload).__name__}, expected dict"
            )
            await self._safe_report_gap("distill_integration_points", msg)
            return {"error": msg}

        # Payload-shape gate: even with the scan_integration tag, the
        # JSON body must carry the expected integration-scan keys
        # (candidates + source). Otherwise it's either a corrupted
        # artifact or a mis-tagged row — either way we shouldn't pretend
        # to distill it. PR #46 Copilot R4 finding #1.
        if "candidates" not in payload or "source" not in payload:
            msg = f"not an integration-scan artifact: {scan_id}"
            await self._safe_report_gap("distill_integration_points", msg)
            return {"error": msg}

        raw_candidates = payload.get("candidates")
        if raw_candidates is None:
            raw_candidates = []
        if not isinstance(raw_candidates, list):
            msg = (
                f"scan artifact {scan_id!r} malformed: candidates is "
                f"{type(raw_candidates).__name__}, expected list"
            )
            await self._safe_report_gap("distill_integration_points", msg)
            return {"error": msg}
        # The stored shape matches IntegrationCandidate.to_full(); rehydrate
        # into objects for uniform ranking with the live-scan path.
        # Non-dict entries and individual items with non-coercible fields
        # (e.g. a non-numeric score string, a metadata value that's a list
        # instead of a mapping) are skipped with a warning rather than
        # crashing the handler — an artifact full of bad rows still returns
        # whatever good rows survived. The response carries a
        # ``skipped_items`` counter so callers can tell the artifact was
        # partial without diffing against a fresh scan.
        #
        # Signal filtering happens post-rehydration so malformed non-dict
        # items are still counted in skipped_items — filtering them out
        # pre-rehydration would silently drop them, undermining the
        # "partial artifact" signal. PR #46 Copilot R7 finding #2.
        rehydrated: list[integration_scan.IntegrationCandidate] = []
        skipped = 0
        for c in raw_candidates:
            if not isinstance(c, dict):
                skipped += 1
                logger.warning(
                    "distill_integration_points: skipping non-dict candidate "
                    "in scan %s: %r",
                    scan_id, type(c).__name__,
                )
                continue
            # Per-item type gates: score must coerce to float; metadata
            # must be mapping-shaped (accept a missing/None field, reject
            # lists/strings which would raise in ``dict(...)``). PR #46
            # Copilot R3 finding #3.
            raw_score = c.get("score")
            try:
                score = float(raw_score) if raw_score is not None else 0.0
            except (TypeError, ValueError):
                skipped += 1
                logger.warning(
                    "distill_integration_points: skipping candidate with "
                    "non-numeric score in scan %s: %r (score=%r)",
                    scan_id, c.get("target_id"), raw_score,
                )
                continue
            raw_meta = c.get("metadata")
            if raw_meta is None:
                meta: dict[str, Any] = {}
            elif isinstance(raw_meta, dict):
                meta = dict(raw_meta)
            else:
                skipped += 1
                logger.warning(
                    "distill_integration_points: skipping candidate with "
                    "non-dict metadata in scan %s: %r (metadata type=%s)",
                    scan_id, c.get("target_id"), type(raw_meta).__name__,
                )
                continue
            rehydrated.append(integration_scan.IntegrationCandidate(
                kind=str(c.get("kind", "")),
                target_id=str(c.get("target_id", "")),
                signal=str(c.get("signal", "")),
                score=score,
                rationale=str(c.get("rationale", "")),
                metadata=meta,
            ))
        if signal:
            rehydrated = [r for r in rehydrated if r.signal == signal]
        ranked = integration_scan.rank_candidates(rehydrated)
        extra: dict[str, Any] = {"from_artifact": True, "signal_filter": signal}
        if skipped:
            extra["skipped_items"] = skipped
        # Rebuild the live-scan response shape: ``source.surface`` is a
        # nested key on the suggest path (see handle_suggest_integration_points)
        # but stored as a sibling of ``source`` in the artifact payload. Merge
        # them back so distill and suggest responses are symmetric — callers
        # reproducing a scan from the artifact can see what surface was
        # scanned. PR #46 Copilot R4 finding #2.
        #
        # Defensive type gate: a mis-tagged or corrupted artifact with a
        # non-dict ``source`` (string / list / number) would crash
        # ``dict(raw_source)`` on list/str inputs in non-obvious ways
        # (``dict(["a", "b"])`` raises ``ValueError``; ``dict("ab")`` raises
        # ``ValueError`` too). Surface a clear validation error rather than
        # bypass the earlier payload-shape gates. Same class as the
        # per-candidate validation (Copilot R3 finding #3) — PR #46 Copilot
        # R6 finding #1.
        # The earlier ``"source" not in payload`` gate catches a missing
        # key but lets ``"source": null`` through. Previously we defaulted
        # ``None`` to ``{}`` and proceeded silently, which produced
        # responses missing ``source.kind`` / ``source.id`` — consumers
        # expecting those fields would break without a clear error. A
        # single ``isinstance(..., dict)`` check cleanly rejects both
        # ``None`` and non-dict types (list/str/number) with one error
        # message. PR #46 Copilot R9 findings #2, #3.
        raw_source = payload.get("source")
        if not isinstance(raw_source, dict):
            msg = (
                f"scan artifact {scan_id!r} malformed: source is "
                f"{type(raw_source).__name__}, expected dict"
            )
            await self._safe_report_gap("distill_integration_points", msg)
            return {"error": msg}
        merged_source: dict[str, Any] = dict(raw_source)
        stored_surface = payload.get("surface")
        if stored_surface is not None and "surface" not in merged_source:
            merged_source["surface"] = stored_surface
        return self._project_scan_response(
            scan_id=scan_id,
            source=merged_source,
            ranked=ranked,
            top_n=top_n,
            detail=detail,
            extra=extra,
        )

    # -- integration scan helpers --

    async def _resolve_feature_surface(
        self, kind: str, source_id: str,
    ) -> tuple[integration_scan.FeatureSurface, Optional[list[dict]]]:
        """Load the underlying feature and extract a scan surface.

        Returns ``(surface, prefetched_registry)``. The second slot is
        the bus skill registry when ``kind == "skill"`` (fetched here to
        resolve the surface) and ``None`` otherwise. The handler threads
        the prefetched registry into ``scan_agent_skills`` to avoid a
        second bus round-trip — one fetch, one failure surface, lower
        latency. PR #46 Copilot R7 finding #4.

        Raises ``LookupError`` when the source can't be found (includes
        bus / network faults while resolving the skill registry — an
        unreachable registry is semantically a lookup miss) and
        ``ValueError`` when the id shape is unparseable. Callers convert
        both into an error-dict response.
        """
        if kind == "fr":
            fr = self.pipeline.frs.get(source_id)
            if fr is None:
                raise LookupError(f"FR {source_id!r} not found in developer store")
            return integration_scan.extract_feature_surface_from_fr(fr), None

        if kind == "pr":
            parsed = integration_scan.parse_pr_id(source_id)
            if parsed is None:
                raise ValueError(
                    f"PR id must be 'owner/repo#N' or a canonical GitHub URL, got {source_id!r}"
                )
            owner, repo_name, pr_number = parsed
            gh = self._github_client()
            repo_slug = f"{owner}/{repo_name}"
            # ``gh.get_pr`` raises ``GithubClientError`` for HTTP/network
            # faults and 404s; the handler's caller only handles
            # ``(ValueError, LookupError)`` so we normalise GitHub faults
            # into ``LookupError`` here (the PR can't be resolved without
            # a reachable API — semantically a lookup miss). Same shape
            # as the ``_fetch_remote_skills`` wrap (PR #46 Copilot R2).
            from developer.github_client import GithubClientError
            try:
                pr_data = await gh.get_pr(repo_slug, pr_number)
            except (ValueError, LookupError):
                raise
            except GithubClientError as e:
                raise LookupError(
                    f"GitHub API unavailable while resolving PR {source_id!r}: {e}"
                ) from e
            except Exception as e:  # noqa: BLE001 — any httpx/network error
                raise LookupError(
                    f"GitHub API unavailable while resolving PR {source_id!r}: {e}"
                ) from e
            if not pr_data.get("merged"):
                raise ValueError(
                    f"PR {source_id!r} is not merged (state={pr_data.get('state')!r}); "
                    "MVP accepts merged PRs only"
                )
            # Body isn't returned by GithubClient.get_pr's default projection;
            # title covers most of the signal for MVP extraction.
            return integration_scan.extract_feature_surface_from_pr(
                pr_id=source_id,
                title=pr_data.get("title", ""),
                body=pr_data.get("body", "") or "",
                owner=owner, repo=repo_name,
            ), None

        if kind == "skill":
            # source_id is '<agent>.<skill>'; resolve via the bus skill
            # registry to pull the description + args schema.
            # ``_fetch_remote_skills`` can raise network / HTTP errors when
            # the bus is unreachable; the handler's caller only handles
            # ``ValueError`` / ``LookupError`` so we normalise bus/network
            # faults into ``LookupError`` here (the skill can't be located
            # without a reachable registry; that's semantically a lookup miss
            # from the handler's perspective).
            try:
                skills = await self._fetch_remote_skills()
            except (ValueError, LookupError):
                raise
            except Exception as e:  # noqa: BLE001 — any httpx/bus error
                raise LookupError(
                    f"skill registry unavailable while resolving {source_id!r}: {e}"
                ) from e
            # Require fully-qualified ``<agent>.<skill>`` form. A bare
            # skill name is ambiguous — multiple agents commonly expose
            # the same name (``health_check``, ``file_bug``, …) and
            # first-match-wins is non-deterministic. Worse, the resolved
            # skill would often match itself against the scan (see
            # ``_filter_self_reference_skill_candidates``), producing a
            # nonsensical self-direct_replace suggestion. PR #46 Copilot R5.
            if "." not in source_id:
                raise LookupError(
                    f"source_id must be 'agent.skill', got {source_id!r}"
                )
            agent_id, skill_name = source_id.split(".", 1)
            if not agent_id or not skill_name:
                raise LookupError(
                    f"source_id must be 'agent.skill', got {source_id!r}"
                )
            match = next(
                (
                    row for row in skills
                    if row.get("name") == skill_name
                    and row.get("agent_id") == agent_id
                ),
                None,
            )
            if match is None:
                raise LookupError(
                    f"skill {source_id!r} not found in bus registry"
                )
            return integration_scan.extract_feature_surface_from_skill(
                skill_id=source_id,
                description=match.get("description", ""),
                agent_id=match.get("agent_id", ""),
                args_schema=match.get("parameters"),
            ), skills

        # Unreachable — validated at handler entry, but belt-and-braces.
        raise ValueError(f"unknown feature kind: {kind!r}")

    async def _fetch_remote_skills(self) -> list[dict]:
        """Return the bus-side skill registry as a list of dicts.

        Uses the agent's own :attr:`_http` client + ``self.bus_url`` so
        tests can monkeypatch the attribute directly. Exceptions from
        ``client.get`` (network faults) or ``response.raise_for_status()``
        (HTTP 4xx/5xx) propagate to the caller; callers are responsible
        for catching + logging and degrading to an empty-registry scan
        path. The ``_http is None`` branch below still returns ``[]``
        (pre-init / older base class) — that's the only fall-through
        default. PR #46 Copilot R9 finding #1.
        """
        # _http is set by BaseAgent.__init__. If we somehow got constructed
        # without it (older base class), degrade to empty list.
        client = getattr(self, "_http", None)
        if client is None:
            return []
        response = await client.get(f"{self.bus_url}/v1/skills")
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, list) else []

    async def _fetch_subscriber_counts(self, topics: list[str]) -> dict[str, int]:
        """Per-topic subscriber counts.

        No canonical bus endpoint exposes per-topic subscribers yet — the
        relevant data lives in bus-side ``subscriptions`` table but isn't
        surfaced via HTTP. For MVP we treat the map as empty (every
        listed topic counts as having zero subscribers, which is what
        wire_subscriber is meant to flag). Tests inject a real map by
        monkeypatching this method. When the bus grows a proper endpoint
        (tracked as follow-up), this method picks it up without touching
        the handler.
        """
        if not topics:
            return {}
        return {}

    def _store_integration_scan(
        self, *, scan_id: str,
        source: dict[str, Any],
        surface: integration_scan.FeatureSurface,
        ranked: list[integration_scan.IntegrationCandidate],
        audience: str,
    ) -> None:
        """Persist the scan as a derived KnowledgeEntry.

        Matches the ``identify_gaps`` precedent in librarian_agent in
        spirit — a single JSON-serialized artifact indexed by a stable
        id — but uses the developer-owned KnowledgeStore rather than the
        bus artifact service so the distill path is a pure local read
        with no round-trip.
        """
        from khonliang.knowledge.store import (
            EntryStatus, KnowledgeEntry, Tier,
        )
        payload = {
            "source": source,
            "surface": surface.to_public_dict(),
            "candidates": [c.to_full() for c in ranked],
            "audience": audience,
            "generated_at": time.time(),
        }
        entry = KnowledgeEntry(
            id=scan_id,
            tier=Tier.DERIVED,
            title=f"Integration scan for {source.get('kind')}:{source.get('id')}",
            content=json.dumps(payload, default=str, separators=(",", ":")),
            source="developer.integration_scan",
            scope="development",
            confidence=1.0,
            status=EntryStatus.DISTILLED,
            tags=["scan_integration", f"kind:{source.get('kind', '')}"],
            metadata={
                "source_kind": source.get("kind", ""),
                "source_id": source.get("id", ""),
                "candidate_count": len(ranked),
                "audience": audience,
            },
        )
        self.pipeline.knowledge.add(entry)

    def _project_scan_response(
        self, *, scan_id: str, source: dict[str, Any],
        ranked: list[integration_scan.IntegrationCandidate],
        top_n: int, detail: str, extra: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        # ``detail`` is a tri-state — ``brief`` (default), ``compact``, or
        # ``full``. Unknown values fall through to ``brief`` so a typo in
        # the caller doesn't surface as a scan error; the skill schema
        # enumerates the valid values.
        top = ranked[:top_n]
        if detail == "full":
            projected = [c.to_full() for c in top]
        elif detail == "compact":
            projected = [c.to_compact() for c in top]
        else:
            projected = [c.to_brief() for c in top]
        # Hint selection depends on whether the scan actually persisted.
        # When ``scan_id`` is empty the handler has signalled a persistence
        # failure (see ``handle_suggest_integration_points``); pointing
        # callers at ``distill_integration_points`` would send them into
        # a guaranteed "scan_id is required" error. Explain the situation
        # and recommend the retry path instead. PR #46 Copilot R5.
        if scan_id:
            hint = (
                "Use distill_integration_points(scan_id, top_n=..., signal=...) "
                "to filter without rescanning"
            )
        else:
            hint = (
                "scan persistence failed; re-run suggest_integration_points "
                "to retry — distill_integration_points is unavailable without "
                "a persisted scan_id"
            )
        response = {
            "scan_id": scan_id,
            "source": source,
            "total_candidates": len(ranked),
            "top_candidates": projected,
            "hint": hint,
        }
        if extra:
            response.update(extra)
        return response

    def _github_client(self):
        """Lazy GithubClient factory, overridable for tests.

        Kept as a method (not a property) so tests can monkeypatch it
        with a plain function returning a stub without worrying about
        descriptor semantics.
        """
        from developer.github_client import GithubClient
        return GithubClient()

    # -- developer-owned FR work planning --

    @handler("work_units")
    async def handle_work_units(self, args):
        """Return developer-owned FR work units ranked by local FR state."""
        target = args.get("target") or None
        max_frs = _positive_int_arg(args, "max_frs", default=5)
        if isinstance(max_frs, dict):
            await self._safe_report_gap("work_units", max_frs["error"])
            return max_frs
        # fr_developer_c6789cdd: ``cluster_by`` selects the
        # within-(target, concept) grouping strategy. ``alpha``
        # preserves the original behavior (sort by fr_id, slice).
        # ``title_prefix`` parses a leading code like ``A1:``, ``B5:``
        # from the FR title and groups by the letter so deliberately-
        # structured batches (a wishlist with phase tags) don't get
        # sliced across phases.
        cluster_by_raw = str(args.get("cluster_by") or "alpha").strip().lower()
        if cluster_by_raw not in _WORK_UNIT_CLUSTER_STRATEGIES:
            # Format matches the rest of the codebase
            # (``priority must be one of ['high', 'low', 'medium'], got 'x'``)
            # — pipe-joined was inconsistent and read like a regex
            # alternation. PR #68 review pass-2.
            return {
                "error": (
                    f"cluster_by must be one of "
                    f"{sorted(_WORK_UNIT_CLUSTER_STRATEGIES)}, "
                    f"got {cluster_by_raw!r}"
                )
            }
        frs = self.pipeline.frs.list(target=target)
        if not frs:
            return {"work_units": [], "source": "none", "error": "no developer-owned FRs available"}

        work_units = _work_units_from_local_frs(
            frs, max_size=max_frs, cluster_by=cluster_by_raw
        )
        return {
            "work_units": work_units,
            "source": "developer_local",
            "count": len(work_units),
            "max_frs": max_frs,
            "cluster_by": cluster_by_raw,
        }

    @handler("next_work_unit")
    async def handle_next_work_unit(self, args):
        """Get the single highest-ranked work unit."""
        result = await self.handle_work_units(args)
        if "error" in result:
            return {"error": result["error"]}
        units = result.get("work_units", [])
        if not units:
            return {"error": "no work units available"}
        return {
            "work_unit": units[0],
            "remaining": len(units) - 1,
            "source": result.get("source", "unknown"),
            "max_frs": result.get("max_frs", 5),
        }

    @handler("propose_milestone_from_work_unit")
    async def handle_propose_milestone_from_work_unit(self, args):
        from developer.milestone_store import MilestoneError

        # Reject top-level `frs=[...]` outright — it's never the right
        # shape. A caller wanting to bundle a specific set must nest
        # the IDs inside a `work_unit` object; a caller wanting auto-
        # pick passes nothing. Anything in between (top-level `frs`
        # alongside an empty/missing work_unit, etc.) used to silently
        # fall through to next_work_unit and produce an auto-selected
        # milestone, which looked like success but bundled the wrong
        # FR set.
        if "frs" in args:
            return {
                "error": (
                    "top-level 'frs' is not honored; pass "
                    "{'work_unit': {'frs': [...], 'name': '...', "
                    "'concept': '...', 'targets': [...]}, 'title': ..., "
                    "'summary': ...}"
                )
            }

        try:
            work_unit = _parse_work_unit_arg(args.get("work_unit"))
            source = "provided_work_unit"
            if not work_unit:
                next_result = await self.handle_next_work_unit(args)
                if "error" in next_result:
                    return next_result
                work_unit = next_result.get("work_unit") or {}
                source = next_result.get("source", "work_unit")
            # Build the ``fr_id -> full description`` sidecar map so
            # draft_spec carries each FR's design-intent prose, and so
            # later mutations (update_status / supersede / update_frs
            # → _refresh_draft_spec) re-render with the same prose
            # intact. The persisted ``work_unit`` shape stays exactly
            # what the caller passed; descriptions live in their own
            # bucket on the milestone. PR #64 review pass-4 finding 1
            # + pass-5 finding 1.
            fr_descriptions = _build_fr_descriptions_map(
                work_unit, self.pipeline.frs
            )
            # Empty lookup (all FRs unresolvable / store outage) →
            # ``None`` so the store preserves the cached sidecar
            # wholesale. Non-empty lookup → pass through; the store
            # now overlays a partial map onto the existing sidecar
            # rather than replacing wholesale, so a partially-degraded
            # lookup keeps prose for the FRs that previously resolved.
            # PR #64 pass-6 + pass-7 findings.
            fr_descriptions_arg = fr_descriptions if fr_descriptions else None
            # Phase 3 pass-through: empty `project` maps to None =
            # preserve-existing-or-default (store's documented
            # re-propose semantics); an explicit slug — including
            # DEFAULT_PROJECT — always overrides.
            project_raw = str(args.get("project") or "").strip()
            project = project_raw or None
            milestone = self.pipeline.milestones.propose_from_work_unit(
                work_unit,
                fr_descriptions=fr_descriptions_arg,
                target=args.get("target", ""),
                title=args.get("title", ""),
                summary=args.get("summary", ""),
                source=source,
                project=project,
                fr_store=self.pipeline.frs,
            )
        except (MilestoneError, ValueError, TypeError) as e:
            await self.report_gap("propose_milestone_from_work_unit", str(e))
            return {"error": str(e)}
        return {"milestone": milestone.to_public_dict()}

    @handler("get_milestone")
    async def handle_get_milestone(self, args):
        milestone_id = args.get("milestone_id", "")
        if not milestone_id:
            return {"error": "milestone_id is required"}
        milestone = self.pipeline.milestones.get(milestone_id)
        if milestone is None:
            return {"milestone": None, "reason": f"unknown milestone id: {milestone_id}"}
        return {"milestone": milestone.to_public_dict()}

    @handler("list_milestones")
    async def handle_list_milestones(self, args):
        from developer.milestone_store import MilestoneError

        # Phase 3 pass-through: empty project → None = all projects;
        # slug partitions to that project only.
        project_raw = str(args.get("project") or "").strip()
        project = project_raw or None
        try:
            milestones = self.pipeline.milestones.list(
                target=args.get("target", ""),
                status=args.get("status", ""),
                # `_bool_arg` — naive bool() treats "false" as True.
                include_archived=_bool_arg(args, "include_archived", default=False),
                project=project,
            )
        except MilestoneError as e:
            await self.report_gap("list_milestones", str(e))
            return {"error": str(e)}
        return {
            "count": len(milestones),
            "milestones": [m.to_public_dict() for m in milestones],
        }

    @handler("draft_spec_from_milestone")
    async def handle_draft_spec_from_milestone(self, args):
        milestone_id = args.get("milestone_id", "")
        if not milestone_id:
            return {"error": "milestone_id is required"}
        milestone = self.pipeline.milestones.get(milestone_id)
        if milestone is None:
            return {"error": f"unknown milestone id: {milestone_id}"}
        return {
            "milestone_id": milestone.id,
            "title": milestone.title,
            "draft_spec": milestone.draft_spec,
        }

    @handler("review_milestone_scope")
    async def handle_review_milestone_scope(self, args):
        from developer.milestone_store import MilestoneError

        milestone_id = args.get("milestone_id", "")
        if not milestone_id:
            return {"error": "milestone_id is required"}
        try:
            return self.pipeline.milestones.review_scope(
                milestone_id,
                review_terms=_parse_paths(args.get("review_terms", "AutoGen,GRA")),
            )
        except MilestoneError as e:
            await self.report_gap("review_milestone_scope", str(e))
            return {"error": str(e)}

    @handler("update_milestone_status")
    async def handle_update_milestone_status(self, args):
        from developer.milestone_store import MilestoneError

        milestone_id = args.get("milestone_id", "")
        status = args.get("status", "")
        if not milestone_id:
            return {"error": "milestone_id is required"}
        if not status:
            return {"error": "status is required"}
        try:
            milestone = self.pipeline.milestones.update_status(
                milestone_id,
                status,
                notes=args.get("notes", ""),
                force=_bool_arg(args, "force", False),
            )
        except MilestoneError as e:
            await self._safe_report_gap("update_milestone_status", str(e))
            return {"error": str(e)}
        return {"milestone": milestone.to_public_dict()}

    @handler("supersede_milestone")
    async def handle_supersede_milestone(self, args):
        from developer.milestone_store import MilestoneError

        superseded_id = args.get("superseded_id", "")
        superseded_by_id = args.get("superseded_by_id", "")
        if not superseded_id or not superseded_by_id:
            return {
                "error": "both superseded_id and superseded_by_id are required"
            }
        try:
            milestone = self.pipeline.milestones.supersede(
                superseded_id,
                superseded_by_id,
                rationale=args.get("rationale", ""),
            )
        except MilestoneError as e:
            await self._safe_report_gap("supersede_milestone", str(e))
            return {"error": str(e)}
        return {"milestone": milestone.to_public_dict()}

    @handler("update_milestone_frs")
    async def handle_update_milestone_frs(self, args):
        from developer.milestone_store import MilestoneError

        # Reject the common-but-wrong arg names upfront so a caller
        # who reached for the obvious shape gets a useful pointer
        # instead of an ok=true silent no-op.
        for wrong_name in ("add", "remove", "add_frs", "remove_frs"):
            if wrong_name in args:
                return {
                    "error": (
                        f"unknown arg {wrong_name!r}; use "
                        "'add_fr_ids' / 'remove_fr_ids' "
                        "(comma-separated fr_ids)"
                    )
                }

        milestone_id = args.get("milestone_id", "")
        if not milestone_id:
            return {"error": "milestone_id is required"}

        add_fr_ids = _parse_paths(args.get("add_fr_ids", ""))
        remove_fr_ids = _parse_paths(args.get("remove_fr_ids", ""))
        if not add_fr_ids and not remove_fr_ids:
            return {
                "error": (
                    "no changes specified; pass non-empty "
                    "'add_fr_ids' and/or 'remove_fr_ids' "
                    "(comma-separated fr_ids)"
                )
            }

        try:
            milestone = self.pipeline.milestones.update_frs(
                milestone_id,
                add_fr_ids=add_fr_ids,
                remove_fr_ids=remove_fr_ids,
                notes=args.get("notes", ""),
                fr_store=self.pipeline.frs,
            )
        except MilestoneError as e:
            await self._safe_report_gap("update_milestone_frs", str(e))
            return {"error": str(e)}
        return {"milestone": milestone.to_public_dict()}

    @handler("delete_milestone")
    async def handle_delete_milestone(self, args):
        from developer.milestone_store import MilestoneError

        milestone_id = args.get("milestone_id", "")
        if not milestone_id:
            return {"error": "milestone_id is required"}
        try:
            return self.pipeline.milestones.delete(
                milestone_id,
                reason=args.get("reason", ""),
                fr_store=self.pipeline.frs,
            )
        except MilestoneError as e:
            await self._safe_report_gap("delete_milestone", str(e))
            return {"error": str(e)}

    @handler("audit_link_integrity")
    async def handle_audit_link_integrity(self, args):
        from developer.link_integrity import audit_link_integrity

        project = args.get("project") or None
        return audit_link_integrity(
            self.pipeline.frs, self.pipeline.milestones, project=project,
        )

    @handler("repair_link_integrity")
    async def handle_repair_link_integrity(self, args):
        from developer.link_integrity import repair_link_integrity

        project = args.get("project") or None
        dry_run = _bool_arg(args, "dry_run", default=True)
        return repair_link_integrity(
            self.pipeline.frs, self.pipeline.milestones,
            project=project, dry_run=dry_run,
        )

    @handler("migrate_frs_from_researcher")
    async def handle_migrate_frs_from_researcher(self, args):
        """Copy researcher FR records into developer's authoritative FR store."""
        from developer.migrations.fr_data_from_researcher import migrate

        source_db = args.get("source_db", "")
        if not source_db:
            return {"error": "source_db is required"}
        try:
            report = migrate(source_db, self.pipeline.frs, apply=bool(args.get("apply", False)))
        except Exception as e:
            await self.report_gap("migrate_frs_from_researcher", str(e))
            return {"error": str(e)}
        return {
            "dry_run": report.dry_run,
            "source_db": report.source_db,
            "target_db": report.target_db,
            "frs_found": report.frs_found,
            "frs_migrated": report.frs_migrated,
            "frs_already_present": report.frs_already_present,
            "frs_skipped": list(report.frs_skipped),
            "capabilities_found": report.capabilities_found,
            "capabilities_migrated": report.capabilities_migrated,
            "capabilities_already_present": report.capabilities_already_present,
            "summary": report.summary(),
        }

    @handler("normalize_legacy_fr_descriptions")
    async def handle_normalize_legacy_fr_descriptions(self, args):
        """Tier 1 mechanical slice of fr_developer_68b4db12: clean FR
        descriptions that are still a raw embedded-JSON blob from early
        ingestion. Defaults to a dry-run report; pass apply=true to write.
        """
        from developer.migrations.normalize_legacy_fr_descriptions import (
            normalize_legacy_fr_descriptions,
        )

        apply = _bool_arg(args, "apply", default=False)
        report = normalize_legacy_fr_descriptions(self.pipeline.frs, apply=apply)
        return {
            "dry_run": report.dry_run,
            "checked": report.checked,
            "matched": report.matched,
            "normalized": report.normalized,
            "already_normalized": report.already_normalized,
            "ids": list(report.ids),
            "summary": report.summary(),
        }

    @handler("prepare_development_handoff")
    async def handle_prepare_development_handoff(self, args):
        """Create the compact handoff a coding session needs to start work."""
        from developer.milestone_store import MilestoneError

        try:
            # Three-mode dispatch on the caller's intent:
            #
            # - ``milestone_id`` set (and non-empty) → use-existing
            #   mode. Resolve the milestone, reuse its persisted
            #   ``work_unit``, skip ``propose_from_work_unit``. Closes
            #   ``fr_developer_9f179e61`` dogfood: previously,
            #   ``prepare_development_handoff`` always called
            #   ``propose_from_work_unit`` so a caller already in
            #   possession of a milestone got a duplicate
            #   ``ms_*_<other_hash>`` row instead of a handoff against
            #   the original.
            # - ``work_unit`` set → caller-supplied work unit; propose
            #   a (possibly-new) milestone from it. Pre-existing
            #   behavior; ``propose_from_work_unit`` is itself
            #   idempotent on (target, title, fr_ids), so re-handoff
            #   with the same payload lands on the same id.
            # - Neither → auto-pick via ``handle_next_work_unit``.
            #
            # Combining ``milestone_id`` and ``work_unit`` is ambiguous
            # (which view of the bundle wins?), so the use-existing
            # branch refuses if both are set; the caller must pick.
            milestone_id_raw = str(args.get("milestone_id") or "").strip()
            inline_work_unit_raw = str(args.get("work_unit") or "").strip()
            if milestone_id_raw and inline_work_unit_raw:
                return {
                    "error": (
                        "milestone_id and work_unit are mutually exclusive "
                        "(use milestone_id to attach to an existing "
                        "milestone, work_unit to create or re-propose one)"
                    )
                }

            milestone = None
            work_unit: dict[str, Any] = {}
            source = "provided_work_unit"
            remaining = None
            review_terms = _parse_paths(args.get("review_terms", "AutoGen,GRA"))

            if milestone_id_raw:
                # Use-existing mode: resolve the milestone, reuse its
                # persisted work_unit verbatim. No new propose, no new
                # id, no fr_store re-enrichment (the milestone already
                # carries its ``fr_descriptions`` sidecar).
                milestone = self.pipeline.milestones.get(milestone_id_raw)
                if milestone is None:
                    return {
                        "error": (
                            f"unknown milestone id: {milestone_id_raw!r} "
                            "(use a milestone id from list_milestones, or "
                            "drop milestone_id to propose a new one from a "
                            "work_unit)"
                        )
                    }
                work_unit = dict(milestone.work_unit or {})
                source = "existing_milestone"
            else:
                work_unit = _parse_work_unit_arg(args.get("work_unit"))
                if not work_unit:
                    next_result = await self.handle_next_work_unit(args)
                    if "error" in next_result:
                        return next_result
                    work_unit = next_result.get("work_unit") or {}
                    source = next_result.get("source", "work_unit")
                    remaining = next_result.get("remaining")

                # Same sidecar build + preserve-on-empty contract as
                # propose_milestone_from_work_unit; see that handler for
                # the persistence-vs-render rationale and the pass-6
                # ``None``-when-empty preservation guard. PR #64 review
                # pass-4 finding 1 + pass-5 finding 1 + pass-6 finding 1.
                fr_descriptions = _build_fr_descriptions_map(
                    work_unit, self.pipeline.frs
                )
                fr_descriptions_arg = fr_descriptions if fr_descriptions else None

                # Forward the caller's ``project`` arg through to
                # ``propose_from_work_unit`` so a handoff for a
                # non-default project lands the milestone under that
                # project rather than the previously-stored or
                # DEFAULT_PROJECT slug. PR #64 review pass-9
                # suppressed-low-confidence finding.
                handoff_project_raw = str(args.get("project") or "").strip()
                handoff_project = handoff_project_raw or None

                milestone = self.pipeline.milestones.propose_from_work_unit(
                    work_unit,
                    fr_descriptions=fr_descriptions_arg,
                    target=args.get("target", ""),
                    title=args.get("title", ""),
                    summary=args.get("summary", ""),
                    source=source,
                    project=handoff_project,
                    fr_store=self.pipeline.frs,
                )

            review = self.pipeline.milestones.review_scope(
                milestone.id,
                review_terms=review_terms,
            )
        except (MilestoneError, ValueError, TypeError) as e:
            await self.report_gap("prepare_development_handoff", str(e))
            return {"error": str(e)}

        recommendation = review.get("recommendation", "")
        response = {
            "status": "ready" if recommendation == "ready_for_spec" else "needs_review",
            "source": source,
            "milestone": milestone.to_public_dict(),
            "work_unit": work_unit,
            "scope_review": review,
            "draft_spec": milestone.draft_spec,
            "suggested_next_actions": _handoff_next_actions(
                milestone.id,
                recommendation,
                review_terms=review_terms,
            ),
        }
        if remaining is not None:
            response["remaining_work_units"] = remaining
        return response

    # The full set of args handle_create_session_checkpoint reads.
    # Anything outside this set is rejected loudly — historically
    # `summary` / `open_items` were silently dropped while the call
    # returned ok, so a caller trusting the response believed its
    # checkpoint text was persisted when it wasn't (bug_developer_6bfce7c0,
    # same family as bug_developer_51fb98c9).
    _CREATE_SESSION_CHECKPOINT_ARGS = frozenset({
        "cwd", "fr_id", "work_unit", "repo", "pr_number", "tests",
        "evidence_query", "next_actions", "summary", "open_items",
        "context_tokens", "context_limit", "idle_minutes",
    })

    @handler("create_session_checkpoint")
    async def handle_create_session_checkpoint(self, args):
        """Create a compact checkpoint for cache-aware session exit/resume."""
        from developer.session_checkpoint import build_session_checkpoint

        unknown = set(args) - self._CREATE_SESSION_CHECKPOINT_ARGS
        if unknown:
            return {
                "error": (
                    f"unsupported args for create_session_checkpoint: "
                    f"{', '.join(sorted(unknown))}. accepted args: "
                    f"{', '.join(sorted(self._CREATE_SESSION_CHECKPOINT_ARGS))}."
                )
            }

        cwd = args.get("cwd", "")
        if not cwd:
            return {"error": "cwd is required"}
        fr_id = args.get("fr_id", "")
        fr = None
        if fr_id:
            fr = self.pipeline.frs.get(fr_id)
            if fr is None:
                return {"error": f"unknown FR id: {fr_id}"}
        try:
            git = self._git_client(cwd)
            status = git.status()
            head_sha = git.rev_parse("HEAD")
        except GitClientError as e:
            await self._safe_report_gap("create_session_checkpoint", str(e))
            return {"error": str(e)}

        work_unit = _parse_json_dict(args.get("work_unit"))
        if isinstance(work_unit, dict) and "error" in work_unit:
            return work_unit
        pr_ready = await self._optional_pr_ready(args)
        if isinstance(pr_ready, dict) and "error" in pr_ready:
            return pr_ready
        tests = _parse_json_dict(args.get("tests"))
        if isinstance(tests, dict) and "error" in tests:
            return tests
        evidence = []
        evidence_query = str(args.get("evidence_query") or "").strip()
        if evidence_query:
            try:
                evidence_result = await self.handle_get_paper_context({"query": evidence_query})
            except Exception as e:
                await self._safe_report_gap("create_session_checkpoint", str(e))
                evidence_result = {"error": str(e)}
            evidence.append({
                "query": evidence_query,
                "summary": _compact_jsonish(evidence_result, limit=1200),
            })
        checkpoint = build_session_checkpoint(
            fr=fr,
            work_unit=work_unit,
            repo_path=str(cwd),
            git_status=status,
            head_sha=head_sha,
            pr_ready=pr_ready,
            tests=tests or None,
            evidence=evidence,
            agent_state={
                "agent_id": self.agent_id,
                "bus_url": self.bus_url,
                "developer_db": str(self.pipeline.config.db_path),
            },
            next_actions=_parse_paths(args.get("next_actions", "")),
            summary=str(args.get("summary") or "").strip(),
            open_items=_parse_paths(args.get("open_items", "")),
            context_tokens=_int_arg(args, "context_tokens", 0),
            context_limit=_int_arg(args, "context_limit", 0),
            idle_minutes=_float_arg(args, "idle_minutes", 0.0),
        )
        return {"checkpoint": checkpoint}

    @handler("resume_session_checkpoint")
    async def handle_resume_session_checkpoint(self, args):
        """Build a compact launch briefing from a prior checkpoint."""
        from developer.session_checkpoint import build_resume_briefing

        cwd = args.get("cwd", "")
        if not cwd:
            return {"error": "cwd is required"}
        checkpoint = _parse_json_dict(args.get("checkpoint"))
        if not checkpoint:
            return {"error": "checkpoint is required"}
        if "error" in checkpoint:
            return checkpoint
        try:
            git = self._git_client(cwd)
            status = git.status()
            head_sha = git.rev_parse("HEAD")
        except GitClientError as e:
            await self._safe_report_gap("resume_session_checkpoint", str(e))
            return {"error": str(e)}

        pr_ready = await self._optional_pr_ready(args)
        if isinstance(pr_ready, dict) and "error" in pr_ready:
            return pr_ready
        return {
            "resume": build_resume_briefing(
                checkpoint,
                current_git_status=status,
                current_head_sha=head_sha,
                current_pr_ready=pr_ready,
            )
        }

    @handler("audit_repo_hygiene")
    async def handle_audit_repo_hygiene(self, args):
        """Return compact repo hygiene sections without writing files."""
        from developer.repo_hygiene import audit_repo_hygiene

        repo_path = args.get("repo_path", "")
        if not repo_path:
            return {"error": "repo_path is required"}
        try:
            audit = audit_repo_hygiene(
                repo_path,
                include_text_scan=_bool_arg(args, "include_text_scan", True),
                max_text_files=_int_arg(args, "max_text_files", 120),
            )
        except Exception as e:
            await self._safe_report_gap("audit_repo_hygiene", str(e))
            return {"error": str(e)}
        return {"audit": audit.to_dict()}

    @handler("apply_repo_hygiene_plan")
    async def handle_apply_repo_hygiene_plan(self, args):
        """Write the generated repo hygiene audit artifact into a repo."""
        from developer.repo_hygiene import (
            apply_repo_hygiene_plan,
            audit_repo_hygiene,
        )

        repo_path = args.get("repo_path", "")
        if not repo_path:
            return {"error": "repo_path is required"}
        try:
            audit = audit_repo_hygiene(
                repo_path,
                include_text_scan=_bool_arg(args, "include_text_scan", True),
                max_text_files=_int_arg(args, "max_text_files", 120),
            )
            applied = apply_repo_hygiene_plan(
                audit,
                audit_path=args.get("audit_path") or "docs/repo-hygiene-audit.md",
                overwrite=_bool_arg(args, "overwrite", True),
            )
        except Exception as e:
            await self._safe_report_gap("apply_repo_hygiene_plan", str(e))
            return {"error": str(e)}
        result = audit.to_dict()
        result["applied_changes"] = applied.get("applied_changes", [])
        result["skipped"] = applied.get("skipped", "")
        return {"audit": result}

    # ------------------------------------------------------------------
    # Dev-repo registry (fr_developer_5f3dc62e)
    # ------------------------------------------------------------------

    @handler("dev_repos_register")
    async def handle_dev_repos_register(self, args):
        from developer.dev_repo_store import DevRepoError

        project = str(args.get("project") or "").strip()
        repo_path = str(args.get("repo_path") or "").strip()
        if not project:
            return {"error": "project is required"}
        if not repo_path:
            return {"error": "repo_path is required"}
        try:
            root = GitClient(Path(repo_path).expanduser()).require_worktree_root()
        except (OSError, ValueError, RuntimeError) as e:
            return {"error": f"invalid argument: {e}"}
        try:
            repo = self.pipeline.dev_repos.register(
                project,
                str(root),
                default_branch=str(args.get("default_branch") or "main").strip() or "main",
                remote_url=str(args.get("remote_url") or "").strip(),
                test_command=str(args.get("test_command") or "").strip(),
                compile_command=str(args.get("compile_command") or "").strip(),
                reviewer_convention=str(args.get("reviewer_convention") or "").strip(),
                owning_agents=_parse_paths(args.get("owning_agents")),
            )
        except DevRepoError as e:
            return {"error": f"invalid argument: {e}"}
        return {"repo": repo.to_dict()}

    @handler("dev_repos_list")
    async def handle_dev_repos_list(self, args):
        scope = _parse_paths(args.get("scope")) or None
        repos = self.pipeline.dev_repos.list(scope=scope)
        return {"count": len(repos), "repos": [r.to_dict() for r in repos]}

    @handler("dev_repos_get")
    async def handle_dev_repos_get(self, args):
        from developer.dev_repo_store import DevRepoError

        project = str(args.get("project") or "").strip()
        if not project:
            return {"error": "project is required"}
        try:
            repo = self.pipeline.dev_repos.get(project)
        except DevRepoError as e:
            return {"error": f"invalid argument: {e}"}
        if repo is None:
            return {"repo": None}
        return {"repo": repo.to_dict()}

    @handler("dev_repos_resolve_target")
    async def handle_dev_repos_resolve_target(self, args):
        from developer.dev_repo_store import DevRepoError, resolve_fr_target

        fr_id = str(args.get("fr_id") or "").strip()
        if not fr_id:
            return {"error": "fr_id is required"}
        try:
            return resolve_fr_target(self.pipeline.frs, self.pipeline.dev_repos, fr_id)
        except DevRepoError as e:
            return {"error": f"invalid argument: {e}"}

    @handler("git_status_all")
    async def handle_git_status_all(self, args):
        """Aggregate git status across every registered dev repo.

        Best-effort per-repo: a repo whose ``repo_path`` no longer
        exists, isn't a git checkout, or otherwise fails to read status
        surfaces an ``{"error": ...}`` entry rather than failing the
        whole aggregate — one broken registration shouldn't hide the
        status of every other repo.
        """

        scope = _parse_paths(args.get("scope")) or None
        pipeline = self.pipeline
        repos = pipeline.dev_repos.list(scope=scope)
        workspaces = Workspaces(pipeline.config, repos if scope is None else pipeline.dev_repos.list())
        results = []
        for repo in repos:
            entry: dict[str, Any] = {"project": repo.project, "repo_path": repo.repo_path}
            try:
                s = workspaces.git_client(repo.repo_path).status()
            except GitClientError as e:
                entry["error"] = str(e)
            else:
                entry.update({
                    "branch": s.branch,
                    "is_dirty": s.is_dirty,
                    "untracked": s.untracked,
                    "modified": s.modified,
                    "staged": s.staged,
                    "deleted": s.deleted,
                    "ahead": s.ahead,
                    "behind": s.behind,
                    "detached": s.detached,
                })
            results.append(entry)
        return {"count": len(results), "repos": results}

    @handler("audit_repo_hygiene_all")
    async def handle_audit_repo_hygiene_all(self, args):
        """Run audit_repo_hygiene per registered repo; cache the disposition.

        Thin wrapper over the existing single-repo ``audit_repo_hygiene``
        (per fr_developer_5f3dc62e's scoping note: this is a fan-out, not
        a reimplementation). Best-effort per-repo, same rationale as
        ``git_status_all``. On success, stamps
        ``last_hygiene_audit_at`` / ``last_hygiene_disposition`` on the
        registry entry via :meth:`DevRepoStore.record_hygiene_audit`.
        """
        from developer.dev_repo_store import DevRepoError
        from developer.repo_hygiene import audit_repo_hygiene

        scope = _parse_paths(args.get("scope")) or None
        include_text_scan = _bool_arg(args, "include_text_scan", True)
        max_text_files = _int_arg(args, "max_text_files", 120)
        repos = self.pipeline.dev_repos.list(scope=scope)
        results = []
        for repo in repos:
            entry: dict[str, Any] = {"project": repo.project, "repo_path": repo.repo_path}
            try:
                audit = audit_repo_hygiene(
                    repo.repo_path,
                    include_text_scan=include_text_scan,
                    max_text_files=max_text_files,
                )
            except Exception as e:
                await self._safe_report_gap("audit_repo_hygiene_all", f"{repo.project}: {e}")
                entry["error"] = str(e)
                results.append(entry)
                continue
            audit_dict = audit.to_dict()
            disposition = str(audit_dict.get("summary") or "")
            try:
                self.pipeline.dev_repos.record_hygiene_audit(
                    repo.project, disposition=disposition,
                )
            except DevRepoError as e:
                entry["error"] = f"audit succeeded but registry stamp failed: {e}"
            entry["audit"] = audit_dict
            results.append(entry)
        return {"count": len(results), "audits": results}

    # -- developer-owned FR lifecycle --

    @handler("draft_fr_from_request")
    async def handle_draft_fr_from_request(self, args):
        """Wire researcher.brief_on + local code scan into fr_drafting.compose_draft.

        Both I/O legs are best-effort: their failures are recorded as
        diagnostics on the returned draft, not raised, so the caller
        always gets a usable scaffold even when the bus or filesystem
        is uncooperative. Implements ``fr_developer_232574cd``.
        """
        request = str(args.get("request") or "").strip()
        if not request:
            return {"error": "request is required"}
        target = str(args.get("target") or "").strip()
        # repo_hints accepts list-of-strings (preferred) or
        # comma-separated string (back-compat with the skill schema).
        # Stringifying a list produces "['a','b']" which is wrong;
        # _parse_paths normalizes both shapes.
        repo_hints = _parse_paths(args.get("repo_hints"))
        priority = str(args.get("priority") or "").strip()
        classification = str(args.get("classification") or "").strip()

        # Timeout: parse only when supplied, then require a positive
        # finite number. Mirrors the validation pattern other handlers
        # in this module use (e.g. fr_candidates_from_concepts).
        import math
        raw_timeout = args.get("brief_timeout_s")
        if raw_timeout in (None, ""):
            brief_timeout_s = 60.0
        else:
            try:
                brief_timeout_s = float(raw_timeout)
            except (TypeError, ValueError):
                return {
                    "error": f"brief_timeout_s must be a number, got {raw_timeout!r}"
                }
            if not math.isfinite(brief_timeout_s) or brief_timeout_s <= 0:
                return {
                    "error": (
                        "brief_timeout_s must be a positive finite number, "
                        f"got {raw_timeout!r}"
                    )
                }

        async def _brief_fn(req: str, tgt: str) -> tuple[str, list[str]]:
            response = await self.request(
                agent_type="researcher",
                operation="brief_on",
                args={
                    "topic": req,
                    "in_context_of": tgt,
                    "detail": "brief",
                },
                timeout=brief_timeout_s,
            )
            payload = (response and response.get("result")) or {}
            if isinstance(payload, dict):
                brief = str(payload.get("brief") or "").strip()
                sources_raw = payload.get("sources") or []
                if isinstance(sources_raw, list):
                    sources = [str(s) for s in sources_raw if s]
                else:
                    sources = []
                return brief, sources
            return str(payload), []

        scan_root = self._draft_fr_scan_root(target)

        if scan_root is None:
            scan_fn: "fr_drafting.ScanFn | None" = None
        else:
            def scan_fn(req: str, _tgt: str, hints: list[str]) -> list[fr_drafting.CodeEvidence]:
                tokens = fr_drafting._tokenize_request(req)
                return fr_drafting.scan_for_evidence(
                    scan_root,
                    tokens,
                    repo_hints=hints,
                )

        try:
            draft = await fr_drafting.compose_draft(
                request=request,
                target=target,
                repo_hints=repo_hints,
                priority=priority,
                classification=classification,
                brief_fn=_brief_fn,
                scan_fn=scan_fn,
            )
        except Exception as e:  # noqa: BLE001 — composer has its own degrade paths
            await self._safe_report_gap("draft_fr_from_request", f"compose_draft raised: {e}")
            return {"error": f"draft composition failed: {e}"}

        if scan_root is None:
            # Name the reason next to the composer's generic
            # "no scan_fn supplied" diagnostic.
            draft.diagnostics.append(
                f"target repo not resolvable for {target!r}; code scan skipped"
            )
        return draft.to_public_dict()

    def _draft_fr_scan_root(self, target: str) -> "Path | None":
        """Best-effort: turn an agent slug into a repo root for the scan.

        Empty target means "draft against this repo" — the supported
        self-referential workflow — and scans the developer's own root
        (safe now that scan_for_evidence excludes venv/vendored dirs,
        which was the actual false-evidence vector).
        Non-empty targets look up: the project-store record for the
        slug, then the config.yaml ``projects`` mapping (same source
        run_tests uses). Returns None when the target matches neither —
        composer will record a diagnostic and the draft ships with
        empty code_evidence. Deliberately no fallback to this
        developer's own repo for arbitrary *unknown* targets: scanning
        ourselves on behalf of an unrelated target fabricates evidence
        (bug_khonliang-developer_3cd31ca5).
        """
        from pathlib import Path
        target = (target or "").strip()
        if not target:
            return Path(__file__).resolve().parent.parent
        candidates: list[Path] = []
        try:
            project = self.pipeline.projects.get(target)
        except Exception:  # noqa: BLE001
            project = None
        if project is not None:
            for repo in getattr(project, "repos", []) or []:
                path = getattr(repo, "path", "") or ""
                if path:
                    candidates.append(Path(path))
        configured = self.pipeline.config.projects.get(target)
        if configured is not None:
            candidates.append(configured.repo)
        for cand in candidates:
            if cand.exists() and cand.is_dir():
                return cand
        return None

    @handler("promote_fr")
    async def handle_promote_fr(self, args):
        from developer.fr_store import FRError

        # ``detail`` controls return verbosity. Default ``brief`` keeps
        # the legacy minimal shape (id + lifecycle fields) so existing
        # callers see no change. Opt-in ``full`` returns the public FR
        # dict so a caller can verify the description / backing_papers
        # landed correctly without a follow-up get_fr_local round-trip
        # (fr_developer_9d6abe20).
        detail = str(args.get("detail") or "brief").strip().lower()
        if detail not in {"brief", "full"}:
            return {
                "error": (
                    f"detail must be 'brief' or 'full', got {detail!r}"
                )
            }
        try:
            backing = [p.strip() for p in (args.get("backing_papers") or "").split(",") if p.strip()]
            # Phase 3 pass-through: an empty/whitespace `project` at
            # the skill boundary means "use the store default"; the
            # store's normalize_project maps it to DEFAULT_PROJECT.
            # An explicit slug partitions the record into that project.
            project = str(args.get("project") or "").strip() or DEFAULT_PROJECT
            origin_project = str(args.get("origin_project") or "").strip() or None
            fr = self.pipeline.frs.promote(
                target=args.get("target", ""),
                title=args.get("title", ""),
                description=args.get("description", ""),
                priority=args.get("priority", "medium"),
                concept=args.get("concept", ""),
                classification=args.get("classification", "app"),
                backing_papers=backing,
                project=project,
                origin_project=origin_project,
                # Registry validation only for genuine cross-project
                # filing (fr_developer_b053cf8b) — same-project
                # promote_fr (the vast majority of calls, including
                # ad-hoc project slugs that predate project_init
                # adoption) must keep working exactly as before. Only
                # "delve" is registered in production today; requiring
                # every promote_fr caller's project slug to already be
                # registered would break the common path.
                project_store=self.pipeline.projects if origin_project else None,
            )
        except FRError as e:
            await self.report_gap("promote_fr", str(e))
            return {"error": str(e)}
        except Exception as e:
            await self.report_gap("promote_fr", f"unexpected failure: {e}")
            raise
        if detail == "full":
            payload = fr.to_public_dict()
            # Mirror the legacy ``fr_id`` alias so callers that read it
            # by key keep working when they bump to detail='full'.
            payload["fr_id"] = fr.id
            return payload
        return {
            "fr_id": fr.id,
            "target": fr.target,
            "priority": fr.priority,
            "status": fr.status,
            "project": fr.project,
        }

    @handler("update_fr_status")
    async def handle_update_fr_status(self, args):
        from developer.fr_store import FRError

        try:
            fr = self.pipeline.frs.update_status(
                fr_id=args.get("fr_id", ""),
                status=args.get("status", ""),
                branch=args.get("branch", ""),
                notes=args.get("notes", ""),
            )
        except FRError as e:
            await self.report_gap("update_fr_status", str(e))
            return {"error": str(e)}
        except Exception as e:
            await self.report_gap("update_fr_status", f"unexpected failure: {e}")
            raise
        return {
            "fr_id": fr.id,
            "status": fr.status,
            "branch": fr.branch,
            "updated_at": fr.updated_at,
        }

    @handler("set_fr_dependency")
    async def handle_set_fr_dependency(self, args):
        from developer.fr_store import FRError

        deps_raw = args.get("depends_on", "")
        if isinstance(deps_raw, list):
            deps = [str(d).strip() for d in deps_raw if str(d).strip()]
        else:
            deps = [d.strip() for d in str(deps_raw).split(",") if d.strip()]
        try:
            fr = self.pipeline.frs.set_dependency(
                fr_id=args.get("fr_id", ""),
                depends_on=deps,
            )
        except FRError as e:
            await self.report_gap("set_fr_dependency", str(e))
            return {"error": str(e)}
        except Exception as e:
            await self.report_gap("set_fr_dependency", f"unexpected failure: {e}")
            raise
        return {"fr_id": fr.id, "depends_on": fr.depends_on}

    @handler("merge_frs")
    async def handle_merge_frs(self, args):
        """Merge multiple FRs into a new consolidated FR.

        ``source_ids`` is a comma-separated id list. ``merge_roles`` is an
        optional ``id1=role description 1, id2=role description 2`` map.
        Priority empty → inherit max priority across sources.
        """
        from developer.fr_store import FRError

        raw_ids = args.get("source_ids", "")
        if isinstance(raw_ids, list):
            source_ids = [str(i).strip() for i in raw_ids if str(i).strip()]
        else:
            source_ids = [i.strip() for i in str(raw_ids).split(",") if i.strip()]

        # Parse merge_roles from "id1=role1, id2=role2" format.
        merge_roles: dict[str, str] = {}
        raw_roles = args.get("merge_roles", "")
        if raw_roles:
            for part in str(raw_roles).split(","):
                part = part.strip()
                if "=" not in part:
                    continue
                key, _, value = part.partition("=")
                merge_roles[key.strip()] = value.strip()

        priority = args.get("priority") or None

        try:
            fr = self.pipeline.frs.merge(
                source_ids=source_ids,
                title=args.get("title", ""),
                description=args.get("description", ""),
                priority=priority,
                concept=args.get("concept", ""),
                classification=args.get("classification", "app"),
                merge_note=args.get("merge_note", ""),
                merge_roles=merge_roles or None,
            )
        except FRError as e:
            await self.report_gap("merge_frs", str(e))
            return {"error": str(e)}
        except Exception as e:
            await self.report_gap("merge_frs", f"unexpected failure: {e}")
            raise
        return {
            "fr_id": fr.id,
            "merged_from": list(fr.merged_from),
            "priority": fr.priority,
            "status": fr.status,
        }

    # Anything outside this set is rejected loudly. A caller passing
    # `id=` instead of `fr_id=` used to get a silent `{fr_id: ''}` echo
    # that looked like a legitimate not-found response for an FR that
    # demonstrably existed (fr_developer_b297ef26).
    _GET_FR_LOCAL_ARGS = frozenset({"fr_id", "follow_redirect"})

    @handler("get_fr_local")
    async def handle_get_fr_local(self, args):
        from developer.fr_store import FRError

        unknown = set(args) - self._GET_FR_LOCAL_ARGS
        if unknown:
            msg = (
                f"unsupported args for get_fr_local: {', '.join(sorted(unknown))}. "
                f"accepted: {', '.join(sorted(self._GET_FR_LOCAL_ARGS))}."
            )
            if "id" in unknown:
                msg += " did you mean fr_id?"
            return {"error": msg}

        follow_redirect = _bool_arg(args, "follow_redirect", default=True)
        try:
            fr = self.pipeline.frs.get(
                fr_id=args.get("fr_id", ""),
                follow_redirect=follow_redirect,
            )
        except FRError as e:
            # FRStore.get raises on redirect cycle / exceeded depth. Surface
            # as a structured error rather than crashing the skill.
            await self.report_gap("get_fr_local", str(e))
            return {"error": str(e), "fr_id": args.get("fr_id", "")}
        except Exception as e:
            await self.report_gap("get_fr_local", f"unexpected failure: {e}")
            raise
        if fr is None:
            return {"error": "not found", "fr_id": args.get("fr_id", "")}
        return fr.to_public_dict()

    @handler("list_frs_local")
    async def handle_list_frs_local(self, args):
        status = args.get("status") or None
        target = args.get("target") or None
        # `_bool_arg` instead of `bool(...)` — naive bool() treats
        # "false" / "0" / "no" as True on the bus/CLI string boundary.
        include_all = _bool_arg(args, "include_all", default=False)
        # Phase 3 pass-through: empty `project` (default bus value) maps
        # to None = "all projects" cross-project view; an explicit slug
        # partitions the query. The store normalizes value shape.
        project_raw = str(args.get("project") or "").strip()
        project = project_raw or None
        frs = self.pipeline.frs.list(
            target=target, status=status, include_all=include_all, project=project,
        )
        return {
            "count": len(frs),
            "frs": [f.to_public_dict() for f in frs],
        }

    @handler("list_frs_by_origin")
    async def handle_list_frs_by_origin(self, args):
        origin_project = str(args.get("origin_project") or "").strip()
        if not origin_project:
            return {"error": "origin_project is required"}
        status = args.get("status") or None
        include_all = _bool_arg(args, "include_all", default=False)
        frs = self.pipeline.frs.list(
            origin_project=origin_project, status=status, include_all=include_all,
        )
        return {
            "count": len(frs),
            "frs": [f.to_public_dict() for f in frs],
        }

    # The full set of args handle_update_fr reads. Anything outside this
    # set is rejected loudly — historically `status` / `branch` were
    # silently dropped while the call returned the FR as if the edit
    # landed, so a caller trusting the response believed an FR was
    # in_progress when it was still open (bug_developer_51fb98c9).
    _UPDATE_FR_ARGS = frozenset({
        "fr_id", "title", "description", "priority", "concept",
        "classification", "backing_papers", "notes",
    })

    @handler("update_fr")
    async def handle_update_fr(self, args):
        """Edit an FR's content fields in place.

        Mutates only: title, description, priority, concept,
        classification, backing_papers, notes. Any other arg —
        including ``status`` and ``branch`` — is rejected with a
        structured error rather than silently ignored
        (bug_developer_51fb98c9). Lifecycle transitions (``status``)
        and branch assignment (``branch``) both belong to the
        ``update_fr_status`` skill; ``branch`` is deliberately NOT
        wired through here because ``FRStore.update`` doesn't carry
        it and branch changes should travel with a status transition
        for the audit trail.

        Empty-string values for title/description/priority/concept/
        classification are treated as "no change" (so callers can omit
        fields). backing_papers uses the sentinel '__NOCHANGE__' to mean
        "don't touch," since an empty string legitimately means "clear."
        """
        from developer.fr_store import FRError

        unknown = set(args) - self._UPDATE_FR_ARGS
        if unknown:
            editable = sorted(self._UPDATE_FR_ARGS - {"fr_id"})
            msg = (
                f"unsupported args for update_fr: {', '.join(sorted(unknown))}. "
                f"update_fr edits only: {', '.join(editable)}."
            )
            if unknown & {"status", "branch"}:
                msg += (
                    " Status transitions and branch assignment go through "
                    "update_fr_status."
                )
            return {"error": msg}

        fr_id = args.get("fr_id", "")
        if not fr_id:
            return {"error": "fr_id is required"}

        # Translate empty-string "no change" inputs to Python None.
        def _opt(key: str) -> str | None:
            v = args.get(key, "")
            return v if v else None

        backing_raw = args.get("backing_papers", "__NOCHANGE__")
        if backing_raw == "__NOCHANGE__":
            backing = None
        elif isinstance(backing_raw, list):
            backing = [str(b).strip() for b in backing_raw if str(b).strip()]
        else:
            backing = [b.strip() for b in str(backing_raw).split(",") if b.strip()]

        try:
            fr = self.pipeline.frs.update(
                fr_id=fr_id,
                title=_opt("title"),
                description=_opt("description"),
                priority=_opt("priority"),
                concept=_opt("concept"),
                classification=_opt("classification"),
                backing_papers=backing,
                notes=args.get("notes", ""),
            )
        except FRError as e:
            await self.report_gap("update_fr", str(e))
            return {"error": str(e)}
        except Exception as e:
            await self.report_gap("update_fr", f"unexpected failure: {e}")
            raise
        return fr.to_public_dict()

    @handler("next_fr_local")
    async def handle_next_fr_local(self, args):
        # Normalize each scope arg with an ``is None``-guarded
        # str-coerce + strip. The ``or ""`` form would collapse
        # falsy-but-meaningful values (``0``, ``False``) into
        # ``""`` and silently drop the filter — bug seam Copilot
        # called out on pass-9. ``None``-only-→-empty preserves the
        # caller's intent for any other Python value, with
        # ``str(...)`` matching the store-tier coercion contract.
        # PR #66 review pass-3 + pass-9.
        def _arg(name):
            value = args.get(name)
            if value is None:
                return None
            stripped = str(value).strip()
            return stripped or None

        target = _arg("target")
        # Phase 3 pass-through: empty project → None = all projects;
        # an explicit slug partitions the search.
        project = _arg("project")
        # fr_developer_39a58719 dogfood: concept + milestone_id scope
        # filters so callers actively building one cluster don't get
        # unrelated cross-project FRs surfaced.
        concept = _arg("concept")
        milestone_id = _arg("milestone_id") or ""
        fr_id_set: Optional[set[str]] = None
        if milestone_id:
            milestone = self.pipeline.milestones.get(milestone_id)
            if milestone is None:
                # Plain id (no ``!r``) so the wire format matches
                # ``handle_get_milestone`` and the rest of the
                # milestone-handler family. PR #66 review pass-2.
                return {
                    "fr": None,
                    "reason": f"unknown milestone id: {milestone_id}",
                }
            # Resolve each bundled id through the merge graph and
            # carry BOTH the original and the resolved id in the set.
            # Milestones store FR ids by their pre-merge form (so
            # historical bundles stay stable even after FRs get
            # merged); ``next_fr`` matches against ``fr.id``, which is
            # always the post-merge / current id. Without resolution,
            # a milestone whose source-FRs were merged into a new
            # replacement would silently report "none ready" even when
            # the open replacement is the obvious next step. PR #66
            # review pass-5.
            fr_id_set = set()
            for stored_id in milestone.fr_ids:
                fr_id_set.add(stored_id)
                resolved_id = self.pipeline.frs.resolve_id(stored_id)
                if resolved_id != stored_id:
                    fr_id_set.add(resolved_id)
            if not fr_id_set:
                return {
                    "fr": None,
                    "reason": f"milestone {milestone_id} has no FRs in its bundle",
                }
        fr = self.pipeline.frs.next_fr(
            target=target,
            project=project,
            concept=concept,
            fr_id_set=fr_id_set,
        )
        if fr is None:
            scope = []
            if target:
                scope.append(f"target={target!r}")
            if project:
                scope.append(f"project={project!r}")
            if concept:
                scope.append(f"concept={concept!r}")
            if milestone_id:
                scope.append(f"milestone_id={milestone_id!r}")
            scope_text = f" within {', '.join(scope)}" if scope else ""
            # Distinguish "no FRs match the scope at all" from "scope
            # has FRs but none are ready (in-progress, blocked, or
            # terminal)". A scope-fragment-only filter (e.g.
            # ``concept='no-such-concept'``) would otherwise inherit
            # the "all blocked/terminal" tail and mislead the caller
            # into thinking deps were the gate. Run a second-pass
            # scope-only count on the empty-result path; the cost is
            # bounded since this path is already the failure case.
            # PR #66 review pass-4.
            in_scope_count = self.pipeline.frs.count_in_scope(
                target=target,
                project=project,
                concept=concept,
                fr_id_set=fr_id_set,
            )
            if in_scope_count == 0:
                tail = "(no FRs match this scope)"
            else:
                tail = (
                    f"({in_scope_count} FR(s) match scope but none are ready — "
                    f"all in-progress, blocked, or terminal)"
                )
            return {
                "fr": None,
                "reason": f"no ready FRs{scope_text} {tail}",
            }
        return {"fr": fr.to_public_dict()}

    # -- native git operations (fr_developer_e778b9bf) --
    #
    # Each handler takes an explicit `cwd` since developer can operate
    # on multiple project workspaces. Destructive flags default to safe
    # values and must be explicitly opted into by callers.

    async def _safe_report_gap(self, operation: str, reason: str) -> None:
        """Report a gap, swallowing 'not connected' errors.

        Git handlers return {'error': ...} on every GitClientError path, so
        callers always see the failure. The report_gap is audit signal on
        top of that — if the bus isn't connected (tests, standalone runs)
        we still want the handler to return its error dict cleanly.
        """
        try:
            await self.report_gap(operation, reason)
        except RuntimeError:
            # Not connected to bus — handler still returns the error dict
            pass

    async def _workspace(self, action: str, args: dict) -> dict:
        _, params = _WORKSPACE_SKILLS[action]
        if unknown := args.keys() - params.keys():
            return {"error": f"unexpected argument: {sorted(unknown)[0]}"}
        for key, spec in params.items():
            if key not in args:
                if spec.get("required"):
                    return {"error": f"{key} is required"}
                continue
            value = args[key]
            if type(value) is not _WORKSPACE_ARG_TYPES[spec["type"]]:
                return {"error": f"{key} must be of type {spec['type']}"}
            if spec["type"] == "array" and any(type(item) is not str for item in value):
                return {"error": f"{key} must contain only strings"}
        pipeline = self.pipeline
        workspaces = Workspaces(pipeline.config, pipeline.dev_repos.list())
        try:
            if action in ("run", "command"):
                return await getattr(workspaces, action)(**args)
            return await asyncio.to_thread(getattr(workspaces, action), **args)
        except (OSError, WorkspaceError, GitClientError) as exc:
            return {"error": str(exc)}

    @handler("workspace_create")
    async def handle_workspace_create(self, args):
        return await self._workspace("create", args)

    @handler("workspace_list")
    async def handle_workspace_list(self, args):
        return await self._workspace("list", args)

    @handler("workspace_remove")
    async def handle_workspace_remove(self, args):
        return await self._workspace("remove", args)

    @handler("workspace_read")
    async def handle_workspace_read(self, args):
        return await self._workspace("read", args)

    @handler("workspace_write")
    async def handle_workspace_write(self, args):
        return await self._workspace("write", args)

    @handler("workspace_patch")
    async def handle_workspace_patch(self, args):
        return await self._workspace("patch", args)

    @handler("workspace_list_files")
    async def handle_workspace_list_files(self, args):
        return await self._workspace("list_files", args)

    @handler("workspace_command_list")
    async def handle_workspace_command_list(self, args):
        return await self._workspace("command_list", args)

    @handler("workspace_command")
    async def handle_workspace_command(self, args):
        return await self._workspace("command", args)

    @handler("workspace_run")
    async def handle_workspace_run(self, args):
        return await self._workspace("run", args)

    @handler("workspace_status")
    async def handle_workspace_status(self, args):
        return await self._workspace("status", args)

    def _git_client(self, cwd: str) -> GitClient:
        pipeline = self.pipeline
        return Workspaces(pipeline.config, pipeline.dev_repos.list()).git_client(cwd)

    @handler("git_status")
    async def handle_git_status(self, args):
        cwd = args.get("cwd", "")
        if not cwd:
            return {"error": "cwd is required"}
        try:
            s = self._git_client(cwd).status()
        except GitClientError as e:
            await self._safe_report_gap("git_status", str(e))
            return {"error": str(e)}
        return {
            "branch": s.branch,
            "is_dirty": s.is_dirty,
            "untracked": s.untracked,
            "modified": s.modified,
            "staged": s.staged,
            "deleted": s.deleted,
            "ahead": s.ahead,
            "behind": s.behind,
            "detached": s.detached,
        }

    @handler("pr_ready")
    async def handle_pr_ready(self, args):
        from developer.github_client import GithubClient, GithubClientError

        repo = args.get("repo", "")
        try:
            pr_number = int(args.get("pr_number", 0))
        except (TypeError, ValueError):
            return {"error": "pr_number must be an integer"}
        if not repo or pr_number < 1:
            return {"error": "repo and pr_number are required"}

        try:
            readiness = await GithubClient().pr_readiness(repo, pr_number)
        except GithubClientError as e:
            await self._safe_report_gap("pr_ready", str(e))
            return {"error": str(e)}

        return {
            "state": readiness.state,
            "recommended_action": readiness.recommended_action,
            "copilot_verdict": readiness.copilot_verdict,
            "latest_copilot_comment": readiness.latest_copilot_comment,
            "actionable_comments": readiness.actionable_comments,
            "review_decision": readiness.review_decision,
            "merge_state": readiness.merge_state,
            "head_ref": readiness.head_ref,
            "head_sha": readiness.head_sha,
            "url": readiness.url,
        }

    # -- long-running PR fleet watcher --

    @handler("watch_pr_fleet")
    async def handle_watch_pr_fleet(self, args):
        """Start a background PR watcher and return its id immediately.

        The watcher continues polling after this skill returns — subsequent
        ``list_pr_watchers`` / ``stop_pr_watcher`` / ``bus_wait_for_event``
        calls interact with the already-running loop.
        """
        from developer.pr_watcher import parse_pr_numbers_arg, parse_repos_arg

        repos = parse_repos_arg(args.get("repos"))
        if not repos:
            return {"error": "repos is required (comma-separated owner/name list)"}
        try:
            pr_numbers = parse_pr_numbers_arg(args.get("pr_numbers"))
        except ValueError as e:
            return {"error": str(e)}
        raw_interval = args.get("interval_s", 60)
        # Distinguish "caller omitted" from "caller passed 0/negative".
        # Empty-string and None default to 60; anything else must parse
        # cleanly and be strictly positive.
        if raw_interval in (None, ""):
            interval_s = 60
        else:
            try:
                interval_s = int(raw_interval)
            except (TypeError, ValueError):
                return {"error": "interval_s must be a positive integer"}
            if interval_s <= 0:
                return {"error": "interval_s must be a positive integer"}
        try:
            watcher_id = await self.pr_watcher_registry.start(
                repos=repos, pr_numbers=pr_numbers, interval_s=interval_s,
            )
        except ValueError as e:
            return {"error": str(e)}
        except Exception as e:
            # Registry construction itself can fail when the DB path is
            # unavailable (e.g. a broken config) — surface cleanly.
            await self._safe_report_gap("watch_pr_fleet", f"watcher start failed: {e}")
            return {"error": str(e)}
        return {
            "watcher_id": watcher_id,
            "repos": repos,
            "pr_numbers": pr_numbers,
            "interval_s": interval_s,
        }

    @handler("list_pr_watchers")
    async def handle_list_pr_watchers(self, args):
        try:
            watchers = self.pr_watcher_registry.list_watchers()
        except Exception as e:
            await self._safe_report_gap("list_pr_watchers", str(e))
            return {"error": str(e)}
        return {"count": len(watchers), "watchers": watchers}

    @handler("stop_pr_watcher")
    async def handle_stop_pr_watcher(self, args):
        watcher_id = args.get("watcher_id", "")
        if not watcher_id:
            return {"error": "watcher_id is required"}
        try:
            stopped = await self.pr_watcher_registry.stop(watcher_id)
        except Exception as e:
            await self._safe_report_gap("stop_pr_watcher", str(e))
            return {"error": str(e)}
        return {"watcher_id": watcher_id, "stopped": stopped}

    @handler("pr_fleet_status")
    async def handle_pr_fleet_status(self, args):
        """Return a one-shot fleet snapshot without polling GitHub.

        Delegates to :meth:`PRWatcherRegistry.fleet_snapshot`. An empty
        / omitted ``watcher_id`` means "every live watcher"; a concrete
        id scopes the response to that watcher. Unknown ids return an
        empty ``watchers`` + ``fleet`` rather than an error — the
        caller learns about the typo without our side having to model
        "missing watcher" as an error state.
        """
        raw_id = args.get("watcher_id", "")
        watcher_id: str | None
        if raw_id in (None, "", 0):
            watcher_id = None
        else:
            watcher_id = str(raw_id)
        try:
            return self.pr_watcher_registry.fleet_snapshot(watcher_id=watcher_id)
        except asyncio.CancelledError:
            # CancelledError subclasses Exception; don't let the
            # catch-Exception fallback below convert cooperative
            # cancellation into a returned error dict.
            raise
        except Exception as e:
            await self._safe_report_gap("pr_fleet_status", str(e))
            return {"error": str(e)}

    async def _optional_pr_ready(self, args):
        repo = args.get("repo", "")
        try:
            pr_number = int(args.get("pr_number", 0) or 0)
        except (TypeError, ValueError):
            return {"error": "pr_number must be an integer"}
        if not repo or pr_number < 1:
            return None
        return await self.handle_pr_ready({"repo": repo, "pr_number": pr_number})

    @handler("git_log")
    async def handle_git_log(self, args):
        cwd = args.get("cwd", "")
        if not cwd:
            return {"error": "cwd is required"}
        # Defensive int parse — callers that come in over the bus may
        # pass limit as a string; ``int(...)`` would ValueError and
        # escape our GitClientError catch.
        try:
            limit = int(args.get("limit", 20))
        except (TypeError, ValueError):
            limit = 20
        try:
            commits = self._git_client(cwd).log(
                ref=args.get("ref", "HEAD"),
                limit=limit,
            )
        except GitClientError as e:
            await self._safe_report_gap("git_log", str(e))
            return {"error": str(e)}
        return {
            "count": len(commits),
            "commits": [
                {
                    "sha": c.sha,
                    "short_sha": c.short_sha,
                    "author": c.author,
                    "committed_at": c.committed_at,
                    "message": c.message,
                }
                for c in commits
            ],
        }

    @handler("git_diff")
    async def handle_git_diff(self, args):
        cwd = args.get("cwd", "")
        if not cwd:
            return {"error": "cwd is required"}
        ref_b = args.get("ref_b") or None
        try:
            diff = self._git_client(cwd).diff(
                ref_a=args.get("ref_a", "HEAD"),
                ref_b=ref_b,
            )
        except GitClientError as e:
            await self._safe_report_gap("git_diff", str(e))
            return {"error": str(e)}
        return {"diff": diff}

    @handler("git_branches")
    async def handle_git_branches(self, args):
        cwd = args.get("cwd", "")
        if not cwd:
            return {"error": "cwd is required"}
        try:
            branches = self._git_client(cwd).list_branches(
                local=_bool_arg(args, "local", default=True),
                remote=_bool_arg(args, "remote", default=False),
            )
        except GitClientError as e:
            await self._safe_report_gap("git_branches", str(e))
            return {"error": str(e)}
        return {
            "count": len(branches),
            "branches": [
                {"name": b.name, "is_remote": b.is_remote, "head_sha": b.head_sha,
                 "is_current": b.is_current}
                for b in branches
            ],
        }

    @handler("git_commit")
    async def handle_git_commit(self, args):
        cwd = args.get("cwd", "")
        message = args.get("message", "")
        if not cwd or not message:
            return {"error": "cwd and message are required"}
        co_raw = args.get("co_authors", "")
        if isinstance(co_raw, list):
            co_authors = [str(c).strip() for c in co_raw if str(c).strip()]
        else:
            co_authors = [c.strip() for c in str(co_raw).split(",") if c.strip()]
        try:
            commit = self._git_client(cwd).commit(
                message=message,
                co_authors=co_authors or None,
                branch_hint=str(args.get("branch_hint", "") or ""),
                allow_main=_bool_arg(args, "allow_main", default=False),
            )
        except GitClientError as e:
            await self._safe_report_gap("git_commit", str(e))
            return {"error": str(e)}
        return {
            "sha": commit.sha,
            "short_sha": commit.short_sha,
            "message": commit.message,
        }

    @handler("git_stage")
    async def handle_git_stage(self, args):
        cwd = args.get("cwd", "")
        paths = _parse_paths(args.get("paths", []))
        if not cwd or not paths:
            return {"error": "cwd and paths are required"}
        try:
            staged = self._git_client(cwd).stage(
                paths,
                # ``_bool_arg`` is the safe parser at the bus boundary —
                # naive ``bool("false")`` is True, which would silently
                # disable the wildcard guard for string-boolean callers.
                allow_all=_bool_arg(args, "allow_all", default=False),
            )
        except GitClientError as e:
            await self._safe_report_gap("git_stage", str(e))
            return {"error": str(e)}
        return {"staged": staged}

    @handler("git_unstage")
    async def handle_git_unstage(self, args):
        cwd = args.get("cwd", "")
        paths = _parse_paths(args.get("paths", []))
        if not cwd or not paths:
            return {"error": "cwd and paths are required"}
        try:
            unstaged = self._git_client(cwd).unstage(paths)
        except GitClientError as e:
            await self._safe_report_gap("git_unstage", str(e))
            return {"error": str(e)}
        return {"unstaged": unstaged}

    @handler("git_checkout")
    async def handle_git_checkout(self, args):
        cwd = args.get("cwd", "")
        ref = args.get("ref", "")
        if not cwd or not ref:
            return {"error": "cwd and ref are required"}
        try:
            branch = self._git_client(cwd).checkout(
                ref,
                new_branch=_bool_arg(args, "new_branch", default=False),
            )
        except GitClientError as e:
            await self._safe_report_gap("git_checkout", str(e))
            return {"error": str(e)}
        return {"branch": branch}

    @handler("git_create_branch")
    async def handle_git_create_branch(self, args):
        cwd = args.get("cwd", "")
        name = args.get("name", "")
        if not cwd or not name:
            return {"error": "cwd and name are required"}
        try:
            branch = self._git_client(cwd).create_branch(
                name,
                base=args.get("base") or None,
            )
        except GitClientError as e:
            await self._safe_report_gap("git_create_branch", str(e))
            return {"error": str(e)}
        return {"branch": branch}

    @handler("git_delete_branch")
    async def handle_git_delete_branch(self, args):
        cwd = args.get("cwd", "")
        name = args.get("name", "")
        if not cwd or not name:
            return {"error": "cwd and name are required"}
        # ``force`` is destructive — naive ``bool("false")`` would
        # silently enable unmerged-branch deletion for string-boolean
        # callers. ``_bool_arg`` is the safe parser at the bus boundary.
        force = _bool_arg(args, "force", default=False)
        try:
            branch = self._git_client(cwd).delete_branch(name, force=force)
        except GitClientError as e:
            await self._safe_report_gap("git_delete_branch", str(e))
            return {"error": str(e)}
        return {"deleted": branch, "force": force}

    @handler("git_fetch")
    async def handle_git_fetch(self, args):
        cwd = args.get("cwd", "")
        if not cwd:
            return {"error": "cwd is required"}
        try:
            remote = self._git_client(cwd).fetch(remote=args.get("remote") or "origin")
        except GitClientError as e:
            await self._safe_report_gap("git_fetch", str(e))
            return {"error": str(e)}
        return {"remote": remote}

    @handler("git_pull")
    async def handle_git_pull(self, args):
        cwd = args.get("cwd", "")
        if not cwd:
            return {"error": "cwd is required"}
        try:
            branch = self._git_client(cwd).pull(
                remote=args.get("remote") or None,
                branch=args.get("branch") or None,
                ff_only=_bool_arg(args, "ff_only", default=True),
            )
        except GitClientError as e:
            await self._safe_report_gap("git_pull", str(e))
            return {"error": str(e)}
        return {"branch": branch}

    @handler("git_push")
    async def handle_git_push(self, args):
        cwd = args.get("cwd", "")
        if not cwd:
            return {"error": "cwd is required"}
        try:
            client = self._git_client(cwd)
            branch = args.get("branch") or None
            if branch is None and client.current_branch() == "HEAD":
                return {"error": "cannot push detached HEAD without an explicit branch"}
            result = client.push(
                remote=args.get("remote") or "origin",
                branch=branch,
                # ``_bool_arg`` over naive ``bool()`` so a stringified
                # "false" / "0" from the bus boundary doesn't silently
                # flip the guard — protected-branch refusal would be
                # bypassed, force-push would happen unintentionally.
                force=_bool_arg(args, "force", default=False),
                set_upstream=_bool_arg(args, "set_upstream", default=False),
                allow_main=_bool_arg(args, "allow_main", default=False),
            )
        except GitClientError as e:
            await self._safe_report_gap("git_push", str(e))
            return {"error": str(e)}
        return result

    @handler("git_pr_commit_push")
    async def handle_git_pr_commit_push(self, args):
        cwd = args.get("cwd", "")
        branch = args.get("branch", "")
        message = args.get("message", "")
        paths = _parse_paths(args.get("paths", []))
        if not cwd or not branch or not message or not paths:
            return {"error": "cwd, branch, message, and paths are required"}
        co_raw = args.get("co_authors", "")
        if isinstance(co_raw, list):
            co_authors = [str(c).strip() for c in co_raw if str(c).strip()]
        else:
            co_authors = [c.strip() for c in str(co_raw).split(",") if c.strip()]
        try:
            result = self._git_client(cwd).pr_commit_push(
                branch=branch,
                message=message,
                paths=paths,
                remote=args.get("remote") or "origin",
                co_authors=co_authors or None,
                set_upstream=_bool_arg(args, "set_upstream", default=False),
            )
        except GitClientError as e:
            await self._safe_report_gap("git_pr_commit_push", str(e))
            return {"error": str(e)}
        return result

    @handler("request_copilot_review")
    async def handle_request_copilot_review(self, args):
        from developer.github_client import GithubClient, GithubClientError

        repo = args.get("repo", "")
        try:
            pr_number = int(args.get("pr_number", 0))
        except (TypeError, ValueError):
            return {"error": "pr_number must be an integer"}
        if not repo or pr_number < 1:
            return {"error": "repo and pr_number are required"}
        try:
            result = await GithubClient().request_copilot_review(repo, pr_number)
        except GithubClientError as e:
            await self._safe_report_gap("request_copilot_review", str(e))
            return {"error": str(e)}
        return result

    @handler("maybe_update_pr")
    async def handle_maybe_update_pr(self, args):
        from developer.github_client import GithubClientError
        from developer.pr_review_loop import PrReviewLoopError, maybe_update_pr

        cwd = args.get("cwd", "")
        branch = args.get("branch", "")
        if not cwd or not branch:
            return {"error": "cwd and branch are required"}
        try:
            git = self._git_client(cwd)
            result = await maybe_update_pr(
                str(git.cwd),
                branch,
                commit_message=str(args.get("commit_message", "") or ""),
                auto_request_review=_bool_arg(args, "auto_request_review", default=True),
                remote=args.get("remote") or "origin",
                base=args.get("base") or "main",
                pr_body=str(args.get("pr_body", "") or ""),
                git_client=git,
            )
        except (GitClientError, GithubClientError, PrReviewLoopError) as e:
            await self._safe_report_gap("maybe_update_pr", str(e))
            return {"error": str(e)}
        return result

    @handler("merge_pr")
    async def handle_merge_pr(self, args):
        from developer.github_client import GithubClientError
        from developer.pr_review_loop import PrReviewLoopError, merge_pr_and_sync

        pr_url = args.get("pr_url", "")
        if not pr_url:
            return {"error": "pr_url is required"}
        try:
            result = await merge_pr_and_sync(
                pr_url,
                delete_branch=_bool_arg(args, "delete_branch", default=True),
                merge_method=args.get("merge_method") or "squash",
                on_merged=self._sync_fr_status_on_merge,
            )
        except (GithubClientError, PrReviewLoopError) as e:
            await self._safe_report_gap("merge_pr", str(e))
            return {"error": str(e)}
        return result

    @handler("git_show")
    async def handle_git_show(self, args):
        cwd = args.get("cwd", "")
        ref = args.get("ref", "")
        if not cwd or not ref:
            return {"error": "cwd and ref are required"}
        try:
            commit = self._git_client(cwd).show(ref)
        except GitClientError as e:
            await self._safe_report_gap("git_show", str(e))
            return {"error": str(e)}
        return {
            "sha": commit.sha,
            "short_sha": commit.short_sha,
            "author": commit.author,
            "committed_at": commit.committed_at,
            "message": commit.message,
            "full_message": commit.full_message,
        }

    @handler("git_rev_parse")
    async def handle_git_rev_parse(self, args):
        cwd = args.get("cwd", "")
        ref = args.get("ref", "")
        if not cwd or not ref:
            return {"error": "cwd and ref are required"}
        try:
            sha = self._git_client(cwd).rev_parse(ref)
        except GitClientError as e:
            await self._safe_report_gap("git_rev_parse", str(e))
            return {"error": str(e)}
        return {"ref": ref, "sha": sha}

    # -- test run + distill --

    @handler("run_tests")
    async def handle_run_tests(self, args):
        """Run pytest in a configured project and return a distilled digest.

        Use the configured backend and serve a compact digest to Claude.
        ``detail=full`` adds per-failure trace excerpts (5–10 lines each)
        on top of ``brief``; raw pytest output is only inlined as a fallback
        when parsing fails entirely.
        """
        from developer import tests_runner

        project = args.get("project", "")
        if not project:
            return {"error": "project is required (must be a configured project name)"}

        config = self.pipeline.config
        if not config.workspace_checks_enabled:
            return {"error": "tier 1 workspace checks are disabled"}
        if config.check_backend is None:
            return {"error": "set check_backend to systemd or none before running tier 1 checks"}
        if project not in config.projects:
            return {
                "error": f"unknown project {project!r}",
                "known_projects": sorted(config.projects.keys()),
            }

        target = args.get("target", "")
        detail = args.get("detail", "brief")
        try:
            timeout_s = float(args.get("timeout_s", tests_runner.DEFAULT_TIMEOUT_SECONDS))
        except (TypeError, ValueError):
            timeout_s = tests_runner.DEFAULT_TIMEOUT_SECONDS

        cwd = config.projects[project].repo.resolve()
        workspace = args.get("workspace")
        try:
            if workspace is not None:
                if not isinstance(workspace, str):
                    return {"error": "workspace must be a string"}
                workspaces = Workspaces(config, self.pipeline.dev_repos.list())
                cwd, _ = await asyncio.to_thread(workspaces.check_workspace, workspace, project_repo=cwd)
            elif config.sandbox_socket is not None:
                await asyncio.to_thread(require_sandbox_workspace, config.host_workspace_root, cwd)
            result = await tests_runner.run_pytest(
                cwd=cwd, target=target, timeout_s=timeout_s, extra_args=args.get("extra_args"),
                sandbox_socket=config.sandbox_socket, sandbox_timeout_s=config.workspace_check_timeout_s,
            )
        except (OSError, WorkspaceError) as e:
            return {"error": str(e)}
        except Exception as e:
            await self.report_gap("run_tests", f"pytest launch failed in {cwd}: {e}")
            raise

        artifact_id = await self._persist_run_tests_artifact(
            project=project, cwd=str(cwd), target=target, result=result,
            sandboxed=config.sandbox_socket is not None,
        )

        return {
            "project": project,
            "cwd": str(cwd),
            "returncode": result.returncode,
            "elapsed_s": round(result.elapsed_s, 3),
            "passed": result.passed,
            "failed": result.failed,
            "errors": result.errors,
            "skipped": result.skipped,
            "timed_out": result.timed_out,
            "parsed": result.parsed,
            "digest": tests_runner.format_response(result, detail=detail),
            "artifact_id": artifact_id,
        }

    async def _persist_run_tests_artifact(
        self, *, project: str, cwd: str, target: str, result, sandboxed: bool,
    ) -> str | None:
        """Best-effort: stage raw pytest output as a store artifact.

        Returns the new artifact id, or ``None`` when the store is
        unreachable / errors — persistence is secondary to the test run
        itself, so a store failure must never fail run_tests. Uses a
        short explicit timeout (not the bus client's 30s default) so a
        down/slow store degrades run_tests's return time by a few
        seconds, not tens of seconds. ``BaseAgent.request`` adds a fixed
        5s read slack on top of whatever ``timeout`` it's given (Codex
        round 2 on PR #92), so passing 2.0 here bounds the actual worst
        case at ~7s, not the naively-expected 5s.
        """

        title = project
        if not sandboxed:
            try:
                path = Path(cwd)
                git = (self._git_client(cwd) if path.is_relative_to(self.pipeline.config.host_workspace_root)
                       else GitClient(path, allowed_roots=(path,)))
                short_sha = git.rev_parse("HEAD")[:12]
            except GitClientError:
                short_sha = "unknown"
            title = f"{project} @ {short_sha}"

        raw = result.raw_output
        try:
            resp = await self.request(
                agent_type="store",
                operation="artifact_create",
                args={
                    "kind": "pytest_output",
                    "title": title[:200],
                    "content": raw,
                    "content_type": "text/plain",
                    "producer": getattr(self, "agent_id", "developer"),
                    "metadata": {
                        "project": project,
                        "target": target,
                        "passed": result.passed,
                        "failed": result.failed,
                        "errors": result.errors,
                        "timed_out": result.timed_out,
                        "raw_chars": len(raw),
                        "exceeds_read_cap": len(raw) > _STORE_READ_CAP_CHARS,
                    },
                },
                timeout=2.0,
            )
        except Exception as exc:  # bus unreachable / transport error
            logger.warning(
                "run_tests: pytest_output artifact persistence skipped "
                "(store unreachable): %s", exc,
            )
            return None
        payload = _unwrap(resp)
        if not isinstance(payload, dict) or "error" in payload:
            logger.warning(
                "run_tests: pytest_output artifact persistence failed: %s", payload,
            )
            return None
        return payload.get("id") or (payload.get("artifact") or {}).get("id")

    # -- tracking infrastructure (Phase 1: CRUD-only) --
    #
    # Phase 2 will add triage_bug / triage_dogfood / dogfood_triage_queue /
    # report_gap(bug=True) / GH-issue ingest. Those cross the bug<->fr and
    # dogfood<->bug<->fr boundaries; Phase 1 keeps each store independent.

    @handler("file_bug")
    async def handle_file_bug(self, args):
        from developer.bug_store import BugError

        try:
            project = str(args.get("project") or "").strip() or DEFAULT_PROJECT
            bug = self.pipeline.bugs.file_bug(
                target=args.get("target", ""),
                title=args.get("title", ""),
                description=args.get("description", ""),
                reproduction=args.get("reproduction", ""),
                observed_entity=args.get("observed_entity", ""),
                severity=args.get("severity", "medium"),
                reporter=args.get("reporter", ""),
                project=project,
            )
        except BugError as e:
            await self._safe_report_gap("file_bug", str(e))
            return {"error": str(e)}
        except Exception as e:
            await self._safe_report_gap("file_bug", f"unexpected failure: {e}")
            raise
        return {
            "bug_id": bug.id,
            "target": bug.target,
            "severity": bug.severity,
            "status": bug.status,
            "project": bug.project,
        }

    @handler("list_bugs")
    async def handle_list_bugs(self, args):
        from developer.bug_store import BugError

        target = args.get("target", "") or ""
        severity_min = args.get("severity_min", "") or ""
        status_arg = args.get("status", "")
        detail = args.get("detail", "brief")
        # Phase 3: empty project → None = all projects; slug partitions.
        project_raw = str(args.get("project") or "").strip()
        project = project_raw or None

        try:
            bugs = self.pipeline.bugs.list_bugs(
                target=target,
                severity_min=severity_min,
                status=status_arg or None,
                project=project,
            )
        except BugError as e:
            return {"error": str(e)}

        if detail == "full":
            serialized = [b.to_public_dict() for b in bugs]
        elif detail == "compact":
            serialized = [b.to_compact_dict() for b in bugs]
        else:
            serialized = [b.to_brief_dict() for b in bugs]
        return {"count": len(bugs), "bugs": serialized}

    @handler("get_bug")
    async def handle_get_bug(self, args):
        bug_id = args.get("bug_id", "")
        detail = args.get("detail", "brief")
        bug = self.pipeline.bugs.get_bug(bug_id)
        if bug is None:
            return {"error": "not found", "bug_id": bug_id}
        if detail == "full":
            return bug.to_public_dict()
        if detail == "compact":
            return bug.to_compact_dict()
        return bug.to_brief_dict()

    @handler("update_bug_status")
    async def handle_update_bug_status(self, args):
        from developer.bug_store import BugError

        try:
            bug = self.pipeline.bugs.update_bug_status(
                bug_id=args.get("bug_id", ""),
                status=args.get("status", ""),
                notes=args.get("notes", ""),
            )
        except BugError as e:
            await self._safe_report_gap("update_bug_status", str(e))
            return {"error": str(e)}
        return {
            "bug_id": bug.id,
            "status": bug.status,
            "updated_at": bug.updated_at,
        }

    @handler("link_bug_pr")
    async def handle_link_bug_pr(self, args):
        from developer.bug_store import BugError

        try:
            bug = self.pipeline.bugs.link_bug_pr(
                bug_id=args.get("bug_id", ""),
                pr_url=args.get("pr_url", ""),
            )
        except BugError as e:
            await self._safe_report_gap("link_bug_pr", str(e))
            return {"error": str(e)}
        return {
            "bug_id": bug.id,
            "linked_pr": bug.linked_pr,
            "status": bug.status,
        }

    @handler("close_bug")
    async def handle_close_bug(self, args):
        from developer.bug_store import BugError

        try:
            bug = self.pipeline.bugs.close_bug(
                bug_id=args.get("bug_id", ""),
                resolution=args.get("resolution", ""),
            )
        except BugError as e:
            await self._safe_report_gap("close_bug", str(e))
            return {"error": str(e)}
        return {
            "bug_id": bug.id,
            "status": bug.status,
            "updated_at": bug.updated_at,
        }

    @handler("log_dogfood")
    async def handle_log_dogfood(self, args):
        """Cheap local capture — keep this hot.

        Must not block on LLM, embedding, or network. Only ``DogfoodStore.
        log_dogfood`` (pure SQLite write) runs here. Errors surface as a
        structured ``error`` dict rather than exceptions so the friction
        of *capturing* friction stays near-zero.
        """
        from developer.dogfood_store import DogfoodError

        try:
            project = str(args.get("project") or "").strip() or DEFAULT_PROJECT
            dog = self.pipeline.dogfood.log_dogfood(
                args.get("observation", ""),
                kind=args.get("kind", "friction"),
                target=args.get("target", ""),
                context=args.get("context", ""),
                reporter=args.get("reporter", ""),
                project=project,
            )
        except DogfoodError as e:
            return {"error": str(e)}
        return {
            "dog_id": dog.id,
            "kind": dog.kind,
            "status": dog.status,
            "project": dog.project,
        }

    @handler("list_dogfood")
    async def handle_list_dogfood(self, args):
        from developer.dogfood_store import DogfoodError

        kind = args.get("kind", "") or ""
        target = args.get("target", "") or ""
        since_raw = args.get("since", "")
        detail = args.get("detail", "brief")
        # Phase 3: empty project → None = all projects; slug partitions.
        project_raw = str(args.get("project") or "").strip()
        project = project_raw or None
        # Preserve explicit None from the caller so the MCP surface can
        # express "no cap" — matches DogfoodStore.list_dogfood's API where
        # limit=None means unbounded. Omitted limit defaults to 20.
        _MISSING = object()
        raw_limit = args.get("limit", _MISSING)
        limit: int | None
        if raw_limit is _MISSING:
            limit = 20
        elif raw_limit is None:
            limit = None
        else:
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                limit = 20
        if limit is not None and limit < 0:
            limit = 0

        since: float | None
        if since_raw == "" or since_raw is None:
            since = None
        else:
            try:
                since = float(since_raw)
            except (TypeError, ValueError):
                return {"error": f"since must be a number (epoch seconds), got {since_raw!r}"}

        try:
            dogs = self.pipeline.dogfood.list_dogfood(
                kind=kind,
                target=target,
                since=since,
                status=args.get("status") or None,
                limit=limit,
                project=project,
            )
        except DogfoodError as e:
            return {"error": str(e)}

        if detail == "full":
            serialized = [d.to_public_dict() for d in dogs]
        elif detail == "compact":
            serialized = [d.to_compact_dict() for d in dogs]
        else:
            serialized = [d.to_brief_dict() for d in dogs]
        return {"count": len(dogs), "dogfood": serialized}

    @handler("get_dogfood")
    async def handle_get_dogfood(self, args):
        dog_id = args.get("dog_id", "")
        detail = args.get("detail", "brief")
        dog = self.pipeline.dogfood.get_dogfood(dog_id)
        if dog is None:
            return {"error": "not found", "dog_id": dog_id}
        if detail == "full":
            return dog.to_public_dict()
        if detail == "compact":
            return dog.to_compact_dict()
        return dog.to_brief_dict()

    # -- tracking infrastructure (Phase 2A: triage loop) --

    @handler("triage_bug")
    async def handle_triage_bug(self, args):
        """Triage a bug: optional severity/status update + optional FR escalation.

        Idempotent re-escalation: if the bug already has ``linked_frs``
        and ``escalate_to_fr`` is true, return the existing linkage
        rather than creating another FR.
        """
        from developer.bug_store import BugError, TERMINAL_STATUSES
        from developer.fr_store import FRError

        bug_id = args.get("bug_id", "")
        severity = args.get("severity", "") or ""
        status = args.get("status", "") or ""
        escalate = _bool_arg(args, "escalate_to_fr", False)
        notes = args.get("notes", "")

        bug = self.pipeline.bugs.get_bug(bug_id)
        if bug is None:
            return {"error": f"unknown bug id: {bug_id}", "bug_id": bug_id}

        # Reject terminal+escalate in the same call up-front: otherwise the
        # status transition would land first, then escalate_to_fr refuses the
        # now-terminal bug — but the FR was already created, leaving an
        # orphan FR and an inconsistent state. Callers that want both must
        # escalate first, then close separately.
        if escalate and status and status in TERMINAL_STATUSES:
            msg = (
                f"cannot escalate_to_fr with status={status!r} in the same call "
                "(terminal transition would strand the created FR); "
                "escalate first, then close separately"
            )
            await self._safe_report_gap("triage_bug", msg)
            return {"error": msg, "bug_id": bug_id}

        # Symmetric guard: bug is ALREADY terminal and caller wants to
        # escalate. Without this, promote() creates the FR and then
        # BugStore.escalate_to_fr() refuses the terminal bug — same
        # orphan-FR failure mode as the explicit-terminal-status case
        # above, just triggered by an empty status arg on an
        # already-closed bug. Only applies when no status change was
        # requested (with status set, re-opening into a non-terminal
        # state before escalating is a legitimate path we don't want
        # to block here; update_bug_status handles the transition
        # legality).
        if escalate and not status and not bug.linked_frs and bug.status in TERMINAL_STATUSES:
            msg = (
                f"cannot escalate_to_fr on bug in terminal status {bug.status!r} "
                "(would strand the created FR); re-open the bug first, or "
                "link an existing FR via link_bug_fr instead"
            )
            await self._safe_report_gap("triage_bug", msg)
            return {"error": msg, "bug_id": bug_id}

        try:
            if severity:
                bug = self.pipeline.bugs.update_severity(bug_id, severity, notes=notes)
            if status:
                bug = self.pipeline.bugs.update_bug_status(bug_id, status, notes=notes)
        except BugError as e:
            await self._safe_report_gap("triage_bug", str(e))
            return {"error": str(e), "bug_id": bug_id}

        created_fr_id = ""
        escalation_reused = False
        if escalate:
            if bug.linked_frs:
                # Idempotent: don't double-create. Return the first linked
                # FR as the "existing" escalation target.
                created_fr_id = bug.linked_frs[0]
                escalation_reused = True
            else:
                try:
                    fr = self.pipeline.frs.promote(
                        target=bug.target,
                        title=f"[bug] {bug.title}",
                        description=_compose_fr_description_from_bug(bug),
                        priority=_severity_to_priority(bug.severity),
                        concept="triage",
                        classification="app",
                        backing_papers=[bug.id],
                    )
                    created_fr_id = fr.id
                except FRError as e:
                    await self._safe_report_gap("triage_bug", str(e))
                    return {"error": str(e), "bug_id": bug_id}
                try:
                    bug = self.pipeline.bugs.escalate_to_fr(
                        bug_id, created_fr_id,
                        notes=notes or "triage_bug",
                    )
                except BugError as e:
                    await self._safe_report_gap("triage_bug", str(e))
                    return {"error": str(e), "bug_id": bug_id}

        response = {
            "bug_id": bug.id,
            "severity": bug.severity,
            "status": bug.status,
            "linked_frs": list(bug.linked_frs),
            "updated_at": bug.updated_at,
        }
        if escalate:
            response["escalated_fr_id"] = created_fr_id
            response["escalation_reused"] = escalation_reused
        return response

    @handler("link_bug_fr")
    async def handle_link_bug_fr(self, args):
        """Manually attach an FR to a bug's linked_frs (idempotent)."""
        from developer.bug_store import BugError
        from developer.fr_store import FRError

        bug_id = args.get("bug_id", "")
        fr_id = args.get("fr_id", "")

        # Validate the FR exists before recording the link — a dangling
        # linked_frs entry would mask typos/drift. Follow redirects so
        # linking a merged FR lands on the terminal id.
        try:
            fr = self.pipeline.frs.get(fr_id, follow_redirect=True)
        except FRError as e:
            await self._safe_report_gap("link_bug_fr", str(e))
            return {"error": str(e), "bug_id": bug_id, "fr_id": fr_id}
        if fr is None:
            return {"error": f"unknown fr id: {fr_id}", "bug_id": bug_id, "fr_id": fr_id}

        try:
            bug = self.pipeline.bugs.escalate_to_fr(
                bug_id, fr.id, notes="link_bug_fr",
            )
        except BugError as e:
            await self._safe_report_gap("link_bug_fr", str(e))
            return {"error": str(e), "bug_id": bug_id, "fr_id": fr_id}
        return {
            "bug_id": bug.id,
            "fr_id": fr.id,
            "linked_frs": list(bug.linked_frs),
        }

    # Anything outside this set is rejected loudly. `bug_id=`/`fr_id=`
    # (intended to link a promotion to an already-filed artifact) used
    # to be silently dropped, creating duplicate bug/FR records instead
    # of erroring (fr_developer_b297ef26). Linking to an existing
    # artifact isn't implemented yet — rejecting these names now (rather
    # than continuing to drop them) at least fails loud instead of
    # quietly duplicating.
    _TRIAGE_DOGFOOD_ARGS = frozenset({"dog_id", "action", "target_id", "notes"})

    @handler("triage_dogfood")
    async def handle_triage_dogfood(self, args):
        """Triage a dogfood observation.

        Promote paths preserve the observation row verbatim — only
        status and promoted_to change. Dismiss / mark_duplicate route
        straight through to the Phase-1 terminal methods.
        """
        from developer.bug_store import BugError
        from developer.dogfood_store import (
            DOGFOOD_STATUS_DISMISSED,
            DOGFOOD_STATUS_DUPLICATE,
            DOGFOOD_STATUS_PROMOTED,
            DogfoodError,
        )
        from developer.fr_store import FRError

        unknown = set(args) - self._TRIAGE_DOGFOOD_ARGS
        if unknown:
            msg = (
                f"unsupported args for triage_dogfood: {', '.join(sorted(unknown))}. "
                f"accepted: {', '.join(sorted(self._TRIAGE_DOGFOOD_ARGS))}."
            )
            if unknown & {"bug_id", "fr_id"}:
                msg += (
                    " linking a promotion to an already-filed bug/FR is not "
                    "supported yet — promote_to_bug/promote_to_fr always "
                    "create a fresh record."
                )
            return {"error": msg}

        dog_id = args.get("dog_id", "")
        action = args.get("action", "")
        target_id = args.get("target_id", "") or ""
        notes = args.get("notes", "")

        dog = self.pipeline.dogfood.get_dogfood(dog_id)
        if dog is None:
            return {"error": f"unknown dog id: {dog_id}", "dog_id": dog_id}

        # Up-front guard for promote_to_{bug,fr} on an already-terminal
        # dogfood. Without this, file_bug / promote runs first, then
        # record_promotion refuses the terminal status, leaving an
        # orphan bug / FR. The two terminal statuses that refuse
        # promotion outright are dismissed and duplicate; the
        # promoted status is handled separately by the idempotent
        # re-promotion path (see below) which reuses the existing
        # downstream id — point the caller at that flow explicitly so
        # they don't confuse a terminal refusal with a missing guard.
        if action in ("promote_to_bug", "promote_to_fr"):
            if dog.status in (DOGFOOD_STATUS_DISMISSED, DOGFOOD_STATUS_DUPLICATE):
                msg = (
                    f"cannot {action} on dogfood in terminal status "
                    f"{dog.status!r} (would strand the created downstream "
                    "record); re-open is not supported for dismissed/"
                    "duplicate observations"
                )
                await self._safe_report_gap("triage_dogfood", msg)
                return {"error": msg, "dog_id": dog_id}
            # status=promoted + empty promoted_to is a corrupted state
            # (status lies about reality), so refuse rather than create
            # an orphan. Cross-kind double-promotion is a legitimate
            # workflow: a dog already promoted to an FR may later be
            # promoted to a bug (and vice-versa), in which case
            # record_promotion appends the new id to promoted_to and
            # keeps status='promoted'. So the guard fires ONLY when
            # promoted_to is entirely empty. Same-kind re-promotion is
            # handled below by the idempotent-reuse paths which return
            # the existing id without re-creating the downstream record.
            if dog.status == DOGFOOD_STATUS_PROMOTED and not dog.promoted_to:
                msg = (
                    f"dogfood {dog_id} is in status promoted but "
                    f"promoted_to is empty — refusing {action} to avoid "
                    "orphan downstream record (corrupted state)"
                )
                await self._safe_report_gap("triage_dogfood", msg)
                return {"error": msg, "dog_id": dog_id}

        if action == "dismiss":
            try:
                dog = self.pipeline.dogfood.mark_dismissed(dog_id, notes=notes)
            except DogfoodError as e:
                await self._safe_report_gap("triage_dogfood", str(e))
                return {"error": str(e), "dog_id": dog_id}
            return {
                "dog_id": dog.id,
                "status": dog.status,
                "action": action,
            }

        if action == "mark_duplicate":
            if not target_id:
                return {"error": "mark_duplicate requires target_id", "dog_id": dog_id}
            try:
                dog = self.pipeline.dogfood.mark_duplicate(dog_id, target_id)
            except DogfoodError as e:
                await self._safe_report_gap("triage_dogfood", str(e))
                return {"error": str(e), "dog_id": dog_id}
            return {
                "dog_id": dog.id,
                "status": dog.status,
                "action": action,
                "duplicate_of": dog.duplicate_of,
            }

        if action == "promote_to_bug":
            # Idempotent re-promotion: if this dog has already been
            # promoted to a bug, return that existing bug_id instead of
            # calling file_bug again. The downstream id is deterministic
            # in (target, title, description, observed_entity), so a retry
            # of the full path would raise a collision on file_bug BEFORE
            # record_promotion could no-op — leaving the handler stuck.
            # Mirror triage_bug's escalation_reused flag so callers can
            # tell it was a replay.
            existing_bug_id = next(
                (tid for tid in dog.promoted_to if tid.startswith("bug_")),
                "",
            )
            if existing_bug_id:
                return {
                    "dog_id": dog.id,
                    "status": dog.status,
                    "action": action,
                    "promoted_to": list(dog.promoted_to),
                    "bug_id": existing_bug_id,
                    "promotion_reused": True,
                }
            try:
                bug = self.pipeline.bugs.file_bug(
                    target=dog.target or "developer",
                    title=_title_from_observation(dog.observation),
                    description=_compose_bug_description_from_dogfood(dog),
                    observed_entity=dog.context,
                    severity=_kind_to_severity(dog.kind),
                    reporter=dog.reporter,
                )
            except BugError as e:
                await self._safe_report_gap("triage_dogfood", str(e))
                return {"error": str(e), "dog_id": dog_id}
            try:
                dog = self.pipeline.dogfood.record_promotion(
                    dog_id, bug.id, "bug", notes=notes or "triage_dogfood",
                )
            except DogfoodError as e:
                await self._safe_report_gap("triage_dogfood", str(e))
                return {"error": str(e), "dog_id": dog_id}
            return {
                "dog_id": dog.id,
                "status": dog.status,
                "action": action,
                "promoted_to": list(dog.promoted_to),
                "bug_id": bug.id,
                "promotion_reused": False,
            }

        if action == "promote_to_fr":
            # See promote_to_bug above — mirrored idempotency guard.
            existing_fr_id = next(
                (tid for tid in dog.promoted_to if tid.startswith("fr_")),
                "",
            )
            if existing_fr_id:
                return {
                    "dog_id": dog.id,
                    "status": dog.status,
                    "action": action,
                    "promoted_to": list(dog.promoted_to),
                    "fr_id": existing_fr_id,
                    "promotion_reused": True,
                }
            try:
                fr = self.pipeline.frs.promote(
                    target=dog.target or "developer",
                    title=f"[dogfood] {_title_from_observation(dog.observation)}",
                    description=_compose_fr_description_from_dogfood(dog),
                    priority=_kind_to_priority(dog.kind),
                    concept="dogfood",
                    classification="app",
                    backing_papers=[dog.id],
                )
            except FRError as e:
                await self._safe_report_gap("triage_dogfood", str(e))
                return {"error": str(e), "dog_id": dog_id}
            try:
                dog = self.pipeline.dogfood.record_promotion(
                    dog_id, fr.id, "fr", notes=notes or "triage_dogfood",
                )
            except DogfoodError as e:
                await self._safe_report_gap("triage_dogfood", str(e))
                return {"error": str(e), "dog_id": dog_id}
            return {
                "dog_id": dog.id,
                "status": dog.status,
                "action": action,
                "promoted_to": list(dog.promoted_to),
                "fr_id": fr.id,
                "promotion_reused": False,
            }

        return {
            "error": f"unknown action: {action!r} "
                     "(expected promote_to_bug / promote_to_fr / dismiss / mark_duplicate)",
            "dog_id": dog_id,
        }

    @handler("dogfood_triage_queue")
    async def handle_dogfood_triage_queue(self, args):
        """Ranked queue of observed-status dogfood entries.

        Designed as input to a periodic triage session — oldest urgent
        items first. Rank is kind-priority × recency; see
        :meth:`DogfoodStore.triage_queue`.
        """
        from developer.dogfood_store import DogfoodError

        detail = args.get("detail", "compact")
        _MISSING = object()
        raw_limit = args.get("limit", _MISSING)
        if raw_limit is _MISSING:
            limit = 10
        elif raw_limit is None:
            limit = None
        else:
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                limit = 10
        if limit is not None and limit < 0:
            limit = 0

        try:
            dogs = self.pipeline.dogfood.triage_queue(limit=limit)
        except DogfoodError as e:
            return {"error": str(e)}

        if detail == "full":
            serialized = [d.to_public_dict() for d in dogs]
        elif detail == "brief":
            serialized = [d.to_brief_dict() for d in dogs]
        else:
            serialized = [d.to_compact_dict() for d in dogs]
        return {"count": len(dogs), "dogfood": serialized}

    @handler("report_gap")
    async def handle_report_gap(self, args):
        """Bus-exposed report_gap with optional bug filing.

        Thin wrapper around :meth:`report_gap`. Fires the normal
        telemetry event (so subscribers see the gap), and when
        ``bug=True`` also calls :meth:`BugStore.file_bug` so the gap
        lands in the tracker alongside the bus event. Returns the
        created bug_id when applicable.
        """
        operation = (args.get("operation", "") or "").strip()
        reason = (args.get("reason", "") or "").strip()
        if not operation or not reason:
            return {"error": "report_gap requires non-empty operation and reason"}
        file_bug = _bool_arg(args, "bug", False)
        severity = (args.get("severity", "medium") or "medium").strip() or "medium"
        target_override = (args.get("target", "") or "").strip()

        result = await self.report_gap(operation, reason, bug=file_bug,
                                       severity=severity, target=target_override)
        # Always return the telemetry acknowledgement shape so callers
        # can tell the event fired; ``result`` is a dict when the
        # developer-level wrapper handled it (both True and False
        # paths), and the shape matches ``{event, operation, reason,
        # bug_id?}``.
        return result

    # ------------------------------------------------------------------
    # report_gap override
    # ------------------------------------------------------------------

    async def report_gap(
        self,
        operation: str,
        reason: str,
        context: dict | None = None,
        *,
        bug: bool = False,
        severity: str = "medium",
        target: str = "",
    ) -> dict:
        """Developer-side override of :meth:`BaseAgent.report_gap`.

        Fires the normal bus telemetry event (preserving Phase 1
        behavior for every in-tree caller that uses the 3-arg form),
        then optionally also files a BugStore entry when ``bug=True``.

        Signature is backward-compatible: every existing caller
        (``self.report_gap(op, reason)`` / ``self.report_gap(op, reason,
        {context})``) keeps working because the new keyword arguments
        default to ``bug=False``.

        Returns a dict with the acknowledgement payload. The base
        BaseAgent.report_gap returns None; returning a dict here is
        additive — existing callers that ``await`` without consuming
        the return value aren't affected. Callers that pass ``bug=True``
        get the ``bug_id`` in the payload.

        Best-effort bus send: if the bus isn't connected (tests / dry
        runs) we swallow the ``RuntimeError`` so the bug-file path still
        lands. Developer-triage loops need the bug tracker to stay
        authoritative regardless of bus reachability.
        """
        bus_ack = {"event": "gap.observed", "operation": operation, "reason": reason}
        try:
            await super().report_gap(operation, reason, context)
        except RuntimeError:
            # Not bus-connected — the telemetry half is a no-op but the
            # bug half still runs. Mark the ack so callers can tell.
            bus_ack["event"] = "gap.not_sent"

        if not bug:
            return bus_ack

        try:
            filed = self.pipeline.bugs.file_bug(
                target=target or self.agent_type,
                title=_gap_bug_title(operation, reason),
                description=_gap_bug_description(operation, reason, context),
                observed_entity=operation,
                severity=severity,
                reporter=self.agent_id or self.agent_type,
            )
        except asyncio.CancelledError:
            # Never swallow task cancellation — let it propagate so the
            # enclosing async task terminates cleanly. Same pattern as
            # PR #39 R4 for pr_watcher.
            raise
        except Exception as e:
            # Filing the bug is best-effort; surface the failure in the
            # ack but don't raise — report_gap callers use this from
            # inside except-branches and raising here would mask the
            # original problem.
            bus_ack["bug_error"] = str(e)
            return bus_ack

        bus_ack["bug_id"] = filed.id
        return bus_ack

    # ------------------------------------------------------------------
    # SelfCatalog federation read surface (fr_developer_cadd38f3)
    # ------------------------------------------------------------------
    #
    # Thin delegating wrappers over librarian_lib.CatalogSkills — the
    # methods there are plain (non-async, non-@handler-decorated), so
    # this is where the bus-handler-shape adaptation happens. The mixin
    # class isn't inherited directly (see `catalog_skills` property);
    # these wrappers call into it instead.

    @handler("catalog_query")
    async def handle_catalog_query(self, args):
        return self.catalog_skills.catalog_query(
            args.get("project", ""),
            filters=args.get("filters") or None,
            jmespath_expr=args.get("jmespath_expr") or None,
            fields=args.get("fields") or None,
            limit=_int_arg(args, "limit", default=100),
            scope=args.get("scope") or "project",
        )

    @handler("catalog_search")
    async def handle_catalog_search(self, args):
        return self.catalog_skills.catalog_search(
            args.get("project", ""),
            args.get("query_text") or None,
            limit=_int_arg(args, "limit", default=20),
            query_vector=args.get("query_vector") or None,
        )

    @handler("catalog_stats")
    async def handle_catalog_stats(self, args):
        return self.catalog_skills.catalog_stats(project=args.get("project") or None)

    @handler("list_since")
    async def handle_list_since(self, args):
        return self.catalog_skills.list_since(
            args.get("project", ""),
            _float_arg(args, "since_ts", default=0.0),
            limit=_int_arg(args, "limit", default=100),
        )


# ---------------------------------------------------------------------------
# Phase 2A triage helpers
#
# Shared between ``triage_bug`` / ``triage_dogfood`` / ``report_gap``. Kept
# module-level (not class methods) because they're pure — they transform
# dogfood/bug fields into FR/bug seed fields without touching stores.
# ---------------------------------------------------------------------------


def _title_from_observation(observation: str, *, max_len: int = 72) -> str:
    """Shorten an observation to a single-line title for a downstream record.

    Keeps the first line; truncates at ``max_len`` with an ellipsis. The
    bug/FR stores both have their own length constraints and prefer
    one-line titles.
    """
    line = (observation or "").strip().splitlines()[0] if observation and observation.strip() else ""
    if len(line) <= max_len:
        return line or "(unnamed observation)"
    return line[: max_len - 1].rstrip() + "…"


def _compose_bug_description_from_dogfood(dog) -> str:
    """Seed a BugStore description from a dogfood observation.

    Preserves full observation text verbatim and records the source
    dog_id for provenance. The downstream bug's own ``description``
    field is what appears in the tracker; adding the dog_id into the
    body (not just metadata) means a human reading the bug in isolation
    still sees the chain-of-custody.
    """
    parts = [dog.observation.strip()]
    if dog.context:
        parts.append(f"Context: {dog.context.strip()}")
    parts.append(f"Promoted from dogfood observation {dog.id}.")
    return "\n\n".join(parts)


def _compose_fr_description_from_dogfood(dog) -> str:
    """Seed an FR description from a dogfood observation."""
    parts = [dog.observation.strip()]
    if dog.context:
        parts.append(f"Context: {dog.context.strip()}")
    parts.append(f"Promoted from dogfood observation {dog.id}.")
    return "\n\n".join(parts)


def _compose_fr_description_from_bug(bug) -> str:
    """Seed an FR description from a bug escalation.

    Per spec: "call the existing ``promote_fr`` skill with the bug's
    title/description/reproduction as seed; backing reference points at
    the bug id." The description in the FR body explicitly references
    the bug id so a reader of the FR alone sees the provenance.
    """
    parts = [bug.description.strip()]
    if bug.reproduction:
        parts.append(f"Reproduction: {bug.reproduction.strip()}")
    parts.append(f"Escalated from bug {bug.id} (severity={bug.severity}).")
    return "\n\n".join(parts)


def _severity_to_priority(severity: str) -> str:
    """Map a bug severity to an FR priority for escalation.

    ``blocker``/``high`` -> FR ``high``; ``medium`` -> ``medium``;
    ``low`` -> ``low``. A blocker bug converts to a high-priority FR
    because there's no ``blocker`` priority in FRStore.
    """
    mapping = {
        "blocker": "high",
        "high": "high",
        "medium": "medium",
        "low": "low",
    }
    return mapping.get(severity, "medium")


def _kind_to_severity(kind: str) -> str:
    """Map a dogfood kind to a bug severity for promote_to_bug.

    ``bug`` kinds land at medium by default (they were logged as
    friction-shaped bugs — real severity emerges in subsequent
    triage); ux/friction/docs also default to medium so the tracker
    doesn't silently downgrade unreviewed captures. Callers can pass a
    triage override on a later ``triage_bug`` call.
    """
    return "medium"


def _kind_to_priority(kind: str) -> str:
    """Map a dogfood kind to an FR priority for promote_to_fr."""
    return "medium"


def _gap_bug_title(operation: str, reason: str, *, max_len: int = 72) -> str:
    """Title for a gap-sourced bug.

    Front-loads the operation name so the tracker reads well when
    scanning: ``[gap] promote_fr: backing_papers parse failure``.
    """
    base = f"[gap] {operation}: {reason}"
    if len(base) <= max_len:
        return base
    return base[: max_len - 1].rstrip() + "…"


def _gap_bug_description(operation: str, reason: str, context: dict | None) -> str:
    """Description body for a gap-sourced bug."""
    parts = [f"Capability gap observed in {operation}: {reason}"]
    if context:
        try:
            parts.append("Context: " + json.dumps(context, default=str, sort_keys=True))
        except (TypeError, ValueError):
            parts.append(f"Context: {context!r}")
    return "\n\n".join(parts)


def _parse_paths(value) -> list[str]:
    """Parse list or comma-separated path input from bus args."""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(p).strip() for p in value if str(p).strip()]
    return [p.strip() for p in str(value).split(",") if p.strip()]


def _parse_json_dict(value) -> dict:
    """Parse an optional JSON object arg from bus args."""
    if value in (None, ""):
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as e:
            return {"error": f"JSON object parse failed: {e}"}
        if not isinstance(parsed, dict):
            return {"error": "value must decode to a JSON object"}
        return parsed
    return {"error": "value must be a JSON object or JSON string"}


def _int_arg(args: dict, name: str, default: int = 0) -> int:
    try:
        return int(args.get(name, default) or default)
    except (TypeError, ValueError):
        return default


def _float_arg(args: dict, name: str, default: float = 0.0) -> float:
    try:
        return float(args.get(name, default) or default)
    except (TypeError, ValueError):
        return default


def _bool_arg(args: dict, name: str, default: bool = False) -> bool:
    raw = args.get(name, default)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() not in {"", "0", "false", "no", "off"}
    return bool(raw)


_BRIEFING_STOPWORDS = frozenset({
    "the", "a", "an", "to", "of", "for", "and", "or", "in", "on", "with",
    "is", "are", "be", "add", "make", "this", "that", "it", "as", "at",
    "by", "from", "into", "so", "we", "our", "please", "want", "need",
    "if", "up", "no", "us", "my", "do", "go", "am", "me", "he", "it's",
})


def _extract_briefing_keywords(request: str) -> set[str]:
    """Lowercase word tokens from a free-form request, minus stopwords.

    Minimum length is 2, not 3 — short engineering acronyms (``CI``,
    ``PR``, ``UI``, ``DB``) are exactly the kind of high-signal term a
    request like "update PR UI" hinges on; dropping them made those
    requests return empty related_* lists even when FR/spec/milestone
    titles contained the same acronym (Codex review round 4 on PR #86).
    The stopword list is widened correspondingly so common 2-letter
    English words don't turn into false-positive noise.

    Deliberately simple otherwise (no stemming, no embeddings) — this
    skill composes developer-local data, it doesn't run relevance
    scoring; the FR scopes real semantic matching out (see
    ``research_corpus_context`` gap).
    """
    tokens = re.findall(r"[a-z0-9_]+", request.lower())
    return {t for t in tokens if len(t) >= 2 and t not in _BRIEFING_STOPWORDS}


def _rank_briefing_items(items, keywords: set[str], *, text_fn, to_dict, limit: int = 8):
    """Score items by keyword overlap against ``text_fn(item)``, descending.

    Only items with at least one keyword hit are returned — an empty
    ``keywords`` set (e.g. a request that's all stopwords) yields an empty
    list rather than an arbitrary unranked slice, so callers can tell
    "nothing matched" from "nothing scored."

    Matches on whole tokens, not substrings: the candidate text is
    tokenized with the same word pattern ``_extract_briefing_keywords``
    uses, then scored via set intersection. A naive ``kw in text``
    substring check would let a 2-char acronym keyword like "pr" match
    inside unrelated words ("improve", "pretty"), polluting results —
    exactly the false-positive risk the shorter min-length keyword cutoff
    introduced (Codex review round 5 on PR #86).
    """
    if not keywords:
        return []
    scored = []
    for item in items:
        text_tokens = set(re.findall(r"[a-z0-9_]+", text_fn(item).lower()))
        score = len(keywords & text_tokens)
        if score > 0:
            scored.append((score, item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [to_dict(item, score) for score, item in scored[:limit]]


def _is_timeout_error(err: object) -> bool:
    """True when an exception OR a bus error string denotes a request timeout.

    ``self.request`` talks to the bus over httpx (read timeout = bus timeout + 5s),
    so a genuine transport timeout arrives as an ``httpx.*Timeout`` exception whose
    class name contains "Timeout"; the DOMINANT path, though, is the bus enforcing
    the caller ``timeout`` server-side and returning a ``{"error": "timeout ..."}``
    envelope (no ``result``). Both are matched here by the word "timeout"/"timed
    out". Deliberately narrow: a reviewer-down / connection-refused / malformed
    error does NOT contain "timeout", so it stays an honest hard error rather than
    being mislabeled as a timeout skip.
    """
    text = (
        f"{type(err).__name__} {err}" if isinstance(err, BaseException) else str(err)
    ).lower()
    return "timeout" in text or "timed out" in text


def _review_skipped_result(timeout_s: float, model: str) -> dict:
    """Synthetic ``backend_timeout`` ReviewResult for a pre-push review timeout.

    The reviewer owns the review-skipped SEMANTICS: its ``sign_off_trailer`` maps
    ``(backend="ollama", error_category="backend_timeout")`` to the ``review-skipped``
    verdict (empty trailer + note) rather than a blocking sign-off
    (fr_khonliang-reviewer_92d810fa part 3). We just hand it the shape it maps from,
    so a hot-tier timeout on the bus ``review_staged_diff`` path degrades to a
    non-blocking skip the pre-push workflow can proceed past (to the cross-vendor
    gate) instead of a hard ``{"error": ...}`` that blocks the commit.

    ``backend="ollama"`` is safe because the caller gates this: it's only invoked
    when ``fast`` is on and no ``backend`` override was set — the reviewer's
    fast_tier_gate then pins the ollama fast tier for any pr_diff, so the timeout is
    provably an ollama ``backend_timeout``. A ``fast=false`` / explicit-backend
    review (which may reach Claude/Kimi/Codex) is NOT routed here — its timeout
    stays a hard error rather than being mislabeled as an ollama skip.
    """
    return {
        "findings": [],
        "disposition": "errored",
        "error_category": "backend_timeout",
        "backend": "ollama",
        "model": model,
        "error": (
            f"reviewer review timed out after {timeout_s}s on the pre-push gate; "
            "degraded to review-skipped (cross-vendor review still applies)"
        ),
    }


_WORK_UNIT_CLUSTER_STRATEGIES = frozenset({"alpha", "title_prefix"})


# Match a leading phase code at the start of an FR title:
# ``A1: bootstrap_judge`` → letter ``A``, number ``1``.
# ``B12 - more text``, ``C5:blah`` (no space after colon), and bare
# ``D7`` at end-of-title all work; the separator after the digits is
# permissive (colon, dash, space, or end-of-string) so authors don't
# have to settle on one format. FRs without a code fall into a
# synthetic ``_uncoded`` cluster that slices alphabetically per the
# legacy behavior, so mixed batches (some coded, some not) still
# render correctly. PR #68 review pass-1 relaxed the previous
# trailing-``\s`` requirement that missed ``A1:bootstrap_judge``
# and bare ``D7`` titles.
_TITLE_PHASE_CODE_RE = re.compile(r"^\s*([A-Z])(\d+)(?:[\s:\-]|$)")


def _phase_code(fr) -> tuple[str, int] | None:
    """Return ``(letter, number)`` if ``fr.title`` opens with a phase
    code like ``A1:``, ``B5 -``, etc.; otherwise ``None``.

    The split between coded and uncoded FRs determines the grouping
    bucket in ``cluster_by="title_prefix"`` mode. ``fr_developer_c6789cdd``.
    """
    title = (getattr(fr, "title", "") or "")
    m = _TITLE_PHASE_CODE_RE.match(title)
    if not m:
        return None
    return m.group(1).upper(), int(m.group(2))


def _emit_work_unit_chunks(
    units: list,
    group: list,
    *,
    target: str,
    concept: str,
    max_size: int,
    phase: str | None,
) -> None:
    """Slice ``group`` (already sorted) into ``max_size`` chunks and
    append a work_unit dict per chunk to ``units``.

    ``phase`` (when not None) is a coded-phase letter (``A``,
    ``B``, ...) appended to the work unit name + propagated as a
    ``phase`` field, so callers downstream (and the test surface)
    can route on it. ``None`` keeps the legacy alpha-only naming.
    Shared between the alpha and title_prefix code paths so chunk
    formatting can't drift.
    """
    for chunk_index, chunk_start in enumerate(range(0, len(group), max_size), start=1):
        chunk = group[chunk_start:chunk_start + max_size]
        priorities = [fr.priority for fr in chunk]
        max_priority = _max_priority(priorities)
        slice_suffix = "" if len(group) <= max_size else f", slice {chunk_index}"
        phase_suffix = f", phase: {phase}" if phase else ""
        unit = {
            "name": (
                f"Developer FR work unit ({len(chunk)} FRs, target: {target}, "
                f"concept: {concept}{phase_suffix}{slice_suffix})"
            ),
            "rank": 0,
            "size": len(chunk),
            "targets": [target],
            "concept": concept,
            "max_priority": max_priority,
            "source": "developer_local",
            "frs": [
                {
                    "fr_id": fr.id,
                    "description": f"{fr.title} → {fr.target} [{fr.priority}]",
                    "priority": fr.priority,
                    "status": fr.status,
                    "target": fr.target,
                }
                for fr in chunk
            ],
        }
        if phase:
            unit["phase"] = phase
        units.append(unit)


def _work_units_from_local_frs(
    frs,
    *,
    max_size: int = 5,
    cluster_by: str = "alpha",
) -> list[dict]:
    """Build deterministic work units from developer-owned FR records.

    ``cluster_by="alpha"`` (default) groups by ``(target, concept)``,
    sorts within each group by ``fr.id``, and slices into ``max_size``
    chunks. Pre-existing behavior; preserved for callers that don't
    care about phase structure or whose batch was tagged via
    ``concept`` alone.

    ``cluster_by="title_prefix"`` (``fr_developer_c6789cdd``) further
    sub-groups within ``(target, concept)`` by a leading phase code
    parsed from the FR title (``A1:``, ``B5 -``, etc.). FRs sharing a
    letter become one work unit (sorted by the numeric suffix);
    uncoded FRs fall into a synthetic ``_uncoded`` bucket that slices
    alphabetically per the legacy behavior. Closes the dogfood
    complaint that 64 ``fr_benchmark_*`` FRs all tagged
    ``concept=benchmark-agent`` were sliced into 13 alphabetic chunks
    that crossed milestone phases — A1/A2/D6/E4/G2/G3 mixed in one
    work unit when the wishlist explicitly captured an A→Q→B/C/D→E→F
    dependency graph in the titles.
    """
    max_size = max(1, int(max_size))
    if cluster_by not in _WORK_UNIT_CLUSTER_STRATEGIES:
        # Caller-side validation in the handler should catch this; the
        # belt-and-suspenders fallback preserves alpha behavior.
        cluster_by = "alpha"
    groups: dict[tuple[str, str], list] = {}
    for fr in frs:
        concept = (fr.concept or "general").strip().lower()
        groups.setdefault((fr.target, concept), []).append(fr)

    units = []
    for target, concept in sorted(groups):
        group = groups[(target, concept)]
        title_concept = concept if concept != "general" else "general"
        if cluster_by == "title_prefix":
            # Cache each fr's phase code once: ``_phase_code`` is a
            # regex match per call, so calling it from a sort-key
            # lambda re-runs the regex N log N times. Pre-compute and
            # carry the parsed ``(letter, number)`` alongside the fr
            # so both the bucketing and the within-phase sort key
            # read the same cached value. PR #68 review pass-1.
            coded_groups: dict[str, list[tuple[int, str, Any]]] = {}
            uncoded: list = []
            for fr in group:
                code = _phase_code(fr)
                if code is None:
                    uncoded.append(fr)
                else:
                    letter, number = code
                    # Triple is ``(number, fr_id, fr)`` — number is
                    # the primary sort key (A1 before A2 before A10),
                    # fr_id is the deterministic tie-breaker for two
                    # FRs sharing the same phase number (e.g. both
                    # ``A1:`` from independent authors), and fr is
                    # the payload we hand back to the chunker. PR
                    # #68 review pass-1 finding 2: without the fr_id
                    # tie-breaker, same-number FRs fell back to
                    # ``frs.list()`` insertion order, which the
                    # function's "deterministic work units" contract
                    # explicitly forbids.
                    coded_groups.setdefault(letter, []).append((number, fr.id, fr))
            # Coded phases first (letter order), then uncoded fall-through.
            ordered_phases = sorted(coded_groups)
            for phase in ordered_phases:
                phase_group = [
                    triple[2]
                    for triple in sorted(coded_groups[phase])
                ]
                _emit_work_unit_chunks(
                    units,
                    phase_group,
                    target=target,
                    concept=title_concept,
                    max_size=max_size,
                    phase=phase,
                )
            if uncoded:
                # Same alpha sort as legacy behavior — uncoded FRs
                # in a title_prefix batch keep their pre-existing
                # ordering rather than sneaking ahead of coded phases.
                _emit_work_unit_chunks(
                    units,
                    sorted(uncoded, key=lambda fr: fr.id),
                    target=target,
                    concept=title_concept,
                    max_size=max_size,
                    phase=None,
                )
        else:
            alpha_group = sorted(group, key=lambda fr: fr.id)
            _emit_work_unit_chunks(
                units,
                alpha_group,
                target=target,
                concept=title_concept,
                max_size=max_size,
                phase=None,
            )

    priority_order = {"high": 0, "medium": 1, "low": 2}
    units.sort(key=lambda u: (
        priority_order.get(u["max_priority"], 99),
        -int(u["size"]),
        u["targets"][0],
        u["concept"],
    ))
    for idx, unit in enumerate(units, start=1):
        unit["rank"] = idx
    return units


def _positive_int_arg(args: dict, name: str, *, default: int) -> int | dict:
    raw = args.get(name, default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return {"error": f"{name} must be a positive integer, got {raw!r}"}
    if value < 1:
        return {"error": f"{name} must be a positive integer, got {raw!r}"}
    return value


def _max_priority(priorities: list[str]) -> str:
    order = {"high": 3, "medium": 2, "low": 1}
    best = "low"
    for priority in priorities:
        if order.get(priority, 0) > order.get(best, 0):
            best = priority
    return best


def _handoff_next_actions(
    milestone_id: str,
    recommendation: str,
    *,
    review_terms: list[str],
) -> list[str]:
    review_action = f"review_milestone_scope milestone_id={milestone_id}"
    if review_terms:
        review_action += f" review_terms={','.join(review_terms)}"
    actions = [
        f"draft_spec_from_milestone milestone_id={milestone_id}",
        review_action,
    ]
    if recommendation == "ready_for_spec":
        actions.append("create implementation branch and start the scoped milestone")
    else:
        actions.append("refine or split the milestone before implementation")
    return actions


def _parse_work_unit_arg(value) -> dict:
    """Parse an optional work_unit arg from bus JSON/string input."""
    parsed = _parse_json_dict(value)
    if "error" in parsed:
        raise ValueError(parsed["error"])
    return parsed


# Cap on how many ``(fr_id, exception)`` samples the aggregated
# fr_store-failure warning includes per call. Keeps the log line
# bounded on a fully-down store + large work_unit; the failure count
# itself stays accurate. PR #64 review pass-8 finding 1.
_FR_LOOKUP_FAILURE_LOG_LIMIT = 3


def _build_fr_descriptions_map(work_unit: dict, fr_store) -> dict[str, str]:
    """Return ``fr_id -> full description`` map for ``work_unit``'s FRs.

    The map is persisted on the milestone (``Milestone.fr_descriptions``)
    and consumed by ``_draft_spec`` when rendering each FR bullet's
    inline sub-block. Persisted alongside ``work_unit`` rather than
    inside it so:

    - the persisted ``work_unit`` shape stays exactly what the caller
      passed (bare strings stay bare; dict items don't gain spurious
      keys; round-trip / diff against the original is clean);
    - every later mutation that calls ``_refresh_draft_spec`` re-renders
      with descriptions intact instead of regressing to thin briefs.

    Tolerates every ``work_unit["frs"]`` shape ``propose_from_work_unit``
    itself accepts:

    - bare-string fr ids (``"frs": ["fr_developer_..."]``);
    - dict items with ``fr_id`` or ``id``;
    - non-string ids inside dicts (``{"id": 123}``) — coerced via
      ``str(...)`` to match ``_fr_id_from_item``'s behavior so the
      helper doesn't crash before downstream validation runs.

    A non-list ``frs`` (or non-dict ``work_unit``) returns an empty
    map; downstream ``propose_from_work_unit`` validation surfaces the
    shape error.

    Lookup uses ``follow_redirect=False`` so a merged FR's bullet
    (which still shows the original fr_id) doesn't pull the resolved
    FR's description from a redirect chain. Failures from the store
    are collected and emitted as a single aggregated warning at the
    end of the call instead of one warning + traceback per FR — a
    systemic store outage on a 5+-FR work_unit was flooding logs and
    drowning the real signal. The aggregated warning includes the
    failure count, total work_unit FR count, and the first few
    ``(fr_id, exception)`` samples for triage. PR #64 review pass-8
    finding 1.
    """
    if not isinstance(work_unit, dict):
        return {}
    frs = work_unit.get("frs")
    if not isinstance(frs, list) or not frs:
        return {}

    descriptions: dict[str, str] = {}
    failure_samples: list[tuple[str, str]] = []  # bounded samples for log
    failure_count = 0  # accurate total, independent of sample cap
    for fr in frs:
        if isinstance(fr, dict):
            fr_id = str(fr.get("fr_id") or fr.get("id") or "").strip()
        elif isinstance(fr, str):
            fr_id = fr.strip()
        else:
            continue
        if not fr_id or fr_id in descriptions:
            continue
        try:
            # follow_redirect=False so the description we inline
            # corresponds to the fr_id rendered in the bullet, not
            # whatever FR a merge-redirect chain points at.
            stored = fr_store.get(fr_id, follow_redirect=False)
        except Exception as exc:  # noqa: BLE001 — read-only lookup, never fail propose
            # Collect, don't log per-FR; the aggregated warning below
            # fires once at the end of the call. Cap the sample list
            # at ``_FR_LOOKUP_FAILURE_LOG_LIMIT`` so a 100-FR
            # work_unit on a fully-down store doesn't bloat the log
            # line either; the failure count stays accurate via the
            # separate counter.
            failure_count += 1
            if len(failure_samples) < _FR_LOOKUP_FAILURE_LOG_LIMIT:
                failure_samples.append((fr_id, f"{type(exc).__name__}: {exc}"))
            continue
        if stored is None:
            continue
        description = str(getattr(stored, "description", "") or "").strip()
        if description:
            descriptions[fr_id] = description
    if failure_count:
        # One warning per work_unit instead of N. Operators see the
        # outage signal without per-FR traceback noise; the bounded
        # sample list is enough to identify the failure mode.
        sample_pairs = list(failure_samples)
        if failure_count > len(failure_samples):
            sample_pairs.append(("...", "(further failures truncated from log)"))
        logger.warning(
            "_build_fr_descriptions_map: %d fr_store.get failure(s) across "
            "%d work_unit FR(s); rendering bullets without inlined "
            "description for failed lookups. Samples: %s",
            failure_count,
            len(frs),
            "; ".join(f"{fid}={msg}" for fid, msg in sample_pairs),
        )
    return descriptions


def _compact_jsonish(value, *, limit: int = 1200) -> str:
    """Bound a JSON-ish value for inline checkpoint evidence."""
    try:
        text = json.dumps(value, sort_keys=True)
    except TypeError:
        text = str(value)
    text = text.replace("\r", " ").replace("\n", " ").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _parse_concept_bundles(text: str) -> list[dict]:
    """Parse researcher.synergize_concepts brief text into bundle dicts."""
    bundles = []
    current = None
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        strength_match = re.match(r"^(?P<title>.+?)\s+\(strength:\s*(?P<strength>\d+)%\)$", line)
        if strength_match:
            if current:
                bundles.append(current)
            current = {
                "title": strength_match.group("title").strip(),
                "strength": int(strength_match.group("strength")),
                "concepts": [],
                "summary": "",
            }
            continue
        if current is None:
            continue
        if line.lower().startswith("concepts:"):
            concepts = line.split(":", 1)[1]
            current["concepts"] = [c.strip() for c in concepts.split(",") if c.strip()]
        elif not current["summary"]:
            current["summary"] = line
        else:
            current["summary"] = f"{current['summary']} {line}".strip()
    if current:
        bundles.append(current)
    return bundles


def _candidate_from_concept_bundle(bundle: dict, *, target: str, existing: list) -> dict:
    concepts = list(bundle.get("concepts") or [])
    title = f"Apply {bundle.get('title', 'concept bundle')} to {target} workflow"
    summary = bundle.get("summary") or "Use this concept bundle to improve developer workflow."
    strength = int(bundle.get("strength") or 0)
    priority = "high" if strength >= 80 else "medium" if strength >= 50 else "low"
    concept = ", ".join(concepts) or str(bundle.get("title", "")).strip()
    description = (
        f"{summary}\n\n"
        f"Concepts: {concept or 'unspecified'}.\n"
        "Acceptance criteria: developer can review this as a concrete FR, "
        "compare it against existing local FRs, and promote it without relying "
        "on researcher to own FR creation."
    )
    matches = _existing_fr_matches(title=title, concepts=concepts, existing=existing)
    return {
        "title": title,
        "description": description,
        "priority": priority,
        "target": target,
        "concept": concept,
        "classification": "app",
        "source_bundle": bundle,
        "status": "existing_match" if matches else "new_candidate",
        "existing_matches": matches,
    }


def _existing_fr_matches(*, title: str, concepts: list[str], existing: list) -> list[dict]:
    title_tokens = _match_tokens(title)
    concept_tokens = set()
    for concept in concepts:
        concept_tokens.update(_match_tokens(concept))

    matches = []
    for fr in existing:
        haystack = " ".join([
            getattr(fr, "title", ""),
            getattr(fr, "description", ""),
            getattr(fr, "concept", ""),
        ])
        tokens = _match_tokens(haystack)
        shared_title = title_tokens & tokens
        shared_concepts = concept_tokens & tokens
        if len(shared_title) >= 3 or shared_concepts:
            matches.append({
                "fr_id": fr.id,
                "title": fr.title,
                "status": fr.status,
                "priority": fr.priority,
                "shared_terms": sorted(shared_title | shared_concepts),
            })
    return matches


def _match_tokens(text: str) -> set[str]:
    stop = {
        "the", "and", "for", "from", "into", "with", "this", "that",
        "apply", "developer", "workflow",
    }
    return {
        token
        for token in re.findall(r"[a-z0-9]+", (text or "").lower())
        if len(token) > 2 and token not in stop
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main():
    import argparse

    from khonliang_bus import add_version_flag

    parser = argparse.ArgumentParser(
        prog="khonliang-developer-agent",
        description="khonliang-developer bus agent",
    )
    add_version_flag(parser)
    parser.add_argument("command", nargs="?", choices=["install", "uninstall"])
    parser.add_argument("--id", default="developer-primary")
    parser.add_argument("--bus", default="http://localhost:8787")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    if args.command in ("install", "uninstall"):
        # Dispatch through the subclass: from_cli is a classmethod, so
        # calling it on BaseAgent would construct a BaseAgent and install
        # with BaseAgent's module_name/agent_type instead of this agent's
        # (bug_developer_agent_main_install_uses_base_class_4bb0a5cf).
        DeveloperAgent.from_cli([
            args.command,
            "--id", args.id,
            "--bus", args.bus,
            "--config", args.config,
        ])
        return

    agent = DeveloperAgent(
        agent_id=args.id,
        bus_url=args.bus,
        config_path=args.config,
    )
    asyncio.run(agent.start())


if __name__ == "__main__":
    main()
