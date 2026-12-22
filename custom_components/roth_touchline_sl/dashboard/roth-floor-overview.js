// This card displays measured temperatures and independently read settings.
const modeLabels = new Map([
  ['off', 'Off'], ['protection', 'Max temperature protection'], ['comfort', 'Comfort'],
]);
const create = (tag, text) => {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  return element;
};

const formatLimit = (value, unit) => Number.isFinite(value) ? `${value} ${unit}` : 'Unknown';

class RothFloorOverview extends HTMLElement {
  setConfig(config) {
    if (!Array.isArray(config?.entities) || !config.entities.length ||
        config.entities.some((id) => typeof id !== 'string' || !/^sensor\.[a-z0-9_]+$/.test(id))) {
      throw new Error('Configure existing Roth floor sensor entity IDs.');
    }
    this._entities = [...new Set(config.entities)];
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  _render() {
    if (!this._entities || !this._hass) return;
    const card = create('ha-card');
    const body = create('div');
    body.style.padding = '16px';
    card.append(body);
    body.append(create('h2', 'Roth floor overview'));
    for (const id of this._entities) {
      const state = this._hass.states[id];
      const attrs = state?.attributes;
      if (attrs?.source_profile !== 'rtu_over_tcp' || attrs.measurement_kind !== 'floor_measured') continue;
      const row = create('section');
      const unit = attrs.temperature_unit ?? '°C';
      const temperature = ['unknown', 'unavailable'].includes(state.state)
        ? state.state : `${state.state} ${attrs.unit_of_measurement ?? unit}`;
      row.append(create('h3', attrs.friendly_name || id));
      row.append(create('p', `Floor temperature: ${temperature}`));
      row.append(create('p', `Mode: ${modeLabels.get(attrs.floor_mode) ?? 'Unknown'}`));
      row.append(create('p', `Upper limit: ${formatLimit(attrs.floor_upper_limit, unit)}`));
      row.append(create('p', `Lower limit: ${formatLimit(attrs.floor_lower_limit, unit)}`));
      body.append(row);
    }
    this.replaceChildren(card);
  }
}

if (!customElements.get('roth-floor-overview')) {
  customElements.define('roth-floor-overview', RothFloorOverview);
}
