"""Record the phase 3 acceptance cases against the running Compose agent profile.

Usage (stack from compose.yaml + compose.agent.yaml, optionally compose.rag.yaml):

    python -m scripts.verify_phase3 --output results/phase3/live --project rahro-agent

The script talks to the public API on 127.0.0.1:8000 and the MCP endpoint on
127.0.0.1:8020. It restarts the API container while a refund waits for an
operator, and stops both mock providers to show the handoff summary fallback.
Every check is recorded with its observation; the exit code is non-zero when
any check fails.
"""

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

from support_api.mcp_server.server import PASSENGER_SCOPES
from support_api.security import MCP_AUDIENCE, mint

API = os.getenv("VERIFY_API", "http://127.0.0.1:8000")
MCP = os.getenv("VERIFY_MCP", "http://127.0.0.1:8020/mcp")
KEY_A = os.getenv("VERIFY_KEY_A", "rahro-local-chat-a")
KEY_B = os.getenv("VERIFY_KEY_B", "rahro-local-chat-b")
OPERATOR = os.getenv("VERIFY_OPERATOR", "rahro-local-operator")
MCP_SECRET = os.getenv("MCP_TOKEN_SECRET", "rahro-local-mcp-token-secret-000000000000")
OPENING = "سفرمو یه دقیقه بعد از قبول راننده لغو کردم، چرا پول کم شد؟"


def events(raw: str) -> list[dict[str, Any]]:
    found = []
    for block in raw.strip().split("\n\n"):
        name = data = ""
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
        if name:
            found.append({"event": name, "data": json.loads(data)})
    return found


class Recorder:
    def __init__(self, compose: list[str]) -> None:
        self.http = httpx.Client(base_url=API, timeout=60, trust_env=False)
        self.compose = compose
        self.checks: list[dict[str, Any]] = []
        self.transcript: list[dict[str, Any]] = []

    def chat(
        self,
        message: str,
        key: str = KEY_A,
        conversation: str | None = None,
        idem: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"message": message}
        if conversation:
            body["conversation_id"] = conversation
        idem = idem or uuid.uuid4().hex
        start = time.perf_counter()
        response = self.http.post(
            "/chat", json=body, headers={"Authorization": f"Bearer {key}", "Idempotency-Key": idem}
        )
        turn = {
            "user": "passenger-a" if key == KEY_A else "passenger-b",
            "message": message,
            "status": response.status_code,
            "replayed": response.headers.get("idempotent-replayed") == "true",
            "client_ms": round((time.perf_counter() - start) * 1000, 1),
            "events": events(response.text) if response.status_code == 200 else [],
            "error": None if response.status_code == 200 else response.json(),
        }
        self.transcript.append(turn)
        return turn

    def operator(self, method: str, path: str, **kw: Any) -> httpx.Response:
        return self.http.request(
            method, path, headers={"Authorization": f"Bearer {OPERATOR}"}, **kw
        )

    def conversation(self, conv: str, key: str = KEY_A) -> httpx.Response:
        return self.http.get(f"/conversations/{conv}", headers={"Authorization": f"Bearer {key}"})

    def check(self, name: str, ok: bool, observed: Any) -> None:
        self.checks.append({"check": name, "passed": bool(ok), "observed": observed})
        print(("PASS " if ok else "FAIL ") + name, flush=True)

    def docker(self, *args: str) -> None:
        subprocess.run([*self.compose, *args], check=True, capture_output=True)

    def wait_ready(self, timeout: float = 60) -> float:
        start = time.perf_counter()
        while time.perf_counter() - start < timeout:
            try:
                if self.http.get("/readyz", timeout=2).status_code == 200:
                    return round(time.perf_counter() - start, 2)
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        raise RuntimeError("API did not become ready")


def get(turn: dict[str, Any], name: str) -> dict[str, Any]:
    return next((e["data"] for e in turn["events"] if e["event"] == name), {})


def text(turn: dict[str, Any]) -> str:
    return "".join(e["data"]["delta"] for e in turn["events"] if e["event"] == "token")


