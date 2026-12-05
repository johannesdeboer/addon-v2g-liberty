"""Load the one V2G Liberty app managed by the Home Assistant package."""

from homeassistant.config_entries import ConfigFlow

from . import DOMAIN, NAME


class V2GLibertyConfigFlow(ConfigFlow, domain=DOMAIN):
    """Import the add-on's package configuration."""

    async def async_step_import(self, user_input):
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=NAME, data={})
