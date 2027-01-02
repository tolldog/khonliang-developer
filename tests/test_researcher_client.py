"""Tests for developer.researcher_client — bus-backed calls with graceful fallback."""

from __future__ import annotations

import json

import httpx
import pytest

from developer.researcher_client import FRRecord, ResearcherClient


@pytest.fixture
def client():
    """Client pointing at a non-existent bus — tests graceful fallback."""
    return ResearcherClient(bus_url="http://localhost:1", researcher_id="researcher-test")


@pytest.mark.asyncio
async def test_get_paper_context_returns_empty_when_bus_down(client):
    assert await client.get_paper_context("consensus") == ""


def test_fr_record_dataclass():
    record = FRRecord(
        fr_id="fr_x_12345678",
        title="t",
        target="x",
        priority="high",
        status="open",
        description="d",
    )
    assert record.fr_id == "fr_x_12345678"
    assert record.metadata == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, with_credential", [("enforce", True), ("enforce", False), (None, False)])
async def test_researcher_edge_auth(monkeypatch, tmp_path, mode, with_credential):
    if mode is None:
        monkeypatch.delenv("KHONLIANG_EDGE_MODE", raising=False)
    else:
        monkeypatch.setenv("KHONLIANG_EDGE_MODE", mode)
    if with_credential:
        path = tmp_path / "origin"
        path.write_text("test-origin-credential\n")
        monkeypatch.setenv("KHONLIANG_BUS_ORIGIN_TOKEN_FILE", str(path))
    else:
        monkeypatch.delenv("KHONLIANG_BUS_ORIGIN_TOKEN_FILE", raising=False)

    requests = []

    async def handle_request(_transport, request):
        requests.append((request, request.headers.get("Authorization")))
        return httpx.Response(200, json={"result": {"result": "paper evidence"}})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_request)
    client = ResearcherClient(bus_url="http://localhost:8788")
    try:
        result = await client.get_paper_context("consensus")
    finally:
        await client.close()

    if with_credential or mode is None:
        assert result == "paper evidence"
        [(request, authorization)] = requests
        assert authorization == ("Bearer test-origin-credential" if with_credential else None)
        assert request.url.path == "/v1/request"
        payload = json.loads(request.content)
        assert payload["agent_id"] == "researcher-primary"
        assert payload["operation"] == "paper_context"
        assert payload["args"]["query"] == "consensus"
    else:
        assert result == ""
        assert requests == []


def test_client_construction():
    c = ResearcherClient(bus_url="http://localhost:8788")
    assert c.bus_url == "http://localhost:8788"
    assert c.researcher_id == "researcher-primary"
