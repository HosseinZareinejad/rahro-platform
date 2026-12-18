"""Verify RAG streaming over HTTP and record a synthetic transcript."""

import argparse
import json
import os
from pathlib import Path
from typing import Any

import httpx


def decode(response: httpx.Response) -> list[tuple[str, dict[str, Any]]]:
    response.raise_for_status()
    events = []
    for frame in response.text.strip().split("\n\n"):
        name, data = frame.split("\n", 1)
        if not name.startswith("event: ") or not data.startswith("data: "):
            raise RuntimeError("expected named JSON SSE")
        events.append((name[7:], json.loads(data[6:])))
    if events[0][1].get("trace_id") != response.headers.get("x-request-id"):
        raise RuntimeError("request correlation is missing")
    return events


def run(case: str) -> dict[str, object]:
    base = os.getenv("RAG_CHAT_URL", "http://127.0.0.1:8000")
    key = os.getenv("CHAT_KEY", "rahro-local-chat")
    auth = {"Authorization": f"Bearer {key}"}
    known = "لغو سفر تا چند دقیقه پس از تخصیص راننده رایگان است؟"
    unknown = "تعرفهٔ لباس فضانوردی برای سفر بین‌سیاره‌ای چیست؟"
    with httpx.Client(base_url=base, timeout=70, trust_env=False) as client:
        client.get("/healthz").raise_for_status()
        readiness = client.get("/readyz").status_code
        if readiness != (200 if case == "normal" else 503):
            raise RuntimeError(f"unexpected readiness status {readiness}")
        one = decode(client.post("/chat", json={"message": known}, headers=auth))
        data = dict(one)
        if case != "normal":
            expected = "qdrant_unavailable" if case == "qdrant-outage" else "embedding_unavailable"
            if [event for event, _ in one] != ["meta", "status", "error"] or data["error"][
                "code"
            ] != expected:
                raise RuntimeError("dependency failure leaked a partial answer or wrong code")
            return {"case": case, "readiness": readiness, "transcript": one}
        if data.get("done", {}).get("abstain") or not any(
            item["fact_id"] == "cancel-window"
            and item["version"] == 2
            and item["quote"] == "لغو سفر تا دو دقیقه پس از تخصیص راننده رایگان است."
            for item in data["citations"]["items"]
        ):
            raise RuntimeError("active policy citation missing")
        two = decode(client.post("/chat", json={"message": unknown}, headers=auth))
        no_evidence = dict(two)
        if not no_evidence.get("done", {}).get("abstain") or no_evidence["citations"]["items"]:
            raise RuntimeError("expected abstention without a citation")
        client.get("/metrics").raise_for_status()
        return {"case": case, "readiness": readiness, "answer": one, "abstention": two}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--case", default="normal", choices=["normal", "qdrant-outage", "model-outage"]
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    data = run(args.case)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(f"PASS {args.case}")
