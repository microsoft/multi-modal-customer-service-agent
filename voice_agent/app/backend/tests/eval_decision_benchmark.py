"""Calibration & latency benchmark for Microsoft-Decision-1.1 on validation_data_v2.jsonl.

Notes on evaluation models:
- Runtime online routing, policy gating, urgency scoring, and multimodal triage use
  `Microsoft-Decision-1.1` via `/providers/microsoft/v1/systemone`.
- Built-in Azure AI Evaluation SDK (`azure-ai-evaluation>=1.18.11`) evaluators
  (`GroundednessEvaluator`, `ToolCallAccuracyEvaluator`, `TaskAdherenceEvaluator`)
  use `Microsoft-Decision-1` with `model_config={"type": "decision", ...}`.
"""

from __future__ import annotations

import asyncio
import json
import statistics
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from config import Settings
from decision_client import DecisionClient
from utility import build_domain_criteria, load_agent_profiles

VALIDATION_FILE = Path(__file__).resolve().parents[3] / "intent_detection_model" / "validation_data_v2.jsonl"


def build_azure_ai_eval_decision_model_config(settings: Settings) -> dict[str, str]:
    """Return the supported `type: 'decision'` model_config for azure-ai-evaluation>=1.18.11."""
    return {
        "type": "decision",
        "azure_endpoint": settings.azure_foundry_endpoint,
        "azure_deployment": settings.decision_eval_deployment,  # Microsoft-Decision-1
    }


async def run_benchmark(limit: int = 50) -> dict[str, float]:
    settings = Settings.from_env()
    client = DecisionClient(settings)
    domains = build_domain_criteria(load_agent_profiles())
    domains.setdefault(
        "car_rental_agent",
        "Handle car rental bookings, pickup/return modifications, vehicle preferences, and rental policies.",
    )

    records: list[dict[str, str]] = []
    with open(VALIDATION_FILE, "r", encoding="utf-8") as fh:
        for idx, line in enumerate(fh):
            if idx >= limit:
                break
            line = line.strip()
            if line:
                records.append(json.loads(line))

    correct = 0
    abstained = 0
    latencies: list[float] = []

    try:
        for row in records:
            expected = row["intent"]
            if expected == "general_agent":
                expected = "general_or_unclear"
            decision = await client.evaluate_turn(row["conversation"], domains)
            latencies.append(decision.latency_ms)
            if decision.abstained:
                abstained += 1
            if decision.selected_domain == expected:
                correct += 1
    finally:
        await client.close()

    total = max(1, len(records))
    summary = {
        "evaluated": float(len(records)),
        "accuracy": correct / total,
        "abstention_rate": abstained / total,
        "median_latency_ms": statistics.median(latencies) if latencies else 0.0,
        "p95_latency_ms": (
            sorted(latencies)[int(0.95 * (len(latencies) - 1))] if latencies else 0.0
        ),
    }
    print(json.dumps(summary, indent=2))
    return summary


if __name__ == "__main__":
    asyncio.run(run_benchmark())
