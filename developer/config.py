"""Configuration loader for the developer runtime.

Mirrors khonliang-researcher's config-loading pattern (load YAML, resolve
relative paths against the config-file directory, write resolved values
back) and adds typed dataclass wrappers for the structured blocks.

Validates ``models``, ``bus`` and ``researcher_mcp`` config blocks.
The bus URL is used by :class:`~developer.researcher_client.ResearcherClient`
for researcher evidence/context calls; FR ownership lives in developer.
"""

from __future__ import annotations

import logging
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


logger = logging.getLogger(__name__)


class ConfigError(ValueError):
    """Raised when the developer config file is structurally invalid."""


DEFAULT_WORKSPACE_CHECK_TIMEOUT_S = 900
DEFAULT_TRUSTED_EXEC_DIRS = (Path("/usr/local/bin"), Path("/usr/bin"), Path("/bin"))


def _default_host_workspace_root() -> Path:
    return Path.home() / ".local/share/khonliang/workspaces"


def _default_workspace_checks() -> dict[str, tuple[str, ...]]:
    return {
        "pytest": ("{workspace_python}", "-m", "pytest", "-q"),
        "act": ("act-pretest", "-j", "test"),
    }


def trusted_executable(executable: Path, directories: tuple[Path, ...], workspace_root: Path) -> bool:
    if not executable.is_absolute() or executable.is_relative_to(workspace_root):
        return False
    try:
        resolved = executable.resolve()
    except (OSError, RuntimeError):
        return False
    return not resolved.is_relative_to(workspace_root) and any(
        resolved.is_relative_to(directory) for directory in directories
    )


def _default_workspace_commands(
    root: Path | None = None, directories: tuple[Path, ...] = DEFAULT_TRUSTED_EXEC_DIRS,
) -> dict[str, tuple[str, ...]]:
    root = root if root is not None else _default_host_workspace_root()

    def lookup(name: str) -> str:
        for directory in directories:
            candidate = shutil.which(name, path=str(directory))
            if candidate and trusted_executable(Path(candidate), directories, root):
                return candidate
        fallback = Path("/usr/bin") if Path("/usr/bin") in directories else directories[0]
        return str(fallback / name)

    git, ruff, python = lookup("git"), lookup("ruff"), lookup("python3")
    return {
        "git_status": (git, "status", "--short", "--branch"),
        "git_diff": (git, "diff"),
        "git_log": (git, "log", "--oneline"),
        "git_show": (git, "show"),
        "ruff_check": (ruff, "check", "--isolated", "--no-cache"),
        "ruff_format_check": (ruff, "format", "--check", "--isolated", "--no-cache"),
        "compileall": (python, "-I", "-m", "compileall", "-q"),
    }


REQUIRED_MODEL_KEYS = (
    "summarizer",
    "extractor",
    "assessor",
    "idea_parser",
    "embedder",
    "reviewer",
)


@dataclass
class ProjectConfig:
    """A project that the developer MCP server manages."""

    name: str
    repo: Path
    specs_dir: str = "specs"

    @property
    def specs_root(self) -> Path:
        return self.repo / self.specs_dir


@dataclass
class ModelsConfig:
    """Model assignments used by evaluation and review workflows."""

    summarizer: str = ""
    extractor: str = ""
    assessor: str = ""
    idea_parser: str = ""
    embedder: str = ""
    reviewer: str = ""


@dataclass
class BusConfig:
    """khonliang-bus connection settings."""

    url: str = "http://localhost:8787"
    enabled: bool = False


@dataclass
class ResearcherMCPConfig:
    """How to reach researcher for evidence/context calls."""

    transport: str = "stdio"  # stdio | http
    command: str = ""
    args: list[str] = field(default_factory=list)
    url: str = ""
    timeout: int = 30


