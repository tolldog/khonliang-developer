"""Tests for the read-only repo_init reconcile audit (fr_khonliang-developer_e1666c62).

GitHub, the bus webhook route, and the project store are all injected;
the fakes expose read methods only, so any accidental mutation path
would fail loudly with AttributeError.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest
from khonliang.knowledge.store import KnowledgeStore
from khonliang_bus.testing import AgentTestHarness

from developer.agent import DeveloperAgent
from developer.github_client import GithubClient, GithubClientError, GithubNotFoundError
from developer.project_store import ProjectStore
from developer.repo_init import RepoInitError, audit_repo

REMOTE = "https://github.com/tolldog/khonliang-foo"
PY_GITIGNORE = "__pycache__/\n.venv/\n*.pyc\ndist/\n.pytest_cache/\n"


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout


def _make_clone(root: Path, files: dict[str, str], origin: str = REMOTE + ".git",
                commit: bool = True) -> Path:
    root.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=root)
    _git("config", "user.email", "t@example.com", cwd=root)
    _git("config", "user.name", "t", cwd=root)
    _git("remote", "add", "origin", origin, cwd=root)
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    if commit:
        _git("add", "-A", cwd=root)
        _git("commit", "-q", "--allow-empty", "-m", "init", cwd=root)
    return root


COMPLIANT_FILES = {
    "README.md": "# khonliang-foo\n",
    ".gitignore": PY_GITIGNORE,
    ".github/CODEOWNERS": "# owners\n* @copilot\n",
}

COMPLIANT_REPO = {
    "html_url": REMOTE,
    "clone_url": REMOTE + ".git",
    "default_branch": "main",
    "allow_squash_merge": True,
    "allow_merge_commit": False,
    "allow_rebase_merge": False,
    "permissions": {"admin": True, "push": True, "pull": True},
}

COMPLIANT_PROTECTION = {
    "required_pull_request_reviews": {"required_approving_review_count": 0},
    "allow_force_pushes": {"enabled": False},
}


class FakeGithub:
    """Read-only stand-in for GithubClient."""

    def __init__(self, repo=None, protection=None, repo_error=None):
        self.repo = dict(COMPLIANT_REPO if repo is None else repo)
        self.protection = protection
        self.repo_error = repo_error
        self.calls: list[tuple] = []

    async def get_repo(self, repo):
        self.calls.append(("get_repo", repo))
        if self.repo_error:
            raise self.repo_error
        return self.repo

    async def get_branch_protection(self, repo, branch):
        self.calls.append(("get_branch_protection", repo, branch))
        return self.protection


def _webhook(resp):
    calls: list[str] = []

    async def audit(repo):
        calls.append(repo)
        return resp

    audit.calls = calls
    return audit


@pytest.fixture
def projects(tmp_path):
    return ProjectStore(KnowledgeStore(db_path=str(tmp_path / "p.db")))


def _status(report, name):
    return next(c for c in report["checks"] if c["name"] == name)["status"]


@pytest.mark.asyncio
async def test_compliant_repo_reports_clean(tmp_path, projects):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    projects.create("khonliang", [str(clone)])
    gh = FakeGithub(protection=COMPLIANT_PROTECTION)

    report = await audit_repo(
        remote_url=REMOTE, local_dir=str(clone), github=gh,
        webhook_audit=_webhook({"repo": "tolldog/khonliang-foo", "kind": "ok", "hook_id": 7}),
        projects=projects,
    )

    assert report["clean"] is True
    assert report["missing"] == [] and report["unknown"] == []
    assert report["mode"] == "reconcile" and report["read_only"] is True
    assert report["defaults_applied"] == []
    assert report["repo"] == "tolldog/khonliang-foo"
    assert {c["name"] for c in report["checks"]} == {
        "default_branch", "merge_settings", "branch_protection", "webhook",
        "project_registration", "codeowners_copilot", "readme", "gitignore",
    }
    assert all(c["status"] == "ok" for c in report["checks"])


@pytest.mark.asyncio
async def test_bare_repo_lists_every_missing_default_and_is_repeatable(tmp_path, projects):
    clone = _make_clone(tmp_path / "khonliang-foo", {".gitignore": "*.pyc\n"})
    head_before = _git("rev-parse", "HEAD", cwd=clone)
    gh = FakeGithub(
        repo={**COMPLIANT_REPO, "allow_merge_commit": True, "allow_rebase_merge": True},
        protection=None,
    )
    webhook = _webhook({"repo": "tolldog/khonliang-foo", "kind": "missing", "orphans": []})
    kwargs = dict(remote_url=REMOTE, local_dir=str(clone), github=gh,
                  webhook_audit=webhook, projects=projects)

    first = await audit_repo(**kwargs)
    second = await audit_repo(**kwargs)

    assert first == second
    assert first["clean"] is False
    assert first["missing"] == [
        "merge_settings", "branch_protection", "webhook",
        "project_registration", "codeowners_copilot", "readme", "gitignore",
    ]
    gitignore = next(c for c in first["checks"] if c["name"] == "gitignore")
    assert "__pycache__/" in gitignore["detail"] and "*.pyc" not in gitignore["detail"]
    assert "webhook: bus_webhook_install tolldog/khonliang-foo" in first["next_steps"]
    assert any(s.startswith("LICENSE") for s in first["next_steps"])
    # Read-only: nothing landed locally or in the project store.
    assert projects.list() == []
    assert _git("rev-parse", "HEAD", cwd=clone) == head_before
    assert _git("status", "--porcelain", cwd=clone) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("dirty", ["modified", "untracked", "staged", "untracked_hidden_by_config"])
async def test_refuses_when_local_tree_differs_from_head(tmp_path, projects, dirty):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    if dirty == "modified":
        (clone / "README.md").write_text("changed\n")
    elif dirty == "untracked":
        (clone / "new.txt").write_text("x\n")
    elif dirty == "staged":
        (clone / "staged.txt").write_text("x\n")
        _git("add", "staged.txt", cwd=clone)
    else:
        _git("config", "status.showUntrackedFiles", "no", cwd=clone)
        (clone / "new.txt").write_text("x\n")
    gh = FakeGithub(protection=COMPLIANT_PROTECTION)
    webhook = _webhook({"kind": "ok"})

    with pytest.raises(RepoInitError, match="differs from HEAD"):
        await audit_repo(remote_url=REMOTE, local_dir=str(clone), github=gh,
                         webhook_audit=webhook, projects=projects)
    assert gh.calls == [] and webhook.calls == []


@pytest.mark.asyncio
async def test_refuses_when_submodule_change_is_hidden_by_config(tmp_path, projects):
    sub_src = _make_clone(tmp_path / "sub-src", {"a.txt": "a\n"})
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    _git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "sub", cwd=clone)
    _git("commit", "-q", "-m", "sub", cwd=clone)
    (clone / "sub" / "a.txt").write_text("changed\n")
    _git("config", "diff.ignoreSubmodules", "all", cwd=clone)
    _git("config", "submodule.sub.ignore", "all", cwd=clone)
    assert _git("status", "--porcelain", cwd=clone) == ""  # hidden from plain status

    with pytest.raises(RepoInitError, match="differs from HEAD"):
        await audit_repo(remote_url=REMOTE, local_dir=str(clone), github=FakeGithub(),
                         webhook_audit=_webhook({"kind": "ok"}), projects=projects)


@pytest.mark.asyncio
async def test_preflight_recurses_into_initialized_submodules(tmp_path, projects):
    sub_src = _make_clone(tmp_path / "sub-src", {"a.txt": "a\n"})
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    _git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "sub", cwd=clone)
    _git("commit", "-q", "-m", "sub", cwd=clone)
    _git("update-index", "--skip-worktree", "a.txt", cwd=clone / "sub")
    (clone / "sub" / "a.txt").write_text("hidden edit\n")

    with pytest.raises(RepoInitError, match="skip-worktree"):
        await audit_repo(remote_url=REMOTE, local_dir=str(clone), github=FakeGithub(),
                         webhook_audit=_webhook({"kind": "ok"}), projects=projects)


@pytest.mark.asyncio
async def test_untracked_file_hidden_by_submodule_config_is_refused(tmp_path, projects):
    sub_src = _make_clone(tmp_path / "sub-src", {"a.txt": "a\n"})
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    _git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "sub", cwd=clone)
    _git("commit", "-q", "-m", "sub", cwd=clone)
    _git("config", "status.showUntrackedFiles", "no", cwd=clone / "sub")
    (clone / "sub" / "new.txt").write_text("x\n")

    with pytest.raises(RepoInitError, match="differs from HEAD in .*sub"):
        await audit_repo(remote_url=REMOTE, local_dir=str(clone), github=FakeGithub(),
                         webhook_audit=_webhook({"kind": "ok"}), projects=projects)


@pytest.mark.asyncio
async def test_file_checks_use_the_validated_commit(tmp_path, projects):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    validated = _git("rev-parse", "HEAD", cwd=clone).strip()
    _git("rm", "-q", "README.md", cwd=clone)
    _git("commit", "-q", "-m", "drop readme", cwd=clone)
    _git("checkout", "-q", validated, cwd=clone)

    async def checkout_during_await(repo):
        _git("checkout", "-q", "main", cwd=clone)  # README.md gone at this HEAD
        return {"kind": "ok"}

    report = await audit_repo(remote_url=REMOTE, local_dir=str(clone),
                              github=FakeGithub(protection=COMPLIANT_PROTECTION),
                              webhook_audit=checkout_during_await, projects=projects)
    assert report["commit"] == validated
    assert _status(report, "readme") == "ok"


@pytest.mark.asyncio
async def test_refuses_nested_directory_of_clone(tmp_path, projects):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    with pytest.raises(RepoInitError, match="worktree root"):
        await audit_repo(remote_url=REMOTE, local_dir=str(clone / ".github"), github=FakeGithub(),
                         webhook_audit=_webhook({"kind": "ok"}), projects=projects)


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [
    "https://evil.example/https://github.com/tolldog/khonliang-foo",
    "https://user:s3cret@gitlab.com/tolldog/khonliang-foo.git",
])
async def test_rejects_non_github_remote_without_echoing_credentials(tmp_path, projects, remote):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    with pytest.raises(RepoInitError, match="not a github.com") as exc:
        await audit_repo(remote_url=remote, local_dir=str(clone), github=FakeGithub(),
                         webhook_audit=_webhook({"kind": "ok"}), projects=projects)
    assert "s3cret" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("origin", "local", "match"),
    [
        ("https://github.com/tolldog/khonliang-bar.git", None, "not tolldog/khonliang-foo"),
        ("https://evil.example/https://github.com/tolldog/khonliang-foo.git", None, "not a github.com"),
        (REMOTE + ".git", "relative/path", "absolute"),
        (REMOTE + ".git", "/nonexistent/khonliang-foo", "does not exist"),
    ],
)
async def test_refuses_wrong_or_unusable_clone(tmp_path, projects, origin, local, match):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES, origin=origin)
    gh = FakeGithub()
    with pytest.raises(RepoInitError, match=match):
        await audit_repo(remote_url=REMOTE, local_dir=local or str(clone), github=gh,
                         webhook_audit=_webhook({"kind": "ok"}), projects=projects)
    assert gh.calls == []


@pytest.mark.asyncio
async def test_ssh_origin_matches_https_remote(tmp_path, projects):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES,
                        origin="git@github.com:tolldog/khonliang-foo.git")
    report = await audit_repo(
        remote_url=REMOTE, local_dir=str(clone),
        github=FakeGithub(protection=COMPLIANT_PROTECTION),
        webhook_audit=_webhook({"kind": "ok"}), projects=projects,
    )
    assert report["repo"] == "tolldog/khonliang-foo"


@pytest.mark.asyncio
async def test_unreadable_settings_surface_as_unknown(tmp_path, projects):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    projects.create("khonliang", [{"path": "/elsewhere/khonliang-foo"}])
    gh = FakeGithub(repo_error=GithubClientError("get_repo(x): HTTP 500"),
                    protection=COMPLIANT_PROTECTION)

    report = await audit_repo(
        remote_url=REMOTE, local_dir=str(clone), github=gh,
        webhook_audit=_webhook({"detail": "webhook admin disabled"}),
        projects=projects,
    )

    # The same-named registered path is not readable here, so the
    # registration cannot be verified either.
    assert report["unknown"] == [
        "default_branch", "merge_settings", "webhook", "project_registration",
    ]
    assert report["missing"] == []
    assert report["clean"] is False
    assert report["url"] == REMOTE


@pytest.mark.asyncio
async def test_verified_entry_wins_over_unverifiable_same_name(tmp_path, projects):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    projects.create("khonliang", ["/elsewhere/khonliang-foo", str(clone)])
    report = await audit_repo(remote_url=REMOTE, local_dir=str(clone),
                              github=FakeGithub(protection=COMPLIANT_PROTECTION),
                              webhook_audit=_webhook({"kind": "ok"}), projects=projects)
    assert _status(report, "project_registration") == "ok"


@pytest.mark.asyncio
async def test_drift_cases(tmp_path, projects):
    clone = _make_clone(tmp_path / "khonliang-foo", {
        **COMPLIANT_FILES, ".github/CODEOWNERS": "* @tolldog\n",
    })
    projects.create("khonliang", ["/srv/khonliang-other"])
    gh = FakeGithub(
        repo={k: v for k, v in COMPLIANT_REPO.items() if k != "allow_rebase_merge"}
        | {"default_branch": "master"},
        protection={"required_pull_request_reviews": None, "allow_force_pushes": {"enabled": True}},
    )
    report = await audit_repo(
        remote_url=REMOTE, local_dir=str(clone), github=gh,
        webhook_audit=_webhook({"kind": "drift", "drift_fields": ["events"]}),
        projects=projects,
    )
    assert _status(report, "default_branch") == "drift"
    assert _status(report, "merge_settings") == "unknown"  # field hidden from token
    assert _status(report, "branch_protection") == "drift"
    assert _status(report, "webhook") == "drift"
    assert _status(report, "codeowners_copilot") == "drift"
    assert _status(report, "project_registration") == "missing"


@pytest.mark.asyncio
async def test_disabled_defaults_are_skipped_without_lookups(tmp_path, projects):
    clone = _make_clone(tmp_path / "khonliang-foo", {"README.md": "x\n"})
    gh = FakeGithub()
    webhook = _webhook({"kind": "missing"})
    report = await audit_repo(
        remote_url=REMOTE, local_dir=str(clone), github=gh, webhook_audit=webhook,
        projects=projects, template="docs", install_webhook=False,
        enforce_pr_workflow=False, register_project=False, enable_copilot_review=False,
    )
    assert report["clean"] is True
    for name in ("branch_protection", "webhook", "project_registration",
                 "codeowners_copilot", "gitignore"):
        assert _status(report, name) == "skipped"
    assert webhook.calls == []
    assert gh.calls == [("get_repo", "tolldog/khonliang-foo")]


@pytest.mark.asyncio
async def test_ambiguous_protection_404_is_unknown(tmp_path, projects):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)

    class HiddenProtection(FakeGithub):
        async def get_branch_protection(self, repo, branch):
            raise GithubNotFoundError("get_branch_protection: not found (404)")

    gh = HiddenProtection()
    report = await audit_repo(remote_url=REMOTE, local_dir=str(clone), github=gh,
                              webhook_audit=_webhook({"kind": "ok"}), projects=projects)
    assert _status(report, "branch_protection") == "unknown"
    assert "branch_protection" not in report["missing"]


@pytest.mark.asyncio
async def test_same_named_repo_with_other_origin_is_not_registered(tmp_path, projects):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    other = _make_clone(tmp_path / "fork" / "khonliang-foo", {},
                        origin="https://github.com/someone/khonliang-foo.git")
    projects.create("khonliang", [str(other)])
    report = await audit_repo(remote_url=REMOTE, local_dir=str(clone),
                              github=FakeGithub(protection=COMPLIANT_PROTECTION),
                              webhook_audit=_webhook({"kind": "ok"}), projects=projects)
    assert _status(report, "project_registration") == "missing"


@pytest.mark.asyncio
async def test_files_are_read_from_head_not_the_live_tree(tmp_path, projects):
    # README.md is ignored + untracked (status stays clean), and CODEOWNERS
    # at HEAD is a symlink: neither counts as a committed default.
    clone = _make_clone(tmp_path / "khonliang-foo", {
        ".gitignore": PY_GITIGNORE + "README.md\n", "owners.txt": "* @copilot\n",
    }, commit=False)
    (clone / ".github").mkdir()
    (clone / ".github" / "CODEOWNERS").symlink_to("../owners.txt")
    _git("add", "-A", cwd=clone)
    _git("commit", "-q", "-m", "init", cwd=clone)
    (clone / "README.md").write_text("# ignored\n")

    report = await audit_repo(remote_url=REMOTE, local_dir=str(clone),
                              github=FakeGithub(protection=COMPLIANT_PROTECTION),
                              webhook_audit=_webhook({"kind": "ok"}), projects=projects)
    assert _status(report, "readme") == "missing"
    assert _status(report, "codeowners_copilot") == "missing"
    assert _status(report, "gitignore") == "ok"


def _setup_unborn(clone):
    pass


def _setup_assume_unchanged(clone):
    _git("update-index", "--assume-unchanged", "README.md", cwd=clone)
    (clone / "README.md").write_text("changed but hidden\n")


def _setup_skip_worktree(clone):
    _git("update-index", "--skip-worktree", "README.md", cwd=clone)
    (clone / "README.md").write_text("changed but hidden\n")


def _setup_partial_clone(clone):
    _git("config", "extensions.partialClone", "origin", cwd=clone)


def _setup_promisor_remote(clone):
    _git("config", "remote.origin.promisor", "true", cwd=clone)


def _setup_filter(clone):
    (clone / ".gitattributes").write_text("*.md filter=evil\n")
    _git("add", ".gitattributes", cwd=clone)
    _git("commit", "-q", "-m", "attrs", cwd=clone)
    _git("config", "filter.evil.clean", f"touch {clone}/ran-filter; cat", cwd=clone)


def _setup_insteadof(clone):
    _git("config", "url.https://github.com/someone/.insteadOf", "https://github.com/tolldog/", cwd=clone)


@pytest.mark.asyncio
@pytest.mark.parametrize(("setup", "match"), [
    (_setup_unborn, "no HEAD commit"),
    (_setup_assume_unchanged, "assume-unchanged or skip-worktree"),
    (_setup_skip_worktree, "assume-unchanged or skip-worktree"),
    (_setup_partial_clone, "partial clone"),
    (_setup_promisor_remote, "partial clone"),
    (_setup_filter, "content filter 'evil'"),
    (_setup_insteadof, "not tolldog/khonliang-foo"),
])
async def test_refuses_clones_it_cannot_verify_safely(tmp_path, projects, setup, match):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES,
                        commit=setup is not _setup_unborn)
    setup(clone)
    gh = FakeGithub()
    with pytest.raises(RepoInitError, match=match):
        await audit_repo(remote_url=REMOTE, local_dir=str(clone), github=gh,
                         webhook_audit=_webhook({"kind": "ok"}), projects=projects)
    assert gh.calls == []
    assert not (clone / "ran-filter").exists()


@pytest.mark.asyncio
async def test_blob_read_failure_is_unknown_for_that_check_only(tmp_path, projects, monkeypatch):
    import developer.repo_init as repo_init

    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    real_read = repo_init._HeadTree.read

    def flaky_read(self, rel):
        if rel == "README.md":
            raise RepoInitError("git cat-file failed")
        return real_read(self, rel)

    monkeypatch.setattr(repo_init._HeadTree, "read", flaky_read)
    report = await audit_repo(remote_url=REMOTE, local_dir=str(clone),
                              github=FakeGithub(protection=COMPLIANT_PROTECTION),
                              webhook_audit=_webhook({"kind": "ok"}), projects=projects)
    assert report["unknown"] == ["readme"]
    assert _status(report, "gitignore") == "ok"
    assert _status(report, "codeowners_copilot") == "ok"


@pytest.mark.asyncio
async def test_rejects_unknown_template(tmp_path, projects):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    with pytest.raises(RepoInitError, match="template"):
        await audit_repo(remote_url=REMOTE, local_dir=str(clone), github=FakeGithub(),
                         webhook_audit=_webhook({}), projects=projects, template="rust")


# -- GithubClient read methods --------------------------------------------


class _Resp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class _HttpError(Exception):
    def __init__(self, status, text=""):
        super().__init__(f"HTTP {status}")
        self.response = type("R", (), {"status_code": status, "headers": {}, "text": text})()


def _install_repos(client, *, get=None, protection=None, protection_error=None):
    class _Repos:
        async def async_get(self, owner, repo):
            return _Resp(get)

        async def async_get_branch_protection(self, owner, repo, branch):
            if protection_error:
                raise protection_error
            return _Resp(protection)

    client._gh = type("G", (), {"rest": type("R", (), {"repos": _Repos()})()})()


@pytest.mark.asyncio
async def test_github_get_branch_protection_explicit_unprotected_is_none():
    c = GithubClient(token="t")
    _install_repos(c, protection_error=_HttpError(404, '{"message": "Branch not protected"}'))
    assert await c.get_branch_protection("o/n", "main") is None


@pytest.mark.asyncio
async def test_github_get_branch_protection_plain_404_raises():
    c = GithubClient(token="t")
    _install_repos(c, protection_error=_HttpError(404, '{"message": "Not Found"}'))
    with pytest.raises(GithubNotFoundError):
        await c.get_branch_protection("o/n", "main")


@pytest.mark.asyncio
async def test_github_get_branch_protection_other_errors_raise():
    c = GithubClient(token="t")
    _install_repos(c, protection_error=_HttpError(500))
    with pytest.raises(GithubClientError, match="get_branch_protection"):
        await c.get_branch_protection("o/n", "main")


@pytest.mark.asyncio
async def test_github_get_repo_returns_raw_json():
    c = GithubClient(token="t")
    _install_repos(c, get={"default_branch": "main"})
    assert await c.get_repo("o/n") == {"default_branch": "main"}


# -- agent skill wiring ---------------------------------------------------


@pytest.fixture
def harness(temp_config_file):
    return AgentTestHarness(DeveloperAgent, config_path=str(temp_config_file()))


@pytest.mark.asyncio
async def test_repo_init_audit_skill_uses_bus_webhook_audit(harness, tmp_path, monkeypatch):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    gh = FakeGithub(protection=COMPLIANT_PROTECTION)
    harness.agent._github_client = lambda: gh
    posted = []

    async def post(url, **kwargs):
        posted.append((url, kwargs.get("json")))
        return httpx.Response(200, request=httpx.Request("POST", url),
                              json={"kind": "missing", "repo": "tolldog/khonliang-foo"})

    monkeypatch.setattr(harness.agent._http, "post", post)

    result = await harness.call("repo_init_audit", {
        "remote_url": REMOTE, "local_dir": str(clone), "register_project": "false",
    })

    assert posted == [(f"{harness.agent.bus_url.rstrip('/')}/v1/webhooks/manage/audit",
                       {"repo": "tolldog/khonliang-foo"})]
    assert result["missing"] == ["webhook"]
    assert _status(result, "project_registration") == "skipped"


@pytest.mark.asyncio
async def test_bus_webhook_non_2xx_is_unknown_even_with_ok_body(harness, tmp_path, monkeypatch):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    harness.agent._github_client = lambda: FakeGithub(protection=COMPLIANT_PROTECTION)

    async def post(url, **kwargs):
        return httpx.Response(503, request=httpx.Request("POST", url), json={"kind": "ok"})

    monkeypatch.setattr(harness.agent._http, "post", post)
    result = await harness.call("repo_init_audit", {
        "remote_url": REMOTE, "local_dir": str(clone), "register_project": False,
    })
    assert _status(result, "webhook") == "unknown"
    assert result["unknown"] == ["webhook"]


@pytest.mark.asyncio
async def test_repo_init_audit_skill_returns_refusal_as_error(harness, tmp_path):
    clone = _make_clone(tmp_path / "khonliang-foo", COMPLIANT_FILES)
    (clone / "README.md").write_text("dirty\n")
    harness.agent._github_client = lambda: FakeGithub()
    result = await harness.call("repo_init_audit", {"remote_url": REMOTE, "local_dir": str(clone)})
    assert "differs from HEAD" in result["error"]
    assert "required" in (await harness.call("repo_init_audit", {}))["error"]
