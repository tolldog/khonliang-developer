"""Host-local linked worktrees and their bounded file/check operations."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from dataclasses import asdict
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING
from urllib.parse import quote
from uuid import uuid4

from developer.config import trusted_executable
from developer.git_client import GitClient, GitGuardError, workspace_git_config

if TYPE_CHECKING:
    from developer.config import Config
    from developer.dev_repo_store import DevRepo


_MAX_TEXT_BYTES = 512 * 1024
_OUTPUT_TAIL_BYTES = 20_000
_CHECK_DRAIN_TIMEOUT_S = 0.25
_REPO_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_ACT_JOB = re.compile(r"[a-zA-Z0-9_-]+")
_GIT_REV = re.compile(r"(?:[0-9a-f]{7,40}|HEAD~[0-9]{1,9})")
_GIT_COMMANDS = {"git_status", "git_diff", "git_log", "git_show"}
_WORKSPACE_ORIGIN = "khonliang-workspace-origin"
_VENV_EXTRA = re.compile(r"[a-z0-9][a-z0-9_-]*")
_SANDBOX_REPLY_LIMIT = 256 * 1024
_LOCAL_WARNING_LOCK = Lock()
_warned_local = False
logger = logging.getLogger(__name__)


class WorkspaceError(ValueError):
    """A workspace operation could not be completed."""


def checked_host_workspace_root(root: Path, *, create: bool = False) -> Path:
    if not root.is_absolute() or root == root.parent:
        raise WorkspaceError("host_workspace_root must be absolute and not the filesystem root")
    try:
        if create:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = root.stat()
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise WorkspaceError(f"cannot access host_workspace_root: {exc}") from exc
    if (root.resolve() != root or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid() or not os.access(root, os.W_OK | os.X_OK)):
        raise WorkspaceError("host_workspace_root must be a directory owned and writable by the agent user")
    return root


def _relative(raw: str) -> Path:
    path = Path(raw)
    if not raw or "\0" in raw or path.is_absolute() or ".." in path.parts:
        raise WorkspaceError("path must be relative and cannot contain '..'")
    return path


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except RuntimeError as exc:
        raise WorkspaceError(f"cannot resolve path: {exc}") from exc


def _file_path(root: Path, raw: str, *, writing: bool = False) -> Path:
    relative = _relative(raw)
    candidate = _resolve(root / relative)
    if not candidate.is_relative_to(root):
        raise WorkspaceError("path escapes workspace")
    blocked = {".git", ".actrc"} if writing else {".git"}
    for part in (*relative.parts, *candidate.relative_to(root).parts):
        if part.casefold() in blocked:
            raise WorkspaceError(f"access to {part} is not allowed")
    return candidate


def _read_text(path: Path) -> str:
    if not path.is_file():
        raise WorkspaceError("path must be a regular file")
    with path.open("rb") as stream:
        data = stream.read(_MAX_TEXT_BYTES + 1)
    if len(data) > _MAX_TEXT_BYTES:
        raise WorkspaceError("file exceeds the 512 KiB size limit")
    if b"\0" in data:
        raise WorkspaceError("file must be UTF-8 text")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise WorkspaceError("file must be UTF-8 text") from None


def _text_bytes(content: str) -> bytes:
    if "\0" in content:
        raise WorkspaceError("content must be UTF-8 text")
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError:
        raise WorkspaceError("content must be UTF-8 text") from None
    if len(data) > _MAX_TEXT_BYTES:
        raise WorkspaceError("content exceeds the 512 KiB size limit")
    return data


def _write_text(path: Path, data: bytes) -> None:
    if path.exists() and not path.is_file():
        raise WorkspaceError("path must be a regular file")
    mode = stat.S_IMODE(path.stat().st_mode) & 0o777 if path.exists() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    # Replace rather than truncate: also avoids overwriting a file outside
    # the workspace through a hard link.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            if mode is not None:
                temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _git(path: Path, *args: str, optional: bool = False) -> str | None:
    executable = shutil.which("git", path=_command_env()["PATH"])
    if executable is None:
        raise WorkspaceError("Git executable is unavailable")
    gitdir = _gitdir(path)
    hardened_env, config = workspace_git_config(executable, path, gitdir)
    env = {**os.environ, **hardened_env, "GIT_CEILING_DIRECTORIES": str(path.parent)}
    for key in ("GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"):
        env.pop(key, None)
    try:
        result = subprocess.run(
            [executable, *_git_config_args(config), f"--git-dir={gitdir}", f"--work-tree={path}", *args],
            cwd=path, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise WorkspaceError(f"git {args[0]} timed out") from None
    if result.returncode:
        if optional and result.returncode == 1:
            return None
        # A fetch error can include an authenticated URL. Do not return it.
        detail = result.stderr.decode("utf-8", errors="replace").strip() if args[0] != "fetch" else ""
        raise WorkspaceError(f"git {args[0]} failed" + (f": {detail}" if detail else ""))
    return os.fsdecode(result.stdout)


def _gitdir(path: Path) -> Path:
    marker = path / ".git"
    if marker.is_symlink():
        raise WorkspaceError("workspace .git must not be a symlink")
    if marker.is_dir():
        return marker
    directive = _read_text(marker).rstrip("\n")
    if not directive.startswith("gitdir: ") or "\n" in directive:
        raise WorkspaceError("invalid worktree .git file")
    return _resolve(path / directive.removeprefix("gitdir: "))


def _linked_gitdir(worktree: Path, source: Path | None = None) -> Path:
    if not (worktree / ".git").is_file():
        raise WorkspaceError("expected a linked worktree with a .git file")
    gitdir = _gitdir(worktree)
    common = gitdir / "commondir"
    if gitdir.parent.name != "worktrees" or not common.is_file():
        raise WorkspaceError("invalid linked worktree metadata")
    if source is not None:
        source_gitdir = _gitdir(source)
        source_common = source_gitdir / "commondir"
        if source_common.is_file():
            source_gitdir = _resolve(source_gitdir / _read_text(source_common).strip())
        if gitdir.parent != source_gitdir / "worktrees":
            raise WorkspaceError("workspace does not belong to the registered repo")
    if (_resolve(gitdir / _read_text(common).strip()) != gitdir.parent.parent
            or _resolve(gitdir / _read_text(gitdir / "gitdir").strip()) != worktree / ".git"):
        raise WorkspaceError("invalid linked worktree metadata")
    return gitdir


def require_sandbox_workspace(root: Path, worktree: Path) -> None:
    try:
        if not worktree.is_relative_to(checked_host_workspace_root(root)):
            raise WorkspaceError("not under the configured host workspace root")
        _linked_gitdir(worktree)
    except (OSError, WorkspaceError) as exc:
        raise WorkspaceError("sandboxed run_tests needs a linked worktree; pass workspace=<workspace ID>") from exc


def warn_unisolated_checks() -> None:
    global _warned_local
    with _LOCAL_WARNING_LOCK:
        if not _warned_local:
            logger.warning("check_backend=none: tier 1 checks run locally without isolation")
            _warned_local = True


async def sandbox_check(socket_path: Path, *, check: str, workspace: Path,
                        args: list[str], timeout_s: float) -> dict:
    request_id = str(uuid4())
    request = {
        "op": "run", "request_id": request_id, "check": check,
        "workspace": str(workspace), "args": args,
    }
    writer = None
    try:
        # The runner enforces its own catalog timeout. The extra time allows
        # transport and unit cleanup; no reply must never trigger a local run.
        async with asyncio.timeout(timeout_s + 10):
            reader, writer = await asyncio.open_unix_connection(socket_path, limit=_SANDBOX_REPLY_LIMIT)
            writer.write(json.dumps(request).encode() + b"\n")
            await writer.drain()
            line = await reader.readline()
            reply = json.loads(line) if line.endswith(b"\n") else None
    except (OSError, ValueError, TimeoutError) as exc:
        message = "sandbox outcome unknown" if writer is not None else "sandbox runner unavailable"
        raise WorkspaceError(f"{message} ({request_id}): {exc or type(exc).__name__}") from None
    finally:
        if writer is not None:
            writer.close()
    if (not isinstance(reply, dict) or reply.get("request_id") != request_id
            or "exit_code" not in reply or (reply["exit_code"] is not None and type(reply["exit_code"]) is not int)
            or type(reply.get("timed_out")) is not bool
            or type(reply.get("duration_s")) not in (int, float)
            or not isinstance(reply.get("output_tail"), str)
            or "error" not in reply or (reply["error"] is not None and not isinstance(reply["error"], str))):
        raise WorkspaceError(f"sandbox outcome unknown ({request_id}): invalid runner response")
    if reply["error"] is not None:
        raise WorkspaceError(reply["error"])
    return {
        "exit_code": reply["exit_code"], "duration_s": reply["duration_s"],
        "timed_out": reply["timed_out"],
        "output_tail": reply["output_tail"][-_OUTPUT_TAIL_BYTES:],
        "passed": reply["exit_code"] == 0 and not reply["timed_out"],
    }


def _command_env() -> dict[str, str]:
    env = {key: os.environ[key] for key in ("HOME", "LANG", "LC_ALL", "PATH") if key in os.environ}
    # A relative PATH entry would let an edited workspace replace an executable.
    env["PATH"] = os.pathsep.join(entry for entry in os.get_exec_path(env) if Path(entry).is_absolute())
    return env


def _glob_matches(parts: tuple[str, ...], pattern: tuple[str, ...]) -> bool:
    part = token = 0
    star = -1
    through = 0
    while part < len(parts):
        if token < len(pattern) and pattern[token] == "**":
            star, through = token, part
            token += 1
        elif token < len(pattern) and fnmatch.fnmatchcase(parts[part], pattern[token]):
            part += 1
            token += 1
        elif star != -1:
            # Let the last ** consume another directory component.
            through += 1
            part, token = through, star + 1
        else:
            return False
    return all(component == "**" for component in pattern[token:])


class Workspaces:
    """Derive workspace identity from Git's registered worktrees, not directory names alone."""

    def __init__(self, config: Config, repos: list[DevRepo]):
        self.config = config
        self.repos = {repo.project: repo for repo in repos}

    def _repo(self, name: str) -> DevRepo:
        repo = self.repos.get(name) if _REPO_NAME.fullmatch(name) else None
        if repo is None:
            raise WorkspaceError(f"repo {name!r} is not registered in dev_repos")
        return repo

    def _entries(self, root: Path, repo: DevRepo) -> list[dict]:
        source = Path(repo.repo_path).resolve()
        directory = root / repo.project
        output = _git(source, "worktree", "list", "--porcelain", "-z") or ""
        entries = []
        for record in output.split("\0\0"):
            if not record:
                continue
            fields = dict(field.partition(" ")[::2] for field in record.split("\0"))
            path = Path(fields["worktree"])
            if (path == source or path.parent != directory or "prunable" in fields
                    or not path.is_dir() or _resolve(path) != path):
                continue
            entries.append({
                "workspace": path.relative_to(root).as_posix(),
                "path": str(path),
                "branch": fields.get("branch", "HEAD").removeprefix("refs/heads/"),
                "head": fields.get("HEAD", ""),
            })
        return entries

    def _workspace_location(self, workspace: str) -> tuple[DevRepo, Path]:
        relative = _relative(workspace)
        if len(relative.parts) != 2 or relative.as_posix() != workspace:
            raise WorkspaceError("workspace must be the ID returned by workspace_create or workspace_list")
        repo = self._repo(relative.parts[0])
        root = checked_host_workspace_root(self.config.host_workspace_root)
        return repo, root / relative

    def _find(self, workspace: str) -> tuple[DevRepo, Path]:
        repo, location = self._workspace_location(workspace)
        for entry in self._entries(location.parent.parent, repo):
            if entry["workspace"] == workspace:
                _linked_gitdir(location, Path(repo.repo_path).resolve())
                return repo, location
        raise WorkspaceError(f"workspace {workspace!r} not found")

    def check_workspace(self, workspace: str, *, project_repo: Path | None = None) -> tuple[Path, Path]:
        repo, root = self._workspace_location(workspace)
        source = Path(repo.repo_path).resolve()
        if project_repo is not None and source != project_repo.resolve():
            raise WorkspaceError("workspace does not belong to the configured project repo")
        if not root.is_dir() or _resolve(root) != root:
            raise WorkspaceError(f"workspace {workspace!r} not found")
        return root, _linked_gitdir(root, source)

    def git_client(self, cwd: str) -> GitClient:
        try:
            path = Path(cwd).resolve()
            root = self.config.host_workspace_root
            if path.is_relative_to(root):
                parts = path.relative_to(root).parts
                workspace, gitdir = self.check_workspace(Path(*parts[:2]).as_posix())
                return GitClient(path, allowed_roots=(workspace,), validated_workspace=(workspace, gitdir))
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            raise GitGuardError("cwd_not_allowed") from exc
        return GitClient(path, allowed_roots=(Path(repo.repo_path) for repo in self.repos.values()))

    def create(self, repo: str, branch: str, base: str = "main") -> dict:
        registered = self._repo(repo)
        source = GitClient(registered.repo_path).require_worktree_root()
        if _git(source, "check-ref-format", "--branch", branch) != f"{branch}\n":
            raise WorkspaceError("branch must be a literal Git branch name")
        base_ref = f"refs/remotes/origin/{base}"
        _git(source, "check-ref-format", base_ref)
        # Encode separators without collapsing distinct branches (a/b vs a-b).
        slug = quote(branch, safe="")
        if len(slug) > 255:
            raise WorkspaceError("branch slug exceeds the filesystem name limit")
        root = checked_host_workspace_root(self.config.host_workspace_root, create=True)
        path = root / repo / slug
        if _resolve(path) != path:
            raise WorkspaceError("workspace destination cannot traverse a symlink")
        _git(source, "fetch", "--prune", "origin")
        local_ref = f"refs/heads/{branch}"
        exists = _git(source, "show-ref", "--verify", "--quiet", local_ref, optional=True) is not None
        if exists:
            upstream = _git(source, "for-each-ref", "--format=%(upstream)", local_ref)
            if upstream != f"refs/remotes/origin/{branch}\n":
                raise WorkspaceError(f"branch {branch!r} exists and does not track origin/{branch}")
            for entry in self._entries(root, registered):
                if entry["path"] == str(path) and entry["branch"] == branch:
                    return entry
        if path.exists():
            raise WorkspaceError("workspace destination already exists")
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if exists:
            _git(source, "worktree", "add", "--", str(path), branch)
        else:
            _git(source, "rev-parse", "--verify", f"{base_ref}^{{commit}}")
            _git(source, "worktree", "add", "--no-track", "-b", branch, "--", str(path), base_ref)
        gitdir = _linked_gitdir(path, source)
        head = (_git(path, "rev-parse", "HEAD") or "").strip()
        if not exists:
            _write_text(gitdir / _WORKSPACE_ORIGIN, f"{local_ref}\n{head}\n".encode())
        return {
            "workspace": path.relative_to(root).as_posix(), "path": str(path),
            "branch": branch, "head": head,
        }

    def list(self, repo: str | None = None) -> dict:
        repos = [self._repo(repo)] if repo is not None else self.repos.values()
        try:
            root = checked_host_workspace_root(self.config.host_workspace_root)
        except FileNotFoundError:
            return {"workspaces": []}
        entries = [entry for registered in repos if Path(registered.repo_path).is_dir()
                   for entry in self._entries(root, registered)]
        return {"workspaces": sorted(entries, key=lambda entry: entry["workspace"])}

    def remove(self, workspace: str, force: bool = False, delete_branch: bool = True) -> dict:
        repo, path = self._find(workspace)
        if not force and _git(path, "status", "--porcelain", "--untracked-files=all"):
            raise WorkspaceError("workspace is dirty; use force=true to remove it")
        source = Path(repo.repo_path).resolve()
        branch_ref = (_git(path, "symbolic-ref", "--quiet", "HEAD", optional=True) or "").strip()
        head = ""
        unchanged = False
        if branch_ref and delete_branch:
            head = (_git(path, "rev-parse", "HEAD") or "").strip()
            origin = _gitdir(path) / _WORKSPACE_ORIGIN
            unchanged = origin.is_file() and _read_text(origin) == f"{branch_ref}\n{head}\n"

        flags = ["--force"] if force else []
        _git(source, "worktree", "remove", *flags, "--", str(path))
        result = {
            "workspace": workspace, "removed": True,
            "branch": branch_ref.removeprefix("refs/heads/") or None, "branch_deleted": False,
        }
        if not branch_ref:
            return {**result, "branch_kept_reason": "detached HEAD"}
        if not delete_branch:
            return {**result, "branch_kept_reason": "delete_branch=false"}

        try:
            reason = _delete_workspace_branch(source, repo.default_branch, branch_ref, head, unchanged)
        except (OSError, WorkspaceError, GitGuardError) as exc:
            reason = f"branch cleanup failed: {exc}"
        if reason is not None:
            return {**result, "branch_kept_reason": reason}
        return {**result, "branch_deleted": True}

    def read(self, workspace: str, path: str, start_line: int = 1, end_line: int | None = None) -> dict:
        if start_line < 1 or (end_line is not None and end_line < start_line):
            raise WorkspaceError("line numbers must be positive and end_line cannot precede start_line")
        _, root = self._find(workspace)
        text = _read_text(_file_path(root, path))
        return {"path": path, "lines": [
            {"line": number, "text": line} for number, line in
            enumerate(text.splitlines()[start_line - 1:end_line], start_line)
        ]}

    def write(self, workspace: str, path: str, content: str) -> dict:
        data = _text_bytes(content)
        _, root = self._find(workspace)
        _write_text(_file_path(root, path, writing=True), data)
        return {"path": path, "bytes_written": len(data)}

    def patch(self, workspace: str, path: str, old: str, new: str, count: int = 1) -> dict:
        if not old or count < 1:
            raise WorkspaceError("old must not be empty and count must be a positive integer")
        _, root = self._find(workspace)
        resolved = _file_path(root, path, writing=True)
        content = _read_text(resolved)
        occurrences = content.count(old)
        if occurrences != count:
            raise WorkspaceError(f"expected {count} occurrences, found {occurrences}")
        if len(content.encode("utf-8")) + count * (len(_text_bytes(new)) - len(_text_bytes(old))) > _MAX_TEXT_BYTES:
            raise WorkspaceError("content exceeds the 512 KiB size limit")
        _write_text(resolved, _text_bytes(content.replace(old, new)))
        return {"path": path, "replacements": count}

    def list_files(self, workspace: str, glob: str = "**/*") -> dict:
        pattern = _relative(glob).parts
        _, root = self._find(workspace)
        files = []
        for directory, dirs, names in os.walk(root):
            dirs[:] = [name for name in dirs if name.casefold() != ".git"]
            for name in names:
                relative = (Path(directory) / name).relative_to(root)
                if _glob_matches(relative.parts, pattern):
                    try:
                        allowed = _file_path(root, relative.as_posix())
                    except WorkspaceError:
                        continue
                    if allowed.is_file():
                        files.append(relative.as_posix())
        return {"files": sorted(files)}

    def status(self, workspace: str) -> dict:
        root, gitdir = self.check_workspace(workspace)
        return asdict(GitClient(root, allowed_roots=(root,), validated_workspace=(root, gitdir)).status())

    def _prepare_check(self, root: Path, check: str, extra: list[str]) -> tuple[list[str], dict[str, str]]:
        command = self.config.workspace_checks.get(check)
        if command is None:
            raise WorkspaceError(f"check {check!r} is not allowlisted")
        if check == "act" and os.path.lexists(root / ".actrc"):
            raise WorkspaceError("act check refused because the workspace contains .actrc")
        env = _command_env()
        executable = command[0]
        if executable == "{workspace_python}":
            python = _file_path(root, ".venv/bin") / "python"
            executable = str(python) if python.is_file() and os.access(python, os.X_OK) else "python3"
        resolved = shutil.which(executable, path=env["PATH"])
        if resolved is None:
            raise WorkspaceError(f"check executable {executable!r} not found")
        command_args = list(command[1:])
        if check == "act" and extra:
            # An explicitly selected job replaces the configured default job.
            for index, arg in enumerate(command_args):
                if arg in ("-j", "--job"):
                    del command_args[index:index + 2]
                    break
                if arg.startswith("--job="):
                    del command_args[index]
                    break
        return [resolved, *command_args, *extra], env

    async def run(self, workspace: str, check: str, extra_args: list[str] | None = None) -> dict:
        if not self.config.workspace_checks_enabled:
            raise WorkspaceError("tier 1 workspace checks are disabled")
        if self.config.check_backend is None:
            raise WorkspaceError("set check_backend to systemd or none before running tier 1 checks")
        root, _ = await asyncio.to_thread(self.check_workspace, workspace)
        extra = await asyncio.to_thread(check_args, root, check, [] if extra_args is None else extra_args)
        timeout = self.config.workspace_check_timeout_s
        if self.config.check_backend == "systemd":
            assert self.config.sandbox_socket is not None
            if check == "act" and not extra:
                extra = ["-j", "test"]
            return await sandbox_check(self.config.sandbox_socket, check=check, workspace=root,
                                       args=extra, timeout_s=timeout)
        if check == "venv_setup":
            raise WorkspaceError("venv_setup requires check_backend=systemd")
        warn_unisolated_checks()
        command, env = await asyncio.to_thread(self._prepare_check, root, check, extra)
        return await _capture_command(root, command, env, timeout)

    def command_list(self) -> dict:
        enabled = self.config.workspace_commands_enabled
        unavailable = dict(self.config.unavailable_workspace_commands)
        if not enabled:
            unavailable.update(dict.fromkeys(self.config.workspace_commands, "tier 0 workspace commands are disabled"))
        return {
            "enabled": enabled,
            "available": sorted(self.config.workspace_commands) if enabled else [],
            "unavailable": unavailable,
        }

    async def command(self, workspace: str, command: str, args: list[str] | None = None) -> dict:
        if not self.config.workspace_commands_enabled:
            raise WorkspaceError("tier 0 workspace commands are disabled")
        if error := self.config.unavailable_workspace_commands.get(command):
            raise WorkspaceError(error)
        configured = self.config.workspace_commands.get(command)
        if configured is None:
            raise WorkspaceError(f"workspace command {command!r} is not allowlisted")
        root, gitdir = await asyncio.to_thread(self.check_workspace, workspace)
        family = Path(configured[0]).name
        extra = await asyncio.to_thread(_command_args, root, command, args or [])
        executable = configured[0]
        directories = self.config.trusted_exec_dirs
        if not trusted_executable(Path(executable), directories, self.config.host_workspace_root):
            raise WorkspaceError(f"command {command!r} unavailable: {executable} does not resolve under trusted_exec_dirs")
        env = _command_env()
        env["PATH"] = os.pathsep.join(str(path) for path in directories if _resolve(path) == path)
        timeout = self.config.workspace_check_timeout_s
        if family == "git" or command in _GIT_COMMANDS:
            argv = await asyncio.to_thread(_readonly_git, executable, root, gitdir, configured[1:], env)
            return await _capture_command(root, [*argv, *extra], env, timeout)
        if command == "compileall":
            # Bytecode belongs in a private temp directory, not a potentially
            # symlinked __pycache__ in an edited workspace. -e excludes
            # source symlinks that lead outside the workspace.
            with tempfile.TemporaryDirectory() as cache:
                argv = [executable, "-X", f"pycache_prefix={cache}", *configured[1:],
                        "-e", str(root), *extra]
                return await _capture_command(root, argv, env, timeout)
        return await _capture_command(root, [executable, *configured[1:], *extra], env, timeout)


