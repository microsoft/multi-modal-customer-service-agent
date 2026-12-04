# Real-time Multi-modal & Multi-domain Agentic Solution Accelerator in Azure

## Overview

This repository demonstrates a production-hardened, real-time multi-modal & multi-domain customer service architecture built on **Microsoft Foundry** and **Azure Container Apps**.

Key architectural pillars:
- **Full-Duplex Live Voice (`gpt-live-1`):** Native browser **WebRTC** audio transport paired with a server-attached **Sideband WebSocket** (`/openai/v1/live/sessions/{id}/attach`) for real-time observation, client delegation, and `<= 400`-token commentary/thinking injection—plus an authenticated `/realtime` WebSocket voice fallback.
- **Fast Routing, Policy Gates & Multimodal Triage (`Microsoft-Decision-1.1`):** Single-pass `/providers/microsoft/v1/systemone` evaluation (~128 ms in-cluster latency, 0 output tokens) for dynamic domain `choice` routing driven directly from YAML agent profiles with calibrated abstention thresholds, caller urgency `score` triage, prompt-injection & post-response `noul` safety gates, and decompression-bomb-safe multimodal image classification (`assets`).
- **Responses API Domain Workers & Scoped Tools:** Per-session `FlightTools` and `HotelTools` powered by Azure OpenAI Responses API (`gpt-4.1`) and async SQLAlchemy 2.x, strictly bound to an immutable server-verified `AuthContext`.
- **Production Security & Isolation:** Fail-closed **Microsoft Entra ID** authentication (MSAL PKCE + JWKS RS256 verification), authoritative `(tid, oid) -> customer_id` entitlements, same-origin Node 22 BFF proxy fronting an **internal-only** backend Container App (`external: false`), single-use `Sec-WebSocket-Protocol` WebSocket tickets, JSON-only principal-bound **Azure Managed Redis** session storage (Entra ID auth, TLS 1.2+), and an **out-of-band UI confirmation barrier** executing booking changes in one atomic SQL transaction.
- **Managed Identity & Hardened IaC:** Keyless `DefaultAzureCredential` authentication (`disableLocalAuth: true` on Cognitive Services), resource-scoped RBAC (`Cognitive Services OpenAI User` + `Foundry User` + Redis Data Owner), internal-only Aspire Dashboard, and PII-scrubbed OpenTelemetry observability.

The solution centers on a travel customer service assistant (flights and hotels) that helps authenticated customers check itineraries, answer grounded policy questions, upload boarding passes or room photos, and safely confirm booking modifications.

---

## Live Demo

Recorded end-to-end against a live Azure Container Apps + Microsoft Foundry deployment (`gpt-live-1` WebRTC + Sideband WS, `Microsoft-Decision-1.1`, `gpt-4.1` Responses API, Azure Managed Redis with Entra ID, and Microsoft Entra ID authentication):

![Live end-to-end walkthrough of full-duplex WebRTC voice, Microsoft-Decision-1.1 routing, multimodal boarding pass triage, grounding citations, and out-of-band booking confirmation](media/demo_walkthrough.gif)

### Highlights from the Live Session

| 1. Full-Duplex Voice + Multimodal Triage + Out-of-Band Confirmation Card | 2. Atomic Commit + Verified Action Banner + Grounded Policy Citations |
| :---: | :---: |
| ![Live session showing full-duplex transcript, Decision 1.1 99% confidence at 128ms, boarding pass analysis, and Confirm Flight Change $80 card](media/demo_live_confirm.png) | ![Live session after clicking Confirm showing atomic booking confirmation banner, new ticket number, full grounded reply, and Grounding Files drawer](media/demo_live_verified.png) |

What happens during the walkthrough:
1. **Entra ID Verification:** Unauthenticated requests fail closed (`401`); signing in with Microsoft Entra ID resolves the immutable customer entitlement (`Alice Johnson`, ID `12345`).
2. **Full-Duplex `gpt-live-1` WebRTC + Natural Barge-In:** The caller interrupts naturally (*"Please look up my open flight booking, check the airline carry-on baggage policy, and give me a change quote to move my flight to AA490"*). The voice model immediately responds *"Sure, I'm checking that right now"* while delegating asynchronously over the server-attached Sideband WebSocket.
3. **Single-Pass `Microsoft-Decision-1.1` Routing & Multimodal Triage:** Routes to **Airline Support (Maya)** at **99% confidence in 128 ms** while classifying an uploaded boarding pass PNG as **`boarding_pass`** (**99.4% confidence**, routed to `flight_agent`).
4. **Scoped Responses API Execution & Out-of-Band Atomic Confirmation:** `gpt-4.1` calls `load_user_flight_info`, `search_airline_knowledgebase` (populating **Grounding files**), and `check_change_booking` (creating a `mutation_proposals` row and pushing the **Confirm Flight Change — $80** card). Clicking **Confirm Change ($80)** atomically cancels the old ticket and commits the replacement in one SQL transaction with `Idempotency-Key` protection.

---

## Architecture

![Logical Architecture](media/logical_architecture.png)

---

## Deep Dive

### [Overview of key Azure Services, overall Application Architecture and Codebase](docs/01_architecture/README.md)

Explore the full-duplex `gpt-live-1` WebRTC + Sideband architecture, `Microsoft-Decision-1.1` single-pass routing and policy gates, Entra ID authentication/authorization model, atomic mutation barrier, and versioned policy search.

### [Setup your Environment](docs/02_setup/README.md)

Configure Microsoft Foundry (`gpt-live-1`, `gpt-4.1`, `Microsoft-Decision-1.1`, `text-embedding-3-small`), Azure Managed Redis, and Entra ID, run locally with seeded demo personas (`AUTH_MODE=dev_local`), run the 35-test automated suite (`pytest`), or deploy to Azure with `azd up`.

### [Explore application observability](docs/03_observability/README.md)

Inspect PII-scrubbed OpenTelemetry logs, traces (`decision.evaluate`, `gpt_live.delegation`, `domain_worker.run`, `tool.execute`), and metrics (`gpt_live.session.usage_seconds`) in Aspire Dashboard and Application Insights.

### [Explore this Solution Accelerator with Guided Exercises](docs/04_explore/README.md)

Hands-on exercises covering adding a new YAML-configured domain agent (`car_rental_agent`) with automatic `Microsoft-Decision-1.1` routing and scoped tools, benchmarking calibration on `validation_data_v2.jsonl`, and evaluating agent quality with `azure-ai-evaluation` (`Microsoft-Decision-1` evaluation judge).