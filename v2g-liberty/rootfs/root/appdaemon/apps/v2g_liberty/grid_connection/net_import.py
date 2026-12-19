"""Use live grid telemetry to determine a discharge-only NoM setpoint."""

import asyncio
import math
import os
import re
from datetime import datetime, timedelta

import aiohttp

from .. import constants as c

MODE = "NoM"
POLL_SECONDS = 5
MAX_METER_AGE = timedelta(seconds=30)
IMPORT_MARGIN_W = 150
MIN_DISCHARGE_W = 250
MAX_INCREASE_W = 500
POWER_TOLERANCE_W = 100
SENSOR_SETTING = "input_text.v2g_liberty_nom_grid_power_entity"
WARNING_ID = "v2g_liberty_nom_grid_meter"
SENSOR_ID = re.compile(r"sensor\.[a-z0-9_]+")


def _watts(state, unit):
    try:
        value = float(state) * {"W": 1, "kW": 1000}[unit]
    except (TypeError, ValueError, KeyError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _meter_reading(state, now):
    if not isinstance(state, dict):
        return None, "Grid power entity unavailable"
    attrs = state.get("attributes") or {}
    unit = attrs.get("unit_of_measurement") if isinstance(attrs, dict) else None
    if state.get("state") in ("unavailable", "unknown"):
        return None, "Grid power entity unavailable"
    if unit not in ("W", "kW"):
        return None, "Grid power sensor must report in W or kW"
    power = _watts(state.get("state"), unit)
    if power is None:
        return None, "Grid power sensor did not report a number"
    try:
        stamp = datetime.fromisoformat(
            state.get("last_reported") or state.get("last_updated") or ""
        )
    except (ValueError, TypeError):
        return None, "Grid power reading has no valid timestamp"
    if stamp.tzinfo is None or stamp > now:
        return None, "Grid power reading has an invalid timestamp"
    return (power, stamp), None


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
        self.meter_problem = None
        self.warning_seconds = int(os.getenv("V2G_NOM_METER_WARNING_SECONDS") or "120")
        self._watched_entity = None
        self._missing_since = None
        self._warned = None

    async def selected_meter(self):
        chosen = await self.hass.get_state(SENSOR_SETTING)
        if isinstance(chosen, str) and SENSOR_ID.fullmatch(chosen):
            return chosen
        return self.signed_entity if SENSOR_ID.fullmatch(self.signed_entity) else None

    async def _read_states(self, entities):
        token = os.getenv("SUPERVISOR_TOKEN")
        if not token:
            states = await asyncio.gather(
                *(self.hass.get_state(entity, attribute="all") for entity in entities)
            )
            return [(state, None) for state in states]
        # HA reports unchanged readings via state_reported, which the
        # AppDaemon state_changed cache does not necessarily see.
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=3),
            headers={"Authorization": f"Bearer {token}"},
        ) as session:

            async def read(entity):
                try:
                    url = f"http://supervisor/core/api/states/{entity}"
                    async with session.get(url) as response:
                        if response.status == 404:
                            return None, "Grid power entity not found in Home Assistant"
                        if response.status != 200:
                            return None, f"Home Assistant API returned HTTP {response.status}"
                        return await response.json(), None
                except (aiohttp.ClientError, TimeoutError, ValueError):
                    return None, "Could not read grid power from Home Assistant"

            return await asyncio.gather(*(read(entity) for entity in entities))

    async def meter(self, now):
        self.meter_problem = None
        entity = await self.selected_meter()
        if entity:
            entities = [entity]
        else:
            imports, exports = c.GRID_CONSUMPTION_ENTITIES, c.GRID_PRODUCTION_ENTITIES
            entities = [*imports, *exports]
            if (
                len(imports) != len(exports)
                or len(imports) not in (1, 3)
                or any(
                    not isinstance(item, str) or not SENSOR_ID.fullmatch(item)
                    for item in entities
                )
                or len(set(entities)) != len(entities)
            ):
                self.meter_problem = (
                    "Choose a whole-home power sensor in Settings → NoM",
                    None,
                )
                return None

        states = await self._read_states(entities)
        # A new report may have arrived after the poll started.
        if os.getenv("SUPERVISOR_TOKEN"):
            now = datetime.now(now.tzinfo)
        samples = []
        for meter_entity, (state, read_error) in zip(entities, states):
            sample, problem = (
                (None, read_error) if read_error else _meter_reading(state, now)
            )
            if problem:
                self.meter_problem = (problem, meter_entity)
                return None
            power, stamp = sample
            if now - stamp > MAX_METER_AGE:
                age_limit = int(MAX_METER_AGE.total_seconds())
                self.meter_problem = (
                    f"Grid power reading older than {age_limit} s",
                    meter_entity,
                )
                return None
            if not entity and power < 0:
                self.meter_problem = ("Import/export sensor returned negative power", meter_entity)
                return None
            samples.append(sample)

        if entity:
            power, stamp = samples[0]
            return power * self.import_sign, stamp
        split = len(imports)
        net = sum(power for power, _ in samples[:split]) - sum(
            power for power, _ in samples[split:]
        )
        return net, min(stamp for _, stamp in samples)

    async def check_warning(self, _kwargs):
        entity = await self.selected_meter() if self.warning_seconds else None
        if entity != self._watched_entity:
            self._watched_entity = entity
            self._missing_since = None
        stale = False
        if entity:
            [(state, _)] = await self._read_states([entity])
            now = datetime.now().astimezone()
            timeout = timedelta(seconds=self.warning_seconds)
            reading, _ = _meter_reading(state, now)
            if reading and now - reading[1] <= timeout:
                self._missing_since = None
            else:
                # When a meter still exposes a timestamp, measure the lack of
                # reports from that timestamp. Give unavailable readings a grace period.
                self._missing_since = self._missing_since or now
                stale = now - (reading[1] if reading else self._missing_since) >= timeout
        warning = entity if stale else ""
        if warning == self._warned:
            return
        if warning:
            await self.hass.call_service(
                "persistent_notification/create",
                notification_id=WARNING_ID,
                title="V2G Liberty · NoM meter stopped reporting",
                message=f"`{entity}` has not supplied usable power for {self.warning_seconds} seconds.",
            )
        else:
            await self.hass.call_service(
                "persistent_notification/dismiss", notification_id=WARNING_ID
            )
        self._warned = warning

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

    def target(self, meter, ev_w, max_discharge_w, *, min_discharge_w=0):
        """Return a nonpositive target, allowing increases only after feedback settles."""
        if meter is None or (ev_w := _watts(ev_w, "W")) is None:
            return 0
        grid_w, sampled_at = meter
        previous = -self.target_w if self.target_w is not None else 0
        # Grid exchange already includes the EV. Remove its actual contribution
        # before choosing its next target (positive EV power denotes charging).
        wanted = int(max(0, min(max_discharge_w, grid_w - ev_w - IMPORT_MARGIN_W)))
        minimum = max(MIN_DISCHARGE_W, min_discharge_w)
        if wanted < minimum:
            return 0
        if wanted > previous:
            if self.requested_at is not None and (
                sampled_at <= self.requested_at or abs(ev_w + previous) > POWER_TOLERANCE_W
            ):
                return -previous
            # Start at a usable setpoint when the charger has a higher minimum
            # than one ramp step. The fresh grid reading still caps the request.
            wanted = min(wanted, max(minimum, previous + MAX_INCREASE_W))
        elif previous <= max_discharge_w and previous - wanted < POWER_TOLERANCE_W:
            return -previous
        return -wanted
