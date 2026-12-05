"""Official Microsoft Foundry gpt-live-1 protocol client (WebRTC + Sideband WS + WS fallback)."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import re
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlparse

import httpx
from opentelemetry import metrics, trace
import websockets

from config import Settings, build_async_azure_credential
from decision_client import estimate_tokens
from session_store import SessionStore
from telemetry import scrub_pii

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)
meter = metrics.get_meter(__name__)

_usage_seconds_counter = meter.create_counter(
    name="gpt_live.session.usage_seconds",
    description="Final cumulative billable audio seconds reported by gpt-live-1 session.closed.",
    unit="s",
)

COGNITIVE_SCOPE = "https://cognitiveservices.azure.com/.default"
LIVE_SESSIONS_PATH = "/openai/v1/live/sessions"
MAX_VOICE_INJECTION_TOKENS = 400  # Strictly below gpt-live-1's 500-token append cap

_RAW_ROW_OR_SECRET_PATTERNS = (
    re.compile(r"\bSELECT\s+.+\s+FROM\b", re.IGNORECASE),
    re.compile(r"api[-_]?key\s*[:=]\s*\S+", re.IGNORECASE),
)


class GptLiveProtocolError(Exception):
    """Raised on GPT-Live session creation, attach, or protocol contract failures."""


@dataclass(frozen=True)
class WebRtcSessionResult:
    foundry_session_id: str
    sdp_answer: str
    raw_session: dict[str, Any]


class GptLiveUsageTracker:
    """Tracks cumulative usage.seconds reported by gpt-live-1 without summing snapshots."""

    def __init__(self) -> None:
        self._cumulative_seconds: float = 0.0

    @property
    def cumulative_seconds(self) -> float:
        return self._cumulative_seconds

    def observe_event(self, event: dict[str, Any]) -> float:
        event_type = event.get("type")
        if event_type in {"session.usage.updated", "session.closed"}:
            usage = event.get("usage")
            if isinstance(usage, dict) and usage.get("seconds") is not None:
                reported = max(0.0, float(usage["seconds"]))
                if reported > self._cumulative_seconds:
                    self._cumulative_seconds = reported
        return self._cumulative_seconds


def sanitize_and_cap_voice_text(text: str, max_tokens: int = MAX_VOICE_INJECTION_TOKENS) -> str:
    """Produce a plain string strictly <= max_tokens with secrets/PII scrubbed."""
    cleaned = scrub_pii(str(text or ""))
    for pattern in _RAW_ROW_OR_SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return ""
    if estimate_tokens(cleaned) <= max_tokens:
        return cleaned
    max_chars = max(32, max_tokens * 4 - 3)
    truncated = cleaned[:max_chars].rsplit(" ", 1)[0].strip() or cleaned[:max_chars]
    return f"{truncated}..."


def ensure_even_pcm16_bytes(pcm_bytes: bytes) -> bytes:
    """Ensure raw 24 kHz PCM16LE mono audio chunks always have an even byte length."""
    if len(pcm_bytes) % 2 == 1:
        return pcm_bytes[:-1]
    return pcm_bytes


def _http_to_ws_base(http_endpoint: str) -> str:
    parsed = urlparse(http_endpoint.rstrip("/"))
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return f"{scheme}://{parsed.netloc}"


class GptLiveClient:
    """Async adapter for Microsoft Foundry GPT-Live WebRTC, Sideband WS, and Primary WS."""

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: Optional[httpx.AsyncClient] = None,
        token_provider: Optional[Callable[[], Any]] = None,
        ws_connector: Optional[Callable[..., Awaitable[Any]]] = None,
    ) -> None:
        self._settings = settings
        self._endpoint = settings.azure_openai_endpoint.rstrip("/")
        self._deployment = settings.gpt_live_deployment
        self._voice = settings.gpt_live_voice
        self._delegation_mode = settings.gpt_live_delegation_mode
        self._owns_http_client = http_client is None
        self._http_client = http_client or httpx.AsyncClient(timeout=20.0)
        self._token_provider = token_provider
        self._ws_connector = ws_connector or websockets.connect
        self._credential: Optional[Any] = None

    @property
    def is_configured(self) -> bool:
        return bool(self._endpoint)

    async def close(self) -> None:
        if self._owns_http_client:
            await self._http_client.aclose()
        if self._credential is not None:
            await self._credential.close()

    async def _auth_headers(self) -> dict[str, str]:
        if self._token_provider is not None:
            token = self._token_provider()
            if hasattr(token, "__await__"):
                token = await token
            return {"Authorization": f"Bearer {token}"}
        if self._settings.azure_openai_api_key:
            return {"api-key": self._settings.azure_openai_api_key}
        if self._credential is None:
            self._credential = build_async_azure_credential(self._settings)
        access_token = await self._credential.get_token(COGNITIVE_SCOPE)
        return {"Authorization": f"Bearer {access_token.token}"}

    def build_session_config(
        self,
        *,
        instructions: str,
        voice: Optional[str] = None,
        delegation_mode: Optional[str] = None,
        responses_config: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Build immutable session startup configuration for gpt-live-1."""
        mode = (delegation_mode or self._delegation_mode).lower()
        delegation: dict[str, Any]
        if mode == "responses":
            delegation = {
                "type": "responses",
                "responses": responses_config or {"model": self._settings.responses_deployment},
            }
        else:
            delegation = {"type": "client"}

        return {
            "model": self._deployment,
            "instructions": sanitize_and_cap_voice_text(instructions, max_tokens=MAX_VOICE_INJECTION_TOKENS),
            "audio": {
                "output": {
                    "voice": voice or self._voice,
                }
            },
            "delegation": delegation,
        }

    # ---------------------- 1. WebRTC Creation & Sideband Attach ----------------------

    async def create_webrtc_session(
        self,
        *,
        sdp_offer: str,
        instructions: str,
        voice: Optional[str] = None,
        delegation_mode: Optional[str] = None,
        responses_config: Optional[dict[str, Any]] = None,
    ) -> WebRtcSessionResult:
        """POST /openai/v1/live/sessions with WebRTC SDP offer -> (foundry_session_id, sdp_answer)."""
        if not self._endpoint:
            raise GptLiveProtocolError("AZURE_OPENAI_ENDPOINT is not configured.")
        if not sdp_offer or "v=" not in sdp_offer:
            raise GptLiveProtocolError("Invalid WebRTC SDP offer.")

        url = f"{self._endpoint}{LIVE_SESSIONS_PATH}"
        headers = await self._auth_headers()
        headers["Content-Type"] = "application/json"

        normalized_offer = sdp_offer if sdp_offer.endswith("\r\n") else sdp_offer.rstrip("\r\n") + "\r\n"
        payload = {
            "session": self.build_session_config(
                instructions=instructions,
                voice=voice,
                delegation_mode=delegation_mode,
                responses_config=responses_config,
            ),
            "transport": {
                "type": "webrtc",
                "sdp": normalized_offer,
            },
        }

        with tracer.start_as_current_span("gpt_live.webrtc.create") as span:
            span.set_attribute("gpt_live.model", self._deployment)
            resp = await self._http_client.post(url, json=payload, headers=headers)
            if resp.status_code >= 400:
                logger.warning(
                    "GPT-Live WebRTC create returned HTTP %s: %s",
                    resp.status_code,
                    scrub_pii(resp.text[:500]),
                )
                raise GptLiveProtocolError(f"GPT-Live WebRTC session creation failed (HTTP {resp.status_code}).")
            data = resp.json()

        session_obj = data.get("session") or {}
        transport_obj = data.get("transport") or {}
        foundry_session_id = str(session_obj.get("id") or data.get("id") or "").strip()
        raw_answer = str(transport_obj.get("sdp") or data.get("sdp") or "")
        if not foundry_session_id or not raw_answer.strip():
            raise GptLiveProtocolError("GPT-Live response missing session.id or transport.sdp answer.")
        sdp_answer = raw_answer if raw_answer.endswith("\r\n") else raw_answer.rstrip("\r\n") + "\r\n"
        return WebRtcSessionResult(
            foundry_session_id=foundry_session_id,
            sdp_answer=sdp_answer,
            raw_session=session_obj,
        )

    async def attach_sideband(self, foundry_session_id: str) -> Any:
        """Attach Sideband WS to /openai/v1/live/sessions/{session_id}/attach (never sends session.start!)."""
        if not self._endpoint:
            raise GptLiveProtocolError("AZURE_OPENAI_ENDPOINT is not configured.")
        ws_url = f"{_http_to_ws_base(self._endpoint)}{LIVE_SESSIONS_PATH}/{foundry_session_id}/attach"
        headers = await self._auth_headers()
        with tracer.start_as_current_span("gpt_live.sideband.attach") as span:
            span.set_attribute("gpt_live.foundry_session_id", foundry_session_id)
            return await self._ws_connector(ws_url, additional_headers=headers)

    # ---------------------- 2. Primary WebSocket Transport (/realtime fallback) ----------------------

    async def open_primary_ws_session(
        self,
        *,
        instructions: str,
        voice: Optional[str] = None,
        delegation_mode: Optional[str] = None,
        responses_config: Optional[dict[str, Any]] = None,
        startup_timeout: float = 10.0,
    ) -> tuple[Any, str]:
        """Connect to wss://<host>/openai/v1/live/sessions, send session.start, and await session.started."""
        if not self._endpoint:
            raise GptLiveProtocolError("AZURE_OPENAI_ENDPOINT is not configured.")
        ws_url = f"{_http_to_ws_base(self._endpoint)}{LIVE_SESSIONS_PATH}"
        headers = await self._auth_headers()
        ws = await self._ws_connector(ws_url, additional_headers=headers)

        start_event = {
            "type": "session.start",
            "session": self.build_session_config(
                instructions=instructions,
                voice=voice,
                delegation_mode=delegation_mode,
                responses_config=responses_config,
            ),
        }
        await ws.send(json.dumps(start_event))

        async def _wait_started() -> str:
            while True:
                raw = await ws.recv()
                event = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                if event.get("type") == "session.started":
                    sess = event.get("session") or {}
                    return str(sess.get("id") or event.get("session_id") or "")
                if event.get("type") == "error":
                    raise GptLiveProtocolError("GPT-Live primary WebSocket returned startup error.")

        try:
            foundry_session_id = await asyncio.wait_for(_wait_started(), timeout=startup_timeout)
        except Exception as exc:
            try:
                await ws.close()
            except Exception:
                pass
            if isinstance(exc, GptLiveProtocolError):
                raise
            raise GptLiveProtocolError("Timed out waiting for gpt-live-1 session.started.") from exc

        return ws, foundry_session_id

    # ---------------------- 3. Audio & Context Injection Helpers ----------------------

    @staticmethod
    async def append_input_audio(ws: Any, pcm16_24k_bytes: bytes) -> None:
        even_bytes = ensure_even_pcm16_bytes(pcm16_24k_bytes)
        if not even_bytes:
            return
        await ws.send(
            json.dumps(
                {
                    "type": "session.input_audio.append",
                    "audio": base64.b64encode(even_bytes).decode("ascii"),
                }
            )
        )

    @staticmethod
    async def set_input_audio_muted(ws: Any, muted: bool) -> None:
        await ws.send(
            json.dumps({"type": "session.input_audio.mute" if muted else "session.input_audio.unmute"})
        )

    @staticmethod
    async def append_instructions(ws: Any, text: str) -> str:
        capped = sanitize_and_cap_voice_text(text, max_tokens=MAX_VOICE_INJECTION_TOKENS)
        await ws.send(json.dumps({"type": "session.instructions.append", "instructions": capped}))
        return capped

    @staticmethod
    async def append_thinking(ws: Any, text: str) -> str:
        capped = sanitize_and_cap_voice_text(text, max_tokens=MAX_VOICE_INJECTION_TOKENS)
        await ws.send(json.dumps({"type": "session.thinking.append", "thinking": capped}))
        return capped

    @staticmethod
    async def append_commentary(
        ws: Any,
        text: str,
        *,
        delegation_id: Optional[str] = None,
    ) -> str:
        capped = sanitize_and_cap_voice_text(text, max_tokens=MAX_VOICE_INJECTION_TOKENS)
        await ws.send(
            json.dumps(
                {
                    "type": "session.commentary.append",
                    "commentary": capped,
                    "delegation_id": delegation_id,
                }
            )
        )
        return capped

    # ---------------------- 4. Optional Responses Delegation Helpers ----------------------

    @staticmethod
    async def update_responses_delegation(ws: Any, responses_config: dict[str, Any]) -> None:
        """Replace the complete delegation.responses object via session.update."""
        await ws.send(
            json.dumps(
                {
                    "type": "session.update",
                    "session": {
                        "delegation": {
                            "type": "responses",
                            "responses": responses_config,
                        }
                    },
                }
            )
        )

    @staticmethod
    async def send_responses_tool_output(ws: Any, call_id: str, output: str) -> None:
        await ws.send(
            json.dumps(
                {
                    "type": "response.item.create",
                    "item": {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": output,
                    },
                }
            )
        )
        await ws.send(json.dumps({"type": "response.create"}))

    # ---------------------- 5. Graceful Close & Compensation ----------------------

    async def close_ws_session(
        self,
        ws: Any,
        *,
        usage_tracker: Optional[GptLiveUsageTracker] = None,
        timeout: float = 5.0,
    ) -> float:
        """Send session.close and await session.closed, recording final cumulative usage.seconds."""
        tracker = usage_tracker or GptLiveUsageTracker()
        try:
            await ws.send(json.dumps({"type": "session.close"}))

            async def _await_closed() -> None:
                while True:
                    raw = await ws.recv()
                    event = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
                    tracker.observe_event(event)
                    if event.get("type") == "session.closed":
                        return

            await asyncio.wait_for(_await_closed(), timeout=timeout)
        except Exception:
            logger.debug("Graceful session.closed wait finished without explicit confirmation.")
        finally:
            try:
                await ws.close()
            except Exception:
                pass

        if tracker.cumulative_seconds > 0:
            _usage_seconds_counter.add(tracker.cumulative_seconds)
        return tracker.cumulative_seconds

    async def compensate_close_foundry_session(self, foundry_session_id: str) -> bool:
        """Best-effort compensating session.close for failed /attach or orphaned leased sessions."""
        if not foundry_session_id or not self._endpoint:
            return False
        try:
            ws = await self.attach_sideband(foundry_session_id)
            await self.close_ws_session(ws, timeout=3.0)
            return True
        except Exception as exc:
            logger.warning(
                "Compensating session.close via sideband failed for %s (%s); attempting HTTP DELETE fallback.",
                foundry_session_id,
                type(exc).__name__,
            )
            try:
                headers = await self._auth_headers()
                url = f"{self._endpoint}{LIVE_SESSIONS_PATH}/{foundry_session_id}"
                resp = await self._http_client.delete(url, headers=headers)
                return resp.status_code < 400
            except Exception:
                logger.exception("HTTP fallback close failed for Foundry session %s", foundry_session_id)
                return False


