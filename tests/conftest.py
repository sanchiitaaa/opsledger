"""Shared pytest fixtures using a temporary SQLite database and fixed LEDGER_DATE."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.db import Database
from backend.gateway import PaymentGateway
from backend.main import create_app
from backend.refund_service import RefundService
from backend.seed import seed_database

FIXED_LEDGER_DATE = date(2026, 12, 30)


@pytest.fixture()
def fixed_date() -> date:
    return FIXED_LEDGER_DATE


@pytest.fixture()
def temp_db_path(tmp_path: Path) -> Path:
    return tmp_path / "opsledger_test.db"


@pytest.fixture()
def temp_settings(temp_db_path: Path, fixed_date: date) -> Settings:
    return Settings(
        gemini_api_key="",
        gemini_model="",
        database_url=f"sqlite:///{temp_db_path}",
        db_path=temp_db_path,
        ledger_date_override=fixed_date,
    )


@pytest.fixture()
def db(temp_db_path: Path, fixed_date: date) -> Database:
    database = Database(temp_db_path)
    database.initialize()
    seed_database(database, ledger_date=fixed_date, force=False)
    return database


@pytest.fixture()
def gateway(db: Database) -> PaymentGateway:
    return PaymentGateway(db)


@pytest.fixture()
def refund_service(db: Database, gateway: PaymentGateway, fixed_date: date) -> RefundService:
    return RefundService(db=db, gateway=gateway, ledger_date_override=fixed_date)


@pytest.fixture()
def client(temp_settings: Settings) -> Iterator[TestClient]:
    app = create_app(temp_settings)
    with TestClient(app) as test_client:
        yield test_client
