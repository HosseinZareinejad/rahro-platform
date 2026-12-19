"""Verify the live fixture stack from inside the API container."""

import argparse
import json
import os
import time

import httpx

from support_api.contracts import load_fixture

CASES = {
    "normal": ("mock-a", None),
    "failure": ("mock-b", None),
    "stopped": ("mock-b", None),
    "timeout": ("mock-b", None),
    "rate_limit": ("mock-b", None),
    "early_close": ("mock-b", None),
    "cut": (None, "incomplete_model_stream"),
    "rejected": (None, "gateway_unavailable"),
    "exhausted": (None, "gateway_unavailable"),
    "all_timeout": (None, "gateway_timeout"),
    "cancel": (None, None),
}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def events(text: str) -> list[tuple[str, dict]]:
    result = []
    for frame in text.strip().split("\n\n"):
        event, data = frame.split("\n", 1)
        require(
            event.startswith("event: ") and data.startswith("data: "), "Malformed chat SSE event"
        )
        result.append((event[7:], json.loads(data[6:])))
    return result


def stats(client: httpx.Client, host: str) -> dict[str, int]:
    result = client.get(f"http://{host}:8081/stats")
    result.raise_for_status()
    return result.json()


def wait_for_counter(
    client: httpx.Client,
    counter: str,
    expected: int,
    budget: float,
) -> None:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        if stats(client, "mock-a")[counter] >= expected:
            return
        time.sleep(0.02)
    raise RuntimeError(f"mock-a did not observe {counter}")


def smoke(case: str, show: bool) -> dict[str, object]:
    fixture = load_fixture()
    origin = "http://127.0.0.1:8000"
    auth = {"Authorization": f"Bearer {os.environ['CHAT_KEY']}"}
    payload = {"message": fixture.questions[0]}
    wanted_provider, wanted_error = CASES[case]
    with httpx.Client(timeout=12, trust_env=False) as client:
        client.get(origin + "/healthz").raise_for_status()
        client.get(origin + "/readyz").raise_for_status()
        require(client.post(origin + "/chat", json=payload).status_code == 401, "Chat auth failed")
        require(
            client.get("http://gateway:8080/v1/models").status_code == 401, "Gateway auth failed"
        )
        backup_before = stats(client, "mock-b")["requests"]
        primary_before = stats(client, "mock-a") if case != "stopped" else None
        if case == "cancel":
            require(primary_before is not None, "Primary stats missing")
            assert primary_before is not None
            with client.stream("POST", origin + "/chat", json=payload, headers=auth) as response:
                response.raise_for_status()
                lines = response.iter_lines()
                require(
                    next(lines) == "event: meta",
                    "First event did not arrive while provider stalled",
                )
                wait_for_counter(client, "requests", primary_before["requests"] + 1, 1)
                request_id = response.headers["x-request-id"]
            # The primary's attempt deadline is 2s. Observe cancellation sooner.
            wait_for_counter(client, "canceled", primary_before["canceled"] + 1, 1)
            require(
                stats(client, "mock-b")["requests"] == backup_before,
                "Cancellation started fallback",
            )
            return {"case": case, "trace_id": request_id, "upstream_cancelled": True}

        response = client.post(origin + "/chat", json=payload, headers=auth)
        response.raise_for_status()
        transcript = events(response.text)
        request_id = response.headers["x-request-id"]
        require(
            transcript[0] == ("meta", {"trace_id": request_id, "mode": "fixture"}),
            "Trace ID mismatch",
        )
        labels = [event for event, _ in transcript]
        data = dict(transcript)
        if wanted_error:
            require(
                labels == ["meta", "status", "error"], "Partial draft or wrong events after error"
            )
            require(data["error"] == {"code": wanted_error}, "Unexpected terminal error")
        else:
            require(
                labels == ["meta", "status", "citations", "token", "done"], "Wrong success events"
            )
            require(data["done"]["provider"] == wanted_provider, "Unexpected provider")
            require(data["token"]["delta"] == fixture.grounded_answer.answer, "Wrong Persian reply")
            require(
                data["citations"]["items"]
                == [c.model_dump() for c in fixture.grounded_answer.citations],
                "Wrong or stale citation",
            )
        backup_expected = case in {
            "failure",
            "stopped",
            "timeout",
            "rate_limit",
            "early_close",
            "exhausted",
            "all_timeout",
        }
        require(
            stats(client, "mock-b")["requests"] == backup_before + int(backup_expected),
            "Unexpected backup request count",
        )
        if primary_before is not None:
            after = stats(client, "mock-a")
            require(
                after["requests"] == primary_before["requests"] + 1,
                "Primary attempt count mismatch",
            )
            if case in {"timeout", "all_timeout"}:
                wait_for_counter(client, "canceled", primary_before["canceled"] + 1, 1)
        if case == "normal":
            unknown = client.post(
                origin + "/chat", headers=auth, json={"message": "سیاست سفر ماهانه چیست؟"}
            )
            unknown.raise_for_status()
            reply = dict(events(unknown.text))
            require(
                reply["done"]["abstain"] and reply["citations"]["items"] == [],
                "Expected abstention",
            )
        result: dict[str, object] = {
            "case": case,
            "trace_id": request_id,
            "events": labels,
            "provider": wanted_provider,
            "error": wanted_error,
            "backup_attempted": backup_expected,
        }
        if show:
            result["transcript"] = transcript
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=CASES, nargs="?", default="normal")
    parser.add_argument("--show", action="store_true")
    args = parser.parse_args()
    print(json.dumps(smoke(args.case, args.show), ensure_ascii=False))