@dataclass
class Config:
    """Top-level developer config.

    Construct via :meth:`Config.load`. All path fields are absolute after
    loading. Relative paths are resolved against the config-file's directory
    except for ``host_workspace_root``, ``sandbox_socket``, and
    ``trusted_exec_dirs``, which must be absolute when specified.
    """

    config_path: Path
    db_path: Path
    catalog_db_path: Path
    workspace_root: Path
    prompts_dir: Path
    projects: dict[str, ProjectConfig]
    models: ModelsConfig
    bus: BusConfig
    researcher_mcp: ResearcherMCPConfig
    raw: dict[str, Any]  # original (resolved) dict — preserved for downstream consumers
    host_workspace_root: Path = field(default_factory=_default_host_workspace_root)
    workspace_checks: dict[str, tuple[str, ...]] = field(default_factory=_default_workspace_checks)
    workspace_check_timeout_s: int = DEFAULT_WORKSPACE_CHECK_TIMEOUT_S
    workspace_commands: dict[str, tuple[str, ...]] = field(default_factory=_default_workspace_commands)
    trusted_exec_dirs: tuple[Path, ...] = DEFAULT_TRUSTED_EXEC_DIRS
    unavailable_workspace_commands: dict[str, str] = field(default_factory=dict)
    workspace_commands_enabled: bool = True
    workspace_checks_enabled: bool = True
    sandbox_socket: Path | None = None
    check_backend: str | None = None

    @classmethod
    def load(cls, path: str | Path) -> "Config":
        """Load and validate a developer config file.

        Resolves relative paths against ``Path(path).resolve().parent`` and
        rewrites the in-memory dict so any downstream consumer that reads
        ``raw[...]`` sees absolute paths.
        """
        config_path = Path(path).resolve()
        if not config_path.exists():
            raise ConfigError(f"config file not found: {config_path}")

        with open(config_path) as f:
            data: Any = yaml.safe_load(f) or {}

        # YAML can legally hold a top-level list, scalar, or null. Reject
        # anything that is not a mapping with a clean ConfigError instead
        # of letting ``data.get(...)`` raise AttributeError further down.
        if not isinstance(data, dict):
            raise ConfigError(
                f"config file {config_path} must contain a YAML mapping at "
                f"the top level (got {type(data).__name__})"
            )

        config_dir = config_path.parent

        # --- path resolution -------------------------------------------------
        db_path = _resolve_path(data, "db_path", "data/developer.db", config_dir)
        # SelfCatalog sidecar (fr_developer_cadd38f3): a deliberately
        # SEPARATE sqlite file from db_path, never sharing a handle with
        # KnowledgeStore/TripleStore/DigestStore. Default derived from
        # db_path's own directory so a fresh checkout gets a sensible
        # location without extra config.
        catalog_db_path = _resolve_path(
            data,
            "catalog_db_path",
            str(Path(db_path).parent / "developer_catalog.db"),
            config_dir,
        )
        workspace_root = _resolve_path(data, "workspace_root", str(config_dir.parent), config_dir)
        raw_host_root = data.get("host_workspace_root", str(_default_host_workspace_root()))
        if (not isinstance(raw_host_root, str) or "\0" in raw_host_root
                or not Path(raw_host_root).is_absolute()):
            raise ConfigError("'host_workspace_root' must be an absolute path")
        host_workspace_root = Path(raw_host_root).resolve()
        data["host_workspace_root"] = str(host_workspace_root)
        workspace_checks = (
            _parse_workspace_catalog(data, "workspace_checks")
            if "workspace_checks" in data else _default_workspace_checks()
        )
        trusted_exec_dirs = _parse_trusted_exec_dirs(data, host_workspace_root)
        explicit_catalog = "workspace_commands" in data
        workspace_commands = (
            _parse_workspace_catalog(data, "workspace_commands") if explicit_catalog
            else _default_workspace_commands(host_workspace_root, trusted_exec_dirs)
        )
        workspace_commands_enabled = _parse_enabled(data, "workspace_commands_enabled")
        unavailable_workspace_commands = {}
        for name, argv in tuple(workspace_commands.items()):
            trusted = trusted_executable(Path(argv[0]), trusted_exec_dirs, host_workspace_root)
            if not trusted and explicit_catalog:
                raise ConfigError(
                    f"workspace_commands[{name!r}] executable must be absolute and resolve under trusted_exec_dirs"
                )
            if trusted and shutil.which(argv[0]) is not None:
                continue
            detail = "not found" if trusted else "does not resolve under trusted_exec_dirs"
            error = f"command {name!r} unavailable: {argv[0]} {detail}"
            logger.warning("%s", error)
            unavailable_workspace_commands[name] = error
            del workspace_commands[name]
        workspace_checks_enabled = _parse_enabled(data, "workspace_checks_enabled")
        sandbox_socket = data.get("sandbox_socket")
        if sandbox_socket is not None and (
            not isinstance(sandbox_socket, str) or "\0" in sandbox_socket
            or not Path(sandbox_socket).is_absolute()
        ):
            raise ConfigError("'sandbox_socket' must be an absolute path or null")
        check_backend = data.get("check_backend")
        if "check_backend" in data and check_backend not in ("systemd", "none"):
            raise ConfigError("'check_backend' must be 'systemd' or 'none'")
        if check_backend == "systemd" and sandbox_socket is None:
            raise ConfigError("'sandbox_socket' is required for check_backend=systemd")
        if check_backend == "none" and sandbox_socket is not None:
            raise ConfigError("'sandbox_socket' is forbidden for check_backend=none")
        if check_backend is None and "sandbox_socket" not in data and "workspace_checks" in data:
            check_backend = "none"
        workspace_check_timeout_s = data.get(
            "workspace_check_timeout_s", DEFAULT_WORKSPACE_CHECK_TIMEOUT_S
        )
        if type(workspace_check_timeout_s) is not int or workspace_check_timeout_s <= 0:
            raise ConfigError("'workspace_check_timeout_s' must be a positive integer")
        prompts_dir = _resolve_path(data, "prompts_dir", "prompts", config_dir)

        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        Path(catalog_db_path).parent.mkdir(parents=True, exist_ok=True)

        # --- projects --------------------------------------------------------
        projects_raw = data.get("projects") or {}
        if not isinstance(projects_raw, dict):
            raise ConfigError("'projects' must be a mapping of project_name -> { repo, specs_dir }")
        projects: dict[str, ProjectConfig] = {}
        for name, body in projects_raw.items():
            if not isinstance(body, dict) or "repo" not in body:
                raise ConfigError(f"projects[{name!r}] must have a 'repo' field")
            repo = Path(body["repo"])
            if not repo.is_absolute():
                repo = (config_dir / repo).resolve()
            if not repo.exists() or not repo.is_dir():
                # Warn-don't-error per milestone Task 2: missing repo doesn't
                # block server startup, only ``list_specs`` for that project.
                logger.warning(
                    "projects[%r].repo does not exist: %s — list_specs(%r) "
                    "will return an empty list until the path is created.",
                    name,
                    repo,
                    name,
                )
            projects[name] = ProjectConfig(
                name=name,
                repo=repo,
                specs_dir=body.get("specs_dir", "specs"),
            )

        # --- integration blocks --------------------------------------------
        models = _parse_models(data.get("models"))
        bus = _parse_bus(data.get("bus"))
        researcher_mcp = _parse_researcher_mcp(data.get("researcher_mcp"))

        return cls(
            config_path=config_path,
            db_path=Path(db_path),
            catalog_db_path=Path(catalog_db_path),
            workspace_root=Path(workspace_root),
            host_workspace_root=host_workspace_root,
            workspace_checks=workspace_checks,
            workspace_check_timeout_s=workspace_check_timeout_s,
            workspace_commands=workspace_commands,
            trusted_exec_dirs=trusted_exec_dirs,
            unavailable_workspace_commands=unavailable_workspace_commands,
            workspace_commands_enabled=workspace_commands_enabled,
            workspace_checks_enabled=workspace_checks_enabled,
            sandbox_socket=Path(sandbox_socket) if sandbox_socket is not None else None,
            check_backend=check_backend,
            prompts_dir=Path(prompts_dir),
            projects=projects,
            models=models,
            bus=bus,
            researcher_mcp=researcher_mcp,
            raw=data,
        )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _resolve_path(
    data: dict[str, Any], key: str, default: str, config_dir: Path
) -> str:
    """Resolve ``data[key]`` against ``config_dir`` if relative; rewrite in-place."""
    raw = data.get(key, default)
    p = Path(raw)
    if not p.is_absolute():
        p = (config_dir / p).resolve()
    data[key] = str(p)
    return str(p)


