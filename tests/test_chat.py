import json
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack

import httpx
import pytest

from support_api.contracts import load_fixture
from support_api.main import Settings, create_app

FIXTURE = load_fixture()
AUTH = {"Authorization": "Bearer test-chat"}
pytestmark = pytest.mark.anyio


def decode_events(text: str) -> list[tuple[str, dict]]:
    return [
        (lines[0].removeprefix("event: "), json.loads(lines[1].removeprefix("data: ")))
        for event in text.strip().split("\n\n")
        if (lines := event.splitlines())
    ]


def model_stream(text: str, *, done: bool = True, finish: str = "stop") -> bytes:
    parts = [
        {"index": 0, "delta": {"role": "assistant"}, "finish_reason": None},
        {"index": 0, "delta": {"content": text}, "finish_reason": None},
        {"index": 0, "delta": {}, "finish_reason": finish},
    ]
    transcript = "".join(
        f"data: {json.dumps({'choices': [part]}, ensure_ascii=False)}\r\n\r\n" for part in parts
    )
    if done:
        transcript += 'data: {"choices":[],"usage":{"total_tokens":12}}\r\n\r\ndata: [DONE]\r\n\r\n'
    return transcript.encode()


class FragmentedStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self):
        for offset in range(0, len(self.data), 7):
            yield self.data[offset : offset + 7]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def client_for() -> AsyncIterator[Callable]:
    opened = AsyncExitStack()

    async def make_client(
        body: bytes,
        *,
        status: int = 200,
        correlate: bool = True,
        media_type: str = "text/event-stream; charset=utf-8",
    ) -> tuple[httpx.AsyncClient, list[httpx.Request]]:
        requests: list[httpx.Request] = []

        def responder(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            assert request.headers["authorization"] == "Bearer test-gateway"
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "support-default"}]})
            assert request.url.path == "/v1/chat/completions"
            headers = {"content-type": media_type, "x-gateway-provider": "mock-a"}
            if correlate:
                headers["x-request-id"] = request.headers["x-request-id"]
            return httpx.Response(status, headers=headers, stream=FragmentedStream(body))

        app = create_app(
            Settings("http://gateway/v1", "test-gateway", "test-chat"),
            httpx.MockTransport(responder),
        )
        await opened.enter_async_context(app.router.lifespan_context(app))
        client = await opened.enter_async_context(
            httpx.AsyncClient(
                base_url="http://support",
                transport=httpx.ASGITransport(app=app),
            )
        )
        return client, requests

    async with opened:
        yield make_client


async def test_grounded_answer_with_fragmented_stream_and_correlation(client_for):
    client, requests = await client_for(model_stream(FIXTURE.grounded_answer.model_dump_json()))
    response = await client.post(
        "/chat", json={"message": " " + FIXTURE.questions[0] + " "}, headers=AUTH
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = decode_events(response.text)
    assert [name for name, _ in events] == ["meta", "status", "citations", "token", "done"]
    assert events[0][1] == {"trace_id": response.headers["x-request-id"], "mode": "fixture"}
    assert requests[0].headers["x-request-id"] == response.headers["x-request-id"]
    assert json.loads(requests[0].content)["messages"][-1]["content"] == FIXTURE.questions[0]
    assert events[2][1]["items"] == [
        citation.model_dump() for citation in FIXTURE.grounded_answer.citations
    ]
    assert events[3][1]["delta"] == FIXTURE.grounded_answer.answer
    assert events[4][1]["provider"] == "mock-a"
    assert events[4][1]["usage"] is None


async def test_abstention(client_for):
    client, _ = await client_for(model_stream(FIXTURE.abstention.model_dump_json()))
    response = await client.post(
        "/chat", json={"message": "در مورد موضوع دیگری سؤال دارم."}, headers=AUTH
    )
    events = dict(decode_events(response.text))
    assert events["citations"]["items"] == []
    assert events["done"]["abstain"]


@pytest.mark.parametrize(
    ("body", "options", "error"),
    [
        (
            model_stream(FIXTURE.grounded_answer.model_dump_json(), done=False),
            {},
            "incomplete_model_stream",
        ),
        (
            model_stream(FIXTURE.grounded_answer.model_dump_json(), finish="length"),
            {},
            "incomplete_model_stream",
        ),
        (b"data: [DONE]\n\n", {}, "incomplete_model_stream"),
        (b"data: {\n\n", {}, "invalid_model_stream"),
        (b"data: " + b"x" * (257 << 10) + b"\n\n", {}, "invalid_model_stream"),
        (model_stream("x" * (17 << 10)), {}, "draft_too_large"),
        (model_stream('{"answer":"leak this draft"}'), {}, "grounding_rejected"),
        (
            model_stream(
                FIXTURE.grounded_answer.model_dump_json().replace("دو دقیقه", "یک دقیقه", 1)
            ),
            {},
            "grounding_rejected",
        ),
        (
            model_stream(
                FIXTURE.grounded_answer.model_dump_json().replace("WINDOW_v2", "WINDOW_v1")
            ),
            {},
            "grounding_rejected",
        ),
        (b"", {"status": 504}, "gateway_timeout"),
        (b"private error details", {"status": 502}, "gateway_unavailable"),
        (b"", {"correlate": False}, "invalid_gateway_correlation"),
        (b"", {"media_type": "application/json"}, "invalid_model_stream"),
    ],
    ids=[
        "missing-done",
        "truncated-finish",
        "empty-stream",
        "malformed-event",
        "oversize-event",
        "oversize-draft",
        "schema",
        "unsupported-claim",
        "stale-citation",
        "gateway-timeout",
        "gateway-error",
        "bad-correlation",
        "bad-content-type",
    ],
)
async def test_invalid_or_incomplete_draft_never_leaks(client_for, body, options, error):
    client, _ = await client_for(body, **options)
    response = await client.post("/chat", json={"message": FIXTURE.questions[0]}, headers=AUTH)
    events = decode_events(response.text)
    assert [name for name, _ in events] == ["meta", "status", "error"]
    assert events[-1][1] == {"code": error}
    assert "leak this draft" not in response.text and "private error details" not in response.text


async def test_request_validation_and_readiness(client_for):
    client, requests = await client_for(b"")
    assert (await client.get("/healthz")).json() == {"status": "ok"}
    assert requests == []
    assert (await client.get("/readyz")).json() == {"status": "ready"}
    assert (await client.post("/chat", json={"message": "test"})).status_code == 401
    assert (await client.post("/chat", content="test", headers=AUTH)).status_code == 415
    assert (await client.post("/chat", json={"message": " "}, headers=AUTH)).status_code == 400
    assert (
        await client.post("/chat", json={"message": "ok", "user_id": "other"}, headers=AUTH)
    ).status_code == 400
    assert (
        await client.post("/chat", json={"message": "x" * 4001}, headers=AUTH)
    ).status_code == 400
    assert (
        await client.post(
            "/chat", content=b"a" * (25 << 10), headers={**AUTH, "Content-Type": "application/json"}
        )
    ).status_code == 413
    assert len(requests) == 1
