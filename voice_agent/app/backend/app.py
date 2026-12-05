"""Hardened aiohttp backend entrypoint and full-duplex GPT-Live / Decision 1.1 API factory."""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from aiohttp import web
from dotenv import load_dotenv

from auth import AuthContext, AuthError, AuthService, SecretRedactingFilter
from config import Settings
from db import (
    DatabaseManager,
    MutationExecutionError,
    ProposalNotFoundError,
    ProposalStateError,
)
from decision_client import DecisionClient
from domain_workers import DomainWorkerRunner
from gpt_live_client import GptLiveClient, GptLiveProtocolError, SessionLifecycleReconciler
from image_validator import ImageValidationError, decode_base64_image
from orchestrator import LiveSessionOrchestrator
from rtmt import RTMiddleTier
from seed_demo_data import apply_bootstrap_entitlements, seed_demo_data
from session_store import (
    SessionConcurrencyLimitError,
    SessionCorruptError,
    SessionOwnershipError,
    SessionStore,
)
from telemetry import configure_telemetry

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
logging.getLogger().addFilter(SecretRedactingFilter())
logger = logging.getLogger(__name__)


def _json_error(status: int, code: str, message: str) -> web.Response:
    return web.json_response({"error": code, "message": message}, status=status)


async def _read_json_body(request: web.Request, max_bytes: int) -> dict[str, Any]:
    raw = await request.read()
    if len(raw) > max_bytes:
        raise web.HTTPRequestEntityTooLarge(
            max_size=max_bytes,
            actual_size=len(raw),
            text=json.dumps({"error": "payload_too_large", "message": "Request body exceeds size limit."}),
            content_type="application/json",
        )
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise web.HTTPBadRequest(
            text=json.dumps({"error": "invalid_json", "message": "Malformed JSON payload."}),
            content_type="application/json",
        )
    if not isinstance(parsed, dict):
        raise web.HTTPBadRequest(
            text=json.dumps({"error": "invalid_json", "message": "JSON object expected."}),
            content_type="application/json",
        )
    return parsed


@web.middleware
async def error_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    try:
        return await handler(request)
    except AuthError as exc:
        return _json_error(exc.status, exc.code, exc.message)
    except SessionOwnershipError:
        return _json_error(403, "forbidden", "You do not have access to this session.")
    except SessionConcurrencyLimitError:
        logger.warning("Session concurrency limit exceeded on %s %s", request.method, request.path)
        return _json_error(429, "concurrency_limit", "Maximum concurrent active sessions reached for this user.")
    except SessionCorruptError:
        return _json_error(500, "session_corrupt", "Session data could not be loaded.")
    except ImageValidationError as exc:
        return _json_error(exc.status, "invalid_image", exc.message)
    except GptLiveProtocolError:
        logger.warning("Upstream GPT-Live protocol error on %s %s", request.method, request.path, exc_info=True)
        return _json_error(502, "gpt_live_error", "Upstream live voice service returned an error.")
    except ProposalNotFoundError:
        return _json_error(404, "not_found", "Action proposal not found.")
    except ProposalStateError:
        logger.info("Proposal state conflict on %s %s", request.method, request.path, exc_info=True)
        return _json_error(
            409,
            "proposal_conflict",
            "Action proposal is expired, superseded, or already processed.",
        )
    except MutationExecutionError:
        logger.error("Booking mutation execution failed on %s %s", request.method, request.path, exc_info=True)
        return _json_error(
            500,
            "mutation_failed",
            "Unable to complete the requested booking change right now. Your existing booking was not modified.",
        )
    except KeyError:
        return _json_error(404, "not_found", "Requested resource was not found.")
    except web.HTTPException:
        raise
    except Exception:
        logger.exception("Unhandled error handling %s %s", request.method, request.path)
        return _json_error(500, "internal_error", "An unexpected server error occurred.")


