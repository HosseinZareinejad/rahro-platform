import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import anyio
import httpx

MAX_EVENT = 256 << 10
MAX_DRAFT = 16 << 10


class GatewayError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class GatewayDraft:
    content: str
    provider: str
    first_event_ms: float | None = None
    usage: dict[str, int] | None = None


async def event_data(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    line = bytearray()
    fields: list[bytes] = []
    size = 0
    async for chunk in chunks:
        for index, part in enumerate(chunk.split(b"\n")):
            if index:
                complete = bytes(line).removesuffix(b"\r")
                line.clear()
                if not complete:
                    if fields:
                        yield b"\n".join(fields)
                        fields.clear()
                    size = 0
                else:
                    key, _, value = complete.partition(b":")
                    if key == b"data":
                        fields.append(value.removeprefix(b" "))
            size += len(part) + int(index > 0)
            if size > MAX_EVENT:
                raise GatewayError("invalid_model_stream")
            line.extend(part)
    if line or fields:
        raise GatewayError("incomplete_model_stream")


class GatewayClient:
    def __init__(self, http: httpx.AsyncClient, model: str, deadline: float) -> None:
        self.http = http
        self.model = model
        self.deadline = deadline

    async def draft(
        self,
        system_fixture: str,
        message: str,
        request_id: str,
        *,
        response_format: dict[str, Any] | None = None,
        max_tokens: int | None = None,
    ) -> GatewayDraft:
        payload: dict[str, Any] = {
            "model": self.model,
            "stream": True,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system_fixture},
                {"role": "user", "content": message},
            ],
        }
        if response_format is not None:
            payload.update(response_format=response_format, stream_options={"include_usage": True})
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        start = time.perf_counter()
        try:
            with anyio.fail_after(self.deadline):
                async with self.http.stream(
                    "POST", "chat/completions", json=payload, headers={"X-Request-ID": request_id}
                ) as response:
                    if response.status_code == 504:
                        raise GatewayError("gateway_timeout")
                    if response.status_code != 200:
                        raise GatewayError("gateway_unavailable")
                    if (
                        response.headers.get("content-type", "").split(";", 1)[0]
                        != "text/event-stream"
                    ):
                        raise GatewayError("invalid_model_stream")
                    if response.headers.get("x-request-id") != request_id:
                        raise GatewayError("invalid_gateway_correlation")
                    return await self._read_draft(response, start)
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise GatewayError("gateway_timeout") from exc
        except httpx.RequestError as exc:
            raise GatewayError("gateway_unavailable") from exc

    async def _read_draft(self, response: httpx.Response, start: float) -> GatewayDraft:
        pieces: list[str] = []
        size = 0
        stopped = False
        first_event_ms = None
        usage = None
        async for data in event_data(response.aiter_bytes()):
            if data == b"[DONE]":
                if not stopped or not pieces:
                    raise GatewayError("incomplete_model_stream")
                return GatewayDraft(
                    "".join(pieces),
                    response.headers.get("x-gateway-provider", ""),
                    first_event_ms,
                    usage,
                )
            if not data:
                continue
            try:
                event = json.loads(data)
            except (ValueError, RecursionError) as exc:
                raise GatewayError("invalid_model_stream") from exc
            choices = event.get("choices") if isinstance(event, dict) else None
            if isinstance(event, dict) and isinstance(event.get("usage"), dict):
                counts = {
                    key: event["usage"].get(key)
                    for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                }
                if all(type(value) is int and value >= 0 for value in counts.values()):
                    usage = counts
            if choices == []:
                continue
            if stopped or not isinstance(choices, list) or len(choices) != 1:
                raise GatewayError("invalid_model_stream")
            choice = choices[0]
            if (
                not isinstance(choice, dict)
                or type(choice.get("index")) is not int
                or choice["index"] != 0
            ):
                raise GatewayError("invalid_model_stream")
            delta = choice.get("delta")
            content = delta.get("content") if isinstance(delta, dict) else None
            if (
                not isinstance(delta, dict)
                or delta.keys() - {"role", "content"}
                or (content is not None and not isinstance(content, str))
            ):
                raise GatewayError("invalid_model_stream")
            if content:
                if first_event_ms is None:
                    first_event_ms = round((time.perf_counter() - start) * 1000, 3)
                try:
                    size += len(content.encode("utf-8"))
                except UnicodeEncodeError as exc:
                    raise GatewayError("invalid_model_stream") from exc
                if size > MAX_DRAFT:
                    raise GatewayError("draft_too_large")
                pieces.append(content)
            finish = choice.get("finish_reason")
            if finish is not None:
                if finish != "stop":
                    raise GatewayError("incomplete_model_stream")
                stopped = True
        raise GatewayError("incomplete_model_stream")
