import sqlite3

from src.db import claim_daily_issue_attempt, has_daily_issue_attempt


def _connection():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE daily_issue_attempts (
            attempt_date TEXT PRIMARY KEY,
            full_name TEXT NOT NULL,
            issue_number INTEGER NOT NULL,
            agent_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'claimed',
            created_at TEXT NOT NULL
        )
        """
    )
    return conn


def test_only_one_issue_attempt_can_be_claimed_per_day():
    conn = _connection()

    assert claim_daily_issue_attempt(conn, "owner/first", 12, "agent-1") is True
    assert claim_daily_issue_attempt(conn, "owner/second", 34, "agent-2") is False

    rows = conn.execute(
        "SELECT full_name, issue_number, agent_id FROM daily_issue_attempts"
    ).fetchall()
    assert rows == [("owner/first", 12, "agent-1")]


def test_failed_attempt_still_consumes_daily_slot():
    conn = _connection()

    assert claim_daily_issue_attempt(conn, "owner/repo", 7, "agent-1") is True
    conn.execute(
        "UPDATE daily_issue_attempts SET status = 'failed'"
    )
    conn.commit()

    assert claim_daily_issue_attempt(conn, "owner/another", 8, "agent-2") is False


def test_daily_limit_is_visible_before_starting_another_work_item():
    conn = _connection()

    assert has_daily_issue_attempt(conn) is False
    assert claim_daily_issue_attempt(conn, "owner/repo", 21, "agent-1") is True
    assert has_daily_issue_attempt(conn) is True
