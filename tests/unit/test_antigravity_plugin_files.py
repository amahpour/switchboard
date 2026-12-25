"""Antigravity's plugin as files (DESIGN.md §49.20, #1246): the hooks it registers, its MCP entry and its
manifest, held to what the script and the broker expect."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_the_plugin_registers_what_the_script_reports_and_waits_within_agys_limits() -> None:
    """hooks.json is agy's native format: one named group, flat handlers for SessionStart, PreInvocation and
    Stop, a matcher group for PostToolUse; no PreToolUse (it could decide a permission, §11) and no
    PostInvocation. The Stop hook gets longer than the script waits; the script listens for 10 continues,
    as agy
    takes. mcp_config.json asks for the address and the token as variables and sends neither as anything
    else."""
    plugin = ROOT / "plugins" / "antigravity"
    group = json.loads((plugin / "hooks.json").read_text())
    assert set(group) == {"switchboard"}
    hooks = group["switchboard"]
    assert set(hooks) == {"SessionStart", "PreInvocation", "PostToolUse", "Stop"}
    assert "PreToolUse" not in hooks and "PostInvocation" not in hooks
    command = {"type": "command", "command": "exec python3 lib/hook.py"}
    for event in ("SessionStart", "PreInvocation"):
        assert hooks[event] == [{**command, "timeout": 5}], event
    assert hooks["Stop"] == [{**command, "timeout": 3660}]
    assert hooks["PostToolUse"] == [{"matcher": "*", "hooks": [{**command, "timeout": 5}]}]
    script = (plugin / "lib" / "hook.py").read_text()
    assert "WAIT_S = 3630" in script and "MAX_EXECUTIONS = 10" in script
    mcp = json.loads((plugin / "mcp_config.json").read_text())["mcpServers"]
    assert set(mcp) == {"switchboard"}
    entry = mcp["switchboard"]
    assert entry["url"] == "${SWITCHBOARD_URL}/mcp"
    assert entry["headers"] == {"Authorization": "Bearer ${SWITCHBOARD_AGENT_TOKEN}"}
    assert [v["name"] for v in entry["variables"]] == ["SWITCHBOARD_URL", "SWITCHBOARD_AGENT_TOKEN"]
    assert all({"name", "title", "description"} <= set(v) for v in entry["variables"])
    assert (
        "Settings" in entry["variables"][1]["description"]
        and "Agents" in entry["variables"][1]["description"]
    )
    assert not {"oauth", "tools"} & set(entry)
    manifest = json.loads((plugin / "plugin.json").read_text())
    assert manifest["name"] == "switchboard" and manifest["version"]
    assert {"description", "displayName", "author", "license", "repository"} <= set(manifest)
