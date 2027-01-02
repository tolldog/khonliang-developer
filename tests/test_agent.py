"""Tests for the native DeveloperAgent using the bus-lib testing harness."""

from __future__ import annotations

import asyncio
import json
import os

import pytest
from khonliang_bus.testing import AgentTestHarness
from developer.agent import DeveloperAgent


@pytest.fixture
def harness(temp_config_file, tmp_path):
    return AgentTestHarness(
        DeveloperAgent, config_path=str(temp_config_file({
            "host_workspace_root": str(tmp_path / "workspaces"), "check_backend": "none",
        })),
    )


# -- skills --

def test_handler_skill_consistency(harness):
    """Set-symmetry check between advertised Skills and @handler methods.

    Replaces a hardcoded count + name set that had to be bumped on every
    PR; catches real registration bugs (advertised skill that 404s,
    handler invisible to discovery) the count check could not.

    Uses harness.all_skill_names (subclass register_skills plus
    BaseAgent built-ins like the default health_check) and
    harness.handler_names — public AgentTestHarness accessors added in
    khonliang-bus-lib PR #18.
    """
    skill_names = harness.all_skill_names
    handler_names = harness.handler_names

    skills_without_handler = sorted(skill_names - handler_names)
    handlers_without_skill = sorted(handler_names - skill_names)

    assert not skills_without_handler, (
        "Skill(s) declared in register_skills with no matching @handler: "
        f"{skills_without_handler}"
    )
    assert not handlers_without_skill, (
        "@handler method(s) with no corresponding Skill registration: "
        f"{handlers_without_skill}"
    )


@pytest.mark.asyncio
async def test_welcome_includes_workflow_guides(harness):
    """fr_khonliang-developer_fa644d9c: welcome carries feature_cycle +
    bug_triage guides at brief/full, omits them at compact, and every
    referenced skill exists in developer's registry."""
    brief = await harness.call("welcome", {})
    guide_list = brief["workflow_guides"]
    names = [g["name"] for g in guide_list]
    assert len(names) == len(set(names))
    assert {"feature_cycle", "bug_triage"} <= set(names)
    for guide in guide_list:
        assert guide["summary"]
        assert guide["steps"]
        assert all(s["do"] and s["skills"] for s in guide["steps"])

    full = await harness.call("welcome", {"detail": "full"})
    assert full["workflow_guides"] == brief["workflow_guides"]

    compact = await harness.call("welcome", {"detail": "compact"})
    assert "workflow_guides" not in compact

    bad = await harness.call("welcome", {"detail": "bogus"})
    assert set(bad) == {"error"}

    registry = harness.all_skill_names
    referenced = {
        name
        for guide in guide_list
        for name in [
            *guide.get("related_skills", []),
            *(n for step in guide["steps"] for n in step["skills"]),
        ]
    }
    assert referenced
    assert referenced <= registry, sorted(referenced - registry)


def test_read_spec_skill(harness):
    harness.assert_skill_exists("read_spec", description="spec file")


def test_list_specs_skill(harness):
    harness.assert_skill_exists("list_specs", description="Discover")


def test_traverse_milestone_skill(harness):
    harness.assert_skill_exists("traverse_milestone", description="milestone")


def test_get_fr_skill(harness):
    harness.assert_skill_exists("get_fr", description="developer")


def test_list_frs_skill(harness):
    harness.assert_skill_exists("list_frs", description="developer")


def test_get_paper_context_skill(harness):
    harness.assert_skill_exists("get_paper_context", description="researcher")


def test_fr_candidates_from_concepts_skill(harness):
    harness.assert_skill_exists("fr_candidates_from_concepts", description="concept bundles")


def test_integration_scanner_skills(harness):
    harness.assert_skill_exists(
        "suggest_integration_points", description="adoption sites",
    )
    harness.assert_skill_exists(
        "distill_integration_points", description="Re-project",
    )


def test_project_ecosystem_skill_registered(harness):
    harness.assert_skill_exists("project_ecosystem", description="ecosystem")


@pytest.mark.asyncio
async def test_project_ecosystem_handler_brief_no_live(harness, tmp_path):
    # Exercise the handler end-to-end with `include_live=False` so we
    # don't hit the bus — covers: detail normalization, start_dir resolution,
    # sibling-prefix derivation, response shape.
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo-root"\n'
        '[tool.setuptools.packages.find]\ninclude = ["demo_root*"]\n'
    )
    result = await harness.call("project_ecosystem", {
        "start_dir": str(tmp_path),
        "include_live": False,
        "detail": "  BRIEF  ",  # also tests detail normalization
    })
    assert result["project"] == "demo-root"
    assert "repos" in result
    assert result["agents"]["live"] == []  # live was skipped
    assert "health_summary" in result


@pytest.mark.asyncio
async def test_project_ecosystem_handler_rejects_unknown_detail(harness, tmp_path):
    # Unknown detail must fall back to 'brief' (not error, not produce
    # undocumented response shape).
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "d"\n')
    result = await harness.call("project_ecosystem", {
        "start_dir": str(tmp_path),
        "include_live": False,
        "detail": "nonsense",
    })
    # brief shape has the top-level keys:
    assert "project" in result
    assert "domain" in result
    assert "agents" in result


@pytest.mark.asyncio
async def test_project_ecosystem_handler_include_live_string_false(harness, tmp_path):
    # _bool_arg regression: include_live='false' should NOT trigger the
    # bus fetch path. If this broke, the fetch would either succeed
    # (against dev bus) or fail noisily.
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\n')
    for falsey in ("false", "0", ""):
        result = await harness.call("project_ecosystem", {
            "start_dir": str(tmp_path),
            "include_live": falsey,
        })
        assert result["agents"]["live"] == []


@pytest.mark.asyncio
async def test_project_ecosystem_handler_strips_whitespace_args(harness, tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "whitespace-strip"\n')
    # Whitespace-only start_dir / sibling_prefix must be treated as unset,
    # not as literal paths.
    result = await harness.call("project_ecosystem", {
        "start_dir": "   ",
        "sibling_prefix": "   ",
        "include_live": False,
    })
    # With start_dir stripped to empty, the handler falls back to
    # config.projects['developer'].repo (or cwd). Either way it finds A
    # pyproject — the test just asserts we don't crash and produce a
    # structured response.
    assert "project" in result


def test_pr_ready_skill(harness):
    harness.assert_skill_exists("pr_ready", description="merge readiness")


def test_milestone_skills(harness):
    harness.assert_skill_exists("propose_milestone_from_work_unit", description="milestone")
    harness.assert_skill_exists("get_milestone", description="milestone")
    harness.assert_skill_exists("list_milestones", description="milestone")
    harness.assert_skill_exists("draft_spec_from_milestone", description="draft spec")
    harness.assert_skill_exists("review_milestone_scope", description="duplicate")
    harness.assert_skill_exists("prepare_development_handoff", description="handoff")
    harness.assert_skill_exists("migrate_frs_from_researcher", description="migration")


def test_milestone_lifecycle_skills(harness):
    harness.assert_skill_exists("update_milestone_status", description="lifecycle")
    harness.assert_skill_exists("supersede_milestone", description="superseded")
    harness.assert_skill_exists("update_milestone_frs", description="bundle")
    harness.assert_skill_exists("delete_milestone", description="delete")


def test_milestone_creation_skills_document_response_shape(harness):
    """Milestone-creation skills nest the new id under
    ``result.milestone.id`` rather than at the top level — the dogfood
    finding that promoted ``fr_developer_9cbbccfc`` was a caller
    guessing ``result.id`` / ``result.milestone_id`` and getting
    ``None`` for 11 milestones in a row before dumping the raw
    response. Until ``Skill.output_contract.schema`` is plumbed
    through the bus-lib ``handle_help`` aspect surface, the response
    shape lives inline in each skill's ``description`` so callers
    reading ``developer.help(skill_names=[...], aspect='help')`` see
    the canonical key path alongside the parameters list. This guard
    asserts the cited skills carry the documented shape so the doc
    can't drift away from the implementation. PR for
    ``fr_developer_9cbbccfc``.
    """
    skills_by_name = {s.name: s for s in harness.agent.register_skills()}

    # The original dogfood example: the caller's batch script tried
    # `result.get('milestone_id') or result.get('id') or
    # result.get('ms_id')` and got '?' for 11 milestones until the
    # raw shape was dumped. The doc string MUST mention
    # `result.milestone.id` so the next caller doesn't repeat the
    # round-trip.
    propose = skills_by_name["propose_milestone_from_work_unit"].description
    assert "result.milestone.id" in propose, propose
    assert "Returns" in propose, propose

    handoff = skills_by_name["prepare_development_handoff"].description
    assert "result.milestone.id" in handoff, handoff
    # `prepare_development_handoff` returns a richer envelope; its
    # doc should also mention the top-level keys callers route on
    # (status, draft_spec) so they don't have to discover those by
    # inspecting a sample response either.
    assert "status" in handoff
    assert "draft_spec" in handoff

    supersede = skills_by_name["supersede_milestone"].description
    assert "result.milestone" in supersede, supersede
    # The superseding milestone id appears at
    # ``result.milestone.superseded_by``; the doc should call that
    # out so callers don't have to chase it.
    assert "superseded_by" in supersede


def test_session_checkpoint_skills(harness):
    harness.assert_skill_exists("create_session_checkpoint", description="checkpoint")
    harness.assert_skill_exists("resume_session_checkpoint", description="launch briefing")


def test_repo_hygiene_skills(harness):
    harness.assert_skill_exists("audit_repo_hygiene", description="hygiene")
    harness.assert_skill_exists("apply_repo_hygiene_plan", description="hygiene")


# -- collaborations --

def test_collaborations_declared(harness):
    assert "evaluate_spec_against_corpus" in harness.collaboration_names


def test_evaluate_spec_requires_researcher(harness):
    harness.assert_collaboration_exists(
        "evaluate_spec_against_corpus",
        requires={"researcher": ">=0.1.0"},
    )


# -- git_* handler tests (fr_developer_e778b9bf) --
#
# Integration-style: use a temp git repo fixture and drive the full handler
# path (arg parsing, GitClient invocation, error mapping, dict return).


@pytest.fixture
def unregistered_git_repo(tmp_path):
    # Use a subdir so we don't collide with the temp_config_file fixture
    # which writes config.yaml into the same tmp_path; git would see it
    # as untracked and the status tests would fail spuriously.
    import subprocess as _sub
    repo_dir = tmp_path / "gitrepo"
    repo_dir.mkdir()

    def _g(*args):
        _sub.run(["git", *args], cwd=str(repo_dir), check=True,
                 stdout=_sub.DEVNULL, stderr=_sub.DEVNULL)

    _g("init", "-b", "main")
    _g("config", "user.email", "t@example.com")
    _g("config", "user.name", "T")
    (repo_dir / "a.txt").write_text("first\n")
    _g("add", "a.txt")
    _g("commit", "-m", "initial")
    return repo_dir


@pytest.fixture
def git_repo(harness, unregistered_git_repo):
    harness.agent.pipeline.dev_repos.register("git-test", str(unregistered_git_repo))
    return unregistered_git_repo


@pytest.mark.asyncio
async def test_git_status_handler_clean(harness, git_repo):
    result = await harness.call("git_status", {"cwd": str(git_repo)})
    assert result["branch"] == "main"
    assert result["is_dirty"] is False
    assert result["modified"] == []


@pytest.mark.asyncio
async def test_git_status_handler_requires_cwd(harness):
    result = await harness.call("git_status", {"cwd": ""})
    assert "error" in result
    assert "cwd is required" in result["error"]


@pytest.mark.asyncio
async def test_git_status_handler_refuses_an_unregistered_repo(harness, unregistered_git_repo):
    result = await harness.call("git_status", {"cwd": str(unregistered_git_repo)})
    assert result == {"error": "cwd_not_allowed"}


@pytest.mark.asyncio
async def test_git_log_handler(harness, git_repo):
    result = await harness.call("git_log", {"cwd": str(git_repo), "limit": 5})
    assert result["count"] == 1
    assert result["commits"][0]["message"] == "initial"


@pytest.mark.asyncio
async def test_git_log_handler_non_int_limit_defaults(harness, git_repo):
    """Non-integer limit shouldn't crash the handler."""
    result = await harness.call("git_log", {"cwd": str(git_repo), "limit": "not-a-number"})
    assert "commits" in result  # returned successfully with default


@pytest.mark.asyncio
async def test_git_branches_handler(harness, git_repo):
    result = await harness.call("git_branches", {"cwd": str(git_repo)})
    assert result["count"] >= 1
    names = {b["name"] for b in result["branches"]}
    assert "main" in names


@pytest.mark.asyncio
async def test_git_diff_handler(harness, git_repo):
    (git_repo / "a.txt").write_text("changed\n")
    result = await harness.call("git_diff", {"cwd": str(git_repo)})
    assert "a.txt" in result["diff"]


@pytest.mark.asyncio
async def test_git_commit_handler(harness, git_repo):
    (git_repo / "b.txt").write_text("new\n")
    import subprocess as _sub
    _sub.run(["git", "add", "b.txt"], cwd=str(git_repo), check=True)
    result = await harness.call("git_commit", {
        "cwd": str(git_repo), "message": "add b", "allow_main": "false",
    })
    assert "protected branch" in result["error"]
    result = await harness.call("git_commit", {
        "cwd": str(git_repo), "message": "add b", "allow_main": True,
    })
    assert result["message"] == "add b"
    assert result["sha"]


@pytest.mark.asyncio
async def test_git_commit_handler_empty_staging_returns_error(harness, git_repo):
    result = await harness.call("git_commit", {
        "cwd": str(git_repo), "message": "nothing", "allow_main": True,
    })
    assert "error" in result
    assert "no staged" in result["error"].lower()


@pytest.mark.asyncio
async def test_git_stage_and_unstage_handlers(harness, git_repo):
    (git_repo / "stage-me.txt").write_text("x\n")
    staged = await harness.call("git_stage", {
        "cwd": str(git_repo),
        "paths": "stage-me.txt",
    })
    assert staged["staged"] == ["stage-me.txt"]

    status = await harness.call("git_status", {"cwd": str(git_repo)})
    assert "stage-me.txt" in status["staged"]

    unstaged = await harness.call("git_unstage", {
        "cwd": str(git_repo),
        "paths": ["stage-me.txt"],
    })
    assert unstaged["unstaged"] == ["stage-me.txt"]

    status = await harness.call("git_status", {"cwd": str(git_repo)})
    assert "stage-me.txt" in status["untracked"]


@pytest.mark.asyncio
async def test_git_checkout_create_and_delete_branch_handlers(harness, git_repo):
    created = await harness.call("git_create_branch", {
        "cwd": str(git_repo),
        "name": "feat/created",
    })
    assert created["branch"] == "feat/created"

    checked = await harness.call("git_checkout", {
        "cwd": str(git_repo),
        "ref": "feat/switched",
        "new_branch": True,
    })
    assert checked["branch"] == "feat/switched"

    await harness.call("git_checkout", {"cwd": str(git_repo), "ref": "main"})
    deleted = await harness.call("git_delete_branch", {
        "cwd": str(git_repo),
        "name": "feat/switched",
    })
    assert deleted == {"deleted": "feat/switched", "force": False}


@pytest.mark.asyncio
async def test_git_show_and_rev_parse_handlers(harness, git_repo):
    shown = await harness.call("git_show", {"cwd": str(git_repo), "ref": "HEAD"})
    assert shown["message"] == "initial"
    assert shown["sha"]

    parsed = await harness.call("git_rev_parse", {"cwd": str(git_repo), "ref": "HEAD"})
    assert parsed["ref"] == "HEAD"
    assert parsed["sha"] == shown["sha"]


@pytest.mark.asyncio
async def test_git_fetch_handler_with_local_remote(harness, git_repo, tmp_path):
    import subprocess as _sub

    remote = tmp_path / "remote.git"
    _sub.run(["git", "init", "--bare", str(remote)], check=True,
             stdout=_sub.DEVNULL, stderr=_sub.DEVNULL)
    _sub.run(["git", "remote", "add", "origin", str(remote)], cwd=str(git_repo), check=True)

    result = await harness.call("git_fetch", {"cwd": str(git_repo)})
    assert result == {"remote": "origin"}


@pytest.mark.asyncio
async def test_git_pull_and_push_handlers(harness, git_repo, monkeypatch):
    from git.cmd import Git as _GitCmd

    pull_calls: list[tuple] = []
    push_calls: list[tuple] = []

    def fake_pull(self_git, *args, **kwargs):
        pull_calls.append(args)
        return ""

    def fake_push(self_git, *args, **kwargs):
        push_calls.append(args)
        return ""

    monkeypatch.setattr(_GitCmd, "pull", fake_pull, raising=False)
    monkeypatch.setattr(_GitCmd, "push", fake_push, raising=False)

    pulled = await harness.call("git_pull", {
        "cwd": str(git_repo),
        "remote": "origin",
        "branch": "main",
    })
    assert pulled["branch"] == "main"
    assert pull_calls == [("--ff-only", "origin", "main")]

    pushed = await harness.call("git_push", {
        "cwd": str(git_repo),
        "remote": "origin",
        "branch": "main",
        "set_upstream": True,
        # Test concern is the push pathway, not the new
        # protected-branch guard — opt past it explicitly.
        "allow_main": True,
    })
    assert pushed == {
        "remote": "origin",
        "branch": "main",
        "force": False,
        "set_upstream": True,
    }
    assert push_calls == [("-u", "origin", "main")]


@pytest.mark.asyncio
async def test_git_stage_handler_requires_paths(harness, git_repo):
    result = await harness.call("git_stage", {"cwd": str(git_repo), "paths": ""})
    assert "error" in result
    assert "paths are required" in result["error"]


@pytest.mark.asyncio
async def test_git_stage_handler_treats_none_paths_as_missing(harness, git_repo):
    result = await harness.call("git_stage", {"cwd": str(git_repo), "paths": None})
    assert "error" in result
    assert "paths are required" in result["error"]


@pytest.mark.asyncio
async def test_git_push_handler_refuses_main_without_allow_main(harness, git_repo):
    """Bus skill must surface the GitGuardError as a clean error
    envelope, not crash. Recovery path is mentioned in the message.
    """
    result = await harness.call("git_push", {
        "cwd": str(git_repo),
        "remote": "origin",
        "branch": "main",
    })
    assert "error" in result
    assert "protected branch" in result["error"]


@pytest.mark.asyncio
async def test_git_stage_handler_refuses_wildcard_without_allow_all(harness, git_repo):
    result = await harness.call("git_stage", {
        "cwd": str(git_repo),
        "paths": ".",
    })
    assert "error" in result
    assert "wildcard" in result["error"]


@pytest.mark.asyncio
async def test_git_commit_handler_refuses_branch_hint_mismatch(harness, git_repo):
    (git_repo / "x.txt").write_text("x\n")
    import subprocess as _sub
    _sub.run(["git", "add", "x.txt"], cwd=str(git_repo), check=True)
    result = await harness.call("git_commit", {
        "cwd": str(git_repo),
        "message": "subject",
        "branch_hint": "some-other-branch",
    })
    assert "error" in result
    assert "branch_hint mismatch" in result["error"]


@pytest.mark.asyncio
async def test_git_pr_commit_push_handler_happy_path(harness, git_repo, monkeypatch):
    import subprocess as _sub
    from git.cmd import Git as _GitCmd

    _sub.run(["git", "checkout", "-b", "feat/x"], cwd=str(git_repo), check=True,
             stdout=_sub.DEVNULL, stderr=_sub.DEVNULL)
    (git_repo / "y.txt").write_text("y\n")
    push_calls: list[tuple] = []

    def fake_push(self_git, *args, **kwargs):
        push_calls.append(args)
        return ""

    monkeypatch.setattr(_GitCmd, "push", fake_push, raising=False)

    result = await harness.call("git_pr_commit_push", {
        "cwd": str(git_repo),
        "branch": "feat/x",
        "message": "add y",
        "paths": "y.txt",
        "set_upstream": True,
    })
    assert result["commit"]["message"] == "add y"
    assert result["push"]["branch"] == "feat/x"
    assert push_calls == [("-u", "origin", "feat/x")]


@pytest.mark.asyncio
async def test_git_pr_commit_push_handler_refuses_main(harness, git_repo):
    """Composite skill rejects a protected target before any side effect."""
    result = await harness.call("git_pr_commit_push", {
        "cwd": str(git_repo),
        "branch": "main",
        "message": "subject",
        "paths": "x.txt",
    })
    assert "error" in result
    assert "protected" in result["error"]


# -- PR-iteration composites (fr_developer_35fe69af) --


def test_pr_review_loop_skills_registered(harness):
    harness.assert_skill_exists("request_copilot_review", description="Copilot")
    harness.assert_skill_exists("maybe_update_pr", description="Copilot")
    harness.assert_skill_exists("merge_pr", description="Squash-merge")


@pytest.mark.asyncio
async def test_request_copilot_review_handler_requires_args(harness):
    result = await harness.call("request_copilot_review", {"repo": "", "pr_number": 1})
    assert "error" in result


@pytest.mark.asyncio
async def test_request_copilot_review_handler_delegates_to_github_client(harness, monkeypatch):
    import developer.github_client as gh_mod

    calls = []

    class _FakeClient:
        async def request_copilot_review(self, repo, pr_number):
            calls.append((repo, pr_number))
            return {"requested": True, "already_requested": False, "pr_node_id": "PR_x"}

    monkeypatch.setattr(gh_mod, "GithubClient", _FakeClient)

    result = await harness.call("request_copilot_review", {
        "repo": "o/n", "pr_number": 84,
    })
    assert result == {"requested": True, "already_requested": False, "pr_node_id": "PR_x"}
    assert calls == [("o/n", 84)]


@pytest.mark.asyncio
async def test_request_copilot_review_handler_surfaces_client_error(harness, monkeypatch):
    import developer.github_client as gh_mod

    class _FakeClient:
        async def request_copilot_review(self, repo, pr_number):
            raise gh_mod.GithubClientError("boom")

    monkeypatch.setattr(gh_mod, "GithubClient", _FakeClient)

    result = await harness.call("request_copilot_review", {"repo": "o/n", "pr_number": 84})
    assert result == {"error": "boom"}


@pytest.mark.asyncio
async def test_maybe_update_pr_handler_requires_args(harness):
    result = await harness.call("maybe_update_pr", {"cwd": "", "branch": "x"})
    assert "error" in result


@pytest.mark.asyncio
async def test_maybe_update_pr_handler_delegates_to_pr_review_loop(harness, git_repo, monkeypatch):
    import developer.pr_review_loop as loop_mod

    calls = {}

    async def fake_maybe_update_pr(cwd, branch, **kwargs):
        calls["cwd"] = cwd
        calls["branch"] = branch
        calls["kwargs"] = kwargs
        return {"pr_url": "https://github.com/o/n/pull/9", "pr_number": 9,
                "repo": "o/n", "created": True, "committed": True,
                "review_requested": True, "already_requested": False}

    monkeypatch.setattr(loop_mod, "maybe_update_pr", fake_maybe_update_pr)

    result = await harness.call("maybe_update_pr", {
        "cwd": str(git_repo), "branch": "feat/x", "commit_message": "msg",
    })
    assert result["pr_number"] == 9
    assert calls["cwd"] == str(git_repo.resolve())
    assert calls["branch"] == "feat/x"
    assert calls["kwargs"]["commit_message"] == "msg"
    assert calls["kwargs"]["auto_request_review"] is True


@pytest.mark.asyncio
async def test_maybe_update_pr_handler_surfaces_git_guard_error(harness, git_repo, monkeypatch):
    import developer.pr_review_loop as loop_mod
    from developer.git_client import GitGuardError

    async def fake_maybe_update_pr(cwd, branch, **kwargs):
        raise GitGuardError("branch mismatch")

    monkeypatch.setattr(loop_mod, "maybe_update_pr", fake_maybe_update_pr)

    result = await harness.call("maybe_update_pr", {
        "cwd": str(git_repo), "branch": "feat/x",
    })
    assert result == {"error": "branch mismatch"}


@pytest.mark.asyncio
async def test_merge_pr_handler_requires_pr_url(harness):
    result = await harness.call("merge_pr", {"pr_url": ""})
    assert "error" in result


@pytest.mark.asyncio
async def test_merge_pr_handler_delegates_and_passes_fr_sync_hook(harness, monkeypatch):
    import developer.pr_review_loop as loop_mod

    calls = {}

    async def fake_merge_pr_and_sync(pr_url, **kwargs):
        calls["pr_url"] = pr_url
        calls["kwargs"] = kwargs
        return {"repo": "o/n", "pr_number": 9, "merged": True, "sha": "abc",
                "branch": "feat/x", "branch_deleted": True}

    monkeypatch.setattr(loop_mod, "merge_pr_and_sync", fake_merge_pr_and_sync)

    result = await harness.call("merge_pr", {
        "pr_url": "https://github.com/o/n/pull/9",
    })
    assert result["merged"] is True
    assert calls["pr_url"] == "https://github.com/o/n/pull/9"
    # The composite must wire the same FR auto-completion hook the PR
    # watcher uses for merge-observed FR syncing — not a second,
    # divergent mechanism.
    assert calls["kwargs"]["on_merged"] == harness.agent._sync_fr_status_on_merge


@pytest.mark.asyncio
async def test_merge_pr_handler_surfaces_pr_url_parse_error(harness):
    result = await harness.call("merge_pr", {"pr_url": "not-a-url"})
    assert "error" in result
    assert "not a recognized GitHub PR URL" in result["error"]


@pytest.mark.asyncio
async def test_git_push_rejects_implicit_detached_head(harness, git_repo, monkeypatch):
    import subprocess as _sub
    from git.cmd import Git as _GitCmd

    push_calls: list[tuple] = []

    def fake_push(self_git, *args, **kwargs):
        push_calls.append(args)
        return ""

    monkeypatch.setattr(_GitCmd, "push", fake_push, raising=False)
    _sub.run(["git", "checkout", "--detach", "HEAD"], cwd=str(git_repo), check=True,
             stdout=_sub.DEVNULL, stderr=_sub.DEVNULL)

    result = await harness.call("git_push", {
        "cwd": str(git_repo),
        "remote": "origin",
    })
    assert "error" in result
    assert "detached HEAD" in result["error"]
    assert push_calls == []


# -- handlers --

@pytest.mark.asyncio
async def test_read_spec_handler(harness):
    from tests.conftest import SPEC_PATH
    result = await harness.call("read_spec", {"path": str(SPEC_PATH)})
    assert result["fr"] == "fr_developer_28a11ce2"
    assert result["section_count"] > 0
    assert "MS-01" in result["title"]


@pytest.mark.asyncio
async def test_list_specs_handler(harness):
    result = await harness.call("list_specs", {"project": "developer"})
    assert result["count"] >= 1
    assert result["project"] == "developer"


@pytest.mark.asyncio
async def test_list_specs_unknown_project(harness):
    result = await harness.call("list_specs", {"project": "nonexistent"})
    assert result["count"] == 0


@pytest.mark.asyncio
async def test_traverse_milestone_handler(harness):
    from tests.conftest import MILESTONE_PATH
    result = await harness.call("traverse_milestone", {"path": str(MILESTONE_PATH)})
    assert "fr_developer_28a11ce2" in result["fr"]
    assert len(result["specs"]) >= 1
    assert len(result["frs"]) >= 1


@pytest.mark.asyncio
async def test_health_check_handler(harness):
    result = await harness.call("health_check", {})
    assert "db_path" in result
    assert "projects" in result
    assert result["agent_id"] == "developer-test"


@pytest.mark.asyncio
async def test_developer_guide_handler(harness):
    result = await harness.call("developer_guide", {})
    assert "Developer Pipeline Guide" in result["guide"]


# -- structured returns --

@pytest.mark.asyncio
async def test_read_spec_returns_dict(harness):
    """Native handlers return structured dicts, not MCP-formatted strings."""
    from tests.conftest import SPEC_PATH
    result = await harness.call("read_spec", {"path": str(SPEC_PATH)})
    assert isinstance(result, dict)
    assert isinstance(result["sections"], list)
    assert isinstance(result["references"], list)


@pytest.mark.asyncio
async def test_read_spec_full_detail(harness):
    """detail='full' adds 'text' key with the raw markdown body."""
    from tests.conftest import SPEC_PATH
    result = await harness.call("read_spec", {"path": str(SPEC_PATH), "detail": "full"})
    assert "text" in result
    assert isinstance(result["text"], str)
    assert len(result["text"]) > 0


@pytest.mark.asyncio
async def test_read_spec_brief_detail_omits_text(harness):
    """default (brief) detail does not include the raw body."""
    from tests.conftest import SPEC_PATH
    result = await harness.call("read_spec", {"path": str(SPEC_PATH)})
    assert "text" not in result


# -- registration --

def test_registration_metadata(harness):
    reg = harness.registration
    assert reg.agent_type == "developer"
    assert len(reg.collaborations) == 1


def test_parse_concept_bundles():
    from developer.agent import _parse_concept_bundles
    text = """2 concept bundles from 10 papers

Multi-Agent Systems for LLMs (strength: 100%)
  concepts: multi-agent, AutoGen
  Leveraging multi-agent systems to improve LLM performance.

Thought Communication (strength: 60%)
  concepts: thought communication
  Improving multi-agent conversations.
"""
    bundles = _parse_concept_bundles(text)

    assert bundles == [
        {
            "title": "Multi-Agent Systems for LLMs",
            "strength": 100,
            "concepts": ["multi-agent", "AutoGen"],
            "summary": "Leveraging multi-agent systems to improve LLM performance.",
        },
        {
            "title": "Thought Communication",
            "strength": 60,
            "concepts": ["thought communication"],
            "summary": "Improving multi-agent conversations.",
        },
    ]


def test_work_units_skill_exists(harness):
    harness.assert_skill_exists("work_units")


def test_next_work_unit_skill_exists(harness):
    harness.assert_skill_exists("next_work_unit")


# -- handler flow tests (mock self.request) --

@pytest.mark.asyncio
async def test_get_and_list_frs_read_developer_store(harness):
    fr = harness.agent.pipeline.frs.promote(
        target="developer",
        title="Developer-owned FR",
        description="local FR",
        priority="high",
        concept="ownership",
    )

    fetched = await harness.call("get_fr", {"fr_id": fr.id})
    assert fetched["id"] == fr.id

    listed = await harness.call("list_frs", {"target": "developer"})
    assert listed["count"] == 1
    assert listed["frs"][0]["id"] == fr.id


@pytest.mark.asyncio
async def test_update_fr_rejects_status_and_branch(harness):
    """`status` / `branch` were silently dropped while update_fr returned
    the FR as if the edit landed — a caller trusting the response believed
    the FR was in_progress when it was still open. Regression guard for
    bug_developer_51fb98c9.
    """
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Loud FR", description="d",
    )

    result = await harness.call("update_fr", {
        "fr_id": fr.id, "status": "in_progress", "branch": "feat/x",
    })
    assert "error" in result
    assert "status" in result["error"]
    assert "branch" in result["error"]
    assert "update_fr_status" in result["error"]

    # The FR must be untouched — no status flip, no branch assignment.
    unchanged = await harness.call("get_fr_local", {"fr_id": fr.id})
    assert unchanged["status"] == "open"
    assert unchanged["branch"] == ""


