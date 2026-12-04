"""Hardened aiohttp backend entrypoint and HTTP/WebSocket API factory."""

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
from rtmt import RTMiddleTier
from seed_demo_data import seed_demo_data
from session_store import (
    SessionCorruptError,
    SessionOwnershipError,
    SessionStore,
)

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
    except SessionCorruptError:
        return _json_error(500, "session_corrupt", "Session data could not be loaded.")
    except ProposalNotFoundError:
        return _json_error(404, "not_found", "Action proposal not found.")
    except ProposalStateError as exc:
        return _json_error(409, "proposal_conflict", str(exc))
    except MutationExecutionError as exc:
        return _json_error(500, "mutation_failed", str(exc))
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
) -> web.Application:
    cfg = settings or Settings.from_env()
    cfg.validate_runtime_security()

    db_mgr = db or DatabaseManager(
        flight_db_url=cfg.flight_db_url,
        hotel_db_url=cfg.hotel_db_url,
        entitlements_db_url=cfg.entitlements_db_url,
    )
    store = session_store or SessionStore(cfg)
    auth = auth_service or AuthService(cfg, db_mgr, store)
    rtmt = RTMiddleTier(cfg, auth, store, db_mgr)

    app = web.Application(
        middlewares=[error_middleware],
        client_max_size=cfg.max_request_body_bytes,
    )
    app["settings"] = cfg
    app["db"] = db_mgr
    app["session_store"] = store
    app["auth_service"] = auth
    app["rtmt"] = rtmt

    async def on_startup(application: web.Application) -> None:
        await db_mgr.init_models()
        if cfg.auth_mode == "dev_local":
            await seed_demo_data(db_mgr)
            logger.info("Local dev mode active: seeded isolated demo personas (alice, bob).")

    async def on_cleanup(application: web.Application) -> None:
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
        result = auth.mint_dev_token(persona)
        return web.json_response(result)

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

    # ---------------------- Session & Authoritative Action Confirmation ----------------------

    async def create_session_endpoint(request: web.Request) -> web.Response:
        auth_ctx = await auth.authenticate_request(request)
        record = await store.create_session(
            owner_principal_id=auth_ctx.principal_id,
            customer_id=auth_ctx.customer_id,
            active_domain=rtmt.default_agent.get("name", "hotel_agent"),
        )
        return web.json_response(
            {
                "session_id": record.session_id,
                "session_epoch": record.session_epoch,
                "active_domain": record.active_domain,
            },
            status=201,
        )

    async def confirm_action_endpoint(request: web.Request) -> web.Response:
        auth_ctx = await auth.authenticate_request(request)
        session_id = request.match_info["session_id"]
        proposal_id = request.match_info["proposal_id"]

        record = await store.get_session(session_id, owner_principal_id=auth_ctx.principal_id)
        if record is None:
            return _json_error(404, "session_not_found", "Session not found.")

        idem_key = (request.headers.get("Idempotency-Key") or "").strip()
        if not idem_key:
            body = await _read_json_body(request, cfg.max_json_body_bytes)
            idem_key = str(body.get("idempotency_key") or "").strip()
        if not idem_key:
            return _json_error(400, "missing_idempotency_key", "Idempotency-Key header is required.")

        outcome = await db_mgr.confirm_and_execute_proposal(
            proposal_id=proposal_id,
            principal_id=auth_ctx.principal_id,
            customer_id=auth_ctx.customer_id,
            session_id=record.session_id,
            session_epoch=record.session_epoch,
            idempotency_key=idem_key,
            require_already_approved=False,
        )
        return web.json_response(outcome, status=200)

    async def cancel_action_endpoint(request: web.Request) -> web.Response:
        auth_ctx = await auth.authenticate_request(request)
        session_id = request.match_info["session_id"]
        proposal_id = request.match_info["proposal_id"]

        record = await store.get_session(session_id, owner_principal_id=auth_ctx.principal_id)
        if record is None:
            return _json_error(404, "session_not_found", "Session not found.")

        cancelled = await db_mgr.cancel_proposal(
            proposal_id=proposal_id,
            principal_id=auth_ctx.principal_id,
            session_id=record.session_id,
        )
        if not cancelled:
            return _json_error(404, "not_found", "Pending action proposal not found.")
        return web.json_response({"status": "cancelled", "proposal_id": proposal_id})

    app.add_routes(
        [
            web.get("/health", health),
            web.get("/readyz", readyz),
            web.post("/api/dev/token", dev_token),
            web.post("/api/auth/ws-ticket", ws_ticket),
            web.get("/api/auth/me", auth_me),
            web.post("/api/sessions", create_session_endpoint),
            web.post("/api/live/sessions/{session_id}/actions/{proposal_id}/confirm", confirm_action_endpoint),
            web.post("/api/live/sessions/{session_id}/actions/{proposal_id}/cancel", cancel_action_endpoint),
        ]
    )
    rtmt.attach_to_app(app, "/realtime")
    return app


if __name__ == "__main__":
    settings = Settings.from_env()
    web.run_app(create_app(settings), host=settings.host, port=settings.port)
