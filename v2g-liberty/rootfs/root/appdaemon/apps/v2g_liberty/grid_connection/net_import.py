"""Use live grid telemetry to determine a discharge-only NoM setpoint."""

import asyncio
import math
import os
from datetime import datetime, timedelta

from .. import constants as c

MODE = "NoM"
POLL_SECONDS = 5
MAX_METER_AGE = timedelta(seconds=30)
IMPORT_MARGIN_W = 150
MIN_DISCHARGE_W = 250
MAX_INCREASE_W = 500
POWER_TOLERANCE_W = 100


def _watts(state, unit):
    try:
        value = float(state) * {"W": 1, "kW": 1000}[unit]
    except (TypeError, ValueError, KeyError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _meter_reading(state, now):
    if not isinstance(state, dict):
        return None
    attrs = state.get("attributes") or {}
    power = _watts(state.get("state"), attrs.get("unit_of_measurement"))
    try:
        stamp = datetime.fromisoformat(
            state.get("last_reported") or state.get("last_updated") or ""
        )
    except (ValueError, TypeError):
        return None
    if (
        power is None
        or stamp.tzinfo is None
        or not timedelta(0) <= now - stamp <= MAX_METER_AGE
    ):
        return None
    return power, stamp


class NetImport:
    """Keep NoM state local to one activation and use existing grid settings."""

    def __init__(self, hass):
        self.hass = hass
        self.signed_entity = os.getenv("V2G_NOM_GRID_POWER_ENTITY", "").strip()
        self.import_sign = (
            1 if os.getenv("V2G_NOM_IMPORT_POSITIVE", "true") == "true" else -1
        )
        self.target_w = None
        self.requested_at = None
        self.status = None

    async def meter(self, now):
        if self.signed_entity:
            reading = _meter_reading(
                await self.hass.get_state(self.signed_entity, attribute="all"), now
            )
            return (reading[0] * self.import_sign, reading[1]) if reading else None
        imports, exports = c.GRID_CONSUMPTION_ENTITIES, c.GRID_PRODUCTION_ENTITIES
        if len(imports) != len(exports) or len(imports) not in (1, 3):
            return None
        entities = [*imports, *exports]
        if len(set(entities)) != len(entities):
            return None
        readings = await asyncio.gather(
            *(self.hass.get_state(entity, attribute="all") for entity in entities)
        )
        samples = [_meter_reading(state, now) for state in readings]
        if any(sample is None or sample[0] < 0 for sample in samples):
            return None
        split = len(imports)
        net = sum(power for power, _ in samples[:split]) - sum(
            power for power, _ in samples[split:]
        )
        return net, min(stamp for _, stamp in samples)

    @staticmethod
    def has_power_reading(ev_power):
        return _watts(ev_power, "W") is not None

    def needs_stop_retry(self, ev_power, now):
        power = _watts(ev_power, "W")
        return (
            self.target_w == 0
            and self.requested_at is not None
            and now - self.requested_at >= timedelta(seconds=3 * POLL_SECONDS)
            and power is not None
            and abs(power) > POWER_TOLERANCE_W
        )

    def target(self, meter, ev_w, max_discharge_w):
        """Return a nonpositive target, allowing increases only after feedback settles."""
        if meter is None or (ev_w := _watts(ev_w, "W")) is None:
            return 0
        grid_w, sampled_at = meter
        previous = -self.target_w if self.target_w is not None else 0
        # Grid exchange already includes the EV. Remove its actual contribution
        # before choosing its next target (positive EV power denotes charging).
        wanted = int(max(0, min(max_discharge_w, grid_w - ev_w - IMPORT_MARGIN_W)))
        if wanted < MIN_DISCHARGE_W:
            return 0
        if wanted > previous:
            if self.requested_at is not None and (
                sampled_at <= self.requested_at or abs(ev_w + previous) > POWER_TOLERANCE_W
            ):
                return -previous
            wanted = min(wanted, previous + MAX_INCREASE_W)
        elif previous <= max_discharge_w and previous - wanted < POWER_TOLERANCE_W:
            return -previous
        return -wanted
