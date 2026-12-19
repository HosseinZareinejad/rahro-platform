"""MCP client used by the agent.

Each turn opens one session with a freshly minted, user-scoped token. The token
lifetime is short, so a leaked token cannot outlive the turn by much. Write
calls send ``operation_id`` and ``trace_id`` in the request ``_meta``.
"""

import json
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from ..mcp_server.server import PASSENGER_SCOPES, tool_payload
from ..security import MCP_AUDIENCE, mint


class ToolFailure(Exception):
    def __init__(self, tool: str, code: str) -> None:
        super().__init__(f"{tool}:{code}")
        self.tool = tool
        self.code = code


@dataclass
class ToolCall:
    name: str
    status: str
    latency_ms: float
    operation_id: str | None = None
    started: float = 0.0


def first_failure(group: BaseExceptionGroup[BaseException]) -> ToolFailure | None:
    for exc in group.exceptions:
        if isinstance(exc, ToolFailure):
            return exc
        if isinstance(exc, BaseExceptionGroup):
            nested = first_failure(exc)
            if nested is not None:
                return nested
    return None


@dataclass
class McpTools:
    url: str
    secret: str
    timeout: float = 5.0
    client_factory: Callable[..., httpx.AsyncClient] | None = None

    @asynccontextmanager
    async def session(
        self, user_id: str, trace_id: str, scopes: tuple[str, ...] = PASSENGER_SCOPES
    ) -> AsyncIterator["ToolSession"]:
        token = mint(
            self.secret,
            issuer="rahro-api",
            audience=MCP_AUDIENCE,
            subject=user_id,
            role="passenger",
            scopes=scopes,
            ttl_seconds=120,
        )
        headers = {"Authorization": f"Bearer {token}", "X-Request-ID": trace_id}
        timeout = httpx.Timeout(self.timeout, connect=2)
        factory = self.client_factory or (
            lambda **kw: httpx.AsyncClient(trust_env=False, follow_redirects=False, **kw)
        )
        try:
            async with (
                factory(headers=headers, timeout=timeout) as http,
                streamable_http_client(self.url, http_client=http) as (read, write, _),
            ):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    yield ToolSession(client, trace_id, self.timeout)
        except ToolFailure:
            raise
        except BaseExceptionGroup as group:
            failure = first_failure(group)
            if failure is not None:
                raise failure from group
            transport, other = group.split((httpx.HTTPError, OSError, TimeoutError))
            if other is None:
                raise ToolFailure("mcp", "unavailable") from group
            raise
        except (httpx.HTTPError, OSError, TimeoutError) as exc:
            raise ToolFailure("mcp", "unavailable") from exc


@dataclass
class ToolSession:
    client: ClientSession
    trace_id: str
    timeout: float
    calls: list[ToolCall] = field(default_factory=list)

    async def call(
        self, name: str, arguments: dict[str, Any], operation_id: str | None = None
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {"trace_id": self.trace_id}
        if operation_id is not None:
            meta["operation_id"] = operation_id
        start = time.perf_counter()
        wall = time.time()
        try:
            result = await self.client.call_tool(
                name,
                arguments,
                read_timeout_seconds=timedelta(seconds=self.timeout),
                meta=meta,
            )
        except Exception as exc:  # noqa: BLE001 - transport errors surface as tool failures
            self.calls.append(
                ToolCall(name, "transport_error", self._ms(start), operation_id, wall)
            )
            raise ToolFailure(name, "unavailable") from exc
        payload = tool_payload(result)
        if result.isError:
            self.calls.append(ToolCall(name, "error", self._ms(start), operation_id, wall))
            text = json.dumps(payload, ensure_ascii=False)[:60]
            raise ToolFailure(name, "backend_unavailable" if "backend" in text else "tool_error")
        status = "ok" if payload.get("ok") else str(payload.get("error", "error"))
        self.calls.append(ToolCall(name, status, self._ms(start), operation_id, wall))
        return payload

    @staticmethod
    def _ms(start: float) -> float:
        return round((time.perf_counter() - start) * 1000, 3)
