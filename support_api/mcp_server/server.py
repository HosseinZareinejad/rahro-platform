"""Rahro MCP server: scoped tools over the mock internal APIs.

Identity comes only from the verified bearer token, never from tool
arguments. Each tool checks its scope, then calls the backend with a new
delegation token for the same subject. Write tools need an ``operation_id``
in the request ``_meta``; the trusted agent workflow supplies it, so a model
cannot choose or reuse one.
"""

import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from ..security import (
    BACKEND_AUDIENCE,
    MCP_AUDIENCE,
    TokenError,
    check_secret,
    mint,
    verify,
)

LOGGER = logging.getLogger("rahro.mcp")
OPERATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_-]{7,79}$")
TRACE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PASSENGER_SCOPES = (
    "profile:read",
    "rides:read",
    "tickets:read",
    "tickets:write",
    "refunds:request",
    "refunds:read",
    "handoff:write",
)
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


@dataclass(frozen=True)
class McpSettings:
    token_secret: str
    backend_url: str
    backend_secret: str
    public_url: str = "http://127.0.0.1:8020/mcp"
    allowed_hosts: tuple[str, ...] = ("127.0.0.1:*", "localhost:*", "mcp:*")
    backend_timeout: float = 5.0

    @classmethod
    def from_env(cls) -> "McpSettings":
        hosts = os.getenv("MCP_ALLOWED_HOSTS", "127.0.0.1:*,localhost:*,mcp:*")
        return cls(
            check_secret(os.environ["MCP_TOKEN_SECRET"], "MCP_TOKEN_SECRET"),
            os.getenv("BACKEND_URL", "http://127.0.0.1:8030"),
            check_secret(os.environ["BACKEND_MCP_SECRET"], "BACKEND_MCP_SECRET"),
            os.getenv("MCP_PUBLIC_URL", "http://127.0.0.1:8020/mcp"),
            tuple(h.strip() for h in hosts.split(",") if h.strip()),
            float(os.getenv("MCP_BACKEND_TIMEOUT", "5")),
        )


class Verifier:
    def __init__(self, secret: str) -> None:
        self.secret = secret

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            who = verify(
                token,
                self.secret,
                audience=MCP_AUDIENCE,
                issuers={"rahro-api": frozenset({"passenger"})},
            )
        except TokenError as exc:
            LOGGER.info("mcp_auth_rejected reason=%s", exc)
            return None
        return AccessToken(
            token=token,
            client_id="rahro-api",
            scopes=sorted(who.scopes),
            expires_at=who.expires_at,
            subject=who.subject,
            claims={"role": who.role},
        )


@dataclass
class Backend:
    settings: McpSettings
    transport: httpx.AsyncBaseTransport | None = None
    http: httpx.AsyncClient | None = field(default=None, init=False)

    async def call(
        self,
        tool: str,
        scope: str,
        method: str,
        path: str,
        ctx: Context,  # type: ignore[type-arg]
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        write: bool = False,
    ) -> dict[str, Any]:
        token = get_access_token()
        if token is None or token.subject is None:
            raise ToolError("unauthenticated")
        meta = ctx.request_context.meta
        trace = str(getattr(meta, "trace_id", "") or "")
        trace = trace if TRACE_ID.fullmatch(trace) else "none"
        start = time.perf_counter()

        def log(outcome: str, status: int) -> None:
            LOGGER.info(
                "mcp_tool tool=%s subject=%s outcome=%s status=%s latency_ms=%.1f trace_id=%s",
                tool,
                token.subject,
                outcome,
                status,
                (time.perf_counter() - start) * 1000,
                trace,
            )

        if scope not in token.scopes:
            log("forbidden_scope", 403)
            return {"ok": False, "error": "forbidden_scope"}
        headers = {
            "Authorization": "Bearer "
            + mint(
                self.settings.backend_secret,
                issuer="rahro-mcp",
                audience=BACKEND_AUDIENCE,
                subject=token.subject,
                role="passenger",
                scopes=[scope],
                ttl_seconds=60,
            ),
            "X-Trace-ID": trace,
            "X-Rahro-Tool": tool,
        }
        if write:
            operation = str(getattr(meta, "operation_id", "") or "")
            if not OPERATION_ID.fullmatch(operation):
                log("operation_id_required", 400)
                return {"ok": False, "error": "operation_id_required"}
            headers["Idempotency-Key"] = operation
        assert self.http is not None
        try:
            response = await self.http.request(
                method, path, params=params, json=body, headers=headers
            )
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            log("backend_unavailable", 503)
            raise ToolError("backend_unavailable") from exc
        if response.status_code >= 500 or not isinstance(data, dict):
            log("backend_error", response.status_code)
            raise ToolError("backend_unavailable")
        log("ok" if response.status_code < 400 else str(data.get("error")), response.status_code)
        if response.status_code >= 400:
            return {"ok": False, **data, "status": response.status_code}
        return {
            "ok": True,
            "status": response.status_code,
            "replayed": response.headers.get("idempotent-replayed") == "true",
            "data": data,
        }


