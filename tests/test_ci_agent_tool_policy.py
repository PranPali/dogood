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
