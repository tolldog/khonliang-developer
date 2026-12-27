"""Exercise host workspace skills using only disposable local repositories."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from khonliang_bus.testing import AgentTestHarness

from developer.agent import DeveloperAgent


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def local_repos(tmp_path):
    remote = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(remote))
    source = tmp_path / "source"
    git(tmp_path, "clone", str(remote), str(source))
    git(source, "symbolic-ref", "HEAD", "refs/heads/main")
    git(source, "config", "user.name", "Workspace Test")
    git(source, "config", "user.email", "workspace@example.com")
    (source / "a.txt").write_text("one\ntwo\none\n")
    git(source, "add", "a.txt")
    git(source, "commit", "-m", "initial")
    git(source, "push", "-u", "origin", "main")
    return source, remote


@pytest.fixture
def harness_factory(temp_config_file, tmp_path, local_repos):
    async def make(**settings):
        harness = AgentTestHarness(DeveloperAgent, config_path=str(temp_config_file({
            "host_workspace_root": str(tmp_path / "workspaces"), **settings,
        })))
        source, _ = local_repos
        registered = await harness.call("dev_repos_register", {
            "project": "sample", "repo_path": str(source),
        })
        assert "error" not in registered
        return harness

    return make


async def create(harness, branch="feat/example", **kwargs):
    return await harness.call("workspace_create", {"repo": "sample", "branch": branch, **kwargs})


@pytest.mark.asyncio
async def test_workspace_lifecycle(harness_factory, local_repos, tmp_path):
    harness = await harness_factory()
    source, remote = local_repos
    assert await harness.call("workspace_list", {}) == {"workspaces": []}
    missing_repo = await harness.call("workspace_create", {"repo": "missing", "branch": "feat/x"})
    assert "not registered" in missing_repo["error"]
    git(source, "switch", "-c", "release")
    (source / "release.txt").write_text("different base\n")
    git(source, "add", "release.txt")
    git(source, "commit", "-m", "release base")
    git(source, "push", "-u", "origin", "release")
    expected_head = git(remote, "rev-parse", "refs/heads/release")

    entry = await create(harness, base="release")
    workspace = entry["workspace"]
    path = Path(entry["path"])
    assert path == tmp_path.resolve() / "workspaces" / "sample" / "feat%2Fexample"
    assert entry["branch"] == "feat/example"
    assert entry["head"] == expected_head
    assert (path / "release.txt").is_file()
    assert await harness.call("workspace_list", {"repo": "sample"}) == {"workspaces": [entry]}
    status = await harness.call("workspace_status", {"workspace": workspace})
    assert (status["branch"], status["ahead"], status["behind"], status["is_dirty"]) == (
        "feat/example", 0, 0, False,
    )
    rejected = await create(harness)
    assert "does not track" in rejected["error"]
    git(path, "branch", "--set-upstream-to", "origin/main")
    rejected = await create(harness)
    assert "does not track" in rejected["error"]
    written = await harness.call("workspace_write", {
        "workspace": workspace, "path": "b.txt", "content": "from the workspace\n",
    })
    assert written["bytes_written"] == len("from the workspace\n")
    pushed = await harness.call("git_pr_commit_push", {
        "cwd": str(path), "branch": entry["branch"], "message": "change from workspace",
        "paths": "b.txt", "set_upstream": True,
    })
    entry["head"] = pushed["commit"]["sha"]
    assert git(remote, "rev-parse", "refs/heads/feat/example") == entry["head"]
    assert git(source, "rev-parse", "HEAD") == expected_head
    assert await create(harness) == entry

    (path / "a.txt").write_text("dirty\n")
    rejected = await harness.call("workspace_remove", {"workspace": workspace})
    assert "dirty" in rejected["error"]
    assert (path / "a.txt").read_text() == "dirty\n"
    assert await harness.call("workspace_remove", {"workspace": workspace, "force": True}) == {
        "workspace": workspace, "removed": True,
    }
    assert not path.exists()
    assert await harness.call("workspace_list", {}) == {"workspaces": []}
    assert await create(harness) == entry


@pytest.mark.asyncio
async def test_workspace_file_operations_and_text_limits(harness_factory):
    harness = await harness_factory()
    entry = await create(harness)
    workspace = entry["workspace"]
    root = Path(entry["path"])
    file_args = {"workspace": workspace, "path": "a.txt"}
    rejected = await harness.call("workspace_patch", {**file_args, "old": "one", "new": "three"})
    assert "found 2" in rejected["error"]
    assert (root / "a.txt").read_text() == "one\ntwo\none\n"
    result = await harness.call("workspace_patch", {**file_args, "old": "one", "new": "three", "count": 2})
    assert result["replacements"] == 2
    result = await harness.call("workspace_read", {**file_args, "start_line": 2, "end_line": 3})
    assert result["lines"] == [{"line": 2, "text": "two"}, {"line": 3, "text": "three"}]
    payload = {"workspace": workspace, "path": "nested/test_file.py", "content": "abc\n"}
    assert (await harness.call("workspace_write", payload))["bytes_written"] == 4
    assert (root / payload["path"]).read_text() == "abc\n"
    assert await harness.call("workspace_list_files", {"workspace": workspace, "glob": "**/*.py"}) == {
        "files": [payload["path"]],
    }
    rejected = await harness.call("workspace_write", {**payload, "content": "é" * (256 * 1024 + 1)})
    assert "512 KiB" in rejected["error"]
    assert (root / payload["path"]).read_text() == "abc\n"
    (root / "oversized.txt").write_bytes(b"a" * (512 * 1024 + 1))
    rejected = await harness.call("workspace_read", {**file_args, "path": "oversized.txt", "end_line": 1})
    assert "512 KiB" in rejected["error"]
    (root / "binary").write_bytes(b"hello\0there")
    rejected = await harness.call("workspace_read", {**file_args, "path": "binary"})
    assert "UTF-8 text" in rejected["error"]


@pytest.mark.asyncio
async def test_workspace_rejects_path_and_git_metadata_escape(harness_factory, tmp_path):
    harness = await harness_factory()
    entry = await create(harness)
    workspace = entry["workspace"]
    root = Path(entry["path"])
    outsider = tmp_path / "outside.txt"
    outsider.write_text("unchanged\n")
    (root / "escape.txt").symlink_to(outsider)
    (root / "escape-dir").symlink_to(tmp_path, target_is_directory=True)
    (root / "git-alias").symlink_to(".git")
    for path in ("../outside.txt", str(outsider), "escape.txt", "escape-dir/outside.txt"):
        for skill, params in (
            ("workspace_read", {}), ("workspace_write", {"content": "new"}),
            ("workspace_patch", {"old": "unchanged", "new": "new"}),
        ):
            result = await harness.call(skill, {"workspace": workspace, "path": path, **params})
            assert "error" in result, (skill, path, result)
    for path in (".git", ".git/config", "nested/.git/config", "git-alias"):
        result = await harness.call("workspace_write", {"workspace": workspace, "path": path, "content": "new"})
        assert ".git" in result["error"]
    result = await harness.call("workspace_remove", {"workspace": str(outsider), "force": True})
    assert "error" in result
    assert outsider.read_text() == "unchanged\n"
    assert await harness.call("workspace_list_files", {"workspace": workspace}) == {"files": ["a.txt"]}


@pytest.mark.asyncio
async def test_dev_repo_registration_requires_checkout_root(harness_factory, local_repos, tmp_path):
    harness = await harness_factory()
    source, bare = local_repos
    nested = source / "nested"
    nested.mkdir()
    plain = tmp_path / "plain"
    plain.mkdir()
    for path in (Path("/"), bare, plain, nested, tmp_path / "missing"):
        result = await harness.call("dev_repos_register", {
            "project": "sample", "repo_path": str(path),
        })
        assert "error" in result, (path, result)
    registered = await harness.call("dev_repos_get", {"project": "sample"})
    assert registered["repo"]["repo_path"] == str(source.resolve())


@pytest.mark.asyncio
async def test_git_skills_refuse_bare_repository_planted_in_workspace(harness_factory):
    harness = await harness_factory()
    entry = await create(harness)
    for path, content in (
        ("nested/HEAD", "ref: refs/heads/main\n"),
        ("nested/config", "[core]\n\tbare = true\n"),
        ("nested/refs/.keep", ""),
        ("nested/objects/.keep", ""),
    ):
        result = await harness.call("workspace_write", {
            "workspace": entry["workspace"], "path": path, "content": content,
        })
        assert "error" not in result
    bare = str(Path(entry["path"]) / "nested")
    for skill, args in (
        ("git_fetch", {}), ("git_pull", {}), ("git_push", {"branch": "feat/test"}),
        ("git_status", {}), ("create_session_checkpoint", {}),
        ("resume_session_checkpoint", {"checkpoint": {"head_sha": entry["head"]}}),
    ):
        assert await harness.call(skill, {"cwd": bare, **args}) == {"error": "cwd_not_allowed"}


@pytest.mark.asyncio
async def test_act_rejects_local_config(harness_factory):
    harness = await harness_factory(workspace_checks={"act": [sys.executable, "-c", "print('ran')"]})
    entry = await create(harness)
    workspace = entry["workspace"]
    root = Path(entry["path"])
    (root / ".actrc").write_text("existing args\n")
    (root / "alias").symlink_to(".actrc")
    for path in (".actrc", "nested/.actrc", "alias"):
        result = await harness.call("workspace_write", {
            "workspace": workspace, "path": path, "content": "new",
        })
        assert ".actrc" in result["error"]
        result = await harness.call("workspace_patch", {
            "workspace": workspace, "path": path, "old": "existing args", "new": "new",
        })
        assert ".actrc" in result["error"]
    assert (root / ".actrc").read_text() == "existing args\n"
    result = await harness.call("workspace_run", {"workspace": workspace, "check": "act"})
    assert ".actrc" in result["error"]
    (root / ".actrc").unlink()
    result = await harness.call("workspace_run", {"workspace": workspace, "check": "act"})
    assert result["output_tail"] == "ran\n"


@pytest.mark.asyncio
async def test_workspace_check_commands_are_allowlisted(harness_factory, tmp_path, monkeypatch):
    harness = await harness_factory()
    entry = await create(harness)
    root = Path(entry["path"])
    args = {"workspace": entry["workspace"]}
    executables = tmp_path / "bin"
    executables.mkdir()
    monkeypatch.setenv("PATH", str(executables) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTEST_ADDOPTS", "do-not-inherit")
    for path, label in ((executables / "python3", "fallback"), (executables / "act-pretest", "act"),
                        (root / ".venv" / "bin" / "python", "venv")):
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(f"#!/bin/sh\nprintf '%s\\n' '{label}' \"${{PYTEST_ADDOPTS:-clean}}\" \"$@\"\n")
        path.chmod(0o755)
    (root / "escape").symlink_to(tmp_path, target_is_directory=True)
    for check, extra in (
        ("sh", []), ("pytest", ["--override-ini", "addopts=--collect-only"]),
        ("pytest", ["-k", "--help"]), ("pytest", ["@args.txt"]),
        ("pytest", ["../a.txt"]), ("pytest", ["escape"]),
        ("act", ["--workflows", "a.txt"]), ("act", ["-j", "--danger"]),
    ):
        rejected = await harness.call("workspace_run", {**args, "check": check, "extra_args": extra})
        assert "error" in rejected, (check, extra, rejected)
    act = await harness.call("workspace_run", {**args, "check": "act", "extra_args": ["-j", "unit"]})
    assert act["passed"] is True and act["output_tail"].splitlines() == ["act", "clean", "-j", "unit"]
    pytest_run = await harness.call("workspace_run", {
        **args, "check": "pytest", "extra_args": ["-x", "-k", "fast tests", "a.txt"],
    })
    assert pytest_run["passed"] is True
    assert pytest_run["output_tail"].splitlines() == [
        "venv", "clean", "-m", "pytest", "-q", "-x", "-k", "fast tests", str(root / "a.txt"),
    ]
    (root / ".venv" / "bin" / "python").unlink()
    fallback = await harness.call("workspace_run", {**args, "check": "pytest"})
    assert fallback["output_tail"].splitlines() == ["fallback", "clean", "-m", "pytest", "-q"]


@pytest.mark.asyncio
async def test_workspace_check_timeout_and_output_tail(harness_factory):
    harness = await harness_factory(workspace_check_timeout_s=1, workspace_checks={
        "verbose": [sys.executable, "-c", "print('a' * 25000 + 'end'); raise SystemExit(3)"],
        "slow": [sys.executable, "-u", "-c", "import time; print('started'); time.sleep(30)"],
    })
    entry = await create(harness)
    args = {"workspace": entry["workspace"]}
    verbose = await harness.call("workspace_run", {**args, "check": "verbose"})
    assert verbose["passed"] is False and verbose["exit_code"] == 3
    assert len(verbose["output_tail"].encode()) == 20_000 and verbose["output_tail"].endswith("end\n")
    slow = await harness.call("workspace_run", {**args, "check": "slow"})
    assert slow["passed"] is False and slow["timed_out"] is True
    assert slow["output_tail"] == "started\n"


@pytest.mark.asyncio
async def test_check_timeout_is_bounded_despite_detached_stdout(harness_factory, tmp_path):
    pidfile = tmp_path / "detached.pid"
    command = (
        "import pathlib, subprocess, sys, time;"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'],"
        " start_new_session=True);"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid));"
        "print('started', flush=True); time.sleep(30)"
    )
    harness = await harness_factory(workspace_check_timeout_s=1, workspace_checks={
        "detach": [sys.executable, "-c", command, str(pidfile)],
    })
    entry = await create(harness)
    try:
        result = await harness.call("workspace_run", {"workspace": entry["workspace"], "check": "detach"})
        assert result["timed_out"] is True
        assert result["output_tail"] == "started\n"
        assert result["duration_s"] < 4
    finally:
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.asyncio
async def test_workspace_skill_args_are_strict(harness_factory):
    harness = await harness_factory()
    for skill, args in (
        ("workspace_create", {"repo": "sample", "branch": 7}),
        ("workspace_remove", {"workspace": "sample/x", "force": "false"}),
        ("workspace_read", {"workspace": "sample/x", "path": "a.txt", "start_line": True}),
        ("workspace_run", {"workspace": "sample/x", "check": "pytest", "extra_args": "-x"}),
        ("workspace_run", {"workspace": "sample/x", "check": "pytest", "extra_args": ["-x", 1]}),
        ("workspace_list", {"unknown": "ignored?"}),
    ):
        result = await harness.call(skill, args)
        assert "error" in result and ("must" in result["error"] or "unexpected" in result["error"])


@pytest.mark.asyncio
async def test_git_skills_refuse_foreign_cwd_and_accept_repo_or_workspace(harness_factory, local_repos, tmp_path):
    harness = await harness_factory()
    source, remote = local_repos
    foreign = tmp_path / "foreign"
    git(tmp_path, "clone", str(remote), str(foreign))
    for skill, args in (
        ("git_status", {}), ("git_log", {}), ("git_show", {"ref": "HEAD"}),
        ("git_rev_parse", {"ref": "HEAD"}), ("git_diff", {}), ("git_branches", {}),
        ("git_stage", {"paths": "a.txt"}), ("git_unstage", {"paths": "a.txt"}),
        ("git_commit", {"message": "bad"}), ("git_checkout", {"ref": "main"}),
        ("git_create_branch", {"name": "bogus"}), ("git_delete_branch", {"name": "bogus"}),
        ("git_fetch", {}), ("git_pull", {}), ("git_push", {}),
        ("git_pr_commit_push", {"branch": "feat/x", "message": "bad", "paths": "a.txt"}),
        ("maybe_update_pr", {"branch": "feat/x"}), ("review_staged_diff", {}),
    ):
        result = await harness.call(skill, {"cwd": str(foreign), **args})
        assert result == {"error": "cwd_not_allowed"}, (skill, result)
    nested = source / "pkg"
    nested.mkdir()
    assert (await harness.call("git_status", {"cwd": str(nested)}))["branch"] == "main"
    entry = await create(harness)
    root = Path(entry["path"])
    assert (await harness.call("git_status", {"cwd": str(root)}))["branch"] == entry["branch"]
    (root / "escape").symlink_to(foreign, target_is_directory=True)
    assert await harness.call("git_status", {"cwd": str(root / "escape")}) == {"error": "cwd_not_allowed"}
