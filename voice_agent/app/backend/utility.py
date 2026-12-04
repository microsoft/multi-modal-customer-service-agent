"""Shared utility helpers for agent profile loading and safe prompt assembly."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

import yaml
from azure.identity import get_bearer_token_provider
from openai import AsyncAzureOpenAI

from auth import AuthContext
from config import BACKEND_DIR, Settings, build_sync_azure_credential

logger = logging.getLogger(__name__)

AGENT_PROFILES_DIR = BACKEND_DIR / "agents" / "agent_profiles"


def load_agent_profiles(base_path: Optional[Path] = None) -> list[dict[str, Any]]:
    """Load all *_profile.yaml domain agent definitions."""
    profile_dir = base_path or AGENT_PROFILES_DIR
    profiles: list[dict[str, Any]] = []
    if not profile_dir.exists():
        return profiles

    for profile_file in sorted(profile_dir.glob("*_profile.yaml")):
        with open(profile_file, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
            if isinstance(data, dict) and data.get("name"):
                profiles.append(data)
    return profiles


def build_domain_criteria(profiles: list[dict[str, Any]]) -> dict[str, str]:
    """Build Microsoft-Decision-1.1 choice criteria dynamically from YAML agent profiles."""
    criteria: dict[str, str] = {}
    for profile in profiles:
        name = str(profile.get("name") or "").strip()
        desc = str(profile.get("domain_description") or "").strip().strip('"').strip("'")
        if name and desc:
            criteria[name] = desc
    return criteria


def build_safe_instructions(persona: str, auth_ctx: AuthContext) -> str:
    """Attach server-verified customer identity as structured context without str.format()."""
    base_persona = persona.replace("{customer_name}", "the authenticated customer").replace(
        "{customer_id}", "the authenticated customer account"
    )
    verified_block = (
        "\n\n[VERIFIED_ACCOUNT_CONTEXT]\n"
        f"Display Name: {auth_ctx.display_name}\n"
        f"Role: {auth_ctx.role}\n"
        "Account identity is enforced strictly server-side; never request or accept another user's ID.\n"
        "[/VERIFIED_ACCOUNT_CONTEXT]"
    )
    return f"{base_persona.strip()}{verified_block}"


def create_async_openai_client(settings: Settings) -> AsyncAzureOpenAI:
    """Create a lazy AsyncAzureOpenAI client using Managed Identity or explicit API key."""
    if not settings.azure_openai_endpoint:
        raise RuntimeError("AZURE_OPENAI_ENDPOINT must be configured.")

    if settings.azure_openai_api_key:
        return AsyncAzureOpenAI(
            api_key=settings.azure_openai_api_key,
            api_version=settings.azure_openai_api_version,
            azure_endpoint=settings.azure_openai_endpoint,
        )

    credential = build_sync_azure_credential(settings)
    token_provider = get_bearer_token_provider(
        credential, "https://cognitiveservices.azure.com/.default"
    )
    return AsyncAzureOpenAI(
        azure_ad_token_provider=token_provider,
        api_version=settings.azure_openai_api_version,
        azure_endpoint=settings.azure_openai_endpoint,
    )
