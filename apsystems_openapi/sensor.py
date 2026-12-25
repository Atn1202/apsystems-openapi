from __future__ import annotations

from datetime import datetime as dt_datetime

from homeassistant.components.sensor import SensorEntity, SensorDeviceClass
from homeassistant.components.sensor.const import SensorStateClass
from homeassistant.const import (
    EntityCategory,
    PERCENTAGE,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfElectricPotential,
    UnitOfElectricCurrent,
    UnitOfTemperature,
    UnitOfFrequency,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.typing import StateType
from homeassistant.util.dt import now as dt_now

import logging

from .const import DOMAIN, MONTHLY_API_QUOTA, STORAGE_POLL_MONTHLY_CAP

_LOGGER = logging.getLogger(__name__)

# Home Assistant drops via_device in 2027.8 in favour of via_device_id; versions
# from before that change only know via_device.
HAS_VIA_DEVICE_ID = "via_device_id" in DeviceInfo.__annotations__


def _safe_float(v):
    try:
        return float(v)
    except Exception:
        return None


def _safe_dict(v) -> dict:
    """Return v when it is a dict, otherwise an empty dict.

    The API returns null for absent blocks, so ``.get(key, {})`` is not enough:
    the {} default only applies when the key is *missing*, not when it is
    present with a null value.
    """
    return v if isinstance(v, dict) else {}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback):
    store = hass.data[DOMAIN][entry.entry_id]
    coordinator = store["coordinator"]
    sid = entry.data["sid"]

    entities = [
        APSLifetimeEnergySensor(coordinator, sid),
        APSTodayEnergySensor(coordinator, sid),
    ]

    # Create per-inverter sensors from discovered inverter list
    for inv in _safe_dict(coordinator.data).get("inverters") or []:
        entities.append(APSInverterPowerSensor(coordinator, sid, inv))
        entities.append(APSInverterDCPowerCh1Sensor(coordinator, sid, inv))
        entities.append(APSInverterDCPowerCh2Sensor(coordinator, sid, inv))
        entities.append(APSInverterDCVoltageCh1Sensor(coordinator, sid, inv))
        entities.append(APSInverterDCVoltageCh2Sensor(coordinator, sid, inv))
        entities.append(APSInverterDCCurrentCh1Sensor(coordinator, sid, inv))
        entities.append(APSInverterDCCurrentCh2Sensor(coordinator, sid, inv))
        entities.append(APSInverterACVoltageSensor(coordinator, sid, inv))
        entities.append(APSInverterFrequencySensor(coordinator, sid, inv))
        entities.append(APSInverterTemperatureSensor(coordinator, sid, inv))

    # Storage (battery) sensors — only when the system has a storage ECU.
    # Create battery sensors whenever the system has a storage ECU. Guarding on
    # fetched data instead would never fire: the cache is rebuilt empty on every
    # setup, so data fetched before a reload is gone by the time this runs.
    if _safe_dict(store.get("storage_cache")).get("eid"):
        max_age = store.get("storage_latest_max_age")
        entities.append(APSStorageSoCSensor(coordinator, sid, max_age))
        entities.append(APSStorageModeSensor(coordinator, sid, max_age))
        for suffix, name, field in (
            ("charged", "Charged", "charge"),
            ("discharged", "Discharged", "discharge"),
            ("produced", "Solar Produced", "produced"),
            ("consumed", "House Consumed", "consumed"),
            ("imported", "Grid Imported", "imported"),
            ("exported", "Grid Exported", "exported"),
        ):
            entities.append(APSStorageDailyEnergySensor(coordinator, sid, suffix, name, field))

    if store.get("call_count") is not None:
        entities.append(APSApiCallsSensor(coordinator, sid, store["call_count"]))

    async_add_entities(entities)


class APSBaseEntity(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, sid: str, name_suffix: str):
        super().__init__(coordinator)
        self._sid = sid
        self._attr_unique_id = f"{sid}_{name_suffix}"

    @property
    def _data(self) -> dict:
        """Coordinator payload, never None.

        ``coordinator.data`` is None before the first successful fetch, and
        this integration deliberately does not fetch at startup, so every
        property is asked for a value while it is still None. Read through
        this instead of touching ``self.coordinator.data`` directly.
        """
        return _safe_dict(self.coordinator.data)

    @property
    def device_info(self):
        # Ensures a device tile appears in the UI
        return {
            "identifiers": {(DOMAIN, self._sid)},
            "manufacturer": "APsystems",
            "name": f"APsystems {self._sid}",
        }

    @property
    def _via_system(self) -> dict:
        """The device_info entry linking a device to the system device."""
        if not HAS_VIA_DEVICE_ID:
            return {"via_device": (DOMAIN, self._sid)}
        store = self.hass.data[DOMAIN][self.coordinator.config_entry.entry_id]
        return {"via_device_id": store["system_device_id"]}


