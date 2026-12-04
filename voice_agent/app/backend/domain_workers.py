"""Domain workers powered by Azure OpenAI Responses API with per-session AuthContext-scoped tools."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
from typing import Any, Optional

from opentelemetry import trace

from auth import AuthContext
from config import Settings
from utility import build_safe_instructions, create_async_openai_client

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


@dataclass
class DomainWorkerResult:
    domain: str
    reply_text: str
    tool_facts: str = ""
    grounding_sources: list[dict[str, str]] = field(default_factory=list)
    proposals_created: list[dict[str, Any]] = field(default_factory=list)
    tool_calls_executed: list[str] = field(default_factory=list)


def _extract_response_text(response: Any) -> str:
    output_text = getattr(response, "output_text", None)
    if isinstance(output_text, str) and output_text.strip():
        return output_text.strip()

    parts: list[str] = []
    for item in getattr(response, "output", []) or []:
        item_type = getattr(item, "type", None) or (item.get("type") if isinstance(item, dict) else None)
        if item_type == "message":
            content_list = getattr(item, "content", None) or (item.get("content") if isinstance(item, dict) else [])
            for block in content_list or []:
                text = getattr(block, "text", None) or (block.get("text") if isinstance(block, dict) else None)
                if text:
                    parts.append(str(text))
    return "\n".join(parts).strip()


def _extract_function_calls(response: Any) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for item in getattr(response, "output", []) or []:
        item_type = getattr(item, "type", None) or (item.get("type") if isinstance(item, dict) else None)
        if item_type == "function_call":
            name = getattr(item, "name", None) or (item.get("name") if isinstance(item, dict) else None)
            call_id = getattr(item, "call_id", None) or (item.get("call_id") if isinstance(item, dict) else None)
            raw_args = getattr(item, "arguments", None) or (item.get("arguments") if isinstance(item, dict) else "{}")
            if isinstance(raw_args, str):
                try:
                    parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError:
                    parsed_args = {}
            elif isinstance(raw_args, dict):
                parsed_args = raw_args
            else:
                parsed_args = {}
            if name and call_id:
                calls.append({"name": str(name), "call_id": str(call_id), "arguments": parsed_args})
    return calls


class DomainWorkerRunner:
    """Runs Responses API function-calling loops bound exclusively to a single domain's scoped tools."""

    def __init__(
        self,
        settings: Settings,
        *,
        openai_client: Optional[Any] = None,
        max_tool_rounds: int = 5,
    ) -> None:
        self._settings = settings
        self._openai_client = openai_client
        self._max_tool_rounds = max_tool_rounds

    def _get_client(self) -> Optional[Any]:
        if self._openai_client is not None:
            return self._openai_client
        if not self._settings.azure_openai_endpoint:
            return None
        self._openai_client = create_async_openai_client(self._settings)
        return self._openai_client

    async def run(
        self,
        *,
        domain: str,
        persona: str,
        auth_ctx: AuthContext,
        user_request: str,
        domain_tools: Any,
        extra_context: str = "",
    ) -> DomainWorkerResult:
        """Execute a domain turn via Responses API (or deterministic local tool fallback offline)."""
        instructions = build_safe_instructions(persona, auth_ctx)
        if extra_context:
            instructions = f"{instructions}\n\n[ADDITIONAL_CONTEXT]\n{extra_context}\n[/ADDITIONAL_CONTEXT]"

        client = self._get_client()
        if client is None:
            return await self._run_offline_fallback(domain, user_request, domain_tools)

        tool_defs = domain_tools.tool_definitions()
        tool_facts_parts: list[str] = []
        executed_calls: list[str] = []

        with tracer.start_as_current_span("domain_worker.run") as span:
            span.set_attribute("domain.name", domain)
            span.set_attribute("responses.model", self._settings.responses_deployment)

            response = await client.responses.create(
                model=self._settings.responses_deployment,
                instructions=instructions,
                input=user_request,
                tools=tool_defs,
            )

            for _round in range(self._max_tool_rounds):
                fn_calls = _extract_function_calls(response)
                if not fn_calls:
                    break

                tool_outputs: list[dict[str, str]] = []
                for call in fn_calls:
                    tool_name = call["name"]
                    executed_calls.append(tool_name)
                    with tracer.start_as_current_span("tool.execute") as t_span:
                        t_span.set_attribute("tool.domain", domain)
                        t_span.set_attribute("tool.name", tool_name)
                        output_str = await domain_tools.execute_tool(tool_name, call["arguments"])
                    tool_facts_parts.append(f"{tool_name}: {output_str}")
                    tool_outputs.append(
                        {
                            "type": "function_call_output",
                            "call_id": call["call_id"],
                            "output": output_str,
                        }
                    )

                response = await client.responses.create(
                    model=self._settings.responses_deployment,
                    instructions=instructions,
                    previous_response_id=getattr(response, "id", None),
                    input=tool_outputs,
                    tools=tool_defs,
                )

            final_text = _extract_response_text(response) or "I checked your account details for you."
            span.set_attribute("domain.tool_call_count", len(executed_calls))

        return DomainWorkerResult(
            domain=domain,
            reply_text=final_text,
            tool_facts="\n".join(tool_facts_parts),
            tool_calls_executed=executed_calls,
        )

    async def _run_offline_fallback(
        self,
        domain: str,
        user_request: str,
        domain_tools: Any,
    ) -> DomainWorkerResult:
        """Deterministic offline execution against real scoped tools when no Azure OpenAI endpoint is set."""
        lowered = user_request.lower()
        executed: list[str] = []
        facts: list[str] = []

        if domain == "flight_agent":
            if any(k in lowered for k in ("policy", "baggage", "luggage", "cancel", "pet", "refund")):
                executed.append("search_airline_knowledgebase")
                res = await domain_tools.search_airline_knowledgebase(user_request)
                facts.append(res)
                reply = f"Based on airline policy: {res[:300]}"
            else:
                executed.append("load_user_flight_info")
                res = await domain_tools.load_user_flight_info()
                facts.append(res)
                reply = f"Here are your current open flight details: {res[:300]}"
        elif domain == "hotel_agent":
            if any(k in lowered for k in ("policy", "pet", "check-in", "parking", "breakfast", "cancel")):
                executed.append("search_hotel_knowledgebase")
                res = await domain_tools.search_hotel_knowledgebase(user_request)
                facts.append(res)
                reply = f"Based on hotel policy: {res[:300]}"
            else:
                executed.append("load_user_reservation_info")
                res = await domain_tools.load_user_reservation_info()
                facts.append(res)
                reply = f"Here are your active hotel reservation details: {res[:300]}"
        else:
            reply = "I can help with your flight bookings, hotel reservations, and travel policies. How would you like to proceed?"

        return DomainWorkerResult(
            domain=domain,
            reply_text=reply,
            tool_facts="\n".join(facts),
            tool_calls_executed=executed,
        )
