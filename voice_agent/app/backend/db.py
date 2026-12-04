"""Async SQLAlchemy 2.x models, entitlement lookup, and single-DB atomic mutation barrier."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    flights: Mapped[list["Flight"]] = relationship("Flight", back_populates="customer")
    reservations: Mapped[list["Reservation"]] = relationship("Reservation", back_populates="customer")


class Flight(Base):
    __tablename__ = "flights"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    customer_id: Mapped[str] = mapped_column(String, ForeignKey("customers.id"), index=True)
    ticket_num: Mapped[str] = mapped_column(String, index=True)
    flight_num: Mapped[str] = mapped_column(String)
    airline: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    seat_num: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    departure_airport: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    arrival_airport: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    departure_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    arrival_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    ticket_class: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    gate: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, default="open")

    customer: Mapped["Customer"] = relationship("Customer", back_populates="flights")


class Reservation(Base):
    __tablename__ = "reservations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    customer_id: Mapped[str] = mapped_column(String, ForeignKey("customers.id"), index=True)
    hotel_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    room_type: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    check_in_date: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    check_out_date: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String, default="booked")

    customer: Mapped["Customer"] = relationship("Customer", back_populates="reservations")


class PrincipalEntitlement(Base):
    """Authoritative server-side mapping from Entra (tenant_id, object_id) to customer_id."""

    __tablename__ = "principal_entitlements"
    __table_args__ = (
        UniqueConstraint("tenant_id", "object_id", "customer_id", name="uq_principal_customer"),
        Index("ix_principal_tid_oid", "tenant_id", "object_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False)
    object_id: Mapped[str] = mapped_column(String(128), nullable=False)
    customer_id: Mapped[str] = mapped_column(String(128), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(64), nullable=False, default="customer")


class MutationProposal(Base):
    """Out-of-band confirmation record stored in the same DB as the target domain booking."""

    __tablename__ = "mutation_proposals"
    __table_args__ = (
        Index("ix_proposals_principal_session", "principal_id", "session_id"),
    )

    proposal_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    principal_id: Mapped[str] = mapped_column(String(255), nullable=False)
    customer_id: Mapped[str] = mapped_column(String(128), nullable=False)
    session_id: Mapped[str] = mapped_column(String(128), nullable=False)
    session_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    snapshot_rev: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    canonical_op_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    domain: Mapped[str] = mapped_column(String(64), nullable=False)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_version: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    summary_json: Mapped[str] = mapped_column(Text, nullable=False)
    quoted_fee: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PROPOSED")
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, unique=True)
    result_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class EntitlementError(Exception):
    """Raised when a principal has zero or ambiguous customer entitlements."""


class ProposalNotFoundError(Exception):
    """Raised when a mutation proposal does not exist for the calling principal/session."""


class ProposalStateError(Exception):
    """Raised when a proposal is expired, cancelled, invalidated, already consumed, or stale."""


class MutationExecutionError(Exception):
    """Sanitized error raised on transactional booking execution failure."""


def utcnow_naive() -> datetime:
    """UTC timestamp stored as naive datetime for consistent SQLite/SQLAlchemy comparison."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def compute_canonical_op_hash(
    *,
    domain: str,
    operation: str,
    customer_id: str,
    resource_id: str,
    resource_version: str,
    payload: dict[str, Any],
) -> str:
    canonical = json.dumps(
        {
            "domain": domain,
            "operation": operation,
            "customer_id": str(customer_id),
            "resource_id": str(resource_id),
            "resource_version": str(resource_version),
            "payload": payload,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_flight_version(flight: Flight) -> str:
    parts = [
        str(flight.id),
        str(flight.customer_id),
        str(flight.ticket_num),
        str(flight.flight_num),
        str(flight.status),
        flight.departure_time.isoformat() if flight.departure_time else "",
        flight.arrival_time.isoformat() if flight.arrival_time else "",
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


def compute_reservation_version(res: Reservation) -> str:
    parts = [
        str(res.id),
        str(res.customer_id),
        str(res.hotel_id),
        str(res.room_type),
        str(res.status),
        res.check_in_date.isoformat() if res.check_in_date else "",
        res.check_out_date.isoformat() if res.check_out_date else "",
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


def _configure_sqlite_pragmas(engine: AsyncEngine) -> None:
    if not str(engine.url).startswith("sqlite"):
        return

    @event.listens_for(engine.sync_engine, "connect")
    def _set_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout = 5000")
            cursor.execute("PRAGMA foreign_keys = ON")
        finally:
            cursor.close()


def _parse_datetime(value: str) -> datetime:
    cleaned = value.strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    raise ValueError(f"Unsupported datetime format: {value!r}")


def _generate_ticket_num() -> str:
    return str(1000000000 + secrets.randbelow(9000000000))


class DatabaseManager:
    """Manages async SQLAlchemy engines/sessionmakers for flights, hotels, and entitlements."""

    def __init__(
        self,
        *,
        flight_db_url: str,
        hotel_db_url: str,
        entitlements_db_url: Optional[str] = None,
    ) -> None:
        self._engines: dict[str, AsyncEngine] = {}
        self.flight_engine = self._get_or_create_engine(flight_db_url)
        self.hotel_engine = self._get_or_create_engine(hotel_db_url)
        self.entitlements_engine = self._get_or_create_engine(entitlements_db_url or flight_db_url)

        self.flight_session_factory = async_sessionmaker(self.flight_engine, expire_on_commit=False)
        self.hotel_session_factory = async_sessionmaker(self.hotel_engine, expire_on_commit=False)
        self.entitlements_session_factory = async_sessionmaker(self.entitlements_engine, expire_on_commit=False)

    def _get_or_create_engine(self, url: str) -> AsyncEngine:
        if url not in self._engines:
            connect_args = {"timeout": 15} if url.startswith("sqlite") else {}
            engine = create_async_engine(url, echo=False, future=True, connect_args=connect_args)
            _configure_sqlite_pragmas(engine)
            self._engines[url] = engine
        return self._engines[url]

    async def init_models(self) -> None:
        async with self.flight_engine.begin() as conn:
            await conn.run_sync(
                Base.metadata.create_all,
                tables=[
                    Customer.__table__,
                    Flight.__table__,
                    MutationProposal.__table__,
                ],
            )
        async with self.hotel_engine.begin() as conn:
            await conn.run_sync(
                Base.metadata.create_all,
                tables=[
                    Customer.__table__,
                    Reservation.__table__,
                    MutationProposal.__table__,
                ],
            )
        async with self.entitlements_engine.begin() as conn:
            await conn.run_sync(
                Base.metadata.create_all,
                tables=[PrincipalEntitlement.__table__],
            )

    async def close(self) -> None:
        for engine in self._engines.values():
            await engine.dispose()

    async def ping(self) -> bool:
        try:
            async with self.entitlements_session_factory() as session:
                await session.execute(select(1))
            return True
        except Exception:
            logger.exception("Database readiness check failed")
            return False

    def _session_factory_for_domain(self, domain: str) -> async_sessionmaker[AsyncSession]:
        if domain == "flight_agent":
            return self.flight_session_factory
        if domain == "hotel_agent":
            return self.hotel_session_factory
        raise ValueError(f"Unsupported domain for proposals: {domain!r}")

    async def resolve_entitlement(self, tenant_id: str, object_id: str) -> PrincipalEntitlement:
        """Strictly resolve (tenant_id, object_id) -> exactly one customer entitlement."""
        if not tenant_id or not object_id:
            raise EntitlementError("Missing tenant or object identifier")
        async with self.entitlements_session_factory() as session:
            result = await session.execute(
                select(PrincipalEntitlement).where(
                    PrincipalEntitlement.tenant_id == tenant_id,
                    PrincipalEntitlement.object_id == object_id,
                )
            )
            rows = list(result.scalars().all())
            if len(rows) != 1:
                raise EntitlementError("Principal has no unique customer entitlement")
            return rows[0]

    async def create_mutation_proposal(
        self,
        *,
        principal_id: str,
        customer_id: str,
        session_id: str,
        session_epoch: int,
        snapshot_rev: int,
        domain: str,
        operation: str,
        resource_id: str,
        resource_version: str,
        payload: dict[str, Any],
        summary: dict[str, Any],
        quoted_fee: int,
        ttl_seconds: int = 120,
    ) -> dict[str, Any]:
        now = utcnow_naive()
        expires_at = now + timedelta(seconds=ttl_seconds)
        proposal_id = f"prop_{secrets.token_urlsafe(18)}"
        op_hash = compute_canonical_op_hash(
            domain=domain,
            operation=operation,
            customer_id=customer_id,
            resource_id=resource_id,
            resource_version=resource_version,
            payload=payload,
        )
        record = MutationProposal(
            proposal_id=proposal_id,
            principal_id=principal_id,
            customer_id=customer_id,
            session_id=session_id,
            session_epoch=session_epoch,
            snapshot_rev=snapshot_rev,
            canonical_op_hash=op_hash,
            domain=domain,
            operation=operation,
            resource_id=str(resource_id),
            resource_version=resource_version,
            payload_json=json.dumps(payload, sort_keys=True),
            summary_json=json.dumps(summary, sort_keys=True),
            quoted_fee=quoted_fee,
            expires_at=expires_at,
            status="PROPOSED",
            created_at=now,
            updated_at=now,
        )
        factory = self._session_factory_for_domain(domain)
        async with factory() as db_session:
            async with db_session.begin():
                db_session.add(record)

        return self._serialize_proposal(record)

    @staticmethod
    def _serialize_proposal(record: MutationProposal) -> dict[str, Any]:
        return {
            "proposal_id": record.proposal_id,
            "domain": record.domain,
            "operation": record.operation,
            "resource_id": record.resource_id,
            "resource_version": record.resource_version,
            "quoted_fee": record.quoted_fee,
            "status": record.status,
            "session_epoch": record.session_epoch,
            "snapshot_rev": record.snapshot_rev,
            "expires_at": record.expires_at.replace(tzinfo=timezone.utc).isoformat(),
            "summary": json.loads(record.summary_json),
            "payload": json.loads(record.payload_json),
        }

    async def get_proposal_for_principal(
        self,
        proposal_id: str,
        *,
        principal_id: str,
        session_id: str,
        domain: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        domains = [domain] if domain else ["flight_agent", "hotel_agent"]
        seen_factories: set[int] = set()
        for dom in domains:
            factory = self._session_factory_for_domain(dom)
            if id(factory) in seen_factories:
                continue
            seen_factories.add(id(factory))
            async with factory() as db_session:
                result = await db_session.execute(
                    select(MutationProposal).where(
                        MutationProposal.proposal_id == proposal_id,
                        MutationProposal.principal_id == principal_id,
                        MutationProposal.session_id == session_id,
                    )
                )
                row = result.scalar_one_or_none()
                if row is not None:
                    return self._serialize_proposal(row)
        return None

    async def list_pending_proposals(
        self,
        *,
        principal_id: str,
        session_id: str,
    ) -> list[dict[str, Any]]:
        now = utcnow_naive()
        proposals: list[dict[str, Any]] = []
        seen_factories: set[int] = set()
        for dom in ("flight_agent", "hotel_agent"):
            factory = self._session_factory_for_domain(dom)
            if id(factory) in seen_factories:
                continue
            seen_factories.add(id(factory))
            async with factory() as db_session:
                result = await db_session.execute(
                    select(MutationProposal).where(
                        MutationProposal.principal_id == principal_id,
                        MutationProposal.session_id == session_id,
                        MutationProposal.status.in_(["PROPOSED", "APPROVED"]),
                        MutationProposal.expires_at > now,
                    )
                )
                for row in result.scalars().all():
                    proposals.append(self._serialize_proposal(row))
        return proposals

    async def invalidate_unapproved_proposals(
        self,
        *,
        principal_id: str,
        session_id: str,
        current_snapshot_rev: Optional[int] = None,
    ) -> int:
        """Invalidate unapproved PROPOSED actions (e.g. when late transcript revisions arrive).
        Never touches CONSUMED/committed proposals."""
        now = utcnow_naive()
        total = 0
        seen_factories: set[int] = set()
        for dom in ("flight_agent", "hotel_agent"):
            factory = self._session_factory_for_domain(dom)
            if id(factory) in seen_factories:
                continue
            seen_factories.add(id(factory))
            async with factory() as db_session:
                async with db_session.begin():
                    stmt = (
                        update(MutationProposal)
                        .where(
                            MutationProposal.principal_id == principal_id,
                            MutationProposal.session_id == session_id,
                            MutationProposal.status == "PROPOSED",
                        )
                        .values(status="INVALIDATED", updated_at=now)
                    )
                    if current_snapshot_rev is not None:
                        stmt = stmt.where(MutationProposal.snapshot_rev < current_snapshot_rev)
                    res = await db_session.execute(stmt)
                    total += res.rowcount or 0
        return total

    async def cancel_proposal(
        self,
        *,
        proposal_id: str,
        principal_id: str,
        session_id: str,
    ) -> bool:
        now = utcnow_naive()
        seen_factories: set[int] = set()
        for dom in ("flight_agent", "hotel_agent"):
            factory = self._session_factory_for_domain(dom)
            if id(factory) in seen_factories:
                continue
            seen_factories.add(id(factory))
            async with factory() as db_session:
                async with db_session.begin():
                    res = await db_session.execute(
                        update(MutationProposal)
                        .where(
                            MutationProposal.proposal_id == proposal_id,
                            MutationProposal.principal_id == principal_id,
                            MutationProposal.session_id == session_id,
                            MutationProposal.status.in_(["PROPOSED", "APPROVED"]),
                        )
                        .values(status="CANCELLED", updated_at=now)
                    )
                    if (res.rowcount or 0) == 1:
                        return True
        return False

    async def approve_proposal_for_tool_execution(
        self,
        *,
        proposal_id: str,
        principal_id: str,
        session_id: str,
        session_epoch: int,
    ) -> bool:
        """Transition PROPOSED -> APPROVED via authenticated UI control plane only."""
        now = utcnow_naive()
        seen_factories: set[int] = set()
        for dom in ("flight_agent", "hotel_agent"):
            factory = self._session_factory_for_domain(dom)
            if id(factory) in seen_factories:
                continue
            seen_factories.add(id(factory))
            async with factory() as db_session:
                async with db_session.begin():
                    res = await db_session.execute(
                        update(MutationProposal)
                        .where(
                            MutationProposal.proposal_id == proposal_id,
                            MutationProposal.principal_id == principal_id,
                            MutationProposal.session_id == session_id,
                            MutationProposal.session_epoch == session_epoch,
                            MutationProposal.status == "PROPOSED",
                            MutationProposal.expires_at > now,
                        )
                        .values(status="APPROVED", updated_at=now)
                    )
                    if (res.rowcount or 0) == 1:
                        return True
        return False

    async def _locate_proposal_domain(self, proposal_id: str) -> Optional[str]:
        for dom in ("flight_agent", "hotel_agent"):
            factory = self._session_factory_for_domain(dom)
            async with factory() as db_session:
                result = await db_session.execute(
                    select(MutationProposal.domain).where(MutationProposal.proposal_id == proposal_id)
                )
                row = result.scalar_one_or_none()
                if row is not None:
                    return row
        return None

    async def confirm_and_execute_proposal(
        self,
        *,
        proposal_id: str,
        principal_id: str,
        customer_id: str,
        session_id: str,
        session_epoch: int,
        idempotency_key: str,
        require_already_approved: bool = False,
        domain_hint: Optional[str] = None,
    ) -> dict[str, Any]:
        """Atomically consume a mutation proposal and apply the booking change in ONE SQL transaction."""
        if not idempotency_key or len(idempotency_key.strip()) < 4:
            raise ProposalStateError("A valid Idempotency-Key is required.")
        idem_clean = idempotency_key.strip()

        domain = domain_hint or await self._locate_proposal_domain(proposal_id)
        if not domain:
            raise ProposalNotFoundError("Action proposal not found.")

        factory = self._session_factory_for_domain(domain)
        now = utcnow_naive()
        allowed_statuses = ["APPROVED"] if require_already_approved else ["PROPOSED", "APPROVED"]

        try:
            async with factory() as db_session:
                async with db_session.begin():
                    # Step 1: Atomic single-winner claim on mutation_proposals
                    claim_res = await db_session.execute(
                        update(MutationProposal)
                        .where(
                            MutationProposal.proposal_id == proposal_id,
                            MutationProposal.principal_id == principal_id,
                            MutationProposal.customer_id == customer_id,
                            MutationProposal.session_id == session_id,
                            MutationProposal.session_epoch == session_epoch,
                            MutationProposal.status.in_(allowed_statuses),
                            MutationProposal.expires_at > now,
                        )
                        .values(
                            status="CONSUMED",
                            idempotency_key=idem_clean,
                            updated_at=now,
                        )
                    )
                    if (claim_res.rowcount or 0) != 1:
                        # Distinguish not-found vs state/ownership conflict without leaking other principals' records
                        existing = await db_session.execute(
                            select(MutationProposal).where(
                                MutationProposal.proposal_id == proposal_id,
                                MutationProposal.principal_id == principal_id,
                                MutationProposal.session_id == session_id,
                            )
                        )
                        row = existing.scalar_one_or_none()
                        if row is None:
                            raise ProposalNotFoundError("Action proposal not found.")
                        if row.expires_at <= now:
                            raise ProposalStateError("Action proposal has expired. Please request a new quote.")
                        if row.session_epoch != session_epoch:
                            raise ProposalStateError("Action proposal is no longer valid for the current session.")
                        raise ProposalStateError(
                            f"Action proposal cannot be executed (current status: {row.status})."
                        )

                    prop_row = (
                        await db_session.execute(
                            select(MutationProposal).where(MutationProposal.proposal_id == proposal_id)
                        )
                    ).scalar_one()

                    payload = json.loads(prop_row.payload_json)
                    expected_hash = compute_canonical_op_hash(
                        domain=prop_row.domain,
                        operation=prop_row.operation,
                        customer_id=customer_id,
                        resource_id=prop_row.resource_id,
                        resource_version=prop_row.resource_version,
                        payload=payload,
                    )
                    if expected_hash != prop_row.canonical_op_hash:
                        raise ProposalStateError("Action proposal integrity check failed.")

                    # Steps 2 & 3: Domain booking cancel + insert inside the exact same transaction
                    if prop_row.domain == "flight_agent" and prop_row.operation == "flight_change":
                        outcome = await self._execute_flight_change_tx(
                            db_session=db_session,
                            proposal=prop_row,
                            customer_id=customer_id,
                            payload=payload,
                        )
                    elif prop_row.domain == "hotel_agent" and prop_row.operation == "reservation_change":
                        outcome = await self._execute_reservation_change_tx(
                            db_session=db_session,
                            proposal=prop_row,
                            customer_id=customer_id,
                            payload=payload,
                        )
                    else:
                        raise ProposalStateError("Unsupported action operation.")

                    await db_session.execute(
                        update(MutationProposal)
                        .where(MutationProposal.proposal_id == proposal_id)
                        .values(result_json=json.dumps(outcome), updated_at=utcnow_naive())
                    )
                    return outcome
        except (ProposalNotFoundError, ProposalStateError, MutationExecutionError):
            raise
        except IntegrityError as exc:
            logger.warning("Duplicate idempotency key or integrity conflict for proposal %s: %s", proposal_id, exc)
            raise ProposalStateError("This confirmation has already been processed.") from None
        except (SQLAlchemyError, ValueError) as exc:
            logger.exception("Atomic booking transaction failed for proposal %s: %s", proposal_id, exc)
            raise MutationExecutionError(
                "Unable to complete the booking modification right now. No changes were applied."
            ) from None

    async def _execute_flight_change_tx(
        self,
        *,
        db_session: AsyncSession,
        proposal: MutationProposal,
        customer_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        flight_pk = int(proposal.resource_id)
        old_flight = (
            await db_session.execute(
                select(Flight).where(
                    Flight.id == flight_pk,
                    Flight.customer_id == customer_id,
                    Flight.status == "open",
                )
            )
        ).scalar_one_or_none()
        if old_flight is None:
            raise ProposalStateError("Booking record is no longer open or was not found.")
        if compute_flight_version(old_flight) != proposal.resource_version:
            raise ProposalStateError("Booking changed since quote was created. Please request a new quote.")

        cancel_res = await db_session.execute(
            update(Flight)
            .where(
                Flight.id == flight_pk,
                Flight.customer_id == customer_id,
                Flight.status == "open",
            )
            .values(status="cancelled")
        )
        if (cancel_res.rowcount or 0) != 1:
            raise ProposalStateError("Booking could not be updated because its state changed concurrently.")

        new_departure_dt = _parse_datetime(payload["new_departure_time"])
        new_arrival_dt = _parse_datetime(payload["new_arrival_time"])
        new_ticket_num = _generate_ticket_num()

        new_flight = Flight(
            customer_id=customer_id,
            ticket_num=new_ticket_num,
            flight_num=str(payload["new_flight_number"]),
            airline=old_flight.airline,
            seat_num=old_flight.seat_num,
            departure_airport=old_flight.departure_airport,
            arrival_airport=old_flight.arrival_airport,
            departure_time=new_departure_dt,
            arrival_time=new_arrival_dt,
            ticket_class=old_flight.ticket_class,
            gate=old_flight.gate,
            status="open",
        )
        db_session.add(new_flight)
        await db_session.flush()

        return {
            "status": "committed",
            "domain": "flight_agent",
            "proposal_id": proposal.proposal_id,
            "cancelled_flight_id": old_flight.id,
            "new_flight_id": new_flight.id,
            "new_ticket_num": new_ticket_num,
            "new_flight_number": new_flight.flight_num,
            "departure_airport": new_flight.departure_airport,
            "arrival_airport": new_flight.arrival_airport,
            "new_departure_time": new_departure_dt.strftime("%Y-%m-%d %H:%M"),
            "new_arrival_time": new_arrival_dt.strftime("%Y-%m-%d %H:%M"),
            "charged_amount": proposal.quoted_fee,
            "message": (
                f"Your flight change to {new_flight.flight_num} "
                f"({new_flight.departure_airport} to {new_flight.arrival_airport}, "
                f"departing {new_departure_dt.strftime('%Y-%m-%d %H:%M')}, "
                f"arriving {new_arrival_dt.strftime('%Y-%m-%d %H:%M')}) is confirmed. "
                f"New ticket number: {new_ticket_num}. Change fee: ${proposal.quoted_fee}."
            ),
        }

    async def _execute_reservation_change_tx(
        self,
        *,
        db_session: AsyncSession,
        proposal: MutationProposal,
        customer_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        reservation_pk = int(proposal.resource_id)
        old_res = (
            await db_session.execute(
                select(Reservation).where(
                    Reservation.id == reservation_pk,
                    Reservation.customer_id == customer_id,
                    Reservation.status == "booked",
                )
            )
        ).scalar_one_or_none()
        if old_res is None:
            raise ProposalStateError("Reservation record is no longer active or was not found.")
        if compute_reservation_version(old_res) != proposal.resource_version:
            raise ProposalStateError("Reservation changed since quote was created. Please request a new quote.")

        cancel_res = await db_session.execute(
            update(Reservation)
            .where(
                Reservation.id == reservation_pk,
                Reservation.customer_id == customer_id,
                Reservation.status == "booked",
            )
            .values(status="cancelled")
        )
        if (cancel_res.rowcount or 0) != 1:
            raise ProposalStateError("Reservation could not be updated because its state changed concurrently.")

        new_check_in = _parse_datetime(payload["new_check_in_date"])
        new_check_out = _parse_datetime(payload["new_check_out_date"])
        new_room_type = str(payload["new_room_type"])

        new_res = Reservation(
            customer_id=customer_id,
            hotel_id=old_res.hotel_id,
            room_type=new_room_type,
            check_in_date=new_check_in,
            check_out_date=new_check_out,
            status="booked",
        )
        db_session.add(new_res)
        await db_session.flush()

        return {
            "status": "committed",
            "domain": "hotel_agent",
            "proposal_id": proposal.proposal_id,
            "cancelled_reservation_id": old_res.id,
            "new_reservation_id": new_res.id,
            "hotel_id": new_res.hotel_id,
            "new_room_type": new_room_type,
            "new_check_in_date": new_check_in.strftime("%Y-%m-%d"),
            "new_check_out_date": new_check_out.strftime("%Y-%m-%d"),
            "charged_amount": proposal.quoted_fee,
            "message": (
                f"Your reservation change to a {new_room_type} room at hotel {new_res.hotel_id} "
                f"(check-in {new_check_in.strftime('%Y-%m-%d')}, check-out {new_check_out.strftime('%Y-%m-%d')}) "
                f"is confirmed. New reservation ID: {new_res.id}. Change fee: ${proposal.quoted_fee}."
            ),
        }
