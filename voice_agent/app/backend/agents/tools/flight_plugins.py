"""Per-session authenticated flight domain tools backed by async SQLAlchemy 2.x."""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from dateutil import parser as dateutil_parser
from sqlalchemy import select

from auth import AuthContext
from db import (
    DatabaseManager,
    Flight,
    MutationExecutionError,
    ProposalNotFoundError,
    ProposalStateError,
    compute_flight_version,
)

logger = logging.getLogger(__name__)

DEFAULT_FLIGHT_POLICY_PATH = Path(__file__).resolve().parents[2] / "data" / "flight_policy.json"


class _LexicalFallbackSearch:
    """Lightweight deterministic fallback search over local policy JSON files."""

    def __init__(self, policy_path: Path) -> None:
        self._chunks: list[dict[str, Any]] = []
        if policy_path.exists():
            with open(policy_path, "r", encoding="utf-8") as fh:
                self._chunks = json.load(fh)

    async def search(self, query: str, topk: int = 3) -> list[dict[str, str]]:
        terms = {t.lower() for t in query.split() if len(t) > 2}
        scored: list[tuple[int, dict[str, Any]]] = []
        for item in self._chunks:
            haystack = f"{item.get('airline', '')} {item.get('policy_name', '')} {item.get('policy_text', '')}".lower()
            score = sum(1 for term in terms if term in haystack)
            scored.append((score, item))
        scored.sort(key=lambda pair: (pair[0], str(pair[1].get("id", ""))), reverse=True)
        top_items = [item for _, item in scored[:topk]]
        return [
            {
                "chunk_id": str(item.get("id", "")),
                "title": f"{item.get('airline', 'Airline')} - {item.get('policy_name', 'Policy')}",
                "chunk": str(item.get("policy_text", "")),
            }
            for item in top_items
        ]


