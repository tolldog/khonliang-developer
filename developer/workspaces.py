"""Host-local linked worktrees and their bounded file/check operations."""

from __future__ import annotations

import asyncio
import fnmatch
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
from typing import TYPE_CHECKING
from urllib.parse import quote

from developer.git_client import GitClient

if TYPE_CHECKING:
    from developer.config import Config
    from developer.dev_repo_store import DevRepo


_MAX_TEXT_BYTES = 512 * 1024
_OUTPUT_TAIL_BYTES = 20_000
_CHECK_DRAIN_TIMEOUT_S = 0.25
_REPO_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_ACT_JOB = re.compile(r"[a-zA-Z_][a-zA-Z0-9_-]*")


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
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CEILING_DIRECTORIES": str(path.parent)}
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        env.pop(key, None)
    try:
        result = subprocess.run(
            ["git", "-c", f"safe.directory={path}", "-c", "safe.bareRepository=explicit",
             "-c", "core.hooksPath=/dev/null", *args],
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

    def _find(self, workspace: str) -> tuple[DevRepo, Path]:
        relative = _relative(workspace)
        if len(relative.parts) != 2 or relative.as_posix() != workspace:
            raise WorkspaceError("workspace must be the ID returned by workspace_create or workspace_list")
        repo = self._repo(relative.parts[0])
        root = checked_host_workspace_root(self.config.host_workspace_root)
        for entry in self._entries(root, repo):
            if entry["workspace"] == workspace:
                return repo, Path(entry["path"])
        raise WorkspaceError(f"workspace {workspace!r} not found")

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
        return {
            "workspace": path.relative_to(root).as_posix(), "path": str(path),
            "branch": branch, "head": (_git(path, "rev-parse", "HEAD") or "").strip(),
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

    def remove(self, workspace: str, force: bool = False) -> dict:
        repo, path = self._find(workspace)
        if not force and _git(path, "status", "--porcelain", "--untracked-files=all"):
            raise WorkspaceError("workspace is dirty; use force=true to remove it")
        flags = ["--force"] if force else []
        _git(Path(repo.repo_path).resolve(), "worktree", "remove", *flags, "--", str(path))
        return {"workspace": workspace, "removed": True}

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
        _, root = self._find(workspace)
        return asdict(GitClient(root, allowed_roots=(root,)).status())

    def _prepare_check(self, workspace: str, check: str, extra_args: list[str]) -> tuple[Path, list[str], dict[str, str]]:
        command = self.config.workspace_checks.get(check)
        if command is None:
            raise WorkspaceError(f"check {check!r} is not allowlisted")
        _, root = self._find(workspace)
        if check == "act" and os.path.lexists(root / ".actrc"):
            raise WorkspaceError("act check refused because the workspace contains .actrc")
        extra = _check_args(root, check, extra_args)
        env = {key: os.environ[key] for key in ("HOME", "LANG", "LC_ALL", "PATH") if key in os.environ}
        # Resolve executables on a PATH of absolute entries only: a relative
        # entry would let an edited workspace file replace a named check.
        env["PATH"] = os.pathsep.join(
            entry for entry in os.get_exec_path(env) if Path(entry).is_absolute()
        )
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
        return root, [resolved, *command_args, *extra], env

    async def run(self, workspace: str, check: str, extra_args: list[str] | None = None) -> dict:
        root, command, env = await asyncio.to_thread(self._prepare_check, workspace, check, extra_args or [])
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
            code = await asyncio.wait_for(collect(), self.config.workspace_check_timeout_s)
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
                # A descendant may have detached before the group was killed,
                # keeping stdout open. asyncio Process has no public close().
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


def _check_args(root: Path, check: str, args: list[str]) -> list[str]:
    if not args:
        return []
    if any(not arg or "\0" in arg for arg in args):
        raise WorkspaceError("extra_args contains an empty argument or NUL")
    if check == "act" and len(args) == 2 and args[0] == "-j" and _ACT_JOB.fullmatch(args[1]):
        return args
    if check != "pytest":
        raise WorkspaceError(f"extra_args not allowed for {check!r}" + (" (except -j <job>)" if check == "act" else ""))
    checked = []
    tokens = iter(args)
    for arg in tokens:
        if arg == "-x":
            checked.append(arg)
        elif arg == "-k":
            expression = next(tokens, "")
            if not expression or expression.startswith("-"):
                raise WorkspaceError("pytest -k requires a selection expression")
            checked.extend((arg, expression))
        elif arg.startswith("-") or arg.startswith("@"):
            raise WorkspaceError(f"pytest extra_args option {arg!r} is not allowed")
        else:
            candidate = _file_path(root, arg)
            if not candidate.exists():
                raise WorkspaceError(f"pytest path {arg!r} does not exist in the workspace")
            checked.append(str(candidate))
    return checked