def create_app(
    settings: Optional[Settings] = None,
    *,
    db: Optional[DatabaseManager] = None,
    session_store: Optional[SessionStore] = None,
    auth_service: Optional[AuthService] = None,
    decision_client: Optional[DecisionClient] = None,
    gpt_live_client: Optional[GptLiveClient] = None,
    domain_worker_runner: Optional[DomainWorkerRunner] = None,
    start_reconciler: bool = True,
) -> web.Application:
    cfg = settings or Settings.from_env()
    cfg.validate_runtime_security()
    configure_telemetry(cfg)

    db_mgr = db or DatabaseManager(
        flight_db_url=cfg.flight_db_url,
        hotel_db_url=cfg.hotel_db_url,
        entitlements_db_url=cfg.entitlements_db_url,
    )
    store = session_store or SessionStore(cfg)
    auth = auth_service or AuthService(cfg, db_mgr, store)
    dec_client = decision_client or DecisionClient(cfg)
    live_client = gpt_live_client or GptLiveClient(cfg)
    worker_runner = domain_worker_runner or DomainWorkerRunner(cfg)
    orchestrator = LiveSessionOrchestrator(
        cfg,
        db_mgr,
        store,
        auth,
        dec_client,
        live_client,
        worker_runner,
    )
    reconciler = SessionLifecycleReconciler(
        store,
        live_client,
        active_local_session_ids=orchestrator.active_local_session_ids,
    )
    rtmt = RTMiddleTier(
        cfg,
        auth,
        store,
        db_mgr,
        ws_bridge_handler=orchestrator.bridge_realtime_ws,
    )

    app = web.Application(
        middlewares=[error_middleware],
        client_max_size=cfg.max_request_body_bytes,
    )
    app["settings"] = cfg
    app["db"] = db_mgr
    app["session_store"] = store
    app["auth_service"] = auth
    app["decision_client"] = dec_client
    app["gpt_live_client"] = live_client
    app["orchestrator"] = orchestrator
    app["reconciler"] = reconciler
    app["rtmt"] = rtmt

    async def on_startup(_application: web.Application) -> None:
        await db_mgr.init_models()
        if cfg.auth_mode == "dev_local":
            await seed_demo_data(db_mgr)
            logger.info("Local dev mode active: seeded isolated demo personas (alice, bob).")
        if cfg.bootstrap_entitlements_json:
            count = await apply_bootstrap_entitlements(db_mgr, cfg.bootstrap_entitlements_json)
            logger.info("Applied %d configured principal entitlement(s).", count)
        if start_reconciler:
            reconciler.start()

    async def on_cleanup(_application: web.Application) -> None:
        await reconciler.stop()
        await orchestrator.shutdown()
        await dec_client.close()
        await live_client.close()
        await auth.close()
        await store.close()
        await db_mgr.close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    # ---------------------- Health & Readiness ----------------------

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def readyz(_request: web.Request) -> web.Response:
        db_ok = await db_mgr.ping()
        store_ok = await store.ping()
        ready = db_ok and store_ok
        return web.json_response(
            {"status": "ready" if ready else "degraded", "db": db_ok, "session_store": store_ok},
            status=200 if ready else 503,
        )

    # ---------------------- Auth Endpoints ----------------------

    async def dev_token(request: web.Request) -> web.Response:
        body = await _read_json_body(request, cfg.max_json_body_bytes)
        persona = str(body.get("persona") or "alice")
        return web.json_response(auth.mint_dev_token(persona))

    async def ws_ticket(request: web.Request) -> web.Response:
        auth_ctx: AuthContext = await auth.authenticate_request(request)
        body = await _read_json_body(request, cfg.max_json_body_bytes)
        purpose = str(body.get("purpose") or "realtime").strip()
        if purpose not in {"realtime", "events"}:
            return _json_error(400, "invalid_purpose", "Ticket purpose must be 'realtime' or 'events'.")

        session_id = body.get("session_id")
        if session_id is not None:
            session_id = str(session_id).strip()
            record = await store.get_session(session_id, owner_principal_id=auth_ctx.principal_id)
            if record is None:
                return _json_error(404, "session_not_found", "Session not found.")

        ticket, ttl = await auth.mint_ws_ticket(auth_ctx, purpose=purpose, session_id=session_id)
        return web.json_response(
            {
                "ticket": ticket,
                "protocol": f"voice-ticket.{ticket}",
                "expires_in": ttl,
                "purpose": purpose,
                "session_id": session_id,
            }
        )

    async def auth_me(request: web.Request) -> web.Response:
        auth_ctx = await auth.authenticate_request(request)
        return web.json_response(
            {
                "principal_id": auth_ctx.principal_id,
                "customer_id": auth_ctx.customer_id,
                "display_name": auth_ctx.display_name,
                "role": auth_ctx.role,
            }
        )

    # ---------------------- Live WebRTC + Sideband & Control Endpoints ----------------------

    async def create_session_endpoint(request: web.Request) -> web.Response:
        auth_ctx = await auth.authenticate_request(request)
        record = await store.create_session(
            owner_principal_id=auth_ctx.principal_id,
            customer_id=auth_ctx.customer_id,
            active_domain=orchestrator.default_domain,
            lease_owner=orchestrator.lease_owner,
        )
        return web.json_response(
            {
                "session_id": record.session_id,
                "session_epoch": record.session_epoch,
                "active_domain": record.active_domain,
            },
            status=201,
        )

    async def create_live_webrtc_session(request: web.Request) -> web.Response:
        auth_ctx = await auth.authenticate_request(request)
        body = await _read_json_body(request, cfg.max_json_body_bytes)
        raw_sdp = str(body.get("sdp") or "")
        if not raw_sdp.strip():
            return _json_error(400, "missing_sdp", "WebRTC SDP offer is required.")
        # RFC 4566 SDP requires trailing CRLF; preserve line endings cleanly
        sdp_offer = raw_sdp if raw_sdp.endswith("\r\n") else raw_sdp.rstrip("\r\n") + "\r\n"
        voice = body.get("voice")
        result = await orchestrator.create_webrtc_session(
            auth_ctx,
            sdp_offer=sdp_offer,
            voice=str(voice) if voice else None,
        )
        return web.json_response(result, status=201)

    async def session_events_ws(request: web.Request) -> web.WebSocketResponse:
        session_id = request.match_info["session_id"]
        auth_ctx, negotiated_proto, _ticket_sid = await auth.authenticate_websocket(
            request,
            expected_purpose="events",
            expected_session_id=session_id,
        )
        record = await store.get_session(session_id, owner_principal_id=auth_ctx.principal_id)
        if record is None:
            raise web.HTTPNotFound(
                text=json.dumps({"error": "session_not_found", "message": "Session not found."}),
                content_type="application/json",
            )

        ws = web.WebSocketResponse(protocols=(negotiated_proto,))
        await ws.prepare(request)
        orchestrator.register_control_ws(session_id, auth_ctx, ws)
        try:
            await ws.send_json(
                {
                    "type": "control.connected",
                    "session_id": record.session_id,
                    "active_domain": record.active_domain,
                    "display_name": auth_ctx.display_name,
                }
            )
            async for msg in ws:
                if msg.type != web.WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                if data.get("type") == "ping":
                    await ws.send_json({"type": "pong"})
        finally:
            orchestrator.unregister_control_ws(session_id, ws)
        return ws

    async def upload_session_image(request: web.Request) -> web.Response:
        auth_ctx = await auth.authenticate_request(request)
        session_id = request.match_info["session_id"]

        content_type = (request.content_type or "").lower()
        caption = ""
        image_bytes = b""

        if content_type.startswith("multipart/"):
            reader = await request.multipart()
            async for part in reader:
                if part.name == "caption":
                    caption = (await part.text()).strip()
                elif part.name in {"image", "file"}:
                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        chunk = await part.read_chunk(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > cfg.max_request_body_bytes:
                            return _json_error(413, "payload_too_large", "Image exceeds upload limit.")
                        chunks.append(chunk)
                    image_bytes = b"".join(chunks)
        else:
            body = await _read_json_body(request, cfg.max_request_body_bytes)
            caption = str(body.get("caption") or "").strip()
            raw_b64 = str(body.get("image_base64") or "").strip()
            if not raw_b64:
                return _json_error(400, "missing_image", "Image payload is required.")
            image_bytes = decode_base64_image(raw_b64)

        analysis = await orchestrator.handle_image_upload(
            auth_ctx,
            session_id,
            image_bytes=image_bytes,
            caption=caption,
        )
        return web.json_response({"status": "analyzed", "analysis": analysis}, status=200)

    async def confirm_action_endpoint(request: web.Request) -> web.Response:
        auth_ctx = await auth.authenticate_request(request)
        session_id = request.match_info["session_id"]
        proposal_id = request.match_info["proposal_id"]

        idem_key = (request.headers.get("Idempotency-Key") or "").strip()
        if not idem_key:
            body = await _read_json_body(request, cfg.max_json_body_bytes)
            idem_key = str(body.get("idempotency_key") or "").strip()
        if not idem_key:
            return _json_error(400, "missing_idempotency_key", "Idempotency-Key header is required.")

        outcome = await orchestrator.confirm_action(
            auth_ctx,
            session_id,
            proposal_id,
            idempotency_key=idem_key,
        )
        return web.json_response(outcome, status=200)

    async def cancel_action_endpoint(request: web.Request) -> web.Response:
        auth_ctx = await auth.authenticate_request(request)
        session_id = request.match_info["session_id"]
        proposal_id = request.match_info["proposal_id"]

        cancelled = await orchestrator.cancel_action(auth_ctx, session_id, proposal_id)
        if not cancelled:
            return _json_error(404, "not_found", "Pending action proposal not found.")
        return web.json_response({"status": "cancelled", "proposal_id": proposal_id})

    async def close_live_session(request: web.Request) -> web.Response:
        auth_ctx = await auth.authenticate_request(request)
        session_id = request.match_info["session_id"]
        result = await orchestrator.close_session(auth_ctx, session_id)
        return web.json_response(result, status=200)

    app.add_routes(
        [
            web.get("/health", health),
            web.get("/readyz", readyz),
            web.post("/api/dev/token", dev_token),
            web.post("/api/auth/ws-ticket", ws_ticket),
            web.get("/api/auth/me", auth_me),
            web.post("/api/sessions", create_session_endpoint),
            web.post("/api/live/sessions", create_live_webrtc_session),
            web.get("/api/live/sessions/{session_id}/events", session_events_ws),
            web.post("/api/live/sessions/{session_id}/images", upload_session_image),
            web.post("/api/live/sessions/{session_id}/actions/{proposal_id}/confirm", confirm_action_endpoint),
            web.post("/api/live/sessions/{session_id}/actions/{proposal_id}/cancel", cancel_action_endpoint),
            web.post("/api/live/sessions/{session_id}/close", close_live_session),
        ]
    )
    rtmt.attach_to_app(app, "/realtime")
    return app


if __name__ == "__main__":
    settings = Settings.from_env()
    web.run_app(create_app(settings), host=settings.host, port=settings.port)
