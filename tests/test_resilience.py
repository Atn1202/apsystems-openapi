"""The integration keeps going through API outages, limits and reloads.

Times are UTC in November (Paris = UTC+1), so the 00:30 fetch is at 23:30, and
in July (UTC+2) for the solar tests that need a long day.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
import pytest

import custom_components.apsystems_openapi as integration
from custom_components.apsystems_openapi import storage_archive

SOC = "sensor.battery_state_of_charge"
CHARGED = "sensor.battery_charged_yesterday"
TODAY = "sensor.apsystems_s1_today_energy"
CALLS = "sensor.apsystems_s1_api_calls_this_month"


def archived() -> list[str]:
    return storage_archive.list_period_dates(integration.ARCHIVE_DIR, "E1", "minutely")


# ── Startup ──────────────────────────────────────────────────────────────────

async def test_restart_with_api_down_keeps_battery_sensors(hass, api, start, go_to):
    entry = await start("2026-11-10T09:00:00Z", poll_pv=False, poll_storage_hourly=True)
    api.down = {"all"}
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(SOC)

    api.down = set()
    await go_to("2026-11-10T10:05:01Z")
    assert hass.states.get(SOC).state == "55.0"


async def test_first_start_with_api_down_is_retried(hass, api, start, go_to):
    api.down = {"all"}
    entry = await start("2026-11-10T09:00:00Z", poll_pv=False)
    assert entry.state is ConfigEntryState.SETUP_RETRY

    api.down = set()
    await go_to("2026-11-10T09:05:00Z")
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(SOC)


# ── The 00:30 fetch ──────────────────────────────────────────────────────────

async def test_failed_night_is_retried_an_hour_later(hass, api, start, go_to):
    await start("2026-11-10T20:00:00Z", poll_pv=False)
    api.down = {"period"}
    await go_to("2026-11-10T23:30:01Z")
    assert archived() == []

    api.down = set()
    api.sent.clear()
    await go_to("2026-11-11T00:31:00Z")
    assert archived() == ["2026-11-10"]
    assert api.sent == [("period", "2026-11-10")]  # the SoC had come in already

    api.sent.clear()
    for hour in range(2, 23):
        await go_to(f"2026-11-11T{hour:02d}:31:00Z")
    assert api.sent == []


async def test_night_lost_for_good_is_filled_the_next_night(hass, api, start, go_to):
    await start("2026-11-09T20:00:00Z", poll_pv=False)
    await go_to("2026-11-09T23:30:01Z")
    api.down = {"period"}
    api.sent.clear()
    await go_to("2026-11-10T23:30:01Z")
    for hour in range(0, 23):
        await go_to(f"2026-11-11T{hour:02d}:31:00Z")
    assert api.count["period"] == 1 + integration.STORAGE_RETRY_MAX

    api.down = set()
    api.sent.clear()
    with patch.object(integration.storage_statistics, "async_import_days",
                      return_value=[]) as imported:
        await go_to("2026-11-11T23:30:01Z")
    assert archived() == ["2026-11-09", "2026-11-10", "2026-11-11"]
    assert api.count["period"] == 2
    # From the gap to the newest day, oldest first: running totals depend on it.
    assert [day for day, _ in imported.call_args.args[3]] == ["2026-11-10", "2026-11-11"]


# ── API limits ───────────────────────────────────────────────────────────────

async def test_quota_error_pauses_requests(hass, api, start, go_to):
    entry = await start("2026-11-10T06:00:00Z", poll_pv=False, poll_storage_hourly=True)
    api.limit_code = 2005
    await go_to("2026-11-10T06:05:01Z")
    api.sent.clear()
    for hour in range(7, 12):
        await go_to(f"2026-11-10T{hour:02d}:05:01Z")
    # A reload does not cut the pause short, and still has its battery sensors.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert api.sent == []
    assert hass.states.get(SOC)

    api.limit_code = None
    await go_to("2026-11-10T13:05:01Z")
    assert api.count == {"latest": 1}
    assert hass.states.get(SOC).state == "55.0"


async def test_busy_server_does_not_cost_the_next_hourly_poll(api, start, go_to):
    await start("2026-11-10T06:00:00Z", poll_pv=False, poll_storage_hourly=True)
    api.limit_code = 7003
    await go_to("2026-11-10T06:05:01Z")
    api.limit_code = None
    api.sent.clear()
    await go_to("2026-11-10T07:05:01Z")
    assert api.count == {"latest": 1}


async def test_call_count_survives_quick_reloads(hass, api, start):
    entry = await start("2026-11-10T09:00:00Z", poll_pv=False)
    before = int(hass.states.get(CALLS).state)
    for _ in range(3):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert int(hass.states.get(CALLS).state) == before + 3


# ── Options, devices ─────────────────────────────────────────────────────────

async def test_saving_options_reloads_once(hass, api, start):
    entry = await start("2026-11-10T09:00:00Z", poll_pv=False)
    api.sent.clear()
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(flow["flow_id"], {
        "auto_scan_interval": True, "scan_interval": 1800,
        "poll_pv": False, "poll_storage_hourly": True,
    })
    await hass.async_block_till_done(wait_background_tasks=True)
    assert api.count == {"inverters": 1}

    flow = await hass.config_entries.options.async_init(entry.entry_id)
    defaults = {str(key): key.default() for key in flow["data_schema"].schema}
    assert defaults["poll_storage_hourly"] is True


async def test_devices_link_to_the_system_device(hass, api, start, caplog):
    entry = await start("2026-11-10T09:00:00Z", poll_pv=False)
    devices = {
        identifier: device
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        for _, identifier in device.identifiers
    }
    assert set(devices) == {"S1", "S1_storage", "U1"}
    assert devices["S1_storage"].via_device_id == devices["S1"].id
    assert devices["U1"].via_device_id == devices["S1"].id
    assert "will stop working" not in caplog.text


async def test_device_no_longer_reported_is_removed(hass, api, start, caplog):
    entry = await start("2026-11-10T09:00:00Z", poll_pv=False)
    registry = dr.async_get(hass)
    stale = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(integration.DOMAIN, "OLD")}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(stale.id) is None
    assert len(dr.async_entries_for_config_entry(registry, entry.entry_id)) == 3
    assert "will stop working" not in caplog.text


# ── Solar ────────────────────────────────────────────────────────────────────

async def test_today_energy_ignores_yesterdays_summary(hass, api, start, go_to):
    api.hourly, api.today_kwh = [0.0] * 10 + [2.0] * 4 + [0.0] * 10, "8.0"
    await start("2026-11-10T14:00:00Z", poll_pv=True)
    assert hass.states.get(TODAY).state == "8.0"

    api.hourly = [0.0] * 24
    await go_to("2026-11-10T23:00:01Z")
    await go_to("2026-11-11T07:35:00Z")
    assert ("hourly", "2026-11-11") in api.sent
    assert float(hass.states.get(TODAY).state) == 0


async def test_hourly_battery_poll_does_not_starve_solar(api, start, go_to):
    await start("2026-07-10T04:58:00Z", poll_pv=True, poll_storage_hourly=True)
    api.sent.clear()
    when = datetime(2026, 7, 10, 5, 0, 1, tzinfo=timezone.utc)
    while when.hour < 19:
        await go_to(when)
        when += timedelta(minutes=5)
    assert api.count["latest"] == 14
    assert api.count["hourly"] == pytest.approx(7, abs=1)  # every 2 h


async def test_failed_solar_poll_does_not_hide_the_battery(hass, api, start, go_to):
    await start("2026-07-10T08:58:00Z", poll_pv=True, poll_storage_hourly=True)
    api.down = {"hourly"}
    for hour in range(9, 14):
        await go_to(f"2026-07-10T{hour:02d}:05:01Z")
    assert hass.states.get(TODAY).state == "unavailable"
    assert hass.states.get(SOC).state == "55.0"
    assert hass.states.get(CHARGED).state != "unavailable"
    assert hass.states.get(CALLS).state != "unavailable"
