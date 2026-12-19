"""Drive one support conversation and save its Langfuse traces (sanitized) as evidence.

python -m scripts.record_traces --output results/phase5/langfuse
"""

import argparse
import json
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

API = "http://127.0.0.1:8000"
LANGFUSE = "http://127.0.0.1:3001"
AUTH = ("pk-lf-rahro-local", "sk-lf-rahro-local")
KEY = {"Authorization": "Bearer rahro-local-chat-a"}
OPERATOR = {"Authorization": "Bearer rahro-local-operator"}


def chat(client: httpx.Client, message: str, conversation: str | None) -> dict[str, Any]:
    body: dict[str, Any] = {"message": message} | (
        {"conversation_id": conversation} if conversation else {}
    )
    response = client.post("/chat", json=body, headers=KEY | {"Idempotency-Key": uuid.uuid4().hex})
    events = []
    for block in response.text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in lines:
            events.append((lines["event"], json.loads(lines["data"])))
    return {"message": message, "events": events}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("results/local/phase5/langfuse"))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    turns = []
    with httpx.Client(base_url=API, timeout=60, trust_env=False) as client:
        conv = None
        for message in [
            "سفرمو یه دقیقه بعد از قبول راننده لغو کردم، چرا پول کم شد؟ شمارهٔ من ۰۹۱۲۳۴۵۶۷۸۹ است",
            "اولی",
            "درخواست بررسی ثبت کن",
            "درخواست بازگشت وجه بده",
        ]:
            turn = chat(client, message, conv)
            conv = conv or next(d for e, d in turn["events"] if e == "meta")["conversation_id"]
            turns.append(turn)
        pending = client.get("/operator/approvals", headers=OPERATOR).json()["approvals"][-1]
        decision = {k: pending[k] for k in ("ride_id", "amount_toman", "policy_version")} | {
            "decision": "approve"
        }
        operator = client.post(
            f"/operator/approvals/{pending['approval_id']}", json=decision, headers=OPERATOR
        ).json()
        turns.append(chat(client, "می‌خوام با پشتیبان صحبت کنم", conv))
    trace_ids = [next(d for e, d in t["events"] if e == "meta")["trace_id"] for t in turns]
    time.sleep(8)  # exporter batches every second; Langfuse ingests asynchronously
    with httpx.Client(base_url=LANGFUSE, auth=AUTH, timeout=20) as lf:
        traces = [lf.get(f"/api/public/traces/{tid}").json() for tid in trace_ids]
        session = lf.get(
            "/api/public/traces", params={"sessionId": f"conv_{conv}", "limit": 50}
        ).json()
    summary = []
    for trace in traces:
        observations = sorted(trace.get("observations", []), key=lambda o: o["startTime"])
        summary.append(
            {
                "trace_id": trace.get("id"),
                "name": trace.get("name"),
                "user_id": trace.get("userId"),
                "session_id": trace.get("sessionId"),
                "input": trace.get("input"),
                "output": trace.get("output"),
                "tags": trace.get("tags"),
                "metadata": trace.get("metadata"),
                "scores": [
                    {"name": s["name"], "value": s["value"]} for s in trace.get("scores", [])
                ],
                "observations": [
                    {
                        "type": o["type"],
                        "name": o["name"],
                        "start": o["startTime"],
                        "end": o.get("endTime"),
                        "level": o.get("level"),
                        "model": o.get("model"),
                        "usage": {
                            k: o.get("usage", {}).get(k) for k in ("input", "output", "total")
                        }
                        if o.get("usage")
                        else None,
                        "metadata": o.get("metadata"),
                    }
                    for o in observations
                ],
            }
        )
    raw = json.dumps(summary, ensure_ascii=False)
    report = {
        "conversation_turns": len(turns),
        "trace_ids_match_stream_meta": [s["trace_id"] for s in summary] == trace_ids,
        "raw_phone_in_traces": "09123456789" in raw or "۰۹۱۲۳۴۵۶۷۸۹" in raw,
        "real_user_id_in_traces": "passenger-a" in raw,
        "session_trace_names": sorted(t["name"] for t in session.get("data", [])),
        "operator_decision": operator,
    }
    (args.output / "traces.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    (args.output / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
