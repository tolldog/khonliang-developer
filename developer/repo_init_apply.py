"""Apply engine for repo_init (fr_khonliang-developer_e1666c62).

Shared by both modes:

* reconcile — :func:`reconcile_repo` runs :func:`developer.repo_init.audit_repo`
  on an existing remote + clean clone, then :func:`apply_defaults`.
* bootstrap — :mod:`developer.repo_init_bootstrap` creates the repo,
  synthesizes an audit-shaped result, then calls :func:`apply_defaults`.

Contract
--------
``apply_defaults(audit, ports=..., options=...)`` consumes the audit dict
(``checks`` list of ``{name, status, detail[, fix]}`` with the audit's
``ok|missing|drift|skipped|unknown`` statuses) and returns a report whose
``steps`` list has exactly one entry per :data:`STEP_NAMES`, in that order,
each ``{name, status, detail}`` with status one of :data:`STEP_STATUSES`.

Mapping from audit status to step status:

* ``ok`` → ``already_ok``; ``skipped`` → ``skipped`` (audit detail kept).
* ``unknown`` → ``skipped`` ("current state unreadable; not applying blind").
* ``missing`` / ``drift`` → ``planned`` when ``options.apply`` is false
  (nothing is written), else the write is attempted → ``applied`` | ``failed``.
  Changes that cannot be made automatically or whose preconditions are
  not met report ``skipped`` in either mode.

Every step runs in its own ``try``; a failed step never stops or hides
the later ones, and nothing that landed is rolled back.

Nothing in this module writes unless ``options.apply`` is true.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Awaitable, Callable, Optional

from developer import repo_init
from developer.project_store import PROJECT_ROLE_APP, ProjectStore, RepoRef
from developer.repo_init import TEMPLATE_GITIGNORE, TEMPLATES

STEP_APPLIED = "applied"
STEP_ALREADY_OK = "already_ok"
STEP_SKIPPED = "skipped"
STEP_FAILED = "failed"
STEP_PLANNED = "planned"  # dry run only: would be applied with apply=True
STEP_STATUSES = (STEP_APPLIED, STEP_ALREADY_OK, STEP_SKIPPED, STEP_FAILED, STEP_PLANNED)

# Execution order. File steps come first so bootstrap's direct commits to
# the default branch land before branch protection forbids direct pushes.
FILE_STEPS = ("readme", "gitignore", "codeowners_copilot")
STEP_NAMES = (
    *FILE_STEPS,
    "default_branch",
    "merge_settings",
    "branch_protection",
    "webhook",
    "project_registration",
)

CODEOWNERS_PATH = ".github/CODEOWNERS"
CODEOWNERS_TEXT = "# Auto-request Copilot review on every PR (repo_init).\n* @copilot\n"
FILES_COMMIT_MESSAGE = "chore: add repo_init defaults (README, .gitignore, CODEOWNERS)"
# Reconcile mode lands file changes on this branch + a draft PR, never on
# the default branch directly.
FILES_BRANCH = "chore/repo-init-defaults"

# Canonical merge policy (squash-only); matches the audit's merge_settings check.
SQUASH_ONLY = {"allow_squash_merge": True, "allow_merge_commit": False, "allow_rebase_merge": False}


@dataclass(frozen=True)
class ApplyOptions:
    """Caller options shared by both modes. ``apply=False`` is a plan-only dry run."""

    apply: bool = False
    default_branch: str = "main"
    template: str = "python"
    project_slug: str = "khonliang"
    description: str = ""
    install_webhook: bool = True
    enforce_pr_workflow: bool = True
    register_project: bool = True
    enable_copilot_review: bool = True


# (files: repo-relative path -> full new file content, commit message) ->
# {"detail": str, "url": str (optional, e.g. the draft PR)}. Raises on failure.
LandFiles = Callable[[dict[str, str], str], Awaitable[dict]]


@dataclass
class ApplyPorts:
    """Every side-effecting dependency of :func:`apply_defaults`, injected.

    ``github`` needs ``get_branch_protection``, ``update_repo`` and
    ``set_branch_protection`` (see :class:`developer.github_client.GithubClient`).
    ``webhook_install(repo)`` returns the bus ``/v1/webhooks/manage/install``
    body (``{action, hook_id, ...}``) or ``{"error": ...}``.
    ``land_files`` is ``None`` when files cannot be written; file steps that
    need a write then report ``skipped`` in either mode with ``land_files_reason``.
    ``land_files_next_step`` can supply an action separate from that reason.
    A configured ``land_files`` is only called when ``options.apply`` is true.
    ``read_head_file(rel)`` returns the current text at HEAD or ``None``
    (used to extend an existing .gitignore); ``None`` port = file absent.
    ``register_path`` is the checkout path recorded in the project store;
    empty → ``project_registration`` reports ``skipped``.
    """

    github: Any
    webhook_install: Callable[[str], Awaitable[dict]]
    projects: ProjectStore
    land_files: Optional[LandFiles] = None
    land_files_reason: str = ""
    read_head_file: Optional[Callable[[str], Optional[str]]] = None
    register_path: str = ""
    land_files_next_step: str = ""


def readme_text(repo_name: str, description: str, template: str) -> str:
    """Template-driven README.md for a new repo."""
    if template not in TEMPLATES:
        raise ValueError(f"template {template!r} not in {list(TEMPLATES)}")
    body = f"# {repo_name}\n"
    if description.strip():
        body += f"\n{description.strip()}\n"
    return body


def gitignore_text(template: str, existing: Optional[str] = None) -> Optional[str]:
    """``existing`` plus any canonical entries it lacks; ``None`` if nothing to add."""
    from developer.repo_init import _gitignore_entries, _gitignore_has

    required = TEMPLATE_GITIGNORE[template]
    entries = _gitignore_entries(existing or "")
    lacking = [p for p in required if not _gitignore_has(entries, p)]
    if not lacking:
        return None
    base = existing or ""
    if base and not base.endswith("\n"):
        base += "\n"
    return base + "".join(f"{p}\n" for p in lacking)


def initial_files(template: str, repo_name: str, description: str = "") -> dict[str, str]:
    """README.md, .gitignore (when the template needs one) and CODEOWNERS for bootstrap."""
    files = {"README.md": readme_text(repo_name, description, template)}
    ignore = gitignore_text(template)
    if ignore is not None:
        files[".gitignore"] = ignore
    files[CODEOWNERS_PATH] = CODEOWNERS_TEXT
    return files


def _restriction_names(restrictions: dict) -> dict:
    return {
        key: [entry[field] for entry in restrictions[key]]
        for key, field in (("users", "login"), ("teams", "slug"), ("apps", "slug"))
        if key in restrictions
    }


def protection_put_body(existing: dict | None) -> dict:
    """Translate the GET representation without resetting unrelated protection."""
    existing = existing or {}
    status_checks = existing.get("required_status_checks")
    checks = None
    if status_checks is not None:
        # GET can include both forms, but PUT accepts only one.
        keys = ("strict",) if "checks" in status_checks else ("strict", "contexts")
        checks = {key: status_checks[key] for key in keys if key in status_checks}
        if "checks" in status_checks:
            # GET's null app_id means unrestricted. In PUT, omitting app_id
            # may select a recently observed app; -1 explicitly allows any app.
            checks["checks"] = [
                {"context": check["context"], "app_id": -1 if check.get("app_id") is None else check["app_id"]}
                for check in status_checks["checks"]
            ]

    reviews = {"required_approving_review_count": 0}
    old_reviews = existing.get("required_pull_request_reviews") or {}
    for key in (
        "dismiss_stale_reviews", "require_code_owner_reviews",
        "required_approving_review_count", "require_last_push_approval",
    ):
        if key in old_reviews:
            reviews[key] = old_reviews[key]
    for key in ("dismissal_restrictions", "bypass_pull_request_allowances"):
        if old_reviews.get(key) is not None:
            reviews[key] = _restriction_names(old_reviews[key])

    restrictions = existing.get("restrictions")
    body = {
        "required_status_checks": checks,
        "enforce_admins": (existing.get("enforce_admins") or {}).get("enabled", False),
        "required_pull_request_reviews": reviews,
        "restrictions": _restriction_names(restrictions) if restrictions is not None else None,
        "allow_force_pushes": False,
        "allow_deletions": (existing.get("allow_deletions") or {}).get("enabled", False),
    }
    for key in (
        "required_linear_history", "block_creations", "required_conversation_resolution",
        "lock_branch", "allow_fork_syncing",
    ):
        if existing.get(key) is not None:
            body[key] = existing[key]["enabled"]
    return body


async def apply_defaults(audit: dict, *, ports: ApplyPorts, options: ApplyOptions) -> dict[str, Any]:
    """Apply what ``audit`` reports missing/drifted; see module docstring.

    Returns::

        {
          "mode": audit["mode"], "repo", "url", "clone_url",
          "dry_run": not options.apply,
          "steps": [{"name", "status", "detail"}],   # one per STEP_NAMES, in order
          "defaults_applied": [names with status applied],
          "planned": [names with status planned],
          "failed": [names with status failed],
          "webhook": {"hook_id", "action"} | None,
          "project_registered": bool,                 # registered now or already
          "next_steps": [str],                        # failed/skipped/planned fixes + operator steps
        }
    """
    repo = audit["repo"]
    repo_name = repo.split("/", 1)[1]
    checks = {check["name"]: check for check in audit["checks"]}
    land_files = ports.land_files
    next_steps: dict[str, str] = {}
    files: dict[str, str] = {}
    pending_files: list[dict[str, str]] = []
    webhook = None

    async def apply_step(name: str, check: dict, step: dict[str, str]) -> None:
        nonlocal webhook
        status = check.get("status")
        detail = check.get("detail", "")
        fix = check.get("fix")
        step["detail"] = detail
        if status == repo_init.STATUS_OK:
            step["status"] = STEP_ALREADY_OK
            return
        next_steps[name] = fix or detail or "re-run the audit and review this step"
        if status == repo_init.STATUS_SKIPPED:
            step["status"] = STEP_SKIPPED
            return
        if status not in (repo_init.STATUS_MISSING, repo_init.STATUS_DRIFT):
            step.update(status=STEP_SKIPPED, detail="current state unreadable; not applying blind")
            next_steps[name] = "restore read access and re-run the audit"
            return
        if name == "readme" and status == repo_init.STATUS_DRIFT:
            step["status"] = STEP_SKIPPED
            next_steps[name] = "review the existing README.md manually"
            return
        if name == "codeowners_copilot" and status == repo_init.STATUS_DRIFT:
            step["status"] = STEP_SKIPPED
            next_steps[name] = "add @copilot to the existing CODEOWNERS manually"
            return
        if name == "webhook" and status == repo_init.STATUS_DRIFT and "collapse duplicate" in (fix or ""):
            step["status"] = STEP_SKIPPED
            return
        if name == "project_registration" and not ports.register_path:
            step.update(status=STEP_SKIPPED, detail="no checkout path to register")
            next_steps[name] = "provide a local checkout path to register"
            return
        if name in FILE_STEPS and land_files is None:
            step.update(status=STEP_SKIPPED, detail=ports.land_files_reason)
            next_steps[name] = ports.land_files_next_step or ports.land_files_reason or next_steps[name]
            return
        if not options.apply:
            step["status"] = STEP_PLANNED
            return

        if name in FILE_STEPS:
            if name == "readme":
                files["README.md"] = readme_text(repo_name, options.description, options.template)
            elif name == "gitignore":
                existing = ports.read_head_file(".gitignore") if ports.read_head_file else None
                ignore = gitignore_text(options.template, existing)
                if ignore is None:
                    step.update(status=STEP_ALREADY_OK, detail="template entries already present")
                    return
                files[".gitignore"] = ignore
            else:
                files[CODEOWNERS_PATH] = CODEOWNERS_TEXT
            pending_files.append(step)
            return

        if name == "default_branch":
            await ports.github.update_repo(repo, default_branch=options.default_branch)
            detail = f"default branch set to {options.default_branch}"
        elif name == "merge_settings":
            await ports.github.update_repo(repo, **SQUASH_ONLY)
            detail = "enabled squash merges only"
        elif name == "branch_protection":
            branch = options.default_branch
            existing = await ports.github.get_branch_protection(repo, branch)
            await ports.github.set_branch_protection(repo, branch, protection_put_body(existing))
            detail = f"{branch}: PR required, no force-push"
        elif name == "webhook":
            result = await ports.webhook_install(repo)
            action = result.get("action")
            problem = result.get("error") or result.get("detail")
            webhook = {"hook_id": result.get("hook_id"), "action": action or "error"}
            if problem or action not in ("created", "repaired", "skipped", "duplicate"):
                raise RuntimeError(problem or f"webhook install returned action {action!r}")
            detail = f"webhook {action} (hook_id={webhook['hook_id']})"
            if action == "skipped":
                step.update(status=STEP_ALREADY_OK, detail=detail)
                return
            if action == "duplicate":
                step.update(status=STEP_SKIPPED, detail=detail)
                next_steps[name] = "collapse duplicate bus hooks manually"
                return
        elif name == "project_registration":
            ref = RepoRef(path=ports.register_path, role=PROJECT_ROLE_APP, install_name=repo_name)
            if ports.projects.exists(options.project_slug):
                ports.projects.add_repo(options.project_slug, ref)
            else:
                ports.projects.create(options.project_slug, [ref])
            detail = f"registered checkout in project {options.project_slug!r}"
        step.update(status=STEP_APPLIED, detail=detail)

    steps = []
    for name in STEP_NAMES:
        step = {"name": name}
        steps.append(step)
        try:
            await apply_step(name, checks.get(name, {}), step)
        except Exception as e:
            step.update(status=STEP_FAILED, detail=str(e))
        if name == FILE_STEPS[-1] and pending_files and land_files is not None:
            try:
                result = await land_files(files, FILES_COMMIT_MESSAGE)
                detail = result["detail"]
                if result.get("url") and result["url"] not in detail:
                    detail = f"{detail}: {result['url']}"
                status = STEP_APPLIED
            except Exception as e:
                detail, status = str(e), STEP_FAILED
            for pending in pending_files:
                pending.update(status=status, detail=detail)

    for step in steps:
        step["detail"] = repo_init.redact_url(step["detail"])

    return {
        "mode": audit["mode"],
        "repo": repo,
        "url": repo_init.redact_url(audit["url"]),
        "clone_url": repo_init.redact_url(audit["clone_url"]),
        "dry_run": not options.apply,
        "steps": steps,
        "defaults_applied": [s["name"] for s in steps if s["status"] == STEP_APPLIED],
        "planned": [s["name"] for s in steps if s["status"] == STEP_PLANNED],
        "failed": [s["name"] for s in steps if s["status"] == STEP_FAILED],
        "webhook": webhook,
        "project_registered": steps[-1]["status"] in (STEP_APPLIED, STEP_ALREADY_OK),
        "next_steps": [
            f"{s['name']}: {repo_init.redact_url(next_steps.get(s['name'], 're-run this step'))}"
            for s in steps if s["status"] in (STEP_FAILED, STEP_SKIPPED, STEP_PLANNED)
        ] + list(repo_init.OPERATOR_NEXT_STEPS),
    }


def _files_commit(root: Path, parent: str, files: dict[str, str], message: str) -> str:
    git = repo_init._git_out
    for identity in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        if repo_init._git(root, "var", identity).returncode != 0:
            raise repo_init.RepoInitError("configure git user.name and user.email to create the defaults commit")
    with TemporaryDirectory(prefix="repo-init-") as tmp:
        index_file = Path(tmp) / "index"
        git(root, "read-tree", parent, index_file=index_file)
        for path, text in files.items():
            blob = git(root, "hash-object", "-w", "--stdin", stdin=text).strip()
            git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", index_file=index_file)
        tree = git(root, "write-tree", index_file=index_file).strip()
    return git(root, "commit-tree", tree, "-p", parent, "-m", message).strip()


def _push_files_commit(root: Path, sha: str, branch: str, repo: str) -> None:
    urls = repo_init._git_out(root, "remote", "get-url", "--push", "--all", "origin").splitlines()
    if len(urls) != 1 or repo_init.parse_github_repo(urls[0]).lower() != repo.lower():
        raise repo_init.RepoInitError(f"origin must have exactly one push URL for {repo}")
    repo_init._git_out(
        root, "push", "--no-verify", "--no-follow-tags", "--recurse-submodules=no",
        "origin", f"{sha}:refs/heads/{branch}",
    )


async def reconcile_repo(
    *,
    remote_url: str,
    local_dir: str,
    github: Any,
    webhook_audit: Callable[[str], Awaitable[dict]],
    webhook_install: Callable[[str], Awaitable[dict]],
    projects: ProjectStore,
    options: ApplyOptions,
    push_commit: Optional[Callable[[Path, str, str], Awaitable[None]]] = None,
) -> dict[str, Any]:
    """Reconcile mode: ``audit_repo`` then :func:`apply_defaults`.

    Raises :class:`developer.repo_init.RepoInitError` for the audit's
    refusals (dirty/nested/partial clone, wrong origin, bad args).
    ``push_commit(root, commit_sha, branch)`` pushes a commit to
    ``refs/heads/<branch>`` on origin (default: ``git push``); tests inject it.
    Returns the apply report plus ``"audit"`` (the audit dict).
    """
    audit = await repo_init.audit_repo(
        remote_url=remote_url, local_dir=local_dir, github=github, webhook_audit=webhook_audit,
        projects=projects, project_slug=options.project_slug, default_branch=options.default_branch,
        template=options.template, install_webhook=options.install_webhook,
        enforce_pr_workflow=options.enforce_pr_workflow, register_project=options.register_project,
        enable_copilot_review=options.enable_copilot_review,
    )
    branch = options.default_branch.strip()
    if branch != options.default_branch:
        options = replace(options, default_branch=branch)
    root, commit, repo = Path(audit["local_dir"]), audit["commit"], audit["repo"]
    ports = ApplyPorts(
        github=github, webhook_install=webhook_install, projects=projects,
        read_head_file=repo_init._HeadTree(root, commit).read, register_path=audit["local_dir"],
    )

    async def land_files(files: dict[str, str], message: str) -> dict:
        sha = await asyncio.to_thread(_files_commit, root, commit, files, message)
        if push_commit is None:
            await asyncio.to_thread(_push_files_commit, root, sha, FILES_BRANCH, repo)
        else:
            await push_commit(root, sha, FILES_BRANCH)
        try:
            pr = await github.create_pr(
                repo, title=message, body="Adds the missing repository default files from repo_init.",
                head=FILES_BRANCH, base=branch, draft=True,
            )
        except Exception as e:
            raise repo_init.RepoInitError(
                f"pushed {FILES_BRANCH}, but could not open the draft PR: {e}"
            ) from e
        return {"detail": "opened a draft PR", "url": pr["html_url"]}

    if any(
        check["name"] in FILE_STEPS and (
            check["status"] == repo_init.STATUS_MISSING
            or (check["name"] == "gitignore" and check["status"] == repo_init.STATUS_DRIFT)
        )
        for check in audit["checks"]
    ):
        try:
            if not audit["default_branch"]:
                raise repo_init.RepoInitError("verify the GitHub default branch before opening a draft PR")
            if FILES_BRANCH in (branch, audit["default_branch"]):
                raise repo_init.RepoInitError(f"{FILES_BRANCH} is reserved for the defaults PR; use a different default branch")
            tracking_ref = f"refs/remotes/origin/{branch}"
            tracking = repo_init._git(root, "show-ref", "--verify", "--hash", tracking_ref)
            if tracking.returncode != 0 or tracking.stdout.strip() != commit:
                raise repo_init.RepoInitError(f"HEAD must match {tracking_ref}; fetch and check out that commit")
            try:
                pr = await github.find_open_pr_for_branch(repo, FILES_BRANCH)
            except Exception as e:
                raise repo_init.RepoInitError(f"could not check for an open defaults PR: {e}") from e
            if pr is not None:
                url = pr["html_url"]
                ports.land_files_next_step = f"merge or close the defaults PR: {url}"
                raise repo_init.RepoInitError(f"defaults PR already open: {url}")
            if options.apply:
                validated_root, validated_commit = repo_init._validate_local_clone(str(root), repo)
                if (validated_root, validated_commit) != (root, commit):
                    raise repo_init.RepoInitError("checkout changed since the audit; re-run the audit")
        except repo_init.RepoInitError as e:
            ports.land_files_reason = str(e)
        else:
            ports.land_files = land_files

    report = await apply_defaults(audit, ports=ports, options=options)
    report["audit"] = audit
    return report
