"""Tests for developer.config — path resolution and forward-looking blocks."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from developer.config import (
    Config,
    ConfigError,
    REQUIRED_MODEL_KEYS,
)


# ---------------------------------------------------------------------------
# Path resolution (acceptance #3)
# ---------------------------------------------------------------------------


def test_load_resolves_relative_paths_against_config_dir(tmp_path, monkeypatch):
    """Acceptance #3: Config.load resolves paths against the config-file dir.

    Verified by loading from a non-cwd location.
    """
    cfg_dir = tmp_path / "subdir"
    cfg_dir.mkdir()
    cfg_path = cfg_dir / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "db_path": "data/developer.db",
                "workspace_root": "..",
                "prompts_dir": "prompts",
                "projects": {
                    "developer": {"repo": str(tmp_path), "specs_dir": "specs"}
                },
                "models": {k: "" for k in REQUIRED_MODEL_KEYS},
                "bus": {"url": "x", "enabled": False},
                "researcher_mcp": {
                    "transport": "stdio",
                    "command": "python",
                    "args": [],
                },
            }
        )
    )

    # Change cwd somewhere unrelated to prove paths don't resolve against cwd.
    monkeypatch.chdir(tmp_path.parent)

    config = Config.load(cfg_path)

    assert config.db_path == cfg_dir / "data" / "developer.db"
    assert config.db_path.is_absolute()
    assert config.workspace_root == tmp_path.resolve()
    assert config.prompts_dir == cfg_dir / "prompts"
    # Resolved values are written back into the raw dict.
    assert config.raw["db_path"] == str(cfg_dir / "data" / "developer.db")
    assert config.raw["prompts_dir"] == str(cfg_dir / "prompts")


def test_workspace_config_defaults(temp_config_file):
    config = Config.load(temp_config_file())
    assert config.host_workspace_root == (Path.home() / ".local/share/khonliang/workspaces").resolve()
    assert config.workspace_checks == {
        "pytest": ("{workspace_python}", "-m", "pytest", "-q"),
        "act": ("act-pretest", "-j", "test"),
    }
    assert config.workspace_check_timeout_s == 900


def test_default_ruff_ignores_relative_and_workspace_path_entries(temp_config_file, tmp_path, monkeypatch):
    workspace = tmp_path / "workspaces"
    outside = tmp_path / "bin"
    for directory in (workspace / "bin", outside):
        directory.mkdir(parents=True)
        executable = directory / "ruff"
        executable.write_text("#!/bin/sh\n")
        executable.chmod(0o755)
    monkeypatch.setenv("PATH", f".:{workspace / 'bin'}:{outside}")
    config = Config.load(temp_config_file({"host_workspace_root": str(workspace)}))
    assert config.workspace_commands["ruff_check"][0] == str(outside / "ruff")
    assert config.workspace_commands["ruff_format_check"][0] == str(outside / "ruff")


def test_legacy_workspace_catalog_selects_none_only_without_socket(temp_config_file):
    overrides = {"workspace_checks": {"pytest": ["pytest", "-q"]}}
    assert Config.load(temp_config_file(overrides)).check_backend == "none"
    overrides["sandbox_socket"] = "/run/sandbox.sock"
    assert Config.load(temp_config_file(overrides)).check_backend is None


@pytest.mark.parametrize(("overrides", "key"), [
    ({"host_workspace_root": "../workspaces"}, "host_workspace_root"),
    ({"workspace_checks": {"lint": "echo not-an-argv"}}, "workspace_checks"),
    ({"workspace_checks": {"lint": ["./workspace-script"]}}, "workspace_checks"),
    ({"workspace_check_timeout_s": True}, "workspace_check_timeout_s"),
    ({"workspace_commands": {"lint": ["./workspace-script"]}}, "workspace_commands"),
    ({"workspace_commands_enabled": "false"}, "workspace_commands_enabled"),
    ({"workspace_checks_enabled": 1}, "workspace_checks_enabled"),
    ({"sandbox_socket": "sandbox.sock"}, "sandbox_socket"),
    ({"workspace_commands": {"lint": ["ruff", "check"]}}, "workspace_commands"),
    ({"check_backend": "bogus"}, "check_backend"),
    ({"check_backend": "systemd"}, "sandbox_socket"),
    ({"check_backend": "none", "sandbox_socket": "/run/sandbox.sock"}, "sandbox_socket"),
])
def test_invalid_workspace_config_is_rejected(temp_config_file, overrides, key):
    with pytest.raises(ConfigError, match=key):
        Config.load(temp_config_file(overrides))


def test_load_creates_db_parent_directory(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "db_path": "deep/nested/data/developer.db",
                "workspace_root": str(tmp_path),
                "prompts_dir": "prompts",
                "projects": {},
                "models": {k: "" for k in REQUIRED_MODEL_KEYS},
                "bus": {"url": "x", "enabled": False},
                "researcher_mcp": {
                    "transport": "stdio",
                    "command": "python",
                    "args": [],
                },
            }
        )
    )
    Config.load(cfg_path)
    assert (tmp_path / "deep" / "nested" / "data").is_dir()


# ---------------------------------------------------------------------------
# Forward-looking block validation
# ---------------------------------------------------------------------------


def test_load_requires_models_block(temp_config_file):
    cfg = temp_config_file({"models": None})
    with pytest.raises(ConfigError, match="models"):
        Config.load(cfg)


def test_load_requires_all_model_keys(tmp_path):
    """Models block must have ALL required keys, not just some."""
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "db_path": "data/developer.db",
                "workspace_root": str(tmp_path),
                "prompts_dir": "prompts",
                "projects": {},
                "models": {"summarizer": ""},  # missing the other 5 keys
                "bus": {"url": "x", "enabled": False},
                "researcher_mcp": {
                    "transport": "stdio",
                    "command": "python",
                    "args": [],
                },
            }
        )
    )
    with pytest.raises(ConfigError, match="missing required keys"):
        Config.load(cfg)


def test_load_accepts_empty_model_values(temp_config_file):
    """Empty strings are valid — MS-01 doesn't construct a ModelPool."""
    cfg = temp_config_file({"models": {k: "" for k in REQUIRED_MODEL_KEYS}})
    config = Config.load(cfg)
    for k in REQUIRED_MODEL_KEYS:
        assert getattr(config.models, k) == ""


