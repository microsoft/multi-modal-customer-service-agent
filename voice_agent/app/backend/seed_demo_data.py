"""Deterministic local development and test database seeding with isolated demo customers."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select

from db import Customer, DatabaseManager, Flight, PrincipalEntitlement, Reservation

DEV_TENANT_ID = "00000000-0000-0000-0000-000000000001"

DEMO_PERSONAS: dict[str, dict[str, str]] = {
    "alice": {
        "tenant_id": DEV_TENANT_ID,
        "object_id": "11111111-1111-1111-1111-111111111111",
        "customer_id": "12345",
        "display_name": "Alice Johnson",
        "role": "customer",
    },
    "bob": {
        "tenant_id": DEV_TENANT_ID,
        "object_id": "22222222-2222-2222-2222-222222222222",
        "customer_id": "67890",
        "display_name": "Bob Smith",
        "role": "customer",
    },
}


async def seed_demo_data(db: DatabaseManager) -> dict[str, Any]:
    """Idempotently seed isolated Alice and Bob customer accounts, bookings, and entitlements."""
    await db.init_models()

    # 1. Seed principal entitlements
    async with db.entitlements_session_factory() as session:
        async with session.begin():
            for persona in DEMO_PERSONAS.values():
                existing = (
                    await session.execute(
                        select(PrincipalEntitlement).where(
                            PrincipalEntitlement.tenant_id == persona["tenant_id"],
                            PrincipalEntitlement.object_id == persona["object_id"],
                            PrincipalEntitlement.customer_id == persona["customer_id"],
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    session.add(
                        PrincipalEntitlement(
                            tenant_id=persona["tenant_id"],
                            object_id=persona["object_id"],
                            customer_id=persona["customer_id"],
                            display_name=persona["display_name"],
                            role=persona["role"],
                        )
                    )

    # 2. Seed flight customers and open flights
    async with db.flight_session_factory() as session:
        async with session.begin():
            for persona in DEMO_PERSONAS.values():
                cust = await session.get(Customer, persona["customer_id"])
                if cust is None:
                    session.add(Customer(id=persona["customer_id"], name=persona["display_name"]))

            alice_flight = (
                await session.execute(
                    select(Flight).where(Flight.customer_id == "12345", Flight.status == "open")
                )
            ).scalars().first()
            if alice_flight is None:
                session.add(
                    Flight(
                        customer_id="12345",
                        ticket_num="TKT-ALICE-1001",
                        flight_num="AA123",
                        airline="Contoso Air",
                        seat_num="12A",
                        departure_airport="SEA",
                        arrival_airport="SFO",
                        departure_time=datetime(2027, 3, 15, 10, 30),
                        arrival_time=datetime(2027, 3, 15, 12, 45),
                        ticket_class="Economy",
                        gate="B14",
                        status="open",
                    )
                )

            bob_flight = (
                await session.execute(
                    select(Flight).where(Flight.customer_id == "67890", Flight.status == "open")
                )
            ).scalars().first()
            if bob_flight is None:
                session.add(
                    Flight(
                        customer_id="67890",
                        ticket_num="TKT-BOB-2002",
                        flight_num="DL456",
                        airline="Northwind Air",
                        seat_num="4C",
                        departure_airport="JFK",
                        arrival_airport="LAX",
                        departure_time=datetime(2027, 4, 20, 8, 0),
                        arrival_time=datetime(2027, 4, 20, 11, 30),
                        ticket_class="Business",
                        gate="C9",
                        status="open",
                    )
                )

    # 3. Seed hotel customers and booked reservations
    async with db.hotel_session_factory() as session:
        async with session.begin():
            for persona in DEMO_PERSONAS.values():
                cust = await session.get(Customer, persona["customer_id"])
                if cust is None:
                    session.add(Customer(id=persona["customer_id"], name=persona["display_name"]))

            alice_res = (
                await session.execute(
                    select(Reservation).where(
                        Reservation.customer_id == "12345", Reservation.status == "booked"
                    )
                )
            ).scalars().first()
            if alice_res is None:
                session.add(
                    Reservation(
                        customer_id="12345",
                        hotel_id="H100",
                        room_type="Deluxe",
                        check_in_date=datetime(2027, 3, 15, 0, 0),
                        check_out_date=datetime(2027, 3, 18, 0, 0),
                        status="booked",
                    )
                )

            bob_res = (
                await session.execute(
                    select(Reservation).where(
                        Reservation.customer_id == "67890", Reservation.status == "booked"
                    )
                )
            ).scalars().first()
            if bob_res is None:
                session.add(
                    Reservation(
                        customer_id="67890",
                        hotel_id="H200",
                        room_type="Suite",
                        check_in_date=datetime(2027, 4, 20, 0, 0),
                        check_out_date=datetime(2027, 4, 24, 0, 0),
                        status="booked",
                    )
                )

    return DEMO_PERSONAS


async def apply_bootstrap_entitlements(db: DatabaseManager, raw_json: str) -> int:
    """Idempotently register operator-configured (tenant_id, object_id) -> customer_id entitlements
    and ensure each mapped customer has active demo flight & hotel bookings.
    Accepts either a raw JSON array or a base64-encoded JSON array."""
    import base64
    import json

    cleaned = raw_json.strip()
    if not cleaned:
        return 0
    if not cleaned.startswith("["):
        cleaned = base64.b64decode(cleaned.encode("ascii")).decode("utf-8").strip()
    entries = json.loads(cleaned)
    if not isinstance(entries, list):
        raise ValueError("BOOTSTRAP_ENTITLEMENTS must be a JSON array of entitlement objects.")

    await db.init_models()
    applied = 0
    for item in entries:
        tid = str(item.get("tenant_id") or "").strip()
        oid = str(item.get("object_id") or "").strip()
        cid = str(item.get("customer_id") or "").strip()
        display_name = str(item.get("display_name") or "Authorized Customer").strip()
        role = str(item.get("role") or "customer").strip()
        if not tid or not oid or not cid:
            continue

        async with db.entitlements_session_factory() as session:
            async with session.begin():
                existing = (
                    await session.execute(
                        select(PrincipalEntitlement).where(
                            PrincipalEntitlement.tenant_id == tid,
                            PrincipalEntitlement.object_id == oid,
                            PrincipalEntitlement.customer_id == cid,
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    session.add(
                        PrincipalEntitlement(
                            tenant_id=tid,
                            object_id=oid,
                            customer_id=cid,
                            display_name=display_name,
                            role=role,
                        )
                    )

        async with db.flight_session_factory() as session:
            async with session.begin():
                if await session.get(Customer, cid) is None:
                    session.add(Customer(id=cid, name=display_name))
                existing_flight = (
                    await session.execute(
                        select(Flight).where(Flight.customer_id == cid, Flight.status == "open")
                    )
                ).scalars().first()
                if existing_flight is None:
                    session.add(
                        Flight(
                            customer_id=cid,
                            ticket_num=f"TKT-{cid}-1001",
                            flight_num="AA123",
                            airline="Contoso Air",
                            seat_num="12A",
                            departure_airport="SEA",
                            arrival_airport="SFO",
                            departure_time=datetime(2027, 3, 15, 10, 30),
                            arrival_time=datetime(2027, 3, 15, 12, 45),
                            ticket_class="Economy",
                            gate="B14",
                            status="open",
                        )
                    )

        async with db.hotel_session_factory() as session:
            async with session.begin():
                if await session.get(Customer, cid) is None:
                    session.add(Customer(id=cid, name=display_name))
                existing_res = (
                    await session.execute(
                        select(Reservation).where(Reservation.customer_id == cid, Reservation.status == "booked")
                    )
                ).scalars().first()
                if existing_res is None:
                    session.add(
                        Reservation(
                            customer_id=cid,
                            hotel_id="H100",
                            room_type="Deluxe",
                            check_in_date=datetime(2027, 3, 15, 0, 0),
                            check_out_date=datetime(2027, 3, 18, 0, 0),
                            status="booked",
                        )
                    )
        applied += 1
    return applied
