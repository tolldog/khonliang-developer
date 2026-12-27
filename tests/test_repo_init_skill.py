"""Exercise the bus-facing repo_init skill without making external writes."""

from unittest.mock import AsyncMock

import httpx
import pytest
from khonliang_bus.testing import AgentTestHarness

from developer import repo_init_apply, repo_init_bootstrap
from developer.agent import DeveloperAgent
from developer.repo_init import RepoInitError

REMOTE = "https://github.com/tolldog/khonliang-foo"
LOCAL_DIR = "/tmp/khonliang-foo"
REPO = "tolldog/khonliang-foo"


@pytest.fixture
def harness(temp_config_file, tmp_path):
    config = temp_config_file({"db_path": str(tmp_path / "k.db")})
    return AgentTestHarness(DeveloperAgent, config_path=str(config))


@pytest.fixture
def repo_operations(harness, monkeypatch):
    github = object()
    monkeypatch.setattr(harness.agent, "_github_client", lambda: github)
    bootstrap = AsyncMock(return_value={"mode": "bootstrap", "repo": REPO})
    reconcile = AsyncMock(return_value={"mode": "reconcile", "repo": REPO})
    monkeypatch.setattr(repo_init_bootstrap, "bootstrap_repo", bootstrap)
    monkeypatch.setattr(repo_init_apply, "reconcile_repo", reconcile)
    return github, bootstrap, reconcile


def test_repo_init_is_advertised_as_plan_only_by_default(harness):
    skill = next(skill for skill in harness.agent.register_skills() if skill.name == "repo_init")
    assert skill.parameters["apply"]["default"] is False
    assert "only when apply=true" in skill.description


@pytest.mark.asyncio
@pytest.mark.parametrize(("extra_args", "apply"), [({}, False), ({"apply": True}, True)])
async def test_bootstrap_forwards_apply_opt_in(harness, repo_operations, extra_args, apply):
    github, bootstrap, reconcile = repo_operations
    result = await harness.call("repo_init", {"name": " khonliang-foo ", **extra_args})

    bootstrap.assert_awaited_once_with(
        name="khonliang-foo",
        github=github,
        webhook_install=harness.agent._bus_webhook_install,
        projects=harness.agent.pipeline.projects,
        options=repo_init_apply.ApplyOptions(apply=apply),
        visibility="public",
        local_dir="",
    )
    reconcile.assert_not_called()
    assert result == {"mode": "bootstrap", "repo": REPO}


@pytest.mark.asyncio
async def test_reconcile_forwards_normalized_options_and_ports(harness, repo_operations):
    github, bootstrap, reconcile = repo_operations
    result = await harness.call("repo_init", {
        "remote_url": f" {REMOTE} ",
        "local_dir": f" {LOCAL_DIR} ",
        "description": " Repository setup ",
        "default_branch": " Release ",
        "template": " Go ",
        "project_slug": " other ",
        "install_webhook": "false",
        "enforce_pr_workflow": False,
        "register_project": "off",
        "enable_copilot_review": False,
    })

    reconcile.assert_awaited_once_with(
        remote_url=REMOTE,
        local_dir=LOCAL_DIR,
        github=github,
        webhook_audit=harness.agent._bus_webhook_audit,
        webhook_install=harness.agent._bus_webhook_install,
        projects=harness.agent.pipeline.projects,
        options=repo_init_apply.ApplyOptions(
            apply=False,
            description="Repository setup",
            default_branch="Release",
            template="go",
            project_slug="other",
            install_webhook=False,
            enforce_pr_workflow=False,
            register_project=False,
            enable_copilot_review=False,
        ),
    )
    bootstrap.assert_not_called()
    assert result == {"mode": "reconcile", "repo": REPO}


@pytest.mark.asyncio
@pytest.mark.parametrize(("args", "error"), [
    ({"name": "khonliang-foo", "remote_url": REMOTE, "local_dir": LOCAL_DIR}, "exactly one"),
    ({}, "exactly one"),
    ({"remote_url": REMOTE}, "local_dir is required"),
])
async def test_invalid_mode_arguments_prevent_operations(harness, repo_operations, args, error):
    _, bootstrap, reconcile = repo_operations
    result = await harness.call("repo_init", args)

    assert error in result["error"]
    bootstrap.assert_not_called()
    reconcile.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("args", "mode", "message"), [
    ({"name": "khonliang-foo"}, "bootstrap", "repository already exists"),
    ({"remote_url": REMOTE, "local_dir": LOCAL_DIR}, "reconcile", "clone differs from HEAD"),
])
async def test_repo_init_refusals_become_error_dicts(harness, repo_operations, args, mode, message):
    _, bootstrap, reconcile = repo_operations
    operation = bootstrap if mode == "bootstrap" else reconcile
    operation.side_effect = RepoInitError(message)

    assert await harness.call("repo_init", args) == {"error": message}


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "body", "expected"), [
    (201, {"action": "created", "repo": REPO, "hook_id": 123, "orphans": []},
     {"action": "created", "repo": REPO, "hook_id": 123, "orphans": []}),
    (503, {"detail": "unavailable"}, {"error": "HTTP 503: unavailable"}),
    (503, {"action": "created"}, {"error": "HTTP 503: bus error"}),
])
async def test_bus_webhook_install_posts_and_normalizes_response(harness, monkeypatch, status, body, expected):
    post = AsyncMock(return_value=httpx.Response(status, json=body))
    monkeypatch.setattr(harness.agent._http, "post", post)

    assert await harness.agent._bus_webhook_install(REPO) == expected
    post.assert_awaited_once_with(
        f"{harness.agent.bus_url.rstrip('/')}/v1/webhooks/manage/install",
        json={"repo": REPO, "dry_run": False},
    )
