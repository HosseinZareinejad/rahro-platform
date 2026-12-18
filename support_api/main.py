import hmac
import json
import logging
import math
import os
import re
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from .contracts import ChatInput, load_fixture
from .gateway_client import GatewayClient, GatewayError

MAX_REQUEST = 24 << 10
PROVIDER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
LOGGER = logging.getLogger("uvicorn.error")


@dataclass(frozen=True)
class Settings:
    gateway_url: str
    gateway_key: str
    chat_key: str
    alias: str = "support-default"
    deadline: float = 10.0

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            os.getenv("LLM_BASE_URL", "http://127.0.0.1:8080/v1"),
            os.environ["GATEWAY_KEY"],
            os.environ["CHAT_KEY"],
            os.getenv("LLM_MODEL", "support-default"),
            float(os.getenv("CHAT_DEADLINE_SECONDS", "10")),
        )

    def __post_init__(self) -> None:
        url = httpx.URL(self.gateway_url)
        if (
            url.scheme not in {"http", "https"}
            or not url.host
            or url.userinfo
            or url.query
            or url.fragment
        ):
            raise ValueError(
                "LLM_BASE_URL requires an HTTP(S) URL with no credentials, query or fragment"
            )
        if any(
            not secret or any(not 33 <= ord(c) <= 126 for c in secret)
            for secret in (self.gateway_key, self.chat_key)
        ):
            raise ValueError("configure ASCII CHAT_KEY and GATEWAY_KEY without whitespace")
        if self.chat_key == self.gateway_key:
            raise ValueError("use distinct chat and gateway keys")
        if (
            not PROVIDER_NAME.fullmatch(self.alias)
            or not math.isfinite(self.deadline)
            or not 0 < self.deadline <= 130
        ):
            raise ValueError(
                "configure a valid model alias and deadline between zero and 130 seconds"
            )


class ChatStream(StreamingResponse):
    def __init__(self, events: AsyncGenerator[bytes, None], request_id: str) -> None:
        self.events = events
        super().__init__(
            events,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "X-Request-ID": request_id,
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Monitor disconnect even when the upstream has stalled between events.
        async with anyio.create_task_group() as tasks:

            async def monitor_disconnect() -> None:
                await self.listen_for_disconnect(receive)
                tasks.cancel_scope.cancel()

            tasks.start_soon(monitor_disconnect)
            try:
                await self.stream_response(send)
            except OSError:
                # ASGI may report the same disconnect as a failed write.
                pass
            finally:
                tasks.cancel_scope.cancel()
                with anyio.CancelScope(shield=True):
                    await self.events.aclose()


def encode_event(event: str, payload: dict[str, object]) -> bytes:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {data}\n\n".encode()


def error_response(status: int, code: str, request_id: str) -> JSONResponse:
    headers = {"X-Request-ID": request_id, "Cache-Control": "no-store"}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse({"error": {"code": code}}, status_code=status, headers=headers)


def create_app(
    settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    fixture = load_fixture()
    fixture_payload = fixture.model_dump_json()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        config = settings or Settings.from_env()
        async with httpx.AsyncClient(
            base_url=config.gateway_url.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {config.gateway_key}"},
            timeout=httpx.Timeout(config.deadline, connect=min(config.deadline, 2.0)),
            transport=transport,
            trust_env=False,
        ) as http:
            app.state.chat_key = config.chat_key
            app.state.gateway = GatewayClient(http, config.alias, config.deadline)
            yield

    app = FastAPI(title="Rahro Support API", version="0.1.0", lifespan=lifespan)

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def ready(request: Request) -> JSONResponse:
        client: GatewayClient = request.app.state.gateway
        try:
            with anyio.fail_after(1):
                result = await client.http.get("models")
                models = result.json().get("data", []) if result.status_code == 200 else []
                if any(
                    isinstance(model, dict) and model.get("id") == client.model for model in models
                ):
                    return JSONResponse({"status": "ready"})
        except (httpx.HTTPError, TimeoutError, ValueError, AttributeError, TypeError):
            pass
        return JSONResponse({"status": "gateway_unavailable"}, status_code=503)

    @app.post(
        "/chat",
        responses={
            200: {"content": {"text/event-stream": {}}},
            400: {"description": "Invalid chat body"},
            401: {"description": "Chat bearer key required"},
            413: {"description": "Chat body too large"},
            415: {"description": "Expected JSON media type"},
        },
        response_class=Response,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": ChatInput.model_json_schema()}},
            }
        },
    )
    async def chat(request: Request) -> Response:
        request_id = uuid.uuid4().hex
        given = request.headers.get("authorization", "")
        expected = f"Bearer {request.app.state.chat_key}"
        if not hmac.compare_digest(given.encode(), expected.encode()):
            return error_response(401, "unauthorized", request_id)
        if (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/json"
        ):
            return error_response(415, "unsupported_media_type", request_id)
        body = bytearray()
        try:
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_REQUEST:
                    return error_response(413, "request_too_large", request_id)
                body.extend(chunk)
        except ClientDisconnect:
            return Response(status_code=499)
        try:
            chat_input = ChatInput.model_validate_json(body)
        except ValidationError:
            return error_response(400, "invalid_request", request_id)

        async def events() -> AsyncGenerator[bytes, None]:
            start = time.perf_counter()
            yield encode_event("meta", {"trace_id": request_id, "mode": "fixture"})
            yield encode_event("status", {"stage": "generating"})
            client: GatewayClient = request.app.state.gateway
            try:
                draft = await client.draft(fixture_payload, chat_input.message, request_id)
                answer = fixture.validate_answer(draft.content, chat_input.message)
            except GatewayError as exc:
                LOGGER.info("chat_failed trace_id=%s code=%s", request_id, exc.code)
                yield encode_event("error", {"code": exc.code})
                return
            except ValueError:
                LOGGER.info("chat_failed trace_id=%s code=grounding_rejected", request_id)
                yield encode_event("error", {"code": "grounding_rejected"})
                return
            provider = draft.provider if PROVIDER_NAME.fullmatch(draft.provider) else None
            LOGGER.info(
                "chat_completed trace_id=%s provider=%s abstain=%s",
                request_id,
                provider,
                answer.abstain,
            )
            yield encode_event(
                "citations", {"items": [source.model_dump() for source in answer.citations]}
            )
            yield encode_event("token", {"delta": answer.answer})
            yield encode_event(
                "done",
                {
                    "provider": provider,
                    "abstain": answer.abstain,
                    "abstain_reason": answer.abstain_reason,
                    "latency_ms": round((time.perf_counter() - start) * 1000, 3),
                    "usage": None,
                    "cost_usd": None,
                },
            )

        return ChatStream(events(), request_id)

    return app


app = create_app()
