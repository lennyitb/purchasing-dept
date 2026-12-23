import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from purchasing import db
from purchasing.app import Settings, create_app

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def conn():
    return db.connect(":memory:")


@pytest.fixture
def alarm_clock():
    return json.loads((ROOT / "data/import/alarm-clock.json").read_text())


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(Settings(db_path=str(tmp_path / "t.db"), auth="open")))
