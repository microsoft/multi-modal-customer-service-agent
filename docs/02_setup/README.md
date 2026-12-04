# Setup your Environment

## Prerequisites

You need a **Microsoft Foundry / Azure AI Services** resource (`kind: AIServices`, `disableLocalAuth: true` recommended) with the following model deployments (all provisioned automatically by `voice_agent/app/infra/main.bicep`):

1. **`gpt-live-1`** (`OpenAI`, `GlobalStandard`) — full-duplex voice session transport.
2. **`gpt-4.1`** (`OpenAI`, `GlobalStandard`) — Azure OpenAI Responses API domain workers.
3. **`Microsoft-Decision-1.1`** (`Microsoft`, version `1`, `DataZoneStandard` or `GlobalStandard`) — fast single-pass domain routing, urgency scoring, policy gates, and multimodal image triage.
4. **`text-embedding-3-small`** (`OpenAI`, version `1`, `Standard`) — policy knowledge base embeddings (optional offline generation via `scripts/generate_policy_embeddings.py`; deterministic BM25 lexical fallback works out of the box).
5. *(Optional)* **`Microsoft-Decision-1`** (`Microsoft`, version `1`) — supported `type: "decision"` evaluation judge for `azure-ai-evaluation>=1.18.11`.

Grant your developer identity (or the deployed User-Assigned Managed Identity) **Cognitive Services OpenAI User** and **Foundry User** (`Azure AI User`) roles on the resource group.

---

## Setting up Environment Variables

Copy `voice_agent/app/backend/.env.sample` to `voice_agent/app/backend/.env` and configure the explicit dual endpoints:

```bash
# Local development only (blocked automatically in cloud/production runtimes)
AUTH_MODE=dev_local
REQUIRE_SHARED_STATE=false

# Explicit dual Microsoft Foundry / Azure OpenAI endpoints (Entra ID auth via az login / Managed Identity)
AZURE_OPENAI_ENDPOINT="https://YOUR-RESOURCE.openai.azure.com"
AZURE_FOUNDRY_ENDPOINT="https://YOUR-RESOURCE.services.ai.azure.com"
AZURE_OPENAI_API_VERSION=2025-04-01-preview

# Model deployments
AZURE_OPENAI_GPT_LIVE_DEPLOYMENT=gpt-live-1
VOICE_NAME=ash
GPT_LIVE_DELEGATION_MODE=client
AZURE_OPENAI_RESPONSES_DEPLOYMENT=gpt-4.1
MICROSOFT_DECISION_DEPLOYMENT=Microsoft-Decision-1.1
DECISION_ROUTING_THRESHOLD=0.75
AZURE_OPENAI_EMB_DEPLOYMENT=text-embedding-3-small
```

> **Production deployments:** Always use `AUTH_MODE=entra`, configure `ENTRA_TENANT_ID` and `ENTRA_AUDIENCE`, set `REQUIRE_SHARED_STATE=true` with a TLS-enabled `AZURE_REDIS_ENDPOINT`, and populate `principal_entitlements` mapping verified `(tenant_id, object_id)` principals to customer records.

*(Optional)* Regenerate policy embeddings for `text-embedding-3-small`:

```bash
cd voice_agent/app/backend
python scripts/generate_policy_embeddings.py
```

---

## Running Locally

### Prerequisites
- [Node.js 22+](https://nodejs.org/en)
- [Python 3.11+](https://www.python.org/downloads/)
- [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli) (`az login` for Entra ID access to Foundry)

### Start Backend & Frontend

Windows (PowerShell):

```pwsh
cd voice_agent\app
pwsh .\start.ps1
```

Linux / macOS:

```bash
cd voice_agent/app
./start.sh
```

- **Frontend (Vite dev server with same-origin proxy):** `http://127.0.0.1:5173`
- **Backend health check:** `http://127.0.0.1:8765/health`

In `dev_local` mode, two isolated demo personas are seeded automatically:
- **Alice Johnson** (`customer_id: 12345`)
- **Bob Smith** (`customer_id: 67890`)

Use the header persona switcher to verify strict per-principal session and booking isolation.

---

## Running Automated Tests & Builds

```bash
# Backend security, Decision 1.1, GPT-Live, and orchestrator tests
cd voice_agent/app/backend
pip install -r requirements-dev.txt
pytest -v

# Frontend TypeScript & Vite production build
cd ../frontend
npm ci
npm run build

# Bicep compilation check
az bicep build --file ../infra/main.bicep --stdout > /dev/null
```

---

## Deploy to Azure using `azd`

1. Install [Azure Developer CLI (`azd`)](https://aka.ms/azd/install).
2. Configure Entra ID parameters (`ENTRA_TENANT_ID`, `ENTRA_AUDIENCE`, `ENTRA_CLIENT_ID`, `ENTRA_SCOPE`, and `AZURE_REDIS_ENDPOINT`) in your `azd` environment (`azd env set ...`).
3. Deploy:

```bash
cd voice_agent/app
azd up
```

4. *(Brownfield environments)* Run the post-deployment hardening audit script to confirm internal-only ingress, `disableLocalAuth: true`, and least-privilege RBAC:

```pwsh
pwsh ./infra/scripts/verify-hardening.ps1 -ResourceGroup <rg> -CognitiveAccountName <account>
```

---
#### Navigation: [Home](../../README.md) | [Previous Section](../01_architecture/README.md) | [Next Section](../03_observability/README.md)
