"""Fail-closed Entra ID / local dev authentication, entitlement resolution, and WS ticket auth."""

from __future__ import annotations

import base64
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlparse

from aiohttp import web
import httpx
import jwt
from jwt.algorithms import RSAAlgorithm

from config import Settings
from db import DatabaseManager, EntitlementError
from seed_demo_data import DEMO_PERSONAS
from session_store import SessionStore, WsTicketPayload

logger = logging.getLogger(__name__)

WS_TICKET_PROTOCOL_PREFIX = "voice-ticket."
_REDACT_PATTERNS = (
    re.compile(r"(voice-ticket\.)[A-Za-z0-9_\-\.]+"),
    re.compile(r"(Bearer\s+)[A-Za-z0-9_\-\.=]+", re.IGNORECASE),
)


def redact_sensitive_text(text: str) -> str:
    redacted = text
    for pattern in _REDACT_PATTERNS:
        redacted = pattern.sub(r"\1[REDACTED]", redacted)
    return redacted


class SecretRedactingFilter(logging.Filter):
    """Redacts bearer tokens and WebSocket subprotocol tickets from log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_sensitive_text(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_sensitive_text(arg) if isinstance(arg, str) else arg for arg in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (redact_sensitive_text(v) if isinstance(v, str) else v)
                    for k, v in record.args.items()
                }
        return True


@dataclass(frozen=True)
class AuthContext:
    """Immutable server-verified principal context bound to every session and tool invocation."""

    principal_id: str
    tenant_id: str
    object_id: str
    customer_id: str
    display_name: str
    role: str = "customer"


class AuthError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class _JwksCache:
    """Async JWKS key cache backed by httpx with automatic key-rotation refresh."""

    def __init__(self, jwks_url: str, ttl_seconds: int = 3600) -> None:
        self._jwks_url = jwks_url
        self._ttl_seconds = ttl_seconds
        self._keys: dict[str, Any] = {}
        self._fetched_at: float = 0.0

    async def get_signing_key(self, kid: str, http_client: httpx.AsyncClient) -> Any:
        now = time.monotonic()
        if kid in self._keys and (now - self._fetched_at) < self._ttl_seconds:
            return self._keys[kid]
        await self._refresh(http_client)
        key = self._keys.get(kid)
        if key is None:
            raise AuthError(401, "invalid_token", "Signing key not found.")
        return key

    async def _refresh(self, http_client: httpx.AsyncClient) -> None:
        if not self._jwks_url:
            raise AuthError(401, "auth_misconfigured", "JWKS endpoint is not configured.")
        resp = await http_client.get(self._jwks_url, timeout=10.0)
        resp.raise_for_status()
        data = resp.json()
        keys: dict[str, Any] = {}
        for jwk in data.get("keys", []):
            kid = jwk.get("kid")
            if kid:
                keys[kid] = RSAAlgorithm.from_jwk(json.dumps(jwk))
        self._keys = keys
        self._fetched_at = time.monotonic()


class AuthService:
    """Validates Entra ID / dev_local tokens, resolves (tid, oid) entitlements, and manages WS tickets."""

    def __init__(
        self,
        settings: Settings,
        db: DatabaseManager,
        session_store: SessionStore,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        settings.validate_runtime_security()
        self._settings = settings
        self._db = db
        self._session_store = session_store
        self._owns_http_client = http_client is None
        self._http_client = http_client or httpx.AsyncClient(timeout=10.0)
        self._jwks_cache = _JwksCache(settings.entra_jwks_url)

    async def close(self) -> None:
        if self._owns_http_client:
            await self._http_client.aclose()

    def _allowed_issuers(self) -> list[str]:
        issuers: list[str] = []
        if self._settings.entra_issuer:
            issuers.append(self._settings.entra_issuer)
        if self._settings.entra_tenant_id:
            v2 = f"https://login.microsoftonline.com/{self._settings.entra_tenant_id}/v2.0"
            v1 = f"https://sts.windows.net/{self._settings.entra_tenant_id}/"
            for item in (v2, v1):
                if item not in issuers:
                    issuers.append(item)
        return issuers

    def _allowed_audiences(self) -> list[str]:
        aud = self._settings.entra_audience.strip()
        if not aud:
            return []
        if aud.startswith("api://"):
            bare = aud[len("api://") :].strip("/")
            return [aud, bare] if bare else [aud]
        return [aud, f"api://{aud}"]

    async def _verify_entra_bearer(self, token: str) -> tuple[str, str]:
        if not self._settings.entra_jwks_url or not self._settings.entra_audience:
            raise AuthError(401, "auth_not_configured", "Entra ID authentication is not configured.")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AuthError(401, "invalid_token", "Malformed bearer token.") from exc

        kid = header.get("kid")
        alg = header.get("alg")
        if not kid or alg not in {"RS256", "RS384", "RS512"}:
            raise AuthError(401, "invalid_token", "Unsupported token algorithm or missing key ID.")

        try:
            signing_key = await self._jwks_cache.get_signing_key(kid, self._http_client)
            claims = jwt.decode(
                token,
                signing_key,
                algorithms=[alg],
                audience=self._allowed_audiences(),
                issuer=self._allowed_issuers() or None,
                options={"require": ["exp", "nbf", "iss", "aud"]},
            )
        except AuthError:
            raise
        except (jwt.PyJWTError, httpx.HTTPError) as exc:
            logger.warning("Entra token validation failed: %s", type(exc).__name__)
            raise AuthError(401, "invalid_token", "Invalid or expired bearer token.") from exc

        tid = str(claims.get("tid") or "").strip()
        oid = str(claims.get("oid") or "").strip()
        if not tid or not oid:
            raise AuthError(401, "invalid_token", "Token is missing required tenant or object identifier claims.")
        if self._settings.entra_tenant_id and tid != self._settings.entra_tenant_id:
            raise AuthError(403, "invalid_tenant", "Token tenant does not match configured tenant.")
        return tid, oid

    def _verify_dev_bearer(self, token: str) -> tuple[str, str]:
        try:
            claims = jwt.decode(
                token,
                self._settings.dev_jwt_secret,
                algorithms=["HS256"],
                audience="voice-agent-local",
                issuer="local-dev",
                options={"require": ["exp", "nbf", "iss", "aud", "tid", "oid"]},
            )
        except jwt.PyJWTError as exc:
            raise AuthError(401, "invalid_token", "Invalid or expired local development token.") from exc

        tid = str(claims.get("tid") or "").strip()
        oid = str(claims.get("oid") or "").strip()
        if not tid or not oid:
            raise AuthError(401, "invalid_token", "Missing principal claims.")
        return tid, oid

    def _extract_easy_auth_principal(self, request: web.Request) -> Optional[tuple[str, str]]:
        if not self._settings.trust_easy_auth_headers:
            return None
        header_val = request.headers.get("X-MS-CLIENT-PRINCIPAL")
        if not header_val:
            return None
        try:
            decoded = json.loads(base64.b64decode(header_val).decode("utf-8"))
        except Exception as exc:
            raise AuthError(401, "invalid_principal_header", "Invalid EasyAuth principal header.") from exc

        claims_map: dict[str, str] = {}
        for claim in decoded.get("claims", []):
            typ = str(claim.get("typ") or "")
            val = str(claim.get("val") or "")
            if typ and val:
                claims_map[typ] = val

        tid = (
            claims_map.get("http://schemas.microsoft.com/identity/claims/tenantid")
            or claims_map.get("tid")
            or ""
        ).strip()
        oid = (
            claims_map.get("http://schemas.microsoft.com/identity/claims/objectidentifier")
            or claims_map.get("oid")
            or ""
        ).strip()
        if not tid or not oid:
            raise AuthError(401, "invalid_principal_header", "EasyAuth header missing tenant or object ID.")
        if self._settings.entra_tenant_id and tid != self._settings.entra_tenant_id:
            raise AuthError(403, "invalid_tenant", "Principal tenant does not match configured tenant.")
        return tid, oid

    async def _resolve_auth_context(self, tenant_id: str, object_id: str) -> AuthContext:
        try:
            entitlement = await self._db.resolve_entitlement(tenant_id, object_id)
        except EntitlementError as exc:
            raise AuthError(403, "forbidden", "Authenticated principal is not entitled to a customer account.") from exc

        return AuthContext(
            principal_id=f"{entitlement.tenant_id}:{entitlement.object_id}",
            tenant_id=entitlement.tenant_id,
            object_id=entitlement.object_id,
            customer_id=entitlement.customer_id,
            display_name=entitlement.display_name,
            role=entitlement.role,
        )

    async def authenticate_request(self, request: web.Request) -> AuthContext:
        """Authenticate an HTTP request and resolve server-owned AuthContext (fail closed)."""
        auth_header = (request.headers.get("Authorization") or "").strip()
        if auth_header:
            parts = auth_header.split(" ", 1)
            if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
                raise AuthError(401, "invalid_authorization_header", "Malformed Authorization header.")
            token = parts[1].strip()
            if self._settings.auth_mode == "dev_local":
                tid, oid = self._verify_dev_bearer(token)
            else:
                tid, oid = await self._verify_entra_bearer(token)
            return await self._resolve_auth_context(tid, oid)

        easy_auth = self._extract_easy_auth_principal(request)
        if easy_auth is not None:
            tid, oid = easy_auth
            return await self._resolve_auth_context(tid, oid)

        raise AuthError(401, "unauthenticated", "Authentication required.")

    def validate_ws_origin(self, request: web.Request) -> None:
        origin = (request.headers.get("Origin") or "").strip().rstrip("/")
        if not origin:
            return
        if origin in self._settings.allowed_origins:
            return
        # Allow strict same-origin host match when proxied via BFF
        req_host = (request.headers.get("X-Forwarded-Host") or request.host or "").strip().lower()
        parsed = urlparse(origin)
        if parsed.netloc.lower() == req_host and parsed.scheme in {"http", "https"}:
            return
        raise AuthError(403, "invalid_origin", "WebSocket origin is not allowed.")

    async def mint_ws_ticket(
        self,
        auth_ctx: AuthContext,
        *,
        purpose: str,
        session_id: Optional[str] = None,
    ) -> tuple[str, int]:
        raw_ticket = secrets.token_urlsafe(32)
        ttl = self._settings.ws_ticket_ttl_seconds
        payload = WsTicketPayload(
            principal_id=auth_ctx.principal_id,
            tenant_id=auth_ctx.tenant_id,
            object_id=auth_ctx.object_id,
            customer_id=auth_ctx.customer_id,
            display_name=auth_ctx.display_name,
            role=auth_ctx.role,
            purpose=purpose,
            session_id=session_id,
            expires_at_epoch=time.time() + ttl,
        )
        await self._session_store.store_ws_ticket(raw_ticket, payload, ttl_seconds=ttl)
        return raw_ticket, ttl

    async def authenticate_websocket(
        self,
        request: web.Request,
        *,
        expected_purpose: str,
        expected_session_id: Optional[str] = None,
    ) -> tuple[AuthContext, str, Optional[str]]:
        """Validate Origin and atomically consume a single-use Sec-WebSocket-Protocol ticket."""
        self.validate_ws_origin(request)

        raw_proto_header = request.headers.get("Sec-WebSocket-Protocol", "")
        protocols = [p.strip() for p in raw_proto_header.split(",") if p.strip()]
        matched_proto = next((p for p in protocols if p.startswith(WS_TICKET_PROTOCOL_PREFIX)), None)
        if not matched_proto:
            raise AuthError(401, "unauthenticated", "WebSocket authentication ticket is required.")

        raw_ticket = matched_proto[len(WS_TICKET_PROTOCOL_PREFIX) :].strip()
        if not raw_ticket:
            raise AuthError(401, "unauthenticated", "WebSocket authentication ticket is empty.")

        payload = await self._session_store.consume_ws_ticket(raw_ticket)
        if payload is None:
            raise AuthError(401, "invalid_ticket", "WebSocket ticket is invalid, expired, or already used.")

        if payload.purpose != expected_purpose:
            raise AuthError(403, "invalid_ticket_purpose", "WebSocket ticket is not valid for this endpoint.")
        if expected_session_id is not None and payload.session_id != expected_session_id:
            raise AuthError(403, "invalid_ticket_session", "WebSocket ticket does not match requested session.")

        # Re-verify entitlement from authoritative DB before allocating session resources
        auth_ctx = await self._resolve_auth_context(payload.tenant_id, payload.object_id)
        if auth_ctx.principal_id != payload.principal_id:
            raise AuthError(403, "forbidden", "Principal mismatch on WebSocket ticket.")

        return auth_ctx, matched_proto, payload.session_id

    def mint_dev_token(self, persona_key: str) -> dict[str, Any]:
        """Mint a local development JWT for a seeded demo persona (strictly dev_local only)."""
        if self._settings.auth_mode != "dev_local" or self._settings.is_cloud_runtime:
            raise AuthError(404, "not_found", "Development token endpoint is disabled.")

        persona = DEMO_PERSONAS.get(persona_key.strip().lower())
        if persona is None:
            raise AuthError(400, "invalid_persona", f"Unknown demo persona. Available: {', '.join(sorted(DEMO_PERSONAS))}")

        now = int(time.time())
        expires_in = 3600
        claims = {
            "iss": "local-dev",
            "aud": "voice-agent-local",
            "sub": persona["object_id"],
            "tid": persona["tenant_id"],
            "oid": persona["object_id"],
            "name": persona["display_name"],
            "iat": now,
            "nbf": now,
            "exp": now + expires_in,
        }
        token = jwt.encode(claims, self._settings.dev_jwt_secret, algorithm="HS256")
        return {
            "access_token": token,
            "token_type": "Bearer",
            "expires_in": expires_in,
            "persona": persona_key.strip().lower(),
            "display_name": persona["display_name"],
        }