class APSLifetimeEnergySensor(APSBaseEntity, RestoreEntity):
    """Monotonic lifetime kWh for Energy dashboard."""

    _attr_name = "Total Energy"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def __init__(self, coordinator, sid: str):
        super().__init__(coordinator, sid, "total_energy")
        self._last_valid_value: float | None = None

    async def async_added_to_hass(self) -> None:
        """Restore last known value on HA restart."""
        await super().async_added_to_hass()
        if (last_state := await self.async_get_last_state()) is not None:
            try:
                val = float(last_state.state)
                if val > 0:
                    self._last_valid_value = val
            except (TypeError, ValueError):
                pass

    @property
    def native_value(self) -> StateType:
        summary = _safe_dict(self._data.get("summary"))
        if summary.get("code") == 0:
            payload = _safe_dict(summary.get("data"))
            try:
                val = float(payload.get("lifetime"))
                if val > 0:
                    self._last_valid_value = val
                    return val
            except (TypeError, ValueError):
                pass
        return self._last_valid_value

    @property
    def extra_state_attributes(self):
        data = self._data
        summary = _safe_dict(_safe_dict(data.get("summary")).get("data"))
        hourly = _safe_dict(data.get("hourly"))
        solar_active = data.get("solar_active", True)
        return {
            "today_kwh": _safe_float(summary.get("today")),
            "month_kwh": _safe_float(summary.get("month")),
            "year_kwh": _safe_float(summary.get("year")),
            "hourly_kwh": hourly.get("data"),
            "hourly_date": data.get("date"),
            "source": "APsystems OpenAPI",
            "solar_hours_active": solar_active,
            "status": "Solar hours" if solar_active else "Night hours (cached data)",
        }


class APSTodayEnergySensor(APSBaseEntity, RestoreEntity):
    """Non-monotonic daily energy (kWh); resets each day at midnight."""

    _attr_name = "Today Energy"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def __init__(self, coordinator, sid: str):
        super().__init__(coordinator, sid, "today_energy")
        self._last_valid_value: float | None = None
        self._last_date: str | None = None

    async def async_added_to_hass(self) -> None:
        """Restore last known value on HA restart."""
        await super().async_added_to_hass()
        if (last_state := await self.async_get_last_state()) is not None:
            try:
                self._last_valid_value = float(last_state.state)
            except (TypeError, ValueError):
                pass
            if last_state.attributes:
                self._last_date = last_state.attributes.get("hourly_date")

    @property
    def last_reset(self) -> dt_datetime | None:
        """Return start of today as the last reset point."""
        local = dt_now()
        return local.replace(hour=0, minute=0, second=0, microsecond=0)

    @property
    def native_value(self) -> StateType:
        today = dt_now().date().isoformat()
        data = self._data

        # Reset at midnight when the real date moves past our cached date
        if self._last_date and self._last_date != today:
            self._last_valid_value = 0.0
            self._last_date = today

        # Only use coordinator data if it's from today
        if data.get("date") == today:
            # Try to compute from hourly data
            hourly = _safe_dict(data.get("hourly"))
            if hourly.get("code") == 0:
                series = hourly.get("data") or []
                try:
                    total = round(sum(float(x) for x in series if x is not None), 3)
                    if total > 0:
                        self._last_valid_value = total
                        self._last_date = today
                        return total
                except (TypeError, ValueError):
                    pass

            # Fallback to summary "today" field, unless the cached summary is
            # still yesterday's (it is only fetched near sunset)
            summary = _safe_dict(data.get("summary"))
            if data.get("summary_date") == today and summary.get("code") == 0:
                payload = _safe_dict(summary.get("data"))
                today_val = _safe_float(payload.get("today"))
                if today_val is not None and today_val > 0:
                    self._last_valid_value = today_val
                    self._last_date = today
                    return today_val

        # Return cached value (persists through night until midnight)
        if self._last_date is None:
            self._last_date = today
        return self._last_valid_value if self._last_valid_value is not None else 0.0

    @property
    def extra_state_attributes(self):
        data = self._data
        hourly = _safe_dict(data.get("hourly"))
        solar_active = data.get("solar_active", True)
        return {
            "hourly_kwh": hourly.get("data"),
            "hourly_date": self._last_date or data.get("date"),
            "solar_hours_active": solar_active,
            "status": "Solar hours" if solar_active else "Night hours (cached data)",
        }


