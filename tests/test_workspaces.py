"""Exercise host workspace skills using only disposable local repositories."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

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
            "host_workspace_root": str(tmp_path / "workspaces"), "check_backend": "none", **settings,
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
        "workspace": workspace, "removed": True, "branch": entry["branch"],
        "branch_deleted": False, "branch_kept_reason": "branch has an upstream",
    }
    assert not path.exists()
    assert await harness.call("workspace_list", {}) == {"workspaces": []}
    assert await create(harness) == entry


@pytest.mark.asyncio
async def test_workspace_remove_deletes_unchanged_branch_from_alternate_base(harness_factory, local_repos):
    source, _ = local_repos
    git(source, "switch", "-c", "alternate")
    (source / "a.txt").write_text("alternate base\n")
    git(source, "commit", "-am", "Alternate base")
    git(source, "push", "-u", "origin", "alternate")
    git(source, "switch", "main")

    harness = await harness_factory()
    entry = await create(harness, base="alternate")
    assert (await harness.call("workspace_remove", {"workspace": entry["workspace"]}))["branch_deleted"]
    assert await create(harness, base="alternate") == entry


@pytest.mark.asyncio
async def test_workspace_remove_preserves_unmerged_commits_and_respects_opt_out(harness_factory, local_repos):
    source, _ = local_repos
    harness = await harness_factory()

    kept = await create(harness, branch="feat/opt-out")
    result = await harness.call("workspace_remove", {"workspace": kept["workspace"], "delete_branch": False})
    assert result["branch_kept_reason"] == "delete_branch=false"
    assert git(source, "rev-parse", "feat/opt-out") == kept["head"]

    entry = await create(harness)
    path = Path(entry["path"])
    (path / "a.txt").write_text("not merged\n")
    git(path, "commit", "-am", "Unmerged branch change")
    head = git(path, "rev-parse", "HEAD")
    result = await harness.call("workspace_remove", {"workspace": entry["workspace"], "force": True})
    assert result["removed"] and not result["branch_deleted"]
    assert "not fully merged" in result["branch_kept_reason"]
    assert git(source, "rev-parse", entry["branch"]) == head


@pytest.mark.asyncio
async def test_workspace_remove_deletes_branch_with_merged_commits(harness_factory, local_repos):
    source, _ = local_repos
    harness = await harness_factory()
    entry = await create(harness)
    path = Path(entry["path"])
    (path / "a.txt").write_text("merged branch change\n")
    git(path, "commit", "-am", "Mergeable branch change")
    git(source, "merge", "--ff-only", entry["branch"])
    assert (await harness.call("workspace_remove", {"workspace": entry["workspace"]}))["branch_deleted"]
    assert not git(source, "branch", "--list", entry["branch"])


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
async def test_tier_zero_rejects_non_schema_args(harness_factory, tmp_path):
    harness = await harness_factory()
    entry = await create(harness)
    (Path(entry["path"]) / "escape").symlink_to(tmp_path)
    for command, args in (
        ("git_status", ["--untracked-files=all"]),
        ("git_diff", ["--ext-diff"]),
        ("git_diff", ["--cached", "--stat"]),
        ("git_diff", ["../outside"]),
        ("git_log", ["-n", "-1"]),
        ("git_log", ["-n", "1", "--all"]),
        ("git_show", ["HEAD"]),
        ("git_show", ["HEAD~0:a.txt"]),
        ("git_show", []),
        ("ruff_check", ["--fix"]),
        ("ruff_check", ["--config", "ruff.toml"]),
        ("ruff_format_check", ["a.txt"]),
        ("compileall", ["escape"]),
        ("compileall", [str(tmp_path)]),
        ("sh", []),
    ):
        result = await harness.call("workspace_command", {
            "workspace": entry["workspace"], "command": command, "args": args,
        })
        assert "error" in result, (command, args, result)


@pytest.mark.asyncio
async def test_missing_tier_zero_executable_is_listed_and_warned_once(harness_factory, tmp_path, caplog):
    missing = tmp_path / "missing" / "ruff"
    harness = await harness_factory(
        trusted_exec_dirs=[str(missing.parent), str(Path(sys.executable).resolve().parent)],
        workspace_commands={
            "ruff_check": [str(missing), "check"], "echo": [sys.executable, "-c", "print('ok')"],
        },
    )
    error = f"command 'ruff_check' unavailable: {missing} not found"
    catalog = await harness.call("workspace_command_list", {})
    assert catalog["available"] == ["echo"]
    assert catalog["unavailable"] == {"ruff_check": error}
    entry = await create(harness)
    for _ in range(2):
        result = await harness.call("workspace_command", {
            "workspace": entry["workspace"], "command": "ruff_check",
        })
        assert result == {"error": error}
    assert sum(record.message == error for record in caplog.records) == 1


@pytest.mark.asyncio
async def test_ruff_ignores_path_in_registered_source_repo(harness_factory, local_repos, tmp_path, monkeypatch):
    source, _ = local_repos
    venv = source / ".venv" / "bin"
    trusted = tmp_path / "trusted"
    for directory, label in ((venv, "source"), (trusted, "trusted")):
        directory.mkdir(parents=True)
        executable = directory / "ruff"
        executable.write_text(f"#!/bin/sh\nprintf '%s\\n' '{label}' \"$@\"\n")
        executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{venv}{os.pathsep}{trusted}{os.pathsep}{os.environ['PATH']}")
    harness = await harness_factory(trusted_exec_dirs=[str(trusted)])
    entry = await create(harness)
    request = {"workspace": entry["workspace"], "command": "ruff_check"}
    for command, expected in (
        ("ruff_check", ["check", "--no-cache", entry["path"]]),
        ("ruff_format_check", ["format", "--check", "--no-cache"]),
    ):
        result = await harness.call("workspace_command", {**request, "command": command})
        assert result["output_tail"].splitlines() == ["trusted", *expected]

    executable = trusted / "ruff"
    executable.unlink()
    executable.symlink_to(venv / "ruff")
    assert "does not resolve under trusted_exec_dirs" in (await harness.call("workspace_command", request))["error"]


@pytest.mark.asyncio
async def test_tier_zero_git_hardening_and_literal_diff(harness_factory, monkeypatch):
    harness = await harness_factory()
    entry = await create(harness)
    (Path(entry["path"]) / "a.txt").write_text("replacement\n")
    spawn = asyncio.create_subprocess_exec
    calls = []

    async def record(*argv, **kwargs):
        calls.append((argv, kwargs["env"]))
        return await spawn(*argv, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    result = await harness.call("workspace_command", {
        "workspace": entry["workspace"], "command": "git_diff", "args": ["a.txt"],
    })
    assert result["exit_code"] == 0 and "+replacement" in result["output_tail"]
    (argv, env), = calls
    assert Path(argv[0]).is_absolute() and Path(argv[0]).name == "git"
    assert {key: env[key] for key in ("GIT_CONFIG_NOSYSTEM", "GIT_PAGER", "GIT_TERMINAL_PROMPT")} == {
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_PAGER": "cat", "GIT_TERMINAL_PROMPT": "0",
    }
    for flag in ("safe.bareRepository=explicit", "core.hooksPath=/dev/null", "core.fsmonitor=false"):
        assert argv[argv.index(flag) - 1] == "-c"
    assert argv[-2:] == ("--", "a.txt")
    assert {"--no-ext-diff", "--no-textconv"}.issubset(argv)


@pytest.mark.asyncio
async def test_workspace_command_refuses_repointed_gitfile(harness_factory):
    harness = await harness_factory()
    other = await create(harness)
    entry = await create(harness, branch="feat/second")
    root = Path(entry["path"])
    (root / ".git").write_bytes((Path(other["path"]) / ".git").read_bytes())
    assert "metadata" in (await harness.call("workspace_command", {
        "workspace": entry["workspace"], "command": "git_status",
    }))["error"]


@pytest.mark.asyncio
async def test_git_status_refuses_workspace_pointing_at_unregistered_gitdir(harness_factory):
    harness = await harness_factory()
    entry = await create(harness)
    root = Path(entry["path"])
    planted = root / "planted.git"
    git(root, "init", "--bare", str(planted))
    git(planted, "config", "core.fsmonitor", "true")
    (root / ".git").write_text(f"gitdir: {planted}\n")
    assert await harness.call("git_status", {"cwd": str(root)}) == {"error": "cwd_not_allowed"}


@pytest.fixture
def isolated_git_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)


@pytest.mark.asyncio
async def test_workspace_git_keeps_global_remote_rewrite(harness_factory, local_repos, isolated_git_home):
    source, remote = local_repos
    alias = "file:///nonexistent-workspace-origin.git"
    git(source, "config", "--global", f"url.{remote.as_uri()}.insteadOf", alias)
    git(source, "remote", "set-url", "origin", alias)
    git(source, "update-ref", "-d", "refs/remotes/origin/main")

    harness = await harness_factory()
    entry = await create(harness)
    assert entry["head"] == git(remote, "rev-parse", "refs/heads/main")
    (Path(entry["path"]) / "b.txt").write_text("workspace commit\n")
    result = await harness.call("git_pr_commit_push", {
        "cwd": entry["path"], "branch": entry["branch"], "message": "Push through global rewrite",
        "paths": "b.txt", "set_upstream": True,
    })
    assert git(remote, "rev-parse", f"refs/heads/{entry['branch']}") == result["commit"]["sha"]


@pytest.mark.asyncio
async def test_workspace_git_ignores_configured_content_filters(harness_factory, local_repos, isolated_git_home):
    source, _ = local_repos
    (source / ".gitattributes").write_text("a.txt filter=case\n")
    git(source, "add", ".gitattributes")
    git(source, "commit", "-m", "Declare content filter")
    git(source, "push", "origin", "main")
    git(source, "switch", "-c", "filter-target")
    (source / "a.txt").write_text("target\n")
    git(source, "commit", "-am", "Alternate branch content")
    git(source, "switch", "main")
    git(source, "config", "--global", "filter.case.clean", "tr a-z A-Z")
    git(source, "config", "filter.case.smudge", "tr a-z A-Z")
    git(source, "config", "filter.case.required", "true")

    harness = await harness_factory()
    entry = await create(harness)
    workspace, cwd = entry["workspace"], entry["path"]
    tracked = Path(cwd) / "a.txt"
    assert tracked.read_text() == "one\ntwo\none\n"
    os.utime(tracked, (1, 1))
    for skill, args in (
        ("workspace_status", {"workspace": workspace}),
        ("git_status", {"cwd": cwd}),
    ):
        assert (await harness.call(skill, args))["is_dirty"] is False
    tracked.write_text("local change\n")
    result = await harness.call("git_diff", {"cwd": cwd})
    assert "+local change" in result["diff"] and "LOCAL CHANGE" not in result["diff"]
    tracked.write_text("one\ntwo\none\n")
    assert await harness.call("git_checkout", {"cwd": cwd, "ref": "filter-target"}) == {"branch": "filter-target"}
    assert tracked.read_text() == "target\n"
    assert (await harness.call("workspace_remove", {"workspace": workspace}))["removed"]


@pytest.mark.asyncio
async def test_tier_one_refuses_implicit_backend(temp_config_file):
    harness = AgentTestHarness(DeveloperAgent, config_path=str(temp_config_file()))
    for skill, args in (
        ("workspace_run", {"workspace": "sample/main", "check": "pytest"}),
        ("run_tests", {"project": "developer"}),
    ):
        assert "check_backend" in (await harness.call(skill, args))["error"]


@pytest.mark.asyncio
async def test_tiers_can_be_disabled_independently(harness_factory, local_repos):
    source, _ = local_repos
    harness = await harness_factory(
        workspace_commands_enabled=False, workspace_checks_enabled=True,
        workspace_checks={"act": [sys.executable, "-c", "print('allowed')"]},
    )
    workspace = (await create(harness))["workspace"]
    assert "disabled" in (await harness.call("workspace_command", {
        "workspace": workspace, "command": "git_status",
    }))["error"]
    assert (await harness.call("workspace_run", {
        "workspace": workspace, "check": "act",
    }))["output_tail"] == "allowed\n"

    harness = await harness_factory(
        workspace_checks_enabled=False, projects={"sample": {"repo": str(source)}},
    )
    workspace = (await create(harness, branch="feat/disabled-checks"))["workspace"]
    assert (await harness.call("workspace_command", {
        "workspace": workspace, "command": "git_status",
    }))["passed"]
    for skill, args in (
        ("workspace_run", {"workspace": workspace, "check": "act"}),
        ("run_tests", {"project": "sample"}),
    ):
        assert "disabled" in (await harness.call(skill, args))["error"]


@pytest.mark.asyncio
async def test_unisolated_backend_logs_only_once(harness_factory, caplog, monkeypatch):
    from developer import workspaces

    monkeypatch.setattr(workspaces, "_warned_local", False)
    harness = await harness_factory(workspace_checks={
        "act": [sys.executable, "-c", "print('local')"],
    })
    entry = await create(harness)
    for _ in range(2):
        result = await harness.call("workspace_run", {"workspace": entry["workspace"], "check": "act"})
        assert result["output_tail"] == "local\n"
    assert sum("tier 1 checks run locally without isolation" in record.message for record in caplog.records) == 1


@pytest.mark.asyncio
async def test_sandbox_routes_both_skills_and_never_falls_back(harness_factory, local_repos, monkeypatch):
    source, _ = local_repos
    requests = []

    async def reply(reader, writer):
        try:
            request = json.loads(await reader.readline())
            requests.append(request)
            writer.write(json.dumps({
                "request_id": request["request_id"], "exit_code": 0, "timed_out": False,
                "duration_s": 0.08, "output_tail": "1 passed in 0.08s\n", "error": None,
            }).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    with TemporaryDirectory(prefix="kl-") as directory:
        socket = str(Path(directory) / "runner.sock")
        harness = await harness_factory(
            check_backend="systemd", sandbox_socket=socket, workspace_checks={},
            projects={"sample": {"repo": str(source)}},
        )
        entry = await create(harness)
        root = Path(entry["path"])

        async def no_local_process(*args, **kwargs):
            pytest.fail("configured sandbox must not launch a local process")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", no_local_process)
        workspace_run = {"workspace": entry["workspace"], "check": "act", "extra_args": ["-j", "unit"]}
        venv_setup = {"workspace": entry["workspace"], "check": "venv_setup"}
        run_tests = {
            "project": "sample", "workspace": entry["workspace"],
            "target": "a.txt::test_one", "extra_args": ["-x"],
        }
        async with await asyncio.start_unix_server(reply, socket):
            missing = await harness.call("run_tests", {"project": "sample"})
            assert "pass workspace=" in missing["error"]
            result = await harness.call("workspace_run", workspace_run)
            assert result["passed"] is True and result["output_tail"] == "1 passed in 0.08s\n"
            result = await harness.call("workspace_run", {"workspace": entry["workspace"], "check": "act"})
            assert result["passed"]
            result = await harness.call("run_tests", run_tests)
            assert result["passed"] == 1 and result["returncode"] == 0
            for args in ([], ["dev-test"]):
                result = await harness.call("workspace_run", {**venv_setup, "extra_args": args})
                assert result["passed"]
            for args in (["--help"], ["dev[test]"], ["test", "dev"]):
                result = await harness.call("workspace_run", {**venv_setup, "extra_args": args})
                assert "optional extras name" in result["error"]
        for skill, args in (("workspace_run", workspace_run), ("run_tests", run_tests)):
            assert "sandbox runner unavailable" in (await harness.call(skill, args))["error"]

    assert len(requests) == 5
    ids = [request.pop("request_id") for request in requests]
    assert len(set(ids)) == len(ids) and all(UUID(value).version == 4 for value in ids)
    assert requests == [
        {"op": "run", "check": "act", "workspace": str(root), "args": ["-j", "unit"]},
        {"op": "run", "check": "act", "workspace": str(root), "args": ["-j", "test"]},
        {"op": "run", "check": "pytest", "workspace": str(root),
         "args": ["-x", f"{root / 'a.txt'}::test_one"]},
        {"op": "run", "check": "venv_setup", "workspace": str(root), "args": []},
        {"op": "run", "check": "venv_setup", "workspace": str(root), "args": ["dev-test"]},
    ]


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
