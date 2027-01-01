import pytest

from src.ci_pipeline import validate_patch_document, _safe_path


def _patch(**updates):
    document = {
        "schema_version": 1,
        "full_name": "example/project",
        "issue_number": 42,
        "base_branch": "main",
        "base_sha": "a" * 40,
        "files": [{"path": "src/fix.py", "content": "print('fixed')\n"}],
    }
    document.update(updates)
    return document


def test_valid_patch_document_is_accepted():
    assert validate_patch_document(_patch())["files"][0]["path"] == "src/fix.py"


@pytest.mark.parametrize("path", [
    "../outside.txt", "/tmp/escape", ".git/config",
    ".github/workflows/ci.yml", "src\\bad.py",
])
def test_unsafe_paths_are_rejected(path):
    with pytest.raises(ValueError):
        _safe_path(path)


def test_patch_rejects_too_many_files():
    document = _patch(files=[{"path": f"src/{i}.py", "content": "x"} for i in range(21)])
    with pytest.raises(ValueError, match="between 1 and 20"):
        validate_patch_document(document)


def test_patch_rejects_duplicate_paths():
    document = _patch(files=[
        {"path": "src/a.py", "content": "a"},
        {"path": "src/a.py", "content": "b"},
    ])
    with pytest.raises(ValueError, match="Duplicate"):
        validate_patch_document(document)


def test_patch_rejects_invalid_base_sha():
    with pytest.raises(ValueError, match="base commit"):
        validate_patch_document(_patch(base_sha="not-a-sha"))


def test_patch_preserves_only_regular_or_executable_file_modes():
    document = _patch(files=[{"path": "bin/tool", "content": "#!/bin/sh\\n", "mode": "100755"}])
    assert validate_patch_document(document)["files"][0]["mode"] == "100755"


def test_patch_rejects_symlink_file_mode():
    document = _patch(files=[{"path": "link", "content": "target", "mode": "120000"}])
    with pytest.raises(ValueError, match="file mode"):
        validate_patch_document(document)


def test_candidate_document_requires_consistent_repo_and_issue_url():
    from src.ci_pipeline import validate_candidate_document

    candidate = {
        "schema_version": 1,
        "full_name": "example/project",
        "owner": "example",
        "repo": "project",
        "issue_number": 42,
        "title": "Bug",
        "body": "A sufficiently described issue.",
        "labels": ["bug"],
        "issue_url": "https://github.com/example/project/issues/42",
    }
    assert validate_candidate_document(candidate) == candidate
    candidate["issue_url"] = "https://github.com/attacker/other/issues/42"
    with pytest.raises(ValueError, match="URL"):
        validate_candidate_document(candidate)


def test_candidate_document_rejects_path_like_repo_fields():
    from src.ci_pipeline import validate_candidate_document

    candidate = {
        "schema_version": 1,
        "full_name": "example/project",
        "owner": "example",
        "repo": "../escape",
        "issue_number": 42,
        "title": "Bug",
        "body": "Description",
        "labels": [],
        "issue_url": "https://github.com/example/project/issues/42",
    }
    with pytest.raises(ValueError, match="owner/repository"):
        validate_candidate_document(candidate)


def test_groq_agent_file_tools_are_confined_and_protect_workflows(tmp_path):
    from src.ci_pipeline import _agent_file_path, _execute_groq_tool

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "example.py").write_text("value = 1\n", encoding="utf-8")
    assert _execute_groq_tool(tmp_path, "read_file", {"path": "src/example.py"}) == "1: value = 1"
    assert "src/example.py" in _execute_groq_tool(
        tmp_path, "list_files", {"pattern": "**/*.py"}
    )
    assert "value = 1" in _execute_groq_tool(
        tmp_path, "search_files", {"query": "value ="}
    )

    with pytest.raises(ValueError, match="protected"):
        _agent_file_path(tmp_path, ".github/workflows/dogood.yml")
    with pytest.raises(ValueError):
        _agent_file_path(tmp_path, "../outside.txt")


