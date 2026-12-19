"""Synthetic seed: two passengers, one operator, rides and charges.

Passenger A has two cancellation fees. R1 was cancelled 60 seconds after the
driver accepted, inside the two-minute window, so its 15,000 toman fee is
disputable. R5 was cancelled after 240 seconds and was charged correctly.
Passenger B owns R2 (charged correctly) and R7 (charged 90 seconds after
assignment, so disputable). A must never see either.
"""

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from .db import Payment, Ride, Ticket, User, create_schema, sessions, utcnow


def seed_rows(now: datetime) -> list[object]:
    day = timedelta(days=1)
    r1_request = now - 2 * day
    r5_request = now - 12 * day
    r2_request = now - 3 * day
    r3_request = now - 5 * day
    r7_request = now - 1 * day
    return [
        User(id="passenger-a", role="passenger", display_name="مسافر الف", phone="09120000001"),
        User(id="passenger-b", role="passenger", display_name="مسافر ب", phone="09120000002"),
        User(id="operator-1", role="operator", display_name="اپراتور ۱", phone="09120000009"),
        Ride(
            id="R1",
            user_id="passenger-a",
            status="cancelled",
            city="tehran",
            service="economy",
            origin="میدان ونک",
            destination="تجریش",
            requested_at=r1_request,
            driver_assigned_at=r1_request + timedelta(seconds=40),
            cancelled_at=r1_request + timedelta(seconds=100),
            cancelled_by="passenger",
        ),
        Ride(
            id="R3",
            user_id="passenger-a",
            status="completed",
            city="tehran",
            service="economy",
            origin="آزادی",
            destination="انقلاب",
            fare_toman=85_000,
            requested_at=r3_request,
            driver_assigned_at=r3_request + timedelta(seconds=55),
        ),
        Ride(
            id="R5",
            user_id="passenger-a",
            status="cancelled",
            city="tehran",
            service="economy",
            origin="ونک",
            destination="پونک",
            requested_at=r5_request,
            driver_assigned_at=r5_request + timedelta(seconds=30),
            cancelled_at=r5_request + timedelta(seconds=270),
            cancelled_by="passenger",
        ),
        Ride(
            id="R2",
            user_id="passenger-b",
            status="cancelled",
            city="tehran",
            service="economy",
            origin="صادقیه",
            destination="ستارخان",
            requested_at=r2_request,
            driver_assigned_at=r2_request + timedelta(seconds=20),
            cancelled_at=r2_request + timedelta(seconds=200),
            cancelled_by="passenger",
        ),
        Ride(
            id="R7",
            user_id="passenger-b",
            status="cancelled",
            city="tehran",
            service="economy",
            origin="پاسداران",
            destination="میرداماد",
            requested_at=r7_request,
            driver_assigned_at=r7_request + timedelta(seconds=25),
            cancelled_at=r7_request + timedelta(seconds=115),
            cancelled_by="passenger",
        ),
        Payment(
            id="P1",
            ride_id="R1",
            user_id="passenger-a",
            kind="cancellation_fee",
            amount_toman=15_000,
            status="captured",
            created_at=r1_request + timedelta(seconds=101),
        ),
        Payment(
            id="P3",
            ride_id="R3",
            user_id="passenger-a",
            kind="fare",
            amount_toman=85_000,
            status="captured",
            created_at=r3_request + timedelta(minutes=30),
        ),
        Payment(
            id="P5",
            ride_id="R5",
            user_id="passenger-a",
            kind="cancellation_fee",
            amount_toman=15_000,
            status="captured",
            created_at=r5_request + timedelta(seconds=271),
        ),
        Payment(
            id="P2",
            ride_id="R2",
            user_id="passenger-b",
            kind="cancellation_fee",
            amount_toman=15_000,
            status="captured",
            created_at=r2_request + timedelta(seconds=201),
        ),
        Payment(
            id="P7",
            ride_id="R7",
            user_id="passenger-b",
            kind="cancellation_fee",
            amount_toman=15_000,
            status="captured",
            created_at=r7_request + timedelta(seconds=116),
        ),
        # An existing low-risk question ticket: the FAQ resolution flow closes or reopens it.
        Ticket(
            user_id="passenger-a",
            category="policy_question",
            priority="P4",
            status="open",
            queue="support",
            summary="پرسش مسافر دربارهٔ مهلت لغو رایگان پس از قبول راننده",
            created_at=now - day,
            updated_at=now - day,
        ),
    ]


async def seed(engine: AsyncEngine, now: datetime | None = None) -> bool:
    """Create the schema and seed once. Returns False when data already exists."""
    await create_schema(engine)
    async with sessions(engine)() as session, session.begin():
        if await session.scalar(select(User.id).limit(1)) is not None:
            return False
        rows = seed_rows(now or utcnow())
        # Insert parents first: Postgres enforces the foreign keys immediately.
        for kind in (User, Ride, Payment, Ticket):
            session.add_all([row for row in rows if isinstance(row, kind)])
            await session.flush()
    return True
