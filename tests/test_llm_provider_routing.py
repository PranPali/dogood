"""Tests for cloud/local model invocation routing."""

from src import llm


def test_local_claude_text_role_uses_claude_cli(monkeypatch):
    calls = []

    class Result:
        returncode = 0
        stdout = "local response"
        stderr = ""

    def fake_run(command, **kwargs):
        calls.append(command)
        return Result()

    monkeypatch.setenv("DOGOOD_CI", "false")
    monkeypatch.setenv("DOGOOD_SCOUT_MODEL", "claude-fable-5-1")
    monkeypatch.setattr(llm.subprocess, "run", fake_run)
    monkeypatch.setattr(
        llm, "anthropic_generate",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("API path used locally")),
    )

    assert llm.complete("scout", "prompt") == "local response"
    assert calls[0][0] == "claude"
    assert "claude-fable-5-1" in calls[0]


def test_ci_claude_text_role_uses_messages_api(monkeypatch):
    monkeypatch.setenv("DOGOOD_CI", "true")
    monkeypatch.setenv("DOGOOD_SCOUT_MODEL", "claude-opus-4-6")
    monkeypatch.setattr(
        llm, "anthropic_generate",
        lambda model, prompt, system, timeout: f"{model}: {prompt}",
    )
    monkeypatch.setattr(
        llm.subprocess, "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("CLI path used in CI")),
    )

    assert llm.complete("scout", "hello") == "claude-opus-4-6: hello"
