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

import os
import re
import subprocess
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from developer.github_client import GithubClientError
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


_OWNER = r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))"
_NAME = r"(?P<name>[A-Za-z0-9._-]+?)"
# Whole-string matches only: a GitHub-looking suffix inside some other
# URL must not pass as a github.com remote.
_GITHUB_REMOTE_RES = (
    re.compile(rf"https://(?:[^@/\s]+@)?github\.com/{_OWNER}/{_NAME}(?:\.git)?/?"),
    re.compile(rf"git@github\.com:{_OWNER}/{_NAME}(?:\.git)?"),
    re.compile(rf"ssh://(?:[^@/\s]+@)?github\.com(?::\d+)?/{_OWNER}/{_NAME}(?:\.git)?/?"),
)
_USERINFO_RE = re.compile(r"(?P<scheme>[a-z][a-z0-9+.-]*://)[^@/\s]+@", re.IGNORECASE)


def redact_url(url: str) -> str:
    """Strip userinfo (tokens, passwords) from a URL before echoing it."""
    return _USERINFO_RE.sub(r"\g<scheme>***@", url)


def parse_github_repo(url: str) -> str:
    """Return ``owner/name`` for a github.com HTTPS/SSH remote URL."""
    url = (url or "").strip()
    for pattern in _GITHUB_REMOTE_RES:
        m = pattern.fullmatch(url)
        if m and m.group("name") not in (".", ".."):
            return f"{m.group('owner')}/{m.group('name')}"
    raise RepoInitError(f"{redact_url(url)!r} is not a github.com repository URL")


# ``--no-optional-locks`` + ``GIT_OPTIONAL_LOCKS=0`` keep ``git status``
# from refreshing/writing the index; fsmonitor is disabled so no
# clone-configured hook process runs, and ``GIT_NO_LAZY_FETCH`` stops
# object reads from fetching. Partial clones and content filters are
# refused up front (see :func:`_verify_clean_tree`).
_GIT_PREFIX = ("git", "--no-optional-locks", "-c", "core.fsmonitor=false")


