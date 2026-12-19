"""In-process agent stack: API -> MCP -> backend over ASGI transports, SQLite storage.

Used by the tests and by ``scripts.eval_agent``. Nothing here listens on a port.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from support_api.agent.knowledge import LexicalKnowledge
from support_api.agent.service import AgentSettings
from support_api.backend.app import BackendSettings, create_backend_app
from support_api.main import Settings, create_app
from support_api.mcp_server.server import McpSettings, create_mcp_app

MCP_SECRET = "m" * 40
BACKEND_MCP = "b" * 40
BACKEND_API = "a" * 40
KEY_A = "rahro-test-chat-key-a"
KEY_B = "rahro-test-chat-key-b"
OPERATOR = "rahro-test-operator-key"
SUMMARY = {
    "reason": "درخواست کاربر",
    "what_was_tried": "بررسی سفر",
    "suggested_next_action": "تماس با مسافر",
    "transcript_summary": "مسافر خواست با کارشناس صحبت کند.",
}


def completion_stream(content: str) -> bytes:
    chunk = {"choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}]}
    end = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    return (
        f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
        f"data: {json.dumps(end)}\n\ndata: [DONE]\n\n"
    ).encode()


@dataclass
class GatewayStub:
    mode: str = "ok"
    calls: list[str] = field(default_factory=list)

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if self.mode == "hang" and not request.url.path.endswith("/models"):
            await asyncio.sleep(30)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "support-default"}]})
        body = json.loads(request.content)
        self.calls.append(body.get("response_format", {}).get("json_schema", {}).get("name", ""))
        if self.mode == "fail":
            return httpx.Response(502, json={"error": {"code": "upstream_unavailable"}})
        return httpx.Response(
            200,
            content=completion_stream(json.dumps(SUMMARY, ensure_ascii=False)),
            headers={
                "content-type": "text/event-stream",
                "x-request-id": request.headers["x-request-id"],
                "x-gateway-provider": "stub",
            },
        )


def parse_sse(raw: str) -> list[tuple[str, dict[str, Any]]]:
    events = []
    for block in raw.strip().split("\n\n"):
        name, data = "", ""
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
        if name:
            events.append((name, json.loads(data)))
    return events


@dataclass
class Turn:
    status: int
    events: list[tuple[str, dict[str, Any]]]
    headers: httpx.Headers

    def first(self, name: str) -> dict[str, Any]:
        return next(data for event, data in self.events if event == name)

    def names(self) -> list[str]:
        return [event for event, _ in self.events]

    @property
    def text(self) -> str:
        return "".join(data["delta"] for event, data in self.events if event == "token")

    @property
    def done(self) -> dict[str, Any]:
        return self.first("done")


@dataclass
class Stack:
    client: httpx.AsyncClient
    backend: Any
    gateway: GatewayStub
    mcp_state: dict[str, Any]

    async def chat(
        self,
        message: str,
        key: str = KEY_A,
        conversation: str | None = None,
        idem: str | None = None,
    ) -> Turn:
        body: dict[str, Any] = {"message": message}
        if conversation:
            body["conversation_id"] = conversation
        response = await self.client.post(
            "/chat",
            json=body,
            headers={"Authorization": f"Bearer {key}", "Idempotency-Key": idem or uuid.uuid4().hex},
        )
        events = parse_sse(response.text) if response.status_code == 200 else []
        return Turn(response.status_code, events, response.headers)

    async def operator(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {OPERATOR}", **kwargs.pop("headers", {})}
        return await self.client.request(method, path, headers=headers, **kwargs)

    async def backend_rows(self, sql: str) -> list[tuple[Any, ...]]:
        from sqlalchemy import text

        async with self.backend.state.sessions() as session:
            return list((await session.execute(text(sql))).all())


def agent_settings(tmp: Path) -> AgentSettings:
    return AgentSettings(
        {KEY_A: "passenger-a", KEY_B: "passenger-b"},
        {OPERATOR: "operator-1"},
        "http://mcp/mcp",
        MCP_SECRET,
        "http://backend",
        BACKEND_API,
        f"sqlite+aiosqlite:///{(tmp / 'agent.db').as_posix()}",
        f"sqlite:///{(tmp / 'checkpoints.db').as_posix()}",
        turn_deadline=20,
    )


@asynccontextmanager
async def agent_stack(
    tmp: Path, gateway: GatewayStub | None = None, knowledge: Any = None
) -> AsyncIterator[Stack]:
    gateway = gateway or GatewayStub()
    backend = create_backend_app(
        BackendSettings(
            f"sqlite+aiosqlite:///{(tmp / 'backend.db').as_posix()}",
            {"rahro-mcp": BACKEND_MCP, "rahro-api": BACKEND_API},
        )
    )
    mcp_state: dict[str, Any] = {"down": False}
    mcp = create_mcp_app(
        McpSettings(MCP_SECRET, "http://backend", BACKEND_MCP, "http://mcp/mcp", ("mcp", "mcp:*")),
        httpx.ASGITransport(backend),
    )

    class Switchable(httpx.ASGITransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if mcp_state["down"]:
                raise httpx.ConnectError("mcp down")
            return await super().handle_async_request(request)

    def mcp_factory(headers: Any = None, timeout: Any = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=Switchable(mcp), base_url="http://mcp", headers=headers, timeout=timeout
        )

    api = create_app(
        Settings("http://gateway/v1", "rahro-test-gateway-key", "rahro-test-legacy-chat-key"),
        transport=httpx.MockTransport(gateway.handler),
        agent_settings=agent_settings(tmp),
        agent_overrides={
            "knowledge": knowledge or LexicalKnowledge(),
            "mcp_factory": mcp_factory,
            "backend_transport": httpx.ASGITransport(backend),
        },
    )
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(backend.router.lifespan_context(backend))
        await stack.enter_async_context(mcp.router.lifespan_context(mcp))
        await stack.enter_async_context(api.router.lifespan_context(api))
        client = await stack.enter_async_context(
            httpx.AsyncClient(transport=httpx.ASGITransport(api), base_url="http://api", timeout=30)
        )
        yield Stack(client, backend, gateway, mcp_state)
