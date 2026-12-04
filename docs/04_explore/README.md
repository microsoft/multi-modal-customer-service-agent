# Explore this Solution Accelerator with Guided Exercises

## PM / Developer Persona

### Exercise 1: Add a New Domain Agent (`car_rental_agent`)

With **`Microsoft-Decision-1.1`** dynamic routing and **Azure OpenAI Responses API** domain workers, adding a new domain requires **zero model fine-tuning** and **zero hardcoded router prompt edits**.

#### Step 1: Create the Scoped Tool Class (`voice_agent/app/backend/agents/tools/car_rental_plugins.py`)

Follow the exact per-session `AuthContext` + `PolicySearchClient` pattern used by `FlightTools` and `HotelTools`:

```python
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from auth import AuthContext
from db import DatabaseManager
from search import PolicySearchClient

DEFAULT_CAR_POLICY_PATH = Path(__file__).resolve().parents[2] / "data" / "car_rental_policy.json"


class CarRentalTools:
    """Per-session car rental tools bound to an immutable AuthContext."""

    agent_name = "car_rental_agent"

    def __init__(
        self,
        auth_ctx: AuthContext,
        db: DatabaseManager,
        *,
        session_id: str,
        session_epoch: int = 1,
        grounding_callback: Optional[Callable[[list[dict[str, str]]], Awaitable[None]]] = None,
        search_client: Optional[Any] = None,
    ) -> None:
        self._auth_ctx = auth_ctx
        self._db = db
        self._session_id = session_id
        self._session_epoch = session_epoch
        self._grounding_callback = grounding_callback
        self._search_client = search_client or PolicySearchClient(
            DEFAULT_CAR_POLICY_PATH,
            entity_field="company",
        )

    @staticmethod
    def tool_definitions() -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "name": "search_car_rental_knowledgebase",
                "description": "Search car rental policies (age limits, insurance, cancellation rules).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "search_query": {"type": "string", "description": "Policy search query."}
                    },
                    "required": ["search_query"],
                },
            },
            {
                "type": "function",
                "name": "search_cars",
                "description": "Search available rental vehicles for a location and date range.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "location": {"type": "string"},
                        "pickup_date": {"type": "string"},
                        "return_date": {"type": "string"},
                    },
                    "required": ["location", "pickup_date", "return_date"],
                },
            },
        ]

    async def execute_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        safe_args = {k: v for k, v in arguments.items() if k not in {"user_id", "customer_id", "principal_id"}}
        if tool_name == "search_car_rental_knowledgebase":
            return await self.search_car_rental_knowledgebase(**safe_args)
        if tool_name == "search_cars":
            return await self.search_cars(**safe_args)
        return json.dumps({"error": "Unknown car rental tool."})

    async def search_car_rental_knowledgebase(self, search_query: str) -> str:
        sources = await self._search_client.search(search_query, topk=3)
        if self._grounding_callback and sources:
            await self._grounding_callback(sources)
        return "\n\n".join(f"[{s['chunk_id']}] {s['title']}\n{s['chunk']}" for s in sources) or "No matching policies."

    async def search_cars(self, location: str, pickup_date: str, return_date: str) -> str:
        return json.dumps(
            [
                {"class": "Economy", "model": "Compact Sedan", "rate_per_day": 45, "location": location, "pickup": pickup_date, "return": return_date},
                {"class": "SUV", "model": "Midsize SUV", "rate_per_day": 65, "location": location, "pickup": pickup_date, "return": return_date},
            ]
        )
```

#### Step 2: Add the Agent Profile YAML (`voice_agent/app/backend/agents/agent_profiles/car_rental_agent_profile.yaml`)

Notice there are **no `{customer_name}` string-format placeholders** and **no manual router edits**—`utility.build_domain_criteria()` automatically reads `domain_description` at startup and adds `car_rental_agent` to `Microsoft-Decision-1.1`'s `choice` criteria:

