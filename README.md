# Real-time Multi-modal & Multi-domain Agentic Solution Accelerator in Azure

## Overview

This repository demonstrates a production-hardened, real-time multi-modal & multi-domain customer service architecture built on **Microsoft Foundry** and **Azure Container Apps**.

Key architectural pillars:
- **Full-Duplex Live Voice (`gpt-live-1`):** Native browser **WebRTC** audio transport paired with a server-attached **Sideband WebSocket** (`/openai/v1/live/sessions/{id}/attach`) for real-time observation, client delegation, and `<= 400`-token commentary/thinking injection—plus an authenticated `/realtime` WebSocket voice fallback.
- **Fast Routing, Policy Gates & Multimodal Triage (`Microsoft-Decision-1.1`):** Single-pass `/providers/microsoft/v1/systemone` evaluation for dynamic domain `choice` routing (driven directly from YAML agent profiles with calibrated abstention thresholds), caller urgency `score` triage, prompt-injection & post-response `noul` safety gates, and decompression-bomb-safe multimodal image classification (`assets`).
- **Responses API Domain Workers & Scoped Tools:** Per-session `FlightTools` and `HotelTools` powered by Azure OpenAI Responses API (`gpt-4.1`) and async SQLAlchemy 2.x, strictly bound to an immutable server-verified `AuthContext`.
- **Production Security & Isolation:** Fail-closed **Microsoft Entra ID** authentication, authoritative `(tid, oid) -> customer_id` entitlements, same-origin BFF proxy fronting an **internal-only** backend Container App (`external: false`), single-use `Sec-WebSocket-Protocol` WebSocket tickets, JSON-only principal-bound Redis session storage, and an **out-of-band UI confirmation barrier** executing booking changes in one atomic SQL transaction.
- **Managed Identity & Hardened IaC:** Keyless `DefaultAzureCredential` authentication (`disableLocalAuth: true` on Cognitive Services), resource-scoped RBAC (`Cognitive Services OpenAI User` + `Foundry User`), internal-only Aspire Dashboard, and PII-scrubbed OpenTelemetry observability.

The solution centers on a travel customer service assistant (flights and hotels) that helps authenticated customers check itineraries, answer grounded policy questions, upload boarding passes or room photos, and safely confirm booking modifications.

## Demo

Watch this video for a demonstration of multi-domain routing and real-time voice assistance:

https://github.com/user-attachments/assets/0b1c711a-efdc-4e69-8048-64f9d409e287

## Deep Dive

### [Overview of key Azure Services, overall Application Architecture and Codebase](docs/01_architecture/README.md)

Explore the full-duplex `gpt-live-1` WebRTC + Sideband architecture, `Microsoft-Decision-1.1` single-pass routing and policy gates, Entra ID authentication/authorization model, atomic mutation barrier, and versioned policy search.

### [Setup your Environment](docs/02_setup/README.md)

Configure Microsoft Foundry (`gpt-live-1`, `gpt-4.1`, `Microsoft-Decision-1.1`, `text-embedding-3-small`), run locally with seeded demo personas (`AUTH_MODE=dev_local`), run the automated test suite (`pytest`), or deploy to Azure with `azd up`.

### [Explore application observability](docs/03_observability/README.md)

Inspect PII-scrubbed OpenTelemetry logs, traces (`decision.evaluate`, `gpt_live.delegation`, `domain_worker.run`, `tool.execute`), and metrics (`gpt_live.session.usage_seconds`) in Aspire Dashboard and Application Insights.

### [Explore this Solution Accelerator with Guided Exercises](docs/04_explore/README.md)

Hands-on exercises covering adding a new YAML-configured domain agent (`car_rental_agent`) with automatic `Microsoft-Decision-1.1` routing and scoped tools, plus evaluating agent quality with `azure-ai-evaluation` (`Microsoft-Decision-1` evaluation judge).