@pytest.mark.asyncio
async def test_update_fr_rejects_unknown_junk_key(harness):
    """Any undeclared arg is rejected with the accepted set, not dropped
    silently (bug_developer_51fb98c9 — generic unknown-key guard).
    """
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Junk-arg FR", description="d",
    )

    result = await harness.call("update_fr", {
        "fr_id": fr.id, "totally_bogus": "x",
    })
    assert "error" in result
    assert "totally_bogus" in result["error"]
    # The error lists what update_fr actually edits.
    assert "title" in result["error"]
    assert "notes" in result["error"]
    # Junk-only rejections don't mention the status skill.
    assert "update_fr_status" not in result["error"]

    unchanged = await harness.call("get_fr_local", {"fr_id": fr.id})
    assert unchanged["title"] == "Junk-arg FR"


@pytest.mark.asyncio
async def test_update_fr_supported_edit_still_works(harness):
    """The rejection guard must not break the supported edit path."""
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Old title", description="d",
    )

    result = await harness.call("update_fr", {
        "fr_id": fr.id, "title": "New title", "notes": "retitled",
    })
    assert "error" not in result
    assert result["title"] == "New title"

    fetched = await harness.call("get_fr_local", {"fr_id": fr.id})
    assert fetched["title"] == "New title"
    assert any(
        n.get("notes") == "retitled" for n in fetched["notes_history"]
    )


@pytest.mark.asyncio
async def test_get_fr_local_rejects_id_typo(harness):
    """`id=` instead of `fr_id=` used to be silently dropped, returning
    `{error: 'not found', fr_id: ''}` for an FR that demonstrably existed
    — actively misleading. Regression guard for fr_developer_b297ef26.
    """
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Findable FR", description="d",
    )

    result = await harness.call("get_fr_local", {"id": fr.id})
    assert "error" in result
    assert "id" in result["error"]
    assert "fr_id" in result["error"]
    assert result["error"] != "not found"


@pytest.mark.asyncio
async def test_get_fr_local_follow_redirect_string_false_is_falsy(harness):
    """`bool("false")` is True in Python — a naive cast would treat the
    CLI/bus string "false" as truthy. Regression guard flagged in PR #83
    review: this file already uses `_bool_arg` elsewhere for exactly
    this pitfall (e.g. list_frs_local's `include_all`).
    """
    old = harness.agent.pipeline.frs.promote(
        target="developer", title="Old FR", description="d",
    )
    other = harness.agent.pipeline.frs.promote(
        target="developer", title="Other FR", description="d",
    )
    new = harness.agent.pipeline.frs.merge(
        source_ids=[old.id, other.id], title="New FR", description="d",
    )

    followed = await harness.call("get_fr_local", {
        "fr_id": old.id, "follow_redirect": "false",
    })
    assert followed["id"] == old.id
    assert followed["status"] == "merged"

    redirected = await harness.call("get_fr_local", {
        "fr_id": old.id, "follow_redirect": "true",
    })
    assert redirected["id"] == new.id


@pytest.mark.asyncio
async def test_get_fr_local_rejects_unknown_junk_key(harness):
    result = await harness.call("get_fr_local", {
        "fr_id": "fr_developer_doesnotmatter", "totally_bogus": "x",
    })
    assert "error" in result
    assert "totally_bogus" in result["error"]
    assert "follow_redirect" in result["error"]


@pytest.mark.asyncio
async def test_triage_dogfood_rejects_bug_id_fr_id_link_args(harness):
    """`bug_id=`/`fr_id=` (intended to link a promotion to an existing
    artifact) used to be silently dropped, creating duplicate bug/FR
    records instead of erroring. Regression guard for
    fr_developer_b297ef26.
    """
    dog = harness.agent.pipeline.dogfood.log_dogfood(
        observation="something worth triaging", target="developer",
    )

    result = await harness.call("triage_dogfood", {
        "dog_id": dog.id, "action": "promote_to_fr",
        "fr_id": "fr_developer_alreadyfiled",
    })
    assert "error" in result
    assert "fr_id" in result["error"]
    assert "not supported yet" in result["error"]

    # Refusing loudly must not have created a duplicate FR as a side effect.
    unchanged = harness.agent.pipeline.dogfood.get_dogfood(dog.id)
    assert unchanged.status == "observed"
    assert unchanged.promoted_to == []


@pytest.mark.asyncio
async def test_triage_dogfood_rejects_unknown_junk_key(harness):
    dog = harness.agent.pipeline.dogfood.log_dogfood(
        observation="junk key check", target="developer",
    )

    result = await harness.call("triage_dogfood", {
        "dog_id": dog.id, "action": "dismiss", "totally_bogus": "x",
    })
    assert "error" in result
    assert "totally_bogus" in result["error"]
    assert "target_id" in result["error"]

    # Rejection must not have applied the dismiss as a side effect.
    unchanged = harness.agent.pipeline.dogfood.get_dogfood(dog.id)
    assert unchanged.status == "observed"


@pytest.mark.asyncio
async def test_work_units_from_local_frs(harness):
    """work_units returns ranked units from developer-owned FRs."""
    harness.agent.pipeline.frs.promote(
        target="khonliang",
        title="Thing A",
        description="A",
        priority="high",
        concept="runtime",
    )
    harness.agent.pipeline.frs.promote(
        target="khonliang",
        title="Thing B",
        description="B",
        priority="medium",
        concept="runtime",
    )
    harness.agent.pipeline.frs.promote(
        target="khonliang",
        title="Thing C",
        description="C",
        priority="low",
        concept="runtime",
    )

    result = await harness.call("work_units", {"target": "khonliang"})
    assert result["source"] == "developer_local"
    assert result["count"] == 1
    assert result["work_units"][0]["size"] == 3
    assert result["work_units"][0]["max_priority"] == "high"


@pytest.mark.asyncio
async def test_work_units_are_deterministic_for_equal_rank_groups(harness):
    """Equal-priority work units sort by stable target/concept keys."""
    harness.agent.pipeline.frs.promote(
        target="developer",
        title="Zeta",
        description="Z",
        priority="medium",
        concept="zeta",
    )
    harness.agent.pipeline.frs.promote(
        target="developer",
        title="Alpha",
        description="A",
        priority="medium",
        concept="alpha",
    )

    result = await harness.call("work_units", {"target": "developer"})
    units = result["work_units"]
    assert [u["concept"] for u in units] == ["alpha", "zeta"]
    assert units[0]["name"] == "Developer FR work unit (1 FRs, target: developer, concept: alpha)"
    assert units[1]["name"] == "Developer FR work unit (1 FRs, target: developer, concept: zeta)"
    assert [u["rank"] for u in units] == [1, 2]


@pytest.mark.asyncio
async def test_work_units_title_prefix_groups_by_phase_letter(harness):
    """``cluster_by="title_prefix"`` groups FRs by a leading phase
    code parsed from their title — so a wishlist with deliberately-
    structured titles (``A1:``, ``A2:``, ``B1:``, ``D6:``) doesn't
    get alphabetically sliced across phases. Closes
    ``fr_developer_c6789cdd`` dogfood: 64 ``benchmark-agent`` FRs
    were chunked into 13 alphabetic slices that each mixed phases.
    """
    titles = ["A1: bootstrap_judge", "A2: build venv", "B1: orchestrate",
              "D6: compare_orchestration", "A3: third A"]
    for title in titles:
        harness.agent.pipeline.frs.promote(
            target="benchmark", title=title, description=title.lower(),
            priority="high", concept="benchmark-agent",
        )

    result = await harness.call("work_units", {
        "target": "benchmark",
        "cluster_by": "title_prefix",
        "max_frs": 10,
    })
    assert result["cluster_by"] == "title_prefix"
    units = result["work_units"]
    # One unit per phase letter; all three A FRs in one unit, B alone, D alone.
    phases = [u.get("phase") for u in units]
    assert sorted(phases) == ["A", "B", "D"], phases
    a_unit = next(u for u in units if u.get("phase") == "A")
    a_titles = [fr["description"].split(" → ")[0] for fr in a_unit["frs"]]
    # Sorted by numeric suffix (A1, A2, A3) — not alphabetic on title text.
    assert a_titles == ["A1: bootstrap_judge", "A2: build venv", "A3: third A"]


@pytest.mark.asyncio
async def test_work_units_title_prefix_regex_handles_relaxed_separators(harness):
    """``_TITLE_PHASE_CODE_RE`` accepts colon-without-space, dash, and
    end-of-title (bare ``D7``) as the separator after the digits —
    not just whitespace. Regression guard for PR #68 review pass-1
    finding 1: the original regex required trailing ``\\s`` and
    silently bucketed ``A1:bootstrap_judge`` and ``D7`` (no
    separator) into the uncoded fallback, defeating title_prefix
    clustering for authors who don't put a space after the colon.
    """
    cases = [
        ("A1: with space",       "A"),
        ("A2:no_space",          "A"),  # colon, no space
        ("B1 - dash separator",  "B"),  # space-dash-space
        ("C7",                   "C"),  # bare letter+digits, end of string
    ]
    for title, _phase in cases:
        harness.agent.pipeline.frs.promote(
            target="benchmark", title=title, description="x",
            priority="high", concept="benchmark-agent",
        )
    result = await harness.call("work_units", {
        "target": "benchmark",
        "cluster_by": "title_prefix",
    })
    units = result["work_units"]
    coded_phases = sorted(u["phase"] for u in units if "phase" in u)
    assert coded_phases == ["A", "B", "C"], (
        f"relaxed-separator titles didn't all parse as coded; got "
        f"phases={coded_phases!r}, units={units!r}"
    )
    # No uncoded bucket should exist — every title here matched.
    assert all("phase" in u for u in units), (
        f"some title fell into uncoded bucket: "
        f"{[u for u in units if 'phase' not in u]!r}"
    )


@pytest.mark.asyncio
async def test_work_units_title_prefix_breaks_same_number_ties_by_fr_id(harness):
    """Two FRs sharing the same phase number (e.g. both ``A1:``)
    must order deterministically by ``fr_id``, not by insertion order
    from ``frs.list()``. PR #68 review pass-1 finding 2: the
    original sort key was ``(number,)`` only, so equal-number FRs
    fell back to source order — a deterministic-contract violation.
    """
    harness.agent.pipeline.frs.promote(
        target="benchmark", title="A1: first author",
        description="A1-FIRST",
        priority="high", concept="benchmark-agent",
    )
    harness.agent.pipeline.frs.promote(
        target="benchmark", title="A1: second author",
        description="A1-SECOND",
        priority="high", concept="benchmark-agent",
    )

    result1 = await harness.call("work_units", {
        "target": "benchmark", "cluster_by": "title_prefix", "max_frs": 10,
    })
    result2 = await harness.call("work_units", {
        "target": "benchmark", "cluster_by": "title_prefix", "max_frs": 10,
    })
    a_unit_1 = next(u for u in result1["work_units"] if u.get("phase") == "A")
    a_unit_2 = next(u for u in result2["work_units"] if u.get("phase") == "A")
    # Same ordering on both calls (deterministic).
    assert [fr["fr_id"] for fr in a_unit_1["frs"]] == [
        fr["fr_id"] for fr in a_unit_2["frs"]
    ], "title_prefix sort isn't deterministic on equal phase numbers"
    # And specifically: ordering follows fr_id ascending.
    fr_ids = [fr["fr_id"] for fr in a_unit_1["frs"]]
    assert fr_ids == sorted(fr_ids), (
        f"same-number FRs aren't sorted by fr_id; got {fr_ids!r}"
    )


@pytest.mark.asyncio
async def test_work_units_title_prefix_uncoded_fall_into_synthetic_bucket(harness):
    """FRs whose titles don't carry a leading phase code fall into a
    synthetic last bucket that slices alphabetically per the legacy
    behavior — so a mixed batch (some coded, some not) renders both
    cleanly. PR for fr_developer_c6789cdd."""
    harness.agent.pipeline.frs.promote(
        target="benchmark", title="A1: coded one", description="x",
        priority="high", concept="benchmark-agent",
    )
    harness.agent.pipeline.frs.promote(
        target="benchmark", title="no-code title here", description="y",
        priority="high", concept="benchmark-agent",
    )
    result = await harness.call("work_units", {
        "target": "benchmark",
        "cluster_by": "title_prefix",
    })
    units = result["work_units"]
    phases = [u.get("phase") for u in units]
    # Coded phase first, then None for the synthetic uncoded bucket.
    assert "A" in phases
    assert None in phases  # uncoded bucket has no `phase` key set


@pytest.mark.asyncio
async def test_work_units_alpha_default_preserves_legacy_behavior(harness):
    """``cluster_by`` defaults to ``alpha`` and reproduces the
    pre-existing alphabetic-fr_id slicing — the dogfood-cited bug
    behavior, kept available for callers without phase structure
    in their titles. PR for fr_developer_c6789cdd."""
    for title in ("Zeta task", "Alpha task", "Mu task"):
        harness.agent.pipeline.frs.promote(
            target="developer", title=title, description="x",
            priority="medium", concept="legacy",
        )
    result = await harness.call("work_units", {"target": "developer"})
    assert result["cluster_by"] == "alpha"
    units = result["work_units"]
    # Single unit containing all three (well under max_frs=5), and no
    # ``phase`` key (alpha mode doesn't propagate one).
    assert len(units) == 1
    assert "phase" not in units[0]
    assert {fr["description"].split(" → ")[0] for fr in units[0]["frs"]} == {
        "Zeta task", "Alpha task", "Mu task",
    }


@pytest.mark.asyncio
async def test_work_units_rejects_unknown_cluster_by(harness):
    """Unknown ``cluster_by`` values surface a caller-actionable error
    listing the allowed strategies. PR for fr_developer_c6789cdd."""
    harness.agent.pipeline.frs.promote(
        target="developer", title="x", description="x",
        priority="medium", concept="general",
    )
    result = await harness.call("work_units", {
        "target": "developer",
        "cluster_by": "by_color_of_the_moon",
    })
    assert "error" in result
    assert "cluster_by must be one of" in result["error"]


@pytest.mark.asyncio
async def test_work_units_no_local_frs(harness):
    """work_units no longer falls back to researcher-owned FRs."""
    result = await harness.call("work_units", {"target": "developer"})
    assert result["source"] == "none"
    assert "developer-owned FRs" in result["error"]


@pytest.mark.asyncio
async def test_next_work_unit_returns_top(harness):
    """next_work_unit returns the highest-ranked developer-local unit."""
    harness.agent.pipeline.frs.promote(
        target="developer",
        title="Low",
        description="low",
        priority="low",
        concept="docs",
    )
    harness.agent.pipeline.frs.promote(
        target="developer",
        title="High",
        description="high",
        priority="high",
        concept="runtime",
    )
    harness.agent.pipeline.frs.promote(
        target="developer",
        title="Med",
        description="med",
        priority="medium",
        concept="runtime",
    )
    result = await harness.call("next_work_unit", {"target": "developer"})
    assert "work_unit" in result
    assert result["work_unit"]["max_priority"] == "high"
    assert result["remaining"] == 1