# ---------------------------------------------------------------------------
# Per-inverter power sensor
# ---------------------------------------------------------------------------
class APSInverterPowerSensor(APSBaseEntity):
    """AC output power of a single micro-inverter (latest reading)."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    def __init__(self, coordinator, sid: str, inverter_info: dict):
        self._uid = inverter_info["uid"]
        self._inv_type = inverter_info.get("type", "Unknown")
        self._eid = inverter_info.get("eid", "")
        super().__init__(coordinator, sid, f"inverter_{self._uid}_power")
        self._attr_name = "Power"

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, self._uid)},
            "manufacturer": "APsystems",
            "name": f"Inverter {self._uid}",
            "model": self._inv_type,
            **self._via_system,
        }

    # -- helpers --
    @property
    def _energy(self) -> dict:
        """This inverter's minutely series block, never None."""
        return _safe_dict(_safe_dict(self._data.get("inverter_energy")).get(self._uid))

    @staticmethod
    def _latest(series):
        """Return the last non-null numeric value in a list."""
        for v in reversed(series or []):
            try:
                f = float(v)
                if f == f:  # skip NaN
                    return round(f, 1)
            except (TypeError, ValueError):
                continue
        return None

    @staticmethod
    def _peak(series):
        """Return the peak numeric value in a list."""
        try:
            vals = [float(x) for x in (series or []) if x is not None]
            return round(max(vals), 1) if vals else None
        except (TypeError, ValueError):
            return None

    # -- HA properties --
    @property
    def native_value(self) -> StateType:
        return self._latest(self._energy.get("ac_p1"))

    @property
    def extra_state_attributes(self):
        energy = self._energy
        dc_p1 = energy.get("dc_p1") or []
        dc_p2 = energy.get("dc_p2") or []
        ac_p = energy.get("ac_p1") or []
        times = energy.get("t") or []
        return {
            "inverter_uid": self._uid,
            "inverter_type": self._inv_type,
            "ecu_id": self._eid,
            "dc_channel1_power_w": self._latest(dc_p1),
            "dc_channel2_power_w": self._latest(dc_p2),
            "dc_channel1_peak_w": self._peak(dc_p1),
            "dc_channel2_peak_w": self._peak(dc_p2),
            "ac_power_peak_w": self._peak(ac_p),
            "hourly_ac_power": ac_p,
            "hourly_dc_p1": dc_p1,
            "hourly_dc_p2": dc_p2,
            "hourly_times": times,
            "data_date": self._data.get("inverter_energy_date"),
        }


# ---------------------------------------------------------------------------
# Per-inverter base for single-field sensors
# ---------------------------------------------------------------------------
class _APSInverterFieldSensor(APSBaseEntity):
    """Base for inverter sensors that read a single minutely field."""

    _field_key: str = ""  # API data key, e.g. "dc_v1"

    def __init__(self, coordinator, sid: str, inverter_info: dict, suffix: str, name: str):
        self._uid = inverter_info["uid"]
        self._inv_type = inverter_info.get("type", "Unknown")
        self._eid = inverter_info.get("eid", "")
        super().__init__(coordinator, sid, f"inverter_{self._uid}_{suffix}")
        self._attr_name = name

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, self._uid)},
            "manufacturer": "APsystems",
            "name": f"Inverter {self._uid}",
            "model": self._inv_type,
            **self._via_system,
        }

    @property
    def native_value(self) -> StateType:
        energy = _safe_dict(_safe_dict(self._data.get("inverter_energy")).get(self._uid))
        series = energy.get(self._field_key) or []
        for v in reversed(series):
            try:
                f = float(v)
                if f == f:
                    return round(f, 2)
            except (TypeError, ValueError):
                continue
        return None


class APSInverterDCPowerCh1Sensor(_APSInverterFieldSensor):
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _field_key = "dc_p1"

    def __init__(self, coordinator, sid, inv):
        super().__init__(coordinator, sid, inv, "dc_power_ch1", "DC Power Ch1")


class APSInverterDCPowerCh2Sensor(_APSInverterFieldSensor):
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _field_key = "dc_p2"

    def __init__(self, coordinator, sid, inv):
        super().__init__(coordinator, sid, inv, "dc_power_ch2", "DC Power Ch2")


