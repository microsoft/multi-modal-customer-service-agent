"""Principal-bound JSON session state store with Redis TLS support and single-use WS tickets."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Optional, Tuple

from pydantic import BaseModel, Field, ValidationError
import redis.asyncio as aioredis
from redis.credentials import CredentialProvider

from config import Settings, build_async_azure_credential

logger = logging.getLogger(__name__)

REDIS_ENTRA_SCOPE = "https://redis.azure.com/.default"


def _extract_oid_from_jwt(token: str) -> str:
    """Decode JWT payload segment (without verifying) solely to read the caller's own oid claim for Redis ACL username."""
    parts = token.split(".")
    if len(parts) < 2:
        return ""
    payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8"))
        return str(claims.get("oid") or claims.get("sub") or "").strip()
    except Exception:
        return ""


class EntraRedisCredentialProvider(CredentialProvider):
    """Async redis-py CredentialProvider acquiring fresh Entra ID tokens for Azure Managed Redis."""

    def __init__(self, credential: Any, username_override: str = "") -> None:
        self._credential = credential
        self._username_override = username_override.strip()

    def get_credentials(self) -> Tuple[str, str]:
        raise RuntimeError("Use async Redis client with EntraRedisCredentialProvider.")

    async def get_credentials_async(self) -> Tuple[str, str]:
        access_token = await self._credential.get_token(REDIS_ENTRA_SCOPE)
        username = self._username_override or _extract_oid_from_jwt(access_token.token)
        if not username:
            raise RuntimeError("Unable to determine Entra principal object ID for Redis authentication.")
        return (username, access_token.token)

LifecycleState = Literal["CREATING", "ATTACHING", "READY", "CLOSING", "CLOSED"]


class SessionStoreError(Exception):
    """Base error for session store operations."""


class SessionOwnershipError(SessionStoreError):
    """Raised when a principal attempts to access or modify another principal's session."""


class SessionCorruptError(SessionStoreError):
    """Raised when stored session data is malformed or non-JSON."""


class SessionConcurrencyLimitError(SessionStoreError):
    """Raised when a principal exceeds MAX_CONCURRENT_SESSIONS_PER_USER."""


class TranscriptEntry(BaseModel):
    role: Literal["user", "assistant"]
    text: str
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None
    item_id: Optional[str] = None
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class SessionRecord(BaseModel):
    session_id: str
    session_epoch: int = 1
    owner_principal_id: str
    customer_id: str
    foundry_session_id: Optional[str] = None
    lifecycle_state: LifecycleState = "CREATING"
    lease_owner: Optional[str] = None
    created_at: str
    updated_at: str
    idle_expires_at: str
    hard_expires_at: str
    active_domain: str = "hotel_agent"
    user_timeline: list[TranscriptEntry] = Field(default_factory=list)
    assistant_timeline: list[TranscriptEntry] = Field(default_factory=list)
    snapshot_rev: int = 0
    usage_seconds: float = 0.0


