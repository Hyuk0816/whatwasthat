import json


def test_agy_hook_script_created(tmp_path):
    from whatwasthat.cli.app import _install_agy_hook

    hooks_dir = tmp_path / "hooks"
    hooks_dir.mkdir()
    _install_agy_hook(hooks_dir)
    script = hooks_dir / "agy_ingest.sh"
    assert script.exists()
    content = script.read_text()
    assert ' enqueue "$TRANSCRIPT_PATH" --source agy' in content
    assert ' ingest "$TRANSCRIPT_PATH"' not in content
    assert ".conversationId // empty" in content
    assert ".transcriptPath // empty" in content
    assert "echo '{}'" in content


def test_agy_hooks_registered(tmp_path):
    from whatwasthat.cli.app import _register_agy_hook

    hooks_path = tmp_path / "hooks.json"
    assert _register_agy_hook(hooks_path) is True
    hooks_cfg = json.loads(hooks_path.read_text())
    assert "wwt-ingest" in hooks_cfg
    assert "Stop" in hooks_cfg["wwt-ingest"]
    stop_handlers = hooks_cfg["wwt-ingest"]["Stop"]
    assert isinstance(stop_handlers, list)
    assert stop_handlers[0]["command"] == "bash ~/.wwt/hooks/agy_ingest.sh"


def test_agy_hooks_idempotent_and_preserves_existing(tmp_path):
    from whatwasthat.cli.app import _register_agy_hook

    hooks_path = tmp_path / "hooks.json"
    hooks_path.write_text(json.dumps({
        "existing-hook": {"PreToolUse": [{"matcher": "*", "hooks": [{"command": "echo ok"}]}]},
    }))
    assert _register_agy_hook(hooks_path) is True
    assert _register_agy_hook(hooks_path) is False
    hooks_cfg = json.loads(hooks_path.read_text())
    assert "existing-hook" in hooks_cfg
    assert len(hooks_cfg["wwt-ingest"]["Stop"]) == 1


def test_agy_mcp_registered_and_idempotent(tmp_path):
    from whatwasthat.cli.app import _register_agy_mcp

    mcp_path = tmp_path / "mcp_config.json"
    mcp_path.write_text(json.dumps({"mcpServers": {"rea": {"command": "rea", "args": ["mcp"]}}}))
    assert _register_agy_mcp(mcp_path, "/usr/local/bin/wwt-mcp") is True
    assert _register_agy_mcp(mcp_path, "/usr/local/bin/wwt-mcp") is False
    cfg = json.loads(mcp_path.read_text())
    assert "rea" in cfg["mcpServers"]
    assert cfg["mcpServers"]["whatwasthat"] == {
        "command": "/usr/local/bin/wwt-mcp",
        "args": [],
    }