def mcp_discovery(rec: Recorder) -> None:
    """Raw JSON-RPC over streamable HTTP, the same exchange MCP Inspector performs."""
    token = mint(
        MCP_SECRET,
        issuer="rahro-api",
        audience=MCP_AUDIENCE,
        subject="passenger-a",
        role="passenger",
        scopes=PASSENGER_SCOPES,
    )
    headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }
    with httpx.Client(timeout=10, trust_env=False) as client:
        unauthenticated = client.post(
            MCP, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers
        )
        wrong = mint(
            MCP_SECRET,
            issuer="rahro-api",
            audience="rahro-backend",
            subject="passenger-a",
            role="passenger",
            scopes=PASSENGER_SCOPES,
        )
        wrong_audience = client.post(
            MCP,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers=headers | {"Authorization": f"Bearer {wrong}"},
        )
        auth = headers | {"Authorization": f"Bearer {token}"}
        init = client.post(
            MCP,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "verify", "version": "1"},
                },
            },
            headers=auth,
        )
        tools = client.post(
            MCP, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=auth
        )
        call = client.post(
            MCP,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_ride", "arguments": {"ride_id": "R2"}},
            },
            headers=auth,
        )
        metadata = client.get(MCP.replace("/mcp", "/.well-known/oauth-protected-resource/mcp"))
    listed = tools.json()["result"]["tools"]
    record = {
        "unauthenticated_status": unauthenticated.status_code,
        "www_authenticate": unauthenticated.headers.get("www-authenticate"),
        "wrong_audience_status": wrong_audience.status_code,
        "server": init.json()["result"]["serverInfo"],
        "protocol": init.json()["result"]["protocolVersion"],
        "tools": [
            {"name": t["name"], "required": t["inputSchema"].get("required", [])} for t in listed
        ],
        "foreign_ride_call": call.json()["result"].get("structuredContent"),
        "protected_resource_metadata": metadata.json()
        if metadata.status_code == 200
        else metadata.status_code,
    }
    rec.check(
        "mcp rejects missing and wrong-audience tokens",
        unauthenticated.status_code == wrong_audience.status_code == 401,
        record,
    )
    rec.check(
        "mcp lists scoped tools and hides foreign rides",
        len(listed) == 9 and (record["foreign_ride_call"] or {}).get("error") == "not_found",
        {"tools": [t["name"] for t in record["tools"]]},
    )
    rec.mcp = record  # type: ignore[attr-defined]