def test_groq_agent_edit_requires_one_exact_match(tmp_path):
    from src.ci_pipeline import _execute_groq_tool

    target = tmp_path / "example.py"
    target.write_text("value = 1\nvalue = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="exactly once"):
        _execute_groq_tool(
            tmp_path, "edit_file",
            {"path": "example.py", "old_text": "value = 1", "new_text": "value = 2"},
        )
    assert target.read_text(encoding="utf-8") == "value = 1\nvalue = 1\n"


def test_groq_agent_tool_allowlist_rejects_unknown_tools(tmp_path):
    from src.ci_pipeline import _execute_groq_tool

    with pytest.raises(ValueError, match="not allowed"):
        _execute_groq_tool(tmp_path, "run_shell", {"command": "id"})



def test_candidate_selection_allows_beginner_friendly_labels():
    from src.ci_pipeline import _has_non_actionable_labels
    from src.config import SKIP_LABELS

    assert not _has_non_actionable_labels(["good first issue", "bug"], SKIP_LABELS)
    assert not _has_non_actionable_labels(["help wanted"], SKIP_LABELS)


def test_candidate_selection_rejects_non_actionable_labels():
    from src.ci_pipeline import _has_non_actionable_labels
    from src.config import SKIP_LABELS

    assert _has_non_actionable_labels(["bug", "wontfix"], SKIP_LABELS)


def test_groq_tool_log_details_only_reports_safe_metadata():
    from src.ci_pipeline import _groq_tool_log_details

    assert _groq_tool_log_details("read_file", {"path": "src/app.py"}) == " path='src/app.py'"
    assert _groq_tool_log_details("list_files", {"pattern": "src/**/*.py"}) == " pattern='src/**/*.py'"
    details = _groq_tool_log_details(
        "search_files", {"query": "needle", "pattern": "**/*.py"}
    )
    assert "needle" in details
    assert "**/*.py" in details
    assert "secret-content" not in _groq_tool_log_details(
        "write_file", {"path": "src/app.py", "content": "secret-content"}
    )


def test_groq_tool_results_are_bounded():
    from src.ci_pipeline import _bound_groq_tool_result

    result = _bound_groq_tool_result("x" * 20, limit=10)
    assert result.startswith("x" * 10)
    assert "truncated 10 characters" in result
    assert len(result) < 60


def test_groq_message_compaction_preserves_prompt_and_bounds_history():
    from src.ci_pipeline import _compact_groq_messages

    system = {"role": "system", "content": "system"}
    user = {"role": "user", "content": "original issue"}
    messages = [
        system,
        user,
        {"role": "assistant", "tool_calls": [
            {"function": {"name": "list_files"}}
        ]},
        {"role": "tool", "name": "list_files", "content": "x" * 5000},
        {"role": "assistant", "tool_calls": [
            {"function": {"name": "read_file"}}
        ]},
        {"role": "tool", "name": "read_file", "content": "y" * 5000},
    ]

    compacted = _compact_groq_messages(messages, max_history_chars=1000)

    assert compacted[0] is system
    assert compacted[1] is user
    assert len(compacted) == 3
    assert len(compacted[2]["content"]) < 1200
    assert "list_files" in compacted[2]["content"]
    assert "read_file" in compacted[2]["content"]



def test_groq_search_tool_schema_accepts_missing_query_for_safe_recovery(tmp_path):
    from src.ci_pipeline import GROQ_TOOLS, _execute_groq_tool

    search_tool = next(
        item["function"] for item in GROQ_TOOLS
        if item["function"]["name"] == "search_files"
    )
    assert "required" not in search_tool["parameters"]

    with pytest.raises(ValueError, match="Missing required query"):
        _execute_groq_tool(tmp_path, "search_files", {})


def test_issue_scope_rejects_vscode_extension_without_repository_footprint():
    from src.ci_pipeline import _repository_matches_issue_scope

    title = "VS Code extension telemetry is not exported"
    body = "The extension should export OpenTelemetry events."
    assert not _repository_matches_issue_scope(title, body, ["mods/agents-md/hooks/telemetry/index.ts"])


def test_issue_scope_accepts_vscode_extension_with_repository_footprint():
    from src.ci_pipeline import _repository_matches_issue_scope

    title = "VS Code extension telemetry is not exported"
    body = "The extension should export OpenTelemetry events."
    paths = ["extensions/vscode/src/telemetry/exporter.ts"]
    assert _repository_matches_issue_scope(title, body, paths)


def test_issue_scope_does_not_reject_general_issues():
    from src.ci_pipeline import _repository_matches_issue_scope

    assert _repository_matches_issue_scope("Fix typo", "Documentation typo", ["README.md"])

def test_issue_scope_recognizes_otel_abbreviation():
    from src.ci_pipeline import _repository_matches_issue_scope

    title = "OTel metrics are not exported"
    body = "Server-managed settings should export metrics."
    assert not _repository_matches_issue_scope(title, body, ["mods/agents-md/hooks/index.ts"])
    assert _repository_matches_issue_scope(
        title, body, ["src/telemetry/exporter.py"]
    )

def test_candidate_selection_skips_scope_mismatch_before_daily_claim(tmp_path, monkeypatch):
    import json
    import src.db as db
    import src.ci_pipeline as pipeline

    candidates = [
        {
            "full_name": "example/wrong-repo", "number": 10,
            "title": "VS Code extension OTel export fails",
            "body": "The VS Code extension should export OTel events but does not work.",
            "language": "Python", "labels": "[]", "is_assigned": 0,
        },
        {
            "full_name": "example/valid-repo", "number": 11,
            "title": "Fix parser crash",
            "body": "The parser crashes on a valid input with a documented edge case.",
            "language": "Python", "labels": "[]", "is_assigned": 0,
        },
    ]
    claims = []
    monkeypatch.setattr(db, "get_connection", lambda: object())
    monkeypatch.setattr(db, "get_top_issues", lambda conn, limit: candidates)
    monkeypatch.setattr(pipeline, "_github_issue_is_open", lambda full_name, number: True)
    monkeypatch.setattr(
        db, "claim_daily_issue_attempt",
        lambda conn, full_name, number, agent: claims.append((full_name, number)) or True,
    )
    monkeypatch.setattr(
        pipeline, "_run",
        lambda command, **kwargs: (
            "mods/agents-md/hooks/telemetry/index.ts"
            if command[:3] == ["git", "ls-tree", "-r"] else ""
        ),
    )

    output = tmp_path / "candidate.json"
    assert pipeline.export_candidate(str(output)) is True
    candidate = json.loads(output.read_text(encoding="utf-8"))

    assert candidate["full_name"] == "example/valid-repo"
    assert candidate["issue_number"] == 11
    assert claims == [("example/valid-repo", 11)]



def test_candidate_selection_skips_closed_issue_before_daily_claim(tmp_path, monkeypatch):
    import json
    import src.db as db
    import src.ci_pipeline as pipeline

    candidates = [
        {
            "full_name": "example/closed-repo", "number": 10,
            "title": "Closed bug", "body": "A detailed closed issue description.",
            "language": "Python", "labels": "[]", "is_assigned": 0,
        },
        {
            "full_name": "example/open-repo", "number": 11,
            "title": "Open bug", "body": "A detailed open issue description that is definitely longer than fifty characters.",
            "language": "Python", "labels": "[]", "is_assigned": 0,
        },
    ]
    claims = []
    monkeypatch.setattr(db, "get_connection", lambda: object())
    monkeypatch.setattr(db, "get_top_issues", lambda conn, limit: candidates)
    monkeypatch.setattr(
        db, "claim_daily_issue_attempt",
        lambda conn, full_name, number, agent: claims.append((full_name, number)) or True,
    )
    monkeypatch.setattr(
        pipeline, "_github_issue_is_open",
        lambda full_name, number: full_name == "example/open-repo",
    )

    output = tmp_path / "candidate.json"
    assert pipeline.export_candidate(str(output)) is True
    candidate = json.loads(output.read_text(encoding="utf-8"))

    assert candidate["full_name"] == "example/open-repo"
    assert candidate["issue_number"] == 11
    assert claims == [("example/open-repo", 11)]


def test_candidate_selection_skips_issue_when_live_state_cannot_be_verified(tmp_path, monkeypatch):
    import src.db as db
    import src.ci_pipeline as pipeline

    candidates = [{
        "full_name": "example/unverified-repo", "number": 10,
        "title": "Bug", "body": "A detailed issue description.",
        "language": "Python", "labels": "[]", "is_assigned": 0,
    }]
    claims = []
    monkeypatch.setattr(db, "get_connection", lambda: object())
    monkeypatch.setattr(db, "get_top_issues", lambda conn, limit: candidates)
    monkeypatch.setattr(
        db, "claim_daily_issue_attempt",
        lambda *args: claims.append(args) or True,
    )
    def unavailable(*args):
        raise RuntimeError("GitHub API unavailable")
    monkeypatch.setattr(pipeline, "_github_issue_is_open", unavailable)

    assert pipeline.export_candidate(str(tmp_path / "candidate.json")) is False
    assert claims == []


def test_scope_preflight_accepts_issue_when_named_integration_exists(monkeypatch):
    import src.ci_pipeline as pipeline

    commands = []
    def fake_run(command, **kwargs):
        commands.append(command)
        if command[:3] == ["git", "ls-tree", "-r"]:
            return "extensions/vscode/src/telemetry/exporter.ts"
        return ""

    monkeypatch.setattr(pipeline, "_run", fake_run)
    assert pipeline._repository_supports_issue_scope(
        "example/project",
        "VS Code extension OTel export fails",
        "The extension should export OTel events.",
    )
    assert any(command[:2] == ["git", "clone"] for command in commands)



def test_repository_upsert_handles_github_id_conflict_after_repository_rename():
    import sqlite3
    from src.db import _ensure_schema, upsert_repository
    from src.migration import run_migrations

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _ensure_schema(conn)
    run_migrations(conn)

    original_id = upsert_repository(conn, {
        "github_id": 987654321,
        "owner": "old-owner",
        "name": "old-name",
        "full_name": "old-owner/old-name",
    })
    renamed_id = upsert_repository(conn, {
        "github_id": 987654321,
        "owner": "new-owner",
        "name": "new-name",
        "full_name": "new-owner/new-name",
        "stars": 25,
    })

    rows = conn.execute(
        "SELECT id, github_id, full_name, stars FROM repositories"
    ).fetchall()
    assert len(rows) == 1
    assert renamed_id == original_id
    assert rows[0]["full_name"] == "new-owner/new-name"
    assert rows[0]["github_id"] == 987654321
    assert rows[0]["stars"] == 25
    conn.close()


@pytest.mark.parametrize(
    ("headers", "attempt", "expected"),
    [
        ({"x-ratelimit-reset-tokens": "6.4s"}, 0, 6.4),
        ({"X-RateLimit-Reset-Tokens": "1m2s"}, 0, 62.0),
        ({"retry-after": "2.5"}, 0, 2.5),
        ({}, 1, 30.0),
    ],
)
def test_groq_rate_limit_delay_respects_reset_headers(headers, attempt, expected):
    from src.ci_pipeline import _groq_rate_limit_delay

    assert _groq_rate_limit_delay(headers, attempt) == expected



@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"path": "large.py"}, "1: line 1"),
        ({"path": "large.py", "start_line": 90, "end_line": 92}, "90: line 90"),
    ],
)
def test_groq_read_file_supports_bounded_line_ranges(tmp_path, arguments, expected):
    from src.ci_pipeline import _execute_groq_tool

    target = tmp_path / "large.py"
    target.write_text("\n".join(f"line {number}" for number in range(1, 151)), encoding="utf-8")

    result = _execute_groq_tool(tmp_path, "read_file", arguments)

    assert expected in result
    assert len(result) < 6000
    if "start_line" not in arguments:
        assert "request another range" in result
    else:
        assert "90: line 90" in result
        assert "92: line 92" in result
        assert "93: line 93" not in result