def build_server(settings: McpSettings, backend: Backend) -> FastMCP:
    server = FastMCP(
        "rahro-support",
        instructions=(
            "ابزارهای پشتیبانی رهرو. هر ابزار فقط به اطلاعات همان کاربری دسترسی دارد که "
            "توکن به نام او صادر شده است. هیچ ابزاری پرداخت انجام نمی‌دهد."
        ),
        token_verifier=Verifier(settings.token_secret),
        auth=AuthSettings(
            issuer_url="http://rahro-api.local",  # type: ignore[arg-type]
            resource_server_url=settings.public_url,  # type: ignore[arg-type]
            required_scopes=[],
            # Verifier already enforces aud=rahro-mcp, issuer and role on every token.
            validate_token_resource=False,
        ),
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(settings.allowed_hosts),
            allowed_origins=[],
        ),
    )

    @server.tool()
    async def get_user_profile(ctx: Context) -> dict[str, Any]:  # type: ignore[type-arg]
        """مشخصات حساب کاربر فعلی را با شمارهٔ تلفن پوشانده برمی‌گرداند."""
        return await backend.call(
            "get_user_profile", "profile:read", "GET", "/internal/me/profile", ctx
        )

    @server.tool()
    async def list_my_rides(
        ctx: Context,  # type: ignore[type-arg]
        limit: int = 10,
        status: Literal["cancelled", "completed"] | None = None,
    ) -> dict[str, Any]:
        """سفرهای اخیر همین کاربر را با هزینه‌ها و ارزیابی قانون لغو برمی‌گرداند."""
        params: dict[str, Any] = {"limit": max(1, min(limit, 20))}
        if status:
            params["status"] = status
        return await backend.call(
            "list_my_rides", "rides:read", "GET", "/internal/me/rides", ctx, params=params
        )

    @server.tool()
    async def get_ride(ctx: Context, ride_id: str) -> dict[str, Any]:  # type: ignore[type-arg]
        """جزئیات یک سفر همین کاربر. سفری که متعلق به کاربر نیست not_found برمی‌گرداند."""
        if not re.fullmatch(r"R[0-9]{1,8}", ride_id):
            return {"ok": False, "error": "not_found", "status": 404}
        return await backend.call(
            "get_ride", "rides:read", "GET", f"/internal/me/rides/{ride_id}", ctx
        )

    @server.tool()
    async def list_my_tickets(
        ctx: Context,  # type: ignore[type-arg]
        status: Literal["open", "pending_approval", "escalated", "resolved"] | None = None,
    ) -> dict[str, Any]:
        """درخواست‌های پشتیبانی همین کاربر."""
        params = {"status": status} if status else None
        return await backend.call(
            "list_my_tickets", "tickets:read", "GET", "/internal/me/tickets", ctx, params=params
        )

    @server.tool()
    async def create_ticket(
        ctx: Context,  # type: ignore[type-arg]
        category: Category,
        priority: Priority,
        summary: str,
        ride_id: str | None = None,
    ) -> dict[str, Any]:
        """یک درخواست پشتیبانی ثبت می‌کند. تکرار با همان operation_id همان تیکت را برمی‌گرداند."""
        body = {"category": category, "priority": priority, "summary": summary, "ride_id": ride_id}
        return await backend.call(
            "create_ticket",
            "tickets:write",
            "POST",
            "/internal/me/tickets",
            ctx,
            body=body,
            write=True,
        )

    @server.tool()
    async def set_ticket_status(
        ctx: Context,  # type: ignore[type-arg]
        ticket_id: int,
        status: Literal["resolved", "open"],
        user_confirmed: bool = False,
    ) -> dict[str, Any]:
        """فقط برای بستن تیکت سؤال عمومی پس از تأیید صریح کاربر یا بازگشایی آن."""
        body = {"status": status, "user_confirmed": user_confirmed}
        return await backend.call(
            "set_ticket_status",
            "tickets:write",
            "POST",
            f"/internal/me/tickets/{int(ticket_id)}/status",
            ctx,
            body=body,
            write=True,
        )

    @server.tool()
    async def request_refund(
        ctx: Context,  # type: ignore[type-arg]
        ride_id: str,
        ticket_id: int,
        reason: str,
    ) -> dict[str, Any]:
        """درخواست بازپرداخت را برای تصمیم اپراتور ثبت می‌کند. مبلغ از هزینهٔ ثبت‌شده محاسبه
        می‌شود و هیچ پرداختی انجام نمی‌شود."""
        body = {"ride_id": ride_id, "ticket_id": ticket_id, "reason": reason}
        return await backend.call(
            "request_refund",
            "refunds:request",
            "POST",
            "/internal/me/refunds",
            ctx,
            body=body,
            write=True,
        )

    @server.tool()
    async def get_approval(ctx: Context, approval_id: int) -> dict[str, Any]:  # type: ignore[type-arg]
        """وضعیت فعلی تصمیم اپراتور دربارهٔ یک درخواست بازپرداخت همین کاربر."""
        return await backend.call(
            "get_approval", "refunds:read", "GET", f"/internal/me/approvals/{int(approval_id)}", ctx
        )

    @server.tool()
    async def escalate_to_human(
        ctx: Context,  # type: ignore[type-arg]
        summary: str,
        reason: str,
        priority: Priority,
        category: Category = "human_request",
        ticket_id: int | None = None,
        ride_id: str | None = None,
    ) -> dict[str, Any]:
        """پرونده را به صف کارشناس انسانی می‌فرستد و تیکت را برمی‌گرداند."""
        body = {
            "summary": summary,
            "reason": reason,
            "priority": priority,
            "category": category,
            "ticket_id": ticket_id,
            "ride_id": ride_id,
        }
        return await backend.call(
            "escalate_to_human",
            "handoff:write",
            "POST",
            "/internal/me/escalations",
            ctx,
            body=body,
            write=True,
        )

    return server


