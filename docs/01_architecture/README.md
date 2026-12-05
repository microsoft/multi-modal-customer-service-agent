# Real-Time Multi-Modal & Multi-Domain Customer Service Architecture

This architecture delivers low-latency, full-duplex web voice and multimodal customer service powered by **Microsoft Foundry (`gpt-live-1` & `Microsoft-Decision-1.1`)**, **Azure OpenAI Responses API**, **Microsoft Entra ID**, and **Azure Container Apps**.

---

## 1. High-Level Architecture Overview

![Logical architecture](../../media/logical_architecture.png)

| Component | Role | Key Technologies & Patterns |
|---|---|---|
| **Web Experience & BFF** | Captures full-duplex microphone audio over WebRTC, renders live transcripts, multimodal image uploads, grounding citations, and out-of-band Confirm cards. | React 18 + Vite SPA, `useGptLiveWebRTC` (`RTCPeerConnection` + `oai-events` DataChannel), Node 22 same-origin BFF (`server.cjs`) serving `/config.json` and reverse-proxying `/api/*` and `/realtime` to internal backend |
| **Live Voice Plane (`gpt-live-1`)** | Handles full-duplex conversational audio with natural barge-in while delegating account lookups and policy/booking reasoning to the backend. | `POST /openai/v1/live/sessions` (WebRTC SDP exchange) + server-attached Sideband WS (`/attach`), plus authenticated `/realtime` WS fallback (`session.start` -> `session.started`) |
| **Decision & Policy Gate Plane (`Microsoft-Decision-1.1`)** | Performs single-pass routing, urgency triage, safety/policy gates, and multimodal image classification with calibrated probabilities and zero output tokens. | `${AZURE_FOUNDRY_ENDPOINT}/providers/microsoft/v1/systemone` (`choice`, `score`, `noul`, `assets`) within a 32,768-token context budget |
| **Domain Workers & Scoped Tools** | Executes flight and hotel queries, policy search, and mutation proposals strictly for the authenticated customer. | Azure OpenAI Responses API (`gpt-6.2-sol`), per-session `FlightTools`/`HotelTools`, async SQLAlchemy 2.x, versioned `PolicySearchClient` with BM25 fallback |
| **Session & State Store** | Stores principal-bound JSON sessions, Foundry lifecycle leases, concurrency slots, and single-use WebSocket tickets. | Pydantic v2 JSON over TLS Redis (`REQUIRE_SHARED_STATE=true` in production; locked local memory in dev/tests) |

---

## 2. Security, Identity & Authorization Model

1. **Fail-Closed Entra ID Authentication (`auth.py`, `config.py`):**
   - Defaults to `AUTH_MODE=entra`: validates Microsoft Entra ID `Bearer` JWTs against tenant JWKS (`RS256`/`RS384`/`RS512`, `iss`, `aud`, `exp`, `nbf`).
   - Supports Container Apps EasyAuth (`X-MS-CLIENT-PRINCIPAL`) **only** when `TRUST_EASY_AUTH_HEADERS=true`.
   - Local development mode (`AUTH_MODE=dev_local` with `POST /api/dev/token`) is hard-blocked at startup whenever cloud/production runtime env vars (`CONTAINER_APP_NAME`, `WEBSITE_SITE_NAME`, `KUBERNETES_SERVICE_HOST`, `ENVIRONMENT=production`) are present.
2. **Authoritative `(tid, oid)` Entitlement Mapping (`db.py`):**
   - Maps verified `(tenant_id, object_id)` claims against the server-owned `principal_entitlements` table to construct an immutable `AuthContext(principal_id, tenant_id, object_id, customer_id, display_name, role)`.
   - Unmapped or ambiguous entitlements fail closed with `403 Forbidden`. Query parameters and client payloads (`customer_id`, `customer_name`, `session_state_key`) are never trusted.
3. **Same-Origin BFF & Single-Use Subprotocol WS Tickets (`frontend/server.cjs`, `auth.py`):**
   - The backend Container App runs with **internal-only ingress (`external: false`)** behind the frontend BFF proxy.
   - WebSockets (`/api/live/sessions/{id}/events` and `/realtime`) authenticate via single-use, 60-second TTL cryptographic tickets passed in `Sec-WebSocket-Protocol: voice-ticket.<ticket>`, consumed atomically (`GETDEL`) and redacted from logs.
4. **Out-of-Band Mutation Approval & Single-DB Atomic Serialization (`db.py`, `flight_plugins.py`, `hotel_plugins.py`):**
   - `check_change_booking` / `check_change_reservation` verifies `customer_id == auth_ctx.customer_id` and writes a `PROPOSED` row into `mutation_proposals` (bound to principal, session, epoch, `snapshot_rev`, canonical operation hash, resource version, fee, and 120s TTL) while pushing a Confirmation Card to the UI.
   - Voice transcripts alone never execute writes. `Microsoft-Decision-1.1`'s `explicit_mutation_confirmation` acts purely as a UX signal to highlight the Confirm card.
   - Only `POST /api/live/sessions/{id}/actions/{proposal_id}/confirm` (requiring an `Idempotency-Key`) atomically claims the proposal (`status='CONSUMED'`, `rowcount == 1`), cancels the old booking (`WHERE id=:rid AND customer_id=:cid`, `rowcount == 1`), and inserts the replacement booking inside **one atomic SQL transaction**.