class SessionLifecycleReconciler:
    """Periodic reconciler closing expired or orphaned GPT-Live sessions across replica restarts."""

    def __init__(
        self,
        session_store: SessionStore,
        gpt_live_client: GptLiveClient,
        *,
        interval_seconds: float = 30.0,
        active_local_session_ids: Optional[Callable[[], set[str]]] = None,
    ) -> None:
        self._store = session_store
        self._client = gpt_live_client
        self._interval = interval_seconds
        self._active_local = active_local_session_ids or (lambda: set())
        self._task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop(), name="gpt-live-reconciler")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.reconcile_once()
            except Exception:
                logger.exception("Error during GPT-Live session lifecycle reconciliation")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._interval)
            except asyncio.TimeoutError:
                continue

    async def reconcile_once(self) -> int:
        """Close any leased Foundry sessions past idle_expires_at or hard_expires_at."""
        now = datetime.now(timezone.utc)
        closed_count = 0
        leased = await self._store.list_leased_sessions()
        for record in leased:
            if record.lifecycle_state == "CLOSED" or not record.foundry_session_id:
                continue
            idle_exp = datetime.fromisoformat(record.idle_expires_at)
            hard_exp = datetime.fromisoformat(record.hard_expires_at)
            expired = (now >= idle_exp) or (now >= hard_exp)
            if not expired:
                continue

            logger.info(
                "Reconciling expired GPT-Live session %s (foundry=%s, state=%s)",
                record.session_id,
                record.foundry_session_id,
                record.lifecycle_state,
            )
            await self._client.compensate_close_foundry_session(record.foundry_session_id)
            record.lifecycle_state = "CLOSED"
            await self._store.save_session(
                record,
                expected_owner_principal_id=record.owner_principal_id,
            )
            await self._store.release_session_slot(record.owner_principal_id, record.session_id)
            closed_count += 1
        return closed_count