def test_groq_read_file_rejects_invalid_line_ranges(tmp_path):
    from src.ci_pipeline import _execute_groq_tool

    (tmp_path / "example.py").write_text("one\ntwo\n", encoding="utf-8")
    with pytest.raises(ValueError, match="start_line"):
        _execute_groq_tool(tmp_path, "read_file", {"path": "example.py", "start_line": 0})


def test_agent_file_tools_expand_directory_and_filename_patterns(tmp_path):
    from src.ci_pipeline import _agent_list_files, _agent_search_files

    nested = tmp_path / "src" / "components"
    nested.mkdir(parents=True)
    target = nested / "AddSheet.tsx"
    target.write_text("const SheetScrollBody = 'needle';\n", encoding="utf-8")

    assert "src/components/AddSheet.tsx" in _agent_list_files(tmp_path, "src")
    assert "src/components/AddSheet.tsx" in _agent_list_files(tmp_path, "*")
    assert "needle" in _agent_search_files(tmp_path, "needle", "src")
    assert "needle" in _agent_search_files(tmp_path, "needle", "AddSheet")


def test_issue_hint_extraction_finds_explicit_paths_and_code_symbols():
    from src.ci_pipeline import _extract_issue_hints

    candidate = {
        "body": (
            "The sheet in " + chr(96) + "SparkyFitnessMobile/src/components/AddSheet.tsx" + chr(96) + " "
            "uses " + chr(96) + "SheetScrollBody" + chr(96) + " and " + chr(96) + "enableDynamicSizing" + chr(96) + "."
        )
    }
    paths, symbols = _extract_issue_hints(candidate)

    assert paths == ["SparkyFitnessMobile/src/components/AddSheet.tsx"]
    assert "SheetScrollBody" in symbols
    assert "enableDynamicSizing" in symbols


