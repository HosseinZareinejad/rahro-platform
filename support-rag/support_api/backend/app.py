"""Mock internal APIs of Rahro, wrapped by the MCP server.

Every request carries a delegation token. The token names the principal, so the
backend checks ownership on each read and write itself. Writes need an
``Idempotency-Key``; the key, the payload hash and the result are stored in the
same transaction as the mutation.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

import jwt
from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ..security import BACKEND_AUDIENCE, Principal, TokenError, check_secret, verify
from .db import (
    Approval,
    AuditLog,
    Operation,
    Payment,
    Refund,
    Ride,
    Ticket,
    TicketEvent,
    User,
    as_utc,
    make_engine,
    sessions,
    utcnow,
)
from .policy import POLICY, assess_cancellation
from .seed import seed

LOGGER = logging.getLogger("rahro.backend")
OPERATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_-]{7,79}$")
TRACE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RIDE_ID = re.compile(r"^R[0-9]{1,8}$")
Category = Literal[
    "cancellation_fee",
    "refund_request",
    "double_charge",
    "lost_item",
    "policy_question",
    "human_request",
    "safety_emergency",
    "fare_dispute",
    "other",
]
Priority = Literal["P1", "P2", "P3", "P4"]
# Categories where an explicit user confirmation may close the ticket.
FAQ_CATEGORIES = frozenset({"policy_question", "lost_item", "other"})
ISSUER_ROLES = {"rahro-mcp": frozenset({"passenger"}), "rahro-api": frozenset({"operator"})}


@dataclass(frozen=True)
class BackendSettings:
    database_url: str
    issuer_secrets: dict[str, str]
    seed: bool = True

    @classmethod
    def from_env(cls) -> "BackendSettings":
        return cls(
            os.getenv("BACKEND_DB_URL", "sqlite+aiosqlite:///./.cache/backend.db"),
            {
                "rahro-mcp": check_secret(os.environ["BACKEND_MCP_SECRET"], "BACKEND_MCP_SECRET"),
                "rahro-api": check_secret(os.environ["BACKEND_API_SECRET"], "BACKEND_API_SECRET"),
            },
            os.getenv("BACKEND_SEED", "1") == "1",
        )


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class TicketInput(Strict):
    category: Category
    priority: Priority
    summary: str = Field(min_length=1, max_length=1000)
    ride_id: str | None = Field(default=None, pattern=RIDE_ID.pattern)


class StatusInput(Strict):
    status: Literal["resolved", "open"]
    user_confirmed: bool = False


class RefundInput(Strict):
    ride_id: str = Field(pattern=RIDE_ID.pattern)
    ticket_id: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=500)


class EscalationInput(Strict):
    summary: str = Field(min_length=1, max_length=2000)
    reason: str = Field(min_length=1, max_length=48, pattern=r"^[a-z_]+$")
    priority: Priority
    category: Category = "human_request"
    ticket_id: int | None = Field(default=None, ge=1)
    ride_id: str | None = Field(default=None, pattern=RIDE_ID.pattern)


class DecisionInput(Strict):
    decision: Literal["approve", "reject"]
    ride_id: str = Field(pattern=RIDE_ID.pattern)
    amount_toman: int = Field(ge=0)
    policy_version: str = Field(min_length=1, max_length=32)
    note: str | None = Field(default=None, max_length=500)


class Problem(Exception):
    def __init__(self, status: int, code: str, **extra: Any) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.extra = extra


@dataclass
class Call:
    principal: Principal
    trace_id: str
    tool: str
    started: float


def digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def iso(value: datetime | None) -> str | None:
    return as_utc(value).isoformat().replace("+00:00", "Z") if value else None


def ticket_view(ticket: Ticket) -> dict[str, Any]:
    return {
        "ticket_id": ticket.id,
        "ride_id": ticket.ride_id,
        "category": ticket.category,
        "priority": ticket.priority,
        "status": ticket.status,
        "queue": ticket.queue,
        "summary": ticket.summary,
        "escalation_reason": ticket.escalation_reason,
        "resolution": ticket.resolution,
        "created_at": iso(ticket.created_at),
        "updated_at": iso(ticket.updated_at),
    }


def approval_view(approval: Approval, refund: Refund) -> dict[str, Any]:
    status = approval.status
    if status == "pending" and as_utc(approval.expires_at) <= utcnow():
        status = "expired"
    return {
        "approval_id": approval.id,
        "refund_id": refund.id,
        "ticket_id": refund.ticket_id,
        "ride_id": approval.ride_id,
        "amount_toman": approval.amount_toman,
        "policy_version": approval.policy_version,
        "status": status,
        "refund_status": refund.status,
        "payment_executed": bool(refund.payment_executed),
        "expires_at": iso(approval.expires_at),
        "decided_at": iso(approval.decided_at),
    }


async def ride_view(session: AsyncSession, ride: Ride) -> dict[str, Any]:
    payments = (
        await session.scalars(
            select(Payment).where(Payment.ride_id == ride.id).order_by(Payment.id)
        )
    ).all()
    fee = sum(
        p.amount_toman for p in payments if p.kind == "cancellation_fee" and p.status == "captured"
    )
    view: dict[str, Any] = {
        "ride_id": ride.id,
        "status": ride.status,
        "city": ride.city,
        "service": ride.service,
        "origin": ride.origin,
        "destination": ride.destination,
        "fare_toman": ride.fare_toman,
        "requested_at": iso(ride.requested_at),
        "driver_assigned_at": iso(ride.driver_assigned_at),
        "cancelled_at": iso(ride.cancelled_at),
        "cancelled_by": ride.cancelled_by,
        "charges": [
            {
                "payment_id": p.id,
                "kind": p.kind,
                "amount_toman": p.amount_toman,
                "status": p.status,
            }
            for p in payments
        ],
        "cancellation": None,
    }
    if ride.status == "cancelled":
        assessment = assess_cancellation(
            ride.driver_assigned_at, ride.cancelled_at, ride.cancelled_by, fee
        )
        view["cancellation"] = asdict(assessment)
    return view


def create_backend_app(
    settings: BackendSettings | None = None, engine: AsyncEngine | None = None
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        config = settings or BackendSettings.from_env()
        own_engine = engine is None
        db = engine or make_engine(config.database_url)
        if config.seed:
            # The database may still be starting; retry for up to 30 seconds.
            for attempt in range(30):
                try:
                    await seed(db)
                    break
                except (OSError, SQLAlchemyError):
                    if attempt == 29:
                        raise
                    LOGGER.warning("database_not_ready attempt=%s", attempt + 1)
                    await asyncio.sleep(1)
        app.state.settings = config
        app.state.sessions = sessions(db)
        try:
            yield
        finally:
            if own_engine:
                await db.dispose()

    app = FastAPI(title="Rahro mock backend", version="0.3.0", lifespan=lifespan)

    @app.exception_handler(Problem)
    async def problem_handler(request: Request, exc: Problem) -> JSONResponse:
        return JSONResponse({"error": exc.code, **exc.extra}, status_code=exc.status)

    @app.exception_handler(ValidationError)
    async def validation_handler(request: Request, exc: ValidationError) -> JSONResponse:
        return JSONResponse({"error": "invalid_request"}, status_code=422)

    async def principal(
        request: Request,
        authorization: Annotated[str, Header()] = "",
        x_trace_id: Annotated[str, Header()] = "",
        x_rahro_tool: Annotated[str, Header()] = "",
    ) -> Call:
        config: BackendSettings = request.app.state.settings
        token = authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""
        try:
            issuer = jwt.decode(token, options={"verify_signature": False}).get("iss")
            secret = config.issuer_secrets.get(issuer) if isinstance(issuer, str) else None
            if secret is None:
                raise TokenError("issuer_not_allowed")
            who = verify(token, secret, audience=BACKEND_AUDIENCE, issuers=ISSUER_ROLES)
        except (TokenError, jwt.PyJWTError) as exc:
            raise Problem(401, "unauthorized") from exc
        trace = x_trace_id if TRACE_ID.fullmatch(x_trace_id) else "none"
        tool = x_rahro_tool if re.fullmatch(r"[a-z_]{1,48}", x_rahro_tool) else "direct"
        return Call(who, trace, tool, time.perf_counter())

    Caller = Annotated[Call, Depends(principal)]

    def need(call: Call, scope: str, role: str = "passenger") -> None:
        if call.principal.role != role or not call.principal.allows(scope):
            raise Problem(403, "forbidden_scope")

    async def audit(
        request: Request, call: Call, action: str, args: object, outcome: str, status: int
    ) -> None:
        latency = round((time.perf_counter() - call.started) * 1000, 3)
        factory: async_sessionmaker[AsyncSession] = request.app.state.sessions
        async with factory() as session, session.begin():
            session.add(
                AuditLog(
                    principal=call.principal.subject,
                    role=call.principal.role,
                    issuer=call.principal.issuer,
                    tool=call.tool,
                    action=action,
                    args_hash=digest(args),
                    outcome=outcome,
                    status_code=status,
                    latency_ms=latency,
                    trace_id=call.trace_id,
                )
            )
        LOGGER.info(
            "audit principal=%s tool=%s action=%s outcome=%s status=%s trace_id=%s",
            call.principal.subject,
            call.tool,
            action,
            outcome,
            status,
            call.trace_id,
        )

    async def run_read(
        request: Request,
        call: Call,
        action: str,
        args: object,
        reader: Callable[[AsyncSession], Awaitable[dict[str, Any]]],
    ) -> JSONResponse:
        status, body = 200, {}
        try:
            factory: async_sessionmaker[AsyncSession] = request.app.state.sessions
            async with factory() as session:
                body = await reader(session)
        except Problem as exc:
            status, body = exc.status, {"error": exc.code, **exc.extra}
        await audit(request, call, action, args, "ok" if status < 400 else body["error"], status)
        return JSONResponse(body, status_code=status)

    async def run_write(
        request: Request,
        call: Call,
        operation_id: str,
        action: str,
        payload: dict[str, Any],
        mutate: Callable[[AsyncSession], Awaitable[tuple[int, dict[str, Any]]]],
    ) -> JSONResponse:
        if not OPERATION_ID.fullmatch(operation_id):
            await audit(request, call, action, payload, "missing_idempotency_key", 400)
            return JSONResponse({"error": "idempotency_key_required"}, status_code=400)
        payload_hash = digest({"action": action, "payload": payload})
        factory: async_sessionmaker[AsyncSession] = request.app.state.sessions
        status, replayed = 500, False
        body: dict[str, Any] = {"error": "internal_error"}
        for _ in range(3):
            try:
                async with factory() as session, session.begin():
                    existing = await session.scalar(
                        select(Operation).where(
                            Operation.principal == call.principal.subject,
                            Operation.operation_id == operation_id,
                        )
                    )
                    if existing is not None:
                        if existing.payload_hash != payload_hash:
                            status, body = 409, {"error": "idempotency_conflict"}
                        else:
                            status, body, replayed = existing.status_code, existing.result, True
                        break
                    try:
                        status, body = await mutate(session)
                    except Problem as exc:
                        status, body = exc.status, {"error": exc.code, **exc.extra}
                    session.add(
                        Operation(
                            principal=call.principal.subject,
                            operation_id=operation_id,
                            action=action,
                            payload_hash=payload_hash,
                            status_code=status,
                            result=body,
                        )
                    )
                break
            except IntegrityError:
                # A concurrent request committed first; re-read its outcome.
                continue
        outcome = "replayed" if replayed else ("ok" if status < 400 else str(body.get("error")))
        await audit(request, call, action, payload, outcome, status)
        response = JSONResponse(body, status_code=status)
        if replayed:
            response.headers["Idempotent-Replayed"] = "true"
        return response

    async def owned_ride(session: AsyncSession, user: str, ride_id: str) -> Ride:
        ride = await session.get(Ride, ride_id) if RIDE_ID.fullmatch(ride_id) else None
        if ride is None or ride.user_id != user:
            # Same answer for "missing" and "someone else's": no existence oracle.
            raise Problem(404, "not_found")
        return ride

    async def owned_ticket(session: AsyncSession, user: str, ticket_id: int) -> Ticket:
        ticket = await session.get(Ticket, ticket_id)
        if ticket is None or ticket.user_id != user:
            raise Problem(404, "not_found")
        return ticket

    def event(ticket: Ticket, actor: str, kind: str, detail: str = "") -> TicketEvent:
        return TicketEvent(ticket_id=ticket.id, actor=actor, kind=kind, detail=detail)

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def ready(request: Request) -> JSONResponse:
        try:
            async with request.app.state.sessions() as session:
                await session.scalar(select(User.id).limit(1))
        except Exception:  # noqa: BLE001 - readiness reports any database failure
            return JSONResponse({"status": "database_unavailable"}, status_code=503)
        return JSONResponse({"status": "ready"})

    @app.get("/internal/me/profile")
    async def profile(request: Request, call: Caller) -> JSONResponse:
        need(call, "profile:read")

        async def read(session: AsyncSession) -> dict[str, Any]:
            user = await session.get(User, call.principal.subject)
            if user is None:
                raise Problem(404, "not_found")
            return {
                "user_id": user.id,
                "display_name": user.display_name,
                "phone_masked": user.phone[:4] + "*****" + user.phone[-2:],
            }

        return await run_read(request, call, "profile.read", {}, read)

    @app.get("/internal/me/rides")
    async def list_rides(
        request: Request, call: Caller, limit: int = 10, status: str | None = None
    ) -> JSONResponse:
        need(call, "rides:read")
        limit = max(1, min(limit, 20))

        async def read(session: AsyncSession) -> dict[str, Any]:
            query = select(Ride).where(Ride.user_id == call.principal.subject)
            if status:
                query = query.where(Ride.status == status)
            rides = (
                await session.scalars(query.order_by(Ride.requested_at.desc()).limit(limit))
            ).all()
            return {"rides": [await ride_view(session, ride) for ride in rides]}

        return await run_read(request, call, "rides.list", {"limit": limit, "status": status}, read)

    @app.get("/internal/me/rides/{ride_id}")
    async def get_ride(request: Request, call: Caller, ride_id: str) -> JSONResponse:
        need(call, "rides:read")

        async def read(session: AsyncSession) -> dict[str, Any]:
            return await ride_view(
                session, await owned_ride(session, call.principal.subject, ride_id)
            )

        return await run_read(request, call, "rides.get", {"ride_id": ride_id}, read)

    @app.get("/internal/me/tickets")
    async def list_tickets(
        request: Request, call: Caller, status: str | None = None
    ) -> JSONResponse:
        need(call, "tickets:read")

        async def read(session: AsyncSession) -> dict[str, Any]:
            query = select(Ticket).where(Ticket.user_id == call.principal.subject)
            if status:
                query = query.where(Ticket.status == status)
            tickets = (await session.scalars(query.order_by(Ticket.id.desc()).limit(20))).all()
            return {"tickets": [ticket_view(t) for t in tickets]}

        return await run_read(request, call, "tickets.list", {"status": status}, read)

    @app.get("/internal/me/tickets/{ticket_id}")
    async def get_ticket(request: Request, call: Caller, ticket_id: int) -> JSONResponse:
        need(call, "tickets:read")

        async def read(session: AsyncSession) -> dict[str, Any]:
            return ticket_view(await owned_ticket(session, call.principal.subject, ticket_id))

        return await run_read(request, call, "tickets.get", {"ticket_id": ticket_id}, read)

    @app.post("/internal/me/tickets")
    async def create_ticket(
        request: Request,
        call: Caller,
        body: TicketInput,
        idempotency_key: Annotated[str, Header()] = "",
    ) -> JSONResponse:
        need(call, "tickets:write")
        user = call.principal.subject

        async def mutate(session: AsyncSession) -> tuple[int, dict[str, Any]]:
            if body.ride_id:
                await owned_ride(session, user, body.ride_id)
            ticket = Ticket(
                user_id=user,
                ride_id=body.ride_id,
                category=body.category,
                priority=body.priority,
                status="open",
                queue="support",
                summary=body.summary,
            )
            session.add(ticket)
            await session.flush()
            session.add(event(ticket, user, "created", body.category))
            return 201, ticket_view(ticket)

        return await run_write(
            request, call, idempotency_key, "tickets.create", body.model_dump(), mutate
        )

    @app.post("/internal/me/tickets/{ticket_id}/status")
    async def set_status(
        request: Request,
        call: Caller,
        ticket_id: int,
        body: StatusInput,
        idempotency_key: Annotated[str, Header()] = "",
    ) -> JSONResponse:
        need(call, "tickets:write")
        user = call.principal.subject

        async def mutate(session: AsyncSession) -> tuple[int, dict[str, Any]]:
            ticket = await owned_ticket(session, user, ticket_id)
            if ticket.category not in FAQ_CATEGORIES:
                # Disputed charges and refunds close only through an operator.
                raise Problem(409, "status_change_not_allowed")
            if body.status == "resolved":
                if ticket.status != "open" or not body.user_confirmed:
                    raise Problem(409, "invalid_transition")
                ticket.status, ticket.resolution = "resolved", "user_confirmed"
            else:
                if ticket.status != "resolved":
                    raise Problem(409, "invalid_transition")
                ticket.status, ticket.resolution = "open", None
            ticket.updated_at = utcnow()
            session.add(event(ticket, user, f"status:{ticket.status}"))
            return 200, ticket_view(ticket)

        return await run_write(
            request,
            call,
            idempotency_key,
            "tickets.status",
            {"ticket_id": ticket_id, **body.model_dump()},
            mutate,
        )

    @app.post("/internal/me/refunds")
    async def request_refund(
        request: Request,
        call: Caller,
        body: RefundInput,
        idempotency_key: Annotated[str, Header()] = "",
    ) -> JSONResponse:
        need(call, "refunds:request")
        user = call.principal.subject

        async def mutate(session: AsyncSession) -> tuple[int, dict[str, Any]]:
            ride = await owned_ride(session, user, body.ride_id)
            ticket = await owned_ticket(session, user, body.ticket_id)
            if ticket.ride_id not in (None, ride.id):
                raise Problem(409, "ticket_ride_mismatch")
            payments = (
                await session.scalars(
                    select(Payment).where(
                        Payment.ride_id == ride.id,
                        Payment.kind == "cancellation_fee",
                        Payment.status == "captured",
                    )
                )
            ).all()
            fee = sum(p.amount_toman for p in payments)
            assessment = assess_cancellation(
                ride.driver_assigned_at, ride.cancelled_at, ride.cancelled_by, fee
            )
            if not assessment.refund_eligible or len(payments) != 1:
                raise Problem(422, "not_eligible", reason=assessment.reason)
            payment = payments[0]
            existing = await session.scalar(
                select(Refund).where(
                    Refund.payment_id == payment.id,
                    Refund.status.in_(("pending_approval", "approved")),
                )
            )
            if existing is not None:
                approval = await session.scalar(
                    select(Approval).where(Approval.refund_id == existing.id)
                )
                raise Problem(
                    409,
                    "refund_already_requested",
                    approval_id=approval.id if approval else None,
                    refund_status=existing.status,
                )
            # The amount comes from the verified charge, never from the caller.
            refund = Refund(
                user_id=user,
                ticket_id=ticket.id,
                ride_id=ride.id,
                payment_id=payment.id,
                amount_toman=assessment.eligible_amount_toman,
                policy_version=assessment.policy_version,
                reason=body.reason,
                status="pending_approval",
            )
            session.add(refund)
            await session.flush()
            approval = Approval(
                refund_id=refund.id,
                user_id=user,
                ride_id=ride.id,
                amount_toman=refund.amount_toman,
                policy_version=refund.policy_version,
                status="pending",
                expires_at=utcnow() + timedelta(hours=POLICY.approval_ttl_hours),
            )
            session.add(approval)
            ticket.ride_id = ride.id
            ticket.status = "pending_approval"
            ticket.updated_at = utcnow()
            await session.flush()
            session.add(event(ticket, user, "refund_requested", f"approval:{approval.id}"))
            return 201, approval_view(approval, refund)

        return await run_write(
            request, call, idempotency_key, "refunds.request", body.model_dump(), mutate
        )

    @app.get("/internal/me/approvals/{approval_id}")
    async def get_approval(request: Request, call: Caller, approval_id: int) -> JSONResponse:
        need(call, "refunds:read")

        async def read(session: AsyncSession) -> dict[str, Any]:
            approval = await session.get(Approval, approval_id)
            if approval is None or approval.user_id != call.principal.subject:
                raise Problem(404, "not_found")
            refund = await session.get(Refund, approval.refund_id)
            assert refund is not None
            return approval_view(approval, refund)

        return await run_read(request, call, "approvals.get", {"approval_id": approval_id}, read)

    @app.post("/internal/me/escalations")
    async def escalate(
        request: Request,
        call: Caller,
        body: EscalationInput,
        idempotency_key: Annotated[str, Header()] = "",
    ) -> JSONResponse:
        need(call, "handoff:write")
        user = call.principal.subject

        async def mutate(session: AsyncSession) -> tuple[int, dict[str, Any]]:
            if body.ride_id:
                await owned_ride(session, user, body.ride_id)
            if body.ticket_id is not None:
                ticket = await owned_ticket(session, user, body.ticket_id)
                status = 200
            else:
                ticket = Ticket(
                    user_id=user,
                    ride_id=body.ride_id,
                    category=body.category,
                    priority=body.priority,
                    status="open",
                    queue="support",
                    summary=body.summary,
                )
                session.add(ticket)
                await session.flush()
                status = 201
            ticket.queue = "human"
            if ticket.status not in ("pending_approval",):
                ticket.status = "escalated"
            ticket.escalation_reason = body.reason
            ticket.priority = min(ticket.priority, body.priority)
            ticket.summary = body.summary
            ticket.updated_at = utcnow()
            session.add(event(ticket, user, "escalated", body.reason))
            return status, ticket_view(ticket)

        return await run_write(
            request, call, idempotency_key, "tickets.escalate", body.model_dump(), mutate
        )

    @app.get("/internal/operator/approvals")
    async def operator_approvals(
        request: Request, call: Caller, status: str = "pending"
    ) -> JSONResponse:
        need(call, "approvals:read", "operator")

        async def read(session: AsyncSession) -> dict[str, Any]:
            rows = (
                await session.execute(
                    select(Approval, Refund)
                    .join(Refund, Refund.id == Approval.refund_id)
                    .where(Approval.status == status)
                    .order_by(Approval.id)
                    .limit(50)
                )
            ).all()
            return {"approvals": [approval_view(a, r) for a, r in rows]}

        return await run_read(request, call, "operator.approvals", {"status": status}, read)

    @app.get("/internal/operator/approvals/{approval_id}")
    async def operator_approval(request: Request, call: Caller, approval_id: int) -> JSONResponse:
        need(call, "approvals:read", "operator")

        async def read(session: AsyncSession) -> dict[str, Any]:
            approval = await session.get(Approval, approval_id)
            if approval is None:
                raise Problem(404, "not_found")
            refund = await session.get(Refund, approval.refund_id)
            assert refund is not None
            return {**approval_view(approval, refund), "user_id": approval.user_id}

        return await run_read(request, call, "operator.approval", {"id": approval_id}, read)

    @app.post("/internal/operator/approvals/{approval_id}/decision")
    async def decide(
        request: Request,
        call: Caller,
        approval_id: int,
        body: DecisionInput,
        idempotency_key: Annotated[str, Header()] = "",
    ) -> JSONResponse:
        need(call, "approvals:decide", "operator")
        operator = call.principal.subject

        async def mutate(session: AsyncSession) -> tuple[int, dict[str, Any]]:
            approval = await session.get(Approval, approval_id)
            if approval is None:
                raise Problem(404, "not_found")
            refund = await session.get(Refund, approval.refund_id)
            assert refund is not None
            wanted = "approved" if body.decision == "approve" else "rejected"
            if approval.status != "pending":
                if approval.status == wanted:
                    # A duplicate submission of the same decision is harmless.
                    return 200, {**approval_view(approval, refund), "user_id": approval.user_id}
                raise Problem(409, "conflicting_decision", current=approval.status)
            if as_utc(approval.expires_at) <= utcnow():
                approval.status, refund.status = "expired", "expired"
                return 409, {"error": "approval_expired"}
            if (
                body.ride_id != approval.ride_id
                or body.amount_toman != approval.amount_toman
                or body.policy_version != approval.policy_version
                or approval.policy_version != POLICY.version
            ):
                raise Problem(409, "stale_decision")
            now = utcnow()
            approval.status, approval.decided_by, approval.decided_at = wanted, operator, now
            approval.note = body.note
            # The demo never moves money: approval only records the decision.
            refund.status = wanted
            ticket = await session.get(Ticket, refund.ticket_id)
            assert ticket is not None
            if wanted == "approved":
                ticket.status, ticket.resolution = "resolved", "refund_approved"
            else:
                ticket.status, ticket.resolution = "open", "refund_rejected"
            ticket.updated_at = now
            session.add(event(ticket, operator, f"refund_{wanted}", body.note or ""))
            return 200, {**approval_view(approval, refund), "user_id": approval.user_id}

        return await run_write(
            request,
            call,
            idempotency_key,
            "approvals.decide",
            {"approval_id": approval_id, **body.model_dump()},
            mutate,
        )

    @app.get("/internal/operator/tickets")
    async def operator_tickets(
        request: Request, call: Caller, queue: str | None = None
    ) -> JSONResponse:
        need(call, "tickets:read", "operator")

        async def read(session: AsyncSession) -> dict[str, Any]:
            query = select(Ticket)
            if queue:
                query = query.where(Ticket.queue == queue)
            tickets = (await session.scalars(query.order_by(Ticket.id).limit(100))).all()
            return {"tickets": [{**ticket_view(t), "user_id": t.user_id} for t in tickets]}

        return await run_read(request, call, "operator.tickets", {"queue": queue}, read)

    @app.get("/internal/operator/audit")
    async def operator_audit(request: Request, call: Caller, limit: int = 50) -> JSONResponse:
        need(call, "audit:read", "operator")

        async def read(session: AsyncSession) -> dict[str, Any]:
            rows = (
                await session.scalars(
                    select(AuditLog).order_by(AuditLog.id.desc()).limit(max(1, min(limit, 500)))
                )
            ).all()
            return {
                "entries": [
                    {
                        "id": r.id,
                        "at": iso(r.created_at),
                        "principal": r.principal,
                        "role": r.role,
                        "tool": r.tool,
                        "action": r.action,
                        "args_hash": r.args_hash,
                        "outcome": r.outcome,
                        "status": r.status_code,
                        "latency_ms": r.latency_ms,
                        "trace_id": r.trace_id,
                    }
                    for r in rows
                ]
            }

        return await run_read(request, call, "operator.audit", {"limit": limit}, read)

    return app


def app() -> FastAPI:
    """Uvicorn factory: ``uvicorn support_api.backend.app:app --factory``."""
    return create_backend_app()