class APSInverterDCVoltageCh1Sensor(_APSInverterFieldSensor):
    _attr_device_class = SensorDeviceClass.VOLTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricPotential.VOLT
    _field_key = "dc_v1"

    def __init__(self, coordinator, sid, inv):
        super().__init__(coordinator, sid, inv, "dc_voltage_ch1", "DC Voltage Ch1")


class APSInverterDCVoltageCh2Sensor(_APSInverterFieldSensor):
    _attr_device_class = SensorDeviceClass.VOLTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricPotential.VOLT
    _field_key = "dc_v2"

    def __init__(self, coordinator, sid, inv):
        super().__init__(coordinator, sid, inv, "dc_voltage_ch2", "DC Voltage Ch2")


class APSInverterDCCurrentCh1Sensor(_APSInverterFieldSensor):
    _attr_device_class = SensorDeviceClass.CURRENT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _field_key = "dc_i1"

    def __init__(self, coordinator, sid, inv):
        super().__init__(coordinator, sid, inv, "dc_current_ch1", "DC Current Ch1")


class APSInverterDCCurrentCh2Sensor(_APSInverterFieldSensor):
    _attr_device_class = SensorDeviceClass.CURRENT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _field_key = "dc_i2"

    def __init__(self, coordinator, sid, inv):
        super().__init__(coordinator, sid, inv, "dc_current_ch2", "DC Current Ch2")


class APSInverterACVoltageSensor(_APSInverterFieldSensor):
    _attr_device_class = SensorDeviceClass.VOLTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricPotential.VOLT
    _field_key = "ac_v1"

    def __init__(self, coordinator, sid, inv):
        super().__init__(coordinator, sid, inv, "ac_voltage", "AC Voltage")


class APSInverterFrequencySensor(_APSInverterFieldSensor):
    _attr_device_class = SensorDeviceClass.FREQUENCY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfFrequency.HERTZ
    _field_key = "ac_f"

    def __init__(self, coordinator, sid, inv):
        super().__init__(coordinator, sid, inv, "frequency", "Frequency")


class APSInverterTemperatureSensor(_APSInverterFieldSensor):
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _field_key = "ac_t"

    def __init__(self, coordinator, sid, inv):
        super().__init__(coordinator, sid, inv, "temperature", "Temperature")


# ---------------------------------------------------------------------------
# Storage (battery) sensors
# ---------------------------------------------------------------------------
# The API manual documents no mapping at all. "1" and "3" are confirmed against
# the EMA app: 3 is the APEMS schedule, which the app's Work Mode page calls
# "Time-Based Control". "0" and "2" are inferred from the order of the old
# mode dropdown (Backup / Self-Consumption / Advanced / Peak-Shaving), which
# proved wrong at 3 — treat them as unconfirmed.
STORAGE_MODES = {
    "0": "Backup power supply",
    "1": "Self-Consumption",
    "2": "Advanced",
    "3": "Time-Based Control",
}
STORAGE_MODES_CONFIRMED = {"1", "3"}


def _reading_is_fresh(data: dict, max_age_s: int | None) -> bool:
    """False when the last /storage/latest reading is older than max_age_s.

    A battery reading hours old must not look current: the SoC and mode
    sensors go unavailable instead. No reading at all is not "stale" — the
    sensors are then simply unknown.
    """
    fetched_at = data.get("storage_latest_fetched_at")
    if not fetched_at or not max_age_s:
        return True
    try:
        fetched = dt_datetime.fromisoformat(fetched_at)
    except (TypeError, ValueError):
        return False
    return (dt_now() - fetched).total_seconds() <= max_age_s


class _APSStorageEntity(APSBaseEntity):
    """Base for battery sensors. Groups them under their own device."""

    def __init__(self, coordinator, sid: str, suffix: str, name: str):
        super().__init__(coordinator, sid, f"storage_{suffix}")
        self._attr_name = name

    @property
    def available(self) -> bool:
        # CoordinatorEntity goes by the last solar poll, which battery data does
        # not come from: a failed one must not hide the battery.
        return self.coordinator.data is not None

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, f"{self._sid}_storage")},
            "manufacturer": "APsystems",
            "name": "Battery",
            "model": "Storage",
            **self._via_system,
        }


class _APSStorageLatestEntity(_APSStorageEntity):
    """A battery sensor read from /storage/latest, unavailable once stale."""

    def __init__(self, coordinator, sid: str, suffix: str, name: str,
                 max_age_s: int | None = None):
        super().__init__(coordinator, sid, suffix, name)
        self._max_age_s = max_age_s

    @property
    def available(self) -> bool:
        return super().available and _reading_is_fresh(self._data, self._max_age_s)


