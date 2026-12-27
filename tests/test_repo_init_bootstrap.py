"""Bootstrap validation, write sequencing, and GitHub adapter tests."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from khonliang.knowledge.store import KnowledgeStore

import developer.repo_init_bootstrap as bootstrap
from developer.github_client import GithubClient, GithubClientError, GithubNotFoundError
from developer.project_store import ProjectStore
from developer.repo_init import RepoInitError
from developer.repo_init_apply import (
    CODEOWNERS_PATH,
    FILES_COMMIT_MESSAGE,
    SQUASH_ONLY,
    STEP_NAMES,
    ApplyOptions,
    initial_files,
)

REPO = "tolldog/khonliang-foo"
HTML_URL = "https://github.com/Tolldog/khonliang-foo"
CLONE_URL = f"{HTML_URL}.git"


class FakeGithub:
    def __init__(self):
        self.calls = []
        self.lookup_error = GithubNotFoundError("repo not found")
        self.create_error = None
        self.created = {"html_url": HTML_URL, "clone_url": CLONE_URL, **SQUASH_ONLY}

    async def get_repo(self, repo):
        self.calls.append(("get_repo", repo))
        if self.lookup_error is not None:
            raise self.lookup_error
        return {"html_url": HTML_URL}

    async def create_repo(self, owner, name, **fields):
        self.calls.append(("create_repo", owner, name, fields))
        if self.create_error is not None:
            raise self.create_error
        return self.created

    async def put_file(self, repo, path, content, **fields):
        self.calls.append(("put_file", repo, path, content, fields))
        return {}


@pytest.fixture
def ports(tmp_path, monkeypatch):
    projects = ProjectStore(KnowledgeStore(db_path=str(tmp_path / "projects.db")))
    github = FakeGithub()
    webhook_install = AsyncMock(side_effect=AssertionError("bootstrap must delegate webhook writes"))
    clone = AsyncMock()

    async def apply_defaults(audit, *, ports, options):
        if options.apply:
            files = initial_files(options.template, audit["repo"].split("/")[1], options.description)
            if not options.enable_copilot_review:
                del files[CODEOWNERS_PATH]
            await ports.land_files(files, FILES_COMMIT_MESSAGE)
        status = {"ok": "already_ok", "skipped": "skipped"}
        steps = [
            {**check, "status": status.get(check["status"], "applied" if options.apply else "planned")}
            for check in audit["checks"]
        ]
        return {
            "mode": audit["mode"], "repo": audit["repo"], "url": audit["url"],
            "clone_url": audit["clone_url"], "dry_run": not options.apply, "steps": steps,
            "defaults_applied": [s["name"] for s in steps if s["status"] == "applied"],
            "planned": [s["name"] for s in steps if s["status"] == "planned"], "failed": [],
            "webhook": None, "project_registered": steps[-1]["status"] in ("applied", "already_ok"),
            "next_steps": [],
        }

    apply = AsyncMock(side_effect=apply_defaults)
    monkeypatch.setattr(bootstrap, "apply_defaults", apply)
    return SimpleNamespace(github=github, webhook_install=webhook_install, projects=projects, clone=clone, apply=apply)


async def _run(ports, *, options=ApplyOptions(), **kwargs):
    return await bootstrap.bootstrap_repo(
        name="khonliang-foo", github=ports.github, webhook_install=ports.webhook_install,
        projects=ports.projects, options=options, clone=ports.clone, **kwargs,
    )


@pytest.mark.parametrize("name", ["khonliang-foo", "tolldog/khonliang-foo", "  TOLLDOG/khonliang-foo \n"])
def test_validate_name_accepts_unqualified_or_owner_qualified_name(name):
    assert bootstrap.validate_name(name) == REPO


@pytest.mark.parametrize("name", [
    "", " ", "other/khonliang-foo", "tolldog/foo/bar", "bad name", "a!", ".", "..", "x.git", "X.GIT", "a" * 101,
])
def test_validate_name_rejects_invalid_repository_names(name):
    with pytest.raises(RepoInitError):
        bootstrap.validate_name(name)


@pytest.mark.parametrize("url", [HTML_URL, "git@github.com:tolldog/khonliang-foo.git", "github.com/tolldog/khonliang-foo"])
def test_validate_name_directs_repository_urls_to_reconcile(url):
    with pytest.raises(RepoInitError, match="reconcile mode"):
        bootstrap.validate_name(url)


@pytest.mark.asyncio
@pytest.mark.parametrize(("fields", "option_fields", "match"), [
    ({"visibility": "hidden"}, {}, "visibility"),
    ({}, {"template": "unrecognized"}, "template"),
    ({}, {"default_branch": "  "}, "default_branch"),
    ({"local_dir": "relative"}, {}, "absolute"),
])
async def test_invalid_options_are_refused_before_network(ports, fields, option_fields, match):
    with pytest.raises(RepoInitError, match=match):
        await _run(ports, options=replace(ApplyOptions(apply=True), **option_fields), **fields)
    assert ports.github.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("is_dir", [True, False])
async def test_occupied_clone_path_is_refused_before_network(ports, tmp_path, is_dir):
    dest = tmp_path / "destination"
    if is_dir:
        dest.mkdir()
        (dest / ".hidden").touch()
    else:
        dest.touch()
    with pytest.raises(RepoInitError, match="absent or an empty directory"):
        await _run(ports, options=ApplyOptions(apply=True), local_dir=str(dest))
    assert ports.github.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("lookup_error", "match"), [
    (None, "already exists; use reconcile mode"),
    (GithubClientError("lookup forbidden"), "lookup forbidden"),
])
async def test_refuses_creation_unless_lookup_returns_not_found(ports, lookup_error, match):
    ports.github.lookup_error = lookup_error
    with pytest.raises(RepoInitError, match=match):
        await _run(ports, options=ApplyOptions(apply=True))
    assert ports.github.calls == [("get_repo", REPO)]
    ports.apply.assert_not_awaited()


@pytest.mark.asyncio
async def test_dry_run_plans_only_enabled_steps_without_writes(ports, tmp_path):
    dest = tmp_path / "empty"
    dest.mkdir()
    options = ApplyOptions(template="docs", install_webhook=False, enforce_pr_workflow=False,
                           register_project=False, enable_copilot_review=False)
    report = await _run(ports, options=options, local_dir=str(dest))
    assert report["mode"] == "bootstrap"
    assert report["dry_run"] is True
    assert report["steps"][0]["status"] == "planned"
    assert report["planned"] == ["create_repo", "readme"]
    assert report["defaults_applied"] == []
    assert ports.github.calls == [("get_repo", REPO)]
    ports.clone.assert_not_awaited()
    ports.webhook_install.assert_not_awaited()


@pytest.mark.asyncio
async def test_applies_defaults_and_clones_using_creation_response(ports, tmp_path):
    dest = tmp_path / "checkout"
    options = ApplyOptions(apply=True, description="fresh repo", default_branch="trunk")
    report = await _run(ports, options=options, visibility="private", local_dir=str(dest))

    assert ports.github.calls == [
        ("get_repo", REPO),
        ("create_repo", "tolldog", "khonliang-foo", {
            "description": "fresh repo", "visibility": "private", **SQUASH_ONLY,
        }),
        *[("put_file", REPO, path, content, {"message": FILES_COMMIT_MESSAGE, "branch": "trunk"})
          for path, content in initial_files("python", "khonliang-foo", "fresh repo").items()],
    ]
    assert ports.github.calls[2][2] == "README.md"
    audit, = ports.apply.await_args.args
    assert {c["name"]: c["status"] for c in audit["checks"]} == {
        "readme": "missing", "gitignore": "missing", "codeowners_copilot": "missing",
        "default_branch": "ok", "merge_settings": "ok", "branch_protection": "missing",
        "webhook": "missing", "project_registration": "missing",
    }
    assert ports.apply.await_args.kwargs["ports"].register_path == str(dest)
    ports.clone.assert_awaited_once_with(CLONE_URL, dest)
    assert report["mode"] == "bootstrap"
    assert report["url"] == HTML_URL
    assert [(s["name"], s["status"]) for s in (report["steps"][0], report["steps"][-1])] == [
        ("create_repo", "applied"), ("clone", "applied"),
    ]


@pytest.mark.asyncio
async def test_creation_default_branch_mismatch_is_drift(ports):
    ports.github.created["default_branch"] = "master"
    await _run(ports, options=ApplyOptions(apply=True, default_branch="main"))

    audit, = ports.apply.await_args.args
    assert next(c for c in audit["checks"] if c["name"] == "default_branch") == {
        "name": "default_branch", "status": "drift", "detail": "default branch is master, expected main",
        "fix": "set the repo default branch to main",
    }


@pytest.mark.asyncio
async def test_creation_error_skips_defaults_without_cloning(ports, tmp_path):
    ports.github.create_error = GithubClientError("creation forbidden")
    report = await _run(ports, options=ApplyOptions(apply=True), local_dir=str(tmp_path / "checkout"))
    assert report["failed"] == ["create_repo"]
    assert report["steps"][0] == {"name": "create_repo", "status": "failed", "detail": "creation forbidden"}
    assert report["steps"][1:] == [
        {"name": name, "status": "skipped", "detail": "repo not created"} for name in STEP_NAMES
    ]
    assert [call[0] for call in ports.github.calls] == ["get_repo", "create_repo"]
    ports.apply.assert_not_awaited()
    ports.clone.assert_not_awaited()


@pytest.mark.asyncio
async def test_clone_failure_does_not_hide_successful_creation(ports, tmp_path):
    ports.clone.side_effect = OSError("clone failed")
    ports.github.created["allow_merge_commit"] = True
    dest = tmp_path / "checkout"
    options = ApplyOptions(apply=True, register_project=False)
    report = await _run(ports, options=options, local_dir=str(dest))
    audit, = ports.apply.await_args.args
    assert next(c["status"] for c in audit["checks"] if c["name"] == "merge_settings") == "drift"
    assert report["steps"][0]["status"] == "applied"
    assert report["steps"][-1] == {"name": "clone", "status": "failed", "detail": "clone failed"}
    assert report["failed"] == ["clone"]
    assert any(str(dest) in step for step in report["next_steps"])


@pytest.mark.asyncio
async def test_clone_failure_downgrades_applied_project_registration(ports, tmp_path):
    ports.clone.side_effect = OSError("clone failed")
    dest = tmp_path / "checkout"
    options = ApplyOptions(apply=True, register_project=True)
    report = await _run(ports, options=options, local_dir=str(dest))

    registration = next(step for step in report["steps"] if step["name"] == "project_registration")
    assert registration["status"] == "failed"
    assert "Path was registered, but the clone failed." in registration["detail"]
    assert f"Clone {REPO} manually into {dest}." in registration["detail"]
    assert report["failed"] == ["project_registration", "clone"]
    assert "project_registration" not in report["defaults_applied"]
    assert report["project_registered"] is False
    assert any(f"Clone {REPO} manually into {dest}." in step for step in report["next_steps"])


@pytest.fixture
def github_api(monkeypatch):
    client = GithubClient(token="test")
    resp = SimpleNamespace(json=lambda: {"raw": True})
    repos = SimpleNamespace(
        async_create_for_authenticated_user=AsyncMock(return_value=resp),
        async_create_in_org=AsyncMock(return_value=resp),
        async_create_or_update_file_contents=AsyncMock(return_value=resp),
    )
    monkeypatch.setattr(client, "_client", lambda: SimpleNamespace(rest=SimpleNamespace(repos=repos)))
    monkeypatch.setattr(client, "get_authenticated_user_login", AsyncMock(return_value="Tolldog"))
    return client, repos


@pytest.mark.asyncio
@pytest.mark.parametrize(("owner", "visibility", "fields"), [
    ("tolldog", "private", {"private": True}),
    ("tolldog", "public", {"private": False}),
    ("my-org", "internal", {"visibility": "internal"}),
])
async def test_create_repo_selects_user_or_organization_endpoint(github_api, owner, visibility, fields):
    client, repos = github_api
    result = await client.create_repo(owner, "example", description="new", visibility=visibility, **SQUASH_ONLY)
    data = {"name": "example", "description": "new", "auto_init": False, **fields, **SQUASH_ONLY}
    if owner == "tolldog":
        repos.async_create_for_authenticated_user.assert_awaited_once_with(data=data)
        repos.async_create_in_org.assert_not_awaited()
    else:
        repos.async_create_in_org.assert_awaited_once_with(org=owner, data=data)
        repos.async_create_for_authenticated_user.assert_not_awaited()
    assert result == {"raw": True}


@pytest.mark.asyncio
async def test_create_repo_does_not_expose_an_internal_repo_as_public(github_api):
    client, repos = github_api
    with pytest.raises(GithubClientError, match="internal visibility"):
        await client.create_repo("tolldog", "example", description="", visibility="internal", **SQUASH_ONLY)
    repos.async_create_for_authenticated_user.assert_not_awaited()
    repos.async_create_in_org.assert_not_awaited()


@pytest.mark.asyncio
async def test_put_file_sends_base64_utf8_without_overwrite_sha(github_api):
    client, repos = github_api
    result = await client.put_file(REPO, "README.md", "café\n", message="initialize", branch="trunk")
    repos.async_create_or_update_file_contents.assert_awaited_once_with(
        owner="tolldog", repo="khonliang-foo", path="README.md",
        data={"content": "Y2Fmw6kK", "message": "initialize", "branch": "trunk"},
    )
    assert result == {"raw": True}
