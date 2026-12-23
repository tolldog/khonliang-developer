import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from khonliang_bus import BaseAgent

from developer.agent import DeveloperAgent
from developer.fr_store import FR_STATUS_ARCHIVED, FR_STATUS_COMPLETED, FR_STATUS_IN_PROGRESS


def _struck_event():
    return {
        "topic": "research.paper.struck",
        "payload": {
            "entry_id": "paper-1",
            "title": "Retracted results",
            "url": "",
            "requested_by": "curator",
            "at": 123.0,
        },
    }


def _promote(pipeline, title, *papers):
    return pipeline.frs.promote(
        target="developer", title=title, description="Test FR", backing_papers=papers,
    )


@pytest.mark.asyncio
async def test_struck_paper_removes_references_without_changing_status(pipeline):
    store = pipeline.frs
    active = _promote(pipeline, "Active", "paper-1", "paper-2")
    completed = _promote(pipeline, "Completed", "paper-1")
    store.update_status(completed.id, FR_STATUS_IN_PROGRESS)
    completed = store.update_status(completed.id, FR_STATUS_COMPLETED)
    archived = _promote(pipeline, "Archived", "paper-1")
    archived = store.update_status(archived.id, FR_STATUS_ARCHIVED)
    untouched = _promote(pipeline, "Untouched", "paper-2")
    agent = DeveloperAgent(agent_id="developer-test", bus_url="http://bus.test")
    agent._pipeline = pipeline

    try:
        await agent._handle_paper_event(_struck_event())
        for before, remaining in [(active, ["paper-2"]), (completed, []), (archived, [])]:
            after = store.get(before.id)
            assert after.backing_papers == remaining
            assert after.status == before.status
            assert after.updated_at > before.updated_at
            assert after.notes_history[:-1] == before.notes_history
            assert after.notes_history[-1]["status"] == before.status
            assert after.notes_history[-1]["notes"] == (
                "backing paper paper-1 (Retracted results) struck from researcher corpus by curator"
            )
        assert store.get(untouched.id) == untouched
        snapshot = store.list(include_all=True)
        await agent._handle_paper_event(_struck_event())
        assert store.list(include_all=True) == snapshot
    finally:
        await agent.shutdown()


@pytest.mark.asyncio
async def test_paper_event_wait_dispatches_and_shutdown_cancels_poll(monkeypatch, pipeline):
    fr = _promote(pipeline, "Citing FR", "paper-1")
    agent = DeveloperAgent(agent_id="developer-test", bus_url="http://bus.test")
    agent._pipeline = pipeline
    polling_again = asyncio.Event()
    cancelled = asyncio.Event()
    event = _struck_event()
    event["payload"]["requested_by"] = ""

    async def post(url, **kwargs):
        if not polling_again.is_set() and client_post.await_count == 1:
            return httpx.Response(
                200, request=httpx.Request("POST", url),
                json={"status": "matched", "event": event},
            )
        polling_again.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    client_post = AsyncMock(side_effect=post)
    monkeypatch.setattr(agent._http, "post", client_post)

    async def run_until_shutdown(self):
        await asyncio.wait_for(polling_again.wait(), timeout=1)
        await self.shutdown()
        assert cancelled.is_set()

    monkeypatch.setattr(BaseAgent, "start", run_until_shutdown)
    await agent.start()

    assert client_post.await_count == 2
    for call in client_post.await_args_list:
        assert call.args == ("http://bus.test/v1/wait",)
        assert call.kwargs["json"] == {
            "topics": ["research.paper.struck"],
            "subscriber_id": "developer-test-paper-events",
            "timeout": 30,
            "ack_on_return": True,
        }
    updated = pipeline.frs.get(fr.id)
    assert updated.backing_papers == []
    assert updated.notes_history[-1]["notes"] == (
        "backing paper paper-1 (Retracted results) struck from researcher corpus"
    )
