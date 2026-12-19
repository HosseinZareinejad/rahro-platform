"""HTTP surface of the support agent: chat turns, conversation reads, operator decisions.

A turn runs in a background task that is independent of the HTTP connection.
If the client disconnects after the backend committed a write, the turn still
finishes and stores its events; replaying the same ``Idempotency-Key`` returns
them. Any rerun of an interrupted turn reuses the backend operation IDs.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import JSON, DateTime, String, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from ..backend.db import as_utc, make_engine, utcnow
from ..observability import Tracer, TracingSettings
from ..security import BACKEND_AUDIENCE, check_secret, mint
from .graph import AgentDeps, build_graph
from .guards import check_input, fa_number
from .telemetry import AgentTelemetry
from .tools import McpTools, ToolFailure

LOGGER = logging.getLogger("rahro.agent")
IDEMPOTENCY = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
CONVERSATION = re.compile(r"^[a-f0-9]{32}$")
STALE_SECONDS = 90
TENANT = "rahro"


def parse_keys(raw: str, name: str) -> dict[str, str]:
    mapping = {}
    for pair in raw.split(","):
        key, _, subject = pair.strip().partition("=")
        if not key or not subject:
            continue
        if len(key) < 16 or any(not 33 <= ord(c) <= 126 for c in key):
            raise ValueError(f"{name}: keys need 16+ printable ASCII characters")
        mapping[key] = subject
    if not mapping:
        raise ValueError(f"{name} must map at least one key to a principal")
    return mapping


@dataclass(frozen=True)
class AgentSettings:
    chat_principals: dict[str, str]
    operator_keys: dict[str, str]
    mcp_url: str
    mcp_secret: str
    backend_url: str
    backend_secret: str
    db_url: str
    checkpoint_url: str
    turn_deadline: float = 30.0
    tool_timeout: float = 5.0
    threshold: float = 0.55
    llm_summary: bool = True
    summary_timeout: float = 3.0

    @classmethod
    def from_env(cls) -> "AgentSettings":
        return cls(
            parse_keys(os.environ["CHAT_PRINCIPALS"], "CHAT_PRINCIPALS"),
            parse_keys(os.environ["OPERATOR_KEYS"], "OPERATOR_KEYS"),
            os.getenv("MCP_URL", "http://127.0.0.1:8020/mcp"),
            check_secret(os.environ["MCP_TOKEN_SECRET"], "MCP_TOKEN_SECRET"),
            os.getenv("BACKEND_URL", "http://127.0.0.1:8030"),
            check_secret(os.environ["BACKEND_API_SECRET"], "BACKEND_API_SECRET"),
            os.getenv("AGENT_DB_URL", "sqlite+aiosqlite:///./.cache/agent.db"),
            os.getenv("AGENT_CHECKPOINT_URL", "sqlite:///./.cache/checkpoints.db"),
            float(os.getenv("AGENT_TURN_DEADLINE", "30")),
            float(os.getenv("AGENT_TOOL_TIMEOUT", "5")),
            float(os.getenv("AGENT_HANDOFF_THRESHOLD", "0.55")),
            os.getenv("AGENT_LLM_SUMMARY", "1") == "1",
            float(os.getenv("AGENT_SUMMARY_TIMEOUT", "3")),
        )


def agent_enabled() -> bool:
    return os.getenv("AGENT_ENABLED", "0") == "1"


class Base(DeclarativeBase):
    pass


class Conversation(Base):
    __tablename__ = "agent_conversations"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChatTurn(Base):
    __tablename__ = "agent_turns"
    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(32))
    request_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    events: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ApprovalWait(Base):
    __tablename__ = "agent_approval_waits"
    approval_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    conversation_id: Mapped[str] = mapped_column(String(32))
    user_id: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    outcome: Mapped[str | None] = mapped_column(String(48))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TurnInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    conversation_id: str | None = Field(default=None, pattern=CONVERSATION.pattern)
    message: str = Field(min_length=1, max_length=4000)


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    decision: Literal["approve", "reject"]
    ride_id: str = Field(pattern=r"^R[0-9]{1,8}$")
    amount_toman: int = Field(ge=0)
    policy_version: str = Field(min_length=1, max_length=32)
    note: str | None = Field(default=None, max_length=500)


def sse(event: dict[str, Any]) -> bytes:
    data = json.dumps(event["data"], ensure_ascii=False, separators=(",", ":"))
    return f"event: {event['event']}\ndata: {data}\n\n".encode()


@dataclass
class TurnRun:
    events: list[dict[str, Any]] = field(default_factory=list)
    finished: bool = False
    changed: asyncio.Condition = field(default_factory=asyncio.Condition)

    async def push(self, event: str, data: dict[str, Any]) -> None:
        async with self.changed:
            self.events.append({"event": event, "data": data})
            self.changed.notify_all()

    async def finish(self) -> None:
        async with self.changed:
            self.finished = True
            self.changed.notify_all()

    async def follow(self) -> AsyncGenerator[bytes, None]:
        index = 0
        while True:
            async with self.changed:
                while index >= len(self.events) and not self.finished:
                    await self.changed.wait()
                batch = self.events[index:]
                done = self.finished
            for event in batch:
                yield sse(event)
            index += len(batch)
            if done and index >= len(self.events):
                return


class AgentService:
    def __init__(
        self,
        settings: AgentSettings,
        sessions: async_sessionmaker[AsyncSession],
        graph: Any,
        backend: httpx.AsyncClient,
        tools: McpTools,
        telemetry: AgentTelemetry,
    ) -> None:
        self.settings = settings
        self.sessions = sessions
        self.graph = graph
        self.backend = backend
        self.tools = tools
        self.telemetry = telemetry
        self.runs: dict[tuple[str, str], TurnRun] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.tasks: set[asyncio.Task[None]] = set()
        self.tracer: Tracer | None = None

    @staticmethod
    def config(user_id: str, conversation_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": f"{TENANT}:{user_id}:{conversation_id}"}}

    def lock(self, conversation_id: str) -> asyncio.Lock:
        return self.locks.setdefault(conversation_id, asyncio.Lock())

    # ------------------------------------------------------------- chat turns

    async def start_turn(
        self, user_id: str, key: str, body: TurnInput
    ) -> tuple[int, str | None, TurnRun | list[dict[str, Any]] | None, bool]:
        """Return (status, error_code, run_or_stored_events, replayed)."""
        request_hash = hashlib.sha256(
            json.dumps(body.model_dump(), ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        async with self.sessions() as session, session.begin():
            turn = await session.get(ChatTurn, (user_id, key))
            if turn is not None:
                if turn.request_hash != request_hash:
                    return 409, "idempotency_conflict", None, False
                run = self.runs.get((user_id, key))
                if run is not None:
                    return 200, None, run, True
                fresh = utcnow() - as_utc(turn.updated_at) < timedelta(seconds=STALE_SECONDS)
                if turn.status == "completed" or (turn.status == "running" and fresh):
                    if turn.status == "running":
                        return 409, "turn_in_progress", None, False
                    return 200, None, list(turn.events), True
                conversation_id = turn.conversation_id
                turn.status, turn.updated_at = "running", utcnow()
            else:
                if body.conversation_id is not None:
                    owned = await session.get(Conversation, body.conversation_id)
                    if owned is None or owned.user_id != user_id:
                        # No distinction between missing and someone else's thread.
                        return 404, "conversation_not_found", None, False
                    conversation_id = body.conversation_id
                else:
                    conversation_id = uuid.uuid4().hex
                    session.add(Conversation(id=conversation_id, user_id=user_id))
                session.add(
                    ChatTurn(
                        user_id=user_id,
                        idempotency_key=key,
                        conversation_id=conversation_id,
                        request_hash=request_hash,
                        status="running",
                        events=[],
                    )
                )
        run = TurnRun()
        self.runs[(user_id, key)] = run
        task = asyncio.create_task(self.execute(user_id, key, conversation_id, body.message, run))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return 200, None, run, False

    async def execute(
        self, user_id: str, key: str, conversation_id: str, message: str, run: TurnRun
    ) -> None:
        trace_id = uuid.uuid4().hex
        start = time.perf_counter()
        status = "completed"
        outcome = "error"
        await run.push(
            "meta", {"conversation_id": conversation_id, "trace_id": trace_id, "mode": "agent"}
        )
        try:
            async with self.lock(conversation_id):
                with anyio.fail_after(self.settings.turn_deadline):
                    outcome = await self.run_graph(
                        user_id, key, conversation_id, message, trace_id, run, start
                    )
        except TimeoutError:
            status = "failed"
            await run.push("error", {"code": "agent_timeout"})
        except ToolFailure as exc:
            status = "failed"
            LOGGER.info("turn_failed trace_id=%s tool=%s code=%s", trace_id, exc.tool, exc.code)
            await run.push("error", {"code": "tool_unavailable"})
        except Exception:
            status = "failed"
            LOGGER.exception("turn_failed trace_id=%s", trace_id)
            await run.push("error", {"code": "agent_error"})
        finally:
            self.telemetry.turn(
                outcome if status == "completed" else "error", time.perf_counter() - start
            )
            with anyio.CancelScope(shield=True):
                async with self.sessions() as session, session.begin():
                    turn = await session.get(ChatTurn, (user_id, key))
                    if turn is not None:
                        turn.status, turn.events, turn.updated_at = status, run.events, utcnow()
                await run.finish()
                self.runs.pop((user_id, key), None)

    async def run_graph(
        self,
        user_id: str,
        key: str,
        conversation_id: str,
        message: str,
        trace_id: str,
        run: TurnRun,
        start: float,
    ) -> str:
        config = self.config(user_id, conversation_id)
        snapshot = await self.graph.aget_state(config)
        if snapshot.interrupts:
            pending = snapshot.interrupts[0].value
            await run.push("status", {"stage": "waiting_for_approval"})
            reply = (
                f"درخواست بازگشت وجه شما با شمارهٔ پیگیری {fa_number(int(pending.get('approval_id') or 0))} هنوز در انتظار "
                "تصمیم کارشناس است. نتیجه در همین گفت‌وگو نمایش داده می‌شود."
            )
            await run.push("token", {"delta": reply})
            await run.push(
                "approval", {"approval_id": pending.get("approval_id"), "status": "pending"}
            )
            await run.push("done", self.done_payload({}, "awaiting_approval", start))
            return "awaiting_approval"
        masked = check_input(message)
        turn_input: dict[str, Any] = {
            "user_id": user_id,
            "conversation_id": conversation_id,
            "turn": f"turn-{hashlib.sha256(f'{user_id}:{key}'.encode()).hexdigest()[:24]}",
            "trace_id": trace_id,
            "message": masked.text,
            "pii": masked.pii,
            "reply": "",
            "citations": [],
            "facts": [],
            "tool_calls": [],
            "handoff": None,
            "handoff_reason": None,
            "outcome": "",
            "guard": {},
            "entities": {},
        }
        spans: list[dict[str, Any]] = []
        mark = time.time()
        began = datetime.now(UTC)
        async for mode, chunk in self.graph.astream(
            turn_input, config, stream_mode=["custom", "updates"]
        ):
            if mode == "custom" and chunk["event"] == "span":
                spans.append(chunk["data"])
            elif mode == "custom":
                await run.push(chunk["event"], chunk["data"])
            elif mode == "updates":
                now = time.time()
                for node in chunk:
                    spans.append(
                        {"name": f"node:{node}", "started": mark, "ms": (now - mark) * 1000}
                    )
                mark = now
        snapshot = await self.graph.aget_state(config)
        values = snapshot.values
        if self.tracer is not None:
            self.trace(trace_id, user_id, conversation_id, began, masked.text, values, spans)
        if values.get("citations"):
            await run.push(
                "citations",
                {
                    "items": [
                        {
                            "doc_id": c["doc_id"],
                            "version": c["version"],
                            "title": c["title"],
                            "quote": c["quote"],
                            "char_start": c["char_start"],
                            "char_end": c["char_end"],
                        }
                        for c in values["citations"]
                    ]
                },
            )
        await run.push("token", {"delta": values.get("reply", "")})
        if values.get("handoff"):
            await run.push("handoff", values["handoff"])
        outcome = str(values.get("outcome") or "answered")
        if snapshot.interrupts:
            approval = values.get("approval") or {}
            async with self.sessions() as session, session.begin():
                wait = await session.get(ApprovalWait, approval["approval_id"])
                if wait is None:
                    session.add(
                        ApprovalWait(
                            approval_id=approval["approval_id"],
                            conversation_id=conversation_id,
                            user_id=user_id,
                            status="waiting",
                        )
                    )
            await run.push("status", {"stage": "waiting_for_approval"})
            await run.push(
                "approval",
                {
                    "approval_id": approval["approval_id"],
                    "status": "pending",
                    "ticket_id": approval.get("ticket_id"),
                },
            )
        await run.push("done", self.done_payload(values, outcome, start))
        for call in values.get("tool_calls", []):
            self.telemetry.tool(call["name"], call["status"], call["latency_ms"])
        if values.get("handoff"):
            self.telemetry.handoff(values["handoff"]["reason"])
        if not (values.get("guard") or {}).get("passed", True):
            for failure in values["guard"]["failures"]:
                self.telemetry.guard(failure.split(":")[0])
        LOGGER.info(
            "turn_completed trace_id=%s intent=%s outcome=%s tools=%s",
            trace_id,
            values.get("intent"),
            outcome,
            [c["name"] for c in values.get("tool_calls", [])],
        )
        return outcome

    def trace(
        self,
        trace_id: str,
        user_id: str,
        conversation_id: str,
        began: datetime,
        message: str,
        values: dict[str, Any],
        spans: list[dict[str, Any]],
    ) -> None:
        assert self.tracer is not None
        observations = []
        for item in spans:
            observation = {
                "name": item["name"],
                "type": item.get("type", "span"),
                "start": datetime.fromtimestamp(item["started"], UTC),
                "ms": item["ms"],
                "error": item.get("error", False),
                "output": item.get("output"),
                "metadata": {
                    k: v for k, v in item.items() if k in ("timings", "failure", "provider")
                },
            }
            if item.get("type") == "generation":
                observation |= {"model": item.get("provider"), "usage": item.get("usage")}
            observations.append(observation)
        for call in values.get("tool_calls", []):
            observations.append(
                {
                    "name": f"mcp:{call['name']}",
                    "start": datetime.fromtimestamp(call.get("started") or time.time(), UTC),
                    "ms": call["latency_ms"],
                    "error": call["status"] != "ok",
                    "output": {"status": call["status"]},
                    "metadata": {"operation_id": call.get("operation_id")},
                }
            )
        self.tracer.turn(trace_id, user_id, conversation_id, began, message, values, observations)

    @staticmethod
    def done_payload(values: dict[str, Any], outcome: str, start: float) -> dict[str, Any]:
        tickets = values.get("tickets") or {}
        return {
            "intent": values.get("intent"),
            "confidence": values.get("confidence"),
            "outcome": outcome,
            "ticket_id": (values.get("handoff") or {}).get("ticket_id")
            or tickets.get(values.get("focus_ride") or ""),
            "approval_id": (values.get("approval") or {}).get("approval_id"),
            "tools": [c["name"] for c in values.get("tool_calls", [])],
            "guard_passed": (values.get("guard") or {}).get("passed", True),
            "summary_source": values.get("summary_source"),
            "latency_ms": round((time.perf_counter() - start) * 1000, 3),
            "usage": None,
            "cost_usd": None,
        }

    # ---------------------------------------------------------- conversations

    async def conversation(self, user_id: str, conversation_id: str) -> dict[str, Any] | None:
        async with self.sessions() as session:
            owned = await session.get(Conversation, conversation_id)
        if owned is None or owned.user_id != user_id:
            return None
        snapshot = await self.graph.aget_state(self.config(user_id, conversation_id))
        values = snapshot.values or {}
        return {
            "conversation_id": conversation_id,
            "status": "waiting_for_approval" if snapshot.interrupts else "idle",
            "messages": [
                {"role": m["role"], "text": m["text"]} for m in values.get("messages", [])
            ],
            "tickets": values.get("tickets", {}),
            "approval": values.get("approval"),
            "faq_ticket": values.get("faq_ticket"),
        }

    # ------------------------------------------------------------- operators

    def operator_token(self, operator: str, scopes: list[str]) -> str:
        return mint(
            self.settings.backend_secret,
            issuer="rahro-api",
            audience=BACKEND_AUDIENCE,
            subject=operator,
            role="operator",
            scopes=scopes,
            ttl_seconds=60,
        )

    async def operator_get(self, operator: str, path: str, scopes: list[str]) -> httpx.Response:
        return await self.backend.get(
            path, headers={"Authorization": f"Bearer {self.operator_token(operator, scopes)}"}
        )

    async def decide(
        self, operator: str, approval_id: int, body: DecisionBody, key: str, trace_id: str
    ) -> tuple[int, dict[str, Any]]:
        response = await self.backend.post(
            f"/internal/operator/approvals/{approval_id}/decision",
            json=body.model_dump(),
            headers={
                "Authorization": f"Bearer {self.operator_token(operator, ['approvals:decide'])}",
                "Idempotency-Key": key,
                "X-Trace-ID": trace_id,
                "X-Rahro-Tool": "operator_console",
            },
        )
        result = response.json()
        if response.status_code != 200:
            return response.status_code, result
        resumed = await self.resume(approval_id, result["status"], trace_id)
        return 200, {
            "approval_id": approval_id,
            "status": result["status"],
            "payment_executed": result["payment_executed"],
            "conversation_resumed": resumed,
        }

    async def resume(self, approval_id: int, status: str, trace_id: str) -> str:
        """Resume the waiting thread once, even under duplicate or concurrent submissions."""
        async with self.sessions() as session, session.begin():
            wait = await session.get(ApprovalWait, approval_id)
            if wait is None:
                return "no_waiting_conversation"
            stale = utcnow() - as_utc(wait.updated_at) > timedelta(seconds=STALE_SECONDS)
            claimed = await session.execute(
                update(ApprovalWait)
                .where(
                    ApprovalWait.approval_id == approval_id,
                    (ApprovalWait.status == "waiting")
                    | ((ApprovalWait.status == "resuming") & stale),
                )
                .values(status="resuming", updated_at=utcnow())
            )
            if claimed.rowcount != 1:  # type: ignore[attr-defined]
                return "already_resumed" if wait.status == "resumed" else "resume_in_progress"
            user_id, conversation_id = wait.user_id, wait.conversation_id
        config = self.config(user_id, conversation_id)
        outcome = "not_interrupted"
        async with self.lock(conversation_id):
            snapshot = await self.graph.aget_state(config)
            pending = [i for i in snapshot.interrupts if i.value.get("approval_id") == approval_id]
            if pending:
                with anyio.fail_after(self.settings.turn_deadline):
                    await self.graph.ainvoke(Command(resume={"status": status}), config)
                values = (await self.graph.aget_state(config)).values
                outcome = str(values.get("outcome"))
        async with self.sessions() as session, session.begin():
            wait = await session.get(ApprovalWait, approval_id)
            if wait is not None:
                wait.status, wait.outcome, wait.updated_at = "resumed", outcome, utcnow()
        LOGGER.info(
            "approval_resumed approval_id=%s outcome=%s trace_id=%s", approval_id, outcome, trace_id
        )
        if self.tracer is not None:
            self.tracer.resume(trace_id, approval_id, user_id, conversation_id, outcome)
        return "resumed" if pending else outcome


def bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    return header[7:] if header.startswith("Bearer ") else ""


def match_key(given: str, keys: dict[str, str]) -> str | None:
    found = None
    for key, subject in keys.items():
        if hmac.compare_digest(given.encode(), key.encode()):
            found = subject
    return found


def problem(status: int, code: str, **headers: str) -> JSONResponse:
    response = JSONResponse({"error": {"code": code}}, status_code=status)
    response.headers["Cache-Control"] = "no-store"
    for name, value in headers.items():
        response.headers[name] = value
    return response


@asynccontextmanager
async def agent_lifespan(
    app: FastAPI,
    settings: AgentSettings,
    knowledge: Any,
    gateway: Any,
    mcp_factory: Any = None,
    backend_transport: httpx.AsyncBaseTransport | None = None,
    engine: AsyncEngine | None = None,
) -> AsyncIterator[AgentService]:
    async with AsyncExitStack() as stack:
        db = engine or make_engine(settings.db_url)
        if engine is None:
            stack.push_async_callback(db.dispose)
        async with db.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        if settings.checkpoint_url.startswith("postgres"):
            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

            saver: Any = await stack.enter_async_context(
                AsyncPostgresSaver.from_conn_string(settings.checkpoint_url)
            )
            await saver.setup()
        else:
            from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

            path = settings.checkpoint_url.removeprefix("sqlite:///")
            saver = await stack.enter_async_context(AsyncSqliteSaver.from_conn_string(path))
        tools = McpTools(settings.mcp_url, settings.mcp_secret, settings.tool_timeout, mcp_factory)
        deps = AgentDeps(
            tools,
            knowledge,
            gateway,
            settings.threshold,
            settings.llm_summary,
            settings.summary_timeout,
        )
        graph = build_graph(deps).compile(checkpointer=saver)
        backend = await stack.enter_async_context(
            httpx.AsyncClient(
                base_url=settings.backend_url,
                timeout=httpx.Timeout(settings.tool_timeout, connect=2),
                transport=backend_transport,
                trust_env=False,
            )
        )
        service = AgentService(
            settings,
            async_sessionmaker(db, expire_on_commit=False),
            graph,
            backend,
            tools,
            AgentTelemetry(),
        )
        tracing = TracingSettings.from_env()
        if tracing is not None:
            service.tracer = Tracer(tracing)
            service.tracer.start()
            stack.push_async_callback(service.tracer.close)
        try:
            yield service
        finally:
            for task in list(service.tasks):
                task.cancel()
            await asyncio.gather(*service.tasks, return_exceptions=True)


MAX_BODY = 24 << 10


def register_agent_routes(
    app: FastAPI, chat_stream: Callable[[AsyncGenerator[bytes, None], dict[str, str]], Response]
) -> None:
    """Mount /chat, /conversations and /operator for agent mode."""

    def principal(request: Request) -> str | None:
        service: AgentService = request.app.state.agent
        return match_key(bearer(request), service.settings.chat_principals)

    async def read_body(request: Request) -> bytes | Response:
        if (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/json"
        ):
            return problem(415, "unsupported_media_type")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BODY:
                return problem(413, "request_too_large")
        return bytes(body)

    @app.post("/chat", response_class=Response)
    async def chat(request: Request) -> Response:
        user_id = principal(request)
        if user_id is None:
            return problem(401, "unauthorized", **{"WWW-Authenticate": "Bearer"})
        key = request.headers.get("idempotency-key", "")
        if not IDEMPOTENCY.fullmatch(key):
            return problem(400, "idempotency_key_required")
        raw = await read_body(request)
        if isinstance(raw, Response):
            return raw
        try:
            body = TurnInput.model_validate_json(raw)
        except ValidationError:
            return problem(400, "invalid_request")
        service: AgentService = request.app.state.agent
        status, code, result, replayed = await service.start_turn(user_id, key, body)
        if code is not None:
            return problem(status, code)
        headers = {"Idempotent-Replayed": "true"} if replayed else {}
        if isinstance(result, TurnRun):
            return chat_stream(result.follow(), headers)

        async def stored() -> AsyncGenerator[bytes, None]:
            for event in result or []:
                yield sse(event)

        return chat_stream(stored(), headers)

    @app.get("/conversations/{conversation_id}")
    async def conversation(request: Request, conversation_id: str) -> JSONResponse:
        user_id = principal(request)
        if user_id is None:
            return problem(401, "unauthorized", **{"WWW-Authenticate": "Bearer"})
        service: AgentService = request.app.state.agent
        found = (
            await service.conversation(user_id, conversation_id)
            if CONVERSATION.fullmatch(conversation_id)
            else None
        )
        if found is None:
            return problem(404, "conversation_not_found")
        return JSONResponse(found, headers={"Cache-Control": "no-store"})

    def operator(request: Request) -> str | None:
        service: AgentService = request.app.state.agent
        return match_key(bearer(request), service.settings.operator_keys)

    @app.get("/operator/approvals")
    async def approvals(request: Request) -> Response:
        who = operator(request)
        if who is None:
            return problem(401, "unauthorized", **{"WWW-Authenticate": "Bearer"})
        service: AgentService = request.app.state.agent
        response = await service.operator_get(
            who, "/internal/operator/approvals", ["approvals:read"]
        )
        return JSONResponse(response.json(), status_code=response.status_code)

    @app.get("/operator/tickets")
    async def tickets(request: Request, queue: str | None = None) -> Response:
        who = operator(request)
        if who is None:
            return problem(401, "unauthorized", **{"WWW-Authenticate": "Bearer"})
        service: AgentService = request.app.state.agent
        path = "/internal/operator/tickets" + (
            f"?queue={queue}" if queue and queue.isalpha() else ""
        )
        response = await service.operator_get(who, path, ["tickets:read"])
        return JSONResponse(response.json(), status_code=response.status_code)

    @app.get("/operator/audit")
    async def audit(request: Request, limit: int = 100) -> Response:
        who = operator(request)
        if who is None:
            return problem(401, "unauthorized", **{"WWW-Authenticate": "Bearer"})
        service: AgentService = request.app.state.agent
        response = await service.operator_get(
            who, f"/internal/operator/audit?limit={max(1, min(limit, 500))}", ["audit:read"]
        )
        return JSONResponse(response.json(), status_code=response.status_code)

    @app.post("/operator/approvals/{approval_id}")
    async def decide(request: Request, approval_id: int) -> Response:
        who = operator(request)
        if who is None:
            return problem(401, "unauthorized", **{"WWW-Authenticate": "Bearer"})
        raw = await read_body(request)
        if isinstance(raw, Response):
            return raw
        try:
            body = DecisionBody.model_validate_json(raw)
        except ValidationError:
            return problem(400, "invalid_request")
        # Default key covers the whole payload: a rejected stale attempt must not
        # block the corrected decision, while an exact resubmission still replays.
        digest = hashlib.sha256(body.model_dump_json().encode()).hexdigest()[:24]
        key = request.headers.get("idempotency-key") or f"decision-{approval_id}-{digest}"
        if not IDEMPOTENCY.fullmatch(key):
            return problem(400, "idempotency_key_required")
        service: AgentService = request.app.state.agent
        try:
            status, result = await service.decide(who, approval_id, body, key, uuid.uuid4().hex)
        except (httpx.HTTPError, ValueError):
            return problem(503, "backend_unavailable")
        return JSONResponse(result, status_code=status, headers={"Cache-Control": "no-store"})

    @app.get("/metrics/agent", include_in_schema=False)
    async def agent_metrics(request: Request) -> Response:
        service: AgentService = request.app.state.agent
        return Response(service.telemetry.render(), media_type="text/plain; version=0.0.4")
