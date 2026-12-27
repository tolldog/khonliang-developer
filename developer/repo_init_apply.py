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
  Some drifts are never auto-fixed and report ``skipped`` with a manual
  next step (existing CODEOWNERS lacking @copilot, duplicate bus hooks).

Every step runs in its own ``try``; a failed step never stops or hides
the later ones, and nothing that landed is rolled back.

Nothing in this module writes unless ``options.apply`` is true.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from developer.project_store import ProjectStore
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
    ``land_files`` is ``None`` when files cannot be written (file steps that
    need a write then report ``skipped`` with ``land_files_reason``).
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
          "next_steps": [str],                        # failed/skipped fixes + operator steps
        }
    """
    raise NotImplementedError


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
    raise NotImplementedError
