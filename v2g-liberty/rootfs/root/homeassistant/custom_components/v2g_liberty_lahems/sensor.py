"""Expose measured power and cumulative charge/discharge to Home Assistant Energy."""

import math
from time import time

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store

from . import DOMAIN

SAMPLE_EVENT = "v2g_liberty_measured_power"
PLUG_ENTITY = "binary_sensor.v2g_liberty_ev_plugged_in"
MAX_GAP_SECONDS = 45
WATT_SECONDS_PER_KWH = 3_600_000


async def async_setup_entry(hass, entry, async_add_entities):
    """Restore the energy counters and listen for fresh charger measurements."""
    store = Store(hass, 1, f"{DOMAIN}.energy")
    restored = await store.async_load() or {}
    device_info = DeviceInfo(identifiers={(DOMAIN, DOMAIN)})
    charged = BatterySensor(
        "energy_charged", "Energy charged", device_info, energy=True
    )
    discharged = BatterySensor(
        "energy_discharged", "Energy discharged", device_info, energy=True
    )
    power = BatterySensor("battery_power", "Battery power", device_info, energy=False)

    charged_kwh = restored.get("charged_kwh", 0.0)
    discharged_kwh = restored.get("discharged_kwh", 0.0)
    charged.set_value(round(charged_kwh, 6))
    discharged.set_value(round(discharged_kwh, 6))
    previous = None
    cancel_expiry = None
    last_saved = hass.loop.time()

    @callback
    def snapshot():
        nonlocal last_saved
        last_saved = hass.loop.time()
        return {"charged_kwh": charged_kwh, "discharged_kwh": discharged_kwh}

    @callback
    def cancel_timer():
        nonlocal cancel_expiry
        if cancel_expiry is not None:
            cancel_expiry()
            cancel_expiry = None

    @callback
    def end_sample():
        nonlocal previous
        cancel_timer()
        previous = None
        power.set_value(None)

    @callback
    def expired(_now):
        end_sample()

    @callback
    def plug_changed(event):
        new = event.data["new_state"]
        if new is None or new.state != "on":
            end_sample()

    @callback
    def handle_sample(event):
        nonlocal previous, charged_kwh, discharged_kwh, cancel_expiry
        watts = event.data.get("power_w")
        sampled_at = event.data.get("sampled_at")
        if (
            type(watts) not in (int, float)
            or not math.isfinite(watts)
            or type(sampled_at) not in (int, float)
            or not 0 <= time() - sampled_at < MAX_GAP_SECONDS
        ):
            return
        if previous is not None:
            last_time, last_watts = previous
            elapsed = sampled_at - last_time
            if elapsed <= 0:
                return
            if elapsed <= MAX_GAP_SECONDS and last_watts:
                # Attribute this interval to the last measured power and direction.
                energy = last_watts * elapsed / WATT_SECONDS_PER_KWH
                charged_kwh += max(energy, 0)
                discharged_kwh += max(-energy, 0)
                charged.set_value(round(charged_kwh, 6))
                discharged.set_value(round(discharged_kwh, 6))
                store.async_delay_save(
                    snapshot, max(0, last_saved + 30 - hass.loop.time())
                )
        previous = sampled_at, watts
        power.set_value(-watts)
        if cancel_expiry is not None:
            cancel_expiry()
        cancel_expiry = async_call_later(
            hass, max(0, MAX_GAP_SECONDS - (time() - sampled_at)), expired
        )

    async def save():
        await store.async_save(snapshot())

    entry.runtime_data = save
    async_add_entities([charged, discharged, power])
    entry.async_on_unload(cancel_timer)
    entry.async_on_unload(hass.bus.async_listen(SAMPLE_EVENT, handle_sample))
    entry.async_on_unload(
        async_track_state_change_event(hass, PLUG_ENTITY, plug_changed)
    )


class BatterySensor(SensorEntity):
    """An energy total or the signed charger power of the EV battery system."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, key, name, device_info, *, energy):
        self._attr_unique_id = f"{DOMAIN}_{key}"
        self.entity_id = f"sensor.v2g_liberty_{key}"
        self._attr_name = name
        self._attr_device_info = device_info
        self._attr_device_class = (
            SensorDeviceClass.ENERGY if energy else SensorDeviceClass.POWER
        )
        self._attr_state_class = (
            SensorStateClass.TOTAL_INCREASING
            if energy
            else SensorStateClass.MEASUREMENT
        )
        self._attr_native_unit_of_measurement = (
            UnitOfEnergy.KILO_WATT_HOUR if energy else UnitOfPower.WATT
        )
        self._attr_available = False

    @callback
    def set_value(self, value):
        """Keep valid totals through interruptions and report stale power as unavailable."""
        available = value is not None
        if self.native_value == value and self.available == available:
            return
        self._attr_available = available
        self._attr_native_value = value
        if self.hass is not None:
            self.async_write_ha_state()
