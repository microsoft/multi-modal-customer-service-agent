"""Phase 0 security, authorization, session isolation, and concurrency regression tests."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import pickle
import time
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric import rsa
import httpx
import jwt
from jwt.algorithms import RSAAlgorithm
import pytest
from sqlalchemy import select

from agents.tools.flight_plugins import FlightTools
from agents.tools.hotel_plugins import HotelTools
from app import create_app
from auth import AuthContext, AuthError, AuthService, SecretRedactingFilter, redact_sensitive_text
from config import Settings
from db import (
    DatabaseManager,
    Flight,
    MutationExecutionError,
    PrincipalEntitlement,
    ProposalStateError,
    Reservation,
)
from seed_demo_data import DEMO_PERSONAS, DEV_TENANT_ID, apply_bootstrap_entitlements, seed_demo_data
from session_store import EntraRedisCredentialProvider, SessionCorruptError, SessionOwnershipError, SessionStore


async def _get_token(client: TestClient, persona: str) -> str:
    resp = await client.post("/api/dev/token", json={"persona": persona})
    assert resp.status == 200
    data = await resp.json()
    return data["access_token"]


async def _get_ws_ticket(
    client: TestClient,
    token: str,
    *,
    purpose: str = "realtime",
    session_id: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"purpose": purpose}
    if session_id is not None:
        body["session_id"] = session_id
    resp = await client.post(
        "/api/auth/ws-ticket",
        headers={"Authorization": f"Bearer {token}"},
        json=body,
    )
    return {"status": resp.status, "body": await resp.json()}


# ---------------------------------------------------------------------------
# 1. Fail-Closed Authentication & Cloud Runtime Guardrails
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cloud_env",
    [
        {"AUTH_MODE": "dev_local", "CONTAINER_APP_NAME": "backend"},
        {"AUTH_MODE": "dev_local", "WEBSITE_SITE_NAME": "my-app"},
        {"AUTH_MODE": "dev_local", "KUBERNETES_SERVICE_HOST": "10.0.0.1"},
        {"AUTH_MODE": "dev_local", "ENVIRONMENT": "production"},
    ],
)
def test_dev_local_hard_blocked_in_cloud_or_prod(cloud_env: dict[str, str]) -> None:
    with pytest.raises(RuntimeError, match="AUTH_MODE=dev_local"):
        Settings.from_env(cloud_env)


def test_shared_state_required_in_production_without_redis() -> None:
    cfg = Settings.from_env({"AUTH_MODE": "entra", "ENVIRONMENT": "production"})
    assert cfg.require_shared_state is True
    with pytest.raises(RuntimeError, match="Shared Redis state store is required"):
        SessionStore(cfg)


async def test_unauthenticated_http_and_ws_return_401(isolated_settings: Settings) -> None:
    app = create_app(isolated_settings)
    async with TestClient(TestServer(app)) as client:
        # Health endpoint remains accessible for container probes
        health = await client.get("/health")
        assert health.status == 200

        # Protected HTTP routes reject anonymous callers with 401
        for method, path in (
            ("GET", "/api/auth/me"),
            ("POST", "/api/auth/ws-ticket"),
            ("POST", "/api/sessions"),
            ("POST", "/api/live/sessions/fake-session/actions/fake-prop/confirm"),
        ):
            resp = await client.request(method, path, json={})
            assert resp.status == 401, f"Expected 401 for {method} {path}, got {resp.status}"

        # Unauthenticated WebSocket upgrade is rejected with 401
        with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info:
            await client.ws_connect("/realtime")
        assert exc_info.value.status == 401

        # Query-string credentials/session keys never bypass WebSocket authentication
        with pytest.raises(aiohttp.WSServerHandshakeError) as exc_info2:
            await client.ws_connect("/realtime?customer_id=12345&customer_name=Alice&session_state_key=default")
        assert exc_info2.value.status == 401


async def test_entra_jwt_validation_and_easyauth_trust_gate(tmp_path: Path) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk["kid"] = "test-key-1"
    public_jwk["use"] = "sig"
    public_jwk["alg"] = "RS256"

    tenant_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    audience = "api://voice-agent-test"
    issuer = f"https://login.microsoftonline.com/{tenant_id}/v2.0"

    def _jwks_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"keys": [public_jwk]})

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(_jwks_handler))

    db_path = (tmp_path / "entra.db").resolve()
    cfg = Settings(
        auth_mode="entra",
        entra_tenant_id=tenant_id,
        entra_audience=audience,
        entra_issuer=issuer,
        entra_jwks_url="https://login.microsoftonline.com/test/discovery/v2.0/keys",
        trust_easy_auth_headers=False,
        require_shared_state=False,
        flight_db_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        hotel_db_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        entitlements_db_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
    )
    db = DatabaseManager(flight_db_url=cfg.flight_db_url, hotel_db_url=cfg.hotel_db_url)
    await db.init_models()
    async with db.entitlements_session_factory() as s:
        async with s.begin():
            s.add(
                PrincipalEntitlement(
                    tenant_id=tenant_id,
                    object_id="oid-valid-1",
                    customer_id="12345",
                    display_name="Entra Alice",
                    role="customer",
                )
            )
            # Ambiguous mapping (2 rows for same tid+oid) must fail closed with 403
            s.add(
                PrincipalEntitlement(
                    tenant_id=tenant_id,
                    object_id="oid-ambiguous",
                    customer_id="12345",
                    display_name="Ambiguous User",
                    role="customer",
                )
            )
            s.add(
                PrincipalEntitlement(
                    tenant_id=tenant_id,
                    object_id="oid-ambiguous",
                    customer_id="67890",
                    display_name="Ambiguous User",
                    role="customer",
                )
            )

    store = SessionStore(cfg)
    auth = AuthService(cfg, db, store, http_client=mock_http)
    app = create_app(cfg, db=db, session_store=store, auth_service=auth)

    now = int(time.time())
    valid_token = jwt.encode(
        {"iss": issuer, "aud": audience, "tid": tenant_id, "oid": "oid-valid-1", "nbf": now - 10, "exp": now + 300},
        private_key,
        algorithm="RS256",
        headers={"kid": "test-key-1"},
    )
    unmapped_token = jwt.encode(
        {"iss": issuer, "aud": audience, "tid": tenant_id, "oid": "oid-unknown", "nbf": now - 10, "exp": now + 300},
        private_key,
        algorithm="RS256",
        headers={"kid": "test-key-1"},
    )
    ambiguous_token = jwt.encode(
        {"iss": issuer, "aud": audience, "tid": tenant_id, "oid": "oid-ambiguous", "nbf": now - 10, "exp": now + 300},
        private_key,
        algorithm="RS256",
        headers={"kid": "test-key-1"},
    )
    wrong_aud_token = jwt.encode(
        {"iss": issuer, "aud": "api://wrong", "tid": tenant_id, "oid": "oid-valid-1", "nbf": now - 10, "exp": now + 300},
        private_key,
        algorithm="RS256",
        headers={"kid": "test-key-1"},
    )

    easy_auth_payload = base64.b64encode(
        json.dumps(
            {
                "claims": [
                    {"typ": "tid", "val": tenant_id},
                    {"typ": "oid", "val": "oid-valid-1"},
                ]
            }
        ).encode("utf-8")
    ).decode("ascii")

    async with TestClient(TestServer(app)) as client:
        # Dev token endpoint must be disabled (404) in entra mode
        r_dev = await client.post("/api/dev/token", json={"persona": "alice"})
        assert r_dev.status == 404

        # Valid RS256 token resolves exact entitlement
        r_ok = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {valid_token}"})
        assert r_ok.status == 200
        assert (await r_ok.json())["customer_id"] == "12345"

        # Unmapped principal fails closed with 403
        r_unmapped = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {unmapped_token}"})
        assert r_unmapped.status == 403

        # Ambiguous entitlement fails closed with 403
        r_amb = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {ambiguous_token}"})
        assert r_amb.status == 403

        # Wrong audience fails closed with 401
        r_aud = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {wrong_aud_token}"})
        assert r_aud.status == 401

        # X-MS-CLIENT-PRINCIPAL ignored when TRUST_EASY_AUTH_HEADERS=false
        r_easy = await client.get("/api/auth/me", headers={"X-MS-CLIENT-PRINCIPAL": easy_auth_payload})
        assert r_easy.status == 401

    await mock_http.aclose()


# ---------------------------------------------------------------------------
# 2. Query-Param Spoofing, Single-Use Subprotocol Tickets, Session Isolation & Concurrency
# ---------------------------------------------------------------------------


async def test_query_param_spoofing_ignored_and_single_use_ticket_enforced(
    isolated_settings: Settings,
) -> None:
    app = create_app(isolated_settings)
    async with TestClient(TestServer(app)) as client:
        alice_token = await _get_token(client, "alice")
        bob_token = await _get_token(client, "bob")

        ticket_res = await _get_ws_ticket(client, alice_token, purpose="realtime")
        assert ticket_res["status"] == 200
        proto = ticket_res["body"]["protocol"]
        assert proto.startswith("voice-ticket.")

        # Attempt to spoof Bob's customer_id, display name, and session key in query string
        ws = await client.ws_connect(
            "/realtime?customer_id=67890&customer_name=Mallory&session_state_key=default_session_id",
            protocols=(proto,),
            headers={"Origin": "http://localhost:5173"},
        )
        ready = await ws.receive_json()
        assert ready["type"] == "session.ready"
        assert ready["customer_id"] == "12345"
        assert ready["display_name"] == "Alice Johnson"
        assert ready["session_id"] != "default_session_id"
        alice_session_id = ready["session_id"]

        # Record a private transcript in Alice's session
        await ws.send_json({"type": "user.transcript", "text": "My secret itinerary note"})
        ack = await ws.receive_json()
        assert ack["type"] == "transcript.ack"
        await ws.close()

        # Replaying the exact same single-use ticket must be rejected with 401
        with pytest.raises(aiohttp.WSServerHandshakeError) as replay_err:
            await client.ws_connect("/realtime", protocols=(proto,))
        assert replay_err.value.status == 401

        # Disallowed cross-origin WebSocket upgrade must be rejected with 403
        fresh_ticket = (await _get_ws_ticket(client, alice_token, purpose="realtime"))["body"]["protocol"]
        with pytest.raises(aiohttp.WSServerHandshakeError) as origin_err:
            await client.ws_connect(
                "/realtime",
                protocols=(fresh_ticket,),
                headers={"Origin": "https://evil.example.com"},
            )
        assert origin_err.value.status == 403

        # Bob attempting to mint a ticket bound to Alice's session is rejected with 403
        bob_hijack = await _get_ws_ticket(client, bob_token, purpose="realtime", session_id=alice_session_id)
        assert bob_hijack["status"] == 403

        # Bob opening his own session gets a separate session_id and zero Alice data
        bob_ticket = (await _get_ws_ticket(client, bob_token, purpose="realtime"))["body"]["protocol"]
        ws_bob = await client.ws_connect("/realtime", protocols=(bob_ticket,))
        bob_ready = await ws_bob.receive_json()
        assert bob_ready["customer_id"] == "67890"
        assert bob_ready["session_id"] != alice_session_id
        assert bob_ready["session_id"] != "default_session_id"
        await ws_bob.close()


async def test_concurrent_session_limit_enforced(isolated_settings: Settings) -> None:
    app = create_app(isolated_settings)
    async with TestClient(TestServer(app)) as client:
        alice_token = await _get_token(client, "alice")
        t1 = (await _get_ws_ticket(client, alice_token))["body"]["protocol"]
        t2 = (await _get_ws_ticket(client, alice_token))["body"]["protocol"]
        t3 = (await _get_ws_ticket(client, alice_token))["body"]["protocol"]

        ws1 = await client.ws_connect("/realtime", protocols=(t1,))
        await ws1.receive_json()
        ws2 = await client.ws_connect("/realtime", protocols=(t2,))
        await ws2.receive_json()

        with pytest.raises(aiohttp.WSServerHandshakeError) as limit_err:
            await client.ws_connect("/realtime", protocols=(t3,))
        assert limit_err.value.status == 429

        await ws1.close()
        await ws2.close()


# ---------------------------------------------------------------------------
# 3. Tool-Level IDOR Isolation Across All Flight & Hotel Tools
# ---------------------------------------------------------------------------


async def test_cross_customer_tool_idor_blocked(seeded_db: DatabaseManager) -> None:
    alice = AuthContext(
        principal_id=f"{DEV_TENANT_ID}:{DEMO_PERSONAS['alice']['object_id']}",
        tenant_id=DEV_TENANT_ID,
        object_id=DEMO_PERSONAS["alice"]["object_id"],
        customer_id="12345",
        display_name="Alice Johnson",
    )
    bob = AuthContext(
        principal_id=f"{DEV_TENANT_ID}:{DEMO_PERSONAS['bob']['object_id']}",
        tenant_id=DEV_TENANT_ID,
        object_id=DEMO_PERSONAS["bob"]["object_id"],
        customer_id="67890",
        display_name="Bob Smith",
    )

    alice_flights = FlightTools(alice, seeded_db, session_id="sess-alice")
    alice_hotels = HotelTools(alice, seeded_db, session_id="sess-alice")
    bob_hotels = HotelTools(bob, seeded_db, session_id="sess-bob")

    # Fetch Bob's reservation ID legitimately via Bob's tools
    bob_res_list = json.loads(await bob_hotels.load_user_reservation_info())
    bob_res_id = str(bob_res_list[0]["reservation_id"])

    # Attempting to inject user_id="67890" via execute_tool only returns Alice's records
    alice_flight_data = json.loads(await alice_flights.execute_tool("load_user_flight_info", {"user_id": "67890"}))
    assert all(f["ticket_num"] == "TKT-ALICE-1001" for f in alice_flight_data)

    alice_res_data = json.loads(await alice_hotels.execute_tool("load_user_reservation_info", {"user_id": "67890"}))
    assert all(r["hotel_id"] == "H100" for r in alice_res_data)

    # Cross-customer status & change proposals return generic "Record not found."
    assert await alice_flights.check_flight_status("DL456", "JFK") == "Record not found."
    assert (
        await alice_flights.check_change_booking("TKT-BOB-2002", "DL456", "AA479", "JFK")
        == "Record not found."
    )
    assert await alice_hotels.check_reservation_status(bob_res_id) == "Record not found."
    assert (
        await alice_hotels.check_change_reservation(bob_res_id, "2027-05-01", "2027-05-05", "Standard")
        == "Record not found."
    )

    # Verify Bob's DB records were completely untouched
    async with seeded_db.flight_session_factory() as s:
        bob_flight = (
            await s.execute(select(Flight).where(Flight.ticket_num == "TKT-BOB-2002"))
        ).scalar_one()
        assert bob_flight.status == "open"
    async with seeded_db.hotel_session_factory() as s:
        bob_res = (
            await s.execute(select(Reservation).where(Reservation.id == int(bob_res_id)))
        ).scalar_one()
        assert bob_res.status == "booked"


# ---------------------------------------------------------------------------
# 4. Out-of-Band Mutation Approval Barrier, Concurrency Race & Atomic Rollback
# ---------------------------------------------------------------------------


async def test_verbal_unapproved_mutation_rejected_and_concurrent_ui_confirm_commits_once(
    isolated_settings: Settings,
) -> None:
    app = create_app(isolated_settings)
    async with TestClient(TestServer(app)) as client:
        alice_token = await _get_token(client, "alice")
        bob_token = await _get_token(client, "bob")

        # Create an authenticated server-side session for Alice
        sess_resp = await client.post("/api/sessions", headers={"Authorization": f"Bearer {alice_token}"})
        assert sess_resp.status == 201
        session_id = (await sess_resp.json())["session_id"]

        db: DatabaseManager = app["db"]
        alice_ctx = AuthContext(
            principal_id=f"{DEV_TENANT_ID}:{DEMO_PERSONAS['alice']['object_id']}",
            tenant_id=DEV_TENANT_ID,
            object_id=DEMO_PERSONAS["alice"]["object_id"],
            customer_id="12345",
            display_name="Alice Johnson",
        )
        flight_tools = FlightTools(alice_ctx, db, session_id=session_id, session_epoch=1)

        # Step 1: Tool creates a PROPOSED flight change
        quote_json = json.loads(
            await flight_tools.check_change_booking(
                current_ticket_number="TKT-ALICE-1001",
                current_flight_number="AA123",
                new_flight_number="AA490",
                from_="SEA",
                new_departure_time="2027-03-16 09:00",
                new_arrival_time="2027-03-16 11:15",
            )
        )
        assert quote_json["status"] == "proposal_created"
        proposal_id = quote_json["proposal_id"]

        # Step 2: Verbal/LLM direct tool invocation without UI approval MUST BE REJECTED
        unapproved_reply = await flight_tools.confirm_flight_change(proposal_id=proposal_id)
        assert "Confirmation required" in unapproved_reply
        async with db.flight_session_factory() as s:
            open_flights = (
                await s.execute(select(Flight).where(Flight.customer_id == "12345", Flight.status == "open"))
            ).scalars().all()
            assert len(open_flights) == 1
            assert open_flights[0].ticket_num == "TKT-ALICE-1001"

        # Step 3: Bob cannot confirm Alice's proposal
        bob_confirm = await client.post(
            f"/api/live/sessions/{session_id}/actions/{proposal_id}/confirm",
            headers={"Authorization": f"Bearer {bob_token}", "Idempotency-Key": "bob-idem-0001"},
        )
        assert bob_confirm.status == 403

        # Step 4: Race 5 concurrent UI confirmations for the same proposal_id -> exactly 1 succeeds!
        async def _confirm_attempt(idx: int) -> tuple[int, dict[str, Any]]:
            resp = await client.post(
                f"/api/live/sessions/{session_id}/actions/{proposal_id}/confirm",
                headers={
                    "Authorization": f"Bearer {alice_token}",
                    "Idempotency-Key": f"alice-race-key-{idx:04d}",
                },
            )
            return resp.status, await resp.json()

        results = await asyncio.gather(*(_confirm_attempt(i) for i in range(5)))
        statuses = [code for code, _ in results]
        assert statuses.count(200) == 1, f"Expected exactly 1 commit, got statuses={statuses}"
        assert statuses.count(409) == 4, f"Expected 4 conflicts, got statuses={statuses}"

        # Verify integer autoincrement PK on replacement flight, old flight cancelled, exact 1 open flight
        async with db.flight_session_factory() as s:
            all_alice = (
                await s.execute(select(Flight).where(Flight.customer_id == "12345").order_by(Flight.id))
            ).scalars().all()
            cancelled = [f for f in all_alice if f.status == "cancelled"]
            opened = [f for f in all_alice if f.status == "open"]
            assert len(cancelled) == 1
            assert cancelled[0].ticket_num == "TKT-ALICE-1001"
            assert len(opened) == 1
            assert isinstance(opened[0].id, int)
            assert opened[0].flight_num == "AA490"
            assert opened[0].ticket_num != "TKT-ALICE-1001"


async def test_atomic_rollback_and_sanitized_error_on_db_failure(seeded_db: DatabaseManager) -> None:
    alice = AuthContext(
        principal_id=f"{DEV_TENANT_ID}:{DEMO_PERSONAS['alice']['object_id']}",
        tenant_id=DEV_TENANT_ID,
        object_id=DEMO_PERSONAS["alice"]["object_id"],
        customer_id="12345",
        display_name="Alice Johnson",
    )
    hotel_tools = HotelTools(alice, seeded_db, session_id="sess-rollback")
    res_list = json.loads(await hotel_tools.load_user_reservation_info())
    orig_id = str(res_list[0]["reservation_id"])

    # Propose a hotel change with an intentionally malformed date that fails AFTER the cancel UPDATE
    quote = json.loads(
        await hotel_tools.check_change_reservation(
            current_reservation_id=orig_id,
            new_check_in_date="NOT-A-VALID-DATE",
            new_check_out_date="2027-03-20",
            new_room_type="Suite",
        )
    )
    proposal_id = quote["proposal_id"]

    with pytest.raises(MutationExecutionError) as err:
        await seeded_db.confirm_and_execute_proposal(
            proposal_id=proposal_id,
            principal_id=alice.principal_id,
            customer_id=alice.customer_id,
            session_id="sess-rollback",
            session_epoch=1,
            idempotency_key="idem-rollback-001",
            require_already_approved=False,
        )

    # Error message must be sanitized (no SQL, no traceback, no raw ValueError string)
    assert "SELECT" not in str(err.value)
    assert "Traceback" not in str(err.value)
    assert "NOT-A-VALID-DATE" not in str(err.value)

    # Original reservation MUST remain booked because the transaction rolled back atomically
    async with seeded_db.hotel_session_factory() as s:
        res = (await s.execute(select(Reservation).where(Reservation.id == int(orig_id)))).scalar_one()
        assert res.status == "booked"


async def test_late_transcript_invalidation_only_invalidates_unapproved_proposals(
    seeded_db: DatabaseManager,
) -> None:
    alice = AuthContext(
        principal_id=f"{DEV_TENANT_ID}:{DEMO_PERSONAS['alice']['object_id']}",
        tenant_id=DEV_TENANT_ID,
        object_id=DEMO_PERSONAS["alice"]["object_id"],
        customer_id="12345",
        display_name="Alice Johnson",
    )
    rev = {"value": 1}
    hotel_tools = HotelTools(
        alice,
        seeded_db,
        session_id="sess-rev",
        snapshot_rev_provider=lambda: rev["value"],
    )
    res_list = json.loads(await hotel_tools.load_user_reservation_info())
    orig_id = str(res_list[0]["reservation_id"])

    quote = json.loads(
        await hotel_tools.check_change_reservation(orig_id, "2027-03-16", "2027-03-19", "Suite")
    )
    proposal_id = quote["proposal_id"]

    # Late transcript delta advances snapshot_rev -> invalidates unapproved proposal
    rev["value"] = 2
    invalidated = await seeded_db.invalidate_unapproved_proposals(
        principal_id=alice.principal_id,
        session_id="sess-rev",
        current_snapshot_rev=2,
    )
    assert invalidated == 1

    with pytest.raises(ProposalStateError):
        await seeded_db.confirm_and_execute_proposal(
            proposal_id=proposal_id,
            principal_id=alice.principal_id,
            customer_id=alice.customer_id,
            session_id="sess-rev",
            session_epoch=1,
            idempotency_key="idem-stale-001",
            require_already_approved=False,
        )


# ---------------------------------------------------------------------------
# 5. Session Store Corrupt / Pickled Payload Rejection, Log Redaction & ACS Removal
# ---------------------------------------------------------------------------


async def test_session_store_rejects_pickled_or_corrupt_bytes_safely(isolated_settings: Settings) -> None:
    class _FakeRedis:
        def __init__(self, payload: bytes) -> None:
            self._data = {
                "session:p1:s1": payload,
                "session_owner:s1": b"p1",
            }

        async def get(self, key: str) -> bytes | None:
            return self._data.get(key)

        async def ping(self) -> bool:
            return True

    # Store a pickled object (legacy format) -> must raise SessionCorruptError without unpickling
    class _ExploitTrap:
        triggered = False

        def __reduce__(self):
            return (eval, ("1/0",))

    pickled_payload = base64.b64encode(pickle.dumps({"legacy": "data"}))
    store = SessionStore(isolated_settings, redis_client=_FakeRedis(pickled_payload))
    with pytest.raises(SessionCorruptError):
        await store.get_session("s1", owner_principal_id="p1")

    # Cross-owner access rejected cleanly
    with pytest.raises(SessionOwnershipError):
        await store.get_session("s1", owner_principal_id="p2")


def test_secret_redacting_log_filter() -> None:
    text = "Upgrade Sec-WebSocket-Protocol: voice-ticket.abcDEF123456 Authorization: Bearer eyJhbGciOi.payload.sig"
    redacted = redact_sensitive_text(text)
    assert "abcDEF123456" not in redacted
    assert "eyJhbGciOi" not in redacted
    assert "voice-ticket.[REDACTED]" in redacted
    assert "Bearer [REDACTED]" in redacted

    record = logging.LogRecord("test", logging.INFO, __file__, 1, "token=%s", ("voice-ticket.secret999",), None)
    SecretRedactingFilter().filter(record)
    assert "secret999" not in record.getMessage()


def test_deprecated_acs_removed_and_no_unsafe_primitives() -> None:
    repo_root = Path(__file__).resolve().parents[4]
    assert not (repo_root / "voice_agent" / "app" / "acs").exists()

    backend_dir = Path(__file__).resolve().parents[1]
    for py_file in backend_dir.rglob("*.py"):
        if ".venv" in py_file.parts or "tests" in py_file.parts:
            continue
        content = py_file.read_text(encoding="utf-8")
        assert "pickle.loads" not in content, f"Unsafe pickle.loads found in {py_file}"
        assert "allowSelfSignedHttps" not in content, f"TLS bypass found in {py_file}"


async def test_entra_redis_credential_provider_extracts_oid_and_token() -> None:
    class _FakeToken:
        def __init__(self, token: str) -> None:
            self.token = token

    class _FakeCredential:
        async def get_token(self, scope: str) -> _FakeToken:
            assert scope == "https://redis.azure.com/.default"
            signed = jwt.encode(
                {"oid": "mi-oid-12345", "sub": "mi-oid-12345"},
                "test-only-hmac-key-of-at-least-32-bytes",
                algorithm="HS256",
            )
            return _FakeToken(signed)

    provider = EntraRedisCredentialProvider(_FakeCredential())
    username, password = await provider.get_credentials_async()
    assert username == "mi-oid-12345"
    assert len(password) > 20


async def test_bootstrap_entitlements_binds_configured_principal_only(tmp_path: Path) -> None:
    db_path = (tmp_path / "boot.db").resolve()
    db = DatabaseManager(
        flight_db_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        hotel_db_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
    )
    payload = json.dumps(
        [
            {
                "tenant_id": "tid-prod-1",
                "object_id": "oid-prod-1",
                "customer_id": "12345",
                "display_name": "Live Operator",
                "role": "customer",
            }
        ]
    )
    count = await apply_bootstrap_entitlements(db, payload)
    assert count == 1
    ent = await db.resolve_entitlement("tid-prod-1", "oid-prod-1")
    assert ent.customer_id == "12345"
    async with db.flight_session_factory() as s:
        flights = (await s.execute(select(Flight).where(Flight.customer_id == "12345", Flight.status == "open"))).scalars().all()
        assert len(flights) == 1
    await db.close()