class FlightTools:
    """Flight-domain tools bound to a single immutable AuthContext and session."""

    agent_name = "flight_agent"

    def __init__(
        self,
        auth_ctx: AuthContext,
        db: DatabaseManager,
        *,
        session_id: str,
        session_epoch: int = 1,
        snapshot_rev_provider: Optional[Callable[[], int]] = None,
        proposal_callback: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
        grounding_callback: Optional[Callable[[list[dict[str, str]]], Awaitable[None]]] = None,
        search_client: Optional[Any] = None,
        proposal_ttl_seconds: int = 120,
    ) -> None:
        self._auth_ctx = auth_ctx
        self._db = db
        self._session_id = session_id
        self._session_epoch = session_epoch
        self._snapshot_rev_provider = snapshot_rev_provider or (lambda: 0)
        self._proposal_callback = proposal_callback
        self._grounding_callback = grounding_callback
        self._search_client = search_client or _LexicalFallbackSearch(DEFAULT_FLIGHT_POLICY_PATH)
        self._proposal_ttl_seconds = proposal_ttl_seconds

    @staticmethod
    def tool_definitions() -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "name": "search_airline_knowledgebase",
                "description": "Search the airline policy knowledge base to answer airline policy questions.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "search_query": {"type": "string", "description": "The airline policy question or search query."}
                    },
                    "required": ["search_query"],
                },
            },
            {
                "type": "function",
                "name": "query_flights",
                "description": "Query available flights for a given departure airport, arrival airport, and departure time.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "from_": {"type": "string", "description": "Departure airport code."},
                        "to": {"type": "string", "description": "Arrival airport code."},
                        "departure_time": {"type": "string", "description": "Desired departure time (ISO or YYYY-MM-DD HH:MM)."},
                    },
                    "required": ["from_", "to", "departure_time"],
                },
            },
            {
                "type": "function",
                "name": "load_user_flight_info",
                "description": "Load open flight bookings for the authenticated customer.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
            {
                "type": "function",
                "name": "check_flight_status",
                "description": "Check flight status for one of the authenticated customer's open flights.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "flight_num": {"type": "string", "description": "Flight number."},
                        "from_": {"type": "string", "description": "Departure airport code."},
                    },
                    "required": ["flight_num", "from_"],
                },
            },
            {
                "type": "function",
                "name": "check_change_booking",
                "description": (
                    "Check feasibility and fee for changing the authenticated customer's flight booking, "
                    "and create an out-of-band confirmation proposal card in the UI."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "current_ticket_number": {"type": "string", "description": "Current ticket number."},
                        "current_flight_number": {"type": "string", "description": "Current flight number."},
                        "new_flight_number": {"type": "string", "description": "Requested new flight number."},
                        "from_": {"type": "string", "description": "Departure airport code."},
                        "new_departure_time": {
                            "type": "string",
                            "description": "Requested new departure time (YYYY-MM-DD HH:MM).",
                        },
                        "new_arrival_time": {
                            "type": "string",
                            "description": "Requested new arrival time (YYYY-MM-DD HH:MM).",
                        },
                    },
                    "required": [
                        "current_ticket_number",
                        "current_flight_number",
                        "new_flight_number",
                        "from_",
                    ],
                },
            },
            {
                "type": "function",
                "name": "confirm_flight_change",
                "description": (
                    "Execute a flight change ONLY after the authenticated customer has approved the proposal "
                    "via the application UI confirmation control."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "proposal_id": {"type": "string", "description": "Proposal ID created by check_change_booking."},
                        "idempotency_key": {"type": "string", "description": "Idempotency key for safe execution."},
                    },
                    "required": ["proposal_id"],
                },
            },
        ]

    async def execute_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        handlers: dict[str, Callable[..., Awaitable[str]]] = {
            "search_airline_knowledgebase": self.search_airline_knowledgebase,
            "query_flights": self.query_flights,
            "load_user_flight_info": self.load_user_flight_info,
            "check_flight_status": self.check_flight_status,
            "check_change_booking": self.check_change_booking,
            "confirm_flight_change": self.confirm_flight_change,
        }
        handler = handlers.get(tool_name)
        if handler is None:
            return json.dumps({"error": "Unknown flight tool."})
        safe_args = {k: v for k, v in arguments.items() if k not in {"user_id", "customer_id", "principal_id"}}
        try:
            return await handler(**safe_args)
        except TypeError:
            return json.dumps({"error": "Invalid arguments for flight tool."})

    async def search_airline_knowledgebase(self, search_query: str) -> str:
        sources = await self._search_client.search(search_query, topk=3)
        if self._grounding_callback and sources:
            await self._grounding_callback(sources)
        if not sources:
            return "No matching airline policy articles were found."
        return "\n\n".join(f"[{s['chunk_id']}] {s['title']}\n{s['chunk']}" for s in sources)

    async def query_flights(self, from_: str, to: str, departure_time: str) -> str:
        try:
            dp_dt = dateutil_parser.parse(departure_time)
        except (ValueError, TypeError):
            return "Unable to parse the requested departure time. Please use YYYY-MM-DD HH:MM."

        lines: list[str] = []
        for flight_num, delta in (("AA479", -1), ("AA490", -2), ("AA423", -3)):
            new_dp = dp_dt + timedelta(hours=delta)
            new_ar = new_dp + timedelta(hours=2)
            lines.append(
                f"Flight number: {flight_num}, From: {from_}, To: {to}, "
                f"Departure: {new_dp.strftime('%Y-%m-%d %H:%M')}, "
                f"Arrival: {new_ar.strftime('%Y-%m-%d %H:%M')}, Status: On time."
            )
        return "\n".join(lines)

    async def load_user_flight_info(self) -> str:
        async with self._db.flight_session_factory() as db_session:
            result = await db_session.execute(
                select(Flight).where(
                    Flight.customer_id == self._auth_ctx.customer_id,
                    Flight.status == "open",
                )
            )
            flights = list(result.scalars().all())

        if not flights:
            return "No open flight bookings were found for your account."

        return json.dumps(
            [
                {
                    "flight_id": flight.id,
                    "airline": flight.airline,
                    "flight_num": flight.flight_num,
                    "seat_num": flight.seat_num,
                    "departure_airport": flight.departure_airport,
                    "arrival_airport": flight.arrival_airport,
                    "departure_time": flight.departure_time.strftime("%Y-%m-%d %H:%M") if flight.departure_time else None,
                    "arrival_time": flight.arrival_time.strftime("%Y-%m-%d %H:%M") if flight.arrival_time else None,
                    "ticket_class": flight.ticket_class,
                    "ticket_num": flight.ticket_num,
                    "gate": flight.gate,
                    "status": flight.status,
                }
                for flight in flights
            ]
        )

    async def check_flight_status(self, flight_num: str, from_: str) -> str:
        async with self._db.flight_session_factory() as db_session:
            result = await db_session.execute(
                select(Flight).where(
                    Flight.customer_id == self._auth_ctx.customer_id,
                    Flight.flight_num == flight_num,
                    Flight.departure_airport == from_,
                    Flight.status == "open",
                )
            )
            flight = result.scalars().first()

        if flight is None:
            return "Record not found."

        return json.dumps(
            {
                "flight_num": flight.flight_num,
                "departure_airport": flight.departure_airport,
                "arrival_airport": flight.arrival_airport,
                "departure_time": flight.departure_time.strftime("%Y-%m-%d %H:%M") if flight.departure_time else None,
                "arrival_time": flight.arrival_time.strftime("%Y-%m-%d %H:%M") if flight.arrival_time else None,
                "status": flight.status,
            }
        )

    async def check_change_booking(
        self,
        current_ticket_number: str,
        current_flight_number: str,
        new_flight_number: str,
        from_: str,
        new_departure_time: Optional[str] = None,
        new_arrival_time: Optional[str] = None,
    ) -> str:
        async with self._db.flight_session_factory() as db_session:
            result = await db_session.execute(
                select(Flight).where(
                    Flight.ticket_num == current_ticket_number,
                    Flight.customer_id == self._auth_ctx.customer_id,
                    Flight.status == "open",
                )
            )
            flight = result.scalars().first()

        if flight is None:
            return "Record not found."

        dep_str = new_departure_time or (
            (flight.departure_time + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")
            if flight.departure_time
            else "2027-03-15 12:30"
        )
        arr_str = new_arrival_time or (
            (flight.arrival_time + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")
            if flight.arrival_time
            else "2027-03-15 14:45"
        )
        charge = 80
        payload = {
            "current_ticket_number": flight.ticket_num,
            "current_flight_number": current_flight_number,
            "new_flight_number": new_flight_number,
            "from_": from_,
            "new_departure_time": dep_str,
            "new_arrival_time": arr_str,
        }
        summary = {
            "title": "Confirm Flight Change",
            "current_ticket_number": flight.ticket_num,
            "current_flight_number": flight.flight_num,
            "new_flight_number": new_flight_number,
            "route": f"{flight.departure_airport} -> {flight.arrival_airport}",
            "new_departure_time": dep_str,
            "new_arrival_time": arr_str,
            "quoted_fee": charge,
        }

        proposal = await self._db.create_mutation_proposal(
            principal_id=self._auth_ctx.principal_id,
            customer_id=self._auth_ctx.customer_id,
            session_id=self._session_id,
            session_epoch=self._session_epoch,
            snapshot_rev=self._snapshot_rev_provider(),
            domain=self.agent_name,
            operation="flight_change",
            resource_id=str(flight.id),
            resource_version=compute_flight_version(flight),
            payload=payload,
            summary=summary,
            quoted_fee=charge,
            ttl_seconds=self._proposal_ttl_seconds,
        )
        if self._proposal_callback:
            await self._proposal_callback(proposal)

        return json.dumps(
            {
                "status": "proposal_created",
                "proposal_id": proposal["proposal_id"],
                "quoted_fee": charge,
                "expires_at": proposal["expires_at"],
                "message": (
                    f"Changing ticket {flight.ticket_num} from {flight.flight_num} to {new_flight_number} "
                    f"({dep_str} - {arr_str}) costs ${charge}. "
                    f"Please review and click Confirm on screen to apply this change."
                ),
            }
        )

    async def confirm_flight_change(
        self,
        proposal_id: str,
        idempotency_key: Optional[str] = None,
    ) -> str:
        """Executes only an already-UI-approved proposal; verbal transcripts alone never authorize writes."""
        try:
            outcome = await self._db.confirm_and_execute_proposal(
                proposal_id=proposal_id,
                principal_id=self._auth_ctx.principal_id,
                customer_id=self._auth_ctx.customer_id,
                session_id=self._session_id,
                session_epoch=self._session_epoch,
                idempotency_key=idempotency_key or f"tool-{proposal_id}",
                require_already_approved=True,
                domain_hint=self.agent_name,
            )
            return json.dumps(outcome)
        except ProposalNotFoundError:
            return "Record not found."
        except ProposalStateError:
            return (
                "Confirmation required: this flight change cannot be applied until you click Confirm "
                "on the confirmation card in the application."
            )
        except MutationExecutionError as exc:
            return str(exc)


Flight_Tools = FlightTools