@pytest.mark.asyncio
async def test_work_units_bound_large_concept_groups(harness):
    """work_units splits same-concept FR groups into implementation-sized bundles."""
    for idx in range(6):
        harness.agent.pipeline.frs.promote(
            target="developer",
            title=f"Runtime slice {idx}",
            description=f"slice {idx}",
            priority="medium",
            concept="runtime",
        )

    result = await harness.call("work_units", {"target": "developer", "max_frs": 2})

    assert result["source"] == "developer_local"
    assert result["max_frs"] == 2
    assert result["count"] == 3
    assert [unit["size"] for unit in result["work_units"]] == [2, 2, 2]
    assert all(len(unit["frs"]) <= 2 for unit in result["work_units"])
    assert "slice 1" in result["work_units"][0]["name"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_value", [0, -1])
async def test_work_units_reject_bad_max_frs(harness, bad_value):
    result = await harness.call("work_units", {"max_frs": bad_value})

    assert result == {"error": f"max_frs must be a positive integer, got {bad_value}"}


@pytest.mark.asyncio
async def test_next_work_unit_honors_max_frs(harness):
    for idx in range(3):
        harness.agent.pipeline.frs.promote(
            target="developer",
            title=f"Runtime task {idx}",
            description=f"task {idx}",
            priority="high",
            concept="runtime",
        )

    result = await harness.call("next_work_unit", {"target": "developer", "max_frs": 2})

    assert result["work_unit"]["size"] == 2
    assert len(result["work_unit"]["frs"]) == 2
    assert result["remaining"] == 1
    assert result["max_frs"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_value", [0, -1])
async def test_next_work_unit_rejects_bad_max_frs(harness, bad_value):
    result = await harness.call("next_work_unit", {"max_frs": bad_value})

    assert result == {"error": f"max_frs must be a positive integer, got {bad_value}"}


@pytest.mark.asyncio
async def test_next_work_unit_no_units_returns_error(harness):
    """next_work_unit returns an error dict when no work units are available."""
    result = await harness.call("next_work_unit", {})
    assert "error" in result


@pytest.mark.asyncio
async def test_migrate_frs_from_researcher_skill_preserves_ids(harness, tmp_path):
    import sqlite3
    from tests.test_fr_migration import _SCHEMA, _seed_fr

    researcher_db = tmp_path / "researcher.db"
    conn = sqlite3.connect(str(researcher_db))
    conn.executescript(_SCHEMA)
    conn.commit()
    conn.close()
    _seed_fr(
        str(researcher_db),
        fr_id="fr_developer_aaaaaaaa",
        title="Migrated FR",
        content="description",
        target="developer",
        status_tags=[],
        metadata={
            "concept": "ownership",
            "classification": "app",
            "priority": "high",
            "target": "developer",
        },
    )

    result = await harness.call("migrate_frs_from_researcher", {
        "source_db": str(researcher_db),
        "apply": True,
    })

    assert result["frs_found"] == 1
    assert result["frs_migrated"] == 1
    migrated = await harness.call("get_fr", {"fr_id": "fr_developer_aaaaaaaa"})
    assert migrated["id"] == "fr_developer_aaaaaaaa"
    assert migrated["title"] == "Migrated FR"


@pytest.mark.asyncio
async def test_normalize_legacy_fr_descriptions_handler_dry_run_then_apply(harness):
    blob = (
        '{"target": "autostock", "title": "T", '
        '"description": "Clean text.", "priority": "high"}'
    )
    promoted = await harness.call("promote_fr", {
        "target": "autostock", "title": "T", "description": blob,
    })

    dry = await harness.call("normalize_legacy_fr_descriptions", {})
    assert dry["dry_run"] is True
    assert dry["matched"] == 1
    assert dry["normalized"] == 0
    assert promoted["fr_id"] in dry["ids"]

    unchanged = await harness.call("get_fr", {"fr_id": promoted["fr_id"]})
    assert unchanged["description"] == blob

    applied = await harness.call("normalize_legacy_fr_descriptions", {"apply": True})
    assert applied["dry_run"] is False
    assert applied["normalized"] == 1

    fixed = await harness.call("get_fr", {"fr_id": promoted["fr_id"]})
    assert fixed["description"] == "Clean text."
    assert fixed["raw_description"] == blob
    assert fixed["priority"] == "high"


@pytest.mark.asyncio
async def test_fr_candidates_from_concepts_returns_fr_aware_diff(harness):
    harness.agent.pipeline.frs.promote(
        target="developer",
        title="Existing Multi-Agent Workflow",
        description="Apply multi-agent systems to developer workflow",
        priority="high",
        concept="multi-agent",
    )
    concept_response = {"result": {"result": """2 concept bundles from 10 papers

Multi-Agent Systems for LLMs (strength: 100%)
  concepts: multi-agent, AutoGen
  Leveraging multi-agent systems to improve LLM performance.

Thought Communication (strength: 60%)
  concepts: thought communication
  Improving multi-agent conversations.
"""}}

    async def mock_request(**kwargs):
        assert kwargs["operation"] == "synergize_concepts"
        assert kwargs["timeout"] == 90
        return concept_response

    harness.agent.request = mock_request
    result = await harness.call("fr_candidates_from_concepts", {"target": "developer"})

    assert result["source"] == "researcher.synergize_concepts"
    assert result["bundle_count"] == 2
    assert result["new_count"] == 1
    assert result["existing_match_count"] == 1
    assert result["candidates"][0]["status"] == "existing_match"
    assert result["candidates"][0]["existing_matches"][0]["shared_terms"] == [
        "agent",
        "multi",
        "systems",
    ]
    assert result["candidates"][1]["status"] == "new_candidate"
    assert result["candidates"][1]["priority"] == "medium"


@pytest.mark.asyncio
async def test_draft_fr_from_request_returns_promote_ready_draft(harness):
    """Handler wires brief_on + a code scan into compose_draft and
    returns a draft whose `draft` field is shaped for promote_fr.
    """
    async def mock_request(**kwargs):
        assert kwargs["operation"] == "brief_on"
        assert kwargs["args"]["topic"].startswith("Add a foo_threshold")
        assert kwargs["args"]["in_context_of"] == "reviewer"
        return {"result": {"brief": "Corpus says foo thresholds matter.",
                            "sources": ["paper-A"]}}

    harness.agent.request = mock_request
    result = await harness.call("draft_fr_from_request", {
        "request": "Add a foo_threshold knob to the reviewer.",
        "target": "reviewer",
    })
    assert "error" not in result
    assert "draft_id" in result
    assert result["draft"]["target"] == "reviewer"
    assert result["draft"]["title"].startswith("Add a foo_threshold")
    assert "Corpus says foo thresholds matter." in result["draft"]["description"]
    # Brief sources end up in promote_fr's backing_papers shape.
    assert result["draft"]["backing_papers"] == "paper-A"
    # No FR was written to the store — caller must call promote_fr explicitly.
    listed = await harness.call("list_frs_local", {})
    assert all(
        fr["title"] != result["draft"]["title"] for fr in listed["frs"]
    )


@pytest.mark.asyncio
async def test_draft_fr_from_request_rejects_empty_request(harness):
    result = await harness.call("draft_fr_from_request", {"request": "   "})
    assert result == {"error": "request is required"}


@pytest.mark.asyncio
async def test_draft_fr_from_request_accepts_list_repo_hints(harness, tmp_path):
    """`repo_hints` should accept either a comma-separated string or
    a JSON/list. Stringifying a list to ``"['a.py', 'b.py']"`` would
    have produced bogus hint paths in the prior implementation.
    """
    seen_hints = []

    async def mock_request(**kwargs):
        return {"result": {"brief": "", "sources": []}}

    # Register the target so the scan root resolves — an unknown
    # target skips the scan entirely (no own-repo fallback).
    await harness.call("project_init", {
        "slug": "developer", "repos": str(tmp_path),
    })

    # Replace the scan helper so we can capture what hints reach the
    # composer without depending on a real repo layout.
    import developer.fr_drafting as drafting

    real_scan = drafting.scan_for_evidence

    def spy_scan(repo_root, tokens, *, repo_hints=(), **kw):
        seen_hints.extend(list(repo_hints))
        return real_scan(repo_root, tokens, repo_hints=repo_hints, **kw)

    harness.agent.request = mock_request
    drafting.scan_for_evidence = spy_scan
    try:
        await harness.call("draft_fr_from_request", {
            "request": "Touch a couple of paths.",
            "target": "developer",
            "repo_hints": ["developer/agent.py", "tests/test_agent.py"],
        })
    finally:
        drafting.scan_for_evidence = real_scan

    assert seen_hints == ["developer/agent.py", "tests/test_agent.py"]


@pytest.mark.asyncio
async def test_draft_fr_from_request_unknown_target_skips_scan(harness):
    """An unknown target must not fall back to scanning the developer's
    own repo — that fabricated code_evidence from unrelated files
    (bug_khonliang-developer_3cd31ca5). Expect empty code_evidence and
    a diagnostic naming the unresolvable target.
    """
    async def mock_request(**kwargs):
        return {"result": {"brief": "", "sources": []}}

    harness.agent.request = mock_request
    result = await harness.call("draft_fr_from_request", {
        "request": "Improve typing extensions handling in the pipeline.",
        "target": "no-such-project",
    })
    assert "error" not in result
    assert result["code_evidence"] == []
    assert any(
        "no-such-project" in d and "not resolvable" in d
        for d in result["diagnostics"]
    )


@pytest.mark.asyncio
async def test_draft_fr_from_request_empty_target_scans_own_repo(harness):
    """Empty target is the supported "draft against this repo" workflow
    and must keep scanning the developer's own root — only *unknown
    non-empty* targets skip the scan. The venv/vendored dir filter in
    scan_for_evidence is what makes the self-scan safe again."""
    async def mock_request(**kwargs):
        return {"result": {"brief": "", "sources": []}}

    harness.agent.request = mock_request
    result = await harness.call("draft_fr_from_request", {
        "request": "Improve the pr_watcher poll loop dedupe handling.",
    })
    assert "error" not in result
    assert not any("not resolvable" in d for d in result["diagnostics"])
    # Own-repo scan actually ran and produced first-party evidence;
    # nothing from a venv/vendored tree may appear.
    assert result["code_evidence"]
    assert all(
        ".venv" not in e["path"] and "site-packages" not in e["path"]
        for e in result["code_evidence"]
    )


@pytest.mark.asyncio
async def test_draft_fr_from_request_falls_back_to_configured_project(
    temp_config_file, tmp_path
):
    """A target absent from the project store but present in the
    config.yaml ``projects`` mapping still gets a code scan — only
    truly unknown targets skip it (deployments that never opted into
    the project registry keep their code evidence).
    """
    repo = tmp_path / "reviewer-repo"
    repo.mkdir()
    (repo / "knob.py").write_text("# foo_threshold default\n", encoding="utf-8")
    cfg = temp_config_file({
        "projects": {"reviewer": {"repo": str(repo), "specs_dir": "specs"}},
    })
    harness = AgentTestHarness(DeveloperAgent, config_path=str(cfg))

    async def mock_request(**kwargs):
        return {"result": {"brief": "", "sources": []}}

    harness.agent.request = mock_request
    result = await harness.call("draft_fr_from_request", {
        "request": "Tune the foo_threshold knob.",
        "target": "reviewer",
    })
    assert "error" not in result
    assert any(e["path"] == "knob.py" for e in result["code_evidence"])
    assert not any("not resolvable" in d for d in result["diagnostics"])


@pytest.mark.asyncio
async def test_draft_fr_from_request_rejects_bad_timeout(harness):
    """brief_timeout_s must be a positive finite number."""
    for bad in ("slow", -1, 0, float("inf")):
        result = await harness.call("draft_fr_from_request", {
            "request": "ok",
            "brief_timeout_s": bad,
        })
        assert "error" in result, f"value {bad!r} should be rejected"
        assert "brief_timeout_s" in result["error"]


@pytest.mark.asyncio
async def test_draft_fr_from_request_records_brief_failure_diagnostic(harness):
    async def mock_request(**kwargs):
        raise RuntimeError("bus down")

    harness.agent.request = mock_request
    result = await harness.call("draft_fr_from_request", {
        "request": "Some request that needs context.",
        "target": "developer",
    })
    assert "error" not in result
    assert any("brief_on failed" in d for d in result["diagnostics"])
    # Draft is still composed from the request itself.
    assert result["draft"]["title"]


@pytest.mark.asyncio
async def test_fr_candidates_from_concepts_allows_timeout_override(harness):
    concept_response = {"result": {"result": ""}}
    seen = {}

    async def mock_request(**kwargs):
        seen.update(kwargs)
        return concept_response

    harness.agent.request = mock_request
    await harness.call("fr_candidates_from_concepts", {"timeout_s": 12})

    assert seen["timeout"] == 12


@pytest.mark.asyncio
async def test_fr_candidates_from_concepts_rejects_bad_timeout(harness):
    result = await harness.call("fr_candidates_from_concepts", {"timeout_s": "slow"})

    assert result == {"error": "timeout_s must be a number, got 'slow'"}


@pytest.mark.asyncio
async def test_fr_candidates_from_concepts_rejects_non_positive_timeout(harness):
    result = await harness.call("fr_candidates_from_concepts", {"timeout_s": 0})

    assert result == {"error": "timeout_s must be greater than 0, got 0"}


@pytest.mark.asyncio
async def test_propose_milestone_from_top_work_unit(harness):
    fr1 = harness.agent.pipeline.frs.promote(
        target="developer",
        title="Milestone entity",
        description="Milestone entity",
        priority="high",
        concept="milestones",
    )
    fr2 = harness.agent.pipeline.frs.promote(
        target="developer",
        title="Draft spec artifact",
        description="Draft spec artifact",
        priority="medium",
        concept="milestones",
    )
    result = await harness.call("propose_milestone_from_work_unit", {"target": "developer"})

    milestone = result["milestone"]
    assert milestone["id"].startswith("ms_developer_")
    assert milestone["target"] == "developer"
    assert milestone["fr_ids"] == [fr1.id, fr2.id]
    assert "Draft spec artifact" in milestone["draft_spec"]

    listed = await harness.call("list_milestones", {"target": "developer"})
    assert listed["count"] == 1
    assert listed["milestones"][0]["id"] == milestone["id"]

    fetched = await harness.call("get_milestone", {"milestone_id": milestone["id"]})
    assert fetched["milestone"]["id"] == milestone["id"]

    draft = await harness.call("draft_spec_from_milestone", {"milestone_id": milestone["id"]})
    assert draft["milestone_id"] == milestone["id"]
    assert fr1.id in draft["draft_spec"]

    review = await harness.call("review_milestone_scope", {"milestone_id": milestone["id"]})
    assert review["recommendation"] == "ready_for_spec"


@pytest.mark.asyncio
async def test_propose_milestone_rejects_top_level_frs(harness):
    """Top-level `frs=[...]` is the wrong shape — must error, not auto-pick.

    Regression guard for bug_developer_ad60dca4: the handler used to
    silently fall through to next_work_unit and create a milestone
    from the top-ranked unit, which looked like success but bundled
    the wrong FR set. The handler now refuses upfront and points at
    the correct nested shape.

    Three variants — top-level `frs` is rejected regardless of whether
    `work_unit` is absent, empty-string, or empty-dict. Earlier the
    guard only triggered when `work_unit` was absent, so a caller who
    passed both `frs=[...]` and a falsy `work_unit` could still slip
    through to the auto-pick path (Copilot review on PR #56).
    """
    common = {
        "frs": ["fr_developer_aaaa", "fr_developer_bbbb"],
        "title": "Bundle these",
        "summary": "from top-level frs",
    }
    for variant in (
        common,
        {**common, "work_unit": ""},
        {**common, "work_unit": {}},
    ):
        result = await harness.call("propose_milestone_from_work_unit", variant)
        assert "error" in result, f"variant {variant!r} should be rejected"
        assert "top-level 'frs' is not honored" in result["error"]
        assert "work_unit" in result["error"]
        assert "milestone" not in result


@pytest.mark.asyncio
async def test_propose_milestone_accepts_json_work_unit(harness):
    work_unit = """{
      "name": "Cluster 9 (1 FR, targets: developer)",
      "targets": ["developer"],
      "frs": [{"fr_id": "fr_developer_33333333", "description": "Small slice", "priority": "high"}]
    }"""

    result = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": work_unit,
        "title": "Small milestone",
    })

    assert result["milestone"]["title"] == "Small milestone"
    assert result["milestone"]["fr_ids"] == ["fr_developer_33333333"]


@pytest.mark.asyncio
async def test_propose_milestone_inlines_full_fr_description_in_draft_spec(harness):
    """The work_unit-only `description` field is just the FR title; a real
    handoff brief needs the FR's full description (the design-intent prose)
    inlined under the bullet so the receiving session has actual content
    to work from. Regression guard for ``fr_developer_3763aaf3``.
    """
    rich_description = (
        "Multi-paragraph design intent.\n"
        "\n"
        "First paragraph explains the broker stub-then-swap pattern: ship\n"
        "passthrough on day one, swap when broker lands, signature stable.\n"
        "\n"
        "Second paragraph notes the three-mode invocation surface.\n"
    )
    fr = harness.agent.pipeline.frs.promote(
        target="benchmark",
        title="bench: submit_via_broker stub-then-swap",
        description=rich_description,
        priority="high",
        concept="benchmark-agent",
    )

    work_unit = json.dumps({
        "name": "MS-bench-Q slice",
        "targets": ["benchmark"],
        "frs": [{"fr_id": fr.id, "description": "bench: submit_via_broker stub-then-swap",
                 "priority": "high"}],
    })
    result = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": work_unit,
        "title": "MS-bench-Q test",
        "summary": "verify draft_spec carries full FR descriptions",
    })

    draft = result["milestone"]["draft_spec"]
    # Bullet line still present
    assert f"`{fr.id}`" in draft
    # Each non-blank line of the rich description appears as an indented sub-block
    for substring in [
        "Multi-paragraph design intent.",
        "First paragraph explains the broker stub-then-swap pattern",
        "passthrough on day one",
        "Second paragraph notes the three-mode invocation surface.",
    ]:
        # Two-space indent (continuation paragraph) — pass-9 fix from
        # four-space (code block) to keep GFM rendering as prose.
        assert f"  {substring}" in draft or f"  {substring.rstrip()}" in draft, (
            f"draft_spec missing inlined description line {substring!r}\n---draft---\n{draft}"
        )


@pytest.mark.asyncio
async def test_propose_milestone_does_not_follow_merge_redirects_in_enrichment(harness):
    """The work_unit bullet shows the original ``fr_id``; the inlined
    description must come from the same FR, not whatever a merge-redirect
    chain points at. PR #64 review finding 1 — without
    ``follow_redirect=False`` on the lookup, a merged FR's bullet would
    silently get the resolved FR's description, producing an inconsistent
    handoff brief.
    """
    source = harness.agent.pipeline.frs.promote(
        target="benchmark",
        title="bench: source FR pre-merge",
        description="SOURCE description: pre-merge intent.",
        priority="high",
    )
    # FRStore.merge requires >=2 sources; create a sibling so we can
    # exercise the merge path. The sibling is incidental — the test
    # asserts redirect behavior on `source`.
    sibling = harness.agent.pipeline.frs.promote(
        target="benchmark",
        title="bench: sibling source FR",
        description="SIBLING description.",
        priority="high",
    )
    target = harness.agent.pipeline.frs.merge(
        source_ids=[source.id, sibling.id],
        title="bench: target FR post-merge",
        description="TARGET description: this should NOT appear under the source bullet.",
        priority="high",
    )

    work_unit = json.dumps({
        "name": "merge-redirect work unit",
        "targets": ["benchmark"],
        # Bundle references the original (now-merged) source id
        "frs": [{"fr_id": source.id, "description": "bench: source FR pre-merge",
                 "priority": "high"}],
    })
    result = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": work_unit,
        "title": "merge-redirect test",
    })
    draft = result["milestone"]["draft_spec"]

    # The bullet keeps the source id; the description must match the source FR
    assert f"`{source.id}`" in draft
    assert "SOURCE description" in draft
    # Critically, the target FR's description must NOT have leaked in
    assert "TARGET description" not in draft


@pytest.mark.asyncio
async def test_propose_milestone_preserves_existing_full_description_on_lookup_miss(harness):
    """When fr_store.get returns None (FR removed, transient error, etc.)
    a pre-existing ``full_description`` already on the work_unit's fr
    dict must be preserved — silent overwrite to empty would wipe a
    cached good value across re-propose cycles. PR #64 review finding 2.
    """
    cached_description = "Cached design intent that must survive a lookup miss."
    work_unit = json.dumps({
        "name": "preserve cached on miss",
        "targets": ["benchmark"],
        "frs": [{
            "fr_id": "fr_benchmark_does_not_exist",  # lookup will miss
            "description": "bench: ghost FR",
            "priority": "high",
            "full_description": cached_description,
        }],
    })
    result = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": work_unit,
        "title": "lookup-miss preserve test",
    })
    draft = result["milestone"]["draft_spec"]
    assert cached_description in draft, (
        f"cached full_description was wiped by lookup miss\n---draft---\n{draft}"
    )


@pytest.mark.asyncio
async def test_propose_milestone_enriches_bare_string_fr_items(harness):
    """``propose_from_work_unit`` accepts bare-string fr items
    (``"frs": ["fr_developer_..."]``); the enrichment pass must coerce
    them into dicts and look up full_description so they get the same
    inlined design-intent prose as the dict-shape entries. PR #64
    pass-3 finding 1.
    """
    rich_description = (
        "Bare-string-shape design intent.\n"
        "\n"
        "This FR was referenced by id-only, but the bullet still needs\n"
        "the full description inlined.\n"
    )
    fr = harness.agent.pipeline.frs.promote(
        target="benchmark",
        title="bench: bare-string enrichment",
        description=rich_description,
        priority="high",
    )
    work_unit = json.dumps({
        "name": "bare-string work unit",
        "targets": ["benchmark"],
        "frs": [fr.id],  # bare-string shape, not a dict
    })
    result = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": work_unit,
        "title": "bare-string enrichment test",
    })
    draft = result["milestone"]["draft_spec"]
    assert f"`{fr.id}`" in draft
    for substring in [
        "Bare-string-shape design intent.",
        "This FR was referenced by id-only, but the bullet still needs",
        "the full description inlined.",
    ]:
        assert f"  {substring}" in draft, (
            f"draft_spec missing inlined description line {substring!r} for bare-string fr\n"
            f"---draft---\n{draft}"
        )


@pytest.mark.asyncio
async def test_propose_milestone_aggregates_fr_store_failures_into_one_warning(harness, caplog):
    """When fr_store.get raises for many FRs, ``_build_fr_descriptions_map``
    must emit a SINGLE aggregated warning rather than one per FR. The
    aggregated line includes a failure count, total FR count, and a
    bounded sample list. PR #64 review pass-8 finding 1.

    Without aggregation, a 5+-FR work_unit on a degraded store
    would log five separate warnings + tracebacks, drowning the real
    outage signal.
    """
    import logging

    # Promote 5 FRs so we can build a multi-fr work_unit.
    fr_ids = []
    for i in range(5):
        fr = harness.agent.pipeline.frs.promote(
            target="benchmark",
            title=f"bench: aggregate-log fr {i}",
            description=f"description {i}",
            priority="high",
        )
        fr_ids.append(fr.id)

    work_unit = json.dumps({
        "name": "aggregate log work unit",
        "targets": ["benchmark"],
        "frs": [{"fr_id": fid, "description": "x", "priority": "high"} for fid in fr_ids],
    })

    # Force fr_store.get to raise for every lookup.
    real_get = harness.agent.pipeline.frs.get

    def boom(fr_id, *, follow_redirect=True):
        raise RuntimeError(f"simulated store outage for {fr_id}")

    harness.agent.pipeline.frs.get = boom
    try:
        with caplog.at_level(logging.WARNING, logger="developer.agent"):
            await harness.call("propose_milestone_from_work_unit", {
                "work_unit": work_unit,
                "title": "aggregate log test",
            })
    finally:
        harness.agent.pipeline.frs.get = real_get

    # Count warnings emitted by _build_fr_descriptions_map.
    aggregate_records = [
        r for r in caplog.records
        if "_build_fr_descriptions_map" in r.getMessage()
    ]
    assert len(aggregate_records) == 1, (
        f"expected one aggregated warning per call, got {len(aggregate_records)}: "
        f"{[r.getMessage() for r in aggregate_records]}"
    )
    msg = aggregate_records[0].getMessage()
    # Failure count + total FR count appear in the message
    assert "5 fr_store.get failure(s)" in msg, msg
    assert "across 5 work_unit FR(s)" in msg, msg
    # Sample list bounded — not all 5 fr_ids appear (capped at the
    # _FR_LOOKUP_FAILURE_LOG_LIMIT samples + a "..." truncation marker).
    assert "(further failures truncated from log)" in msg, msg


@pytest.mark.asyncio
async def test_propose_milestone_does_not_wipe_sidecar_when_lookup_yields_empty(harness):
    """Regression guard for PR #64 review pass-6 finding 1: a
    re-propose where ``_build_fr_descriptions_map`` returns ``{}``
    (transient store outage, all FRs missing) must NOT wipe a
    previously-cached ``fr_descriptions`` sidecar on the milestone.
    The agent passes ``fr_descriptions=None`` in that case so the
    store's preserve-on-None semantics kicks in.

    Without this guard, every re-propose during a degraded fr_store
    window would clear the cached prose and regress handoff briefs.
    """
    fr = harness.agent.pipeline.frs.promote(
        target="benchmark",
        title="bench: sidecar preservation guard",
        description="Cached design intent that must survive a degraded re-propose.",
        priority="high",
    )
    work_unit_payload = {
        "name": "sidecar preserve work unit",
        "targets": ["benchmark"],
        "frs": [{"fr_id": fr.id, "description": "bench: sidecar preservation guard",
                 "priority": "high"}],
    }
    # First propose — sidecar populated from a working fr_store.
    first = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": json.dumps(work_unit_payload),
        "title": "sidecar preserve test",
    })
    assert "Cached design intent" in first["milestone"]["draft_spec"]
    # `fr_descriptions` is intentionally NOT in `to_public_dict()` (its
    # prose is already inlined in `draft_spec`; PR #64 pass-8 finding
    # 2). Read it from the milestone object directly via the store.
    first_milestone = harness.agent.pipeline.milestones.get(first["milestone"]["id"])
    assert first_milestone is not None
    cached_descriptions = dict(first_milestone.fr_descriptions)
    assert cached_descriptions[fr.id] == (
        "Cached design intent that must survive a degraded re-propose."
    )

    # Simulate a degraded re-propose: monkey-patch fr_store.get to
    # return None for every lookup so _build_fr_descriptions_map
    # produces an empty map. The agent must pass None to the store
    # so the cached sidecar persists.
    real_get = harness.agent.pipeline.frs.get
    harness.agent.pipeline.frs.get = lambda fr_id, *, follow_redirect=True: None
    try:
        second = await harness.call("propose_milestone_from_work_unit", {
            "work_unit": json.dumps(work_unit_payload),
            "title": "sidecar preserve test",
        })
    finally:
        harness.agent.pipeline.frs.get = real_get

    # Re-propose's idempotent on (target, title, fr_ids) so the
    # milestone id matches.
    assert second["milestone"]["id"] == first["milestone"]["id"]
    # The cached sidecar must have survived the empty-lookup re-propose.
    second_milestone = harness.agent.pipeline.milestones.get(second["milestone"]["id"])
    assert second_milestone is not None
    assert second_milestone.fr_descriptions == cached_descriptions, (
        f"sidecar was wiped by empty fr_store lookup on re-propose: "
        f"{second_milestone.fr_descriptions!r}"
    )
    assert "Cached design intent" in second["milestone"]["draft_spec"]


@pytest.mark.asyncio
async def test_propose_milestone_preserves_bare_string_in_persisted_work_unit(harness):
    """The render-only enrichment view must NOT mutate the persisted
    ``work_unit`` shape. Callers that round-trip the JSON or diff it
    against the original payload expect bare-string fr items to stay
    bare strings even after the agent enriches the draft_spec view.
    PR #64 review pass-4 finding 1.
    """
    fr = harness.agent.pipeline.frs.promote(
        target="benchmark",
        title="bench: persist-shape guard",
        description="Persist-shape design intent.",
        priority="high",
    )
    work_unit = json.dumps({
        "name": "persist-shape work unit",
        "targets": ["benchmark"],
        "frs": [fr.id],  # bare-string shape must round-trip unchanged
    })
    result = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": work_unit,
        "title": "persist-shape test",
    })
    persisted = result["milestone"]["work_unit"]["frs"]
    assert persisted == [fr.id], (
        f"bare-string fr was mutated by enrichment on the persisted "
        f"work_unit: {persisted!r}"
    )
    # Sanity: draft_spec still got the enriched view
    assert "Persist-shape design intent." in result["milestone"]["draft_spec"]


@pytest.mark.asyncio
async def test_propose_milestone_does_not_crash_on_non_string_fr_id(harness):
    """A payload like ``{"frs": [{"id": 123}]}`` must not raise an
    AttributeError in the enrichment pass — downstream validation
    (``_fr_id_from_item`` coerces with ``str(...)``) is the right place
    to reject it. The enrichment helper now matches that coercion so
    it doesn't crash before the real error path runs. PR #64 pass-3
    finding 2.
    """
    work_unit = {
        "name": "non-string id payload",
        "targets": ["benchmark"],
        "frs": [{"id": 12345, "description": "weird shape", "priority": "low"}],
    }
    # Should hit downstream validation (id coerces to "12345" string,
    # which doesn't match any real FR — milestone_store accepts the
    # coerced id and the milestone proposes with a bogus id, but the
    # enrichment helper itself MUST NOT crash with AttributeError.
    # The user-facing failure mode is downstream's problem; we just
    # verify the enrichment doesn't blow up first.
    result = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": json.dumps(work_unit),
        "title": "non-string id test",
    })
    # Either the call succeeds with the coerced string id, or it
    # surfaces a downstream error — either is acceptable; the
    # forbidden behavior is an AttributeError from .strip() on int.
    assert result is not None


