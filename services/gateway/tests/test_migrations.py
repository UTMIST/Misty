import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("command,revision", [("upgrade", "head"), ("downgrade", "001:base")])
def test_offline_migrations_accept_encoded_database_credentials(command, revision):
    url = "postgresql+psycopg://gateway:synthetic%40%25%2Fpassword@localhost:5435/gateway"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", command, revision, "--sql"],
        cwd=Path(__file__).resolve().parents[1],
        env=os.environ | {"DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "api_keys" in result.stdout
    assert url not in result.stdout + result.stderr
    assert "synthetic" not in result.stdout + result.stderr


def _offline(command, revision):
    url = "postgresql+psycopg://gateway:synthetic@localhost:5435/gateway"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", command, revision, "--sql"],
        cwd=Path(__file__).resolve().parents[1],
        env=os.environ | {"DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_mcp_session_migration_creates_and_drops_only_its_tables():
    up = _offline("upgrade", "002:003")
    assert "CREATE TABLE mcp_auth_requests" in up and "CREATE TABLE mcp_sessions" in up
    assert "CREATE TABLE mcp_spent_refresh" in up
    assert "api_keys" not in up and "login_challenges" not in up
    down = _offline("downgrade", "003:002")
    assert "DROP TABLE mcp_sessions" in down and "DROP TABLE mcp_auth_requests" in down
    assert "DROP TABLE mcp_spent_refresh" in down
    assert "api_keys" not in down and "login_challenges" not in down
