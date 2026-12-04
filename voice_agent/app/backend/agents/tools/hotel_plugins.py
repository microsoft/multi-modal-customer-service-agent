"""Per-session authenticated hotel domain tools backed by async SQLAlchemy 2.x."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy import select

from auth import AuthContext
from db import (
    DatabaseManager,
    MutationExecutionError,
    ProposalNotFoundError,
    ProposalStateError,
    Reservation,
    compute_reservation_version,
)

logger = logging.getLogger(__name__)

DEFAULT_HOTEL_POLICY_PATH = Path(__file__).resolve().parents[2] / "data" / "hotel_policy.json"


class _LexicalFallbackSearch:
    """Lightweight deterministic fallback search over local hotel policy JSON files."""

    def __init__(self, policy_path: Path) -> None:
        self._chunks: list[dict[str, Any]] = []
        if policy_path.exists():
            with open(policy_path, "r", encoding="utf-8") as fh:
                self._chunks = json.load(fh)

    async def search(self, query: str, topk: int = 3) -> list[dict[str, str]]:
        terms = {t.lower() for t in query.split() if len(t) > 2}
        scored: list[tuple[int, dict[str, Any]]] = []
        for item in self._chunks:
            haystack = f"{item.get('hotel', '')} {item.get('policy_name', '')} {item.get('policy_text', '')}".lower()
            score = sum(1 for term in terms if term in haystack)
            scored.append((score, item))
        scored.sort(key=lambda pair: (pair[0], str(pair[1].get("id", ""))), reverse=True)
        top_items = [item for _, item in scored[:topk]]
        return [
            {
                "chunk_id": str(item.get("id", "")),
                "title": f"{item.get('hotel', 'Hotel')} - {item.get('policy_name', 'Policy')}",
                "chunk": str(item.get("policy_text", "")),
            }
            for item in top_items
        ]


class HotelTools:
    """Hotel-domain tools bound to a single immutable AuthContext and session."""

    agent_name = "hotel_agent"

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
        self._search_client = search_client or _LexicalFallbackSearch(DEFAULT_HOTEL_POLICY_PATH)
        self._proposal_ttl_seconds = proposal_ttl_seconds

    @staticmethod
    def tool_definitions() -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "name": "search_hotel_knowledgebase",
                "description": "Search the hotel policy knowledge base to answer hotel policy questions.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "search_query": {"type": "string", "description": "The hotel policy question or search query."}
                    },
                    "required": ["search_query"],
                },
            },
            {
                "type": "function",
                "name": "query_rooms",
                "description": "Query available room types for a given hotel and stay dates.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "hotel_id": {"type": "string", "description": "Hotel identifier."},
                        "check_in_date": {"type": "string", "description": "Check-in date (YYYY-MM-DD)."},
                        "check_out_date": {"type": "string", "description": "Check-out date (YYYY-MM-DD)."},
                    },
                    "required": ["hotel_id", "check_in_date", "check_out_date"],
                },
            },
            {
                "type": "function",
                "name": "load_user_reservation_info",
                "description": "Load active hotel reservations for the authenticated customer.",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
            {
                "type": "function",
                "name": "check_reservation_status",
                "description": "Check status for one of the authenticated customer's hotel reservations.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "reservation_id": {"type": "string", "description": "Reservation identifier."}
                    },
                    "required": ["reservation_id"],
                },
            },
            {
                "type": "function",
                "name": "check_change_reservation",
                "description": (
                    "Check feasibility and fee for changing the authenticated customer's hotel reservation, "
                    "and create an out-of-band confirmation proposal card in the UI."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "current_reservation_id": {"type": "string", "description": "Current reservation ID."},
                        "new_check_in_date": {"type": "string", "description": "Requested check-in date (YYYY-MM-DD)."},
                        "new_check_out_date": {"type": "string", "description": "Requested check-out date (YYYY-MM-DD)."},
                        "new_room_type": {"type": "string", "description": "Requested room type (Standard, Deluxe, Suite)."},
                    },
                    "required": [
                        "current_reservation_id",
                        "new_check_in_date",
                        "new_check_out_date",
                        "new_room_type",
                    ],
                },
            },
            {
                "type": "function",
                "name": "confirm_reservation_change",
                "description": (
                    "Execute a reservation change ONLY after the authenticated customer has approved the proposal "
                    "via the application UI confirmation control."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "proposal_id": {"type": "string", "description": "Proposal ID created by check_change_reservation."},
                        "idempotency_key": {"type": "string", "description": "Idempotency key for safe execution."},
                    },
                    "required": ["proposal_id"],
                },
            },
        ]

    async def execute_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        handlers: dict[str, Callable[..., Awaitable[str]]] = {
            "search_hotel_knowledgebase": self.search_hotel_knowledgebase,
            "query_rooms": self.query_rooms,
            "load_user_reservation_info": self.load_user_reservation_info,
            "check_reservation_status": self.check_reservation_status,
            "check_change_reservation": self.check_change_reservation,
            "confirm_reservation_change": self.confirm_reservation_change,
        }
        handler = handlers.get(tool_name)
        if handler is None:
            return json.dumps({"error": "Unknown hotel tool."})
        safe_args = {k: v for k, v in arguments.items() if k not in {"user_id", "customer_id", "principal_id"}}
        try:
            return await handler(**safe_args)
        except TypeError:
            return json.dumps({"error": "Invalid arguments for hotel tool."})

    async def search_hotel_knowledgebase(self, search_query: str) -> str:
        sources = await self._search_client.search(search_query, topk=3)
        if self._grounding_callback and sources:
            await self._grounding_callback(sources)
        if not sources:
            return "No matching hotel policy articles were found."
        return "\n\n".join(f"[{s['chunk_id']}] {s['title']}\n{s['chunk']}" for s in sources)

    async def query_rooms(self, hotel_id: str, check_in_date: str, check_out_date: str) -> str:
        room_types = ("Standard", "Deluxe", "Suite")
        return "\n".join(
            f"Room type: {room_type}, Hotel ID: {hotel_id}, Check-in: {check_in_date}, "
            f"Check-out: {check_out_date}, Status: Available"
            for room_type in room_types
        )

    async def load_user_reservation_info(self) -> str:
        async with self._db.hotel_session_factory() as db_session:
            result = await db_session.execute(
                select(Reservation).where(
                    Reservation.customer_id == self._auth_ctx.customer_id,
                    Reservation.status == "booked",
                )
            )
            reservations = list(result.scalars().all())

        if not reservations:
            return "No active hotel reservations were found for your account."

        return json.dumps(
            [
                {
                    "reservation_id": res.id,
                    "hotel_id": res.hotel_id,
                    "room_type": res.room_type,
                    "check_in_date": res.check_in_date.strftime("%Y-%m-%d") if res.check_in_date else None,
                    "check_out_date": res.check_out_date.strftime("%Y-%m-%d") if res.check_out_date else None,
                    "status": res.status,
                }
                for res in reservations
            ]
        )

    async def check_reservation_status(self, reservation_id: str) -> str:
        try:
            res_pk = int(str(reservation_id).strip())
        except ValueError:
            return "Record not found."

        async with self._db.hotel_session_factory() as db_session:
            result = await db_session.execute(
                select(Reservation).where(
                    Reservation.id == res_pk,
                    Reservation.customer_id == self._auth_ctx.customer_id,
                    Reservation.status == "booked",
                )
            )
            reservation = result.scalars().first()

        if reservation is None:
            return "Record not found."

        return json.dumps(
            {
                "reservation_id": reservation.id,
                "hotel_id": reservation.hotel_id,
                "room_type": reservation.room_type,
                "check_in_date": reservation.check_in_date.strftime("%Y-%m-%d") if reservation.check_in_date else None,
                "check_out_date": reservation.check_out_date.strftime("%Y-%m-%d") if reservation.check_out_date else None,
                "status": reservation.status,
            }
        )

    async def check_change_reservation(
        self,
        current_reservation_id: str,
        new_check_in_date: str,
        new_check_out_date: str,
        new_room_type: str,
    ) -> str:
        try:
            res_pk = int(str(current_reservation_id).strip())
        except ValueError:
            return "Record not found."

        async with self._db.hotel_session_factory() as db_session:
            result = await db_session.execute(
                select(Reservation).where(
                    Reservation.id == res_pk,
                    Reservation.customer_id == self._auth_ctx.customer_id,
                    Reservation.status == "booked",
                )
            )
            reservation = result.scalars().first()

        if reservation is None:
            return "Record not found."

        charge = 50
        payload = {
            "current_reservation_id": str(reservation.id),
            "new_check_in_date": new_check_in_date,
            "new_check_out_date": new_check_out_date,
            "new_room_type": new_room_type,
        }
        summary = {
            "title": "Confirm Hotel Reservation Change",
            "current_reservation_id": reservation.id,
            "hotel_id": reservation.hotel_id,
            "current_room_type": reservation.room_type,
            "new_room_type": new_room_type,
            "new_check_in_date": new_check_in_date,
            "new_check_out_date": new_check_out_date,
            "quoted_fee": charge,
        }

        proposal = await self._db.create_mutation_proposal(
            principal_id=self._auth_ctx.principal_id,
            customer_id=self._auth_ctx.customer_id,
            session_id=self._session_id,
            session_epoch=self._session_epoch,
            snapshot_rev=self._snapshot_rev_provider(),
            domain=self.agent_name,
            operation="reservation_change",
            resource_id=str(reservation.id),
            resource_version=compute_reservation_version(reservation),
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
                    f"Changing reservation {reservation.id} to a {new_room_type} room "
                    f"({new_check_in_date} to {new_check_out_date}) costs ${charge}. "
                    f"Please review and click Confirm on screen to apply this change."
                ),
            }
        )

    async def confirm_reservation_change(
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
                "Confirmation required: this reservation change cannot be applied until you click Confirm "
                "on the confirmation card in the application."
            )
        except MutationExecutionError as exc:
            return str(exc)


Hotel_Tools = HotelTools
