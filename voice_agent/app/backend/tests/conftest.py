"""Shared pytest fixtures creating isolated per-test SQLite DBs without touching tracked data files."""

from __future__ import annotations

from pathlib import Path
import sys
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from config import Settings
from db import DatabaseManager
from seed_demo_data import seed_demo_data


@pytest.fixture
def isolated_settings(tmp_path: Path) -> Settings:
    flight_db = (tmp_path / "flight_test.db").resolve()
    hotel_db = (tmp_path / "hotel_test.db").resolve()
    return Settings(
        auth_mode="dev_local",
        require_shared_state=False,
        dev_jwt_secret="test-only-local-secret-value-0123456789abcdef",
        flight_db_url=f"sqlite+aiosqlite:///{flight_db.as_posix()}",
        hotel_db_url=f"sqlite+aiosqlite:///{hotel_db.as_posix()}",
        entitlements_db_url=f"sqlite+aiosqlite:///{flight_db.as_posix()}",
        max_concurrent_sessions_per_user=2,
        proposal_ttl_seconds=120,
        ws_ticket_ttl_seconds=60,
        telemetry_scenario="none",
        is_cloud_runtime=False,
    )


@pytest.fixture
async def seeded_db(isolated_settings: Settings) -> DatabaseManager:
    db = DatabaseManager(
        flight_db_url=isolated_settings.flight_db_url,
        hotel_db_url=isolated_settings.hotel_db_url,
        entitlements_db_url=isolated_settings.entitlements_db_url,
    )
    await seed_demo_data(db)
    yield db
    await db.close()
