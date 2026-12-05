"""Unit tests for Microsoft Foundry gpt-live-1 protocol adapter, lifecycle reconciler, and telemetry scrubbing."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
from typing import Any

import httpx
import pytest

from config import Settings
from decision_client import estimate_tokens
from gpt_live_client import (
    GptLiveClient,
    GptLiveUsageTracker,
    MAX_VOICE_INJECTION_TOKENS,
    SessionLifecycleReconciler,
    ensure_even_pcm16_bytes,
    sanitize_and_cap_voice_text,
)
from session_store import SessionStore
from telemetry import PiiRedactingSpanProcessor, scrub_pii


class _FakeWebSocket:
    def __init__(self, incoming: list[dict[str, Any]] | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()
        for item in incoming or []:
            self._incoming.put_nowait(json.dumps(item))
        self.closed = False

    def push(self, event: dict[str, Any]) -> None:
        self._incoming.put_nowait(json.dumps(event))

    async def send(self, payload: str) -> None:
        self.sent.append(json.loads(payload))

    async def recv(self) -> str | None:
        return await self._incoming.get()

    async def close(self) -> None:
        self.closed = True
        self._incoming.put_nowait(None)


async def test_webrtc_create_and_sideband_attach_without_session_start() -> None:
    captured_http: dict[str, Any] = {}
    captured_ws: dict[str, Any] = {}
    sideband_ws = _FakeWebSocket()

    def _http_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/openai/v1/live/sessions"
        assert request.headers["Authorization"] == "Bearer foundry-token"
        captured_http["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "session": {"id": "sess_foundry_123", "model": "gpt-live-1"},
                "transport": {"type": "webrtc", "sdp": "v=0\r\ns=answer\r\n"},
            },
        )

    async def _ws_connect(url: str, *, additional_headers: dict[str, str]) -> _FakeWebSocket:
        captured_ws["url"] = url
        captured_ws["headers"] = additional_headers
        return sideband_ws

    cfg = Settings(
        auth_mode="dev_local",
        require_shared_state=False,
        azure_openai_endpoint="https://my-resource.openai.azure.com",
        gpt_live_deployment="gpt-live-1",
        gpt_live_voice="ash",
    )
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(_http_handler))
    client = GptLiveClient(
        cfg,
        http_client=http_client,
        token_provider=lambda: "foundry-token",
        ws_connector=_ws_connect,
    )

    res = await client.create_webrtc_session(
        sdp_offer="v=0\r\ns=offer",
        instructions="Be concise and delegate account lookups.",
    )
    assert res.foundry_session_id == "sess_foundry_123"
    assert "s=answer" in res.sdp_answer
    assert res.sdp_answer.endswith("\r\n")
    assert captured_http["body"]["transport"]["sdp"].endswith("\r\n")
    assert captured_http["body"]["session"]["model"] == "gpt-live-1"
    assert captured_http["body"]["session"]["delegation"] == {"type": "client"}
    assert captured_http["body"]["transport"]["type"] == "webrtc"

    attached = await client.attach_sideband(res.foundry_session_id)
    assert attached is sideband_ws
    assert captured_ws["url"] == "wss://my-resource.openai.azure.com/openai/v1/live/sessions/sess_foundry_123/attach"
    # Critical protocol rule: NEVER send session.start on sideband /attach
    assert all(m.get("type") != "session.start" for m in sideband_ws.sent)

    await client.close()
    await http_client.aclose()


async def test_primary_ws_starts_streams_even_pcm16_and_tracks_cumulative_usage() -> None:
    live_ws = _FakeWebSocket(
        incoming=[
            {"type": "session.started", "session": {"id": "sess_ws_999"}},
            {"type": "session.usage.updated", "usage": {"seconds": 12.5}},
            {"type": "session.usage.updated", "usage": {"seconds": 28.0}},
            {"type": "session.closed", "usage": {"seconds": 31.2}},
        ]
    )

    async def _ws_connect(url: str, *, additional_headers: dict[str, str]) -> _FakeWebSocket:
        assert url == "wss://my-resource.openai.azure.com/openai/v1/live/sessions"
        assert additional_headers["Authorization"] == "Bearer tok"
        return live_ws

    cfg = Settings(
        auth_mode="dev_local",
        require_shared_state=False,
        azure_openai_endpoint="https://my-resource.openai.azure.com",
    )
    client = GptLiveClient(cfg, token_provider=lambda: "tok", ws_connector=_ws_connect)

    ws, foundry_id = await client.open_primary_ws_session(instructions="Domain neutral prompt.")
    assert foundry_id == "sess_ws_999"
    assert ws.sent[0]["type"] == "session.start"
    assert ws.sent[0]["session"]["model"] == "gpt-live-1"

    # Odd-length PCM16 buffer is safely trimmed to even bytes before base64 encoding
    await client.append_input_audio(ws, b"\x01\x02\x03\x04\x05")
    audio_msg = ws.sent[-1]
    assert audio_msg["type"] == "session.input_audio.append"
    assert len(base64.b64decode(audio_msg["audio"])) == 4
    assert len(ensure_even_pcm16_bytes(b"\x00\x01\x02")) == 2

    # Commentary append enforces <= 400 tokens and carries delegation_id
    long_text = "word " * 1000 + "Bearer secretToken12345 SELECT * FROM flights"
    capped = await client.append_commentary(ws, long_text, delegation_id="del_42")
    assert estimate_tokens(capped) <= MAX_VOICE_INJECTION_TOKENS
    assert "secretToken12345" not in capped
    assert "SELECT * FROM" not in capped
    assert ws.sent[-1]["type"] == "session.commentary.append"
    assert ws.sent[-1]["delegation_id"] == "del_42"

    # Graceful close awaits session.closed and keeps cumulative usage (31.2, NEVER summed!)
    tracker = GptLiveUsageTracker()
    final_seconds = await client.close_ws_session(ws, usage_tracker=tracker, timeout=2.0)
    assert final_seconds == pytest.approx(31.2)
    assert ws.sent[-1]["type"] == "session.close"
    assert ws.closed is True

    await client.close()


async def test_optional_responses_delegation_helpers() -> None:
    ws = _FakeWebSocket()
    await GptLiveClient.update_responses_delegation(ws, {"model": "gpt-6.2-sol", "instructions": "Flight specialist"})
    assert ws.sent[0]["type"] == "session.update"
    assert ws.sent[0]["session"]["delegation"]["type"] == "responses"
    assert ws.sent[0]["session"]["delegation"]["responses"]["model"] == "gpt-6.2-sol"

    await GptLiveClient.send_responses_tool_output(ws, "call_1", '{"ok":true}')
    assert ws.sent[1]["type"] == "response.item.create"
    assert ws.sent[1]["item"]["call_id"] == "call_1"
    assert ws.sent[2]["type"] == "response.create"


async def test_lifecycle_reconciler_closes_expired_orphaned_foundry_sessions(isolated_settings: Settings) -> None:
    store = SessionStore(isolated_settings)
    closed_foundry_ids: list[str] = []

    async def _ws_connect(url: str, *, additional_headers: dict[str, str]) -> _FakeWebSocket:
        ws = _FakeWebSocket(incoming=[{"type": "session.closed", "usage": {"seconds": 900.0}}])
        foundry_id = url.split("/sessions/")[1].split("/attach")[0]
        closed_foundry_ids.append(foundry_id)
        return ws

    cfg = Settings(
        auth_mode="dev_local",
        require_shared_state=False,
        azure_openai_endpoint="https://my-resource.openai.azure.com",
    )
    client = GptLiveClient(cfg, token_provider=lambda: "tok", ws_connector=_ws_connect)

    record = await store.create_session(owner_principal_id="p1", customer_id="12345", lease_owner="dead-replica")
    record.foundry_session_id = "foundry_orphan_77"
    record.lifecycle_state = "READY"
    # Backdate idle_expires_at so reconciler treats it as expired
    record.idle_expires_at = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    await store.acquire_session_slot("p1", record.session_id)
    await store.save_session(record, expected_owner_principal_id="p1")

    reconciler = SessionLifecycleReconciler(store, client, interval_seconds=60.0)
    count = await reconciler.reconcile_once()
    assert count == 1
    assert closed_foundry_ids == ["foundry_orphan_77"]

    updated = await store.get_session(record.session_id, owner_principal_id="p1")
    assert updated is not None
    assert updated.lifecycle_state == "CLOSED"

    await client.close()
    await store.close()


def test_telemetry_pii_scrubbing() -> None:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    sample = "Contact alice@contoso.com with Bearer tok123 and card 4111-2222-3333-4444"
    scrubbed = scrub_pii(sample)
    assert "alice@contoso.com" not in scrubbed
    assert "tok123" not in scrubbed
    assert "4111-2222-3333-4444" not in scrubbed

    # Verify against a REAL TracerProvider emitting immutable BoundedAttributes
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(PiiRedactingSpanProcessor())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    local_tracer = provider.get_tracer("test-redaction")
    with local_tracer.start_as_current_span("auth.verify") as span:
        span.set_attribute("http.authorization", "Bearer top-secret")
        span.set_attribute("user.note", "email bob@example.com")
        span.set_attribute("safe.domain", "flight_agent")

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    attrs = dict(spans[0].attributes or {})
    assert attrs["http.authorization"] == "[REDACTED]"
    assert "bob@example.com" not in attrs["user.note"]
    assert attrs["safe.domain"] == "flight_agent"