---

## 3. Full-Duplex `gpt-live-1` Orchestration (`gpt_live_client.py`, `orchestrator.py`)

- **Immutable Startup Config:** Because `model`, `instructions`, and `audio.output.voice` are fixed at `session.start`, startup instructions are concise and domain-neutral. Domain context and results flow via `session.thinking.append` and `session.commentary.append(delegation_id=...)`, strictly capped at `<= 400` tokens with PII/secret scrubbing.
- **Session Lifecycle State Machine (`CREATING -> ATTACHING -> READY -> CLOSING -> CLOSED`):**
  - `foundry_session_id`, `lease_owner`, `idle_expires_at` (180s), and `hard_expires_at` (900s) are persisted in `SessionStore` *before* returning the SDP answer.
  - Failed `/attach` handshakes trigger immediate compensating `session.close`.
  - `SessionLifecycleReconciler` periodically closes expired or orphaned Foundry sessions across replica restarts.
- **Isolated Speaker Timelines & Supersession:**
  - `user_timeline` (`session.input_transcript.delta`) and `assistant_timeline` (`session.output_transcript.delta`) are stored separately so assistant output never enters user instruction state.
  - Late input transcript deltas advance `snapshot_rev`, invalidating stale unapproved `PROPOSED` mutations without touching committed records, and a delegation coordinator suppresses stale commentary from superseded turns.
- **Usage Tracking:** `GptLiveUsageTracker` records running cumulative `usage.seconds` from `session.usage.updated` / `session.closed` without summing snapshots.

---

## 4. `Microsoft-Decision-1.1` & Versioned Multimodal Search (`decision_client.py`, `image_validator.py`, `search.py`)

- **Single-Pass Turn Evaluation (`evaluate_turn`):** Combines dynamic YAML-driven `choice` domain routing (abstained below `DECISION_ROUTING_THRESHOLD=0.75`), caller urgency `score`, `prompt_injection_or_impersonation` `noul` gate, and optional `explicit_mutation_confirmation` `noul` UX cue.
- **Post-Response Policy Check (`evaluate_post_response`):** Guards against unauthorized refund promises or ungrounded claims before injecting commentary into voice output.
- **Decompression-Bomb-Safe Multimodal Upload (`image_validator.py`, `evaluate_image`):** Enforces `<= 4 MB` raw/base64 size, strict single-frame PNG/JPEG/WEBP magic bytes, `16,000,000` max pixels, EXIF stripping, and `<= 1536px` resizing before sending `assets` (`image:upload.<ext>`) to `Microsoft-Decision-1.1`.
- **Versioned Policy Search (`search.py`):** Tracks `{ embedding_model, dimensions, content_sha256 }` on policy JSON indices to prevent cross-model cosine similarity errors (e.g., comparing `text-embedding-3-small` against legacy `ada-002` vectors), supporting single-flight re-embedding and deterministic BM25 fallback while returning structured `{ chunk_id, title, chunk }` citations for `<GroundingFiles />`.

---

## 5. Key Codebase Map

| Path | Purpose |
|---|---|
| `voice_agent/app/backend/config.py` | Explicit dual endpoints (`AZURE_OPENAI_ENDPOINT`, `AZURE_FOUNDRY_ENDPOINT`), auth/cloud guards |
| `voice_agent/app/backend/auth.py` | Entra ID JWKS validation, EasyAuth gate, `(tid, oid)` `AuthContext`, subprotocol WS tickets |
| `voice_agent/app/backend/db.py` | Async SQLAlchemy 2.x models, `principal_entitlements`, atomic `mutation_proposals` engine |
| `voice_agent/app/backend/session_store.py` | Pydantic v2 JSON Redis/memory store, ownership checks, concurrency slots, ticket `GETDEL` |
| `voice_agent/app/backend/decision_client.py` | `Microsoft-Decision-1.1` SystemOne async client (`choice`, `score`, `noul`, `assets`) |
| `voice_agent/app/backend/image_validator.py` | Safe image validation, EXIF stripping, and resizing |
| `voice_agent/app/backend/search.py` | Versioned policy search with BM25 fallback and structured grounding citations |
| `voice_agent/app/backend/gpt_live_client.py` | `gpt-live-1` WebRTC, Sideband WS, WS fallback, usage tracker, and lifecycle reconciler |
| `voice_agent/app/backend/domain_workers.py` | Azure OpenAI Responses API function-calling runner |
| `voice_agent/app/backend/orchestrator.py` | Full-duplex session orchestrator with isolated timelines and supersession handling |
| `voice_agent/app/backend/telemetry.py` | Consolidated OpenTelemetry exporter setup with PII/secret redaction |
| `voice_agent/app/frontend/server.cjs` | Node 22 same-origin BFF proxy + `/config.json` |
| `voice_agent/app/frontend/src/hooks/useGptLiveWebRTC.tsx` | Browser WebRTC + `oai-events` DataChannel + authenticated control WS hook |
| `voice_agent/app/infra/` | Hardened Bicep modules (`disableLocalAuth: true`, internal backend/Aspire, Managed Identity RBAC) |

---
#### Navigation: [Home](../../README.md) | [Previous Section](../../README.md) | [Next Section](../02_setup/README.md) 
