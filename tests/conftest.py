"""Run the integration in a real Home Assistant core against a fake API."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import json
import logging
from pathlib import Path
import sys
import tempfile
import types
from unittest.mock import patch

import pytest

# The package sits at the root of the repository. Link it into a custom_components
# folder, as installed: Home Assistant goes by that path to tell a custom
# integration from its own code when it reports deprecated calls.
_config_dir = tempfile.TemporaryDirectory()
_folder = Path(_config_dir.name) / "custom_components"
_folder.mkdir()
(_folder / "apsystems_openapi").symlink_to(
    Path(__file__).resolve().parent.parent / "apsystems_openapi"
)
_custom_components = types.ModuleType("custom_components")
_custom_components.__path__ = [str(_folder)]
sys.modules["custom_components"] = _custom_components

from homeassistant.util import dt as dt_util  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    async_fire_time_changed,
)

import custom_components.apsystems_openapi as integration  # noqa: E402

DOMAIN = "apsystems_openapi"


def balanced_day(kwh: float = 5.0) -> dict:
    """A complete, flat /storage/period day whose six terms balance."""
    today = {"charge": kwh, "discharge": kwh, "produced": 10.0, "consumed": 10.0,
             "imported": 1.0, "exported": 1.0}
    return {
        "time": [f"{m // 60:02d}:{m % 60:02d}" for m in range(0, 1440, 5)],
        "power": {k: [v / 24 * 1000] * 288 for k, v in today.items()},
        "energy": {k: [v / 288] * 288 for k, v in today.items()},
        "today": today,
    }


class FakeAPI:
    """Stands in for the aiohttp session. Records every request sent."""

    def __init__(self):
        self.sent: list[tuple[str, str | None]] = []
        self.down: set[str] = set()       # kinds that fail to connect; "all" for every one
        self.limit_code: int | None = None
        self.hourly = [0.0] * 24
        self.today_kwh = "0"

    @property
    def count(self) -> Counter:
        return Counter(kind for kind, _ in self.sent)

    def get(self, url, headers=None, params=None):
        for part, kind in (
            ("/systems/inverters/", "inverters"), ("/storage/latest/", "latest"),
            ("/storage/period/", "period"), ("/systems/summary/", "summary"),
            ("/inverter/batch/", "batch"), ("/inverter/energy/", "inverter_energy"),
            ("/systems/energy/", "hourly"),
        ):
            if part in url:
                break
        self.sent.append((kind, (params or {}).get("date_range")))
        if self.down & {kind, "all"}:
            raise OSError("no route to host")
        if self.limit_code:
            return _Response({"code": self.limit_code, "data": None})
        return _Response({"code": 0, "data": {
            "inverters": [{"eid": "E1", "type": 2, "inverter": [{"uid": "U1", "type": "DS3"}]}],
            "latest": {"soc": "55", "mode": "3", "time": "10:00", "charge": "0", "discharge": "9"},
            "period": balanced_day(),
            "summary": {"today": self.today_kwh, "month": "1", "year": "1", "lifetime": "100"},
            "batch": {},
            "inverter_energy": {},
            "hourly": self.hourly,
        }[kind]})


class _Response:
    status = 200

    def __init__(self, body):
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self):
        return json.dumps(self._body)

    def raise_for_status(self):
        pass


@pytest.fixture(scope="session", autouse=True)
def mock_bluetooth_adapters():
    """Replace the plugin's Bluetooth fixture: unused here, and it breaks
    whenever the installed habluetooth is newer than the plugin expects."""
    yield


@pytest.fixture(autouse=True)
def _environment(recorder_mock, enable_custom_integrations):
    """The recorder has to be set up before hass."""
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)


@pytest.fixture
def api(tmp_path):
    fake = FakeAPI()
    with (
        patch.object(integration, "async_get_clientsession", return_value=fake),
        patch.object(integration, "ARCHIVE_DIR", str(tmp_path)),
    ):
        yield fake


@pytest.fixture
def start(hass, api, freezer):
    """Set the integration up at a given UTC time, in Paris."""
    async def _start(when: str, **options) -> MockConfigEntry:
        await hass.config.async_set_time_zone("Europe/Paris")
        hass.config.latitude, hass.config.longitude = 48.85, 2.35
        freezer.move_to(when)
        entry = MockConfigEntry(domain=DOMAIN, data={
            "app_id": "id", "app_secret": "secret", "sid": "S1", **options,
        })
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return entry
    return _start


@pytest.fixture
def go_to(hass, freezer):
    """Move the clock to a UTC time and run whatever is due."""
    async def _go_to(when: str | datetime) -> None:
        freezer.move_to(when)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)
    return _go_to