def test_load_requires_bus_block(temp_config_file):
    cfg = temp_config_file({"bus": None})
    with pytest.raises(ConfigError, match="bus"):
        Config.load(cfg)


def test_load_accepts_bus_enabled_true(temp_config_file):
    """bus.enabled=True is now valid — the bus URL is used for ResearcherClient."""
    cfg = temp_config_file({"bus": {"url": "http://x", "enabled": True}})
    config = Config.load(cfg)
    assert config.bus.enabled is True
    assert config.bus.url == "http://x"


def test_load_requires_researcher_mcp_block(temp_config_file):
    cfg = temp_config_file({"researcher_mcp": None})
    with pytest.raises(ConfigError, match="researcher_mcp"):
        Config.load(cfg)


def test_load_requires_command_for_stdio_transport(temp_config_file):
    cfg = temp_config_file(
        {"researcher_mcp": {"transport": "stdio", "command": "", "args": []}}
    )
    with pytest.raises(ConfigError, match="command.*stdio"):
        Config.load(cfg)


def test_load_requires_url_for_http_transport(temp_config_file):
    cfg = temp_config_file(
        {"researcher_mcp": {"transport": "http", "url": "", "timeout": 30}}
    )
    with pytest.raises(ConfigError, match="url.*http"):
        Config.load(cfg)


def test_load_rejects_unknown_transport(temp_config_file):
    cfg = temp_config_file(
        {"researcher_mcp": {"transport": "carrier_pigeon", "command": "x", "args": []}}
    )
    with pytest.raises(ConfigError, match="transport"):
        Config.load(cfg)


def test_load_example_config_file():
    """The committed config.example.yaml must always parse cleanly.

    The real ``config.yaml`` is git-ignored (machine-specific paths), so
    fresh clones only have ``config.example.yaml``. This test verifies
    the example template stays valid against the schema as it evolves.
    """
    example = Path(__file__).resolve().parent.parent / "config.example.yaml"
    config = Config.load(example)
    assert config.bus.enabled is False
    assert config.researcher_mcp.transport == "stdio"
    assert "developer" in config.projects
    assert "reviewer" in config.projects


def test_load_rejects_non_mapping_yaml(tmp_path):
    """YAML can hold a list/scalar at top level — must raise ConfigError, not AttributeError."""
    cfg = tmp_path / "config.yaml"
    cfg.write_text("- just a list\n- of items\n")
    with pytest.raises(ConfigError, match="mapping at the top level"):
        Config.load(cfg)


def test_load_rejects_scalar_yaml(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("just a string\n")
    with pytest.raises(ConfigError, match="mapping at the top level"):
        Config.load(cfg)