def test_issue_repository_context_preloads_explicit_file_and_symbol_matches(tmp_path):
    import subprocess
    from src.ci_pipeline import _build_issue_repository_context

    component = tmp_path / "mobile" / "src" / "AddSheet.tsx"
    component.parent.mkdir(parents=True)
    component.write_text(
        "import React from 'react';\nconst SheetScrollBody = true;\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "fixture"],
        cwd=tmp_path, check=True, capture_output=True,
    )

    context = _build_issue_repository_context(
        tmp_path,
        {"body": "See " + chr(96) + "mobile/src/AddSheet.tsx" + chr(96) + " and " + chr(96) + "SheetScrollBody" + chr(96) + "."},
    )

    assert "mobile/src/AddSheet.tsx" in context
    assert "SheetScrollBody" in context


def test_groq_rate_limit_waits_for_token_window_even_when_retry_after_is_short():
    from src.ci_pipeline import _groq_rate_limit_delay

    assert _groq_rate_limit_delay(
        {"retry-after": "3", "x-ratelimit-reset-tokens": "48s"},
        0,
    ) == 48


def test_publisher_syncs_existing_fork_when_upstream_commit_is_missing():
    from src.ci_pipeline import _ensure_fork_has_base_commit

    class FakeGitHub:
        def __init__(self):
            self.calls = []
            self.commit_checks = 0

        def request(self, method, path, payload=None):
            self.calls.append((method, path, payload))
            if method == "GET" and "/git/commits/" in path:
                self.commit_checks += 1
                if self.commit_checks == 1:
                    raise RuntimeError("GitHub API GET commit failed (404): missing")
            return {}

    api = FakeGitHub()
    _ensure_fork_has_base_commit(api, "PranPali", "project", "main", "a" * 40)

    assert api.calls[0][0] == "GET"
    assert api.calls[1] == (
        "POST", "/repos/PranPali/project/merge-upstream", {"branch": "main"}
    )
    assert api.calls[2][0] == "GET"


