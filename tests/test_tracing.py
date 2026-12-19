"""Langfuse export: one trace per turn, masked input, pseudonymous user, tool spans."""

import json
from pathlib import Path

import httpx
import pytest

from support_api.observability import Tracer, TracingSettings

from .agent_stack import agent_stack

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_turn_trace_is_masked_and_complete(tmp_path: Path) -> None:
    batches: list[list[dict]] = []

    def ingest(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/public/ingestion"
        assert request.headers["authorization"].startswith("Basic ")
        batches.append(json.loads(request.content)["batch"])
        return httpx.Response(207, json={"successes": [], "errors": []})

    async with agent_stack(tmp_path) as stack:
        service = stack.client._transport.app.state.agent  # type: ignore[attr-defined]
        service.tracer = Tracer(
            TracingSettings("http://langfuse", "pk-test", "sk-test", "salt"),
            transport=httpx.MockTransport(ingest),
        )
        turn = await stack.chat("شماره من ۰۹۱۲۳۴۵۶۷۸۹ است. برای سفر R1 پول کم شده")
        await service.tracer.flush()
        await service.tracer.http.aclose()
    events = [event for batch in batches for event in batch]
    raw = json.dumps(events, ensure_ascii=False)
    assert "09123456789" not in raw and "passenger-a" not in raw
    trace = next(e["body"] for e in events if e["type"] == "trace-create")
    assert trace["id"] == turn.first("meta")["trace_id"]
    assert trace["userId"].startswith("u_") and "[phone]" in trace["input"]["message"]
    names = {e["body"]["name"] for e in events if e["type"] in ("span-create", "generation-create")}
    assert {
        "agent_graph",
        "node:triage",
        "node:investigate",
        "mcp:get_ride",
        "retrieve_policy",
    } <= names
    scores = {e["body"]["name"]: e["body"]["value"] for e in events if e["type"] == "score-create"}
    assert scores["output_guard_passed"] == 1.0 and scores["cited"] == 1.0


async def test_tracing_outage_never_fails_a_turn(tmp_path: Path) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("langfuse down")

    async with agent_stack(tmp_path) as stack:
        service = stack.client._transport.app.state.agent  # type: ignore[attr-defined]
        service.tracer = Tracer(
            TracingSettings("http://langfuse", "pk", "sk", "salt"),
            transport=httpx.MockTransport(down),
        )
        turn = await stack.chat("می‌خوام با پشتیبان صحبت کنم")
        await service.tracer.flush()
        assert turn.done["outcome"] == "handed_off" and service.tracer.dropped > 0
        await service.tracer.http.aclose()
