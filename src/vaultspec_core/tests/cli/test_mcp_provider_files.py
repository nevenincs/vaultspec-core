"""End-to-end tests for provider-native MCP config files.

Antigravity (`agy`) discovers project-scoped MCP servers inside a workspace
plugin at ``.agents/plugins/vaultspec/mcp_config.json`` (paired with a
``plugin.json`` manifest marker) using the same ``{"mcpServers": {...}}``
schema as the shared workspace ``.mcp.json``, and global user-scope MCP servers
at ``~/.gemini/config/mcp_config.json``.
These tests run real install/sync/uninstall against a temporary workspace and
assert the provider plugin is written, mirrors the shared server set, tracks
ownership, and preserves user-added entries.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, cast

import pytest

from vaultspec_core.core.enums import InstallMode, McpScope
from vaultspec_core.core.mcps_ownership import ownership_path as host_ownership_path
from vaultspec_core.core.workspace_mode import WORKSPACE_FILENAME
from vaultspec_core.tests.cli.workspace_factory import WorkspaceFactory

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.unit]

# The exact MCP-server launch each mode must render into .mcp.json. Asserted
# whole (command plus full args list), never by substring, so a regression in
# either the command or a single arg is caught.
_DEPENDENCY_LAUNCH = {
    "command": "uv",
    "args": [
        "run",
        "--no-sync",
        "python",
        "-P",
        "-m",
        "vaultspec_core.mcp_server.app",
    ],
}
_TOOL_LAUNCH = {
    "command": "uvx",
    "args": [
        "--from",
        "vaultspec-core",
        "python",
        "-P",
        "-m",
        "vaultspec_core.mcp_server.app",
    ],
}


def _servers(path: Path) -> dict[str, object]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {}
    raw = cast("dict[str, object]", raw)
    servers = raw.get("mcpServers", {})
    if not isinstance(servers, dict):
        return {}
    return cast("dict[str, object]", servers)


def _write_dependency_pyproject(root: Path) -> None:
    """Give *root* a pyproject that declares vaultspec-core as a dependency.

    Dependency mode is only coherent when something can resolve the dependency,
    so an explicit ``--mode dependency`` install requires this to exist.
    """
    (root / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0"\ndependencies = ["vaultspec-core"]\n',
        encoding="utf-8",
    )


class TestMcpModeRendering:
    def test_dependency_mode_renders_uv_run_launch(self, tmp_path: Path) -> None:
        _write_dependency_pyproject(tmp_path)
        WorkspaceFactory(tmp_path).install("all", mode=InstallMode.DEPENDENCY)
        assert _servers(tmp_path / ".mcp.json")["vaultspec-core"] == _DEPENDENCY_LAUNCH

    def test_tool_mode_renders_uvx_launch(self, tmp_path: Path) -> None:
        WorkspaceFactory(tmp_path).install("all", mode=InstallMode.TOOL)
        assert _servers(tmp_path / ".mcp.json")["vaultspec-core"] == _TOOL_LAUNCH

    def test_provider_native_config_matches_mode(self, tmp_path: Path) -> None:
        """The provider-native MCP config renders the same mode as .mcp.json."""
        WorkspaceFactory(tmp_path).install("all", mode=InstallMode.TOOL)
        agy = tmp_path / ".agents" / "plugins" / "vaultspec" / "mcp_config.json"
        assert _servers(agy)["vaultspec-core"] == _TOOL_LAUNCH

    def test_absent_declaration_renders_dependency_on_sync(
        self, tmp_path: Path
    ) -> None:
        """The Q6 migration bridge: a workspace whose declaration is absent
        (provisioned before install-mode) must render the dependency launch on
        sync, never silently flip to the uvx tool form.
        """
        factory = WorkspaceFactory(tmp_path).install("all", mode=InstallMode.TOOL)
        assert _servers(tmp_path / ".mcp.json")["vaultspec-core"] == _TOOL_LAUNCH

        # Remove the committed declaration to mimic a legacy, pre-install-mode
        # workspace, then re-sync with --force so the managed entry is rewritten:
        # the render must fall back to the dependency launch.
        (tmp_path / ".vaultspec" / WORKSPACE_FILENAME).unlink()
        factory.sync("all", force=True)
        assert _servers(tmp_path / ".mcp.json")["vaultspec-core"] == _DEPENDENCY_LAUNCH


class TestAgyMcpConfig:
    @staticmethod
    def _agy_plugin_dir(root: Path) -> Path:
        return root / ".agents" / "plugins" / "vaultspec"

    def test_install_writes_agents_plugin_mcp_config_and_manifest(
        self, tmp_path: Path
    ) -> None:
        WorkspaceFactory(tmp_path).install("all")
        plugin_dir = self._agy_plugin_dir(tmp_path)
        agy = plugin_dir / "mcp_config.json"
        manifest = plugin_dir / "plugin.json"
        root = tmp_path / ".mcp.json"
        assert agy.exists(), (
            ".agents/plugins/vaultspec/mcp_config.json was not written for agy"
        )
        assert manifest.exists(), (
            ".agents/plugins/vaultspec/plugin.json was not written for agy"
        )
        assert json.loads(manifest.read_text(encoding="utf-8")) == {"name": "vaultspec"}
        # agy reads the same schema; the managed server set must match .mcp.json.
        assert _servers(agy) == _servers(root)
        assert "vaultspec-core" in _servers(agy)

    def test_uses_host_schema_and_external_ownership_sidecar(
        self, tmp_path: Path
    ) -> None:
        WorkspaceFactory(tmp_path).install("all")
        agy = self._agy_plugin_dir(tmp_path) / "mcp_config.json"
        raw = json.loads(agy.read_text(encoding="utf-8"))
        assert "mcpServers" in raw
        assert "_vaultspecManaged" not in raw
        ownership = json.loads(
            host_ownership_path(tmp_path, McpScope.PROJECT).read_text(encoding="utf-8")
        )
        target = agy.resolve()
        managed = ownership["targets"][f"antigravity:project:{target}"]["managed"]
        assert "vaultspec-core" in managed

    def test_not_written_when_antigravity_not_installed(self, tmp_path: Path) -> None:
        WorkspaceFactory(tmp_path).install("claude")
        assert not (self._agy_plugin_dir(tmp_path) / "mcp_config.json").exists()
        assert not (self._agy_plugin_dir(tmp_path) / "plugin.json").exists()

    def test_uninstall_removes_managed_entry_and_default_manifest(
        self, tmp_path: Path
    ) -> None:
        factory = WorkspaceFactory(tmp_path).install("all")
        plugin_dir = self._agy_plugin_dir(tmp_path)
        agy = plugin_dir / "mcp_config.json"
        assert "vaultspec-core" in _servers(agy)
        factory.uninstall("all")
        if agy.exists():
            assert "vaultspec-core" not in _servers(agy)
        assert not (plugin_dir / "plugin.json").exists()

    def test_sync_preserves_user_added_agy_server_and_custom_manifest(
        self, tmp_path: Path
    ) -> None:
        factory = WorkspaceFactory(tmp_path).install("all")
        plugin_dir = self._agy_plugin_dir(tmp_path)
        agy = plugin_dir / "mcp_config.json"
        manifest = plugin_dir / "plugin.json"
        raw = json.loads(agy.read_text(encoding="utf-8"))
        raw["mcpServers"]["user-server"] = {"command": "node", "args": ["x.js"]}
        agy.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        manifest.write_text(
            json.dumps({"name": "vaultspec", "author": "team"}, indent=2) + "\n",
            encoding="utf-8",
        )

        factory.sync("all")
        servers = _servers(agy)
        assert "user-server" in servers, "user-added agy MCP server was dropped"
        assert "vaultspec-core" in servers
        assert json.loads(manifest.read_text(encoding="utf-8")) == {
            "name": "vaultspec",
            "author": "team",
        }

    def test_sync_recreates_missing_plugin_manifest_when_config_unchanged(
        self, tmp_path: Path
    ) -> None:
        factory = WorkspaceFactory(tmp_path).install("all")
        manifest = self._agy_plugin_dir(tmp_path) / "plugin.json"
        manifest.unlink()
        assert not manifest.exists()

        factory.sync("antigravity")
        assert manifest.exists()
        assert json.loads(manifest.read_text(encoding="utf-8")) == {"name": "vaultspec"}

    def test_user_scope_targets_global_gemini_config_without_plugin_manifest(
        self, tmp_path: Path
    ) -> None:
        import os
        import subprocess
        import sys

        from vaultspec_core.core.enums import Tool
        from vaultspec_core.core.exceptions import VaultSpecError
        from vaultspec_core.core.mcps import resolve_mcp_targets

        user_home = tmp_path / "user-home"
        user_home.mkdir()
        WorkspaceFactory(tmp_path).install("antigravity")

        with pytest.raises(VaultSpecError, match="local MCP scope"):
            resolve_mcp_targets(
                Tool.ANTIGRAVITY, scope=McpScope.LOCAL, target_dir=tmp_path
            )

        env = os.environ.copy()
        env["HOME"] = str(user_home)
        env["USERPROFILE"] = str(user_home)
        script = (
            "from pathlib import Path\n"
            "from vaultspec_core.core.enums import McpScope, Tool\n"
            "from vaultspec_core.core.mcps import resolve_mcp_targets\n"
            "from vaultspec_core.testing.mcp_consent import approved_mcp_sync\n"
            f"root = Path({str(tmp_path)!r})\n"
            "targets = resolve_mcp_targets("
            "Tool.ANTIGRAVITY, scope=McpScope.USER, target_dir=root)\n"
            "assert len(targets) == 1\n"
            "print(targets[0].path)\n"
            "res = approved_mcp_sync("
            "provider=Tool.ANTIGRAVITY, scope=McpScope.USER, target_dir=root)\n"
            "assert res.added == 1, res\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        expected = user_home / ".gemini" / "config" / "mcp_config.json"
        assert completed.stdout.strip() == str(expected)
        assert expected.exists()
        assert "vaultspec-core" in _servers(expected)
        assert not (expected.parent / "plugin.json").exists()
