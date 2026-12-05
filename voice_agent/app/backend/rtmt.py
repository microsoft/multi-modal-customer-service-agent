"""Authenticated WebSocket realtime voice handler with per-session principal isolation."""

from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable, Optional

from aiohttp import web

from agents.tools.flight_plugins import FlightTools
from agents.tools.hotel_plugins import HotelTools
from auth import AuthContext, AuthError, AuthService
from config import Settings
from db import DatabaseManager
from session_store import (
    SessionConcurrencyLimitError,
    SessionCorruptError,
    SessionOwnershipError,
    SessionRecord,
    SessionStore,
    TranscriptEntry,
)
from utility import build_safe_instructions, load_agent_profiles

logger = logging.getLogger(__name__)


class RTMiddleTier:
    """Authenticated WebSocket handler enforcing principal-bound sessions and per-session tools."""

    def __init__(
        self,
        settings: Settings,
        auth_service: AuthService,
        session_store: SessionStore,
        db: DatabaseManager,
        ws_bridge_handler: Optional[
            Callable[[web.WebSocketResponse, AuthContext, SessionRecord, dict[str, Any]], Awaitable[None]]
        ] = None,
    ) -> None:
        self.settings = settings
        self.auth_service = auth_service
        self.session_store = session_store
        self.db = db
        self.ws_bridge_handler = ws_bridge_handler
        self.agents = load_agent_profiles()
        self.default_agent = next(
            (a for a in self.agents if a.get("default_agent")),
            self.agents[0] if self.agents else {"name": "hotel_agent", "persona": ""},
        )

    def create_session_tools(
        self,
        auth_ctx: AuthContext,
        session_record: SessionRecord,
        *,
        proposal_callback: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
        grounding_callback: Optional[Callable[[list[dict[str, str]]], Awaitable[None]]] = None,
    ) -> dict[str, Any]:
        """Instantiate isolated per-session domain tools bound to immutable AuthContext."""
        rev_provider = lambda: session_record.snapshot_rev
        return {
            "flight_agent": FlightTools(
                auth_ctx=auth_ctx,
                db=self.db,
                session_id=session_record.session_id,
                session_epoch=session_record.session_epoch,
                snapshot_rev_provider=rev_provider,
                proposal_callback=proposal_callback,
                grounding_callback=grounding_callback,
                proposal_ttl_seconds=self.settings.proposal_ttl_seconds,
            ),
            "hotel_agent": HotelTools(
                auth_ctx=auth_ctx,
                db=self.db,
                session_id=session_record.session_id,
                session_epoch=session_record.session_epoch,
                snapshot_rev_provider=rev_provider,
                proposal_callback=proposal_callback,
                grounding_callback=grounding_callback,
                proposal_ttl_seconds=self.settings.proposal_ttl_seconds,
            ),
        }

    def build_instructions_for_domain(self, domain: str, auth_ctx: AuthContext) -> str:
        profile = next((a for a in self.agents if a.get("name") == domain), self.default_agent)
        return build_safe_instructions(profile.get("persona", ""), auth_ctx)

    async def handle_realtime_ws(self, request: web.Request) -> web.WebSocketResponse:
        """Authenticate WebSocket via Sec-WebSocket-Protocol ticket; ignore all query-param identity."""
        try:
            auth_ctx, negotiated_proto, ticket_session_id = await self.auth_service.authenticate_websocket(
                request,
                expected_purpose="realtime",
            )
        except AuthError as exc:
            if exc.status == 401:
                raise web.HTTPUnauthorized(
                    text=json.dumps({"error": exc.code, "message": exc.message}),
                    content_type="application/json",
                )
            raise web.HTTPForbidden(
                text=json.dumps({"error": exc.code, "message": exc.message}),
                content_type="application/json",
            )

        session_record: Optional[SessionRecord] = None
        if ticket_session_id:
            try:
                session_record = await self.session_store.get_session(
                    ticket_session_id,
                    owner_principal_id=auth_ctx.principal_id,
                )
            except SessionOwnershipError:
                raise web.HTTPForbidden(
                    text=json.dumps({"error": "forbidden", "message": "Session belongs to another user."}),
                    content_type="application/json",
                )
            except SessionCorruptError:
                raise web.HTTPInternalServerError(
                    text=json.dumps({"error": "corrupt_session", "message": "Session state could not be loaded."}),
                    content_type="application/json",
                )
            if session_record is None:
                raise web.HTTPNotFound(
                    text=json.dumps({"error": "session_not_found", "message": "Requested session was not found."}),
                    content_type="application/json",
                )
        else:
            session_record = await self.session_store.create_session(
                owner_principal_id=auth_ctx.principal_id,
                customer_id=auth_ctx.customer_id,
                active_domain=self.default_agent.get("name", "hotel_agent"),
            )

        try:
            await self.session_store.acquire_session_slot(auth_ctx.principal_id, session_record.session_id)
        except SessionConcurrencyLimitError:
            logger.warning("Concurrency limit reached for principal %s", auth_ctx.principal_id)
            raise web.HTTPTooManyRequests(
                text=json.dumps(
                    {
                        "error": "concurrency_limit",
                        "message": "Maximum concurrent active sessions reached for this user.",
                    }
                ),
                content_type="application/json",
            )

        ws = web.WebSocketResponse(protocols=(negotiated_proto,))
        await ws.prepare(request)

        async def _emit_proposal(proposal: dict[str, Any]) -> None:
            if not ws.closed:
                await ws.send_json({"type": "pending_action.created", "proposal": proposal})

        async def _emit_grounding(sources: list[dict[str, str]]) -> None:
            if not ws.closed:
                await ws.send_json({"type": "grounding.sources", "sources": sources})

        tools = self.create_session_tools(
            auth_ctx,
            session_record,
            proposal_callback=_emit_proposal,
            grounding_callback=_emit_grounding,
        )

        try:
            session_record.lifecycle_state = "READY"
            await self.session_store.save_session(
                session_record, expected_owner_principal_id=auth_ctx.principal_id
            )
            await ws.send_json(
                {
                    "type": "session.ready",
                    "session_id": session_record.session_id,
                    "active_domain": session_record.active_domain,
                    "display_name": auth_ctx.display_name,
                    "customer_id": auth_ctx.customer_id,
                }
            )

            if self.ws_bridge_handler is not None:
                await self.ws_bridge_handler(ws, auth_ctx, session_record, tools)
            else:
                await self._default_ws_loop(ws, auth_ctx, session_record)
        finally:
            session_record.lifecycle_state = "CLOSED"
            try:
                await self.session_store.save_session(
                    session_record, expected_owner_principal_id=auth_ctx.principal_id
                )
            except Exception:
                logger.exception("Failed saving closed state for session %s", session_record.session_id)
            await self.session_store.release_session_slot(auth_ctx.principal_id, session_record.session_id)

        return ws

    async def _default_ws_loop(
        self,
        ws: web.WebSocketResponse,
        auth_ctx: AuthContext,
        session_record: SessionRecord,
    ) -> None:
        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except json.JSONDecodeError:
                await ws.send_json({"type": "error", "message": "Invalid JSON message."})
                continue

            msg_type = data.get("type")
            if msg_type == "ping":
                await ws.send_json({"type": "pong"})
            elif msg_type == "user.transcript":
                text = str(data.get("text") or "").strip()
                if text:
                    session_record.snapshot_rev += 1
                    session_record.user_timeline.append(TranscriptEntry(role="user", text=text))
                    await self.session_store.touch_session(
                        session_record, owner_principal_id=auth_ctx.principal_id
                    )
                    await ws.send_json(
                        {
                            "type": "transcript.ack",
                            "snapshot_rev": session_record.snapshot_rev,
                            "customer_id": auth_ctx.customer_id,
                        }
                    )
            elif msg_type == "session.close":
                await ws.send_json({"type": "session.closed", "session_id": session_record.session_id})
                await ws.close()
                break

    def attach_to_app(self, app: web.Application, path: str = "/realtime") -> None:
        app.router.add_get(path, self.handle_realtime_ws)