class WsTicketPayload(BaseModel):
    principal_id: str
    tenant_id: str
    object_id: str
    customer_id: str
    display_name: str
    role: str
    purpose: str
    session_id: Optional[str] = None
    expires_at_epoch: float


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso_after(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def _ticket_storage_key(raw_ticket: str) -> str:
    digest = hashlib.sha256(raw_ticket.encode("utf-8")).hexdigest()
    return f"ws_ticket:{digest}"


def _session_key(owner_principal_id: str, session_id: str) -> str:
    return f"session:{owner_principal_id}:{session_id}"


def _session_owner_index_key(session_id: str) -> str:
    return f"session_owner:{session_id}"


def _active_sessions_key(principal_id: str) -> str:
    return f"active_sessions:{principal_id}"


def _active_leases_key() -> str:
    return "active_foundry_leases"


class SessionStore:
    """Strict JSON-only session store backed by Azure Redis (TLS) or locked local memory."""

    def __init__(self, settings: Settings, redis_client: Optional[Any] = None) -> None:
        self._settings = settings
        self._redis: Optional[Any] = redis_client
        self._credential: Optional[Any] = None

        # In-memory fallback structures (ONLY permitted when require_shared_state is False)
        self._lock = asyncio.Lock()
        self._mem_kv: dict[str, tuple[bytes, float]] = {}
        self._mem_sets: dict[str, set[str]] = {}

        if self._redis is None and settings.redis_host:
            self._redis = self._create_redis_client(settings)

        if self._redis is None and settings.require_shared_state:
            raise RuntimeError(
                "Shared Redis state store is required (REQUIRE_SHARED_STATE=true), "
                "but AZURE_REDIS_ENDPOINT / REDIS_HOST is not configured."
            )

    def _create_redis_client(self, settings: Settings) -> aioredis.Redis:
        kwargs: dict[str, Any] = {
            "host": settings.redis_host,
            "port": settings.redis_port,
            "ssl": settings.redis_ssl,
            "decode_responses": False,
            "socket_connect_timeout": 5,
            "socket_timeout": 5,
            "health_check_interval": 30,
        }
        if settings.redis_use_entra:
            self._credential = build_async_azure_credential(settings)
            kwargs["credential_provider"] = EntraRedisCredentialProvider(
                self._credential,
                username_override=settings.redis_username,
            )
        elif settings.redis_password:
            kwargs["password"] = settings.redis_password
            if settings.redis_username:
                kwargs["username"] = settings.redis_username
        logger.info(
            "Configured Redis session store at %s:%s (ssl=%s, entra=%s)",
            settings.redis_host,
            settings.redis_port,
            settings.redis_ssl,
            settings.redis_use_entra,
        )
        return aioredis.Redis(**kwargs)

    @property
    def uses_redis(self) -> bool:
        return self._redis is not None

    async def ping(self) -> bool:
        if self._redis is None:
            return not self._settings.require_shared_state
        try:
            return bool(await self._redis.ping())
        except Exception:
            logger.exception("Redis readiness check failed")
            return False

    async def close(self) -> None:
        if self._redis is not None:
            close_fn = getattr(self._redis, "aclose", None) or getattr(self._redis, "close", None)
            if close_fn:
                res = close_fn()
                if asyncio.iscoroutine(res):
                    await res
        if self._credential is not None:
            await self._credential.close()

    # ---------------------- Raw JSON-safe KV helpers ----------------------

    async def _kv_set(self, key: str, value: bytes, ttl_seconds: int) -> None:
        if self._redis is not None:
            await self._redis.set(key, value, ex=ttl_seconds)
            return
        async with self._lock:
            self._mem_kv[key] = (value, time.monotonic() + ttl_seconds)

    async def _kv_get(self, key: str) -> Optional[bytes]:
        if self._redis is not None:
            raw = await self._redis.get(key)
            if raw is None:
                return None
            return raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
        async with self._lock:
            entry = self._mem_kv.get(key)
            if entry is None:
                return None
            payload, exp = entry
            if time.monotonic() > exp:
                self._mem_kv.pop(key, None)
                return None
            return payload

    async def _kv_getdel(self, key: str) -> Optional[bytes]:
        if self._redis is not None:
            getdel = getattr(self._redis, "getdel", None)
            if callable(getdel):
                raw = await getdel(key)
            else:
                pipe = self._redis.pipeline()
                pipe.get(key)
                pipe.delete(key)
                raw, _ = await pipe.execute()
            if raw is None:
                return None
            return raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
        async with self._lock:
            entry = self._mem_kv.pop(key, None)
            if entry is None:
                return None
            payload, exp = entry
            if time.monotonic() > exp:
                return None
            return payload

    async def _kv_delete(self, key: str) -> None:
        if self._redis is not None:
            await self._redis.delete(key)
            return
        async with self._lock:
            self._mem_kv.pop(key, None)

    async def _set_add(self, key: str, member: str, ttl_seconds: Optional[int] = None) -> None:
        if self._redis is not None:
            await self._redis.sadd(key, member)
            if ttl_seconds:
                await self._redis.expire(key, ttl_seconds)
            return
        async with self._lock:
            self._mem_sets.setdefault(key, set()).add(member)

    async def _set_rem(self, key: str, member: str) -> None:
        if self._redis is not None:
            await self._redis.srem(key, member)
            return
        async with self._lock:
            s = self._mem_sets.get(key)
            if s is not None:
                s.discard(member)

    async def _set_members(self, key: str) -> set[str]:
        if self._redis is not None:
            raw_members = await self._redis.smembers(key)
            return {m.decode("utf-8") if isinstance(m, bytes) else str(m) for m in raw_members}
        async with self._lock:
            return set(self._mem_sets.get(key, set()))

    # ---------------------- Session CRUD ----------------------

    def _deserialize_session(self, raw: bytes) -> SessionRecord:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SessionCorruptError("Session payload is not valid UTF-8 JSON.") from exc
        try:
            return SessionRecord.model_validate_json(text)
        except ValidationError as exc:
            raise SessionCorruptError("Session payload failed JSON schema validation.") from exc

    async def create_session(
        self,
        *,
        owner_principal_id: str,
        customer_id: str,
        active_domain: str = "hotel_agent",
        lease_owner: Optional[str] = None,
    ) -> SessionRecord:
        session_id = secrets.token_urlsafe(32)
        now = _iso_now()
        record = SessionRecord(
            session_id=session_id,
            session_epoch=1,
            owner_principal_id=owner_principal_id,
            customer_id=customer_id,
            lifecycle_state="CREATING",
            lease_owner=lease_owner,
            created_at=now,
            updated_at=now,
            idle_expires_at=_iso_after(self._settings.idle_timeout_seconds),
            hard_expires_at=_iso_after(self._settings.max_session_duration_seconds),
            active_domain=active_domain,
        )
        await self.save_session(record, expected_owner_principal_id=owner_principal_id)
        return record

    async def save_session(
        self,
        record: SessionRecord,
        *,
        expected_owner_principal_id: str,
    ) -> None:
        if record.owner_principal_id != expected_owner_principal_id:
            raise SessionOwnershipError("Cannot modify a session owned by another principal.")
        record.updated_at = _iso_now()
        payload = record.model_dump_json().encode("utf-8")
        ttl = self._settings.session_ttl_seconds
        await self._kv_set(_session_key(record.owner_principal_id, record.session_id), payload, ttl)
        await self._kv_set(
            _session_owner_index_key(record.session_id),
            record.owner_principal_id.encode("utf-8"),
            ttl,
        )
        lease_member = f"{record.owner_principal_id}|{record.session_id}"
        if record.foundry_session_id and record.lifecycle_state != "CLOSED":
            await self._set_add(_active_leases_key(), lease_member, ttl_seconds=ttl)
        elif record.lifecycle_state == "CLOSED":
            await self._set_rem(_active_leases_key(), lease_member)

    async def get_session(
        self,
        session_id: str,
        *,
        owner_principal_id: str,
    ) -> Optional[SessionRecord]:
        if not session_id:
            return None
        indexed_owner_raw = await self._kv_get(_session_owner_index_key(session_id))
        if indexed_owner_raw is not None:
            indexed_owner = indexed_owner_raw.decode("utf-8", errors="replace")
            if indexed_owner != owner_principal_id:
                raise SessionOwnershipError("Session belongs to a different principal.")

        raw = await self._kv_get(_session_key(owner_principal_id, session_id))
        if raw is None:
            return None
        record = self._deserialize_session(raw)
        if record.owner_principal_id != owner_principal_id:
            raise SessionOwnershipError("Session ownership verification failed.")
        return record

    async def touch_session(
        self,
        record: SessionRecord,
        *,
        owner_principal_id: str,
    ) -> SessionRecord:
        record.idle_expires_at = _iso_after(self._settings.idle_timeout_seconds)
        await self.save_session(record, expected_owner_principal_id=owner_principal_id)
        return record

    async def list_leased_sessions(self) -> list[SessionRecord]:
        """Return active sessions holding Foundry leases (for background lifecycle reconciliation)."""
        records: list[SessionRecord] = []
        members = await self._set_members(_active_leases_key())
        for member in members:
            if "|" not in member:
                continue
            principal_id, session_id = member.split("|", 1)
            raw = await self._kv_get(_session_key(principal_id, session_id))
            if raw is None:
                await self._set_rem(_active_leases_key(), member)
                continue
            try:
                records.append(self._deserialize_session(raw))
            except SessionCorruptError:
                logger.warning("Skipping corrupt session record during lease scan: %s", session_id)
        return records

    # ---------------------- Concurrency Limits ----------------------

    async def acquire_session_slot(self, principal_id: str, session_id: str) -> None:
        key = _active_sessions_key(principal_id)
        existing = await self._set_members(key)
        # Prune stale/closed session IDs whose backing record expired or closed
        live: set[str] = set()
        for sid in existing:
            if sid == session_id:
                live.add(sid)
                continue
            raw = await self._kv_get(_session_key(principal_id, sid))
            if raw is None:
                await self._set_rem(key, sid)
                continue
            try:
                rec = self._deserialize_session(raw)
                if rec.lifecycle_state == "CLOSED":
                    await self._set_rem(key, sid)
                else:
                    live.add(sid)
            except SessionCorruptError:
                await self._set_rem(key, sid)

        if session_id not in live and len(live) >= self._settings.max_concurrent_sessions_per_user:
            raise SessionConcurrencyLimitError(
                f"Maximum concurrent sessions ({self._settings.max_concurrent_sessions_per_user}) exceeded."
            )
        await self._set_add(key, session_id, ttl_seconds=self._settings.session_ttl_seconds)

    async def release_session_slot(self, principal_id: str, session_id: str) -> None:
        await self._set_rem(_active_sessions_key(principal_id), session_id)

    # ---------------------- Single-Use WS Tickets ----------------------

    async def store_ws_ticket(self, raw_ticket: str, payload: WsTicketPayload, ttl_seconds: int) -> None:
        await self._kv_set(
            _ticket_storage_key(raw_ticket),
            payload.model_dump_json().encode("utf-8"),
            ttl_seconds=ttl_seconds,
        )

    async def consume_ws_ticket(self, raw_ticket: str) -> Optional[WsTicketPayload]:
        raw = await self._kv_getdel(_ticket_storage_key(raw_ticket))
        if raw is None:
            return None
        try:
            payload = WsTicketPayload.model_validate_json(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValidationError):
            return None
        if time.time() > payload.expires_at_epoch:
            return None
        return payload
