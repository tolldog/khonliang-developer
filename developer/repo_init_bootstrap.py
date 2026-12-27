"""Bootstrap mode for repo_init (fr_khonliang-developer_e1666c62).

``bootstrap_repo(name=...)`` validates the name, refuses an existing repo
(use reconcile mode), creates it, then hands an audit-shaped result to
:func:`developer.repo_init_apply.apply_defaults`. ``options.apply=False``
(the default) only plans; nothing is created or written.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from developer.github_client import GithubClientError, GithubNotFoundError
from developer.project_store import ProjectStore
from developer.repo_init import (
    STATUS_DRIFT,
    STATUS_MISSING,
    STATUS_OK,
    STATUS_SKIPPED,
    TEMPLATE_GITIGNORE,
    TEMPLATES,
    RepoInitError,
    _check,
    redact_url,
)
from developer.repo_init_apply import ApplyOptions, ApplyPorts, apply_defaults
from developer.repo_init_apply import (
    SQUASH_ONLY,
    STEP_APPLIED,
    STEP_FAILED,
    STEP_NAMES,
    STEP_PLANNED,
    STEP_SKIPPED,
)

DEFAULT_OWNER = "tolldog"
VISIBILITIES = ("public", "private", "internal")


def validate_name(name: str) -> str:
    """Return ``owner/name`` for ``name`` (``DEFAULT_OWNER/`` prefix optional).

    Raises :class:`developer.repo_init.RepoInitError` for an empty name, a
    name GitHub would reject, or an owner other than :data:`DEFAULT_OWNER`.
    """
    name = name.strip()
    if re.match(r"(?:[a-z][a-z0-9+.-]*:|[^/\s]+@[^/\s]+:|//|(?:www\.)?github\.com/)", name, re.I):
        raise RepoInitError("repository URLs require reconcile mode (remote_url + local_dir)")
    if "/" in name:
        owner, _, name = name.partition("/")
        if owner.casefold() != DEFAULT_OWNER.casefold():
            raise RepoInitError(f"repository owner must be {DEFAULT_OWNER!r}")
    if (
        not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", name)
        or name in (".", "..")
        or name.lower().endswith(".git")
    ):
        raise RepoInitError("invalid GitHub repository name")
    return f"{DEFAULT_OWNER}/{name}"


def _clone_path(local_dir: str) -> Optional[Path]:
    if not local_dir:
        return None
    path = Path(local_dir)
    if not path.is_absolute():
        raise RepoInitError("local_dir must be absolute")
    try:
        path.lstat()
        empty = path.is_dir() and next(path.iterdir(), None) is None
    except FileNotFoundError:
        return path
    except (OSError, ValueError) as e:
        raise RepoInitError(f"cannot inspect local_dir: {e}") from e
    if not empty:
        raise RepoInitError("local_dir must be absent or an empty directory")
    return path


async def _git_clone(clone_url: str, path: Path) -> None:
    proc = await asyncio.create_subprocess_exec(
        "git", "clone", "--", clone_url, str(path),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode:
        detail = stderr.decode(errors="replace").strip()
        raise RepoInitError(f"git clone failed (exit {proc.returncode}): {detail}")


def _bootstrap_checks(data: dict, options: ApplyOptions, local_dir: str) -> list[dict]:
    def pending(name: str, enabled: bool, detail: str, fix: str, skipped: str) -> dict:
        if enabled:
            return _check(name, STATUS_MISSING, detail, fix)
        return _check(name, STATUS_SKIPPED, skipped)

    actual_branch = data.get("default_branch")
    default_branch = options.default_branch
    branch_check = (
        _check(
            "default_branch", STATUS_DRIFT, f"default branch is {actual_branch}, expected {default_branch}",
            f"set the repo default branch to {default_branch}",
        )
        if actual_branch and actual_branch != default_branch
        else _check("default_branch", STATUS_OK, f"first contents commit creates {default_branch}")
    )
    squash_only = all(data.get(key) is expected for key, expected in SQUASH_ONLY.items())
    merge_check = (
        _check("merge_settings", STATUS_OK, "squash-only merges enabled")
        if squash_only
        else _check("merge_settings", STATUS_DRIFT, "merge policy is not squash-only", "enable squash-only merges")
    )
    return [
        _check("readme", STATUS_MISSING, "README.md absent", "add a README.md"),
        pending(
            "gitignore", bool(TEMPLATE_GITIGNORE[options.template]), ".gitignore absent",
            "add template .gitignore entries", f"template {options.template!r} requires no entries",
        ),
        pending(
            "codeowners_copilot", options.enable_copilot_review, "CODEOWNERS absent",
            "add `* @copilot` to .github/CODEOWNERS", "enable_copilot_review=false",
        ),
        branch_check,
        merge_check,
        pending(
            "branch_protection", options.enforce_pr_workflow, "branch not yet protected",
            f"protect {options.default_branch}: require a PR, disallow force-push",
            "enforce_pr_workflow=false",
        ),
        pending(
            "webhook", options.install_webhook, "no canonical bus hook",
            "install the bus webhook", "install_webhook=false",
        ),
        pending(
            "project_registration", options.register_project and bool(local_dir),
            f"not listed in project {options.project_slug!r}", "register the checkout",
            "local_dir not provided" if options.register_project else "register_project=false",
        ),
    ]


async def bootstrap_repo(
    *,
    name: str,
    github: Any,
    webhook_install: Callable[[str], Awaitable[dict]],
    projects: ProjectStore,
    options: ApplyOptions,
    visibility: str = "public",
    local_dir: str = "",
    clone: Optional[Callable[[str, Path], Awaitable[None]]] = None,
) -> dict[str, Any]:
    """Bootstrap mode; returns the apply report with ``mode="bootstrap"``.

    ``local_dir`` (optional, absolute, absent or empty dir) is where the new
    repo is cloned after applying defaults, including project registration
    if enabled. Without it ``project_registration`` reports ``skipped``.
    ``clone(clone_url, path)`` defaults to ``git clone``; tests inject it.
    """
    repo = validate_name(name)
    if visibility not in VISIBILITIES:
        raise RepoInitError(f"visibility {visibility!r} not in {list(VISIBILITIES)}")
    if options.template not in TEMPLATES:
        raise RepoInitError(f"template {options.template!r} not in {list(TEMPLATES)}")
    if not (options.default_branch or "").strip():
        raise RepoInitError("default_branch must be non-empty")
    path = _clone_path(local_dir)

    try:
        await github.get_repo(repo)
    except GithubNotFoundError:
        pass
    except GithubClientError as e:
        raise RepoInitError(f"could not verify repository availability: {redact_url(str(e))}") from e
    else:
        raise RepoInitError(f"{repo} already exists; use reconcile mode (remote_url + local_dir)")

    url = f"https://github.com/{repo}"
    clone_url = f"{url}.git"
    create_step = _check("create_repo", STEP_PLANNED, f"create empty {visibility} repository {repo}")
    data = SQUASH_ONLY
    if options.apply:
        owner, _, repo_name = repo.partition("/")
        try:
            data = await github.create_repo(
                owner, repo_name, description=options.description, visibility=visibility, **SQUASH_ONLY,
            )
        except Exception as e:
            return {
                "mode": "bootstrap",
                "repo": repo,
                "url": url,
                "clone_url": clone_url,
                "dry_run": False,
                "steps": [
                    _check("create_repo", STEP_FAILED, redact_url(str(e))),
                    *(_check(step, STEP_SKIPPED, "repo not created") for step in STEP_NAMES),
                ],
                "defaults_applied": [],
                "planned": [],
                "failed": ["create_repo"],
                "webhook": None,
                "project_registered": False,
                "next_steps": ["Resolve the repository creation error before retrying bootstrap."],
            }
        url = redact_url(data.get("html_url") or url)
        clone_url = data.get("clone_url") or clone_url
        create_step = _check("create_repo", STEP_APPLIED, f"created {visibility} repository {repo}")

    async def land_files(files: dict[str, str], message: str) -> dict:
        # apply_defaults preserves initial_files order, so README creates the branch.
        for rel, content in files.items():
            await github.put_file(repo, rel, content, message=message, branch=options.default_branch)
        return {"detail": f"created initial files on {options.default_branch}"}

    report = await apply_defaults(
        {
            "mode": "bootstrap",
            "repo": repo,
            "url": url,
            "clone_url": redact_url(clone_url),
            "local_dir": local_dir,
            "checks": _bootstrap_checks(data, options, local_dir),
        },
        ports=ApplyPorts(
            github=github, webhook_install=webhook_install, projects=projects,
            land_files=land_files, read_head_file=None, register_path=local_dir,
        ),
        options=options,
    )
    report["mode"] = "bootstrap"
    report["steps"].insert(0, create_step)
    report["defaults_applied" if options.apply else "planned"].insert(0, "create_repo")
    if options.apply and path is not None:
        try:
            await (clone or _git_clone)(clone_url, path)
        except Exception as e:
            clone_instruction = f"Clone {repo} manually into {path}."
            for step in report["steps"]:
                if step["name"] == "project_registration" and step["status"] == STEP_APPLIED:
                    step.update(
                        status=STEP_FAILED,
                        detail=f"Path was registered, but the clone failed. {clone_instruction}",
                    )
                    report["failed"].append("project_registration")
                    report["defaults_applied"].remove("project_registration")
                    report["project_registered"] = False
                    clone_instruction = f"project_registration: {clone_instruction} The path is already registered."
                    break
            report["steps"].append(_check("clone", STEP_FAILED, redact_url(str(e))))
            report["failed"].append("clone")
            report["next_steps"].append(clone_instruction)
        else:
            report["steps"].append(_check("clone", STEP_APPLIED, f"cloned into {path}"))
            report["defaults_applied"].append("clone")
    return report
