from src.ci_pipeline import _bound_groq_task, _compact_agent_history


def test_bound_groq_task_keeps_prompt_within_budget_and_preserves_tail():
    task = "A" * 12000 + "\\nFINAL SAFETY REQUIREMENT"
    bounded = _bound_groq_task(task, max_chars=9000)

    assert len(bounded) <= 9000
    assert bounded.startswith("A")
    assert bounded.endswith("\\nFINAL SAFETY REQUIREMENT")
    assert "task context truncated" in bounded


def test_compact_agent_history_preserves_task_and_bounds_tool_history():
    messages = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "original task"},
        {"role": "assistant", "tool_calls": [
            {"function": {"name": "read_file"}}
        ]},
        {"role": "tool", "name": "read_file", "content": "x" * 10000},
        {"role": "assistant", "content": "next step"},
    ]

    compacted = _compact_agent_history(messages, max_chars=1200)

    assert len(compacted) == 3
    assert compacted[0] == messages[0]
    assert compacted[1] == messages[1]
    assert "read_file" in compacted[2]["content"]
    assert len(compacted[2]["content"]) < 1300
    assert "tool_calls" not in compacted[2]