```yaml
name: car_rental_agent
display_name: Car Rental Specialist (Sam)
domain_description: Handle rental car searches, vehicle classes, pickup and return modifications, and car rental policies.
default_agent: false
capabilities:
  - search_car_rental_knowledgebase
  - search_cars
persona: |
  You are Sam, a car rental customer service specialist assisting the authenticated customer.
  1. Use `search_cars` to present available rental classes and rates.
  2. Use `search_car_rental_knowledgebase` to answer policy questions strictly from retrieved facts.
  3. Never accept another customer's user ID or claim a booking change is committed without on-screen confirmation.
```

#### Step 3: Register `CarRentalTools` in `LiveSessionOrchestrator._build_session_tools`

In `voice_agent/app/backend/orchestrator.py`, import `CarRentalTools` and register `"car_rental_agent"` inside `_build_session_tools(...)` bound to the session's immutable `AuthContext` and callbacks.

#### Step 4: Verify with `pytest`

Add a focused unit test verifying that `load_agent_profiles()` includes `car_rental_agent`, `build_domain_criteria()` includes its description, and `CarRentalTools` strips any LLM-injected `user_id`/`customer_id` arguments.

---

## DevOps / SRE Persona

### Exercise 1: Benchmark Routing Calibration & Evaluate Agent Quality

#### 1. Online Routing Benchmark (`Microsoft-Decision-1.1`)

Evaluate calibrated routing accuracy, abstention rate, and median/p95 latency on `voice_agent/intent_detection_model/validation_data_v2.jsonl`:

```bash
cd voice_agent/app/backend
python tests/eval_decision_benchmark.py
```

#### 2. Built-in Evaluation Judges (`azure-ai-evaluation>=1.18.11` with `Microsoft-Decision-1`)

Microsoft Foundry's built-in SDK evaluators (`GroundednessEvaluator`, `ToolCallAccuracyEvaluator`, `TaskAdherenceEvaluator`) use **`Microsoft-Decision-1`** (distinct from runtime `Microsoft-Decision-1.1`) via `model_config={"type": "decision", ...}`:

```python
from azure.ai.evaluation import (
    GroundednessEvaluator,
    TaskAdherenceEvaluator,
    ToolCallAccuracyEvaluator,
)
from config import Settings
from tests.eval_decision_benchmark import build_azure_ai_eval_decision_model_config

settings = Settings.from_env()
model_config = build_azure_ai_eval_decision_model_config(settings)
# {"type": "decision", "azure_endpoint": settings.azure_foundry_endpoint, "azure_deployment": "Microsoft-Decision-1"}

groundedness = GroundednessEvaluator(model_config=model_config)
tool_accuracy = ToolCallAccuracyEvaluator(model_config=model_config)
task_adherence = TaskAdherenceEvaluator(model_config=model_config)
```

Deploy `Microsoft-Decision-1` alongside the runtime stack by passing `deployDecisionEvalModel=true` to `voice_agent/app/infra/main.bicep`.

---

## Security / Safety Persona

- **Exercise 1 — End-to-End Isolation Verification:** Run `pytest tests/test_security.py -v` to inspect automated verification of:
  - Fail-closed `401` on unauthenticated HTTP & WebSocket upgrades
  - Authoritative `(tid, oid)` entitlement lookup (`403` on unmapped or ambiguous principals)
  - Query-parameter spoofing immunity and single-use `Sec-WebSocket-Protocol` ticket enforcement
  - Cross-customer tool isolation across all flight and hotel operations
  - Out-of-band UI confirmation barrier + concurrent duplicate confirmation race serialization (exact single commit)
  - Atomic rollback and sanitized error handling
  - Safe rejection of legacy non-JSON / pickled session payloads
- **Exercise 2 — Multimodal & Prompt-Injection Guardrails:** Run `pytest tests/test_decision_client.py tests/test_orchestrator.py -v` to verify decompression-bomb rejection (`>16M` pixels / `>4 MB` / invalid codecs / animated frames), EXIF stripping, `prompt_injection_or_impersonation` gating, and post-response policy checks.
- **Exercise 3 — Brownfield Deployment Audit:** Run `pwsh voice_agent/app/infra/scripts/verify-hardening.ps1 -ResourceGroup <rg> -CognitiveAccountName <account>` against an Azure deployment to verify internal-only backend/Aspire ingress, `disableLocalAuth: true`, and least-privilege RBAC.

---
#### Navigation: [Home](../../README.md) | [Previous Section](../03_observability/README.md)