def _delete_workspace_branch(source: Path, default_branch: str, branch_ref: str, head: str,
                             unchanged: bool) -> str | None:
    default_ref = f"refs/heads/{default_branch}"
    if branch_ref == default_ref:
        return "branch is the registered default branch"
    metadata = _git(source, "for-each-ref", "--format=%(objectname)%00%(upstream)%00%(worktreepath)", branch_ref)
    if not metadata:
        return "branch no longer exists"
    current_head, upstream, worktree = metadata.rstrip("\n").split("\0", 2)
    if current_head != head:
        return "branch changed during removal"
    if upstream:
        return "branch has an upstream"
    if worktree:
        return "branch is checked out in another worktree"
    if not unchanged:
        merged = False
        for base_ref in (default_ref, f"refs/remotes/origin/{default_branch}"):
            if _git(source, "show-ref", "--verify", "--quiet", base_ref, optional=True) is None:
                continue
            if _git(source, "merge-base", "--is-ancestor", head, base_ref, optional=True) is not None:
                merged = True
                break
        if not merged:
            return f"branch is not fully merged into {default_branch!r}"
    # Compare-and-delete: a concurrent commit must not be discarded.
    _git(source, "update-ref", "-d", branch_ref, head)
    return None


async def _capture_command(root: Path, command: list[str], env: dict[str, str], timeout_s: float) -> dict:
    started = time.monotonic()
    process = await asyncio.create_subprocess_exec(
        *command, cwd=root, env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    tail = bytearray()

    async def collect() -> int:
        assert process.stdout is not None
        while chunk := await process.stdout.read(8192):
            tail.extend(chunk)
            if len(tail) > _OUTPUT_TAIL_BYTES:
                del tail[:-_OUTPUT_TAIL_BYTES]
        return await process.wait()

    try:
        code = await asyncio.wait_for(collect(), timeout_s)
        timed_out = False
    except (TimeoutError, asyncio.CancelledError) as exc:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(collect(), _CHECK_DRAIN_TIMEOUT_S)
        except TimeoutError:
            pass
        finally:
            # A detached descendant may still keep stdout open.
            process._transport.close()
        if isinstance(exc, asyncio.CancelledError):
            raise
        code, timed_out = 124, True
    # Replacement characters can expand malformed UTF-8 past the byte cap.
    output = tail.decode("utf-8", errors="replace").encode("utf-8")
    return {
        "exit_code": code, "duration_s": round(time.monotonic() - started, 3),
        "output_tail": output[-_OUTPUT_TAIL_BYTES:].decode("utf-8", errors="ignore"),
        "passed": code == 0, "timed_out": timed_out,
    }


def _git_config_args(config: dict[str, str]) -> list[str]:
    return [part for key, value in config.items() for part in ("-c", f"{key}={value}")]


def _readonly_git(executable: str, root: Path, gitdir: Path, command: tuple[str, ...],
                  env: dict[str, str]) -> list[str]:
    hardened_env, config = workspace_git_config(executable, root, gitdir)
    env.update(hardened_env, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    prefix = [executable, *_git_config_args(config), "--no-pager", "--literal-pathspecs",
              f"--git-dir={gitdir}", f"--work-tree={root}"]
    if not command:
        raise WorkspaceError("canned Git commands require an operation")
    operation, *fixed = command
    if operation in ("diff", "log", "show"):
        fixed.extend(("--no-ext-diff", "--no-textconv", "--ignore-submodules=all"))
    elif operation == "status":
        fixed.append("--ignore-submodules=all")
    return [*prefix, operation, *fixed]


def _command_args(root: Path, command: str, args: list[str]) -> list[str]:
    if any(not arg or "\0" in arg for arg in args):
        raise WorkspaceError("args contains an empty argument or NUL")
    if command == "git_diff":
        if not args or args in (["--stat"], ["--cached"]):
            return args
        if len(args) == 1 and not args[0].startswith("-"):
            _file_path(root, args[0])
            return ["--", args[0]]
    elif command == "git_log":
        if not args:
            return ["-n", "20"]
        if len(args) == 2 and args[0] == "-n" and re.fullmatch(r"[1-9][0-9]{0,8}", args[1]):
            return [*args, "--"]
    elif command == "git_show":
        if len(args) == 1 and _GIT_REV.fullmatch(args[0]):
            return [*args, "--"]
    elif command in ("ruff_check", "compileall"):
        if all(not arg.startswith("-") for arg in args):
            return [str(_file_path(root, arg)) for arg in args] or [str(root)]
    elif not args:
        return []
    raise WorkspaceError(f"invalid args for {command!r}")


def check_args(root: Path, check: str, args: list[str]) -> list[str]:
    if not isinstance(args, list) or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in args):
        raise WorkspaceError("extra_args must be a list of non-empty strings without NUL")
    if not args:
        return []
    if (check == "act" and len(args) == 2 and args[0] == "-j"
            and not args[1].startswith("-") and _ACT_JOB.fullmatch(args[1])):
        return args
    if check == "venv_setup":
        if len(args) == 1 and _VENV_EXTRA.fullmatch(args[0]):
            return args
        raise WorkspaceError("venv_setup accepts one optional extras name matching [a-z0-9][a-z0-9_-]*")
    if check != "pytest":
        raise WorkspaceError(f"extra_args not allowed for {check!r}" + (" (except -j <job>)" if check == "act" else ""))
    checked = []
    tokens = iter(args)
    for arg in tokens:
        if arg == "-x":
            checked.append(arg)
        elif arg == "-k":
            expression = next(tokens, "")
            if not expression or expression.startswith(("-", "@")):
                raise WorkspaceError("pytest -k requires a selection expression")
            checked.extend((arg, expression))
        elif arg.startswith("-") or arg.startswith("@"):
            raise WorkspaceError(f"pytest extra_args option {arg!r} is not allowed")
        else:
            checked.append(pytest_target(root, arg))
    return checked


def pytest_target(root: Path, arg: str) -> str:
    if not isinstance(arg, str) or arg.startswith(("-", "@")) or "\0" in arg:
        raise WorkspaceError("pytest target must be a workspace path or node ID")
    path, separator, node = arg.partition("::")
    candidate = _file_path(root, path)
    if not candidate.exists() or (separator and not node):
        raise WorkspaceError(f"invalid pytest target {arg!r} in the workspace")
    return f"{candidate}{separator}{node}"
