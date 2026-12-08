from src.solver import _agent_tool_policy


def test_ci_agent_has_no_shell_or_network_tools():
    policy = _agent_tool_policy(True)

    assert policy["permission_mode"] == "dontAsk"
    assert "Bash" not in policy["allowed_tools"]
    assert "Bash" in policy["disallowed_tools"]
    assert "WebFetch" in policy["disallowed_tools"]
    assert "WebSearch" in policy["disallowed_tools"]
    assert "Task" in policy["disallowed_tools"]
    assert {"Read", "Write", "Edit", "Glob", "Grep"} == set(policy["allowed_tools"])


def test_local_agent_keeps_existing_tool_policy():
    policy = _agent_tool_policy(False)

    assert policy["permission_mode"] == "bypassPermissions"
    assert "Bash" in policy["allowed_tools"]


def test_ci_sandbox_flag_cannot_bypass_fail_closed_guard(monkeypatch):
    from src.solver import _require_ci_sandbox
    import pytest

    monkeypatch.setenv("DOGOOD_CI", "true")
    monkeypatch.setenv("DOGOOD_AGENT_SANDBOXED", "true")

    with pytest.raises(RuntimeError, match="disabled in CI"):
        _require_ci_sandbox("Autonomous fixing")


def test_local_mode_does_not_require_ci_sandbox(monkeypatch):
    from src.solver import _require_ci_sandbox

    monkeypatch.delenv("DOGOOD_CI", raising=False)
    monkeypatch.setenv("DOGOOD_AGENT_SANDBOXED", "false")
    _require_ci_sandbox("Autonomous fixing")
