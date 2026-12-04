"""End-to-end tests for LiveSessionOrchestrator: WebRTC, attach compensation, supersession, timelines & images."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from types import SimpleNamespace
from typing import Any

from aiohttp.test_utils import TestClient, TestServer
import httpx
from PIL import Image
import pytest
from sqlalchemy import select

from app import create_app
from config import Settings
from db import DatabaseManager, Flight
from decision_client import DecisionClient, ImageTriageDecision, PostResponseDecision, TurnDecision
from domain_workers import DomainWorkerResult, DomainWorkerRunner
from gpt_live_client import GptLiveClient, WebRtcSessionResult
from session_store import SessionStore


class _MockSidebandWS:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.closed = False

    def push_event(self, event: dict[str, Any]) -> None:
        self._incoming.put_nowait(json.dumps(event))

    async def send(self, payload: str) -> None:
        msg = json.loads(payload)
        self.sent.append(msg)
        if msg.get("type") == "session.close":
            self.push_event({"type": "session.closed", "usage": {"seconds": 19.5}})

    async def recv(self) -> str | None:
        return await self._incoming.get()

    async def close(self) -> None:
        self.closed = True
        self._incoming.put_nowait(None)


def _sample_png_b64() -> str:
    img = Image.new("RGB", (64, 64), color=(10, 90, 180))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


async def _dev_token(client: TestClient, persona: str = "alice") -> str:
    resp = await client.post("/api/dev/token", json={"persona": persona})
    assert resp.status == 200
    return (await resp.json())["access_token"]


async def test_webrtc_attach_failure_triggers_compensating_close_and_releases_slot(
    isolated_settings: Settings,
) -> None:
    compensated: list[str] = []

    class _FailingAttachLiveClient(GptLiveClient):
        async def create_webrtc_session(self, **kwargs: Any) -> WebRtcSessionResult:
            return WebRtcSessionResult(
                foundry_session_id="foundry_fail_attach_1",
                sdp_answer="v=0\r\ns=answer\r\n",
                raw_session={"id": "foundry_fail_attach_1"},
            )

        async def attach_sideband(self, foundry_session_id: str) -> Any:
            raise ConnectionError("Simulated sideband handshake failure")

        async def compensate_close_foundry_session(self, foundry_session_id: str) -> bool:
            compensated.append(foundry_session_id)
            return True

    live_client = _FailingAttachLiveClient(isolated_settings)
    app = create_app(isolated_settings, gpt_live_client=live_client, start_reconciler=False)

    async with TestClient(TestServer(app)) as client:
        token = await _dev_token(client, "alice")
        resp = await client.post(
            "/api/live/sessions",
            headers={"Authorization": f"Bearer {token}"},
            json={"sdp": "v=0\r\ns=offer\r\n"},
        )
        assert resp.status == 502
        assert compensated == ["foundry_fail_attach_1"]

        # Verify concurrency slot was released so subsequent attempts aren't leaked
        store: SessionStore = app["session_store"]
        members = await store._set_members("active_sessions:00000000-0000-0000-0000-000000000001:11111111-1111-1111-1111-111111111111")
        assert len(members) == 0


async def test_full_duplex_delegation_isolated_timelines_ui_confirm_and_close(
    isolated_settings: Settings,
) -> None:
    sideband_ws = _MockSidebandWS()

    class _FakeLiveClient(GptLiveClient):
        async def create_webrtc_session(self, **kwargs: Any) -> WebRtcSessionResult:
            return WebRtcSessionResult(
                foundry_session_id="foundry_ok_1",
                sdp_answer="v=0\r\ns=answer\r\n",
                raw_session={"id": "foundry_ok_1"},
            )

        async def attach_sideband(self, foundry_session_id: str) -> Any:
            assert foundry_session_id == "foundry_ok_1"
            return sideband_ws

    decision_inputs: list[str] = []

    class _FakeDecisionClient(DecisionClient):
        async def evaluate_turn(self, state: str, domains: dict[str, str], **kwargs: Any) -> TurnDecision:
            decision_inputs.append(state)
            return TurnDecision(
                raw_domain="flight_agent",
                selected_domain="flight_agent",
                domain_confidence=0.95,
                domain_probabilities={"flight_agent": 0.95, "hotel_agent": 0.05},
                abstained=False,
                urgency_score=1,
                urgency_label="Moderate",
                urgency_confidence=0.88,
                prompt_injection_probability=0.02,
                prompt_injection_flagged=False,
                explicit_mutation_confirmation_probability=0.10 if kwargs.get("pending_action") else None,
                ux_confirm_prompt_recommended=False,
                latency_ms=115.0,
            )

        async def evaluate_post_response(self, proposed_reply: str, tool_facts: str) -> PostResponseDecision:
            return PostResponseDecision(policy_violation_probability=0.05, blocked=False, latency_ms=80.0)

        async def evaluate_image(self, image_bytes: bytes, *, caption: str = "", domains: Any = None) -> ImageTriageDecision:
            # Reuse real validator through super or direct call
            from image_validator import validate_and_sanitize_image
            validated = validate_and_sanitize_image(image_bytes)
            return ImageTriageDecision(
                document_or_issue_type="boarding_pass",
                document_confidence=0.96,
                severity_score=1,
                severity_label="Moderate",
                severity_confidence=0.85,
                target_domain="flight_agent",
                target_domain_confidence=0.95,
                image_width=validated.width,
                image_height=validated.height,
                image_format=validated.format,
                latency_ms=120.0,
            )

    # Fake Responses API OpenAI client driving real FlightTools (search + check_change_booking)
    call_round = {"n": 0}

    class _FakeResponsesAPI:
        async def create(self, **kwargs: Any) -> Any:
            call_round["n"] += 1
            if call_round["n"] == 1:
                return SimpleNamespace(
                    id="resp_1",
                    output=[
                        SimpleNamespace(
                            type="function_call",
                            name="search_airline_knowledgebase",
                            call_id="call_kb",
                            arguments=json.dumps({"search_query": "baggage policy"}),
                        ),
                        SimpleNamespace(
                            type="function_call",
                            name="check_change_booking",
                            call_id="call_quote",
                            arguments=json.dumps(
                                {
                                    "current_ticket_number": "TKT-ALICE-1001",
                                    "current_flight_number": "AA123",
                                    "new_flight_number": "AA490",
                                    "from_": "SEA",
                                    "new_departure_time": "2027-03-16 09:00",
                                    "new_arrival_time": "2027-03-16 11:15",
                                }
                            ),
                        ),
                    ],
                )
            return SimpleNamespace(
                id="resp_2",
                output_text="Changing your flight to AA490 costs $80. Please click Confirm on screen.",
                output=[],
            )

    fake_openai = SimpleNamespace(responses=_FakeResponsesAPI())
    worker_runner = DomainWorkerRunner(isolated_settings, openai_client=fake_openai)

    app = create_app(
        isolated_settings,
        decision_client=_FakeDecisionClient(isolated_settings),
        gpt_live_client=_FakeLiveClient(isolated_settings),
        domain_worker_runner=worker_runner,
        start_reconciler=False,
    )

    async with TestClient(TestServer(app)) as client:
        token = await _dev_token(client, "alice")

        # 1. Create WebRTC session -> persists foundry_session_id before returning answer
        create_resp = await client.post(
            "/api/live/sessions",
            headers={"Authorization": f"Bearer {token}"},
            json={"sdp": "v=0\r\ns=browser-offer\r\n"},
        )
        assert create_resp.status == 201
        created = await create_resp.json()
        session_id = created["session_id"]
        control_proto = created["control_ws_protocol"]

        store: SessionStore = app["session_store"]
        stored_rec = await store.get_session(
            session_id,
            owner_principal_id="00000000-0000-0000-0000-000000000001:11111111-1111-1111-1111-111111111111",
        )
        assert stored_rec is not None
        assert stored_rec.foundry_session_id == "foundry_ok_1"
        assert stored_rec.lifecycle_state == "READY"

        # 2. Connect authenticated UI control WebSocket via subprotocol ticket
        control_ws = await client.ws_connect(
            f"/api/live/sessions/{session_id}/events",
            protocols=(control_proto,),
        )
        connected_evt = await control_ws.receive_json()
        assert connected_evt["type"] == "control.connected"

        # 3. Push assistant output transcript + user input transcript + client delegation
        sideband_ws.push_event(
            {"type": "session.output_transcript.delta", "delta": "ASSISTANT_ONLY_INTERNAL_ECHO"}
        )
        sideband_ws.push_event(
            {"type": "session.input_transcript.delta", "delta": "Move my flight to AA490 and check baggage rules"}
        )
        sideband_ws.push_event(
            {
                "type": "session.delegation.created",
                "delegation": {"id": "del_100", "target": "client", "input": "Move my flight to AA490"},
            }
        )

        ui_events: list[dict[str, Any]] = []
        proposal_id: str | None = None
        for _ in range(15):
            evt = await asyncio.wait_for(control_ws.receive_json(), timeout=3.0)
            ui_events.append(evt)
            if evt.get("type") == "pending_action.created":
                proposal_id = evt["proposal"]["proposal_id"]
            if evt.get("type") == "assistant.commentary":
                break

        evt_types = {e["type"] for e in ui_events}
        assert "decision.updated" in evt_types
        assert "domain.changed" in evt_types
        assert "grounding.sources" in evt_types
        assert "pending_action.created" in evt_types
        assert "assistant.commentary" in evt_types
        assert proposal_id is not None

        # Verify assistant transcript NEVER entered Decision 1.1 user instruction state!
        assert len(decision_inputs) == 1
        assert "ASSISTANT_ONLY_INTERNAL_ECHO" not in decision_inputs[0]
        assert "Move my flight to AA490" in decision_inputs[0]

        # Verify commentary injected into sideband WS carries delegation_id
        commentary_msgs = [m for m in sideband_ws.sent if m.get("type") == "session.commentary.append"]
        assert len(commentary_msgs) == 1
        assert commentary_msgs[0]["delegation_id"] == "del_100"

        # 4. Upload multimodal image -> Decision 1.1 triage + thinking injection
        img_resp = await client.post(
            f"/api/live/sessions/{session_id}/images",
            headers={"Authorization": f"Bearer {token}"},
            json={"image_base64": _sample_png_b64(), "caption": "My boarding pass"},
        )
        assert img_resp.status == 200
        img_data = await img_resp.json()
        assert img_data["analysis"]["document_or_issue_type"] == "boarding_pass"
        thinking_msgs = [m for m in sideband_ws.sent if m.get("type") == "session.thinking.append"]
        assert len(thinking_msgs) == 1

        # 5. Authoritative UI confirmation executes single-DB atomic flight change & notifies voice
        confirm_resp = await client.post(
            f"/api/live/sessions/{session_id}/actions/{proposal_id}/confirm",
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "ui-confirm-0001"},
        )
        assert confirm_resp.status == 200
        confirm_data = await confirm_resp.json()
        assert confirm_data["status"] == "committed"
        assert confirm_data["new_flight_number"] == "AA490"

        db: DatabaseManager = app["db"]
        async with db.flight_session_factory() as s:
            open_flights = (
                await s.execute(select(Flight).where(Flight.customer_id == "12345", Flight.status == "open"))
            ).scalars().all()
            assert len(open_flights) == 1
            assert open_flights[0].flight_num == "AA490"

        # 6. Graceful session close captures cumulative usage_seconds (19.5)
        close_resp = await client.post(
            f"/api/live/sessions/{session_id}/close",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert close_resp.status == 200
        close_data = await close_resp.json()
        assert close_data["status"] == "closed"
        assert close_data["usage_seconds"] == pytest.approx(19.5)

        await control_ws.close()


async def test_delegation_supersession_suppresses_stale_commentary(isolated_settings: Settings) -> None:
    sideband_ws = _MockSidebandWS()

    class _FakeLiveClient(GptLiveClient):
        async def create_webrtc_session(self, **kwargs: Any) -> WebRtcSessionResult:
            return WebRtcSessionResult("foundry_sup_1", "v=0\r\ns=ans\r\n", {"id": "foundry_sup_1"})

        async def attach_sideband(self, foundry_session_id: str) -> Any:
            return sideband_ws

    first_started = asyncio.Event()
    release_first = asyncio.Event()

    class _SlowThenFastWorker(DomainWorkerRunner):
        def __init__(self, settings: Settings) -> None:
            super().__init__(settings)
            self.calls = 0

        async def run(self, **kwargs: Any) -> DomainWorkerResult:
            self.calls += 1
            if self.calls == 1:
                first_started.set()
                await release_first.wait()
                return DomainWorkerResult(domain="hotel_agent", reply_text="STALE_FIRST_REPLY")
            return DomainWorkerResult(domain="hotel_agent", reply_text="CURRENT_SECOND_REPLY")

    app = create_app(
        isolated_settings,
        gpt_live_client=_FakeLiveClient(isolated_settings),
        domain_worker_runner=_SlowThenFastWorker(isolated_settings),
        start_reconciler=False,
    )

    async with TestClient(TestServer(app)) as client:
        token = await _dev_token(client, "alice")
        resp = await client.post(
            "/api/live/sessions",
            headers={"Authorization": f"Bearer {token}"},
            json={"sdp": "v=0\r\ns=offer\r\n"},
        )
        assert resp.status == 201
        session_id = (await resp.json())["session_id"]

        # Trigger first (slow) delegation
        sideband_ws.push_event({"type": "session.input_transcript.delta", "delta": "Check my hotel"})
        sideband_ws.push_event(
            {"type": "session.delegation.created", "delegation": {"id": "del_1", "target": "client"}}
        )
        await asyncio.wait_for(first_started.wait(), timeout=2.0)

        # Trigger second (newer) delegation before first finishes
        sideband_ws.push_event({"type": "session.input_transcript.delta", "delta": "Actually tell me pet policy"})
        sideband_ws.push_event(
            {"type": "session.delegation.created", "delegation": {"id": "del_2", "target": "client"}}
        )
        # Wait briefly so del_2 finishes, then release del_1
        await asyncio.sleep(0.15)
        release_first.set()
        await asyncio.sleep(0.15)

        commentaries = [m for m in sideband_ws.sent if m.get("type") == "session.commentary.append"]
        texts = [m["commentary"] for m in commentaries]
        assert "CURRENT_SECOND_REPLY" in texts
        assert "STALE_FIRST_REPLY" not in texts

        await client.post(
            f"/api/live/sessions/{session_id}/close",
            headers={"Authorization": f"Bearer {token}"},
        )
