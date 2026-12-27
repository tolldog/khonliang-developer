"""Apply and draft-PR reconcile tests with no external writes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from khonliang.knowledge.store import KnowledgeStore

from developer.github_client import GithubClient, GithubClientError, GithubNotFoundError
from developer.project_store import ProjectStore, RepoRef
from developer.repo_init import OPERATOR_NEXT_STEPS
from developer.repo_init_apply import (
    CODEOWNERS_PATH,
    CODEOWNERS_TEXT,
    FILE_STEPS,
    FILES_BRANCH,
    FILES_COMMIT_MESSAGE,
    SQUASH_ONLY,
    STEP_NAMES,
    ApplyOptions,
    ApplyPorts,
    apply_defaults,
    protection_put_body,
    reconcile_repo,
)
from tests.test_repo_init import COMPLIANT_REPO, PY_GITIGNORE, REMOTE, FakeGithub, _git, _make_clone

REPO = "tolldog/khonliang-foo"


class RecordingGithub(FakeGithub):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.update_repo = AsyncMock()
        self.set_branch_protection = AsyncMock()
        self.create_pr = AsyncMock(return_value={"html_url": REMOTE + "/pull/7"})
        self.find_open_pr_for_branch = AsyncMock(return_value=None)


@pytest.fixture
def projects(tmp_path):
    return ProjectStore(KnowledgeStore(db_path=str(tmp_path / "k.db")))


@pytest.fixture
def ports(tmp_path, projects):
    return ApplyPorts(
        github=RecordingGithub(),
        webhook_install=AsyncMock(return_value={"action": "repaired", "hook_id": 11}),
        projects=projects,
        land_files=AsyncMock(return_value={"detail": "opened a draft PR", "url": REMOTE + "/pull/7"}),
        read_head_file=Mock(return_value="local-only\n*.pyc"),
        register_path=str(tmp_path / "checkout"),
    )


def _audit(**overrides):
    statuses = dict.fromkeys(STEP_NAMES, "missing")
    statuses.update(default_branch="drift", merge_settings="drift", gitignore="drift")
    statuses.update(overrides)
    checks = [
        {"name": name, "status": statuses[name], "detail": "audit evidence", "fix": f"fix {name}"}
        for name in reversed(STEP_NAMES)
    ]
    return {"mode": "reconcile", "repo": REPO, "url": REMOTE, "clone_url": REMOTE + ".git", "checks": checks}


def _statuses(report):
    return {row["name"]: row["status"] for row in report["steps"]}


@pytest.mark.asyncio
async def test_dry_run_plans_all_writes_without_touching_any_ports(ports):
    report = await apply_defaults(_audit(), ports=ports, options=ApplyOptions())

    assert report["dry_run"] is True
    assert list(_statuses(report)) == list(STEP_NAMES)
    assert report["planned"] == list(STEP_NAMES)
    assert report["defaults_applied"] == report["failed"] == []
    assert report["next_steps"] == [f"{name}: fix {name}" for name in STEP_NAMES] + list(OPERATOR_NEXT_STEPS)
    ports.land_files.assert_not_called()
    ports.read_head_file.assert_not_called()
    ports.github.update_repo.assert_not_called()
    ports.github.set_branch_protection.assert_not_called()
    assert ports.github.calls == []
    ports.webhook_install.assert_not_called()
    assert ports.projects.list() == []


@pytest.mark.asyncio
async def test_apply_groups_files_and_is_a_noop_on_compliant_audit(ports):
    ports.projects.create("khonliang", [RepoRef("/other", role="library")])
    report = await apply_defaults(_audit(), ports=ports, options=ApplyOptions(apply=True, description="About it"))

    assert _statuses(report) == dict.fromkeys(STEP_NAMES, "applied")
    assert report["defaults_applied"] == list(STEP_NAMES)
    assert report["planned"] == report["failed"] == []
    assert report["project_registered"] is True
    assert report["webhook"] == {"action": "repaired", "hook_id": 11}
    assert all(REMOTE + "/pull/7" in row["detail"] for row in report["steps"][:3])
    ports.land_files.assert_awaited_once()
    files, message = ports.land_files.await_args.args
    assert list(files) == ["README.md", ".gitignore", CODEOWNERS_PATH]
    assert files["README.md"] == "# khonliang-foo\n\nAbout it\n"
    assert files[".gitignore"] == "local-only\n*.pyc\n__pycache__/\n.venv/\ndist/\n.pytest_cache/\n"
    assert files[CODEOWNERS_PATH] == CODEOWNERS_TEXT
    assert message == FILES_COMMIT_MESSAGE
    assert [call.kwargs for call in ports.github.update_repo.await_args_list] == [
        {"default_branch": "main"}, SQUASH_ONLY,
    ]
    assert ports.github.calls == [("get_branch_protection", REPO, "main")]
    ports.github.set_branch_protection.assert_awaited_once_with(REPO, "main", protection_put_body(None))
    ports.webhook_install.assert_awaited_once_with(REPO)
    assert ports.projects.get("khonliang").repos == [
        RepoRef("/other", role="library"), RepoRef(ports.register_path, install_name="khonliang-foo"),
    ]

    for port in (ports.land_files, ports.github.update_repo, ports.github.set_branch_protection,
                 ports.webhook_install, ports.read_head_file):
        port.reset_mock()
    ports.github.calls.clear()
    compliant = _audit(**dict.fromkeys(STEP_NAMES, "ok"))
    report = await apply_defaults(compliant, ports=ports, options=ApplyOptions(apply=True))

    assert _statuses(report) == dict.fromkeys(STEP_NAMES, "already_ok")
    assert report["defaults_applied"] == [] and report["project_registered"] is True
    assert ports.github.calls == []
    for port in (ports.land_files, ports.github.update_repo, ports.github.set_branch_protection,
                 ports.webhook_install, ports.read_head_file):
        port.assert_not_called()


@pytest.mark.asyncio
async def test_failed_settings_step_redacts_error_and_does_not_stop_later_steps(ports):
    ports.github.update_repo.side_effect = [GithubClientError("denied at https://secret@github.com"), {}]
    report = await apply_defaults(_audit(), ports=ports, options=ApplyOptions(apply=True))

    assert report["failed"] == ["default_branch"]
    assert report["defaults_applied"] == [name for name in STEP_NAMES if name != "default_branch"]
    assert report["steps"][3]["detail"] == "denied at https://***@github.com"
    assert ports.projects.get("khonliang").repos == [RepoRef(ports.register_path, install_name="khonliang-foo")]


@pytest.mark.asyncio
async def test_failed_file_batch_and_gitignore_read_have_separate_failures(ports):
    ports.read_head_file.side_effect = OSError("cannot read ignore")
    ports.land_files.side_effect = RuntimeError("push refused")
    report = await apply_defaults(_audit(), ports=ports, options=ApplyOptions(apply=True))

    assert report["failed"] == list(FILE_STEPS)
    assert [row["detail"] for row in report["steps"][:3]] == ["push refused", "cannot read ignore", "push refused"]
    assert list(ports.land_files.await_args.args[0]) == ["README.md", CODEOWNERS_PATH]
    assert report["defaults_applied"] == list(STEP_NAMES[3:])


def test_protection_preserves_settings_and_translates_read_only_fields():
    existing = {
        "required_status_checks": {
            "strict": True,
            "contexts": ["build", "lint"],
            "checks": [{"context": "build", "app_id": 9}, {"context": "lint", "app_id": None}],
            "url": "not-a-put-field",
        },
        "required_pull_request_reviews": {
            "dismiss_stale_reviews": True,
            "require_code_owner_reviews": True,
            "required_approving_review_count": 2,
            "require_last_push_approval": True,
            "dismissal_restrictions": {"users": [{"login": "alice"}], "teams": [{"slug": "release"}], "apps": []},
            "bypass_pull_request_allowances": {"users": [], "teams": [], "apps": [{"slug": "bot"}]},
            "url": "not-a-put-field",
        },
        "restrictions": {"users": [], "teams": [{"slug": "release"}], "apps": [{"slug": "bot"}]},
        "enforce_admins": {"enabled": True},
        "allow_force_pushes": {"enabled": True},
        "allow_deletions": {"enabled": True},
        "required_linear_history": {"enabled": True},
        "block_creations": {"enabled": False},
        "required_conversation_resolution": {"enabled": True},
        "lock_branch": {"enabled": True},
        "allow_fork_syncing": {"enabled": True},
    }
    assert protection_put_body(existing) == {
        "required_status_checks": {
            "strict": True,
            "checks": [{"context": "build", "app_id": 9}, {"context": "lint", "app_id": -1}],
        },
        "required_pull_request_reviews": {
            "dismiss_stale_reviews": True,
            "require_code_owner_reviews": True,
            "required_approving_review_count": 2,
            "require_last_push_approval": True,
            "dismissal_restrictions": {"users": ["alice"], "teams": ["release"], "apps": []},
            "bypass_pull_request_allowances": {"users": [], "teams": [], "apps": ["bot"]},
        },
        "restrictions": {"users": [], "teams": ["release"], "apps": ["bot"]},
        "enforce_admins": True,
        "allow_force_pushes": False,
        "allow_deletions": True,
        "required_linear_history": True,
        "block_creations": False,
        "required_conversation_resolution": True,
        "lock_branch": True,
        "allow_fork_syncing": True,
    }
    legacy_checks = {"strict": False, "contexts": ["build"]}
    assert protection_put_body({
        "required_status_checks": {**legacy_checks, "url": "not-a-put-field"},
    })["required_status_checks"] == legacy_checks
    assert protection_put_body(None) == {
        "required_status_checks": None, "enforce_admins": False,
        "required_pull_request_reviews": {"required_approving_review_count": 0},
        "restrictions": None, "allow_force_pushes": False, "allow_deletions": False,
    }


@pytest.mark.asyncio
async def test_unknown_and_manual_drifts_do_not_trigger_writes(ports):
    audit = _audit(**dict.fromkeys(STEP_NAMES, "ok") | {
        "default_branch": "unknown", "codeowners_copilot": "drift", "webhook": "drift",
    })
    next(row for row in audit["checks"] if row["name"] == "webhook")["fix"] = "collapse duplicate bus hooks manually"
    report = await apply_defaults(audit, ports=ports, options=ApplyOptions(apply=True))

    assert {name for name, status in _statuses(report).items() if status == "skipped"} == {
        "default_branch", "codeowners_copilot", "webhook",
    }
    assert report["steps"][3]["detail"] == "current state unreadable; not applying blind"
    assert "codeowners_copilot: add @copilot to the existing CODEOWNERS manually" in report["next_steps"]
    assert "webhook: collapse duplicate bus hooks manually" in report["next_steps"]
    ports.land_files.assert_not_called()
    ports.github.update_repo.assert_not_called()
    ports.webhook_install.assert_not_called()


@pytest.mark.parametrize(("response", "status"), [
    ({"action": "created", "hook_id": 12}, "applied"),
    ({"action": "skipped", "hook_id": 12}, "already_ok"),
    ({"action": "duplicate", "duplicate_ids": [12, 13]}, "skipped"),
    ({"action": "error", "detail": "failure"}, "failed"),
    ({"error": "failure"}, "failed"),
    ({"detail": "failure"}, "failed"),
    ({"action": "unrecognized"}, "failed"),
])
@pytest.mark.asyncio
async def test_webhook_install_status_uses_bus_response(ports, response, status):
    ports.webhook_install.return_value = response
    audit = _audit(**(dict.fromkeys(STEP_NAMES, "ok") | {"webhook": "missing"}))
    report = await apply_defaults(audit, ports=ports, options=ApplyOptions(apply=True))

    assert _statuses(report)["webhook"] == status
    assert report["webhook"] == {"action": response.get("action", "error"), "hook_id": response.get("hook_id")}
    if response.get("action") == "duplicate":
        assert "webhook: collapse duplicate bus hooks manually" in report["next_steps"]
    ports.webhook_install.assert_awaited_once_with(REPO)


@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
@pytest.mark.parametrize(("scenario", "skip_detail"), [
    ("ready", None),
    ("missing-upstream", "HEAD must match refs/remotes/origin/main; fetch and check out that commit"),
    ("mismatched-upstream", "HEAD must match refs/remotes/origin/main; fetch and check out that commit"),
    ("unknown-default", "verify the GitHub default branch before opening a draft PR"),
    ("reserved-default", f"{FILES_BRANCH} is reserved for the defaults PR; use a different default branch"),
    ("open-pr", f"defaults PR already open: {REMOTE}/pull/7"),
    ("pr-lookup-failed", "could not check for an open defaults PR: lookup denied"),
])
@pytest.mark.asyncio
async def test_reconcile_draft_pr_never_changes_checkout(tmp_path, projects, apply, scenario, skip_detail):
    clone = _make_clone(tmp_path / "checkout", {".gitignore": "*.pyc\nlocal-only\n"})
    head = _git("rev-parse", "HEAD", cwd=clone).strip()
    if scenario != "missing-upstream":
        _git("update-ref", "refs/remotes/origin/main", head, cwd=clone)
    if scenario == "mismatched-upstream":
        _git("commit", "-q", "--allow-empty", "-m", "ahead of origin", cwd=clone)
        head = _git("rev-parse", "HEAD", cwd=clone).strip()
    index = (clone / ".git" / "index").read_bytes()
    objects = _git("count-objects", cwd=clone)
    default_branch = {"unknown-default": "", "reserved-default": FILES_BRANCH}.get(scenario, "main")
    github = RecordingGithub(repo=COMPLIANT_REPO | {"default_branch": default_branch})
    if scenario == "open-pr":
        github.find_open_pr_for_branch.return_value = {"number": 7, "html_url": REMOTE + "/pull/7"}
    elif scenario == "pr-lookup-failed":
        github.find_open_pr_for_branch.side_effect = GithubClientError("lookup denied")
    push = AsyncMock()
    webhook = AsyncMock(return_value={"action": "created", "hook_id": 7})

    report = await reconcile_repo(
        remote_url=REMOTE, local_dir=str(clone), github=github,
        webhook_audit=AsyncMock(return_value={"kind": "missing"}), webhook_install=webhook,
        projects=projects, options=ApplyOptions(apply=apply), push_commit=push,
    )

    assert report["audit"]["commit"] == head
    assert _git("rev-parse", "HEAD", cwd=clone).strip() == head
    assert (clone / ".git" / "index").read_bytes() == index
    assert _git("status", "--porcelain", cwd=clone) == ""
    assert not (clone / "README.md").exists()
    assert not (clone / CODEOWNERS_PATH).exists()
    assert (clone / ".gitignore").read_text() == "*.pyc\nlocal-only\n"
    if scenario in ("ready", "open-pr", "pr-lookup-failed"):
        github.find_open_pr_for_branch.assert_awaited_once_with(REPO, FILES_BRANCH)
    if apply and not skip_detail:
        push.assert_awaited_once()
        root, sha, branch = push.await_args.args
        assert (root, branch) == (clone, FILES_BRANCH)
        assert _git("rev-parse", f"{sha}^", cwd=clone).strip() == head
        assert _git("show", f"{sha}:README.md", cwd=clone) == "# khonliang-foo\n"
        ignore = _git("show", f"{sha}:.gitignore", cwd=clone)
        assert ignore.startswith("*.pyc\nlocal-only\n")
        assert set(PY_GITIGNORE.splitlines()) <= set(ignore.splitlines())
        assert _git("show", f"{sha}:{CODEOWNERS_PATH}", cwd=clone) == CODEOWNERS_TEXT
        assert {key: github.create_pr.await_args.kwargs[key] for key in ("head", "base", "draft")} == {
            "head": FILES_BRANCH, "base": "main", "draft": True,
        }
    else:
        push.assert_not_called()
        github.create_pr.assert_not_called()
        assert _git("count-objects", cwd=clone) == objects
    if skip_detail:
        assert {step["name"]: step["detail"] for step in report["steps"] if step["status"] == "skipped"} == (
            dict.fromkeys(FILE_STEPS, skip_detail)
        )
        if scenario == "open-pr":
            for name in FILE_STEPS:
                assert f"{name}: merge or close the defaults PR: {REMOTE}/pull/7" in report["next_steps"]
    if not apply:
        planned = ["branch_protection", "webhook", "project_registration"]
        if default_branch != "main":
            planned.insert(0, "default_branch")
        if not skip_detail:
            planned[:0] = FILE_STEPS
        assert report["planned"] == planned
        github.update_repo.assert_not_called()
        github.set_branch_protection.assert_not_called()
        webhook.assert_not_called()
        assert projects.list() == []
    else:
        assert report["project_registered"] is True


def test_add_repo_preserves_project_and_does_not_rewrite_duplicate(projects, monkeypatch):
    original = projects.create("suite", [RepoRef("/library", role="library")], config={"keep": True})
    ref = RepoRef("/app", install_name="app")
    added = projects.add_repo("suite", ref)
    assert added.created_at == original.created_at
    assert added.config == original.config
    assert added.repos == [*original.repos, ref]
    assert projects.get("suite") == added

    put = Mock(side_effect=AssertionError("duplicate would write"))
    monkeypatch.setattr(projects, "_put", put)
    assert projects.add_repo("suite", RepoRef(f" {ref.path} ", role="agent")) == added
    with pytest.raises(ValueError, match="does not exist"):
        projects.add_repo("missing", ref)


@pytest.mark.asyncio
async def test_github_repository_writes_return_raw_results_and_classify_errors():
    raw = {"field_only_in_raw_json": True}
    repos = SimpleNamespace(
        async_update=AsyncMock(return_value=SimpleNamespace(json=lambda: raw)),
        async_update_branch_protection=AsyncMock(return_value=SimpleNamespace(json=lambda: raw)),
    )
    github = GithubClient(token="test-token")
    github._gh = SimpleNamespace(rest=SimpleNamespace(repos=repos))
    body = protection_put_body(None)

    assert await github.update_repo(REPO, default_branch="main") == raw
    assert await github.set_branch_protection(REPO, "main", body) == raw
    repos.async_update.assert_awaited_once_with(owner="tolldog", repo="khonliang-foo", default_branch="main")
    repos.async_update_branch_protection.assert_awaited_once_with(
        owner="tolldog", repo="khonliang-foo", branch="main", data=body,
    )

    missing = RuntimeError("HTTP 404")
    missing.response = SimpleNamespace(status_code=404, headers={}, text="")
    repos.async_update_branch_protection.side_effect = missing
    with pytest.raises(GithubNotFoundError, match="set_branch_protection"):
        await github.set_branch_protection(REPO, "main", body)
