"""Switching the charge mode in quick succession.

The driver's last call of set_active and set_inactive wins, but the two
handlers for the mode change overtook each other before they got there: the
Stop handler first waited for the chart and the schedule timers, while the
Automatic handler went almost straight to set_active. Stop followed at once
by Automatic so left the driver inactive under Automatic, refusing every
command of the schedule. The handlers now call the driver before their
first await.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from apps.v2g_liberty.main_app import V2Gliberty
from apps.v2g_liberty.grid_connection.net_import import MODE as NOM_MODE


def _app(mode_now: str) -> V2Gliberty:
    hass = AsyncMock()
    hass.log = MagicMock()
    hass.get_state = AsyncMock(return_value=mode_now)
    return V2Gliberty(hass=hass, event_bus=MagicMock(), notifier=MagicMock())


def _set_unavailable(app) -> bool:
    return any(
        call.args == ("sensor.current_scheduled_charging_power",)
        and call.kwargs.get("state") == "unavailable"
        for call in app.hass.set_state.await_args_list
    )


async def _a_while():
    await asyncio.sleep(0.01)


def _quiet(app):
    """Everything around the handler that is not under test."""
    return (
        patch.object(app, "set_next_action", AsyncMock()),
        patch.object(app, "_V2Gliberty__clear_all_soc_chart_lines", _a_while),
        patch.object(app, "_V2Gliberty__cancel_charging_timers", _a_while),
        patch.object(app, "_V2Gliberty__reset_no_new_schedule", AsyncMock()),
    )


@pytest.mark.asyncio
async def test_stop_then_automatic_leaves_the_driver_active():
    app = _app(mode_now="Automatic")
    calls = []
    app.evse_client_app = MagicMock()
    app.evse_client_app.set_inactive = AsyncMock(
        side_effect=lambda: calls.append("set_inactive")
    )
    app.evse_client_app.set_active = AsyncMock(
        side_effect=lambda: calls.append("set_active")
    )

    handle = app._V2Gliberty__handle_charge_mode_change
    p1, p2, p3, p4 = _quiet(app)
    with p1, p2, p3, p4:
        await asyncio.gather(
            handle(None, None, {"state": "Automatic"}, {"state": "Stop"}, {}),
            handle(None, None, {"state": "Stop"}, {"state": "Automatic"}, {}),
        )

    assert calls == ["set_inactive", "set_active"]
    # The Stop handler finishes last, under Automatic: the scheduled power
    # is no longer its to blank.
    assert not _set_unavailable(app)


@pytest.mark.asyncio
async def test_stop_blanks_the_scheduled_power():
    app = _app(mode_now="Stop")
    app.evse_client_app = MagicMock()
    app.evse_client_app.set_inactive = AsyncMock()
    handle = app._V2Gliberty__handle_charge_mode_change
    p1, p2, p3, p4 = _quiet(app)
    with p1, p2, p3, p4:
        await handle(None, None, {"state": "Automatic"}, {"state": "Stop"}, {})
    assert _set_unavailable(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule_already_sent", [False, True])
async def test_nom_exit_only_zeros_an_outstanding_nom_command(schedule_already_sent):
    app = _app(mode_now="Automatic")
    app.evse_client_app = MagicMock(start_charge_with_power=AsyncMock())
    app._requested_power_mode = NOM_MODE
    app._nom_timer = "nom-timer"
    cancelling = asyncio.Event()
    cancelled = asyncio.Event()

    async def cancel_timer(hass, timer):
        assert timer == "nom-timer"
        cancelling.set()
        await cancelled.wait()

    handle = app._V2Gliberty__handle_charge_mode_change
    p1, p2, p3, p4 = _quiet(app)
    with p1, p2, p3, p4, patch(
        "apps.v2g_liberty.main_app.cancel_timer_silent", cancel_timer
    ):
        exit_nom = asyncio.create_task(
            handle(None, None, {"state": NOM_MODE}, {"state": "Automatic"}, {})
        )
        await asyncio.wait_for(cancelling.wait(), timeout=1)
        if schedule_already_sent:
            await app._V2Gliberty__set_charge_power(
                {"charge_power": 1600, "source": "schedule@12:00:00"}
            )
        cancelled.set()
        await exit_nom

    assert app._nom_timer is None
    app.evse_client_app.start_charge_with_power.assert_awaited_once_with(
        charge_power=1600 if schedule_already_sent else 0,
        source="schedule@12:00:00" if schedule_already_sent else "NoM exit",
    )


@pytest.mark.asyncio
async def test_nom_then_stop_then_automatic_does_not_send_a_late_zero():
    app = _app(mode_now="Automatic")
    app.evse_client_app = MagicMock(
        set_inactive=AsyncMock(),
        set_active=AsyncMock(),
        start_charge_with_power=AsyncMock(),
    )
    app._requested_power_mode = NOM_MODE
    handle = app._V2Gliberty__handle_charge_mode_change
    p1, p2, p3, p4 = _quiet(app)
    with p1, p2, p3, p4, patch(
        "apps.v2g_liberty.main_app.cancel_timer_silent", AsyncMock()
    ):
        await asyncio.gather(
            handle(None, None, {"state": NOM_MODE}, {"state": "Stop"}, {}),
            handle(None, None, {"state": "Stop"}, {"state": "Automatic"}, {}),
        )

    app.evse_client_app.set_inactive.assert_awaited_once()
    app.evse_client_app.set_active.assert_awaited_once()
    app.evse_client_app.start_charge_with_power.assert_not_awaited()
    assert not _set_unavailable(app)
