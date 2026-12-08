import pytest

from src.llm import model_for


def test_ci_requires_explicit_model_for_every_role(monkeypatch):
    monkeypatch.setenv("DOGOOD_CI", "true")
    monkeypatch.delenv("DOGOOD_PRIMARY_MODEL", raising=False)

    with pytest.raises(RuntimeError, match="DOGOOD_PRIMARY_MODEL"):
        model_for("primary")


def test_ci_uses_explicit_claude_model_for_solver(monkeypatch):
    monkeypatch.setenv("DOGOOD_CI", "true")
    monkeypatch.setenv("DOGOOD_PRIMARY_MODEL", "claude-opus-4-6")

    assert model_for("primary") == "claude-opus-4-6"


def test_ci_rejects_machine_specific_antigravity_solver(monkeypatch):
    monkeypatch.setenv("DOGOOD_CI", "true")
    monkeypatch.setenv("DOGOOD_PRIMARY_MODEL", "agy:gemini-3.8-flash-high")

    with pytest.raises(RuntimeError, match="Claude Agent SDK"):
        model_for("primary")


def test_ci_does_not_require_file_editing_provider_for_reviewer(monkeypatch):
    monkeypatch.setenv("DOGOOD_CI", "true")
    monkeypatch.setenv("DOGOOD_REVIEWER_MODEL", "claude-opus-4-6")

    assert model_for("reviewer") == "claude-opus-4-6"
