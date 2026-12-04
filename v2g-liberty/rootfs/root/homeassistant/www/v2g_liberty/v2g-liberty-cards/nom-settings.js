const ENTITY = "input_text.v2g_liberty_nom_grid_power_entity";

class NomSettings extends HTMLElement {
  setConfig() {}

  connectedCallback() {
    if (this.card) return;
    this.card = document.createElement("ha-card");
    this.card.header = "NoM";
    const body = document.createElement("div");
    body.className = "card-content";
    this.message = document.createElement("p");
    this.message.setAttribute("role", "status");
    this.message.textContent = "Choose a whole-home net power sensor in W or kW.";
    body.append(this.message);
    this.card.append(body);
    this.append(this.card);
    this.loadPicker(body);
  }

  async loadPicker(body) {
    try {
      if (!customElements.get("ha-form")) {
        const helpers = await window.loadCardHelpers();
        helpers.createCardElement({type: "entity", entity: ENTITY});
        await customElements.whenDefined("hui-entity-card");
        await customElements.get("hui-entity-card").getConfigElement();
      }
      this.picker = document.createElement("ha-form");
      this.picker.computeLabel = () => "Grid power sensor";
      this.picker.addEventListener("value-changed", async (event) => {
        const value = event.detail.value?.sensor ?? "";
        if (!this._hass?.states[ENTITY] || value === this.selected) return;
        try {
          await this._hass.callService("input_text", "set_value", {entity_id: ENTITY, value});
          this.message.textContent = value
            ? "Grid sensor saved." : "Using the add-on fallback or V2G grid connection settings.";
        } catch {
          this.picker.data = {sensor: this.selected};
          this.message.textContent = "Could not save the grid sensor.";
        }
      });
      body.prepend(this.picker);
      this.hass = this._hass;
    } catch {
      this.message.textContent = "The entity picker could not load. Reload this dashboard.";
    }
  }

  set hass(hass) {
    this._hass = hass;
    if (!this.picker || !hass) return;
    const state = hass.states[ENTITY]?.state;
    this.selected = state?.startsWith("sensor.") ? state : "";
    this.picker.hass = hass;
    this.picker.disabled = state == null || state === "unavailable";
    if (!this.picker.schema?.length) {
      const include_entities = Object.values(hass.states).filter(item =>
        item.entity_id.startsWith("sensor.") && ["W", "kW"].includes(item.attributes.unit_of_measurement)
      ).map(item => item.entity_id);
      this.picker.schema = [{name: "sensor", selector: {entity: {include_entities, filter: [{domain: "sensor"}]}}}];
    }
    if (this.picker.data?.sensor !== this.selected) this.picker.data = {sensor: this.selected};
    if (this.picker.disabled) this.message.textContent = "Restart Home Assistant to load the NoM settings helper.";
  }
}

customElements.define("v2g-liberty-nom-settings", NomSettings);