@pytest.mark.asyncio
async def test_propose_milestone_rejects_non_list_frs_at_downstream(harness):
    """A payload with ``"frs": "fr_developer_123"`` (a string instead
    of a list) used to be rejected by ``propose_from_work_unit``'s
    ``isinstance(frs, list)`` check. The enrichment helper must not
    silently rewrite it into a list of characters — that would
    bypass downstream validation and produce a bogus milestone with
    each character treated as an FR id. PR #64 pass-3 finding 3.
    """
    work_unit = {
        "name": "malformed frs payload",
        "targets": ["benchmark"],
        "frs": "fr_developer_should_be_in_a_list",  # string, not list
    }
    result = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": json.dumps(work_unit),
        "title": "non-list frs test",
    })
    # Downstream validation should fire — either as an explicit error
    # field or as a non-success status. The forbidden behavior is a
    # successfully-stored milestone whose fr_ids list is the per-char
    # explosion of the malformed string.
    if "milestone" in result:
        fr_ids = result["milestone"].get("fr_ids") or []
        assert "f" not in fr_ids, (
            f"non-list frs string was iterated character-by-character: {fr_ids!r}"
        )
    else:
        assert "error" in result or result.get("status") not in (None, "ok"), (
            f"expected downstream validation error for non-list frs, got: {result!r}"
        )


@pytest.mark.asyncio
async def test_update_milestone_frs_rejects_wrong_arg_names(harness):
    """`add` / `remove` / `add_frs` / `remove_frs` are the obvious-but-wrong
    shapes a caller reaches for; without rejection they get dropped silently
    and the handler returns ok=true with no mutation. Regression guard for
    bug_developer_b5fd44ce.
    """
    work_unit = """{
      "name": "Mutator cluster",
      "targets": ["developer"],
      "frs": [{"fr_id": "fr_developer_mutator", "description": "x", "priority": "high"}]
    }"""
    proposed = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": work_unit, "title": "Mutator",
    })
    mid = proposed["milestone"]["id"]

    for wrong_name in ("add", "remove", "add_frs", "remove_frs"):
        result = await harness.call("update_milestone_frs", {
            "milestone_id": mid,
            wrong_name: ["fr_developer_other"],
        })
        assert "error" in result, f"{wrong_name!r} should be rejected"
        assert wrong_name in result["error"]
        assert "add_fr_ids" in result["error"]


@pytest.mark.asyncio
async def test_update_milestone_frs_rejects_empty_change_set(harness):
    """Both add_fr_ids and remove_fr_ids empty/missing → error, not no-op.

    A no-op silently returning ok=true was indistinguishable from a
    successful mutation. Regression guard for bug_developer_b5fd44ce.
    """
    work_unit = """{
      "name": "Empty-change cluster",
      "targets": ["developer"],
      "frs": [{"fr_id": "fr_developer_empty", "description": "x", "priority": "high"}]
    }"""
    proposed = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": work_unit, "title": "Empty-change",
    })
    mid = proposed["milestone"]["id"]

    result = await harness.call("update_milestone_frs", {"milestone_id": mid})
    assert "error" in result
    assert "no changes specified" in result["error"]


@pytest.mark.asyncio
async def test_update_milestone_status_and_supersede_via_agent(harness):
    """Round-trip supersede through the handler layer.

    Also doubles as the documented smoke test for the first-run
    validation of the ``supersede_milestone`` skill: confirms the
    pointer lands on the superseded milestone and the superseder
    is untouched.
    """
    stale_wu = """{
      "name": "Stale cluster",
      "targets": ["developer"],
      "frs": [{"fr_id": "fr_developer_stale1", "description": "old scope", "priority": "high"}]
    }"""
    replacement_wu = """{
      "name": "Replacement cluster",
      "targets": ["developer"],
      "frs": [{"fr_id": "fr_developer_new1", "description": "new scope", "priority": "high"}]
    }"""

    stale = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": stale_wu, "title": "Stale milestone",
    })
    replacement = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": replacement_wu, "title": "Replacement milestone",
    })

    stale_id = stale["milestone"]["id"]
    replacement_id = replacement["milestone"]["id"]

    result = await harness.call("supersede_milestone", {
        "superseded_id": stale_id,
        "superseded_by_id": replacement_id,
        "rationale": "auto-selection bug; obsolete",
    })
    assert result["milestone"]["status"] == "superseded"
    assert result["milestone"]["superseded_by"] == replacement_id

    # Read surfaces expose the pointer.
    fetched = await harness.call("get_milestone", {"milestone_id": stale_id})
    assert fetched["milestone"]["superseded_by"] == replacement_id

    # Superseder untouched.
    replacement_fetched = await harness.call("get_milestone", {"milestone_id": replacement_id})
    assert replacement_fetched["milestone"]["status"] == "proposed"
    assert replacement_fetched["milestone"]["superseded_by"] == ""


@pytest.mark.asyncio
async def test_update_milestone_status_force_false_string_not_treated_as_true(harness):
    """String 'false' must NOT coerce to force=True.

    Regression guard for PR #43 Copilot R1 finding 1: previously
    ``force=bool(args.get("force", False))`` treated any non-empty
    string as True, so JSON/CLI callers sending ``force="false"``
    accidentally enabled forced rollbacks. The handler now uses
    ``_bool_arg`` which strictly treats common false-ish strings
    (``"false"``, ``"0"``, ``"no"``, ``"off"``, ``""``) as False.
    """
    work_unit = """{
      "name": "Force-string cluster",
      "targets": ["developer"],
      "frs": [{"fr_id": "fr_developer_forcestr", "description": "scope", "priority": "high"}]
    }"""
    proposed = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": work_unit, "title": "Force-string milestone",
    })
    mid = proposed["milestone"]["id"]

    # Drive the milestone into a terminal state so rollback requires force.
    await harness.call("update_milestone_status", {
        "milestone_id": mid, "status": "in_progress",
    })
    await harness.call("update_milestone_status", {
        "milestone_id": mid, "status": "completed",
    })

    # Attempt rollback with the literal string "false" as force — must
    # be refused, just as `force=False` would be.
    result = await harness.call("update_milestone_status", {
        "milestone_id": mid,
        "status": "in_progress",
        "force": "false",
    })
    assert "error" in result
    assert "illegal transition" in result["error"]

    # Confirm status unchanged on disk.
    fetched = await harness.call("get_milestone", {"milestone_id": mid})
    assert fetched["milestone"]["status"] == "completed"

    # Sanity: the string "true" DOES coerce to True and permits rollback.
    rolled = await harness.call("update_milestone_status", {
        "milestone_id": mid,
        "status": "in_progress",
        "force": "true",
    })
    assert "error" not in rolled
    assert rolled["milestone"]["status"] == "in_progress"


@pytest.mark.asyncio
async def test_delete_milestone_via_agent_refuses_with_audit_trail(harness):
    stale_wu = """{
      "name": "Mutated cluster",
      "targets": ["developer"],
      "frs": [{"fr_id": "fr_developer_mut1", "description": "scope", "priority": "high"}]
    }"""
    stale = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": stale_wu,
    })
    mid = stale["milestone"]["id"]

    # Add a mutation note via the status transition skill.
    await harness.call("update_milestone_status", {
        "milestone_id": mid, "status": "in_progress", "notes": "kicking off",
    })
    delete_result = await harness.call("delete_milestone", {"milestone_id": mid})
    assert "error" in delete_result
    assert "supersede" in delete_result["error"].lower()


@pytest.mark.asyncio
async def test_prepare_development_handoff_from_top_work_unit(harness):
    fr1 = harness.agent.pipeline.frs.promote(
        target="developer",
        title="Milestone entity",
        description="Milestone entity",
        priority="high",
        concept="handoff",
    )
    fr2 = harness.agent.pipeline.frs.promote(
        target="developer",
        title="Draft spec artifact",
        description="Draft spec artifact",
        priority="medium",
        concept="handoff",
    )
    result = await harness.call("prepare_development_handoff", {"target": "developer"})

    assert result["status"] == "ready"
    assert result["source"] == "developer_local"
    assert result["remaining_work_units"] == 0
    assert result["milestone"]["id"].startswith("ms_developer_")
    assert result["milestone"]["fr_ids"] == [fr1.id, fr2.id]
    assert result["work_unit"]["source"] == "developer_local"
    assert result["scope_review"]["recommendation"] == "ready_for_spec"
    assert fr1.id in result["draft_spec"]
    assert result["suggested_next_actions"][1].endswith("review_terms=AutoGen,GRA")
    assert result["suggested_next_actions"][-1] == (
        "create implementation branch and start the scoped milestone"
    )


@pytest.mark.asyncio
async def test_prepare_development_handoff_skill_declares_project_arg(harness):
    """The handler reads ``project`` from args and forwards it to
    ``propose_from_work_unit``, but the published Skill schema must
    also declare it so MCP function-calling clients can discover the
    option. Regression guard for PR #67 review pass-1 finding (handler
    accepted ``project`` since pass-9 of the parent fr_developer_3763aaf3
    PR but the schema lagged).
    """
    skills_by_name = {s.name: s for s in harness.agent.register_skills()}
    handoff = skills_by_name["prepare_development_handoff"]
    assert "project" in handoff.parameters, (
        f"prepare_development_handoff schema doesn't declare 'project' arg "
        f"despite the handler accepting it; declared keys: "
        f"{list(handoff.parameters)}"
    )


async def test_prepare_development_handoff_attaches_to_existing_milestone(harness):
    """``milestone_id`` mode: prepare_development_handoff resolves an
    existing milestone and reuses its persisted work_unit instead of
    creating a duplicate via propose_from_work_unit. Closes
    ``fr_developer_9f179e61`` dogfood: previously, calling
    propose_milestone_from_work_unit + prepare_development_handoff
    with the same logical cluster produced two milestones with the
    same FR list under different ids.
    """
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="t", description="t", priority="high",
    )
    work_unit = json.dumps({
        "name": "use-existing test cluster",
        "targets": ["developer"],
        "frs": [{"fr_id": fr.id, "description": "t", "priority": "high"}],
    })
    proposed = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": work_unit,
        "title": "use-existing test",
    })
    ms_id = proposed["milestone"]["id"]

    handoff = await harness.call("prepare_development_handoff", {
        "milestone_id": ms_id,
    })
    assert handoff["milestone"]["id"] == ms_id, (
        "use-existing handoff returned a different milestone id "
        f"({handoff['milestone']['id']!r}) — duplicate-milestone bug "
        "regressed; expected exactly the milestone passed via "
        f"milestone_id ({ms_id!r})"
    )
    assert handoff["source"] == "existing_milestone", handoff
    # The work_unit echoed back is the milestone's persisted shape.
    assert handoff["work_unit"]["frs"][0]["fr_id"] == fr.id


@pytest.mark.asyncio
async def test_prepare_development_handoff_rejects_milestone_id_with_work_unit(harness):
    """Passing both ``milestone_id`` and ``work_unit`` is ambiguous —
    the handler refuses with a caller-actionable error rather than
    silently picking one path. fr_developer_9f179e61."""
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="t2", description="t2", priority="high",
    )
    work_unit = json.dumps({
        "name": "ambiguous", "targets": ["developer"],
        "frs": [{"fr_id": fr.id, "description": "t2", "priority": "high"}],
    })
    result = await harness.call("prepare_development_handoff", {
        "milestone_id": "ms_developer_anything",
        "work_unit": work_unit,
    })
    assert "error" in result
    assert "mutually exclusive" in result["error"]


@pytest.mark.asyncio
async def test_prepare_development_handoff_unknown_milestone_id_returns_error(harness):
    """An unknown milestone_id surfaces an actionable error; the handler
    doesn't fall through to auto-propose. fr_developer_9f179e61."""
    result = await harness.call("prepare_development_handoff", {
        "milestone_id": "ms_developer_does_not_exist",
    })
    assert "error" in result
    assert "unknown milestone id" in result["error"]


@pytest.mark.asyncio
async def test_prepare_development_handoff_flags_review_terms(harness):
    work_unit = """{
      "name": "Cluster 9 (1 FR, targets: developer)",
      "targets": ["developer"],
      "frs": [{"fr_id": "fr_developer_33333333", "description": "Create AutoGen template", "priority": "high"}]
    }"""

    result = await harness.call("prepare_development_handoff", {
        "work_unit": work_unit,
        "review_terms": "AutoGen",
    })

    assert result["status"] == "needs_review"
    assert "remaining_work_units" not in result
    assert result["scope_review"]["recommendation"] == "refine_before_implementation"
    assert result["suggested_next_actions"][1].endswith("review_terms=AutoGen")
    assert result["suggested_next_actions"][-1] == (
        "refine or split the milestone before implementation"
    )


@pytest.mark.asyncio
async def test_prepare_development_handoff_forwards_project_arg(harness):
    """``prepare_development_handoff`` must forward the caller's
    ``project`` arg to ``propose_from_work_unit`` so non-default-project
    handoffs land the milestone under the right project slug. Without
    forwarding, the milestone falls back to ``DEFAULT_PROJECT`` (or
    the previously-stored project on a re-handoff), breaking project
    partitioning. PR #64 review pass-9 suppressed-low-confidence
    finding.
    """
    work_unit = json.dumps({
        "name": "Cluster X (1 FR, targets: developer)",
        "targets": ["developer"],
        "frs": [{"fr_id": "fr_developer_77777777", "description": "x", "priority": "high"}],
    })
    result = await harness.call("prepare_development_handoff", {
        "work_unit": work_unit,
        "project": "benchmark-platform",
    })
    assert result.get("status") in ("ready", "needs_review")
    assert result["milestone"]["project"] == "benchmark-platform", (
        f"prepare_development_handoff didn't forward project; got "
        f"{result['milestone']['project']!r} for project='benchmark-platform'"
    )


@pytest.mark.asyncio
async def test_prepare_development_handoff_inlines_full_fr_description_in_draft_spec(harness):
    """`prepare_development_handoff` shares the same enrichment hook as
    ``propose_milestone_from_work_unit`` (PR #64): the work_unit's FR
    bullets must carry the FR's full design-intent description, not
    just the title. Without a parallel test on this path, a regression
    in the handoff flow (e.g. someone removes the enrichment call from
    ``handle_prepare_development_handoff`` while keeping the propose
    path's call) would slip through. Regression guard for
    ``fr_developer_3763aaf3`` on the handoff entry point.
    """
    rich_description = (
        "Multi-paragraph design intent for the handoff path.\n"
        "\n"
        "First paragraph: the receiving session needs the FR's actual\n"
        "intent prose, not just the bullet's title.\n"
        "\n"
        "Second paragraph: bench draft_spec must carry this content too.\n"
    )
    fr = harness.agent.pipeline.frs.promote(
        target="benchmark",
        title="bench: handoff enrichment guard",
        description=rich_description,
        priority="high",
        concept="benchmark-agent",
    )

    work_unit = json.dumps({
        "name": "MS-bench-handoff slice",
        "targets": ["benchmark"],
        "frs": [{"fr_id": fr.id, "description": "bench: handoff enrichment guard",
                 "priority": "high"}],
    })
    result = await harness.call("prepare_development_handoff", {
        "work_unit": work_unit,
        "title": "MS-bench-handoff test",
        "summary": "verify draft_spec carries full FR descriptions on handoff path",
    })

    draft = result["draft_spec"]
    # Bullet line still present
    assert f"`{fr.id}`" in draft
    # Each non-blank line of the rich description appears as an indented sub-block
    for substring in [
        "Multi-paragraph design intent for the handoff path.",
        "First paragraph: the receiving session needs the FR's actual",
        "intent prose, not just the bullet's title.",
        "Second paragraph: bench draft_spec must carry this content too.",
    ]:
        assert f"  {substring}" in draft or f"  {substring.rstrip()}" in draft, (
            f"draft_spec missing inlined description line {substring!r}\n---draft---\n{draft}"
        )


@pytest.mark.asyncio
async def test_create_session_checkpoint_handler(harness, git_repo):
    fr = harness.agent.pipeline.frs.promote(
        target="developer",
        title="Checkpoint workflow",
        description="Checkpoint workflow",
        priority="medium",
        concept="context economics",
    )
    (git_repo / "scratch.txt").write_text("work\n")

    result = await harness.call("create_session_checkpoint", {
        "fr_id": fr.id,
        "cwd": str(git_repo),
        "context_tokens": 900_000,
        "context_limit": 1_000_000,
        "idle_minutes": 20,
        "tests": {"passed": 12, "failed": 0, "errors": 0, "digest": "12 passed"},
        "next_actions": "finish implementation,request review",
    })

    checkpoint = result["checkpoint"]
    assert checkpoint["schema"] == "session-checkpoint/v1"
    assert checkpoint["fr"]["id"] == fr.id
    assert checkpoint["repo"]["branch"] == "main"
    assert checkpoint["repo"]["dirty"] is True
    assert "scratch.txt" in checkpoint["repo"]["changed_files"]
    assert checkpoint["tests"]["passed"] == 12
    assert checkpoint["agent_state"]["agent_id"]
    assert {f["kind"] for f in checkpoint["token_hygiene"]} == {
        "context_window_pressure",
        "idle_cache_risk",
    }
    assert checkpoint["next_actions"][0] == "finish implementation"


@pytest.mark.asyncio
async def test_create_session_checkpoint_persists_summary_and_open_items(harness, git_repo):
    result = await harness.call("create_session_checkpoint", {
        "cwd": str(git_repo),
        "summary": "landed the checkpoint arg fix",
        "open_items": "wire resume briefing,write tests",
    })

    checkpoint = result["checkpoint"]
    assert checkpoint["summary"] == "landed the checkpoint arg fix"
    assert checkpoint["open_items"] == ["wire resume briefing", "write tests"]


@pytest.mark.asyncio
async def test_create_session_checkpoint_rejects_unknown_arg(harness, git_repo):
    result = await harness.call("create_session_checkpoint", {
        "cwd": str(git_repo),
        "notes": "should have been summary",
    })

    assert "error" in result
    assert "notes" in result["error"]


@pytest.mark.asyncio
async def test_resume_session_checkpoint_handler_detects_git_drift(harness, git_repo):
    initial = await harness.call("create_session_checkpoint", {
        "cwd": str(git_repo),
        "summary": "initial checkpoint",
        "open_items": "follow up on X",
    })
    checkpoint = initial["checkpoint"]
    (git_repo / "later.txt").write_text("later\n")

    result = await harness.call("resume_session_checkpoint", {
        "cwd": str(git_repo),
        "checkpoint": checkpoint,
    })

    resume = result["resume"]
    assert resume["schema"] == "session-resume/v1"
    assert resume["stale"] is True
    assert "changed file set differs from checkpoint" in resume["stale_reasons"]
    assert "resume checkpoint:" in resume["briefing"]
    assert resume["summary"] == "initial checkpoint"
    assert resume["open_items"] == ["follow up on X"]
    assert "summary: initial checkpoint" in resume["briefing"]
    assert "open items: follow up on X" in resume["briefing"]


@pytest.mark.asyncio
async def test_create_session_checkpoint_rejects_unknown_fr(harness, git_repo):
    result = await harness.call("create_session_checkpoint", {
        "fr_id": "fr_developer_ffffffff",
        "cwd": str(git_repo),
    })

    assert result == {"error": "unknown FR id: fr_developer_ffffffff"}


@pytest.mark.asyncio
async def test_audit_repo_hygiene_handler(harness, git_repo):
    (git_repo / "README.md").write_text("# Demo\n\nNo config docs.\n")
    (git_repo / "legacy.md").write_text("MS-01 stubbed reference\n")

    result = await harness.call("audit_repo_hygiene", {
        "repo_path": str(git_repo),
        "include_text_scan": True,
    })

    audit = result["audit"]
    assert audit["schema"] == "repo-hygiene/v1"
    assert audit["repo_inventory"]["has_readme"] is True
    assert audit["git_status"]["is_git_repo"] is True
    assert any(f["path"] == "legacy.md" for f in audit["deprecated_paths"])
    assert any(a["id"] == "write-hygiene-artifact" for a in audit["cleanup_plan"])


@pytest.mark.asyncio
async def test_apply_repo_hygiene_plan_handler_writes_artifact(harness, git_repo):
    result = await harness.call("apply_repo_hygiene_plan", {
        "repo_path": str(git_repo),
        "audit_path": "docs/hygiene.md",
    })

    audit = result["audit"]
    assert audit["applied_changes"][0]["path"] == "docs/hygiene.md"
    assert (git_repo / "docs" / "hygiene.md").exists()


# -- CLI --version flag (FR-A2 adoption) --


def test_main_version_flag_prints_and_exits(capsys):
    """`python -m developer.agent --version` prints resolved version + exits 0.

    Regression guard for the CLI wiring. Runs ``main()`` in-process with
    monkeypatched sys.argv so we don't need a subprocess; argparse's
    version action still raises SystemExit(0) with the formatted
    message on stdout.
    """
    import sys
    from developer import agent as agent_module

    saved_argv = sys.argv
    sys.argv = ["developer.agent", "--version"]
    try:
        with pytest.raises(SystemExit) as excinfo:
            agent_module.main()
        assert excinfo.value.code == 0
    finally:
        sys.argv = saved_argv

    out = capsys.readouterr().out
    # The argparse `prog=` matches the bus-agent console-script name
    # added in this same change (`khonliang-developer-agent`), distinct
    # from `khonliang-developer` which launches the standalone MCP
    # server in developer.server:main. Sibling spirit to khonliang-
    # reviewer PR #18, adjusted for developer's two-binary layout.
    assert out.startswith("khonliang-developer-agent "), (
        f"unexpected prog name in {out!r}"
    )
    # Version itself is resolved from pyproject at call time; only assert
    # it's a non-empty dotted version string so bumps don't break the test.
    version_part = out.strip().split(" ", 1)[1]
    assert version_part, "version suffix empty"
    assert version_part != "<unknown>", "resolve_version failed unexpectedly"


# -- project lifecycle (fr_developer_5d0a8711 Phase 2) ------------------


def test_project_lifecycle_skills_registered(harness):
    harness.assert_skill_exists("project_init", description="Register")
    harness.assert_skill_exists("list_projects", description="List")
    harness.assert_skill_exists("get_project", description="Look up")


@pytest.mark.asyncio
async def test_project_init_creates_record(harness):
    result = await harness.call("project_init", {
        "slug": "demo",
        "repos": "/tmp/a,/tmp/b",
        "name": "Demo Project",
        "domain": "software-engineering",
    })
    assert result["slug"] == "demo"
    assert result["name"] == "Demo Project"
    assert result["domain"] == "software-engineering"
    assert len(result["repos"]) == 2
    assert result["status"] == "active"
    assert result["created_at"] > 0


@pytest.mark.asyncio
async def test_project_init_accepts_json_repos(harness):
    result = await harness.call("project_init", {
        "slug": "json-repos",
        "repos": '[{"path": "/x", "role": "library"}, {"path": "/y", "role": "agent"}]',
    })
    roles = [r["role"] for r in result["repos"]]
    assert roles == ["library", "agent"]


@pytest.mark.asyncio
async def test_project_init_rejects_missing_slug(harness):
    result = await harness.call("project_init", {"slug": "", "repos": ""})
    assert "error" in result
    assert "slug" in result["error"].lower()


@pytest.mark.asyncio
async def test_project_init_rejects_duplicate(harness):
    await harness.call("project_init", {"slug": "dup", "repos": "/a"})
    result = await harness.call("project_init", {"slug": "dup", "repos": "/b"})
    assert "error" in result
    assert "duplicate" in result["error"].lower()


@pytest.mark.asyncio
async def test_project_init_rejects_bad_slug(harness):
    # Provide valid repos so the slug-validation path is what fails.
    # (After the 'repos required' check landed, passing empty repos would
    # trip THAT guard first and mask the slug test.)
    result = await harness.call("project_init", {"slug": "BAD SLUG", "repos": "/a"})
    assert "error" in result
    assert "invalid" in result["error"].lower() or "slug" in result["error"].lower()


@pytest.mark.asyncio
async def test_project_init_rejects_bad_config_json(harness):
    result = await harness.call("project_init", {
        "slug": "cfg",
        "repos": "/a",
        "config": "{ malformed",
    })
    assert "error" in result
    assert "config" in result["error"].lower()


@pytest.mark.asyncio
async def test_project_init_rejects_malformed_json_repos(harness):
    # Malformed JSON starting with '[' must NOT silently fall back to
    # CSV parsing and produce garbage path fragments.
    result = await harness.call("project_init", {
        "slug": "malformed-repos",
        "repos": '[{"path": "/x"',
    })
    assert "error" in result
    assert "json" in result["error"].lower() or "invalid" in result["error"].lower()


@pytest.mark.asyncio
async def test_project_init_rejects_non_repoable_json_entries(harness):
    # Real validation edge: JSON list whose elements aren't str/dict/RepoRef.
    # _normalize_repos raises TypeError, which the handler routes through
    # {error: 'invalid argument: ...'}. Covers the "valid JSON, bad content"
    # path that wasn't exercised before.
    result = await harness.call("project_init", {
        "slug": "bad-entries",
        "repos": '[42, true, null]',
    })
    assert "error" in result
    assert "invalid" in result["error"].lower()