class APSStorageSoCSensor(_APSStorageLatestEntity):
    """Battery state of charge at the time of the last fetch.

    NOT live: a point reading, once a day or once an hour depending on the
    poll_storage_hourly option. `reading_time` is the API's own HH:MM;
    `fetched_at` is when it was fetched. Unavailable once the reading is older
    than the poll schedule allows.
    """

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(self, coordinator, sid: str, max_age_s: int | None = None):
        super().__init__(coordinator, sid, "soc", "State of Charge", max_age_s)

    @property
    def native_value(self) -> StateType:
        latest = _safe_dict(self._data.get("storage_latest"))
        return _safe_float(latest.get("soc"))

    @property
    def extra_state_attributes(self):
        latest = _safe_dict(self._data.get("storage_latest"))
        return {
            "reading_time": latest.get("time"),
            "fetched_at": self._data.get("storage_latest_fetched_at"),
            "charge_w": _safe_float(latest.get("charge")),
            "discharge_w": _safe_float(latest.get("discharge")),
            "source": "APsystems OpenAPI (storage/latest)",
        }


class APSStorageModeSensor(_APSStorageLatestEntity):
    """Battery working mode, decoded from the undocumented numeric field."""

    def __init__(self, coordinator, sid: str, max_age_s: int | None = None):
        super().__init__(coordinator, sid, "mode", "Mode", max_age_s)

    @property
    def native_value(self) -> StateType:
        latest = _safe_dict(self._data.get("storage_latest"))
        raw = latest.get("mode")
        if raw is None:
            return None
        return STORAGE_MODES.get(str(raw), f"Unknown ({raw})")

    @property
    def extra_state_attributes(self):
        latest = _safe_dict(self._data.get("storage_latest"))
        raw = str(latest.get("mode", ""))
        return {
            "raw_mode": raw,
            "mapping_confirmed": raw in STORAGE_MODES_CONFIRMED,
        }


class APSStorageDailyEnergySensor(_APSStorageEntity):
    """One term of the previous day's energy balance, in kWh.

    The six terms satisfy:
        produced + imported + discharge == consumed + exported + charge

    These describe a COMPLETED past day, so they are not suitable for the HA
    Energy dashboard, which expects today's running totals.
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def __init__(self, coordinator, sid: str, suffix: str, name: str, field: str):
        super().__init__(coordinator, sid, suffix, f"{name} (yesterday)")
        self._field = field

    @property
    def native_value(self) -> StateType:
        period = _safe_dict(self._data.get("storage_period"))
        # The API labels this block "today", but it is the requested date.
        return _safe_float(_safe_dict(period.get("today")).get(self._field))

    @property
    def extra_state_attributes(self):
        period = _safe_dict(self._data.get("storage_period"))
        totals = _safe_dict(period.get("today"))
        attrs = {
            "data_date": self._data.get("storage_date"),
            "source": "APsystems OpenAPI (storage/period)",
        }
        # Balance residual — a non-zero value means the six terms disagree and
        # something is wrong with the fetch or the upstream data.
        try:
            residual = (
                float(totals["produced"]) + float(totals["imported"]) + float(totals["discharge"])
                - float(totals["consumed"]) - float(totals["exported"]) - float(totals["charge"])
            )
            attrs["balance_residual_kwh"] = round(residual, 3)
        except (KeyError, TypeError, ValueError):
            pass
        return attrs


class APSApiCallsSensor(APSBaseEntity):
    """API calls this integration has made this calendar month.

    Counted by the integration itself, because the APsystems portal's counter
    lags by days. Includes failed requests, which count against the quota too.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:counter"
    _attr_name = "API calls this month"

    def __init__(self, coordinator, sid: str, call_count: dict):
        super().__init__(coordinator, sid, "api_calls_month")
        self._call_count = call_count

    @property
    def available(self) -> bool:
        return True  # counted locally, so a failed poll does not affect it

    @property
    def native_value(self) -> StateType:
        return self._call_count.get("calls")

    @property
    def extra_state_attributes(self):
        return {
            "month": self._call_count.get("month"),
            # True until the first month counted from its start: the value
            # then includes an estimate of the calls made before counting began.
            "estimated": bool(self._call_count.get("estimated")),
            "monthly_quota": MONTHLY_API_QUOTA,
            "hourly_poll_cap": STORAGE_POLL_MONTHLY_CAP,
        }
