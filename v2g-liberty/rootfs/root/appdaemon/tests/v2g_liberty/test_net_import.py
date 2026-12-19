from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call

import pytest

from apps.v2g_liberty import constants as c, main_app
from apps.v2g_liberty.chargers.wallbox_quasar_1 import WallboxQuasar1Client
from apps.v2g_liberty.grid_connection import net_import
from apps.v2g_liberty.grid_connection.net_import import NetImport


NOW = datetime(2026, 12, 4, tzinfo=timezone.utc)


def reading(power, stamp=NOW, unit="W"):
    return {
        "state": str(power),
        "attributes": {"unit_of_measurement": unit},
        "last_updated": stamp.isoformat(),
    }


@pytest.mark.asyncio
async def test_whole_home_meter_supports_import_negative_and_kw(monkeypatch):
    monkeypatch.setenv("V2G_NOM_GRID_POWER_ENTITY", "sensor.grid")
    monkeypatch.setenv("V2G_NOM_IMPORT_POSITIVE", "false")
    hass = AsyncMock()
    hass.get_state.side_effect = lambda entity, **kwargs: (
        reading(-1.25, unit="kW") if entity == "sensor.grid" else None
    )
    assert await NetImport(hass).meter(NOW) == (1250, NOW)
    hass.get_state.assert_awaited_with("sensor.grid", attribute="all")


@pytest.mark.asyncio
async def test_existing_grid_settings_add_phases_and_require_fresh_samples(monkeypatch):
    monkeypatch.delenv("V2G_NOM_GRID_POWER_ENTITY", raising=False)
    imports = ["sensor.import_l1", "sensor.import_l2", "sensor.import_l3"]
    exports = ["sensor.export_l1", "sensor.export_l2", "sensor.export_l3"]
    monkeypatch.setattr(c, "GRID_CONSUMPTION_ENTITIES", imports)
    monkeypatch.setattr(c, "GRID_PRODUCTION_ENTITIES", exports)
    states = dict(zip(imports + exports, map(reading, [900, 0, 0, 0, 100, 200])))
    hass = AsyncMock()
    hass.get_state.side_effect = lambda entity, **kwargs: states.get(entity)
    nom = NetImport(hass)
    assert await nom.meter(NOW) == (600, NOW)
    states[exports[2]] = reading(200, NOW - timedelta(seconds=31))
    assert await nom.meter(NOW) is None


@pytest.mark.asyncio
async def test_fallback_reads_unchanged_zero_reports_directly_from_home_assistant(monkeypatch):
    monkeypatch.setenv("SUPERVISOR_TOKEN", "test-token")
    monkeypatch.delenv("V2G_NOM_GRID_POWER_ENTITY", raising=False)
    imported, exported = "sensor.grid_import", "sensor.grid_export"
    monkeypatch.setattr(c, "GRID_CONSUMPTION_ENTITIES", [imported])
    monkeypatch.setattr(c, "GRID_PRODUCTION_ENTITIES", [exported])
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=5)
    zero = reading(0, old)
    zero["last_reported"] = now.isoformat()
    responses = {
        imported: Mock(status=200, json=AsyncMock(return_value=reading(850, now))),
        exported: Mock(status=200, json=AsyncMock(return_value=zero)),
    }
    session = MagicMock()
    session.__aenter__.return_value = session

    def get(url):
        request = MagicMock()
        request.__aenter__.return_value = responses[url.rsplit("/", 1)[-1]]
        return request

    session.get.side_effect = get
    open_session = Mock(return_value=session)
    monkeypatch.setattr(net_import.aiohttp, "ClientSession", open_session)
    hass = AsyncMock()
    hass.get_state.side_effect = lambda entity, **kwargs: reading(0, old) if kwargs else None
    nom = NetImport(hass)

    assert await nom.meter(now) == (850, now)
    hass.get_state.assert_awaited_once_with(net_import.SENSOR_SETTING)
    assert open_session.call_args.kwargs["headers"] == {"Authorization": "Bearer test-token"}
    assert session.get.call_args_list == [
        call(f"http://supervisor/core/api/states/{imported}"),
        call(f"http://supervisor/core/api/states/{exported}"),
    ]

    zero["last_reported"] = old.isoformat()
    assert await nom.meter(now) is None
    assert nom.meter_problem == ("Grid power reading older than 30 s", exported)

    responses[exported].status = 404
    assert await nom.meter(now) is None
    assert nom.meter_problem == ("Grid power entity not found in Home Assistant", exported)


def test_target_accounts_for_vehicle_power_and_waits_for_feedback():
    nom = NetImport(AsyncMock())
    nom.target_w = 0
    nom.requested_at = NOW
    newer = NOW + timedelta(seconds=5)
    assert nom.target((1800, NOW), 0, 3000) == 0
    assert nom.target((1800, newer), 0, 3000) == -500
    nom.target_w = -500
    assert nom.target((1800, newer), 0, 3000) == -500
    assert nom.target((1300, newer), -500, 3000) == -1000
    assert nom.target((0, newer), -500, 3000) == -350
    assert nom.target((-400, newer), -500, 3000) == 0
    assert nom.target((1300, newer), "unavailable", 3000) == 0
    assert nom.target(None, -500, 3000) == 0