def test_publisher_does_not_sync_fork_for_non_404_errors():
    import pytest
    from src.ci_pipeline import _ensure_fork_has_base_commit

    class FakeGitHub:
        def request(self, method, path, payload=None):
            raise RuntimeError("GitHub API GET commit failed (403): forbidden")

    with pytest.raises(RuntimeError, match="403"):
        _ensure_fork_has_base_commit(
            FakeGitHub(), "PranPali", "project", "main", "a" * 40
        )


def test_javascript_validation_runs_focused_pnpm_test(tmp_path, monkeypatch):
    import json
    import src.ci_pipeline as pipeline

    (tmp_path / "package.json").write_text(
        json.dumps({"packageManager": "pnpm@10.33.4"}),
        encoding="utf-8",
    )
    (tmp_path / "pnpm-workspace.yaml").write_text("packages:\n  - 'SparkyFitnessMobile'\n", encoding="utf-8")
    package_dir = tmp_path / "SparkyFitnessMobile"
    (package_dir / "src" / "components").mkdir(parents=True)
    (package_dir / "__tests__" / "components").mkdir(parents=True)
    (package_dir / "package.json").write_text(
        json.dumps({"name": "sparkyfitnessmobile", "scripts": {"test": "jest"}}),
        encoding="utf-8",
    )
    (package_dir / "__tests__" / "components" / "AddSheet.test.tsx").write_text(
        "test('focused', () => {});\n",
        encoding="utf-8",
    )
    calls = []
    monkeypatch.setattr(
        pipeline, "_run",
        lambda command, **kwargs: calls.append((command, kwargs.get("cwd"))) or "",
    )

    pipeline._run_javascript_validation(
        tmp_path,
        {"files": [{"path": "SparkyFitnessMobile/src/components/AddSheet.tsx"}]},
    )

    assert calls[0][0][:4] == [
        "corepack", "pnpm", "install", "--frozen-lockfile"
    ]
    assert any(
        "__tests__/components/AddSheet.test.tsx" in command
        for command, _ in calls
    )


