"""Bootstrap mode for repo_init (fr_khonliang-developer_e1666c62).

``bootstrap_repo(name=...)`` validates the name, refuses an existing repo
(use reconcile mode), creates it, then hands an audit-shaped result to
:func:`developer.repo_init_apply.apply_defaults`. ``options.apply=False``
(the default) only plans; nothing is created or written.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from developer.project_store import ProjectStore
from developer.repo_init_apply import ApplyOptions

DEFAULT_OWNER = "tolldog"
VISIBILITIES = ("public", "private", "internal")


def validate_name(name: str) -> str:
    """Return ``owner/name`` for ``name`` (``DEFAULT_OWNER/`` prefix optional).

    Raises :class:`developer.repo_init.RepoInitError` for an empty name, a
    name GitHub would reject, or an owner other than :data:`DEFAULT_OWNER`.
    """
    raise NotImplementedError


async def bootstrap_repo(
    *,
    name: str,
    github: Any,
    webhook_install: Callable[[str], Awaitable[dict]],
    projects: ProjectStore,
    options: ApplyOptions,
    visibility: str = "public",
    local_dir: str = "",
    clone: Optional[Callable[[str, Path], Awaitable[None]]] = None,
) -> dict[str, Any]:
    """Bootstrap mode; returns the apply report with ``mode="bootstrap"``.

    ``local_dir`` (optional, absolute, absent or empty dir) is where the new
    repo is cloned after creation and the path registered in the project
    store; without it ``project_registration`` reports ``skipped``.
    ``clone(clone_url, path)`` defaults to ``git clone``; tests inject it.
    """
    raise NotImplementedError