def _git(
    root: Path, *args: str, stdin: Optional[str] = None, index_file: Optional[Path] = None,
) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
    }
    if index_file is not None:
        env["GIT_INDEX_FILE"] = str(index_file)
    try:
        return subprocess.run(
            [*_GIT_PREFIX, *args], cwd=root, env=env, input=stdin,
            capture_output=True, text=True, errors="replace", timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise RepoInitError(f"git {args[0]} failed in {root}: {e}") from e


def _git_out(
    root: Path, *args: str, stdin: Optional[str] = None, index_file: Optional[Path] = None,
) -> str:
    proc = _git(root, *args, stdin=stdin, index_file=index_file)
    if proc.returncode != 0:
        raise RepoInitError(
            f"git {args[0]} failed in {root}: {redact_url(proc.stderr.strip())}"
        )
    return proc.stdout


def _refuse_partial_clone(root: Path) -> None:
    """Refuse partial clones before any object read could lazily fetch.

    Covers legacy ``extensions.partialClone`` plus per-remote promisor
    config (git < 2.45 has no GIT_NO_LAZY_FETCH, so detection is the guard).
    """
    if (
        _git(root, "config", "--get", "extensions.partialClone").returncode == 0
        or _git(
            root, "config", "--get-regexp", r"^remote\..*\.(promisor|partialclonefilter)$",
        ).returncode == 0
    ):
        raise RepoInitError(f"{root} is a partial clone; refusing (object reads could fetch)")


def _verify_clean_tree(root: Path) -> None:
    """Refuse unless ``root`` (and every initialized submodule) matches HEAD.

    Before any ``git status`` runs, refuses trees whose check could run
    helpers, fetch, or be fooled:

    - partial clones: object reads may lazily fetch from the promisor;
    - assume-unchanged / skip-worktree entries: ``git status`` trusts
      those bits, so changed tracked files would pass unnoticed;
    - tracked paths with a configured clean/process filter: ``git status``
      would execute that helper.

    Submodules are verified bottom-up with the same explicit status
    flags first: the status git spawns inside a submodule from the
    parent does not inherit ``--untracked-files=all`` /
    ``--ignore-submodules=none``, so the submodule's own config could
    otherwise hide changes.
    """
    _refuse_partial_clone(root)
    for entry in _git_out(root, "ls-files", "-s", "-z").split("\x00"):
        meta, _, rel = entry.partition("\t")
        if meta.startswith("160000 ") and (root / rel / ".git").exists():
            _verify_clean_tree(root / rel)
    tags = [e[:1] for e in _git_out(root, "ls-files", "-v", "-z").split("\x00") if e]
    if any(t == "S" or t.islower() for t in tags):
        raise RepoInitError(
            f"{root} has assume-unchanged or skip-worktree entries; "
            "cannot verify the tree matches HEAD"
        )
    files = _git_out(root, "ls-files", "-z")
    drivers: set[str] = set()
    if files:
        fields = _git_out(root, "check-attr", "-z", "--stdin", "filter", stdin=files).split("\x00")
        drivers = {v for v in fields[2::3] if v and v not in ("unspecified", "unset", "set")}
    for driver in sorted(drivers):
        pattern = rf"^filter\.{re.escape(driver)}\.(clean|process)$"
        if _git(root, "config", "--get-regexp", pattern).returncode == 0:
            raise RepoInitError(
                f"{root} uses content filter {driver!r}; refusing to run its helper"
            )
    # Explicit flags override clone config (status.showUntrackedFiles=no,
    # submodule ignore settings) that would otherwise hide changes.
    raw = _git_out(
        root, "status", "--porcelain=v1", "-z",
        "--untracked-files=all", "--ignore-submodules=none",
    )
    entries = [e for e in raw.split("\x00") if e]
    if entries:
        # Rename records carry a bare old-path entry; keep it as-is.
        changed = sorted({e[3:] if len(e) > 3 and e[2] == " " else e for e in entries})
        preview = ", ".join(changed[:10]) + (" …" if len(changed) > 10 else "")
        raise RepoInitError(
            f"local tree differs from HEAD in {root} ({len(changed)} path(s): {preview}); "
            "commit or stash before reconciling"
        )


class _HeadTree:
    """Reads regular files from the validated HEAD commit (never the live tree).

    Pinned to the sha captured during validation so a checkout made
    while the audit awaits GitHub/bus cannot change what is inspected.
    """

    def __init__(self, root: Path, commit: str) -> None:
        self.root = root
        self.commit = commit

    def read(self, rel: str) -> Optional[str]:
        """Blob text at the commit, ``None`` when absent; raises RepoInitError on git failure."""
        listing = _git_out(self.root, "ls-tree", "-z", self.commit, "--", rel)
        entry = listing.split("\x00", 1)[0]
        if not entry:
            return None
        meta, _, _path = entry.partition("\t")
        mode, kind, sha = (meta.split() + ["", "", ""])[:3]
        # Symlinks (120000), submodules (160000) and trees don't count.
        if kind != "blob" or mode not in ("100644", "100755"):
            return None
        return _git_out(self.root, "cat-file", "blob", sha)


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


def _registered_origin(path: Path) -> Optional[str]:
    """``owner/name`` of a registered checkout's origin; ``None`` if unverifiable here.

    Returns ``""`` for a readable checkout whose origin is not a
    github.com URL, so it never matches.
    """
    try:
        if not (path / ".git").exists():
            return None
        proc = _git(path, "remote", "get-url", "origin")
    except (OSError, RepoInitError):
        return None
    if proc.returncode != 0:
        return ""
    try:
        return parse_github_repo(proc.stdout)
    except RepoInitError:
        return ""


def _project_match(project: Project, repo: str, local_dir: Path) -> str:
    """Return how ``repo`` matched a project entry, or ``""`` for no match.

    A same-named entry only counts when its checkout's origin is the
    same repo. Same-named entries whose checkout is not readable from
    this host (fleet paths live under another user) yield
    ``"unverified:<paths>"`` so the caller can report ``unknown``.
    """
    name = repo.split("/", 1)[1].lower()
    unverified: list[str] = []
    for ref in project.repos:
        path = Path(ref.path).expanduser()
        try:
            if path.resolve() == local_dir:
                return f"checkout path {ref.path}"
        except OSError:
            pass
        if (ref.install_name or "").lower() != name and path.name.lower() != name:
            continue
        origin = _registered_origin(path)
        if origin is None:
            unverified.append(ref.path)
        elif origin.lower() == repo.lower():
            return f"origin of {ref.path}"
    if unverified:
        return f"unverified:{', '.join(unverified)}"
    return ""


def _validate_local_clone(local_dir: str, repo: str) -> tuple[Path, str]:
    """Refuse anything but a clean clone of ``repo`` rooted at ``local_dir``.

    Returns the resolved root and the HEAD commit sha that was verified.
    """
    if not local_dir:
        raise RepoInitError("local_dir is required in reconcile mode")
    path = Path(local_dir)
    if not path.is_absolute():
        raise RepoInitError(f"local_dir must be an absolute path, got {local_dir!r}")
    if not path.is_dir():
        raise RepoInitError(f"local_dir {local_dir!r} does not exist")
    root = path.resolve()
    top = _git(root, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        if "dubious ownership" in top.stderr:
            raise RepoInitError(
                f"git refuses {local_dir!r}: owned by another user (dubious ownership); "
                "run the audit as the clone owner or have the operator add it to safe.directory"
            )
        raise RepoInitError(f"local_dir {local_dir!r} is not a git working tree")
    if Path(top.stdout.strip()).resolve() != root:
        raise RepoInitError(
            f"local_dir {local_dir!r} is not the worktree root ({top.stdout.strip()})"
        )
    # ``remote get-url`` resolves insteadOf rewrites and returns the
    # effective (first) fetch URL, unlike ``config --get``.
    origin = _git(root, "remote", "get-url", "origin")
    if origin.returncode != 0 or not origin.stdout.strip():
        raise RepoInitError(f"local_dir {local_dir!r} has no origin remote")
    origin_repo = parse_github_repo(origin.stdout)
    if origin_repo.lower() != repo.lower():
        raise RepoInitError(
            f"local_dir origin is {origin_repo}, not {repo}; refusing to audit a different repo"
        )
    _refuse_partial_clone(root)  # before HEAD^{commit} peels an object
    head = _git(root, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    if head.returncode != 0 or not head.stdout.strip():
        raise RepoInitError(
            f"local_dir {local_dir!r} has no HEAD commit; cannot audit against HEAD"
        )
    commit = head.stdout.strip()
    _verify_clean_tree(root)
    if _git_out(root, "rev-parse", "--verify", "HEAD^{commit}").strip() != commit:
        raise RepoInitError(f"HEAD moved during validation of {local_dir!r}; re-run the audit")
    return root, commit


async def _check_remote_settings(github: Any, repo: str, default_branch: str) -> tuple[list[dict], dict]:
    try:
        data = await github.get_repo(repo)
    except GithubClientError as e:
        data, err = None, f"repo lookup failed: {e}"
    else:
        err = "unexpected repo response"
    if not isinstance(data, dict) or not data:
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
        # Only GitHub's explicit "Branch not protected" answer maps to
        # None; other 404s surface as GithubClientError → unknown above.
        return _check("branch_protection", STATUS_MISSING, f"{branch} is not protected", fix)
    if not isinstance(prot, dict):
        return _check("branch_protection", STATUS_UNKNOWN, "unexpected protection response")
    problems = []
    if not prot.get("required_pull_request_reviews"):
        problems.append("PR before merge not required")
    force = prot.get("allow_force_pushes")
    if not isinstance(force, dict) or force.get("enabled", False):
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
    orphans = _as_list(resp.get("orphans"))
    suffix = f"; {len(orphans)} orphan hook(s)" if orphans else ""
    if kind == "ok":
        return _check("webhook", STATUS_OK, f"hook_id={resp.get('hook_id')}{suffix}")
    if kind == "missing":
        return _check("webhook", STATUS_MISSING, f"no canonical bus hook{suffix}", fix)
    if kind == "drift":
        fields = ",".join(str(f) for f in _as_list(resp.get("drift_fields")))
        return _check("webhook", STATUS_DRIFT, f"drift: {fields}{suffix}", fix)
    if kind == "duplicate":
        ids = ",".join(str(i) for i in _as_list(resp.get("duplicate_ids")))
        return _check(
            "webhook", STATUS_DRIFT, f"duplicate hooks: {ids}{suffix}",
            "collapse duplicate bus hooks manually",
        )
    return _check("webhook", STATUS_UNKNOWN, f"unrecognized audit kind {kind!r}")


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _check_project(projects: ProjectStore, slug: str, repo: str, local_dir: Path) -> dict:
    fix = f"register {repo} under project {slug!r}"
    try:
        project = projects.get(slug)
    except ValueError as e:
        raise RepoInitError(f"invalid project_slug: {e}") from e
    except Exception as e:  # noqa: BLE001 — store I/O fault; report as unreadable
        return _check("project_registration", STATUS_UNKNOWN, f"project store read failed: {e}")
    if project is None:
        return _check("project_registration", STATUS_MISSING, f"project {slug!r} not registered", fix)
    how = _project_match(project, repo, local_dir)
    if how.startswith("unverified:"):
        return _check(
            "project_registration", STATUS_UNKNOWN,
            f"same-named entry in project {slug!r} not verifiable here: {how.split(':', 1)[1]}",
        )
    if how:
        return _check("project_registration", STATUS_OK, f"listed in project {slug!r} by {how}")
    return _check("project_registration", STATUS_MISSING, f"not listed in project {slug!r}", fix)


def _check_codeowners(tree: _HeadTree) -> dict:
    fix = f"add `* {COPILOT_OWNER}` to .github/CODEOWNERS"
    for rel in CODEOWNERS_PATHS:
        try:
            text = tree.read(rel)
        except RepoInitError as e:
            return _check("codeowners_copilot", STATUS_UNKNOWN, f"read {rel} failed: {e}")
        if text is None:
            continue
        if _codeowners_names_copilot(text):
            return _check("codeowners_copilot", STATUS_OK, f"{rel} names {COPILOT_OWNER}")
        return _check(
            "codeowners_copilot", STATUS_DRIFT, f"{rel} does not name {COPILOT_OWNER}", fix,
        )
    return _check("codeowners_copilot", STATUS_MISSING, "no CODEOWNERS file at HEAD", fix)


def _check_initial_files(tree: _HeadTree, template: str) -> list[dict]:
    checks = []
    try:
        readme = tree.read("README.md")
    except RepoInitError as e:
        checks.append(_check("readme", STATUS_UNKNOWN, f"read README.md failed: {e}"))
    else:
        if readme is not None:
            checks.append(_check("readme", STATUS_OK, "README.md present"))
        else:
            checks.append(_check("readme", STATUS_MISSING, "README.md absent at HEAD", "add a README.md"))

    required = TEMPLATE_GITIGNORE[template]
    if not required:
        checks.append(_check("gitignore", STATUS_SKIPPED, f"template {template!r} requires no entries"))
        return checks
    try:
        text = tree.read(".gitignore")
    except RepoInitError as e:
        checks.append(_check("gitignore", STATUS_UNKNOWN, f"read .gitignore failed: {e}"))
        return checks
    if text is None:
        checks.append(_check(
            "gitignore", STATUS_MISSING, ".gitignore absent at HEAD",
            f"add .gitignore with {', '.join(required)}",
        ))
        return checks
    entries = _gitignore_entries(text)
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
    repo = parse_github_repo(remote_url)
    root, commit = _validate_local_clone(local_dir, repo)
    tree = _HeadTree(root, commit)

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
        checks.append(_check_project(projects, project_slug, repo, root))
    else:
        checks.append(_check("project_registration", STATUS_SKIPPED, "register_project=false"))
    if enable_copilot_review:
        checks.append(_check_codeowners(tree))
    else:
        checks.append(_check("codeowners_copilot", STATUS_SKIPPED, "enable_copilot_review=false"))
    checks.extend(_check_initial_files(tree, template))

    missing = [c["name"] for c in checks if c["status"] in (STATUS_MISSING, STATUS_DRIFT)]
    unknown = [c["name"] for c in checks if c["status"] == STATUS_UNKNOWN]
    next_steps = [f"{c['name']}: {c['fix']}" for c in checks if c["name"] in missing and c.get("fix")]
    next_steps.extend(f"{name}: re-run with a token/bus that can read it" for name in unknown)
    next_steps.extend(OPERATOR_NEXT_STEPS)

    return {
        "mode": "reconcile",
        "read_only": True,
        "repo": repo,
        "default_branch": str(repo_data.get("default_branch") or ""),
        "url": str(repo_data.get("html_url") or f"https://github.com/{repo}"),
        "clone_url": str(repo_data.get("clone_url") or f"https://github.com/{repo}.git"),
        "local_dir": str(root),
        "commit": commit,
        "clean": not missing and not unknown,
        "checks": checks,
        "missing": missing,
        "unknown": unknown,
        "defaults_applied": [],
        "next_steps": next_steps,
    }
