"""Hourly battery statistics: running totals stay continuous."""
from datetime import date, timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_last_statistics

from conftest import DOMAIN, balanced_day
from custom_components.apsystems_openapi import storage_statistics

CHARGED = f"{DOMAIN}:storage_e1_charge"  # 5 kWh a day in balanced_day()


async def _import(hass, *days: date) -> None:
    await storage_statistics.async_import_days(
        hass, DOMAIN, "E1", [(day.isoformat(), balanced_day()) for day in days]
    )


async def _total(hass) -> float:
    recorder = get_instance(hass)
    await recorder.async_block_till_done()
    rows = await recorder.async_add_executor_job(
        get_last_statistics, hass, 1, CHARGED, True, {"sum"}
    )
    return round(rows[CHARGED][0]["sum"], 3)


async def test_filled_gap_is_added_to_the_total(hass):
    first = date(2026, 11, 9)
    await _import(hass, first)
    await _import(hass, first + timedelta(days=2))
    assert await _total(hass) == 10
    await _import(hass, first + timedelta(days=1), first + timedelta(days=2))
    assert await _total(hass) == 15


async def test_total_continues_after_months_without_data(hass):
    await _import(hass, date(2026, 3, 1), date(2026, 3, 2))
    await _import(hass, date(2026, 8, 1))
    assert await _total(hass) == 15
