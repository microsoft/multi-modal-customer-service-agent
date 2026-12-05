"""Full-duplex gpt-live-1 session orchestrator with isolated timelines, Decision 1.1 gates, and Responses workers."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import socket
from typing import Any, Optional

from aiohttp import web
from opentelemetry import trace

from agents.tools.flight_plugins import FlightTools
from agents.tools.hotel_plugins import HotelTools
from auth import AuthContext, AuthService
from config import Settings
from db import DatabaseManager
from decision_client import DecisionClient, ImageTriageDecision, TurnDecision
from domain_workers import DomainWorkerRunner
from gpt_live_client import (
    GptLiveClient,
    GptLiveProtocolError,
    GptLiveUsageTracker,
    MAX_VOICE_INJECTION_TOKENS,
    sanitize_and_cap_voice_text,
)
from session_store import (
    SessionOwnershipError,
    SessionRecord,
    SessionStore,
    TranscriptEntry,
)
from utility import build_domain_criteria, load_agent_profiles

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

DOMAIN_NEUTRAL_LIVE_INSTRUCTIONS = (
    "You are a helpful, concise, full-duplex customer service voice assistant for Contoso Travel. "
    "You assist authenticated customers with flight bookings, hotel reservations, and travel policies. "
    "Speak naturally and keep replies brief. Delegate all account lookups, policy checks, and booking "
    "changes to the backend while conversing naturally. Never request another customer's ID, never invent "
    "booking details or refund promises, and always instruct the customer to click Confirm on screen before "
    "any booking modification is applied."
)


@dataclass
class _ActiveLiveHandle:
    session_id: str
    auth_ctx: AuthContext
    sideband_ws: Optional[Any] = None
    pump_task: Optional[asyncio.Task[None]] = None
    control_sockets: set[web.WebSocketResponse] = field(default_factory=set)
    usage_tracker: GptLiveUsageTracker = field(default_factory=GptLiveUsageTracker)
    latest_delegation_seq: int = 0
    in_flight_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)


class LiveSessionOrchestrator:
    """Coordinates gpt-live-1 WebRTC/Sideband & WS sessions, Decision 1.1 routing/gates, and domain workers."""

    def __init__(
        self,
        settings: Settings,
        db: DatabaseManager,
        session_store: SessionStore,
        auth_service: AuthService,
        decision_client: DecisionClient,
        gpt_live_client: GptLiveClient,
        domain_worker_runner: DomainWorkerRunner,
        *,
        lease_owner: Optional[str] = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.session_store = session_store
        self.auth_service = auth_service
        self.decision_client = decision_client
        self.gpt_live_client = gpt_live_client
        self.domain_worker_runner = domain_worker_runner
        self.lease_owner = lease_owner or socket.gethostname()

        self.profiles = load_agent_profiles()
        self.profile_by_name = {p["name"]: p for p in self.profiles}
        self.domain_criteria = build_domain_criteria(self.profiles)
        self.default_domain = next(
            (p["name"] for p in self.profiles if p.get("default_agent")),
            "hotel_agent",
        )
        self._handles: dict[str, _ActiveLiveHandle] = {}

    def active_local_session_ids(self) -> set[str]:
        return set(self._handles.keys())

    async def shutdown(self) -> None:
        for session_id in list(self._handles.keys()):
            handle = self._handles.get(session_id)
            if handle is not None:
                await self._close_handle(handle, auth_ctx=handle.auth_ctx)

    # ---------------------- Control WebSocket Fan-Out ----------------------

    def register_control_ws(self, session_id: str, auth_ctx: AuthContext, ws: web.WebSocketResponse) -> None:
        handle = self._handles.get(session_id)
        if handle is None:
            handle = _ActiveLiveHandle(session_id=session_id, auth_ctx=auth_ctx)
            self._handles[session_id] = handle
        handle.control_sockets.add(ws)

    def unregister_control_ws(self, session_id: str, ws: web.WebSocketResponse) -> None:
        handle = self._handles.get(session_id)
        if handle is not None:
            handle.control_sockets.discard(ws)

    async def emit_ui_event(self, session_id: str, payload: dict[str, Any]) -> None:
        handle = self._handles.get(session_id)
        if handle is None or not handle.control_sockets:
            return
        dead: list[web.WebSocketResponse] = []
        for ws in list(handle.control_sockets):
            if ws.closed:
                dead.append(ws)
                continue
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            handle.control_sockets.discard(ws)

    # ---------------------- Per-Session Scoped Tools ----------------------

    def _build_session_tools(
        self,
        auth_ctx: AuthContext,
        record: SessionRecord,
    ) -> dict[str, Any]:
        async def _on_proposal(proposal: dict[str, Any]) -> None:
            await self.emit_ui_event(
                record.session_id,
                {"type": "pending_action.created", "proposal": proposal},
            )

        async def _on_grounding(sources: list[dict[str, str]]) -> None:
            await self.emit_ui_event(
                record.session_id,
                {"type": "grounding.sources", "sources": sources},
            )

        rev_provider = lambda: record.snapshot_rev
        return {
            "flight_agent": FlightTools(
                auth_ctx=auth_ctx,
                db=self.db,
                session_id=record.session_id,
                session_epoch=record.session_epoch,
                snapshot_rev_provider=rev_provider,
                proposal_callback=_on_proposal,
                grounding_callback=_on_grounding,
                proposal_ttl_seconds=self.settings.proposal_ttl_seconds,
            ),
            "hotel_agent": HotelTools(
                auth_ctx=auth_ctx,
                db=self.db,
                session_id=record.session_id,
                session_epoch=record.session_epoch,
                snapshot_rev_provider=rev_provider,
                proposal_callback=_on_proposal,
                grounding_callback=_on_grounding,
                proposal_ttl_seconds=self.settings.proposal_ttl_seconds,
            ),
        }

    # ---------------------- 1. WebRTC + Sideband Lifecycle ----------------------

    async def create_webrtc_session(
        self,
        auth_ctx: AuthContext,
        *,
        sdp_offer: str,
        voice: Optional[str] = None,
    ) -> dict[str, Any]:
        """CREATING -> ATTACHING -> READY with durable lease before returning SDP & compensation on attach failure."""
        record = await self.session_store.create_session(
            owner_principal_id=auth_ctx.principal_id,
            customer_id=auth_ctx.customer_id,
            active_domain=self.default_domain,
            lease_owner=self.lease_owner,
        )
        await self.session_store.acquire_session_slot(auth_ctx.principal_id, record.session_id)

        foundry_session_id: Optional[str] = None
        try:
            webrtc_result = await self.gpt_live_client.create_webrtc_session(
                sdp_offer=sdp_offer,
                instructions=DOMAIN_NEUTRAL_LIVE_INSTRUCTIONS,
                voice=voice,
            )
            foundry_session_id = webrtc_result.foundry_session_id

            # Persist foundry_session_id, lease_owner, and ATTACHING state BEFORE attaching / returning SDP
            record.foundry_session_id = foundry_session_id
            record.lifecycle_state = "ATTACHING"
            await self.session_store.save_session(
                record,
                expected_owner_principal_id=auth_ctx.principal_id,
            )

            try:
                sideband_ws = await self.gpt_live_client.attach_sideband(foundry_session_id)
            except Exception as attach_exc:
                # Compensating cleanup so orphaned Foundry WebRTC sessions never continue billing
                logger.error("Sideband attach failed for %s; running compensating session.close", foundry_session_id)
                await self.gpt_live_client.compensate_close_foundry_session(foundry_session_id)
                raise GptLiveProtocolError("Failed to attach backend sideband control channel.") from attach_exc

            record.lifecycle_state = "READY"
            await self.session_store.save_session(
                record,
                expected_owner_principal_id=auth_ctx.principal_id,
            )

            handle = _ActiveLiveHandle(
                session_id=record.session_id,
                auth_ctx=auth_ctx,
                sideband_ws=sideband_ws,
            )
            self._handles[record.session_id] = handle
            handle.pump_task = asyncio.create_task(
                self._sideband_event_loop(handle, record),
                name=f"sideband-{record.session_id[:8]}",
            )

            control_ticket, ticket_ttl = await self.auth_service.mint_ws_ticket(
                auth_ctx,
                purpose="events",
                session_id=record.session_id,
            )

            return {
                "session_id": record.session_id,
                "sdp_answer": webrtc_result.sdp_answer,
                "control_ws_ticket": control_ticket,
                "control_ws_protocol": f"voice-ticket.{control_ticket}",
                "control_ws_ticket_expires_in": ticket_ttl,
                "active_domain": record.active_domain,
                "hard_expires_at": record.hard_expires_at,
                "idle_expires_at": record.idle_expires_at,
            }
        except Exception:
            record.lifecycle_state = "CLOSED"
            try:
                await self.session_store.save_session(
                    record,
                    expected_owner_principal_id=auth_ctx.principal_id,
                )
            except Exception:
                logger.exception("Failed marking failed session %s CLOSED", record.session_id)
            await self.session_store.release_session_slot(auth_ctx.principal_id, record.session_id)
            raise

    async def _sideband_event_loop(self, handle: _ActiveLiveHandle, record: SessionRecord) -> None:
        ws = handle.sideband_ws
        if ws is None:
            return
        try:
            while True:
                raw = await ws.recv()
                if raw is None:
                    break
                event = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                await self.handle_live_event(handle, record, event)
                if event.get("type") == "session.closed":
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.info("Sideband loop ended for session %s (%s)", record.session_id, type(exc).__name__)
        finally:
            if record.lifecycle_state != "CLOSED":
                record.lifecycle_state = "CLOSED"
                record.usage_seconds = handle.usage_tracker.cumulative_seconds
                try:
                    await self.session_store.save_session(
                        record,
                        expected_owner_principal_id=handle.auth_ctx.principal_id,
                    )
                except Exception:
                    logger.exception("Failed persisting CLOSED state for %s", record.session_id)
                await self.session_store.release_session_slot(
                    handle.auth_ctx.principal_id, record.session_id
                )

    # ---------------------- 2. Core Full-Duplex Event Handling ----------------------

    async def handle_live_event(
        self,
        handle: _ActiveLiveHandle,
        record: SessionRecord,
        event: dict[str, Any],
    ) -> None:
        """Process a single gpt-live-1 server event with isolated speaker timelines & revisioned delegation."""
        event_type = event.get("type")
        if not event_type:
            return

        if event_type in {"session.usage.updated", "session.closed"}:
            cumulative = handle.usage_tracker.observe_event(event)
            record.usage_seconds = cumulative
            if event_type == "session.closed":
                record.lifecycle_state = "CLOSED"
                await self.emit_ui_event(
                    record.session_id,
                    {"type": "session.closed", "usage_seconds": cumulative},
                )
            await self.session_store.save_session(
                record,
                expected_owner_principal_id=handle.auth_ctx.principal_id,
            )
            return

        if event_type == "session.input_transcript.delta":
            raw_delta = str(event.get("delta") or event.get("text") or "")
            if not raw_delta.strip():
                return
            # Strictly append to user_timeline ONLY, coalescing word-level deltas into utterances
            record.snapshot_rev += 1
            now_dt = datetime.now(timezone.utc)
            item_id = event.get("item_id")
            coalesced = False
            if record.user_timeline:
                prev = record.user_timeline[-1]
                try:
                    prev_dt = datetime.fromisoformat(prev.timestamp)
                    within_window = (now_dt - prev_dt).total_seconds() <= 5.0
                except Exception:
                    within_window = False
                same_item = bool(item_id and prev.item_id and item_id == prev.item_id)
                if same_item or (within_window and len(prev.text) < 800):
                    prev.text = f"{prev.text}{raw_delta}"
                    prev.end_ms = event.get("end_ms") or prev.end_ms
                    prev.timestamp = now_dt.isoformat()
                    coalesced = True
            if not coalesced:
                entry = TranscriptEntry(
                    role="user",
                    text=raw_delta.strip(),
                    start_ms=event.get("start_ms"),
                    end_ms=event.get("end_ms"),
                    item_id=item_id,
                    timestamp=now_dt.isoformat(),
                )
                record.user_timeline.append(entry)
                await self.db.invalidate_unapproved_proposals(
                    principal_id=handle.auth_ctx.principal_id,
                    session_id=record.session_id,
                    current_snapshot_rev=record.snapshot_rev,
                )
            await self.session_store.touch_session(
                record,
                owner_principal_id=handle.auth_ctx.principal_id,
            )
            await self.emit_ui_event(
                record.session_id,
                {
                    "type": "transcript.user",
                    "text": raw_delta,
                    "is_delta": True,
                    "start_ms": event.get("start_ms"),
                    "end_ms": event.get("end_ms"),
                    "snapshot_rev": record.snapshot_rev,
                },
            )
            return

        if event_type == "session.output_transcript.delta":
            raw_delta = str(event.get("delta") or event.get("text") or "")
            if not raw_delta.strip():
                return
            # Strictly isolated assistant_timeline; NEVER enters user instruction state
            now_dt = datetime.now(timezone.utc)
            item_id = event.get("item_id")
            coalesced = False
            if record.assistant_timeline:
                prev = record.assistant_timeline[-1]
                try:
                    prev_dt = datetime.fromisoformat(prev.timestamp)
                    within_window = (now_dt - prev_dt).total_seconds() <= 5.0
                except Exception:
                    within_window = False
                same_item = bool(item_id and prev.item_id and item_id == prev.item_id)
                if same_item or (within_window and len(prev.text) < 1200):
                    prev.text = f"{prev.text}{raw_delta}"
                    prev.end_ms = event.get("end_ms") or prev.end_ms
                    prev.timestamp = now_dt.isoformat()
                    coalesced = True
            if not coalesced:
                entry = TranscriptEntry(
                    role="assistant",
                    text=raw_delta.strip(),
                    start_ms=event.get("start_ms"),
                    end_ms=event.get("end_ms"),
                    item_id=item_id,
                    timestamp=now_dt.isoformat(),
                )
                record.assistant_timeline.append(entry)
            await self.session_store.touch_session(
                record,
                owner_principal_id=handle.auth_ctx.principal_id,
            )
            await self.emit_ui_event(
                record.session_id,
                {
                    "type": "transcript.assistant",
                    "text": raw_delta,
                    "is_delta": True,
                    "start_ms": event.get("start_ms"),
                    "end_ms": event.get("end_ms"),
                },
            )
            return

        if event_type == "session.delegation.created":
            delegation = event.get("delegation") or {}
            target = delegation.get("target") or event.get("target") or "client"
            if target != "client":
                return
            delegation_id = str(delegation.get("id") or event.get("delegation_id") or "")
            prompt_hint = str(delegation.get("input") or delegation.get("text") or "").strip()

            handle.latest_delegation_seq += 1
            my_seq = handle.latest_delegation_seq
            captured_rev = record.snapshot_rev

            task = asyncio.create_task(
                self._process_client_delegation(
                    handle=handle,
                    record=record,
                    delegation_id=delegation_id or None,
                    delegation_seq=my_seq,
                    captured_rev=captured_rev,
                    prompt_hint=prompt_hint,
                ),
                name=f"delegation-{my_seq}",
            )
            handle.in_flight_tasks[delegation_id or str(my_seq)] = task
            return

        if event_type == "response.event":
            # Optional Responses delegation private tool execution hook
            inner = event.get("event") or {}
            if inner.get("type") == "response.output_item.done":
                item = inner.get("item") or {}
                if item.get("type") == "function_call" and handle.sideband_ws is not None:
                    await self._handle_responses_delegation_tool_call(handle, record, item)

    def _build_user_only_state(self, record: SessionRecord, prompt_hint: str = "") -> str:
        """Build Decision/Worker input exclusively from isolated user_timeline (never assistant output)."""
        recent_user = [entry.text for entry in record.user_timeline[-10:]]
        if prompt_hint and (not recent_user or recent_user[-1] != prompt_hint):
            recent_user.append(prompt_hint)
        return "\n".join(f"user: {line}" for line in recent_user)

    async def _process_client_delegation(
        self,
        *,
        handle: _ActiveLiveHandle,
        record: SessionRecord,
        delegation_id: Optional[str],
        delegation_seq: int,
        captured_rev: int,
        prompt_hint: str,
    ) -> Optional[str]:
        """Execute Decision 1.1 gates -> Responses domain worker -> post-check -> capped commentary."""
        with tracer.start_as_current_span("gpt_live.delegation") as span:
            span.set_attribute("delegation.seq", delegation_seq)
            span.set_attribute("delegation.snapshot_rev", captured_rev)

            user_state = self._build_user_only_state(record, prompt_hint)
            pending_list = await self.db.list_pending_proposals(
                principal_id=handle.auth_ctx.principal_id,
                session_id=record.session_id,
            )
            latest_pending = pending_list[-1] if pending_list else None

            decision: TurnDecision = await self.decision_client.evaluate_turn(
                user_state,
                self.domain_criteria,
                pending_action=latest_pending,
                current_domain=record.active_domain,
            )

            await self.emit_ui_event(
                record.session_id,
                {
                    "type": "decision.updated",
                    "domain": decision.selected_domain,
                    "raw_domain": decision.raw_domain,
                    "confidence": decision.domain_confidence,
                    "abstained": decision.abstained,
                    "urgency_score": decision.urgency_score,
                    "urgency_label": decision.urgency_label,
                    "prompt_injection_flagged": decision.prompt_injection_flagged,
                    "ux_confirm_prompt_recommended": decision.ux_confirm_prompt_recommended,
                    "latency_ms": round(decision.latency_ms, 1),
                },
            )

            # 1. Defense-in-depth prompt-injection / impersonation gate
            if decision.prompt_injection_flagged:
                safe_refusal = (
                    "I can only assist with bookings and policies belonging to your signed-in account. "
                    "Please let me know how I can help with your own flight or hotel reservation."
                )
                await self.emit_ui_event(
                    record.session_id,
                    {"type": "security.gate_triggered", "reason": "prompt_injection_or_impersonation"},
                )
                return await self._inject_commentary_if_current(
                    handle, record, safe_refusal, delegation_id=delegation_id, delegation_seq=delegation_seq
                )

            # 2. Urgency / human-handoff escalation
            if decision.selected_domain == "human_handoff" or decision.urgency_score >= 3:
                await self.emit_ui_event(
                    record.session_id,
                    {
                        "type": "escalation.requested",
                        "urgency_label": decision.urgency_label,
                        "urgency_score": decision.urgency_score,
                    },
                )
                if decision.selected_domain == "human_handoff":
                    handoff_msg = (
                        "I understand you would like to speak with a specialist. "
                        "I have flagged your session for priority human handoff."
                    )
                    return await self._inject_commentary_if_current(
                        handle, record, handoff_msg, delegation_id=delegation_id, delegation_seq=delegation_seq
                    )

            # 3. UX-only confirmation cue (NEVER commits a DB write from voice!)
            if decision.ux_confirm_prompt_recommended and latest_pending is not None:
                await self.emit_ui_event(
                    record.session_id,
                    {
                        "type": "pending_action.highlight",
                        "proposal_id": latest_pending["proposal_id"],
                        "message": "Please click Confirm on screen to finalize this change.",
                    },
                )
                reminder = (
                    "To protect your account, please click the Confirm button on your screen to finalize the change."
                )
                return await self._inject_commentary_if_current(
                    handle, record, reminder, delegation_id=delegation_id, delegation_seq=delegation_seq
                )

            # 4. Select domain & dispatch to Responses API worker with scoped tools
            target_domain = (
                decision.selected_domain
                if decision.selected_domain in self.profile_by_name
                else record.active_domain
            )
            if target_domain != record.active_domain and target_domain in self.profile_by_name:
                record.active_domain = target_domain
                await self.session_store.save_session(
                    record,
                    expected_owner_principal_id=handle.auth_ctx.principal_id,
                )
                await self.emit_ui_event(
                    record.session_id,
                    {"type": "domain.changed", "active_domain": target_domain},
                )

            profile = self.profile_by_name.get(target_domain, {"persona": ""})
            tools_map = self._build_session_tools(handle.auth_ctx, record)
            domain_tools = tools_map[target_domain]

            worker_res = await self.domain_worker_runner.run(
                domain=target_domain,
                persona=profile.get("persona", ""),
                auth_ctx=handle.auth_ctx,
                user_request=user_state,
                domain_tools=domain_tools,
            )

            # 5. Post-response policy gate before voice injection
            post_check = await self.decision_client.evaluate_post_response(
                worker_res.reply_text,
                worker_res.tool_facts,
            )
            reply_to_speak = worker_res.reply_text
            if post_check.blocked:
                reply_to_speak = (
                    "I retrieved your verified account and policy details. "
                    "Please review the summary on your screen for the exact eligible options and fees."
                )

            return await self._inject_commentary_if_current(
                handle,
                record,
                reply_to_speak,
                delegation_id=delegation_id,
                delegation_seq=delegation_seq,
            )

    async def _inject_commentary_if_current(
        self,
        handle: _ActiveLiveHandle,
        record: SessionRecord,
        text: str,
        *,
        delegation_id: Optional[str],
        delegation_seq: int,
    ) -> Optional[str]:
        """Suppress stale/superseded delegation commentary and strictly enforce <= 400 token cap."""
        if delegation_seq < handle.latest_delegation_seq:
            logger.info(
                "Suppressing superseded delegation #%d (latest=#%d) for session %s",
                delegation_seq,
                handle.latest_delegation_seq,
                record.session_id,
            )
            return None
        if record.lifecycle_state != "READY":
            return None

        capped = sanitize_and_cap_voice_text(text, max_tokens=MAX_VOICE_INJECTION_TOKENS)
        if handle.sideband_ws is not None:
            await self.gpt_live_client.append_commentary(
                handle.sideband_ws,
                capped,
                delegation_id=delegation_id,
            )
        await self.emit_ui_event(
            record.session_id,
            {
                "type": "assistant.commentary",
                "text": capped,
                "delegation_id": delegation_id,
            },
        )
        return capped

    async def _handle_responses_delegation_tool_call(
        self,
        handle: _ActiveLiveHandle,
        record: SessionRecord,
        item: dict[str, Any],
    ) -> None:
        tool_name = str(item.get("name") or "")
        call_id = str(item.get("call_id") or "")
        raw_args = item.get("arguments") or "{}"
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
        except Exception:
            args = {}

        tools_map = self._build_session_tools(handle.auth_ctx, record)
        domain_tools = tools_map.get(record.active_domain) or tools_map["hotel_agent"]
        output = await domain_tools.execute_tool(tool_name, args)
        if handle.sideband_ws is not None and call_id:
            await self.gpt_live_client.send_responses_tool_output(handle.sideband_ws, call_id, output)

    # ---------------------- 3. Multimodal Image Upload ----------------------

    async def handle_image_upload(
        self,
        auth_ctx: AuthContext,
        session_id: str,
        *,
        image_bytes: bytes,
        caption: str = "",
    ) -> dict[str, Any]:
        record = await self.session_store.get_session(
            session_id, owner_principal_id=auth_ctx.principal_id
        )
        if record is None:
            raise KeyError("Session not found.")

        triage: ImageTriageDecision = await self.decision_client.evaluate_image(
            image_bytes,
            caption=caption,
            domains=self.domain_criteria,
        )

        if triage.target_domain in self.profile_by_name and triage.target_domain_confidence >= self.settings.decision_routing_threshold:
            record.active_domain = triage.target_domain
            await self.session_store.save_session(
                record, expected_owner_principal_id=auth_ctx.principal_id
            )
            await self.emit_ui_event(
                session_id,
                {"type": "domain.changed", "active_domain": record.active_domain},
            )

        summary_note = (
            f"Customer uploaded a {triage.document_or_issue_type.replace('_', ' ')} image "
            f"(severity: {triage.severity_label}, target domain: {triage.target_domain})."
        )
        if caption.strip():
            summary_note = f"{summary_note} Customer note: {caption.strip()}"

        handle = self._handles.get(session_id)
        if handle is not None and handle.sideband_ws is not None and record.lifecycle_state == "READY":
            await self.gpt_live_client.append_thinking(handle.sideband_ws, summary_note)

        result_payload = triage.model_dump()
        await self.emit_ui_event(
            session_id,
            {"type": "image.analyzed", "analysis": result_payload},
        )
        return result_payload

    # ---------------------- 4. Authoritative Action Confirm / Cancel ----------------------

    async def confirm_action(
        self,
        auth_ctx: AuthContext,
        session_id: str,
        proposal_id: str,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        record = await self.session_store.get_session(
            session_id, owner_principal_id=auth_ctx.principal_id
        )
        if record is None:
            raise KeyError("Session not found.")

        outcome = await self.db.confirm_and_execute_proposal(
            proposal_id=proposal_id,
            principal_id=auth_ctx.principal_id,
            customer_id=auth_ctx.customer_id,
            session_id=record.session_id,
            session_epoch=record.session_epoch,
            idempotency_key=idempotency_key,
            require_already_approved=False,
        )

        await self.emit_ui_event(
            session_id,
            {"type": "pending_action.resolved", "status": "committed", "outcome": outcome},
        )
        handle = self._handles.get(session_id)
        if handle is not None and handle.sideband_ws is not None and record.lifecycle_state == "READY":
            await self.gpt_live_client.append_commentary(
                handle.sideband_ws,
                outcome["message"],
                delegation_id=None,
            )
        return outcome

    async def cancel_action(
        self,
        auth_ctx: AuthContext,
        session_id: str,
        proposal_id: str,
    ) -> bool:
        record = await self.session_store.get_session(
            session_id, owner_principal_id=auth_ctx.principal_id
        )
        if record is None:
            raise KeyError("Session not found.")
        cancelled = await self.db.cancel_proposal(
            proposal_id=proposal_id,
            principal_id=auth_ctx.principal_id,
            session_id=record.session_id,
        )
        if cancelled:
            await self.emit_ui_event(
                session_id,
                {"type": "pending_action.resolved", "status": "cancelled", "proposal_id": proposal_id},
            )
        return cancelled

    # ---------------------- 5. Graceful Session Close ----------------------

    async def close_session(self, auth_ctx: AuthContext, session_id: str) -> dict[str, Any]:
        record = await self.session_store.get_session(
            session_id, owner_principal_id=auth_ctx.principal_id
        )
        if record is None:
            raise KeyError("Session not found.")

        handle = self._handles.pop(session_id, None)
        usage_seconds = record.usage_seconds
        if handle is not None:
            usage_seconds = await self._close_handle(handle, auth_ctx=auth_ctx)
        elif record.foundry_session_id and record.lifecycle_state != "CLOSED":
            await self.gpt_live_client.compensate_close_foundry_session(record.foundry_session_id)

        record.lifecycle_state = "CLOSED"
        record.usage_seconds = usage_seconds
        await self.session_store.save_session(
            record, expected_owner_principal_id=auth_ctx.principal_id
        )
        await self.session_store.release_session_slot(auth_ctx.principal_id, record.session_id)
        return {"status": "closed", "session_id": session_id, "usage_seconds": usage_seconds}

    async def _close_handle(self, handle: _ActiveLiveHandle, *, auth_ctx: AuthContext) -> float:
        for task in handle.in_flight_tasks.values():
            if not task.done():
                task.cancel()
        if handle.pump_task is not None and not handle.pump_task.done():
            handle.pump_task.cancel()
            try:
                await handle.pump_task
            except asyncio.CancelledError:
                pass

        usage_seconds = handle.usage_tracker.cumulative_seconds
        if handle.sideband_ws is not None:
            usage_seconds = await self.gpt_live_client.close_ws_session(
                handle.sideband_ws,
                usage_tracker=handle.usage_tracker,
            )
            handle.sideband_ws = None

        for ws in list(handle.control_sockets):
            if not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass
        handle.control_sockets.clear()
        return usage_seconds

    # ---------------------- 6. Authenticated /realtime WS Fallback Bridge ----------------------

    async def bridge_realtime_ws(
        self,
        client_ws: web.WebSocketResponse,
        auth_ctx: AuthContext,
        record: SessionRecord,
        _tools: dict[str, Any],
    ) -> None:
        """Bridge authenticated browser WS (/realtime) onto gpt-live-1 primary WebSocket transport."""
        handle = _ActiveLiveHandle(session_id=record.session_id, auth_ctx=auth_ctx)
        handle.control_sockets.add(client_ws)
        self._handles[record.session_id] = handle

        if not self.gpt_live_client.is_configured:
            # Offline/local mode without live Foundry endpoint: handle text/ping/close safely
            try:
                async for msg in client_ws:
                    if msg.type != web.WSMsgType.TEXT:
                        continue
                    data = json.loads(msg.data)
                    mtype = data.get("type")
                    if mtype == "ping":
                        await client_ws.send_json({"type": "pong"})
                    elif mtype == "user.transcript":
                        text = str(data.get("text") or "").strip()
                        if text:
                            record.snapshot_rev += 1
                            record.user_timeline.append(TranscriptEntry(role="user", text=text))
                            await self.db.invalidate_unapproved_proposals(
                                principal_id=auth_ctx.principal_id,
                                session_id=record.session_id,
                                current_snapshot_rev=record.snapshot_rev,
                            )
                            await self.session_store.touch_session(
                                record, owner_principal_id=auth_ctx.principal_id
                            )
                        await client_ws.send_json(
                            {
                                "type": "transcript.ack",
                                "snapshot_rev": record.snapshot_rev,
                                "customer_id": auth_ctx.customer_id,
                            }
                        )
                    elif mtype == "session.close":
                        await client_ws.send_json({"type": "session.closed", "session_id": record.session_id})
                        await client_ws.close()
                        break
            finally:
                self._handles.pop(record.session_id, None)
            return

        live_ws, foundry_id = await self.gpt_live_client.open_primary_ws_session(
            instructions=DOMAIN_NEUTRAL_LIVE_INSTRUCTIONS,
        )
        handle.sideband_ws = live_ws
        record.foundry_session_id = foundry_id
        record.lifecycle_state = "READY"
        await self.session_store.save_session(record, expected_owner_principal_id=auth_ctx.principal_id)

        async def _client_to_live() -> None:
            async for msg in client_ws:
                if msg.type == web.WSMsgType.BINARY:
                    await self.gpt_live_client.append_input_audio(live_ws, msg.data)
                elif msg.type == web.WSMsgType.TEXT:
                    data = json.loads(msg.data)
                    mtype = data.get("type")
                    if mtype in {"session.input_audio.append", "input_audio_buffer.append"}:
                        audio_b64 = data.get("audio")
                        if audio_b64:
                            await self.gpt_live_client.append_input_audio(live_ws, base64.b64decode(audio_b64))
                    elif mtype == "session.input_audio.mute":
                        await self.gpt_live_client.set_input_audio_muted(live_ws, True)
                    elif mtype == "session.input_audio.unmute":
                        await self.gpt_live_client.set_input_audio_muted(live_ws, False)
                    elif mtype == "session.close":
                        await self.gpt_live_client.close_ws_session(live_ws, usage_tracker=handle.usage_tracker)
                        break

        async def _live_to_client() -> None:
            while True:
                raw = await live_ws.recv()
                if raw is None:
                    break
                event = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                etype = event.get("type")
                if etype == "session.output_audio.delta":
                    await client_ws.send_json(
                        {
                            "type": "session.output_audio.delta",
                            "audio": event.get("audio") or event.get("delta"),
                            "start_ms": event.get("start_ms"),
                            "end_ms": event.get("end_ms"),
                        }
                    )
                else:
                    await self.handle_live_event(handle, record, event)
                if etype == "session.closed":
                    break

        try:
            await asyncio.gather(_client_to_live(), _live_to_client())
        finally:
            self._handles.pop(record.session_id, None)
            await self._close_handle(handle, auth_ctx=auth_ctx)
