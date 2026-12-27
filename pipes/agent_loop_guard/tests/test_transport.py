"""Unit tests for the agent_loop_guard pipe transport layer."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402
from agent_loop_guard import Pipe  # noqa: E402


def test_shared_client_pool_configured():
    pipe = Pipe()
    assert isinstance(pipe._client, httpx.AsyncClient)
    # non-stream default budget is 300s, shared across the pool
    assert pipe._client.timeout.connect == 300.0
    assert pipe._client.timeout.read == 300.0
    # pool is per-instance: two pipes do not share one client
    other = Pipe()
    assert other._client is not pipe._client