@pytest.mark.asyncio
async def test_project_init_rejects_json_object_repos(harness):
    # A JSON object (not a list) passed as repos MUST error cleanly —
    # not silently CSV-split into `['{"path":"/x"}']` as a path.
    result = await harness.call("project_init", {
        "slug": "obj-repos",
        "repos": '{"path":"/x"}',
    })
    assert "error" in result
    err = result["error"].lower()
    assert "invalid" in err or "json" in err or "list" in err


@pytest.mark.asyncio
async def test_project_init_rejects_bare_dict_repos(harness):
    # Bare dict (not a JSON string — actual dict) gets iterated as keys
    # by ProjectStore unless we intercept. Explicit rejection keeps
    # the error surface consistent with the JSON-object-as-string case.
    result = await harness.call("project_init", {
        "slug": "dict-repos",
        "repos": {"path": "/x", "role": "library"},  # real dict, not JSON string
    })
    assert "error" in result
    err = result["error"].lower()
    assert "invalid" in err or "list" in err or "dict" in err


@pytest.mark.asyncio
async def test_project_init_rejects_empty_repos(harness):
    # Skill schema says repos is required. Empty after normalization
    # (empty string, comma-only string, empty JSON list) must error.
    for index, empty in enumerate(("", "   ", ",,,", "[]")):
        result = await harness.call("project_init", {
            "slug": f"empty-{index}",
            "repos": empty,
        })
        assert "error" in result, f"empty repos {empty!r} was accepted"
        assert "repos" in result["error"].lower()


@pytest.mark.asyncio
async def test_project_init_accepts_valid_list_repos(harness):
    # Sanity pair for the rejection tests — the happy path still works.
    result = await harness.call("project_init", {
        "slug": "dict-entries-ok",
        "repos": '[{"path":"/a","role":"library"},{"path":"/b","role":"agent"}]',
    })
    assert "error" not in result
    roles = [r["role"] for r in result["repos"]]
    assert roles == ["library", "agent"]


@pytest.mark.asyncio
async def test_list_projects_empty(harness):
    result = await harness.call("list_projects", {})
    assert result == {"count": 0, "projects": []}


@pytest.mark.asyncio
async def test_list_projects_include_retired_string_false_not_truthy(harness):
    # Naive `bool("false") == True` would silently include retired records.
    # `_bool_arg` correctly treats "false"/"no"/"0"/"" as falsey. Regression
    # guard mirrors the milestone-status force-string test.
    #
    # Seed BOTH an active and a retired project so the test actually
    # distinguishes the two paths — a test that doesn't seed retired data
    # can't detect the `bool("false") → True` bug.
    from developer.project_store import Project, PROJECT_STATUS_RETIRED

    await harness.call("project_init", {"slug": "visible", "repos": "/a"})
    # Inject a retired project directly via the store (no skill yet exposes
    # the retire operation — that's Phase 3 work).
    pipeline = harness.agent.pipeline
    retired = Project(
        slug="retired-one",
        name="retired-one",
        status=PROJECT_STATUS_RETIRED,
        created_at=1.0,
        updated_at=1.0,
    )
    pipeline.projects._put(retired)

    # Sanity: default hides the retired one.
    default = await harness.call("list_projects", {})
    assert default["count"] == 1

    # `include_retired=True` (real bool) shows both.
    with_retired = await harness.call("list_projects", {"include_retired": True})
    assert with_retired["count"] == 2

    # String-falsey variants must NOT silently include the retired record.
    for falsey in ("false", "no", "0", "", "FALSE", "  false  "):
        result = await harness.call("list_projects", {"include_retired": falsey})
        assert result["count"] == 1, (
            f"include_retired={falsey!r} leaked the retired project "
            f"(got count={result['count']}, expected 1)"
        )


@pytest.mark.asyncio
async def test_list_projects_compact(harness):
    await harness.call("project_init", {"slug": "alpha", "repos": "/a"})
    await harness.call("project_init", {"slug": "bravo", "repos": "/b"})
    result = await harness.call("list_projects", {"detail": "compact"})
    assert result["count"] == 2
    assert result["slugs"] == ["alpha", "bravo"]


@pytest.mark.asyncio
async def test_list_projects_full(harness):
    await harness.call("project_init", {
        "slug": "full-one",
        "repos": '[{"path": "/r", "role": "library"}]',
        "domain": "se",
    })
    result = await harness.call("list_projects", {"detail": "full"})
    assert result["count"] == 1
    row = result["projects"][0]
    assert row["slug"] == "full-one"
    assert row["repos"][0]["role"] == "library"
    assert row["domain"] == "se"


@pytest.mark.asyncio
async def test_list_projects_detail_normalizes_case_and_whitespace(harness):
    # `  FULL  ` and `BRIEF` must normalize to their lowercase variants so
    # the response shape matches the declared contract instead of silently
    # falling back to the brief default for unexpected casing.
    await harness.call("project_init", {
        "slug": "normalize-case",
        "repos": '[{"path": "/r", "role": "library"}]',
    })
    result_full = await harness.call("list_projects", {"detail": "  FULL  "})
    assert result_full["count"] == 1
    assert "repos" in result_full["projects"][0]  # full shape

    result_compact = await harness.call("list_projects", {"detail": "Compact"})
    assert "slugs" in result_compact  # compact shape


@pytest.mark.asyncio
async def test_list_projects_unknown_detail_falls_back_to_brief(harness):
    await harness.call("project_init", {"slug": "unknown-detail", "repos": "/a"})
    result = await harness.call("list_projects", {"detail": "nonsense"})
    assert result["count"] == 1
    row = result["projects"][0]
    assert "repos" not in row  # not full
    assert "slugs" not in result  # not compact
    assert row["slug"] == "unknown-detail"


@pytest.mark.asyncio
async def test_project_init_accepts_config_with_error_key(harness):
    # Regression: the `_parse_json_dict` helper uses a one-key
    # `{"error": ...}` dict as its parse-failure sentinel, which conflates
    # with a user config that legitimately has an "error" key (e.g.
    # `{"error": "warn"}`). project_init inlines its own JSON parse to
    # avoid this collision.
    result = await harness.call("project_init", {
        "slug": "error-key-config",
        "repos": "/a",
        "config": '{"error": "warn"}',
    })
    assert "error" not in result
    assert result["config"] == {"error": "warn"}


@pytest.mark.asyncio
async def test_get_project_found(harness):
    await harness.call("project_init", {"slug": "hit", "repos": "/a"})
    result = await harness.call("get_project", {"slug": "hit"})
    assert result["project"]["slug"] == "hit"


@pytest.mark.asyncio
async def test_get_project_missing_returns_none(harness):
    result = await harness.call("get_project", {"slug": "ghost"})
    assert result == {"project": None}


@pytest.mark.asyncio
async def test_get_project_rejects_bad_slug(harness):
    result = await harness.call("get_project", {"slug": "BAD"})
    assert "error" in result
    assert "slug" in result["error"].lower()


# -- review_staged_diff (fr_developer_6ecd0c01) --


def test_review_staged_diff_skill_registered(harness):
    harness.assert_skill_exists("review_staged_diff", description="staged")


@pytest.mark.asyncio
async def test_review_staged_diff_requires_cwd(harness):
    result = await harness.call("review_staged_diff", {"cwd": ""})
    assert "error" in result
    assert "cwd is required" in result["error"]


@pytest.mark.asyncio
async def test_review_staged_diff_rejects_empty_staged(harness, git_repo):
    # Clean git_repo has nothing staged; handler must refuse rather
    # than calling the reviewer with an empty string.
    called = {"count": 0}

    async def mock_request(**kwargs):
        called["count"] += 1
        return {"result": {}}

    harness.agent.request = mock_request
    result = await harness.call("review_staged_diff", {"cwd": str(git_repo)})
    assert "error" in result
    assert "no staged changes" in result["error"]
    assert called["count"] == 0, "reviewer must not be invoked when there's no diff"


@pytest.mark.asyncio
async def test_review_staged_diff_forwards_raw_diff(harness, git_repo):
    # Stage a file mutation so git diff --cached returns real content.
    # The handler must pipe those raw bytes — not a summary — into
    # reviewer.review_diff.
    (git_repo / "a.txt").write_text("first\nsecond line\n")
    import subprocess
    subprocess.run(["git", "add", "a.txt"], cwd=str(git_repo), check=True)

    captured: dict = {}
    fake_review = {
        "result": {
            "findings": [],
            "disposition": "approved",
            "model": "fake-model",
        }
    }

    async def mock_request(**kwargs):
        captured.update(kwargs)
        return fake_review

    harness.agent.request = mock_request

    result = await harness.call("review_staged_diff", {
        "cwd": str(git_repo),
        "backend": "ollama",
        "model": "qwen2.5-coder:14b",
        "severity_floor": "note",
        "timeout_s": 45,
    })

    assert result == fake_review["result"]

    # Routing shape: agent_type + operation + timeout.
    assert captured["agent_type"] == "reviewer"
    assert captured["operation"] == "review_diff"
    assert captured["timeout"] == 45

    # Payload: raw diff bytes (not a summary), plus forwarded tunables.
    forwarded = captured["args"]
    assert "diff" in forwarded
    assert forwarded["diff"].startswith("diff --git"), (
        "review_staged_diff must forward raw `git diff --cached` output; "
        f"got leading {forwarded['diff'][:40]!r}"
    )
    assert "second line" in forwarded["diff"]
    assert forwarded["backend"] == "ollama"
    assert forwarded["model"] == "qwen2.5-coder:14b"
    assert forwarded["severity_floor"] == "note"
    # context default includes cwd + branch.
    assert str(git_repo) in forwarded["context"]
    assert "main" in forwarded["context"]


@pytest.mark.asyncio
async def test_review_staged_diff_caller_context_wins(harness, git_repo):
    # If the caller sets context explicitly, the handler must not overwrite
    # it with the cwd/branch default.
    (git_repo / "a.txt").write_text("first\nb\n")
    import subprocess
    subprocess.run(["git", "add", "a.txt"], cwd=str(git_repo), check=True)

    captured: dict = {}

    async def mock_request(**kwargs):
        captured.update(kwargs)
        return {"result": {"findings": []}}

    harness.agent.request = mock_request

    await harness.call("review_staged_diff", {
        "cwd": str(git_repo),
        "context": "pre-push review for PR #123 (caller-supplied)",
    })
    assert captured["args"]["context"] == "pre-push review for PR #123 (caller-supplied)"


@pytest.mark.asyncio
async def test_review_staged_diff_defaults_fast_true(harness, git_repo):
    # The pre-push gate is a quick local pass by default: `fast` is forwarded as
    # True so the reviewer pins its fast local tier for a large diff instead of
    # escalating to Claude (fr_khonliang-developer_bd76b5cc).
    (git_repo / "a.txt").write_text("x\ny\n")
    import subprocess
    subprocess.run(["git", "add", "a.txt"], cwd=str(git_repo), check=True)

    captured: dict = {}

    async def mock_request(**kwargs):
        captured.update(kwargs)
        return {"result": {"findings": []}}

    harness.agent.request = mock_request

    await harness.call("review_staged_diff", {"cwd": str(git_repo)})
    assert captured["args"]["fast"] is True


@pytest.mark.asyncio
async def test_review_staged_diff_fast_opt_out(harness, git_repo):
    # `fast=false` opts into a full-rigor local pass; the handler forwards the
    # explicit False (a bool, so it bypasses the string-tunable loop).
    (git_repo / "a.txt").write_text("x\ny\n")
    import subprocess
    subprocess.run(["git", "add", "a.txt"], cwd=str(git_repo), check=True)

    captured: dict = {}

    async def mock_request(**kwargs):
        captured.update(kwargs)
        return {"result": {"findings": []}}

    harness.agent.request = mock_request

    await harness.call("review_staged_diff", {"cwd": str(git_repo), "fast": False})
    assert captured["args"]["fast"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("raw,expected", [
    ("false", False), ("0", False), ("no", False), ("off", False),
    ("true", True),
    # Empty / whitespace is the bus's "unset" sentinel → documented True default
    # (NOT False), so an un-set flag still gets the quick pre-push gate.
    ("", True), ("   ", True),
])
async def test_review_staged_diff_fast_parses_string_boolean(harness, git_repo, raw, expected):
    # The bus serializes boolean flags as strings; `fast` must opt out on
    # "false"/"0"/"no"/"off", while empty/absent falls back to the True default.
    (git_repo / "a.txt").write_text("x\ny\n")
    import subprocess
    subprocess.run(["git", "add", "a.txt"], cwd=str(git_repo), check=True)

    captured: dict = {}

    async def mock_request(**kwargs):
        captured.update(kwargs)
        return {"result": {"findings": []}}

    harness.agent.request = mock_request

    await harness.call("review_staged_diff", {"cwd": str(git_repo), "fast": raw})
    assert captured["args"]["fast"] is expected


@pytest.mark.asyncio
async def test_review_staged_diff_rejects_invalid_timeout(harness, git_repo):
    # Stage a file so we'd otherwise reach the reviewer-call site; the
    # handler must refuse before calling self.request() for any timeout
    # that isn't a positive finite number.
    (git_repo / "a.txt").write_text("first\nb\n")
    import subprocess
    subprocess.run(["git", "add", "a.txt"], cwd=str(git_repo), check=True)

    invocations = {"count": 0}

    async def mock_request(**kwargs):
        invocations["count"] += 1
        return {"result": {"findings": []}}

    harness.agent.request = mock_request

    for bad in ("slow", 0, -5, float("inf"), float("nan")):
        result = await harness.call("review_staged_diff", {
            "cwd": str(git_repo),
            "timeout_s": bad,
        })
        assert "error" in result, f"timeout_s={bad!r} must be rejected, got {result!r}"
        assert "timeout_s" in result["error"].lower()

    assert invocations["count"] == 0, (
        "review_staged_diff must not call reviewer on invalid timeout_s"
    )


def _stage_a_file(git_repo):
    (git_repo / "a.txt").write_text("first\nsecond\n")
    import subprocess
    subprocess.run(["git", "add", "a.txt"], cwd=str(git_repo), check=True)


def _assert_skip_result(result, timeout_s):
    # The synthetic result must be exactly the shape sign_off_trailer maps to
    # review-skipped: errored + (ollama, backend_timeout), zero findings.
    assert "error" in result  # carries the note, but NOT the hard {"error": ...} envelope
    assert result["disposition"] == "errored"
    assert result["error_category"] == "backend_timeout"
    assert result["backend"] == "ollama"
    assert result["findings"] == []
    assert f"{timeout_s}" in result["error"]


@pytest.mark.asyncio
async def test_review_staged_diff_timeout_exception_degrades_to_skip(harness, git_repo):
    # A transport timeout (httpx *Timeout, read timeout = bus timeout + 5s) must
    # degrade to a non-blocking review-skipped result, not a hard error that blocks
    # the commit (fr_khonliang-developer_96f5b3df).
    _stage_a_file(git_repo)

    class _FakeReadTimeout(Exception):
        pass

    async def mock_request(**kwargs):
        raise _FakeReadTimeout("read operation timed out")

    harness.agent.request = mock_request
    result = await harness.call("review_staged_diff", {"cwd": str(git_repo), "timeout_s": 90})
    _assert_skip_result(result, 90)


@pytest.mark.asyncio
async def test_review_staged_diff_bus_timeout_envelope_degrades_to_skip(harness, git_repo):
    # DOMINANT path: the bus enforces the caller timeout server-side and returns a
    # {"error": "timeout ...", "trace_id": ...} envelope (no "result"). That must
    # also degrade to review-skipped.
    _stage_a_file(git_repo)

    async def mock_request(**kwargs):
        return {"error": "timeout after 3 attempts", "trace_id": "t-abc"}

    harness.agent.request = mock_request
    result = await harness.call("review_staged_diff", {"cwd": str(git_repo), "timeout_s": 120})
    _assert_skip_result(result, 120)


@pytest.mark.asyncio
async def test_review_staged_diff_non_timeout_envelope_stays_hard_error(harness, git_repo):
    # A NON-timeout bus error (reviewer down) must NOT be mislabeled as a timeout
    # skip — it stays an honest hard error.
    _stage_a_file(git_repo)

    async def mock_request(**kwargs):
        return {"error": "no healthy agent found for reviewer", "trace_id": "t"}

    harness.agent.request = mock_request
    result = await harness.call("review_staged_diff", {"cwd": str(git_repo)})
    assert result == {"error": "no result from reviewer"}
    assert result.get("error_category") is None


@pytest.mark.asyncio
async def test_review_staged_diff_non_timeout_exception_stays_hard_error(harness, git_repo):
    # A non-timeout transport exception (connection refused) stays a hard error.
    _stage_a_file(git_repo)

    async def mock_request(**kwargs):
        raise ConnectionError("connection refused")

    harness.agent.request = mock_request
    result = await harness.call("review_staged_diff", {"cwd": str(git_repo)})
    assert "reviewer request failed" in result["error"]
    assert result.get("error_category") is None


@pytest.mark.asyncio
async def test_review_staged_diff_timeout_not_skipped_when_fast_disabled(harness, git_repo):
    # fast=false size-routes large diffs to Claude/Kimi, so we can't vouch for the
    # backend — a timeout must NOT be mislabeled as an ollama skip; it stays a hard
    # error (codex P2: don't let a non-ollama timeout silently proceed).
    _stage_a_file(git_repo)

    async def mock_request(**kwargs):
        return {"error": "timeout after 3 attempts", "trace_id": "t"}

    harness.agent.request = mock_request
    result = await harness.call(
        "review_staged_diff", {"cwd": str(git_repo), "fast": False}
    )
    assert result == {"error": "no result from reviewer"}
    assert result.get("error_category") is None


@pytest.mark.asyncio
async def test_review_staged_diff_timeout_not_skipped_when_backend_overridden(harness, git_repo):
    # An explicit backend override goes wherever the caller said; a timeout there
    # must NOT be relabeled as an ollama skip — it stays a hard error.
    _stage_a_file(git_repo)

    async def mock_request(**kwargs):
        raise TimeoutError("claude -p timed out")

    harness.agent.request = mock_request
    result = await harness.call(
        "review_staged_diff", {"cwd": str(git_repo), "backend": "claude_cli"}
    )
    assert "reviewer request failed" in result["error"]
    assert result.get("error_category") is None


@pytest.mark.asyncio
async def test_review_staged_diff_reports_reviewer_failure(harness, git_repo):
    (git_repo / "a.txt").write_text("first\nb\n")
    import subprocess
    subprocess.run(["git", "add", "a.txt"], cwd=str(git_repo), check=True)

    async def mock_request(**kwargs):
        raise RuntimeError("reviewer offline")

    harness.agent.request = mock_request

    result = await harness.call("review_staged_diff", {"cwd": str(git_repo)})
    assert "error" in result
    assert "reviewer request failed" in result["error"]
    assert "reviewer offline" in result["error"]


# ---------------------------------------------------------------------------
# fr_developer_69973285 — skill-handler project pass-through
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_promote_fr_defaults_project_to_default_project(harness):
    from developer.project_store import DEFAULT_PROJECT
    result = await harness.call("promote_fr", {
        "target": "developer", "title": "default-proj-fr", "description": "d",
    })
    assert result["project"] == DEFAULT_PROJECT
    # Round-trips through the store.
    got = await harness.call("get_fr_local", {"fr_id": result["fr_id"]})
    assert got["project"] == DEFAULT_PROJECT


@pytest.mark.asyncio
async def test_promote_fr_default_returns_brief_lifecycle_shape(harness):
    """Legacy callers see no behavior change — minimal lifecycle dict."""
    result = await harness.call("promote_fr", {
        "target": "developer", "title": "brief", "description": "d",
    })
    assert set(result.keys()) == {"fr_id", "target", "priority", "status", "project"}
    # The verbose fields don't leak in the default shape.
    assert "description" not in result
    assert "title" not in result


@pytest.mark.asyncio
async def test_promote_fr_detail_full_returns_public_fr_dict(harness):
    """detail='full' returns the public FR dict so caller can verify
    the description / backing_papers landed without a follow-up
    get_fr_local round-trip (fr_developer_9d6abe20).
    """
    result = await harness.call("promote_fr", {
        "target": "developer",
        "title": "verifyme",
        "description": "the body i want to confirm landed",
        "concept": "round-trip elimination",
        "backing_papers": "paper-A,paper-B",
        "detail": "full",
    })
    assert result["title"] == "verifyme"
    assert result["description"] == "the body i want to confirm landed"
    assert result["concept"] == "round-trip elimination"
    assert result["backing_papers"] == ["paper-A", "paper-B"]
    # `id` is the canonical FR-store key; `fr_id` alias preserved so
    # callers that switch from brief to full don't break.
    assert "id" in result
    assert result["fr_id"] == result["id"]
    assert result["status"] == "open"


@pytest.mark.asyncio
async def test_promote_fr_rejects_unknown_detail_value(harness):
    result = await harness.call("promote_fr", {
        "target": "developer", "title": "x", "description": "d",
        "detail": "verbose",
    })
    assert "error" in result
    assert "detail" in result["error"]


@pytest.mark.asyncio
async def test_promote_fr_passes_project_through_to_store(harness):
    result = await harness.call("promote_fr", {
        "target": "developer", "title": "alpha-proj-fr", "description": "d",
        "project": "alpha",
    })
    assert result["project"] == "alpha"
    got = await harness.call("get_fr_local", {"fr_id": result["fr_id"]})
    assert got["project"] == "alpha"


@pytest.mark.asyncio
async def test_list_frs_local_filters_by_project(harness):
    # One default-project FR and one alpha FR; ensure the filter
    # reaches the store.
    default_fr = await harness.call("promote_fr", {
        "target": "developer", "title": "d-fr", "description": "d",
    })
    alpha_fr = await harness.call("promote_fr", {
        "target": "developer", "title": "a-fr", "description": "a",
        "project": "alpha",
    })
    alpha_only = await harness.call("list_frs_local", {"project": "alpha"})
    ids = {f["id"] for f in alpha_only["frs"]}
    assert alpha_fr["fr_id"] in ids
    assert default_fr["fr_id"] not in ids
    # Empty project → all projects (None at the store).
    all_of_them = await harness.call("list_frs_local", {})
    all_ids = {f["id"] for f in all_of_them["frs"]}
    assert {default_fr["fr_id"], alpha_fr["fr_id"]} <= all_ids


@pytest.mark.asyncio
async def test_next_fr_local_filters_by_project(harness):
    default_fr = await harness.call("promote_fr", {
        "target": "developer", "title": "d-next", "description": "d",
    })
    alpha_fr = await harness.call("promote_fr", {
        "target": "developer", "title": "a-next", "description": "a",
        "project": "alpha",
    })
    # Scoped to alpha should pick alpha_fr (only ready candidate there).
    result = await harness.call("next_fr_local", {"project": "alpha"})
    assert result["fr"] is not None
    assert result["fr"]["id"] == alpha_fr["fr_id"]


# -- cross-project FR filing (fr_developer_b053cf8b) ---------------------


@pytest.mark.asyncio
async def test_promote_fr_handler_sets_origin_project(harness):
    result = await harness.call("promote_fr", {
        "target": "developer", "title": "Cross-filed via handler", "description": "d",
        "origin_project": "genealogy",
    })
    got = await harness.call("get_fr_local", {"fr_id": result["fr_id"]})
    assert got["origin_project"] == "genealogy"


@pytest.mark.asyncio
async def test_promote_fr_handler_defaults_origin_project_to_none(harness):
    result = await harness.call("promote_fr", {
        "target": "developer", "title": "Same-project via handler", "description": "d",
    })
    got = await harness.call("get_fr_local", {"fr_id": result["fr_id"]})
    assert got["origin_project"] is None


@pytest.mark.asyncio
async def test_promote_fr_handler_rejects_unregistered_target_for_cross_project_filing(harness):
    result = await harness.call("promote_fr", {
        "target": "developer", "title": "Should fail", "description": "d",
        "project": "unregistered-target", "origin_project": "genealogy",
    })
    assert "error" in result
    assert "not registered" in result["error"]


@pytest.mark.asyncio
async def test_promote_fr_handler_accepts_registered_target_for_cross_project_filing(harness):
    harness.agent.pipeline.projects.create("genealogy-target", repos=[])
    result = await harness.call("promote_fr", {
        "target": "developer", "title": "Should pass", "description": "d",
        "project": "genealogy-target", "origin_project": "genealogy",
    })
    assert "error" not in result
    assert result["project"] == "genealogy-target"


@pytest.mark.asyncio
async def test_promote_fr_handler_same_project_ignores_registry_even_unregistered(harness):
    """Same-project promote_fr (no origin_project) must keep accepting
    an arbitrary, unregistered project slug — validation only kicks in
    for genuine cross-project filing (Codex-equivalent regression guard
    for the fix that scoped project_store to origin_project-only calls)."""
    result = await harness.call("promote_fr", {
        "target": "developer", "title": "Same project unregistered slug", "description": "d",
        "project": "still-unregistered",
    })
    assert "error" not in result
    assert result["project"] == "still-unregistered"


@pytest.mark.asyncio
async def test_list_frs_by_origin_handler(harness):
    same = await harness.call("promote_fr", {
        "target": "developer", "title": "Same origin test", "description": "d",
    })
    cross = await harness.call("promote_fr", {
        "target": "developer", "title": "Cross origin test", "description": "d",
        "origin_project": "genealogy",
    })
    result = await harness.call("list_frs_by_origin", {"origin_project": "genealogy"})
    ids = {f["id"] for f in result["frs"]}
    assert cross["fr_id"] in ids
    assert same["fr_id"] not in ids


@pytest.mark.asyncio
async def test_list_frs_by_origin_requires_origin_project(harness):
    result = await harness.call("list_frs_by_origin", {})
    assert "error" in result


@pytest.mark.asyncio
async def test_next_fr_local_filters_by_concept(harness):
    """``concept`` filter scopes the search to one concept tag — closes
    the ``fr_developer_39a58719`` dogfood gap where the user was actively
    building MS-bench-A through MS-bench-F and ``next_fr_local``
    surfaced an unrelated months-old AIOS-derived FR instead of an
    A1-tier benchmark FR within their active concept lane.
    """
    bench_a = await harness.call("promote_fr", {
        "target": "benchmark", "title": "bench A1", "description": "x",
        "priority": "high", "concept": "benchmark-agent",
    })
    other = await harness.call("promote_fr", {
        "target": "developer", "title": "unrelated", "description": "y",
        "priority": "high", "concept": "review-cycle-qol",
    })
    # With the concept filter, only the matching concept's FR can win.
    scoped = await harness.call("next_fr_local", {"concept": "benchmark-agent"})
    assert scoped["fr"] is not None
    assert scoped["fr"]["id"] == bench_a["fr_id"]
    # Empty concept = all concepts; ``FRStore.next_fr`` is
    # deterministic (priority desc, then ``created_at`` ascending)
    # so the unscoped call returns ``bench_a`` because it has the
    # earlier created_at. Force distinct timestamps via the store's
    # write path (back-to-back ``promote_fr`` calls can tie on
    # systems with coarse clock resolution; PR #66 review pass-11
    # finding 1) so the tie-break is observable instead of being
    # left to clock-grain luck.
    bench_record = harness.agent.pipeline.frs.get(bench_a["fr_id"])
    bench_record.created_at = 100.0
    harness.agent.pipeline.frs._store(bench_record)
    other_record = harness.agent.pipeline.frs.get(other["fr_id"])
    other_record.created_at = 200.0
    harness.agent.pipeline.frs._store(other_record)
    unscoped = await harness.call("next_fr_local", {})
    assert unscoped["fr"] is not None
    assert unscoped["fr"]["id"] == bench_a["fr_id"], (
        "tie-break on (high, oldest created_at) should land on "
        f"bench_a, got {unscoped['fr']['id']!r}"
    )


@pytest.mark.asyncio
async def test_next_fr_local_filters_by_milestone_id(harness):
    """``milestone_id`` filter restricts the search to FRs in the
    milestone's bundle. Useful for "what should I do next on this
    specific milestone" — bypasses every other in-flight FR.
    fr_developer_39a58719 dogfood case.
    """
    in_ms = await harness.call("promote_fr", {
        "target": "developer", "title": "in milestone", "description": "x",
        "priority": "high", "concept": "ms-cluster-x",
    })
    not_in_ms = await harness.call("promote_fr", {
        "target": "developer", "title": "not in milestone", "description": "y",
        "priority": "high", "concept": "other",
    })
    work_unit = json.dumps({
        "name": "ms-cluster-x bundle",
        "targets": ["developer"],
        "frs": [{"fr_id": in_ms["fr_id"], "description": "in milestone",
                 "priority": "high"}],
    })
    propose = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": work_unit,
        "title": "ms-cluster-x test",
    })
    ms_id = propose["milestone"]["id"]

    scoped = await harness.call("next_fr_local", {"milestone_id": ms_id})
    assert scoped["fr"] is not None
    assert scoped["fr"]["id"] == in_ms["fr_id"]
    assert scoped["fr"]["id"] != not_in_ms["fr_id"]