@pytest.mark.asyncio
async def test_nom_uses_existing_charger_and_stops_on_stale_meter_or_mode_exit(monkeypatch):
    monkeypatch.setenv("V2G_NOM_GRID_POWER_ENTITY", "sensor.grid")
    monkeypatch.setattr(c, "CAR_MIN_SOC_IN_PERCENT", 20)
    monkeypatch.setattr(c, "CHARGER_MAX_DISCHARGE_POWER", 3000)
    now = NOW
    monkeypatch.setattr(main_app, "get_local_now", lambda: now)
    states = {
        "input_select.charge_mode": "NoM",
        "sensor.grid": reading(1800),
        "sensor.charger_real_charging_power": "0",
    }
    hass = AsyncMock()
    hass.get_state.side_effect = lambda entity, **kwargs: states.get(entity)
    hass.run_every.return_value = "nom-timer"
    v2g = main_app.V2Gliberty(hass, Mock(), Mock())
    charger = Mock(spec=WallboxQuasar1Client)
    charger.is_car_connected.return_value = True
    charger.try_get_new_soc_in_process = False
    charger.min_discharge_power_w = WallboxQuasar1Client.CHARGE_POWER_LOWER_LIMIT
    v2g.evse_client_app = charger
    v2g.electric_vehicle = SimpleNamespace(soc=50)
    v2g.has_kicked_off = True
    v2g._V2Gliberty__clear_all_soc_chart_lines = AsyncMock()
    await v2g.set_next_action()
    tick = hass.run_every.call_args.args[0]
    assert not await v2g._V2Gliberty__set_charge_power(
        {"charge_power": 3000, "source": "schedule@00:00:00"}
    )
    await tick({})
    now += timedelta(seconds=5)
    states["sensor.grid"] = reading(1500, now)
    await tick({})
    assert charger.start_charge_with_power.await_count == 1
    now += timedelta(seconds=5)
    states["sensor.grid"] = reading(1800, now)
    await tick({})
    states["sensor.charger_real_charging_power"] = "-1380"
    now += timedelta(seconds=31)
    await tick({})
    assert charger.start_charge_with_power.await_args_list == [
        call(charge_power=0, source="NoM"),
        call(charge_power=-1380, source="NoM"),
        call(charge_power=0, source="NoM"),
    ]
    assert hass.set_state.await_args.args == ("sensor.v2g_liberty_nom_status",)
    assert hass.set_state.await_args.kwargs["state"] == "Grid power reading older than 30 s"
    assert hass.set_state.await_args.kwargs["attributes"]["meter_entity"] == "sensor.grid"

    states["sensor.grid"] = reading(0, now)
    states["sensor.charger_real_charging_power"] = "0"
    await tick({})
    assert hass.set_state.await_args.kwargs["state"] == "Monitoring net import"
    assert hass.set_state.await_args.kwargs["attributes"]["meter_entity"] is None

    states["input_select.charge_mode"] = "Stop"
    v2g.set_next_action = AsyncMock()
    await v2g._V2Gliberty__handle_charge_mode_change(
        None, None, {"state": "NoM"}, {"state": "Stop"}, {}
    )
    hass.cancel_timer.assert_any_await("nom-timer", silent=True)
    charger.start_charge_with_power.assert_awaited_with(charge_power=0, source="NoM exit")
    charger.set_inactive.assert_awaited_once()
    await tick({})
    assert charger.start_charge_with_power.await_count == 4


@pytest.mark.asyncio
async def test_selected_meter_warns_once_and_clears_after_an_unchanged_report(monkeypatch):
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    monkeypatch.setenv("V2G_NOM_GRID_POWER_ENTITY", "sensor.legacy")
    monkeypatch.setenv("V2G_NOM_METER_WARNING_SECONDS", "60")
    now = datetime.now(timezone.utc)
    stale = reading(300, now - timedelta(seconds=90))
    states = {
        "input_text.v2g_liberty_nom_grid_power_entity": "sensor.selected",
        "sensor.selected": stale,
    }
    hass = AsyncMock()
    hass.get_state.side_effect = lambda entity, **kwargs: states.get(entity)
    nom = NetImport(hass)
    await nom.check_warning({})
    await nom.check_warning({})
    hass.call_service.assert_awaited_once()
    assert hass.call_service.await_args.args == ("persistent_notification/create",)
    assert "sensor.selected" in hass.call_service.await_args.kwargs["message"]

    stale["last_reported"] = datetime.now(timezone.utc).isoformat()
    await nom.check_warning({})
    assert hass.call_service.await_args.args == ("persistent_notification/dismiss",)