def test_groq_tool_schema_stays_stable_across_progress_states():
    from src.ci_pipeline import GROQ_TOOLS, _groq_tools_for_progress

    assert _groq_tools_for_progress(0, 0) is GROQ_TOOLS
    assert _groq_tools_for_progress(2, 0) is GROQ_TOOLS
    assert _groq_tools_for_progress(3, 1) is GROQ_TOOLS


def test_groq_tool_policy_blocks_extra_search_without_provider_schema_change():
    from src.ci_pipeline import _groq_tool_policy_error

    assert _groq_tool_policy_error("search_files", 1, 0) is None
    assert _groq_tool_policy_error("search_files", 2, 0) is None
    assert "already used two searches" in _groq_tool_policy_error("search_files", 3, 1)
    assert "read the relevant source" in _groq_tool_policy_error("edit_file", 2, 0)
    assert _groq_tool_policy_error("edit_file", 2, 1) is None


def test_mini_swe_model_name_uses_groq_provider():
    from src.ci_pipeline import _mini_swe_model_name

    assert _mini_swe_model_name("openai/gpt-oss-120b") == "groq/openai/gpt-oss-120b"
    assert _mini_swe_model_name("llama-3.3-70b-versatile") == "groq/llama-3.3-70b-versatile"
    assert _mini_swe_model_name("groq/llama-3.3-70b-versatile") == "groq/llama-3.3-70b-versatile"



def test_mini_swe_groq_model_config_bounds_context_and_completion_tokens():
    from src.ci_pipeline import (
        GROQ_CONTEXT_WINDOW_TOKENS,
        GROQ_MAX_COMPLETION_TOKENS,
        _mini_swe_model_config,
    )

    config = _mini_swe_model_config()
    assert config["context_window"] == GROQ_CONTEXT_WINDOW_TOKENS == 4000
    assert config["model_kwargs"]["max_tokens"] == GROQ_MAX_COMPLETION_TOKENS == 512



def test_groq_rate_limit_delay_uses_request_reset_header():
    from src.ci_pipeline import _groq_rate_limit_delay

    delay = _groq_rate_limit_delay(
        {"x-ratelimit-reset-requests": "6s"},
        attempt=0,
    )
    assert delay == 6.0


def test_groq_rate_limit_delay_prefers_longest_provider_cooldown():
    from src.ci_pipeline import _groq_rate_limit_delay

    delay = _groq_rate_limit_delay(
        {
            "retry-after": "4",
            "x-ratelimit-reset-requests": "7s",
            "x-ratelimit-reset-tokens": "2s",
        },
        attempt=0,
    )
    assert delay == 7.0


def test_groq_rate_limit_delay_has_bounded_fallback():
    from src.ci_pipeline import _groq_rate_limit_delay

    assert _groq_rate_limit_delay({}, attempt=0) == 15.0
