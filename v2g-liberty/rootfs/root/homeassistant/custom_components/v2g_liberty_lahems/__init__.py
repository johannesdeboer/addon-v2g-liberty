"""Register the V2G Liberty LAHEMS device and link its package entities."""

import voluptuous as vol

from homeassistant.config_entries import SOURCE_IMPORT
from homeassistant.const import Platform
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers import entity_registry as er

DOMAIN = "v2g_liberty_lahems"
NAME = "V2G Liberty LAHEMS"
TEMPLATE_ID_PREFIX = f"{DOMAIN}_"
PLATFORMS = [Platform.SENSOR]

CONFIG_SCHEMA = vol.Schema(
    {DOMAIN: {vol.Required("helpers"): {str: [cv.string]}}},
    extra=vol.ALLOW_EXTRA,
)


async def async_setup(hass, config):
    """Import the entry installed by the add-on's YAML package."""
    if DOMAIN not in config:
        return True
    hass.data[DOMAIN] = {
        (platform, unique_id)
        for platform, unique_ids in config[DOMAIN]["helpers"].items()
        for unique_id in unique_ids
    }
    if not hass.config_entries.async_entries(DOMAIN):
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_IMPORT}
            )
        )
    return True


async def async_setup_entry(hass, entry):
    """Link existing YAML entities without moving their IDs or providers."""
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, DOMAIN)},
        name=NAME,
        model="Bidirectional EV charger",
    )
    registry = er.async_get(hass)
    helpers = hass.data.get(DOMAIN, set())

    @callback
    def attach(entity):
        if (
            entity is None
            or entity.device_id is not None
            or entity.config_entry_id is not None
        ):
            return
        if (
            entity.platform == "template"
            and entity.unique_id.startswith(TEMPLATE_ID_PREFIX)
        ) or (entity.platform, entity.unique_id) in helpers:
            registry.async_update_entity(entity.entity_id, device_id=device.id)

    @callback
    def entity_updated(event):
        if event.data["action"] != "remove":
            attach(registry.async_get(event.data["entity_id"]))

    entry.async_on_unload(
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, entity_updated)
    )
    for entity in list(registry.entities.values()):
        attach(entity)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass, entry):
    """Unload the energy sensors."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data()
    return True
