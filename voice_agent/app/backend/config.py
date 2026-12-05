"""Centralized runtime configuration and security invariants for the voice agent backend."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional

from azure.core.credentials import TokenCredential
from azure.core.credentials_async import AsyncTokenCredential
from azure.identity import (
    AzureCliCredential,
    AzureDeveloperCliCredential,
    ChainedTokenCredential,
    EnvironmentCredential,
    ManagedIdentityCredential,
)
from azure.identity.aio import (
    AzureCliCredential as AsyncAzureCliCredential,
    AzureDeveloperCliCredential as AsyncAzureDeveloperCliCredential,
    ChainedTokenCredential as AsyncChainedTokenCredential,
    EnvironmentCredential as AsyncEnvironmentCredential,
    ManagedIdentityCredential as AsyncManagedIdentityCredential,
)

BACKEND_DIR = Path(__file__).resolve().parent
DATA_DIR = BACKEND_DIR / "data"

CLOUD_RUNTIME_ENV_VARS = (
    "CONTAINER_APP_NAME",
    "WEBSITE_SITE_NAME",
    "KUBERNETES_SERVICE_HOST",
)

PLACEHOLDER_CLIENT_IDS = {
    "",
    "azure-managed-identity-client-id",
    "YOUR_MANAGED_IDENTITY_CLIENT_ID",
}


def _parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: Optional[str], default: int) -> int:
    if value is None or value.strip() == "":
        return default
    return int(value.strip())


def _parse_float(value: Optional[str], default: float) -> float:
    if value is None or value.strip() == "":
        return default
    return float(value.strip())


def _parse_csv(value: Optional[str], default: tuple[str, ...]) -> tuple[str, ...]:
    if value is None or value.strip() == "":
        return default
    items = tuple(item.strip().rstrip("/") for item in value.split(",") if item.strip())
    return items or default


def is_cloud_or_production_env(env: Mapping[str, str]) -> bool:
    """Return True if any cloud hosting or production environment indicator is set."""
    for var in CLOUD_RUNTIME_ENV_VARS:
        if (env.get(var) or "").strip():
            return True
    env_name = (env.get("ENVIRONMENT") or env.get("APP_ENV") or "").strip().lower()
    return env_name in {"production", "prod"}


def _default_sqlite_url(filename: str) -> str:
    db_path = (DATA_DIR / filename).resolve()
    return f"sqlite+aiosqlite:///{db_path.as_posix()}"


@dataclass(frozen=True)
class Settings:
    # Auth & security
    auth_mode: str = "entra"
    entra_tenant_id: str = ""
    entra_audience: str = ""
    entra_issuer: str = ""
    entra_jwks_url: str = ""
    trust_easy_auth_headers: bool = False
    bootstrap_entitlements_json: str = ""
    dev_jwt_secret: str = field(default_factory=lambda: secrets.token_urlsafe(48))
    ws_ticket_ttl_seconds: int = 60
    allowed_origins: tuple[str, ...] = (
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    )
    max_concurrent_sessions_per_user: int = 2
    max_request_body_bytes: int = 6 * 1024 * 1024
    max_json_body_bytes: int = 256 * 1024

    # Session & shared state
    session_ttl_seconds: int = 1800
    idle_timeout_seconds: int = 180
    max_session_duration_seconds: int = 900
    proposal_ttl_seconds: int = 120
    require_shared_state: bool = True
    redis_host: str = ""
    redis_port: int = 6380
    redis_password: str = ""
    redis_ssl: bool = True
    redis_use_entra: bool = False
    redis_username: str = ""

    # Databases
    flight_db_url: str = field(default_factory=lambda: _default_sqlite_url("flight_db.db"))
    hotel_db_url: str = field(default_factory=lambda: _default_sqlite_url("hotel.db"))
    entitlements_db_url: str = field(default_factory=lambda: _default_sqlite_url("flight_db.db"))

    # Explicit dual Azure AI endpoints (never rewrite hostnames implicitly)
    azure_openai_endpoint: str = ""
    azure_foundry_endpoint: str = ""
    azure_openai_api_key: str = ""
    azure_foundry_api_key: str = ""
    azure_openai_api_version: str = "2025-04-01-preview"
    azure_managed_identity_client_id: Optional[str] = None

    # Model deployments
    gpt_live_deployment: str = "gpt-live-1"
    gpt_live_voice: str = "ash"
    gpt_live_delegation_mode: str = "client"
    responses_deployment: str = "gpt-6.2-sol"
    decision_deployment: str = "Microsoft-Decision-1.1"
    decision_routing_threshold: float = 0.75
    decision_eval_deployment: str = "Microsoft-Decision-1"
    embedding_deployment: str = "text-embedding-3-small"
    embedding_endpoint: str = ""
    embedding_api_key: str = ""

    # Observability
    telemetry_scenario: str = "console"
    applicationinsights_connection_string: str = ""
    aspire_dashboard_endpoint: str = ""
    service_name: str = "voice-agent-backend"

    # Server
    host: str = "0.0.0.0"
    port: int = 8765
    is_cloud_runtime: bool = False

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Settings":
        source = os.environ if env is None else env
        cloud_runtime = is_cloud_or_production_env(source)
        auth_mode = (source.get("AUTH_MODE") or "entra").strip().lower()
        if auth_mode not in {"entra", "dev_local"}:
            raise ValueError(f"Unsupported AUTH_MODE: {auth_mode!r}. Expected 'entra' or 'dev_local'.")

        raw_client_id = (source.get("AZURE_MANAGED_IDENTITY_CLIENT_ID") or "").strip()
        managed_identity_client_id = None if raw_client_id in PLACEHOLDER_CLIENT_IDS else raw_client_id

        app_db_url = (source.get("APP_DB_URL") or "").strip()
        flight_db_url = (source.get("FLIGHT_DB_URL") or app_db_url or _default_sqlite_url("flight_db.db")).strip()
        hotel_db_url = (source.get("HOTEL_DB_URL") or app_db_url or _default_sqlite_url("hotel.db")).strip()
        entitlements_db_url = (source.get("ENTITLEMENTS_DB_URL") or app_db_url or flight_db_url).strip()

        default_require_shared = cloud_runtime or (auth_mode != "dev_local")
        require_shared_state = _parse_bool(source.get("REQUIRE_SHARED_STATE"), default=default_require_shared)
        if cloud_runtime:
            # In cloud/production runtimes, shared state cannot be silently downgraded to process memory.
            require_shared_state = True

        openai_endpoint = (source.get("AZURE_OPENAI_ENDPOINT") or "").strip().rstrip("/")
        foundry_endpoint = (source.get("AZURE_FOUNDRY_ENDPOINT") or "").strip().rstrip("/")
        embedding_endpoint = (source.get("AZURE_OPENAI_EMB_ENDPOINT") or openai_endpoint).strip().rstrip("/")

        tenant_id = (source.get("ENTRA_TENANT_ID") or source.get("AZURE_TENANT_ID") or "").strip()
        audience = (source.get("ENTRA_AUDIENCE") or source.get("ENTRA_CLIENT_ID") or "").strip()
        issuer = (source.get("ENTRA_ISSUER") or "").strip()
        if not issuer and tenant_id:
            issuer = f"https://login.microsoftonline.com/{tenant_id}/v2.0"
        jwks_url = (source.get("ENTRA_JWKS_URL") or "").strip()
        if not jwks_url and tenant_id:
            jwks_url = f"https://login.microsoftonline.com/{tenant_id}/discovery/v2.0/keys"

        dev_secret = (source.get("DEV_JWT_SECRET") or "").strip() or secrets.token_urlsafe(48)

        delegation_mode = (source.get("GPT_LIVE_DELEGATION_MODE") or "client").strip().lower()
        if delegation_mode not in {"client", "responses"}:
            raise ValueError(f"Unsupported GPT_LIVE_DELEGATION_MODE: {delegation_mode!r}")

        settings = cls(
            auth_mode=auth_mode,
            entra_tenant_id=tenant_id,
            entra_audience=audience,
            entra_issuer=issuer,
            entra_jwks_url=jwks_url,
            trust_easy_auth_headers=_parse_bool(source.get("TRUST_EASY_AUTH_HEADERS"), default=False),
            bootstrap_entitlements_json=(source.get("BOOTSTRAP_ENTITLEMENTS") or "").strip(),
            dev_jwt_secret=dev_secret,
            ws_ticket_ttl_seconds=_parse_int(source.get("WS_TICKET_TTL_SECONDS"), 60),
            allowed_origins=_parse_csv(
                source.get("ALLOWED_ORIGINS"),
                (
                    "http://localhost:5173",
                    "http://127.0.0.1:5173",
                    "http://localhost:3000",
                    "http://127.0.0.1:3000",
                ),
            ),
            max_concurrent_sessions_per_user=_parse_int(source.get("MAX_CONCURRENT_SESSIONS_PER_USER"), 2),
            max_request_body_bytes=_parse_int(source.get("MAX_REQUEST_BODY_BYTES"), 6 * 1024 * 1024),
            max_json_body_bytes=_parse_int(source.get("MAX_JSON_BODY_BYTES"), 256 * 1024),
            session_ttl_seconds=_parse_int(source.get("SESSION_TTL_SECONDS"), 1800),
            idle_timeout_seconds=_parse_int(source.get("IDLE_TIMEOUT_SECONDS"), 180),
            max_session_duration_seconds=_parse_int(source.get("MAX_SESSION_DURATION_SECONDS"), 900),
            proposal_ttl_seconds=_parse_int(source.get("PROPOSAL_TTL_SECONDS"), 120),
            require_shared_state=require_shared_state,
            redis_host=(source.get("AZURE_REDIS_ENDPOINT") or source.get("REDIS_HOST") or "").strip(),
            redis_port=_parse_int(source.get("REDIS_PORT"), 6380),
            redis_password=(source.get("AZURE_REDIS_KEY") or source.get("REDIS_PASSWORD") or "").strip(),
            redis_ssl=_parse_bool(source.get("REDIS_SSL"), default=True),
            redis_use_entra=_parse_bool(source.get("REDIS_USE_ENTRA"), default=False),
            redis_username=(source.get("REDIS_USERNAME") or "").strip(),
            flight_db_url=flight_db_url,
            hotel_db_url=hotel_db_url,
            entitlements_db_url=entitlements_db_url,
            azure_openai_endpoint=openai_endpoint,
            azure_foundry_endpoint=foundry_endpoint,
            azure_openai_api_key=(source.get("AZURE_OPENAI_API_KEY") or "").strip(),
            azure_foundry_api_key=(source.get("AZURE_FOUNDRY_API_KEY") or "").strip(),
            azure_openai_api_version=(source.get("AZURE_OPENAI_API_VERSION") or "2025-04-01-preview").strip(),
            azure_managed_identity_client_id=managed_identity_client_id,
            gpt_live_deployment=(
                source.get("AZURE_OPENAI_GPT_LIVE_DEPLOYMENT")
                or source.get("AZURE_OPENAI_REALTIME_DEPLOYMENT_NAME")
                or "gpt-live-1"
            ).strip(),
            gpt_live_voice=(source.get("VOICE_NAME") or "ash").strip(),
            gpt_live_delegation_mode=delegation_mode,
            responses_deployment=(
                source.get("AZURE_OPENAI_RESPONSES_DEPLOYMENT")
                or source.get("AZURE_OPENAI_CHAT_DEPLOYMENT")
                or source.get("AZURE_OPENAI_4O_MINI_DEPLOYMENT")
                or "gpt-6.2-sol"
            ).strip(),
            decision_deployment=(source.get("MICROSOFT_DECISION_DEPLOYMENT") or "Microsoft-Decision-1.1").strip(),
            decision_routing_threshold=_parse_float(source.get("DECISION_ROUTING_THRESHOLD"), 0.75),
            decision_eval_deployment=(
                source.get("MICROSOFT_DECISION_EVAL_DEPLOYMENT") or "Microsoft-Decision-1"
            ).strip(),
            embedding_deployment=(source.get("AZURE_OPENAI_EMB_DEPLOYMENT") or "text-embedding-3-small").strip(),
            embedding_endpoint=embedding_endpoint,
            embedding_api_key=(
                source.get("AZURE_OPENAI_EMB_API_KEY") or source.get("AZURE_OPENAI_API_KEY") or ""
            ).strip(),
            telemetry_scenario=(source.get("TELEMETRY_SCENARIO") or "console").strip(),
            applicationinsights_connection_string=(
                source.get("APPLICATIONINSIGHTS_CONNECTION_STRING") or ""
            ).strip(),
            aspire_dashboard_endpoint=(source.get("ASPIRE_DASHBOARD_ENDPOINT") or "").strip(),
            service_name=(source.get("SERVICE_NAME") or "voice-agent-backend").strip(),
            host=(source.get("HOST") or "0.0.0.0").strip(),
            port=_parse_int(source.get("PORT"), 8765),
            is_cloud_runtime=cloud_runtime,
        )
        settings.validate_runtime_security()
        return settings

    def validate_runtime_security(self) -> None:
        if self.auth_mode == "dev_local" and self.is_cloud_runtime:
            raise RuntimeError(
                "AUTH_MODE=dev_local is forbidden when cloud/production runtime environment variables are present."
            )
        if self.ws_ticket_ttl_seconds <= 0 or self.ws_ticket_ttl_seconds > 300:
            raise ValueError("WS_TICKET_TTL_SECONDS must be between 1 and 300 seconds.")
        if self.max_concurrent_sessions_per_user < 1:
            raise ValueError("MAX_CONCURRENT_SESSIONS_PER_USER must be >= 1.")


def build_sync_azure_credential(settings: Settings) -> TokenCredential:
    if settings.azure_managed_identity_client_id:
        return ManagedIdentityCredential(client_id=settings.azure_managed_identity_client_id)
    if settings.is_cloud_runtime:
        return ManagedIdentityCredential()
    return ChainedTokenCredential(
        EnvironmentCredential(),
        AzureCliCredential(),
        AzureDeveloperCliCredential(),
    )


def build_async_azure_credential(settings: Settings) -> AsyncTokenCredential:
    if settings.azure_managed_identity_client_id:
        return AsyncManagedIdentityCredential(client_id=settings.azure_managed_identity_client_id)
    if settings.is_cloud_runtime:
        return AsyncManagedIdentityCredential()
    return AsyncChainedTokenCredential(
        AsyncEnvironmentCredential(),
        AsyncAzureCliCredential(),
        AsyncAzureDeveloperCliCredential(),
    )