@pytest.mark.asyncio
async def test_next_fr_local_returns_reason_for_unknown_milestone(harness):
    """An unknown ``milestone_id`` returns ``{fr: null, reason: ...}``
    rather than crashing or silently falling through to the unscoped
    search. Caller-visible failure mode."""
    result = await harness.call("next_fr_local", {
        "milestone_id": "ms_developer_does_not_exist",
    })
    assert result["fr"] is None
    assert "unknown milestone id" in result["reason"]


@pytest.mark.asyncio
async def test_next_fr_local_no_ready_reason_includes_active_scope(harness):
    """When a scoped call hits zero ready FRs, the ``reason`` string
    must include the active filters (target, project, concept,
    milestone_id) so the caller knows which filters narrowed the
    search rather than guessing whether the unblocked-deps check or
    the scope was the gate. PR #66 review pass-3 finding 1."""
    # No FR matches the (target, concept) combo so the search
    # legitimately returns null — and the reason must mention both
    # filters so the caller can see what scoped them out.
    result = await harness.call("next_fr_local", {
        "target": "benchmark",
        "concept": "no-such-concept",
    })
    assert result["fr"] is None
    reason = result["reason"]
    assert "no ready FRs" in reason
    assert "target='benchmark'" in reason, reason
    assert "concept='no-such-concept'" in reason, reason


@pytest.mark.asyncio
async def test_next_fr_local_milestone_id_resolves_merged_fr_ids(harness):
    """Milestones store FR ids in their pre-merge form so historical
    bundles stay stable after merges. ``next_fr`` matches against
    ``fr.id`` (the current id), so a milestone whose source FRs got
    merged into a replacement would otherwise produce a misleading
    "no ready FRs" — even when the open replacement is the obvious
    next step. The handler must walk each stored id through
    ``resolve_id`` and include BOTH the original and resolved id in
    the scope set. PR #66 review pass-5.
    """
    # Two source FRs that we'll merge together; the merged-in
    # replacement is the open FR that should surface as next.
    a = harness.agent.pipeline.frs.promote(
        target="developer", title="merge source A", description="x",
        priority="high",
    )
    b = harness.agent.pipeline.frs.promote(
        target="developer", title="merge source B", description="y",
        priority="high",
    )
    replacement = harness.agent.pipeline.frs.merge(
        source_ids=[a.id, b.id],
        title="merged replacement", description="z", priority="high",
    )

    # Build a milestone whose stored fr_ids are the pre-merge ids.
    work_unit = json.dumps({
        "name": "merge-aware milestone",
        "targets": ["developer"],
        "frs": [{"fr_id": a.id, "description": "x", "priority": "high"},
                {"fr_id": b.id, "description": "y", "priority": "high"}],
    })
    proposed = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": work_unit,
        "title": "merge-resolve test",
    })
    ms_id = proposed["milestone"]["id"]

    # Without resolution, fr_id_set = {a, b} would miss the
    # replacement's id and return null. With resolution, the set
    # includes the replacement and ``next_fr`` lands on it.
    result = await harness.call("next_fr_local", {"milestone_id": ms_id})
    assert result["fr"] is not None, (
        f"milestone-scoped next_fr_local missed the merged replacement; "
        f"reason={result.get('reason')!r}"
    )
    assert result["fr"]["id"] == replacement.id


@pytest.mark.asyncio
async def test_next_fr_local_distinguishes_empty_scope_from_unready(harness):
    """The empty-result reason distinguishes "no FRs match scope"
    from "FRs match scope but none are ready (in-progress, blocked,
    terminal)". Without this split, a scope that excludes every FR
    would still inherit the misleading "all blocked/terminal" tail.
    PR #66 review pass-4 finding."""
    # Case 1: scope excludes all FRs → "no FRs match this scope".
    empty_scope = await harness.call("next_fr_local", {
        "target": "benchmark",
        "concept": "no-such-concept",
    })
    assert empty_scope["fr"] is None
    assert "no FRs match this scope" in empty_scope["reason"], empty_scope["reason"]

    # Case 2: scope has FRs but none are ready (all in-progress).
    # Promote one FR, transition it to in_progress so the readiness
    # check fails on the only candidate.
    fr = await harness.call("promote_fr", {
        "target": "developer", "title": "in-progress only",
        "description": "x", "priority": "high", "concept": "exhausted-lane",
    })
    harness.agent.pipeline.frs.update_status(fr["fr_id"], "in_progress")
    unready = await harness.call("next_fr_local", {
        "concept": "exhausted-lane",
    })
    assert unready["fr"] is None
    reason = unready["reason"]
    assert "no FRs match this scope" not in reason, reason
    assert "1 FR(s) match scope but none are ready" in reason, reason
    assert "in-progress, blocked, or terminal" in reason, reason


@pytest.mark.asyncio
async def test_next_fr_local_normalizes_padded_target_arg(harness):
    """``target=' developer '`` (whitespace-padded by an upstream
    serializer) must match a stored target rather than silently
    failing. PR #66 review pass-3 finding 2: ``target`` was being
    passed through without the ``str(...).strip()`` normalization
    applied to ``project`` / ``concept`` / ``milestone_id``."""
    fr = await harness.call("promote_fr", {
        "target": "developer", "title": "padded-target", "description": "x",
        "priority": "high",
    })
    result = await harness.call("next_fr_local", {"target": " developer "})
    assert result["fr"] is not None, (
        "padded target arg failed to match; whitespace normalization "
        "regressed"
    )
    assert result["fr"]["id"] == fr["fr_id"]


def test_next_fr_filter_scope_preserves_falsy_but_meaningful_values(harness):
    """``_filter_scope`` must distinguish ``None`` ("filter unset") from
    other falsy values like ``0`` / ``False`` (filter set to that
    literal). The earlier ``str(value or "")`` form would collapse
    both into ``""`` and silently drop the filter — a regression
    against the "supports non-string inputs" contract added on
    pass-7. PR #66 review pass-9 finding 1.
    """
    store = harness.agent.pipeline.frs
    # Stored target is the literal string "0" — would-be-falsy if
    # collapsed via ``str(target or "")``.
    fr_zero = store.promote(
        target="0", title="literal zero target",
        description="x", priority="high",
    )
    fr_other = store.promote(
        target="other", title="other target",
        description="y", priority="high",
    )
    # ``target=0`` (int) should coerce to "0" and filter to fr_zero
    # only — NOT silently broaden to "all targets".
    result = store.next_fr(target=0)
    assert result is not None
    assert result.id == fr_zero.id, (
        f"target=0 didn't filter to literal '0' target; got "
        f"{result.id!r} (other={fr_other.id!r}). "
        f"``or ''`` may have collapsed 0 → ''"
    )


def test_next_fr_filter_scope_coerces_non_string_args_without_crashing(harness):
    """``_filter_scope`` accepts non-string ``target``/``concept`` from
    internal callers (an int, a ``Path``, etc.) and coerces via
    ``str(...)`` before stripping, matching the docstring contract.
    Bare ``.strip()`` would raise AttributeError on non-string input
    — a regression vs the pre-pass-6 ``next_fr`` impl which simply
    compared values without normalization. PR #66 review pass-7.
    """
    store = harness.agent.pipeline.frs
    fr = store.promote(
        target="123", title="numeric target",
        description="x", priority="high",
    )
    # Pass an int as target — docstring says ``str(value).strip()``,
    # so this must coerce to "123" rather than crash.
    result = store.next_fr(target=123)
    assert result is not None, (
        "non-string target crashed _filter_scope; coercion regressed"
    )
    assert result.id == fr.id
    # ``count_in_scope`` shares the path; same expectation.
    assert store.count_in_scope(target=123) >= 1


def test_next_fr_filter_scope_normalizes_target_at_store_tier(harness):
    """Whitespace normalization for ``target`` lives in
    ``FRStore._filter_scope`` (PR #66 pass-6) so direct callers of
    ``next_fr`` / ``count_in_scope`` — not just the bus handler —
    get the same forgiving behavior. Otherwise a future path that
    bypasses ``handle_next_fr_local`` would silently fail on padded
    target values, even though the helper centralizes scope rules.
    """
    store = harness.agent.pipeline.frs
    fr = store.promote(
        target="developer", title="store-tier padded target",
        description="x", priority="high",
    )
    # Pad the target with leading/trailing whitespace and call
    # ``next_fr`` directly (not via the handler). It must still match.
    result = store.next_fr(target=" developer ")
    assert result is not None, (
        "FRStore.next_fr didn't strip padded target; the handler-side "
        "strip is masking a missing centralization"
    )
    assert result.id == fr.id
    # ``count_in_scope`` shares the same path; same expectation.
    assert store.count_in_scope(target=" developer ") >= 1


@pytest.mark.asyncio
async def test_next_fr_local_returns_reason_for_milestone_with_no_frs(harness):
    """A milestone whose ``fr_ids`` is empty (rare — usually
    propose_from_work_unit wouldn't produce one — but defensively
    covered) surfaces a distinct reason rather than confusing
    "no ready FRs" output."""
    # Manually place a milestone with empty fr_ids via the store path.
    from developer.milestone_store import Milestone, MILESTONE_STATUS_PROPOSED
    empty_ms = Milestone(
        id="ms_developer_empty_test",
        title="empty bundle",
        target="developer",
        status=MILESTONE_STATUS_PROPOSED,
        summary="empty",
        fr_ids=[],
        work_unit={"name": "empty", "targets": ["developer"], "frs": []},
    )
    harness.agent.pipeline.milestones._store(empty_ms)

    result = await harness.call("next_fr_local", {
        "milestone_id": "ms_developer_empty_test",
    })
    assert result["fr"] is None
    assert "no FRs in its bundle" in result["reason"]


@pytest.mark.asyncio
async def test_file_bug_passes_project_through(harness):
    result = await harness.call("file_bug", {
        "target": "developer", "title": "b", "description": "d",
        "observed_entity": "x", "project": "genealogy",
    })
    assert result["project"] == "genealogy"


@pytest.mark.asyncio
async def test_list_bugs_filters_by_project(harness):
    a = await harness.call("file_bug", {
        "target": "developer", "title": "alpha-b", "description": "d1",
        "observed_entity": "e1", "project": "alpha",
    })
    b = await harness.call("file_bug", {
        "target": "developer", "title": "beta-b", "description": "d2",
        "observed_entity": "e2", "project": "beta",
    })
    alpha_only = await harness.call("list_bugs", {"project": "alpha"})
    ids = {bug["id"] for bug in alpha_only["bugs"]}
    assert a["bug_id"] in ids
    assert b["bug_id"] not in ids


@pytest.mark.asyncio
async def test_log_dogfood_passes_project_through(harness):
    result = await harness.call("log_dogfood", {
        "observation": "project-pass-obs", "project": "alpha-app",
    })
    assert result["project"] == "alpha-app"


@pytest.mark.asyncio
async def test_list_dogfood_filters_by_project(harness):
    a = await harness.call("log_dogfood", {
        "observation": "alpha obs", "project": "alpha",
    })
    b = await harness.call("log_dogfood", {
        "observation": "beta obs", "project": "beta",
    })
    alpha_only = await harness.call("list_dogfood", {"project": "alpha"})
    ids = {d["id"] for d in alpha_only["dogfood"]}
    assert a["dog_id"] in ids
    assert b["dog_id"] not in ids


@pytest.mark.asyncio
async def test_list_milestones_filters_by_project(harness):
    # Seed two milestones with distinct fr_ids so they get separate ids,
    # one default and one explicit.
    def _wu(name, fr_id):
        return {
            "name": name,
            "targets": ["developer"],
            "rank": 1,
            "frs": [{"fr_id": fr_id, "target": "developer", "title": fr_id}],
        }
    import json
    default_ms = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": json.dumps(_wu("A", "fr_developer_a0000001")),
    })
    alpha_ms = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": json.dumps(_wu("B", "fr_developer_b0000001")),
        "project": "alpha",
    })
    alpha_only = await harness.call("list_milestones", {"project": "alpha"})
    ids = {m["id"] for m in alpha_only["milestones"]}
    assert alpha_ms["milestone"]["id"] in ids
    assert default_ms["milestone"]["id"] not in ids


@pytest.mark.asyncio
async def test_list_frs_local_string_false_include_all_not_truthy(harness):
    # Regression: naive bool("false") == True would silently include
    # terminal-state FRs when a caller sends a JSON/CLI string.
    # _bool_arg correctly treats "false" / "0" / "no" / "" as falsey.
    # Seeding a terminal FR and asserting visibility is how this test
    # actually detects the bug — without a terminal row, include_all
    # flipping True would go unnoticed.
    active = await harness.call("promote_fr", {
        "target": "developer", "title": "active", "description": "d",
    })
    archived = await harness.call("promote_fr", {
        "target": "developer", "title": "stale", "description": "d",
    })
    archived_result = await harness.call("update_fr_status", {
        "fr_id": archived["fr_id"], "status": "archived",
    })
    assert archived_result["status"] == "archived"

    # include_all=True → terminal FR is visible.
    with_archived = await harness.call("list_frs_local", {"include_all": True})
    with_ids = {f["id"] for f in with_archived["frs"]}
    assert archived["fr_id"] in with_ids
    assert active["fr_id"] in with_ids

    # Falsy string variants must HIDE the terminal FR. If _bool_arg
    # regressed to naive bool(), "false" would show the archived row.
    for falsey in ("false", "0", "no", "", "FALSE", "  false  "):
        result = await harness.call("list_frs_local", {"include_all": falsey})
        ids = {f["id"] for f in result["frs"]}
        assert archived["fr_id"] not in ids, (
            f"include_all={falsey!r} leaked a terminal FR"
        )
        assert active["fr_id"] in ids


@pytest.mark.asyncio
async def test_list_milestones_string_false_include_archived_not_truthy(harness):
    def _wu(name, fr_id):
        return {
            "name": name, "targets": ["developer"], "rank": 1,
            "frs": [{"fr_id": fr_id, "target": "developer", "title": fr_id}],
        }
    import json
    # Seed one active and one abandoned milestone so the test
    # actually measures filter behavior, not just call shape.
    active = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": json.dumps(_wu("active-ms", "fr_developer_msa00001")),
    })
    to_abandon = await harness.call("propose_milestone_from_work_unit", {
        "work_unit": json.dumps(_wu("abandon-ms", "fr_developer_msb00002")),
    })
    abandoned = await harness.call("update_milestone_status", {
        "milestone_id": to_abandon["milestone"]["id"],
        "status": "abandoned",
    })
    assert abandoned.get("milestone", {}).get("status") == "abandoned" or \
        abandoned.get("status") == "abandoned"

    # include_archived=True → abandoned milestone visible.
    with_arc = await harness.call("list_milestones", {"include_archived": True})
    with_ids = {m["id"] for m in with_arc["milestones"]}
    assert to_abandon["milestone"]["id"] in with_ids
    assert active["milestone"]["id"] in with_ids

    # Falsy string variants must HIDE the abandoned milestone.
    for falsey in ("false", "0", "no", ""):
        result = await harness.call("list_milestones", {"include_archived": falsey})
        ids = {m["id"] for m in result["milestones"]}
        assert to_abandon["milestone"]["id"] not in ids, (
            f"include_archived={falsey!r} leaked an abandoned milestone"
        )
        assert active["milestone"]["id"] in ids


# -- CLI install dispatch --

def test_main_install_dispatches_through_subclass(monkeypatch):
    """Regression for bug_developer_agent_main_install_uses_base_class_4bb0a5cf.

    main() used to route install/uninstall through BaseAgent.from_cli —
    a classmethod, so the agent it constructed was a BaseAgent and the
    install spec carried BaseAgent's module_name ("agent") and
    agent_type instead of DeveloperAgent's. Assert the object whose
    _do_install runs is the subclass with the right identity fields.
    """
    import sys

    from khonliang_bus import BaseAgent

    from developer import agent as agent_module

    captured = {}

    def fake_do_install(self, _headers):
        captured["agent"] = self

    monkeypatch.setattr(BaseAgent, "_do_install", fake_do_install)
    monkeypatch.setattr(sys, "argv", [
        "khonliang-developer-agent", "install",
        "--id", "developer-test",
        "--bus", "http://localhost:9",
    ])

    with pytest.raises(SystemExit) as excinfo:
        agent_module.main()

    assert excinfo.value.code == 0
    installed = captured["agent"]
    assert isinstance(installed, agent_module.DeveloperAgent)
    assert installed.module_name == "developer.agent"
    assert installed.agent_type == "developer"
    assert installed.agent_id == "developer-test"


# -- FR-status auto-sync on PR merge (fr_developer_c7d5f22b) --

@pytest.mark.asyncio
async def test_sync_fr_status_on_merge_advances_matching_fr(harness):
    """'completed', not 'merged' — Copilot review on PR #84: FR_STATUS_MERGED
    is the FR-to-FR merge/redirect terminal state (capability tracking
    treats it as 'abandoned'); a shipped PR means the work exists, i.e.
    'completed'. FR starts 'open' (never explicitly marked in_progress),
    exercising the in_progress hop in _advance_fr_to_completed.
    """
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Auto-synced FR", description="d",
    )
    assert fr.status == "open"

    await harness.agent._sync_fr_status_on_merge(
        "tolldog/khonliang-developer", 82,
        f"fix(config): register reviewer ({fr.id})",
    )

    updated = harness.agent.pipeline.frs.get(fr.id)
    assert updated.status == "completed"
    assert any(
        "tolldog/khonliang-developer#82" in n.get("notes", "")
        for n in updated.notes_history
    )


@pytest.mark.asyncio
async def test_sync_fr_status_on_merge_completes_in_progress_fr_without_hop(harness):
    """An FR already 'in_progress' completes directly — no redundant
    intermediate transition recorded.
    """
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Already in progress", description="d",
    )
    harness.agent.pipeline.frs.update_status(fr.id, "in_progress")

    await harness.agent._sync_fr_status_on_merge(
        "tolldog/khonliang-developer", 82, f"fix: ship it ({fr.id})",
    )

    updated = harness.agent.pipeline.frs.get(fr.id)
    assert updated.status == "completed"
    # promote (open) + in_progress + completed = 3 entries; no redundant hop.
    assert [n["status"] for n in updated.notes_history] == [
        "open", "in_progress", "completed",
    ]


@pytest.mark.asyncio
async def test_sync_fr_status_on_merge_ignores_title_without_fr_id(harness):
    """No fr_<target>_<hex> in the title — no-op, no crash."""
    await harness.agent._sync_fr_status_on_merge(
        "tolldog/khonliang-developer", 99, "chore: bump deps",
    )


@pytest.mark.asyncio
async def test_sync_fr_status_on_merge_reports_gap_on_illegal_transition(harness):
    """A terminal FR (already merged/archived) named in a second PR's
    title must not raise out of the background poll loop — the illegal
    transition is reported as a gap instead.
    """
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Already terminal", description="d",
    )
    harness.agent.pipeline.frs.update_status(fr.id, "archived")

    gaps: list[str] = []

    async def fake_report_gap(operation, reason):
        gaps.append(reason)

    harness.agent._safe_report_gap = fake_report_gap

    # Must not raise even though archived->completed is illegal.
    await harness.agent._sync_fr_status_on_merge(
        "tolldog/khonliang-developer", 100, f"fix: whatever ({fr.id})",
    )

    unchanged = harness.agent.pipeline.frs.get(fr.id)
    assert unchanged.status == "archived"
    # Copilot review on PR #84: the gap message must name the real
    # target status ("-> completed"), not an artifact of a blanket
    # catch-and-retry-via-in_progress implementation.
    assert len(gaps) == 1
    assert "archived" in gaps[0] and "completed" in gaps[0]
    assert "in_progress" not in gaps[0]


@pytest.mark.asyncio
async def test_sync_fr_status_on_merge_refuses_completing_a_merge_target(harness):
    """Codex review on PR #84: a PR title can name an FR id that was
    later merged/redirected into a larger consolidated FR. Following
    the redirect would let one source FR's merge complete the WHOLE
    target FR, potentially unblocking dependents before the target's
    combined scope actually shipped. Must refuse and report a gap
    instead, leaving the target's status untouched.
    """
    source = harness.agent.pipeline.frs.promote(
        target="developer", title="Source FR", description="d",
    )
    other_source = harness.agent.pipeline.frs.promote(
        target="developer", title="Other source FR", description="d",
    )
    merged = harness.agent.pipeline.frs.merge(
        source_ids=[source.id, other_source.id],
        title="Consolidated FR", description="d",
    )

    gaps: list[str] = []

    async def fake_report_gap(operation, reason):
        gaps.append(reason)

    harness.agent._safe_report_gap = fake_report_gap

    # A PR title naming the OLD (now-redirected) source FR id.
    await harness.agent._sync_fr_status_on_merge(
        "tolldog/khonliang-developer", 101, f"fix: old scope ({source.id})",
    )

    unchanged = harness.agent.pipeline.frs.get(merged.id)
    assert unchanged.status == "open"
    assert len(gaps) == 1
    assert source.id in gaps[0]
    assert merged.id in gaps[0]


@pytest.mark.asyncio
async def test_sync_fr_status_on_merge_is_idempotent_on_already_completed_fr(harness):
    """Codex review on PR #84: a crash-retry (the watcher died after
    _sync_fr_status_on_merge completed the FR but before
    pr_watcher_merge_sync.synced_at was marked) reaches this method
    again with the FR already 'completed'. update_status appends a
    notes_history entry even for a same-status call, so an
    unconditional retry would spam a duplicate audit line on every
    crash-retry. Must be a no-op once already completed.
    """
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Already completed", description="d",
    )
    harness.agent.pipeline.frs.update_status(fr.id, "in_progress")
    harness.agent.pipeline.frs.update_status(fr.id, "completed")
    before = harness.agent.pipeline.frs.get(fr.id)
    history_len_before = len(before.notes_history)

    await harness.agent._sync_fr_status_on_merge(
        "tolldog/khonliang-developer", 102, f"fix: retry ({fr.id})",
    )

    after = harness.agent.pipeline.frs.get(fr.id)
    assert after.status == "completed"
    assert len(after.notes_history) == history_len_before


