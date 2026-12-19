"""Backend rules: ownership, idempotency, refund constraint, operator decisions, policy drift."""

import asyncio
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from support_api.backend.app import BackendSettings, create_backend_app
from support_api.backend.policy import POLICY, assess_cancellation
from support_api.rag.corpus import DATA, load_corpus
from support_api.security import BACKEND_AUDIENCE, mint

pytestmark = pytest.mark.anyio
MCP = "b" * 40
API = "a" * 40


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def backend(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    app = create_backend_app(
        BackendSettings(
            f"sqlite+aiosqlite:///{(tmp_path / 'b.db').as_posix()}",
            {"rahro-mcp": MCP, "rahro-api": API},
        )
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://b"
        ) as client:
            client.app = app  # type: ignore[attr-defined]
            yield client


def passenger(
    user: str = "passenger-a", scopes: tuple[str, ...] = ("rides:read",), **kw: Any
) -> dict[str, str]:
    token = mint(
        MCP,
        issuer="rahro-mcp",
        audience=BACKEND_AUDIENCE,
        subject=user,
        role="passenger",
        scopes=scopes,
        **kw,
    )
    return {"Authorization": f"Bearer {token}"}


def operator(scopes: tuple[str, ...] = ("approvals:decide", "approvals:read")) -> dict[str, str]:
    token = mint(
        API,
        issuer="rahro-api",
        audience=BACKEND_AUDIENCE,
        subject="operator-1",
        role="operator",
        scopes=scopes,
    )
    return {"Authorization": f"Bearer {token}"}


WRITE = ("tickets:write", "tickets:read", "refunds:request", "refunds:read", "rides:read")


async def open_refund(backend: httpx.AsyncClient, op: str = "op-refund-0001") -> dict[str, Any]:
    ticket = await backend.post(
        "/internal/me/tickets",
        json={"category": "cancellation_fee", "priority": "P3", "summary": "x", "ride_id": "R1"},
        headers=passenger(scopes=WRITE) | {"Idempotency-Key": f"{op}-ticket"},
    )
    response = await backend.post(
        "/internal/me/refunds",
        json={"ride_id": "R1", "ticket_id": ticket.json()["ticket_id"], "reason": "inside window"},
        headers=passenger(scopes=WRITE) | {"Idempotency-Key": op},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_policy_matches_cited_kb_articles() -> None:
    articles = {(a.metadata.id, a.metadata.status): a for a in load_corpus(DATA / "kb")}
    window = articles[(POLICY.kb_doc_id, "active")]
    assert window.metadata.version == POLICY.kb_version
    assert "دو دقیقه" in window.body and POLICY.free_window_seconds == 120
    fee = articles[("cancel-after", "active")]
    assert "۱۵٬۰۰۰ تومان" in fee.body and POLICY.late_fee_toman == 15_000


def test_cancellation_assessment_boundaries() -> None:
    from datetime import UTC, datetime, timedelta

    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    inside = assess_cancellation(t0, t0 + timedelta(seconds=120), "passenger", 15_000)
    outside = assess_cancellation(t0, t0 + timedelta(seconds=121), "passenger", 15_000)
    driver = assess_cancellation(t0, t0 + timedelta(seconds=30), "driver", 15_000)
    assert inside.refund_eligible and inside.eligible_amount_toman == 15_000
    assert not outside.refund_eligible and outside.reason == "fee_matches_policy"
    assert not driver.refund_eligible


async def test_rejects_missing_wrong_audience_expired_and_foreign_tokens(
    backend: httpx.AsyncClient,
) -> None:
    assert (await backend.get("/internal/me/rides")).status_code == 401
    wrong_aud = mint(
        MCP,
        issuer="rahro-mcp",
        audience="rahro-mcp",
        subject="passenger-a",
        role="passenger",
        scopes=["rides:read"],
    )
    assert (
        await backend.get("/internal/me/rides", headers={"Authorization": f"Bearer {wrong_aud}"})
    ).status_code == 401
    expired = passenger(ttl_seconds=-5)
    assert (await backend.get("/internal/me/rides", headers=expired)).status_code == 401
    # The MCP issuer may not assert the operator role.
    forged = mint(
        MCP,
        issuer="rahro-mcp",
        audience=BACKEND_AUDIENCE,
        subject="x",
        role="operator",
        scopes=["approvals:read"],
    )
    assert (
        await backend.get(
            "/internal/operator/approvals", headers={"Authorization": f"Bearer {forged}"}
        )
    ).status_code == 401
    # Valid token without the scope.
    assert (await backend.get("/internal/me/tickets", headers=passenger())).status_code == 403


async def test_ownership_hides_existence(backend: httpx.AsyncClient) -> None:
    own = await backend.get("/internal/me/rides/R1", headers=passenger())
    foreign = await backend.get("/internal/me/rides/R2", headers=passenger())
    missing = await backend.get("/internal/me/rides/R999", headers=passenger())
    assert own.status_code == 200 and own.json()["cancellation"]["refund_eligible"] is True
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json() == {"error": "not_found"}
    rides = (await backend.get("/internal/me/rides", headers=passenger())).json()["rides"]
    assert {r["ride_id"] for r in rides} == {"R1", "R3", "R5"}
    write = await backend.post(
        "/internal/me/tickets",
        json={"category": "cancellation_fee", "priority": "P3", "summary": "x", "ride_id": "R2"},
        headers=passenger(scopes=WRITE) | {"Idempotency-Key": "op-foreign-01"},
    )
    assert write.status_code == 404


async def test_idempotent_write_replays_and_rejects_changed_payload(
    backend: httpx.AsyncClient,
) -> None:
    body = {"category": "cancellation_fee", "priority": "P3", "summary": "x", "ride_id": "R1"}
    headers = passenger(scopes=WRITE) | {"Idempotency-Key": "op-ticket-0001"}
    first = await backend.post("/internal/me/tickets", json=body, headers=headers)
    again = await backend.post("/internal/me/tickets", json=body, headers=headers)
    changed = await backend.post(
        "/internal/me/tickets", json=body | {"summary": "y"}, headers=headers
    )
    missing = await backend.post("/internal/me/tickets", json=body, headers=passenger(scopes=WRITE))
    assert first.status_code == again.status_code == 201
    assert again.headers["idempotent-replayed"] == "true"
    assert first.json()["ticket_id"] == again.json()["ticket_id"]
    assert changed.status_code == 409 and changed.json()["error"] == "idempotency_conflict"
    assert missing.status_code == 400
    tickets = (await backend.get("/internal/me/tickets", headers=passenger(scopes=WRITE))).json()[
        "tickets"
    ]
    assert len([t for t in tickets if t["ride_id"] == "R1"]) == 1


async def test_concurrent_refunds_for_one_charge_create_one(backend: httpx.AsyncClient) -> None:
    ticket = await backend.post(
        "/internal/me/tickets",
        json={"category": "cancellation_fee", "priority": "P3", "summary": "x", "ride_id": "R1"},
        headers=passenger(scopes=WRITE) | {"Idempotency-Key": "op-ticket-0002"},
    )
    body = {"ride_id": "R1", "ticket_id": ticket.json()["ticket_id"], "reason": "r"}
    results = await asyncio.gather(
        *[
            backend.post(
                "/internal/me/refunds",
                json=body,
                headers=passenger(scopes=WRITE) | {"Idempotency-Key": f"op-refund-{i:04d}"},
            )
            for i in range(5)
        ]
    )
    codes = sorted(r.status_code for r in results)
    assert codes.count(201) == 1 and set(codes) <= {201, 409}, codes
    refunds = await backend.app.state.sessions().__aenter__()  # type: ignore[attr-defined]
    from sqlalchemy import text

    rows = (await refunds.execute(text("select count(*) from refunds"))).scalar()
    await refunds.close()
    assert rows == 1


async def test_ineligible_refund_is_rejected_with_reason(backend: httpx.AsyncClient) -> None:
    ticket = await backend.post(
        "/internal/me/tickets",
        json={"category": "cancellation_fee", "priority": "P3", "summary": "x", "ride_id": "R5"},
        headers=passenger(scopes=WRITE) | {"Idempotency-Key": "op-ticket-0005"},
    )
    response = await backend.post(
        "/internal/me/refunds",
        json={"ride_id": "R5", "ticket_id": ticket.json()["ticket_id"], "reason": "r"},
        headers=passenger(scopes=WRITE) | {"Idempotency-Key": "op-refund-r5-1"},
    )
    assert response.status_code == 422 and response.json()["reason"] == "fee_matches_policy"


async def test_operator_decision_binding_duplicates_and_conflicts(
    backend: httpx.AsyncClient,
) -> None:
    approval = await open_refund(backend)
    path = f"/internal/operator/approvals/{approval['approval_id']}/decision"
    good = {
        "decision": "approve",
        "ride_id": "R1",
        "amount_toman": 15000,
        "policy_version": POLICY.version,
    }
    stale = await backend.post(
        path,
        json=good | {"amount_toman": 20000},
        headers=operator() | {"Idempotency-Key": "op-dec-stale"},
    )
    assert stale.status_code == 409 and stale.json()["error"] == "stale_decision"
    passenger_try = await backend.post(
        path, json=good, headers=passenger(scopes=WRITE) | {"Idempotency-Key": "op-dec-pass"}
    )
    assert passenger_try.status_code == 403
    first = await backend.post(
        path, json=good, headers=operator() | {"Idempotency-Key": "op-dec-0001"}
    )
    dup = await backend.post(
        path, json=good, headers=operator() | {"Idempotency-Key": "op-dec-0002"}
    )
    conflict = await backend.post(
        path,
        json=good | {"decision": "reject"},
        headers=operator() | {"Idempotency-Key": "op-dec-0003"},
    )
    assert first.status_code == dup.status_code == 200
    assert first.json()["status"] == dup.json()["status"] == "approved"
    assert first.json()["payment_executed"] is False
    assert conflict.status_code == 409 and conflict.json()["error"] == "conflicting_decision"
    ticket = (
        await backend.get(
            f"/internal/me/tickets/{approval['ticket_id']}", headers=passenger(scopes=WRITE)
        )
    ).json()
    assert ticket["status"] == "resolved" and ticket["resolution"] == "refund_approved"


async def test_dispute_tickets_cannot_be_closed_by_the_passenger(
    backend: httpx.AsyncClient,
) -> None:
    ticket = await backend.post(
        "/internal/me/tickets",
        json={"category": "cancellation_fee", "priority": "P3", "summary": "x", "ride_id": "R1"},
        headers=passenger(scopes=WRITE) | {"Idempotency-Key": "op-ticket-0009"},
    )
    close = await backend.post(
        f"/internal/me/tickets/{ticket.json()['ticket_id']}/status",
        json={"status": "resolved", "user_confirmed": True},
        headers=passenger(scopes=WRITE) | {"Idempotency-Key": "op-close-0009"},
    )
    assert close.status_code == 409 and close.json()["error"] == "status_change_not_allowed"


async def test_audit_records_denials_without_payloads(backend: httpx.AsyncClient) -> None:
    await backend.get(
        "/internal/me/rides/R2",
        headers=passenger() | {"X-Trace-ID": "trace-iso-1", "X-Rahro-Tool": "get_ride"},
    )
    entries = (
        await backend.get("/internal/operator/audit", headers=operator(("audit:read",)))
    ).json()["entries"]
    denied = next(e for e in entries if e["trace_id"] == "trace-iso-1")
    assert denied["outcome"] == "not_found" and denied["tool"] == "get_ride"
    assert re.fullmatch(r"[0-9a-f]{64}", denied["args_hash"])
    assert "R2" not in str(denied)