def create_mcp_app(
    settings: McpSettings | None = None, transport: httpx.AsyncBaseTransport | None = None
) -> Starlette:
    config = settings or McpSettings.from_env()
    backend = Backend(config, transport)
    server = build_server(config, backend)
    inner = server.streamable_http_app()

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with httpx.AsyncClient(
            base_url=config.backend_url,
            timeout=httpx.Timeout(config.backend_timeout, connect=2),
            transport=transport,
            trust_env=False,
        ) as http:
            backend.http = http
            async with server.session_manager.run():
                yield

    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    app = Starlette(
        routes=[Route("/healthz", health), Mount("/", app=inner)],
        lifespan=lifespan,
    )
    app.state.mcp = server
    return app


def app() -> Starlette:
    """Uvicorn factory: ``uvicorn support_api.mcp_server.server:app --factory``."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    return create_mcp_app()


def tool_payload(result: Any) -> dict[str, Any]:
    """Decode a CallToolResult into the dict the tool returned."""
    if getattr(result, "structuredContent", None):
        content = result.structuredContent
        return dict(content.get("result", content)) if isinstance(content, dict) else {}
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if text:
            try:
                value = json.loads(text)
            except ValueError:
                return {"ok": False, "error": text[:80]}
            return value if isinstance(value, dict) else {}
    return {}