# -- reverse links on PR merge (fr_developer_cfe3001c) -------------------


@pytest.mark.asyncio
async def test_sync_fr_status_on_merge_records_linked_pr(harness):
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Linked PR test", description="d",
    )

    await harness.agent._sync_fr_status_on_merge(
        "tolldog/khonliang-developer", 200, f"fix: ship it ({fr.id})",
    )

    updated = harness.agent.pipeline.frs.get(fr.id)
    assert len(updated.linked_prs) == 1
    assert updated.linked_prs[0]["repo"] == "tolldog/khonliang-developer"
    assert updated.linked_prs[0]["number"] == 200
    assert updated.linked_prs[0]["state"] == "merged"


@pytest.mark.asyncio
async def test_sync_fr_status_on_merge_records_real_github_merged_at(harness):
    """Codex R7 on PR #93: merged_at must be GitHub's actual merge
    timestamp (threaded through from the watcher/merge_pr_and_sync),
    not this hook's own run time — a delayed sync would otherwise
    record the wrong chronology."""
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Merged-at accuracy test", description="d",
    )

    await harness.agent._sync_fr_status_on_merge(
        "tolldog/khonliang-developer", 204, f"fix: ship it ({fr.id})",
        merged_at="2026-04-21T12:00:00Z",
    )

    updated = harness.agent.pipeline.frs.get(fr.id)
    assert updated.linked_prs[0]["merged_at"] == "2026-04-21T12:00:00Z"


@pytest.mark.asyncio
async def test_sync_fr_status_on_merge_falls_back_to_none_without_merged_at(harness):
    """A legacy caller that doesn't supply merged_at (e.g. a pre-fix
    3-arg on_merged invocation path) records None rather than a
    fabricated "now" timestamp — honest-unknown beats wrong-but-present."""
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="No merged_at test", description="d",
    )

    await harness.agent._sync_fr_status_on_merge(
        "tolldog/khonliang-developer", 205, f"fix: ship it ({fr.id})",
    )

    updated = harness.agent.pipeline.frs.get(fr.id)
    assert updated.linked_prs[0]["merged_at"] is None


@pytest.mark.asyncio
async def test_sync_fr_status_on_merge_scans_body_for_linked_prs_only(harness):
    """Codex R11 on PR #93: a body-only FR reference populates the
    reverse link (informational, no side effect on the FR's own
    lifecycle) but must NOT auto-complete the FR's status — PR bodies
    routinely mention FRs they don't close (dependencies, related
    work, checklists), and status-completion has real side effects
    (unblocking dependents). Title-only stays the completion signal;
    title+body is the reverse-link signal."""
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Body scan test", description="d",
    )

    await harness.agent._sync_fr_status_on_merge(
        "tolldog/khonliang-developer", 201, "chore: bump deps",
        body=f"Closes {fr.id}",
    )

    updated = harness.agent.pipeline.frs.get(fr.id)
    assert updated.status == "open"
    assert len(updated.linked_prs) == 1


@pytest.mark.asyncio
async def test_sync_fr_status_on_merge_completes_only_title_referenced_fr(harness):
    """Codex R11 on PR #93: a PR whose title closes FR A but whose body
    merely mentions FR B (a dependency, "relates to", etc.) must
    complete A but leave B's status untouched — B still gets the
    reverse link since it's genuinely a PR that touched it."""
    fr_a = harness.agent.pipeline.frs.promote(
        target="developer", title="Title-closed FR", description="d",
    )
    fr_b = harness.agent.pipeline.frs.promote(
        target="developer", title="Body-mentioned FR", description="d",
    )

    await harness.agent._sync_fr_status_on_merge(
        "tolldog/khonliang-developer", 206, f"fix: ship it ({fr_a.id})",
        body=f"Depends on {fr_b.id}",
    )

    assert harness.agent.pipeline.frs.get(fr_a.id).status == "completed"
    updated_b = harness.agent.pipeline.frs.get(fr_b.id)
    assert updated_b.status == "open"
    assert len(updated_b.linked_prs) == 1


@pytest.mark.asyncio
async def test_sync_fr_status_on_merge_mirrors_milestone_linked_prs(harness):
    """A merged PR's linked_pr also lands on every milestone bundling
    the (terminal) FR — Milestone.linked_prs is the union view."""
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Milestone mirror test", description="d",
    )
    ms = harness.agent.pipeline.milestones.propose_from_work_unit({
        "name": "wu", "rank": 1, "targets": ["developer"],
        "frs": [{"fr_id": fr.id, "target": "developer", "title": fr.id}],
    }, fr_store=harness.agent.pipeline.frs)

    await harness.agent._sync_fr_status_on_merge(
        "tolldog/khonliang-developer", 202, f"fix: ship it ({fr.id})",
    )

    updated_ms = harness.agent.pipeline.milestones.get(ms.id)
    assert len(updated_ms.linked_prs) == 1
    assert updated_ms.linked_prs[0]["number"] == 202


@pytest.mark.asyncio
async def test_sync_fr_status_on_merge_does_not_repopulate_historical_milestone(harness):
    """Codex R4 on PR #93: FR.linked_milestones is intentionally
    historical (an FR removed from a bundle keeps the pointer for
    audit). A PR merging for that FR afterward must NOT re-add the PR
    to a milestone that no longer actually bundles it — the mirror
    must recompute from the milestone's CURRENT fr_ids, not just
    iterate the FR's historical linked_milestones list.
    """
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Historical milestone test", description="d",
    )
    ms = harness.agent.pipeline.milestones.propose_from_work_unit({
        "name": "wu", "rank": 1, "targets": ["developer"],
        "frs": [{"fr_id": fr.id, "target": "developer", "title": fr.id}],
    }, fr_store=harness.agent.pipeline.frs)
    await harness.call("update_milestone_frs", {
        "milestone_id": ms.id, "remove_fr_ids": fr.id,
    })
    # fr.linked_milestones still names ms (historical, by design).
    assert harness.agent.pipeline.frs.get(fr.id).linked_milestones == [ms.id]

    await harness.agent._sync_fr_status_on_merge(
        "tolldog/khonliang-developer", 210, f"fix: ship it ({fr.id})",
    )

    assert harness.agent.pipeline.milestones.get(ms.id).linked_prs == []


@pytest.mark.asyncio
async def test_sync_fr_status_on_merge_links_pr_to_terminal_fr_after_redirect(harness):
    """Acceptance test (fr_developer_cfe3001c): a PR body naming a
    since-merged-away FR id records the reverse link on the terminal
    FR (with redirected_from set), not on the merged-away source —
    while status-completion keeps its existing follow_redirect=False
    policy (unaffected, separate invariant).
    """
    source = harness.agent.pipeline.frs.promote(
        target="developer", title="Redirect source", description="d",
    )
    other = harness.agent.pipeline.frs.promote(
        target="developer", title="Redirect other", description="d",
    )
    terminal = harness.agent.pipeline.frs.merge(
        source_ids=[source.id, other.id], title="Consolidated", description="d",
    )

    await harness.agent._sync_fr_status_on_merge(
        "tolldog/khonliang-developer", 203, "chore: bump deps",
        body=f"Closes {source.id}",
    )

    terminal_after = harness.agent.pipeline.frs.get(terminal.id)
    assert len(terminal_after.linked_prs) == 1
    assert terminal_after.linked_prs[0]["number"] == 203
    assert terminal_after.linked_prs[0]["redirected_from"] == source.id

    source_after = harness.agent.pipeline.frs.get(source.id, follow_redirect=False)
    assert source_after.linked_prs == []


# -- milestone <-> FR mirror wiring at the bus-handler layer -------------
# (Codex review on PR #93: the fr_store hook existed on the store methods
# but the actual agent call sites never passed it through, so real MCP
# traffic never populated linked_milestones at all.)


@pytest.mark.asyncio
async def test_propose_milestone_from_work_unit_handler_mirrors_linked_milestones(harness):
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Handler mirror test", description="d",
    )
    work_unit = json.dumps({
        "name": "wu", "targets": ["developer"],
        "frs": [{"fr_id": fr.id, "description": "x", "priority": "high"}],
    })

    result = await harness.call("propose_milestone_from_work_unit", {"work_unit": work_unit})

    updated_fr = harness.agent.pipeline.frs.get(fr.id)
    assert updated_fr.linked_milestones == [result["milestone"]["id"]]


@pytest.mark.asyncio
async def test_update_milestone_frs_handler_mirrors_linked_milestones(harness):
    fr_a = harness.agent.pipeline.frs.promote(
        target="developer", title="Update handler mirror A", description="d",
    )
    fr_b = harness.agent.pipeline.frs.promote(
        target="developer", title="Update handler mirror B", description="d",
    )
    work_unit = json.dumps({
        "name": "wu", "targets": ["developer"],
        "frs": [{"fr_id": fr_a.id, "description": "x", "priority": "high"}],
    })
    proposed = await harness.call("propose_milestone_from_work_unit", {"work_unit": work_unit})
    ms_id = proposed["milestone"]["id"]

    await harness.call("update_milestone_frs", {
        "milestone_id": ms_id, "add_fr_ids": fr_b.id,
    })

    assert harness.agent.pipeline.frs.get(fr_b.id).linked_milestones == [ms_id]


@pytest.mark.asyncio
async def test_milestone_linked_prs_backfilled_from_pre_existing_fr_linked_pr(harness):
    """A PR already linked to an FR before it's bundled into a milestone
    must show up in the milestone's linked_prs immediately, not only
    after some later, unrelated PR merges (Codex review on PR #93)."""
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Backfill test", description="d",
    )
    harness.agent.pipeline.frs.add_linked_pr(fr.id, {
        "repo": "tolldog/khonliang-developer", "number": 55,
        "state": "merged", "merged_at": 1.0,
    })
    work_unit = json.dumps({
        "name": "wu", "targets": ["developer"],
        "frs": [{"fr_id": fr.id, "description": "x", "priority": "high"}],
    })

    result = await harness.call("propose_milestone_from_work_unit", {"work_unit": work_unit})

    ms = harness.agent.pipeline.milestones.get(result["milestone"]["id"])
    assert ms.linked_prs == [{
        "repo": "tolldog/khonliang-developer", "number": 55,
        "state": "merged", "merged_at": 1.0,
    }]


# -- audit_link_integrity / repair_link_integrity (fr_developer_cfe3001c) --


@pytest.mark.asyncio
async def test_audit_link_integrity_flags_missing_reverse_link(harness):
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Audit gap test", description="d",
    )
    # Bundle without fr_store — no mirror happens, simulating pre-existing drift.
    ms = harness.agent.pipeline.milestones.propose_from_work_unit({
        "name": "wu", "rank": 1, "targets": ["developer"],
        "frs": [{"fr_id": fr.id, "target": "developer", "title": fr.id}],
    })

    result = await harness.call("audit_link_integrity", {"project": "khonliang"})

    mismatch_types = {m["type"] for m in result["mismatches"]}
    assert "milestone_fr_missing_reverse_link" in mismatch_types
    hit = next(
        m for m in result["mismatches"]
        if m["type"] == "milestone_fr_missing_reverse_link"
    )
    assert hit["milestone_id"] == ms.id
    assert hit["fr_id"] == fr.id


@pytest.mark.asyncio
async def test_merge_carries_forward_reverse_links_to_terminal_fr(harness):
    """merge() itself now carries a source's reverse links forward onto
    the new terminal FR and clears them off the source (fr_developer_
    cfe3001c Codex R2 on PR #93) — a merge no longer produces drift by
    itself; only a population path that writes AFTER the merge (or
    legacy data predating this fix) should ever trip the audit's
    reverse_link_on_merged_fr check.
    """
    source = harness.agent.pipeline.frs.promote(
        target="developer", title="Carry-forward source", description="d",
    )
    other = harness.agent.pipeline.frs.promote(
        target="developer", title="Carry-forward other", description="d",
    )
    harness.agent.pipeline.frs.add_linked_pr(
        source.id, {"repo": "r", "number": 9, "state": "open", "merged_at": None},
    )

    merged = harness.agent.pipeline.frs.merge(
        source_ids=[source.id, other.id], title="Carry-forward target", description="d",
    )

    assert merged.linked_prs == [
        {"repo": "r", "number": 9, "state": "open", "merged_at": None},
    ]
    source_after = harness.agent.pipeline.frs.get(source.id, follow_redirect=False)
    assert source_after.linked_prs == []

    result = await harness.call("audit_link_integrity", {"project": "khonliang"})
    drift = [m for m in result["mismatches"] if m["type"] == "reverse_link_on_merged_fr"]
    assert not any(m["fr_id"] == source.id for m in drift)


@pytest.mark.asyncio
async def test_merge_prefers_most_complete_duplicate_pr_entry(harness):
    """Codex R8 on PR #93: when two sources being merged both carry an
    entry for the SAME {repo, number} (one stale/incomplete, one
    merged-state and complete), the terminal FR must end up with the
    more complete copy — not just whichever source happened to be
    listed first."""
    stale_source = harness.agent.pipeline.frs.promote(
        target="developer", title="Dup PR stale source", description="d",
    )
    complete_source = harness.agent.pipeline.frs.promote(
        target="developer", title="Dup PR complete source", description="d",
    )
    harness.agent.pipeline.frs.add_linked_pr(
        stale_source.id, {"repo": "r", "number": 1, "state": "open", "merged_at": None},
    )
    harness.agent.pipeline.frs.add_linked_pr(
        complete_source.id,
        {"repo": "r", "number": 1, "state": "merged", "merged_at": "2026-05-01T00:00:00Z"},
    )

    merged = harness.agent.pipeline.frs.merge(
        source_ids=[stale_source.id, complete_source.id],
        title="Dup PR merge target", description="d",
    )

    assert merged.linked_prs == [
        {"repo": "r", "number": 1, "state": "merged", "merged_at": "2026-05-01T00:00:00Z"},
    ]


@pytest.mark.asyncio
async def test_audit_link_integrity_flags_reverse_link_on_merged_fr(harness):
    """Legacy-drift scenario: an FR record written DIRECTLY to the
    knowledge store (bypassing merge()'s reverse-link carry-forward,
    e.g. data predating this fix, or a hypothetical population path
    that writes after the merge already happened) is 'merged' but still
    carries a reverse link. Audit must still catch this even though
    merge() itself no longer produces it (see the carry-forward test
    above).
    """
    import time

    from khonliang.knowledge.store import EntryStatus, KnowledgeEntry, Tier

    target_fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Legacy drift target", description="d",
    )
    now = time.time()
    entry = KnowledgeEntry(
        id="fr_developer_legacydrift",
        tier=Tier.DERIVED,
        title="legacy source",
        content="d",
        source="test",
        scope="development",
        tags=["fr", "target:developer", "app"],
        status=EntryStatus.DISTILLED,
        metadata={
            "fr_status": "merged",
            "priority": "medium",
            "target": "developer",
            "classification": "app",
            "merged_into": target_fr.id,
            "linked_prs": [{"repo": "r", "number": 1}],
        },
        created_at=now,
        updated_at=now,
    )
    harness.agent.pipeline.frs.knowledge.add(entry)

    result = await harness.call("audit_link_integrity", {"project": "khonliang"})

    drift = [m for m in result["mismatches"] if m["type"] == "reverse_link_on_merged_fr"]
    assert any(m["fr_id"] == "fr_developer_legacydrift" for m in drift)


@pytest.mark.asyncio
async def test_audit_link_integrity_flags_merged_fr_without_merged_into(harness):
    """Codex R8 on PR #93: FRStore.update_status(fr_id, "merged") can
    set status='merged' directly, without ever going through merge()
    — producing a 'merged but no merged_into pointer' shape. Audit
    must flag this on status alone, not require merged_into to be set,
    or such FRs' reverse links stay permanently invisible to the
    integrity tooling."""
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Merged without pointer test", description="d",
    )
    harness.agent.pipeline.frs.add_linked_pr(fr.id, {"repo": "r", "number": 1})
    harness.agent.pipeline.frs.update_status(fr.id, "merged")
    assert harness.agent.pipeline.frs.get(fr.id, follow_redirect=False).merged_into is None

    result = await harness.call("audit_link_integrity", {"project": "khonliang"})

    drift = [m for m in result["mismatches"] if m["type"] == "reverse_link_on_merged_fr"]
    assert any(m["fr_id"] == fr.id for m in drift)


@pytest.mark.asyncio
async def test_repair_link_integrity_dry_run_does_not_mutate(harness):
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Repair dry run test", description="d",
    )
    harness.agent.pipeline.milestones.propose_from_work_unit({
        "name": "wu", "rank": 1, "targets": ["developer"],
        "frs": [{"fr_id": fr.id, "target": "developer", "title": fr.id}],
    })

    result = await harness.call("repair_link_integrity", {"project": "khonliang"})

    assert result["dry_run"] is True
    assert result["repaired"] == []
    assert len(result["skipped"]) == result["total_mismatches"] > 0
    assert harness.agent.pipeline.frs.get(fr.id).linked_milestones == []


@pytest.mark.asyncio
async def test_repair_link_integrity_applies_fix_when_dry_run_false(harness):
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Repair apply test", description="d",
    )
    ms = harness.agent.pipeline.milestones.propose_from_work_unit({
        "name": "wu", "rank": 1, "targets": ["developer"],
        "frs": [{"fr_id": fr.id, "target": "developer", "title": fr.id}],
    })

    result = await harness.call(
        "repair_link_integrity", {"project": "khonliang", "dry_run": False},
    )

    assert result["dry_run"] is False
    assert len(result["repaired"]) == 1
    assert harness.agent.pipeline.frs.get(fr.id).linked_milestones == [ms.id]

    # Re-auditing now finds nothing left to repair.
    rechecked = await harness.call("repair_link_integrity", {"project": "khonliang"})
    assert rechecked["total_mismatches"] == 0


@pytest.mark.asyncio
async def test_repair_link_integrity_backfills_milestone_linked_prs(harness):
    """Codex R2 on PR #93: repairing a missing FR<->milestone reverse
    link must also backfill any PR already linked to that FR onto the
    milestone's linked_prs — not just the reverse-link pointer."""
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Repair backfill test", description="d",
    )
    harness.agent.pipeline.frs.add_linked_pr(fr.id, {
        "repo": "tolldog/khonliang-developer", "number": 77,
        "state": "merged", "merged_at": 1.0,
    })
    ms = harness.agent.pipeline.milestones.propose_from_work_unit({
        "name": "wu", "rank": 1, "targets": ["developer"],
        "frs": [{"fr_id": fr.id, "target": "developer", "title": fr.id}],
    })

    await harness.call("repair_link_integrity", {"project": "khonliang", "dry_run": False})

    updated_ms = harness.agent.pipeline.milestones.get(ms.id)
    assert updated_ms.linked_prs == [{
        "repo": "tolldog/khonliang-developer", "number": 77,
        "state": "merged", "merged_at": 1.0,
    }]


@pytest.mark.asyncio
async def test_repair_link_integrity_refuses_to_destroy_data_on_dangling_redirect(harness):
    """Codex R3 on PR #93: if merged_into points at a missing FR
    (broken/dangling redirect on legacy or corrupted data), resolve_id
    falls back to the stale id itself. Moving links to "the terminal"
    in that case would re-add them to the SAME record right before
    clearing it — destroying the only copy. Repair must refuse instead
    of wiping the data."""
    import time as _time

    from khonliang.knowledge.store import EntryStatus, KnowledgeEntry, Tier

    now = _time.time()
    entry = KnowledgeEntry(
        id="fr_developer_danglingsrc",
        tier=Tier.DERIVED,
        title="dangling source",
        content="d",
        source="test",
        scope="development",
        tags=["fr", "target:developer", "app"],
        status=EntryStatus.DISTILLED,
        metadata={
            "fr_status": "merged",
            "priority": "medium",
            "target": "developer",
            "classification": "app",
            "merged_into": "fr_developer_doesnotexist",
            "linked_prs": [{"repo": "r", "number": 1}],
        },
        created_at=now,
        updated_at=now,
    )
    harness.agent.pipeline.frs.knowledge.add(entry)

    result = await harness.call(
        "repair_link_integrity", {"project": "khonliang", "dry_run": False},
    )

    assert result["repaired"] == []
    hit = next(
        m for m in result["skipped"] if m["fr_id"] == "fr_developer_danglingsrc"
    )
    assert "broken" in hit["reason"] or "dangling" in hit["reason"]
    # The critical assertion: data survives.
    survived = harness.agent.pipeline.frs.get("fr_developer_danglingsrc", follow_redirect=False)
    assert survived.linked_prs == [{"repo": "r", "number": 1}]


@pytest.mark.asyncio
async def test_repair_link_integrity_does_not_downgrade_terminal_pr_data(harness):
    """Codex R7 on PR #93: if the terminal FR already tracks a PR (from
    a later, more accurate sync) and a stale merged-away source also
    carries an entry for the SAME {repo, number}, repair must not
    replay the stale copy over the terminal's already-current data."""
    import time as _time

    from khonliang.knowledge.store import EntryStatus, KnowledgeEntry, Tier

    target_fr = harness.agent.pipeline.frs.promote(
        target="developer", title="No-downgrade target", description="d",
    )
    # Terminal already has the accurate, up-to-date entry.
    harness.agent.pipeline.frs.add_linked_pr(target_fr.id, {
        "repo": "r", "number": 1, "state": "merged", "merged_at": "2026-05-01T00:00:00Z",
    })
    now = _time.time()
    entry = KnowledgeEntry(
        id="fr_developer_downgradesrc",
        tier=Tier.DERIVED,
        title="stale source",
        content="d",
        source="test",
        scope="development",
        tags=["fr", "target:developer", "app"],
        status=EntryStatus.DISTILLED,
        metadata={
            "fr_status": "merged",
            "priority": "medium",
            "target": "developer",
            "classification": "app",
            "merged_into": target_fr.id,
            # Same {repo, number} but stale/incomplete state — must NOT
            # overwrite the terminal's accurate entry.
            "linked_prs": [{"repo": "r", "number": 1, "state": "open", "merged_at": None}],
        },
        created_at=now,
        updated_at=now,
    )
    harness.agent.pipeline.frs.knowledge.add(entry)

    await harness.call("repair_link_integrity", {"project": "khonliang", "dry_run": False})

    terminal_after = harness.agent.pipeline.frs.get(target_fr.id, follow_redirect=False)
    assert terminal_after.linked_prs == [
        {"repo": "r", "number": 1, "state": "merged", "merged_at": "2026-05-01T00:00:00Z"},
    ]


@pytest.mark.asyncio
async def test_update_frs_prunes_stale_milestone_linked_pr_on_removal(harness):
    """Codex R3 on PR #93: Milestone.linked_prs must be a wholesale
    recompute over the CURRENT bundle, not an add-only mirror — an FR
    removed from the bundle must stop contributing its PR to the
    milestone's union."""
    fr_a = harness.agent.pipeline.frs.promote(
        target="developer", title="Prune test A", description="d",
    )
    fr_b = harness.agent.pipeline.frs.promote(
        target="developer", title="Prune test B", description="d",
    )
    harness.agent.pipeline.frs.add_linked_pr(fr_a.id, {
        "repo": "r", "number": 1, "state": "merged", "merged_at": 1.0,
    })
    ms = harness.agent.pipeline.milestones.propose_from_work_unit({
        "name": "wu", "rank": 1, "targets": ["developer"],
        "frs": [
            {"fr_id": fr_a.id, "target": "developer", "title": fr_a.id},
            {"fr_id": fr_b.id, "target": "developer", "title": fr_b.id},
        ],
    }, fr_store=harness.agent.pipeline.frs)
    assert harness.agent.pipeline.milestones.get(ms.id).linked_prs == [
        {"repo": "r", "number": 1, "state": "merged", "merged_at": 1.0},
    ]

    await harness.call("update_milestone_frs", {
        "milestone_id": ms.id, "remove_fr_ids": fr_a.id,
    })

    assert harness.agent.pipeline.milestones.get(ms.id).linked_prs == []


@pytest.mark.asyncio
async def test_repair_link_integrity_does_not_repopulate_historical_milestone(harness):
    """Codex R4 on PR #93: repairing a stale merged-fr's reverse links
    must not re-add PRs to a milestone the fr was later removed from —
    linked_milestones is historical, not current bundle membership."""
    source = harness.agent.pipeline.frs.promote(
        target="developer", title="Repair historical source", description="d",
    )
    other = harness.agent.pipeline.frs.promote(
        target="developer", title="Repair historical other", description="d",
    )
    ms = harness.agent.pipeline.milestones.propose_from_work_unit({
        "name": "wu", "rank": 1, "targets": ["developer"],
        "frs": [{"fr_id": source.id, "target": "developer", "title": source.id}],
    }, fr_store=harness.agent.pipeline.frs)
    await harness.call("update_milestone_frs", {
        "milestone_id": ms.id, "remove_fr_ids": source.id,
    })
    assert harness.agent.pipeline.frs.get(source.id).linked_milestones == [ms.id]

    harness.agent.pipeline.frs.merge(
        source_ids=[source.id, other.id], title="Repair historical target", description="d",
    )
    # merge() clears the source's own reverse links onto the new terminal
    # (fr_developer_cfe3001c) — re-seed directly on the now-merged source
    # to simulate genuine drift: a population path that wrote to `source`
    # AFTER the merge already happened, which is exactly the scenario
    # repair_link_integrity's reverse_link_on_merged_fr branch exists for.
    stale = harness.agent.pipeline.frs.get(source.id, follow_redirect=False)
    stale.linked_prs = [{"repo": "r", "number": 5}]
    harness.agent.pipeline.frs._store(stale)

    await harness.call("repair_link_integrity", {"project": "khonliang", "dry_run": False})

    assert harness.agent.pipeline.milestones.get(ms.id).linked_prs == []


