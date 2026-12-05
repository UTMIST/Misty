import pytest

from mcp_session_cases import McpSessionStorageCases
from src.storage.in_memory import InMemoryStorageAdapter


@pytest.fixture
def adapter():
    return InMemoryStorageAdapter()


class TestMcpSessionStorage(McpSessionStorageCases):
    pass
