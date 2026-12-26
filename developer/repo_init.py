"""Read-only reconcile audit for khonliang-* repos (fr_khonliang-developer_e1666c62).

First slice of ``developer.repo_init``: compares an existing GitHub repo
plus its local clone against the canonical khonliang repo defaults and
reports, per default, whether it is present, missing, drifted, skipped
or unknown. Nothing is mutated: no GitHub writes, no webhook install, no
project-store writes, no commits. The mutating bootstrap/apply paths
compose this audit later, so its check names are the vocabulary
``defaults_applied`` will use.

Collaborators are injected so tests run fully mocked:

- ``github``: object with ``get_repo(repo)`` and
  ``get_branch_protection(repo, branch)`` (see :class:`GithubClient`).
- ``webhook_audit``: async callable ``(repo) -> dict`` returning the bus
  ``/v1/webhooks/manage/audit`` envelope (fr_khonliang-bus_e3b15e88).
- ``projects``: :class:`ProjectStore`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Awaitable, Callable

from developer.git_client import GitClient, GitClientError
from developer.github_client import GithubClientError
from developer.pr_review_loop import PrReviewLoopError, parse_owner_repo_from_origin
from developer.project_store import Project, ProjectStore

STATUS_OK = "ok"
STATUS_MISSING = "missing"
STATUS_DRIFT = "drift"
STATUS_SKIPPED = "skipped"
STATUS_UNKNOWN = "unknown"

TEMPLATES = ("python", "docs", "go", "empty")

# .gitignore entries each template must carry. Only the python set is
# canonical today (FR "Default settings" #2); the others require none.
TEMPLATE_GITIGNORE: dict[str, tuple[str, ...]] = {
    "python": ("__pycache__/", ".venv/", "*.pyc", "dist/", ".pytest_cache/"),
    "docs": (),
    "go": (),
    "empty": (),
}

# GitHub's CODEOWNERS lookup locations, in its precedence order.
CODEOWNERS_PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
COPILOT_OWNER = "@copilot"

OPERATOR_NEXT_STEPS = (
    "LICENSE: operator decision (repo_init never adds one)",
    "CI workflow: operator decision",
)


class RepoInitError(ValueError):
    """Audit refused: bad arguments or a local clone it must not inspect."""


def _check(name: str, status: str, detail: str, fix: str = "") -> dict[str, str]:
    out = {"name": name, "status": status, "detail": detail}
    if fix:
        out["fix"] = fix
    return out


def _gitignore_entries(text: str) -> set[str]:
    entries = set()
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            entries.add(line)
    return entries


def _gitignore_has(entries: set[str], pattern: str) -> bool:
    # "__pycache__/" is satisfied by "__pycache__" and "/__pycache__/"
    # spellings too; keep the comparison tolerant of those variants.
    bare = pattern.strip("/")
    return any(e.strip("/") == bare for e in entries)


def _codeowners_names_copilot(text: str) -> bool:
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        owners = line.split()[1:]
        if any(o.lower() == COPILOT_OWNER for o in owners):
            return True
    return False


def _project_has_repo(project: Project, repo_name: str, local_dir: Path) -> bool:
    name = repo_name.lower()
    for ref in project.repos:
        if ref.install_name and ref.install_name.lower() == name:
            return True
        path = Path(ref.path).expanduser()
        if path.name.lower() == name:
            return True
        try:
            if path.resolve() == local_dir:
                return True
        except OSError:
            continue
    return False


def _validate_local_clone(local_dir: str, repo: str) -> Path:
    """Resolve ``local_dir`` and refuse anything but a clean clone of ``repo``."""
    if not local_dir:
        raise RepoInitError("local_dir is required in reconcile mode")
    path = Path(local_dir)
    if not path.is_absolute():
        raise RepoInitError(f"local_dir must be an absolute path, got {local_dir!r}")
    if not path.is_dir():
        raise RepoInitError(f"local_dir {local_dir!r} does not exist")
    git = GitClient(path)
    try:
        origin = git.origin_url()
        status = git.status()
    except GitClientError as e:
        raise RepoInitError(f"local_dir {local_dir!r} is not a usable git clone: {e}") from e
    if not origin:
        raise RepoInitError(f"local_dir {local_dir!r} has no origin remote")
    try:
        origin_repo = parse_owner_repo_from_origin(origin)
    except PrReviewLoopError as e:
        raise RepoInitError(str(e)) from e
    if origin_repo.lower() != repo.lower():
        raise RepoInitError(
            f"local_dir origin is {origin_repo}, not {repo}; refusing to audit a different repo"
        )
    if status.is_dirty:
        changed = sorted({*status.staged, *status.modified, *status.deleted, *status.untracked})
        preview = ", ".join(changed[:10]) + (" …" if len(changed) > 10 else "")
        raise RepoInitError(
            f"local tree differs from HEAD ({len(changed)} path(s): {preview}); "
            "commit or stash before reconciling"
        )
    return path.resolve()


async def _check_remote_settings(github: Any, repo: str, default_branch: str) -> tuple[list[dict], dict]:
    try:
        data = await github.get_repo(repo)
    except GithubClientError as e:
        err = f"repo lookup failed: {e}"
        return [
            _check("default_branch", STATUS_UNKNOWN, err),
            _check("merge_settings", STATUS_UNKNOWN, err),
        ], {}

    checks = []
    actual_branch = str(data.get("default_branch") or "")
    if actual_branch == default_branch:
        checks.append(_check("default_branch", STATUS_OK, actual_branch))
    else:
        checks.append(_check(
            "default_branch", STATUS_DRIFT,
            f"default branch is {actual_branch or '?'}, expected {default_branch}",
            f"set the repo default branch to {default_branch}",
        ))

    wanted = {"allow_squash_merge": True, "allow_merge_commit": False, "allow_rebase_merge": False}
    absent = [k for k in wanted if k not in data]
    if absent:
        checks.append(_check(
            "merge_settings", STATUS_UNKNOWN,
            f"token cannot read {', '.join(absent)} (needs push/admin access)",
        ))
    else:
        wrong = [f"{k}={data[k]}" for k, v in wanted.items() if bool(data[k]) is not v]
        if wrong:
            checks.append(_check(
                "merge_settings", STATUS_DRIFT, "; ".join(wrong),
                "allow squash merges only (disable merge commits and rebase merges)",
            ))
        else:
            checks.append(_check("merge_settings", STATUS_OK, "squash-only"))
    return checks, data


async def _check_branch_protection(github: Any, repo: str, branch: str) -> dict:
    fix = f"protect {branch}: require a PR before merging, disallow force-push"
    try:
        prot = await github.get_branch_protection(repo, branch)
    except GithubClientError as e:
        return _check("branch_protection", STATUS_UNKNOWN, f"protection lookup failed: {e}")
    if prot is None:
        return _check(
            "branch_protection", STATUS_MISSING,
            f"{branch} is not protected (or the token cannot read protection)", fix,
        )
    problems = []
    if not prot.get("required_pull_request_reviews"):
        problems.append("PR before merge not required")
    if (prot.get("allow_force_pushes") or {}).get("enabled", False):
        problems.append("force-push allowed")
    if problems:
        return _check("branch_protection", STATUS_DRIFT, "; ".join(problems), fix)
    return _check("branch_protection", STATUS_OK, f"{branch}: PR required, no force-push")


async def _check_webhook(webhook_audit: Callable[[str], Awaitable[dict]], repo: str) -> dict:
    fix = f"bus_webhook_install {repo}"
    try:
        resp = await webhook_audit(repo)
    except Exception as e:  # noqa: BLE001 — bus transport fault; report, don't fail the audit
        return _check("webhook", STATUS_UNKNOWN, f"bus webhook audit failed: {e}")
    if not isinstance(resp, dict):
        return _check("webhook", STATUS_UNKNOWN, f"unexpected bus response: {resp!r}")
    problem = resp.get("detail") or resp.get("error")
    if problem:
        return _check("webhook", STATUS_UNKNOWN, f"bus webhook audit: {problem}")
    kind = str(resp.get("kind") or "")
    orphans = resp.get("orphans") or []
    suffix = f"; {len(orphans)} orphan hook(s)" if orphans else ""
    if kind == "ok":
        return _check("webhook", STATUS_OK, f"hook_id={resp.get('hook_id')}{suffix}")
    if kind == "missing":
        return _check("webhook", STATUS_MISSING, f"no canonical bus hook{suffix}", fix)
    if kind == "drift":
        fields = ",".join(resp.get("drift_fields") or [])
        return _check("webhook", STATUS_DRIFT, f"drift: {fields}{suffix}", fix)
    if kind == "duplicate":
        ids = ",".join(str(i) for i in resp.get("duplicate_ids") or [])
        return _check(
            "webhook", STATUS_DRIFT, f"duplicate hooks: {ids}{suffix}",
            "collapse duplicate bus hooks manually",
        )
    return _check("webhook", STATUS_UNKNOWN, f"unrecognized audit kind {kind!r}")


def _check_project(projects: ProjectStore, slug: str, repo_name: str, local_dir: Path) -> dict:
    fix = f"register {repo_name} under project {slug!r}"
    try:
        project = projects.get(slug)
    except ValueError as e:
        raise RepoInitError(f"invalid project_slug: {e}") from e
    if project is None:
        return _check("project_registration", STATUS_MISSING, f"project {slug!r} not registered", fix)
    if _project_has_repo(project, repo_name, local_dir):
        return _check("project_registration", STATUS_OK, f"listed in project {slug!r}")
    return _check("project_registration", STATUS_MISSING, f"not listed in project {slug!r}", fix)


def _check_codeowners(root: Path) -> dict:
    fix = f"add `* {COPILOT_OWNER}` to .github/CODEOWNERS"
    for rel in CODEOWNERS_PATHS:
        path = root / rel
        if path.is_file():
            if _codeowners_names_copilot(path.read_text(errors="replace")):
                return _check("codeowners_copilot", STATUS_OK, f"{rel} names {COPILOT_OWNER}")
            return _check(
                "codeowners_copilot", STATUS_DRIFT, f"{rel} does not name {COPILOT_OWNER}", fix,
            )
    return _check("codeowners_copilot", STATUS_MISSING, "no CODEOWNERS file", fix)


def _check_initial_files(root: Path, template: str) -> list[dict]:
    checks = []
    if (root / "README.md").is_file():
        checks.append(_check("readme", STATUS_OK, "README.md present"))
    else:
        checks.append(_check("readme", STATUS_MISSING, "README.md absent", "add a README.md"))

    required = TEMPLATE_GITIGNORE[template]
    if not required:
        checks.append(_check("gitignore", STATUS_SKIPPED, f"template {template!r} requires no entries"))
        return checks
    gitignore = root / ".gitignore"
    if not gitignore.is_file():
        checks.append(_check(
            "gitignore", STATUS_MISSING, ".gitignore absent",
            f"add .gitignore with {', '.join(required)}",
        ))
        return checks
    entries = _gitignore_entries(gitignore.read_text(errors="replace"))
    lacking = [p for p in required if not _gitignore_has(entries, p)]
    if lacking:
        checks.append(_check(
            "gitignore", STATUS_DRIFT, f"missing entries: {', '.join(lacking)}",
            f"append {', '.join(lacking)} to .gitignore",
        ))
    else:
        checks.append(_check("gitignore", STATUS_OK, f"{template} entries present"))
    return checks


async def audit_repo(
    *,
    remote_url: str,
    local_dir: str,
    github: Any,
    webhook_audit: Callable[[str], Awaitable[dict]],
    projects: ProjectStore,
    project_slug: str = "khonliang",
    default_branch: str = "main",
    template: str = "python",
    install_webhook: bool = True,
    enforce_pr_workflow: bool = True,
    register_project: bool = True,
    enable_copilot_review: bool = True,
) -> dict[str, Any]:
    """Audit ``remote_url`` + its clone at ``local_dir`` against the defaults.

    Raises :class:`RepoInitError` before any remote call when the clone
    is missing, points at a different repo, or differs from HEAD.
    Per-check lookup failures surface as ``unknown`` rather than raising,
    so one unreadable setting does not hide the rest of the report.
    """
    if template not in TEMPLATES:
        raise RepoInitError(f"template {template!r} not in {list(TEMPLATES)}")
    default_branch = (default_branch or "").strip()
    if not default_branch:
        raise RepoInitError("default_branch must be non-empty")
    try:
        repo = parse_owner_repo_from_origin(remote_url)
    except PrReviewLoopError as e:
        raise RepoInitError(f"remote_url: {e}") from e
    root = _validate_local_clone(local_dir, repo)
    repo_name = repo.split("/", 1)[1]

    checks, repo_data = await _check_remote_settings(github, repo, default_branch)
    if enforce_pr_workflow:
        checks.append(await _check_branch_protection(github, repo, default_branch))
    else:
        checks.append(_check("branch_protection", STATUS_SKIPPED, "enforce_pr_workflow=false"))
    if install_webhook:
        checks.append(await _check_webhook(webhook_audit, repo))
    else:
        checks.append(_check("webhook", STATUS_SKIPPED, "install_webhook=false"))
    if register_project:
        checks.append(_check_project(projects, project_slug, repo_name, root))
    else:
        checks.append(_check("project_registration", STATUS_SKIPPED, "register_project=false"))
    if enable_copilot_review:
        checks.append(_check_codeowners(root))
    else:
        checks.append(_check("codeowners_copilot", STATUS_SKIPPED, "enable_copilot_review=false"))
    checks.extend(_check_initial_files(root, template))

    missing = [c["name"] for c in checks if c["status"] in (STATUS_MISSING, STATUS_DRIFT)]
    unknown = [c["name"] for c in checks if c["status"] == STATUS_UNKNOWN]
    next_steps = [f"{c['name']}: {c['fix']}" for c in checks if c["name"] in missing and c.get("fix")]
    next_steps.extend(f"{name}: re-run with a token/bus that can read it" for name in unknown)
    next_steps.extend(OPERATOR_NEXT_STEPS)

    return {
        "mode": "reconcile",
        "read_only": True,
        "repo": repo,
        "url": str(repo_data.get("html_url") or f"https://github.com/{repo}"),
        "clone_url": str(repo_data.get("clone_url") or f"https://github.com/{repo}.git"),
        "local_dir": str(root),
        "clean": not missing and not unknown,
        "checks": checks,
        "missing": missing,
        "unknown": unknown,
        "defaults_applied": [],
        "next_steps": next_steps,
    }