def _parse_enabled(data: dict[str, Any], key: str) -> bool:
    enabled = data.get(key, True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{key!r} must be a boolean")
    return enabled


def _parse_trusted_exec_dirs(data: dict[str, Any], workspace_root: Path) -> tuple[Path, ...]:
    raw = data.get("trusted_exec_dirs", [str(path) for path in DEFAULT_TRUSTED_EXEC_DIRS])
    if not isinstance(raw, list) or not raw or any(
        not isinstance(path, str) or "\0" in path or not Path(path).is_absolute() for path in raw
    ):
        raise ConfigError("'trusted_exec_dirs' must be a non-empty list of absolute directories")
    try:
        directories = tuple(dict.fromkeys(Path(path).resolve() for path in raw))
    except (OSError, RuntimeError) as exc:
        raise ConfigError("could not resolve 'trusted_exec_dirs'") from exc
    if any(path == path.parent or path.is_relative_to(workspace_root) for path in directories):
        raise ConfigError("'trusted_exec_dirs' cannot include the filesystem root or a workspace directory")
    data["trusted_exec_dirs"] = [str(path) for path in directories]
    return directories


def _parse_workspace_catalog(data: dict[str, Any], key: str) -> dict[str, tuple[str, ...]]:
    block = data[key]
    if not isinstance(block, dict):
        raise ConfigError(f"{key!r} must map names to command argument lists")
    checks = {}
    for name, argv in block.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
            raise ConfigError(f"{key!r} names must be lowercase identifiers")
        if not isinstance(argv, list) or not argv or any(
            not isinstance(arg, str) or not arg or "\0" in arg for arg in argv
        ):
            raise ConfigError(f"{key}[{name!r}] must be a non-empty list of strings")
        executable = Path(argv[0])
        if not (executable.is_absolute() or "/" not in argv[0]):
            raise ConfigError(f"{key}[{name!r}] executable must be absolute or on PATH")
        checks[name] = tuple(argv)
    return checks


def _parse_models(block: Any) -> ModelsConfig:
    if block is None:
        raise ConfigError(
            "missing 'models' block — developer requires the block to exist "
            f"with keys {REQUIRED_MODEL_KEYS} (values may be empty strings)"
        )
    if not isinstance(block, dict):
        raise ConfigError("'models' must be a mapping")
    missing = [k for k in REQUIRED_MODEL_KEYS if k not in block]
    if missing:
        raise ConfigError(
            f"'models' block missing required keys: {missing}. "
            f"All of {REQUIRED_MODEL_KEYS} must be present (values may be empty)."
        )
    return ModelsConfig(**{k: str(block.get(k, "")) for k in REQUIRED_MODEL_KEYS})


def _parse_bus(block: Any) -> BusConfig:
    if block is None:
        raise ConfigError(
            "missing 'bus' block — requires {url, enabled} to exist"
        )
    if not isinstance(block, dict):
        raise ConfigError("'bus' must be a mapping")
    if "url" not in block or "enabled" not in block:
        raise ConfigError("'bus' block requires both 'url' and 'enabled' keys")
    enabled = bool(block["enabled"])
    return BusConfig(url=str(block["url"]), enabled=enabled)


def _parse_researcher_mcp(block: Any) -> ResearcherMCPConfig:
    if block is None:
        raise ConfigError(
            "missing 'researcher_mcp' block — developer still needs "
            "researcher connection settings for evidence/context calls"
        )
    if not isinstance(block, dict):
        raise ConfigError("'researcher_mcp' must be a mapping")
    transport = str(block.get("transport", "stdio"))
    if transport not in ("stdio", "http"):
        raise ConfigError(
            f"'researcher_mcp.transport' must be 'stdio' or 'http', got {transport!r}"
        )
    if transport == "stdio":
        if not block.get("command"):
            raise ConfigError(
                "'researcher_mcp.command' is required when transport=stdio"
            )
    else:  # http
        if not block.get("url"):
            raise ConfigError(
                "'researcher_mcp.url' is required when transport=http"
            )
    return ResearcherMCPConfig(
        transport=transport,
        command=str(block.get("command", "")),
        args=list(block.get("args", []) or []),
        url=str(block.get("url", "")),
        timeout=int(block.get("timeout", 30)),
    )