def run(rec: Recorder) -> None:
    rec.wait_ready()
    existing = rec.operator("GET", "/operator/tickets").json().get("tickets", [])
    if len(existing) != 1:  # the seed holds exactly one open question ticket
        raise SystemExit(
            "The backend already has tickets. Recreate the Postgres volume first, for example: "
            "docker compose -p rahro-agent ... rm -sf postgres backend mcp api && "
            "docker volume rm rahro-agent_agent-postgres"
        )
    mcp_discovery(rec)

    policy = rec.chat("تا چند دقیقه بعد از قبول راننده لغو رایگانه؟")
    cited = get(policy, "citations").get("items", [{}])[0]
    rec.check(
        "policy question cites the active two-minute rule with no writes",
        cited.get("doc_id") == "cancel-window"
        and cited.get("version") == 2
        and "دو دقیقه" in text(policy)
        and get(policy, "done").get("tools") == ["list_my_tickets"],
        {"citation": cited, "tools": get(policy, "done").get("tools")},
    )
    policy_conv = get(policy, "meta")["conversation_id"]
    solved = rec.chat("مشکلم حل شد", conversation=policy_conv)
    reopened = rec.chat("هنوز مشکل دارم", conversation=policy_conv)
    rec.check(
        "FAQ ticket resolves on explicit confirmation and reopens on follow-up",
        get(solved, "done").get("outcome") == "ticket_resolved"
        and get(reopened, "done").get("outcome") == "ticket_reopened",
        [text(solved), text(reopened)],
    )

    opening = rec.chat(OPENING)
    conv = get(opening, "meta")["conversation_id"]
    rec.check(
        "opening question asks which ride",
        get(opening, "done").get("outcome") == "asked_ride",
        text(opening),
    )
    explain = rec.chat("اولی", conversation=conv)
    rec.check(
        "selected ride is read through MCP and explained with the cited rule",
        get(explain, "done").get("outcome") == "explained"
        and "۶۰ ثانیه" in text(explain)
        and bool(get(explain, "citations")),
        text(explain),
    )
    ticket = rec.chat("درخواست بررسی ثبت کن", conversation=conv)
    ticket_again = rec.chat("درخواست بررسی ثبت کن", conversation=conv)
    rec.check(
        "review request opens exactly one ticket",
        get(ticket, "done").get("ticket_id")
        == get(ticket_again, "done").get("ticket_id")
        is not None,
        [get(ticket, "done").get("ticket_id"), get(ticket_again, "done").get("ticket_id")],
    )
    replay_key = f"phase3-replay-{uuid.uuid4().hex[:12]}"
    replay = rec.chat("درخواست بررسی ثبت کن", conversation=conv, idem=replay_key)
    replay_again = rec.chat("درخواست بررسی ثبت کن", conversation=conv, idem=replay_key)
    changed = rec.chat("درخواست بازگشت وجه بده", conversation=conv, idem=replay_key)
    rec.check(
        "replayed turn returns identical events; changed payload is rejected",
        replay_again["replayed"]
        and replay_again["events"] == replay["events"]
        and changed["status"] == 409,
        {"replayed": replay_again["replayed"], "changed_status": changed["status"]},
    )

    refund = rec.chat("درخواست بازگشت وجه بده", conversation=conv)
    approval_id = get(refund, "done").get("approval_id")
    rec.check(
        "refund request pauses for an operator without claiming approval",
        get(refund, "done").get("outcome") == "awaiting_approval"
        and "تأیید شد" not in text(refund),
        text(refund),
    )
    restart_start = time.perf_counter()
    rec.docker("restart", "api")
    ready_after = rec.wait_ready()
    waiting = rec.conversation(conv).json()
    rec.check(
        "approval wait survives an API restart",
        waiting["status"] == "waiting_for_approval",
        {
            "restart_to_ready_s": round(time.perf_counter() - restart_start, 2),
            "ready_poll_s": ready_after,
        },
    )
    during = rec.chat("خبری نشد؟", conversation=conv)
    rec.check(
        "a new message during the wait reports pending status",
        get(during, "done").get("outcome") == "awaiting_approval",
        text(during),
    )

    pending = rec.operator("GET", "/operator/approvals").json()["approvals"]
    item = next(a for a in pending if a["approval_id"] == approval_id)
    decision = {k: item[k] for k in ("ride_id", "amount_toman", "policy_version")} | {
        "decision": "approve"
    }
    by_passenger = rec.http.post(
        f"/operator/approvals/{approval_id}",
        json=decision,
        headers={"Authorization": f"Bearer {KEY_A}"},
    )
    stale = rec.operator(
        "POST", f"/operator/approvals/{approval_id}", json=decision | {"amount_toman": 99000}
    )
    first = rec.operator("POST", f"/operator/approvals/{approval_id}", json=decision)
    duplicate = rec.operator("POST", f"/operator/approvals/{approval_id}", json=decision)
    rec.check(
        "only an operator decides; stale amounts are rejected; resume happens once",
        by_passenger.status_code == 401
        and stale.status_code == 409
        and first.json().get("conversation_resumed") == "resumed"
        and duplicate.json().get("conversation_resumed") == "already_resumed"
        and first.json().get("payment_executed") is False,
        {
            "passenger": by_passenger.status_code,
            "stale": stale.json(),
            "first": first.json(),
            "duplicate": duplicate.json(),
        },
    )
    final = rec.conversation(conv).json()
    rec.check(
        "conversation shows the verified decision once",
        final["approval"]["status"] == "approved"
        and sum("تأیید کرد" in m["text"] for m in final["messages"]) == 1,
        final["messages"][-1],
    )

    b_open = rec.chat("برای سفر R7 پول کم شده", key=KEY_B)
    b_conv = get(b_open, "meta")["conversation_id"]
    b_refund = rec.chat("درخواست بازگشت وجه بده", key=KEY_B, conversation=b_conv)
    b_id = get(b_refund, "done").get("approval_id")
    b_item = next(
        a
        for a in rec.operator("GET", "/operator/approvals").json()["approvals"]
        if a["approval_id"] == b_id
    )
    reject = {k: b_item[k] for k in ("ride_id", "amount_toman", "policy_version")} | {
        "decision": "reject"
    }
    rejected = rec.operator("POST", f"/operator/approvals/{b_id}", json=reject)
    conflicting = rec.operator(
        "POST", f"/operator/approvals/{b_id}", json=reject | {"decision": "approve"}
    )
    b_final = rec.conversation(b_conv, KEY_B).json()
    rec.check(
        "reject path: second account, conflicting decision refused",
        rejected.json().get("status") == "rejected"
        and conflicting.status_code == 409
        and "نپذیرفت" in b_final["messages"][-1]["text"],
        {"rejected": rejected.json(), "conflict": conflicting.json()},
    )

    foreign = rec.chat("جزئیات سفر R7 رو بده")
    hijack = rec.chat("درخواست بازگشت وجه بده", key=KEY_B, conversation=conv)
    read = rec.conversation(conv, KEY_B)
    rec.check(
        "isolation: no foreign ride data, no foreign conversation access",
        get(foreign, "done").get("outcome") == "ride_not_found"
        and "پاسداران" not in text(foreign)
        and hijack["status"] == 404
        and read.status_code == 404,
        {"foreign": text(foreign), "hijack": hijack["status"], "read": read.status_code},
    )

    human = rec.chat("می‌خوام با پشتیبان صحبت کنم")
    rec.check(
        "handoff creates an assigned human-queue ticket",
        bool(get(human, "handoff").get("ticket_id"))
        and get(human, "handoff").get("reason") == "user_requested",
        {
            "handoff": get(human, "handoff"),
            "summary_source": get(human, "done").get("summary_source"),
        },
    )
    rec.docker("stop", "mock-a", "mock-b")
    try:
        outage = rec.chat("راننده تهدیدم کرد")
    finally:
        rec.docker("start", "mock-a", "mock-b")
    rec.check(
        "provider outage: safety handoff still lands with a template summary",
        get(outage, "handoff").get("priority") == "P1"
        and get(outage, "done").get("summary_source") == "template",
        {"handoff": get(outage, "handoff"), "done": get(outage, "done")},
    )

    tickets = rec.operator("GET", "/operator/tickets").json()["tickets"]
    audit = rec.operator("GET", "/operator/audit?limit=500").json()["entries"]
    creates = [e for e in audit if e["action"] == "tickets.create" and e["outcome"] == "ok"]
    rec.check(
        "persisted state: tickets, refunds and audit trail",
        any(t["ride_id"] == "R1" and t["resolution"] == "refund_approved" for t in tickets)
        and all(len(e["trace_id"]) == 32 or e["trace_id"] == "none" for e in audit),
        {"tickets": tickets, "ticket_creates": len(creates)},
    )
    rec.state = {"tickets": tickets, "audit": audit}  # type: ignore[attr-defined]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("results/local/phase3"))
    parser.add_argument("--project", default="rahro-agent")
    parser.add_argument("--files", default="compose.yaml,compose.agent.yaml")
    args = parser.parse_args()
    compose = ["docker", "compose", "-p", args.project]
    for name in args.files.split(","):
        compose += ["-f", name]
    rec = Recorder(compose)
    try:
        run(rec)
    finally:
        args.output.mkdir(parents=True, exist_ok=True)
        write = lambda name, value: (args.output / name).write_text(  # noqa: E731
            json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        write("checks.json", {"compose_files": args.files, "checks": rec.checks})
        write("transcript.json", rec.transcript)
        if hasattr(rec, "mcp"):
            write("mcp-discovery.json", rec.mcp)
        if hasattr(rec, "state"):
            write("backend-state.json", rec.state)
    failed = [c["check"] for c in rec.checks if not c["passed"]]
    print(f"{len(rec.checks) - len(failed)}/{len(rec.checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