@pytest.mark.asyncio
async def test_repair_link_integrity_upgrades_terminal_with_more_complete_stale_data(harness):
    """Codex R10 on PR #93: supersedes the R7 fix, which pre-filtered
    out any stale PR whose {repo, number} already existed on the
    terminal — that was itself a downgrade bug, since a stale record
    can be MORE complete than the terminal's (e.g. terminal still has
    a pre-merge open/None entry, the merged-away source has the
    accurate merged/merged_at one). Repair must let add_linked_pr's
    own completeness comparison decide, not skip the replay outright.
    """
    import time as _time

    from khonliang.knowledge.store import EntryStatus, KnowledgeEntry, Tier

    target_fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Upgrade target", description="d",
    )
    # Terminal has an incomplete entry (recorded before the real merge synced).
    harness.agent.pipeline.frs.add_linked_pr(target_fr.id, {
        "repo": "r", "number": 1, "state": "open", "merged_at": None,
    })
    now = _time.time()
    entry = KnowledgeEntry(
        id="fr_developer_upgradesrc",
        tier=Tier.DERIVED,
        title="upgrade source",
        content="d",
        source="test",
        scope="development",
        tags=["fr", "target:developer", "app"],
        status=EntryStatus.DISTILLED,
        metadata={
            "fr_status": "merged",
            "priority": "medium",
            "target": "developer",
            "classification": "app",
            "merged_into": target_fr.id,
            # More complete than the terminal's current entry.
            "linked_prs": [
                {"repo": "r", "number": 1, "state": "merged", "merged_at": "2026-05-01T00:00:00Z"},
            ],
        },
        created_at=now,
        updated_at=now,
    )
    harness.agent.pipeline.frs.knowledge.add(entry)

    await harness.call("repair_link_integrity", {"project": "khonliang", "dry_run": False})

    terminal_after = harness.agent.pipeline.frs.get(target_fr.id, follow_redirect=False)
    assert terminal_after.linked_prs == [
        {
            "repo": "r", "number": 1, "state": "merged", "merged_at": "2026-05-01T00:00:00Z",
            "redirected_from": "fr_developer_upgradesrc",
        },
    ]


# -- dev-repo registry (fr_developer_5f3dc62e) --------------------------


def test_dev_repos_skills_registered(harness):
    harness.assert_skill_exists("dev_repos_register", description="Idempotent upsert")
    harness.assert_skill_exists("dev_repos_list", description="List registered")
    harness.assert_skill_exists("dev_repos_get", description="Fetch a single")
    harness.assert_skill_exists("dev_repos_resolve_target", description="Resolve")
    harness.assert_skill_exists("git_status_all", description="Aggregate")
    harness.assert_skill_exists("audit_repo_hygiene_all", description="Run audit_repo_hygiene")


@pytest.mark.asyncio
async def test_dev_repos_register_and_get(harness, unregistered_git_repo):
    git_repo = unregistered_git_repo
    registered = await harness.call("dev_repos_register", {
        "project": "developer",
        "repo_path": str(git_repo),
        "test_command": "pytest -q",
        "owning_agents": "developer-primary,claude",
    })
    assert registered["repo"]["project"] == "developer"
    assert registered["repo"]["repo_path"] == str(git_repo)
    assert registered["repo"]["test_command"] == "pytest -q"
    assert registered["repo"]["owning_agents"] == ["developer-primary", "claude"]

    fetched = await harness.call("dev_repos_get", {"project": "developer"})
    assert fetched["repo"]["repo_path"] == str(git_repo)


@pytest.mark.asyncio
async def test_dev_repos_register_requires_project_and_repo_path(harness):
    missing_project = await harness.call("dev_repos_register", {"repo_path": "/x"})
    assert "error" in missing_project

    missing_path = await harness.call("dev_repos_register", {"project": "developer"})
    assert "error" in missing_path


@pytest.mark.asyncio
async def test_dev_repos_register_is_idempotent_upsert(harness, unregistered_git_repo):
    git_repo = unregistered_git_repo
    first = await harness.call("dev_repos_register", {
        "project": "developer", "repo_path": str(git_repo),
    })
    second = await harness.call("dev_repos_register", {
        "project": "developer", "repo_path": str(git_repo), "default_branch": "trunk",
    })
    assert first["repo"]["repo_path"] == second["repo"]["repo_path"]
    assert second["repo"]["default_branch"] == "trunk"

    listing = await harness.call("dev_repos_list", {})
    assert listing["count"] == 1


@pytest.mark.asyncio
async def test_dev_repos_get_unknown_returns_none(harness):
    result = await harness.call("dev_repos_get", {"project": "nope"})
    assert result["repo"] is None


@pytest.mark.asyncio
async def test_dev_repos_list_scope_filters(harness, unregistered_git_repo):
    git_repo = unregistered_git_repo
    await harness.call("dev_repos_register", {"project": "alpha", "repo_path": str(git_repo)})
    await harness.call("dev_repos_register", {"project": "beta", "repo_path": str(git_repo)})

    scoped = await harness.call("dev_repos_list", {"scope": "alpha"})
    assert scoped["count"] == 1
    assert scoped["repos"][0]["project"] == "alpha"

    unscoped = await harness.call("dev_repos_list", {})
    assert unscoped["count"] == 2


@pytest.mark.asyncio
async def test_dev_repos_resolve_target_unregistered(harness):
    fr = harness.agent.pipeline.frs.promote(
        target="some-other-app", title="Unrelated", description="d",
    )
    result = await harness.call("dev_repos_resolve_target", {"fr_id": fr.id})
    assert result["resolved"] is False
    assert result["reason"] == "target not registered in dev_repos"


@pytest.mark.asyncio
async def test_dev_repos_resolve_target_resolves(harness, unregistered_git_repo):
    git_repo = unregistered_git_repo
    await harness.call("dev_repos_register", {"project": "developer", "repo_path": str(git_repo)})
    fr = harness.agent.pipeline.frs.promote(
        target="developer", title="Registered target", description="d",
    )
    result = await harness.call("dev_repos_resolve_target", {"fr_id": fr.id})
    assert result["resolved"] is True
    assert result["repo"]["repo_path"] == str(git_repo)


@pytest.mark.asyncio
async def test_dev_repos_resolve_target_unknown_fr(harness):
    result = await harness.call("dev_repos_resolve_target", {"fr_id": "fr_developer_deadbeef"})
    assert result["resolved"] is False
    assert result["reason"] == "unknown fr id"


@pytest.mark.asyncio
async def test_git_status_all_aggregates_registered_repos(harness, unregistered_git_repo):
    git_repo = unregistered_git_repo
    await harness.call("dev_repos_register", {"project": "developer", "repo_path": str(git_repo)})

    result = await harness.call("git_status_all", {})
    assert result["count"] == 1
    row = result["repos"][0]
    assert row["project"] == "developer"
    assert row["branch"] == "main"
    assert row["is_dirty"] is False


@pytest.mark.asyncio
async def test_git_status_all_reports_error_for_broken_repo(harness, unregistered_git_repo):
    git_repo = unregistered_git_repo
    registered = await harness.call("dev_repos_register", {"project": "broken", "repo_path": str(git_repo)})
    assert "error" not in registered
    git_repo.rename(git_repo.with_name("moved_repo"))

    result = await harness.call("git_status_all", {})
    assert result["count"] == 1
    assert "error" in result["repos"][0]


@pytest.mark.asyncio
async def test_audit_repo_hygiene_all_caches_disposition(harness, unregistered_git_repo):
    git_repo = unregistered_git_repo
    await harness.call("dev_repos_register", {"project": "developer", "repo_path": str(git_repo)})

    result = await harness.call("audit_repo_hygiene_all", {})
    assert result["count"] == 1
    row = result["audits"][0]
    assert row["project"] == "developer"
    assert row["audit"]["schema"] == "repo-hygiene/v1"

    fetched = await harness.call("dev_repos_get", {"project": "developer"})
    assert fetched["repo"]["last_hygiene_audit_at"] > 0
    assert fetched["repo"]["last_hygiene_disposition"]

# -- compose_extension_briefing (fr_developer_41d50a99) --

def test_compose_extension_briefing_skill_registered(harness):
    harness.assert_skill_exists("compose_extension_briefing", description="briefing")


@pytest.mark.asyncio
async def test_compose_extension_briefing_requires_request(harness):
    result = await harness.call("compose_extension_briefing", {})
    assert "error" in result


@pytest.mark.asyncio
async def test_compose_extension_briefing_finds_related_fr(harness):
    harness.agent.pipeline.frs.promote(
        target="developer",
        title="Add rate limiting to pr_watcher",
        description="Throttle GitHub polling to avoid hitting API limits",
        priority="high",
        concept="pr_watcher",
        project="developer",
    )
    # A distractor FR that shares no keywords with the request.
    harness.agent.pipeline.frs.promote(
        target="developer",
        title="Refactor spec reader glob logic",
        description="Cleanup path handling in the doc walker",
        priority="low",
        concept="specs",
        project="developer",
    )

    result = await harness.call("compose_extension_briefing", {
        "request": "add rate limiting to the pr_watcher",
        "project": "developer",
    })

    assert result["request"] == "add rate limiting to the pr_watcher"
    assert result["project"] == "developer"
    ids = [f["id"] for f in result["related_frs"]]
    assert any("rate" in f["title"].lower() for f in result["related_frs"])
    assert len(ids) == 1  # the distractor scores 0 and is excluded
    assert "repo_context" in result
    assert result["research_corpus_context"]["available"] is False
    assert result["gaps"]  # documents the researcher/librarian gap
    assert result["detail"] == "brief"


@pytest.mark.asyncio
async def test_compose_extension_briefing_compact_detail(harness):
    harness.agent.pipeline.frs.promote(
        target="developer",
        title="Add rate limiting to webhook installer",
        description="Throttle webhook installs",
        priority="medium",
        concept="webhook",
        project="developer",
    )

    result = await harness.call("compose_extension_briefing", {
        "request": "add rate limiting to webhook installer",
        "project": "developer",
        "detail": "compact",
    })

    assert set(result.keys()) == {
        "request", "project", "related_fr_ids", "related_spec_paths",
        "related_milestone_ids", "gap_count", "detail",
    }
    assert len(result["related_fr_ids"]) == 1


@pytest.mark.asyncio
async def test_compose_extension_briefing_no_matches_returns_empty_lists(harness):
    harness.agent.pipeline.frs.promote(
        target="developer",
        title="Completely unrelated topic",
        description="Nothing to do with the ask",
        priority="low",
        concept="unrelated",
        project="developer",
    )

    result = await harness.call("compose_extension_briefing", {
        "request": "zzz qqq nonexistent keyword combination",
        "project": "developer",
    })

    assert result["related_frs"] == []
    assert result["related_specs"] == []
    assert result["related_milestones"] == []


@pytest.mark.asyncio
async def test_compose_extension_briefing_surfaces_completed_fr(harness):
    """A shipped feature's completed FR must still surface (Codex review, PR #86).

    include_all=False would strip terminal-status FRs before keyword
    ranking, so a request extending already-shipped work would report
    "nothing found" and lose the prior implementation context this skill
    exists to preserve.
    """
    fr = harness.agent.pipeline.frs.promote(
        target="developer",
        title="Add rate limiting to webhook installer",
        description="Throttle webhook installs to avoid API limits",
        priority="high",
        concept="webhook",
        project="developer",
    )
    harness.agent.pipeline.frs.update_status(fr.id, "planned")
    harness.agent.pipeline.frs.update_status(fr.id, "in_progress")
    harness.agent.pipeline.frs.update_status(fr.id, "completed")

    result = await harness.call("compose_extension_briefing", {
        "request": "extend the rate limiting on webhook installer",
        "project": "developer",
    })

    ids = [f["id"] for f in result["related_frs"]]
    assert fr.id in ids
    completed = next(f for f in result["related_frs"] if f["id"] == fr.id)
    assert completed["status"] == "completed"


@pytest.mark.asyncio
async def test_compose_extension_briefing_cross_project_finds_specs_in_all_projects(
    temp_config_file, tmp_path,
):
    """A cross-project briefing (project="") must search every configured project's specs_dir.

    Restricting to only the first configured project (Codex review, PR
    #86) silently drops specs that live under any other project.
    """
    second_repo = tmp_path / "second_repo"
    (second_repo / "specs" / "widget").mkdir(parents=True)
    (second_repo / "specs" / "widget" / "spec.md").write_text(
        "# Widget rate limiting\n\n**FR:** `fr_second_00000000`\n"
    )

    config_path = temp_config_file({
        "projects": {
            "second": {"repo": str(second_repo), "specs_dir": "specs"},
        },
    })
    harness2 = AgentTestHarness(DeveloperAgent, config_path=str(config_path))

    result = await harness2.call("compose_extension_briefing", {
        "request": "widget rate limiting",
        # project omitted -> cross-project briefing
    })

    paths = [s["path"] for s in result["related_specs"]]
    assert any("second_repo" in p for p in paths)


@pytest.mark.asyncio
async def test_compose_extension_briefing_unknown_project_does_not_substitute_specs(harness):
    """An unconfigured project slug must not silently pull another project's specs.

    Codex review round 2 on PR #86: falling back to
    ``list(configured_projects)[:1]`` mixed an unrelated repo's specs
    into a response that still echoed the caller's (wrong) requested
    project. Must return no specs and note the gap instead.
    """
    result = await harness.call("compose_extension_briefing", {
        "request": "add rate limiting somewhere",
        "project": "totally-unknown-project-slug",
    })

    assert result["related_specs"] == []
    assert any("totally-unknown-project-slug" in g for g in result["gaps"])
    # repo_context must not silently describe an unrelated (e.g. cwd)
    # repo while echoing the caller's unconfigured project (Codex
    # review round 3 on PR #86).
    assert result["repo_context"]["available"] is False


@pytest.mark.asyncio
async def test_compose_extension_briefing_cross_project_repo_context_not_arbitrary(
    temp_config_file, tmp_path,
):
    """Cross-project repo_context must describe every configured project, not just the first.

    Codex review round 3 on PR #86: anchoring repo_context on
    ``spec_projects[0]`` makes the briefing internally inconsistent
    when matched FRs/specs come from a different configured project.
    """
    second_repo = tmp_path / "second_repo"
    (second_repo / "specs").mkdir(parents=True)
    config_path = temp_config_file({
        "projects": {
            "second": {"repo": str(second_repo), "specs_dir": "specs"},
        },
    })
    harness2 = AgentTestHarness(DeveloperAgent, config_path=str(config_path))

    result = await harness2.call("compose_extension_briefing", {
        "request": "anything",
        # project omitted -> cross-project briefing across "developer" + "second"
    })

    assert result["repo_context"]["cross_project"] is True
    assert set(result["repo_context"]["projects"].keys()) == {"developer", "second"}


@pytest.mark.asyncio
async def test_compose_extension_briefing_matches_short_acronym_keywords(harness):
    """Two-letter engineering acronyms must not be filtered out of keywords.

    Codex review round 4 on PR #86: the old length>=3 cutoff dropped
    'ci'/'pr'/'ui'/'db' entirely, so a request like "update PR UI"
    matched nothing even when an FR title used the same acronym.
    """
    harness.agent.pipeline.frs.promote(
        target="developer",
        title="Fix PR UI rendering glitch",
        description="Cosmetic fix in the review UI",
        priority="low",
        concept="ui",
        project="developer",
    )

    result = await harness.call("compose_extension_briefing", {
        "request": "update PR UI",
        "project": "developer",
    })

    assert len(result["related_frs"]) == 1


@pytest.mark.asyncio
async def test_compose_extension_briefing_surfaces_unconfigured_fr_project_gap(harness):
    """Cross-project briefings must flag FR-only projects with no configured specs_dir.

    Codex review round 4 on PR #86: FRs for a project outside
    config.projects still show up in related_frs (cross-project FR
    lookup has no config dependency), but spec/repo_context silently
    skip that project — the gap must say so instead of looking complete.
    """
    harness.agent.pipeline.frs.promote(
        target="ghost",
        title="Ghost project rate limiting",
        description="An FR for a project with no config.projects entry",
        priority="medium",
        concept="ghost",
        project="ghost-project",
    )

    result = await harness.call("compose_extension_briefing", {
        "request": "ghost project rate limiting",
        # project omitted -> cross-project briefing
    })

    assert any("ghost-project" in g for g in result["gaps"])


@pytest.mark.asyncio
async def test_compose_extension_briefing_keyword_match_is_whole_token_not_substring(harness):
    """Short keywords must not match as substrings inside unrelated words.

    Codex review round 5 on PR #86: after lowering the keyword min
    length to 2 for acronym support, a naive ``kw in text`` substring
    check let "pr" match inside "improve" / "ui" match inside
    "guideline" — polluting related_frs with unrelated results.
    """
    harness.agent.pipeline.frs.promote(
        target="developer",
        title="Improve build guideline documentation",
        description="Cleanup unrelated formatting fixes",
        priority="low",
        concept="docs",
        project="developer",
    )

    result = await harness.call("compose_extension_briefing", {
        "request": "update PR UI",
        "project": "developer",
    })

    assert result["related_frs"] == []


@pytest.mark.asyncio
async def test_compose_extension_briefing_repo_context_honors_requested_detail(harness):
    """repo_context must reflect the caller's requested detail, not a hardcoded compact.

    Codex review round 6 on PR #86: repo_context always called
    view.to_dict(detail="compact") regardless of the skill's own
    `detail` arg, so a brief/full request silently got compact
    ecosystem data (missing domain/agents/health_summary).
    """
    result = await harness.call("compose_extension_briefing", {
        "request": "anything",
        "project": "developer",
        "detail": "full",
    })

    # "domain" only appears in brief/full EcosystemView.to_dict output,
    # not compact — its presence proves detail was threaded through.
    assert "domain" in result["repo_context"]


# -- run_tests → store artifact routing (fr_developer_a6627bb4) --------


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [
    ["-p", "some_plugin"], ["--rootdir", "."], ["-c", "some.ini"],
    ["--confcutdir", "."], ["@args.txt"], ["-o", "addopts=-s"],
    ["--unknown"], ["-k", "@args.txt"], ["-k", "-x"], "-x",
])
async def test_run_tests_rejects_unapproved_extra_args(harness, monkeypatch, args):
    async def no_local_process(*args, **kwargs):
        pytest.fail("unsafe pytest arguments must be rejected before execution")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_local_process)
    result = await harness.call("run_tests", {"project": "developer", "extra_args": args})
    assert "error" in result and ("extra_args" in result["error"] or "-k" in result["error"])


@pytest.mark.asyncio
async def test_run_tests_uses_minimal_environment(harness, monkeypatch):
    class PytestProcess:
        returncode = 0

        async def communicate(self):
            return b"1 passed in 0.01s\n", None

    captured = {}

    async def run(*argv, **kwargs):
        captured.update(kwargs["env"])
        return PytestProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", run)
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    monkeypatch.setenv("PYTHONPATH", "/untrusted")
    result = await harness.call("run_tests", {"project": "developer", "extra_args": ["-x"]})
    assert result["passed"] == 1
    assert captured == {
        **{key: os.environ[key] for key in ("PATH", "HOME", "LANG") if key in os.environ},
        "PYTHONUNBUFFERED": "1",
    }


def _fake_run_result(*, raw_output="collected 1 item\n1 passed in 0.01s\n",
                      passed=1, failed=0, errors=0, timed_out=False):
    from developer.tests_runner import RunResult
    return RunResult(
        command=["pytest"],
        cwd=".",
        returncode=0,
        elapsed_s=0.01,
        passed=passed,
        failed=failed,
        errors=errors,
        parsed=True,
        raw_output=raw_output,
        timed_out=timed_out,
    )


@pytest.mark.asyncio
async def test_run_tests_persists_pytest_output_as_store_artifact(harness, monkeypatch, tmp_path):
    import json

    import httpx

    from developer import tests_runner

    credential = tmp_path / "origin"
    credential.write_text("test-origin-credential\n")
    monkeypatch.setenv("KHONLIANG_BUS_ORIGIN_TOKEN_FILE", str(credential))

    fake_result = _fake_run_result()

    async def fake_run_pytest(**kwargs):
        return fake_result

    monkeypatch.setattr(tests_runner, "run_pytest", fake_run_pytest)

    captured = {}

    async def handle_request(_transport, request):
        assert request.headers["Authorization"] == "Bearer test-origin-credential"
        assert request.url.path == "/v1/request"
        captured.update(json.loads(request.content))
        assert captured["agent_id"] == "store-primary"
        assert captured["operation"] == "artifact_create"
        return httpx.Response(200, json={"result": {
            "id": "art_abc123", "sha256": "test-digest", "size_bytes": len(fake_result.raw_output),
        }})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_request)
    result = await harness.call("run_tests", {"project": "developer"})

    assert result["artifact_id"] == "art_abc123"
    store_args = captured["args"]
    assert store_args["kind"] == "pytest_output"
    assert store_args["content"] == fake_result.raw_output
    assert store_args["content_type"] == "text/plain"
    assert store_args["metadata"]["project"] == "developer"
    assert store_args["metadata"]["passed"] == 1
    assert store_args["metadata"]["failed"] == 0
    assert store_args["metadata"]["raw_chars"] == len(fake_result.raw_output)
    assert store_args["metadata"]["exceeds_read_cap"] is False
    # digest is still returned in the same shape as before.
    assert "digest" in result
    # Codex review on PR #92: bound with a short explicit timeout, not
    # the bus client's 30s default, so a down/slow store can't stall
    # run_tests's return. 2.0 (not 5.0) because BaseAgent.request adds
    # a fixed 5s read slack on top — round 2 finding: 5.0 here would
    # actually allow ~10s, not the intended ~5s worst case.
    assert captured["timeout"] == 2.0


@pytest.mark.asyncio
async def test_store_persistence_refuses_to_dial_without_credential(monkeypatch):
    import httpx

    from developer.agent import DeveloperAgent

    monkeypatch.setenv("KHONLIANG_EDGE_MODE", "enforce")
    monkeypatch.delenv("KHONLIANG_BUS_ORIGIN_TOKEN_FILE", raising=False)
    agent = DeveloperAgent(agent_id="developer-test", bus_url="http://localhost:8788")

    async def unexpected_request(_transport, _request):
        pytest.fail("Store request reached the transport without a credential")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", unexpected_request)
    try:
        assert await agent._persist_run_tests_artifact(
            project="developer", cwd=".", target="", result=_fake_run_result(), sandboxed=True,
        ) is None
    finally:
        await agent._http.aclose()


@pytest.mark.asyncio
async def test_run_tests_flags_exceeds_read_cap_for_large_output(harness, monkeypatch):
    from developer import tests_runner

    big_output = "x" * 20_001
    fake_result = _fake_run_result(raw_output=big_output)

    async def fake_run_pytest(**kwargs):
        return fake_result

    monkeypatch.setattr(tests_runner, "run_pytest", fake_run_pytest)

    captured = {}

    async def mock_request(**kwargs):
        captured.update(kwargs)
        return {"result": {"id": "art_big", "sha256": "test-digest", "size_bytes": len(big_output)}}

    harness.agent.request = mock_request
    result = await harness.call("run_tests", {"project": "developer"})

    assert result["artifact_id"] == "art_big"
    assert captured["args"]["metadata"]["exceeds_read_cap"] is True


@pytest.mark.asyncio
async def test_run_tests_store_unreachable_does_not_fail_the_run(harness, monkeypatch):
    """Persistence is best-effort: a store failure must not fail run_tests
    itself, and the digest/summary fields still come back unchanged."""
    from developer import tests_runner

    fake_result = _fake_run_result(passed=0, failed=1)

    async def fake_run_pytest(**kwargs):
        return fake_result

    monkeypatch.setattr(tests_runner, "run_pytest", fake_run_pytest)

    async def failing_request(**kwargs):
        raise ConnectionError("store unreachable")

    harness.agent.request = failing_request
    result = await harness.call("run_tests", {"project": "developer"})

    assert result["artifact_id"] is None
    assert result["failed"] == 1
    assert "digest" in result


@pytest.mark.asyncio
async def test_run_tests_store_error_envelope_yields_none_artifact_id(harness, monkeypatch):
    from developer import tests_runner

    fake_result = _fake_run_result()

    async def fake_run_pytest(**kwargs):
        return fake_result

    monkeypatch.setattr(tests_runner, "run_pytest", fake_run_pytest)

    async def mock_request(**kwargs):
        return {"result": {"error": "kind is required"}}

    harness.agent.request = mock_request
    result = await harness.call("run_tests", {"project": "developer"})

    assert result["artifact_id"] is None
