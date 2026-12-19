"""Langfuse tracing over the public ingestion API.

One trace per chat turn. Observations cover graph nodes, retrieval, MCP tool
calls and the handoff-summary generation. The exporter batches events in the
background and drops them when Langfuse is down: tracing never blocks or fails
a turn. Inputs are the already masked user text; user IDs are pseudonymized
with a salted hash before they leave the process.
"""

import asyncio
import base64
import hashlib
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

LOGGER = logging.getLogger("rahro.tracing")


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class TracingSettings:
    host: str
    public_key: str
    secret_key: str
    salt: str
    release: str = "phase5"

    @classmethod
    def from_env(cls) -> "TracingSettings | None":
        host = os.getenv("LANGFUSE_HOST", "")
        if not host:
            return None
        return cls(
            host.rstrip("/"),
            os.environ["LANGFUSE_PUBLIC_KEY"],
            os.environ["LANGFUSE_SECRET_KEY"],
            os.getenv("TRACE_USER_SALT", "rahro-local-trace-salt"),
            os.getenv("TRACE_RELEASE", "phase5"),
        )


class Tracer:
    def __init__(
        self, settings: TracingSettings, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.settings = settings
        token = base64.b64encode(f"{settings.public_key}:{settings.secret_key}".encode()).decode()
        self.http = httpx.AsyncClient(
            base_url=settings.host,
            headers={"Authorization": f"Basic {token}"},
            timeout=httpx.Timeout(5, connect=2),
            transport=transport,
            trust_env=False,
        )
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=5000)
        self.task: asyncio.Task[None] | None = None
        self.sent = 0
        self.dropped = 0

    def pseudonym(self, user_id: str) -> str:
        return "u_" + hashlib.sha256(f"{self.settings.salt}:{user_id}".encode()).hexdigest()[:16]

    def start(self) -> None:
        self.task = asyncio.create_task(self.run())

    async def close(self) -> None:
        if self.task is not None:
            await self.flush()
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        await self.http.aclose()

    def emit(self, kind: str, body: dict[str, Any]) -> None:
        event = {
            "id": uuid.uuid4().hex,
            "timestamp": iso(datetime.now(UTC)),
            "type": kind,
            "body": body,
        }
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped += 1

    async def run(self) -> None:
        while True:
            await asyncio.sleep(1)
            await self.flush()

    async def flush(self) -> None:
        batch: list[dict[str, Any]] = []
        while not self.queue.empty() and len(batch) < 200:
            batch.append(self.queue.get_nowait())
        if not batch:
            return
        try:
            response = await self.http.post("/api/public/ingestion", json={"batch": batch})
            if response.status_code >= 300:
                raise httpx.HTTPStatusError(
                    "ingestion", request=response.request, response=response
                )
            self.sent += len(batch)
        except httpx.HTTPError as exc:
            self.dropped += len(batch)
            LOGGER.info("trace_export_failed events=%s error=%s", len(batch), type(exc).__name__)

    def turn(
        self,
        trace_id: str,
        user_id: str,
        conversation_id: str,
        started: datetime,
        message: str,
        values: dict[str, Any],
        spans: list[dict[str, Any]],
    ) -> None:
        """Record one turn. ``spans`` carry name, start (datetime), ms and optional fields."""
        ended = datetime.now(UTC)
        self.emit(
            "trace-create",
            {
                "id": trace_id,
                "name": "chat_turn",
                "timestamp": iso(started),
                "userId": self.pseudonym(user_id),
                "sessionId": f"conv_{conversation_id}",
                "release": self.settings.release,
                "input": {"message": message},
                "output": {"reply": values.get("reply", "")},
                "tags": [str(values.get("intent")), str(values.get("outcome"))],
                "metadata": {
                    "intent": values.get("intent"),
                    "confidence": values.get("confidence"),
                    "outcome": values.get("outcome"),
                    "approval_id": (values.get("approval") or {}).get("approval_id"),
                    "gateway_request_id": trace_id,
                },
            },
        )
        root = uuid.uuid4().hex
        self.emit(
            "span-create",
            {
                "id": root,
                "traceId": trace_id,
                "name": "agent_graph",
                "startTime": iso(started),
                "endTime": iso(ended),
            },
        )
        for span in spans:
            start = span["start"]
            body = {
                "id": uuid.uuid4().hex,
                "traceId": trace_id,
                "parentObservationId": root,
                "name": span["name"],
                "startTime": iso(start),
                "endTime": iso(start + timedelta(milliseconds=span["ms"])),
                "metadata": span.get("metadata", {}),
                "level": "ERROR" if span.get("error") else "DEFAULT",
            }
            if span.get("output") is not None:
                body["output"] = span["output"]
            if span.get("type") == "generation":
                body |= {
                    "model": span.get("model") or "support-default",
                    "usage": span.get("usage"),
                }
                self.emit("generation-create", body)
            else:
                self.emit("span-create", body)
        guard = values.get("guard") or {}
        for name, value in (
            ("output_guard_passed", 1.0 if guard.get("passed", True) else 0.0),
            ("handoff", 1.0 if values.get("handoff") else 0.0),
            ("cited", 1.0 if values.get("citations") else 0.0),
        ):
            self.emit(
                "score-create",
                {"id": uuid.uuid4().hex, "traceId": trace_id, "name": name, "value": value},
            )

    def resume(
        self, trace_id: str, approval_id: int, user_id: str, conversation_id: str, outcome: str
    ) -> None:
        now = iso(datetime.now(UTC))
        self.emit(
            "trace-create",
            {
                "id": trace_id,
                "name": "operator_resume",
                "timestamp": now,
                "userId": self.pseudonym(user_id),
                "sessionId": f"conv_{conversation_id}",
                "release": self.settings.release,
                "metadata": {"approval_id": approval_id, "outcome": outcome},
                "tags": ["operator_resume", outcome],
            },
        )
