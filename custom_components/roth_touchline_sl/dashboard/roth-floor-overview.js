// Floor drafts go through Home Assistant; never accept transport or address settings.
const modes = ['Off', 'Max temperature protection', 'Comfort'];
const create = (tag, text) => {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  return element;
};

class RothFloorOverview extends HTMLElement {
  setConfig(config) {
    if (!Array.isArray(config?.entities) || !config.entities.length ||
        config.entities.some((id) => typeof id !== 'string' || !/^sensor\.[a-z0-9_]+$/.test(id))) {
      throw new Error('Configure existing Roth floor sensor entity IDs.');
    }
    this._entities = [...new Set(config.entities)];
    this._draft = null;
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._draft) this._render();
  }

  _render() {
    if (!this._entities || !this._hass) return;
    const card = create('ha-card');
    const body = create('div');
    body.style.padding = '16px';
    card.append(body);
    body.append(create('h2', 'Roth floor overview'));
    if (this._draft) {
      this._renderDraft(body);
    } else {
      for (const id of this._entities) {
        const state = this._hass.states[id];
        const attrs = state?.attributes;
        if (attrs?.source_profile !== 'owner_rtu_over_tcp' || attrs.measurement_kind !== 'floor_measured') continue;
        const row = create('div');
        const value = ['unknown', 'unavailable'].includes(state.state)
          ? state.state : `${state.state} ${attrs.unit_of_measurement ?? ''}`.trim();
        const button = create('button', value);
        button.type = 'button';
        button.setAttribute('aria-label', `Show floor settings: ${attrs.friendly_name || id}`);
        button.addEventListener('click', async () => {
          const draft = { id, name: attrs.friendly_name || id, mode: modes.indexOf(attrs.floor_mode),
            upper: attrs.floor_upper_limit_available === true ? String(attrs.floor_upper_limit_c ?? '') : '',
            lower: attrs.floor_lower_limit_available === true ? String(attrs.floor_lower_limit_c ?? '') : '',
            busy: attrs.floor_apply_available === true, token: null };
          this._draft = draft;
          this._render();
          if (!draft.busy) return;
          try {
            const snapshot = await this._service('floor_snapshot', { entity_id: id });
            if (this._draft !== draft) return;
            const allowedModes = snapshot.allowed_modes;
            if (!Array.isArray(allowedModes) || !allowedModes.includes(snapshot.mode) ||
                allowedModes.some((mode) => !Number.isInteger(mode) || !modes[mode]) ||
                new Set(allowedModes).size !== allowedModes.length) {
              throw new Error('No verified floor modes for this zone.');
            }
            const field = snapshot.editable_field;
            if (field !== undefined && !['mode', 'upper', 'lower'].includes(field)) {
              throw new Error('No verified editable floor field for this zone.');
            }
            Object.assign(draft, { token: snapshot.token, mode: snapshot.mode, allowedModes, field,
              upper: String(snapshot.upper ?? ''), lower: String(snapshot.lower ?? '') });
          } catch (error) {
            draft.message = error.message || 'Could not read a fresh floor snapshot.';
          } finally {
            draft.busy = false;
            if (this._draft === draft) this._render();
          }
        });
        row.append(create('span', `${attrs.friendly_name || id} `), button);
        body.append(row);
      }
    }
    this.replaceChildren(card);
  }

  async _service(service, service_data) {
    const result = await this._hass.callWS({ type: 'call_service', domain: 'roth_touchline_sl',
      service, service_data, return_response: true });
    return result.response;
  }

  async _apply(draft) {
    if (this._draft !== draft || !draft.token || draft.busy || !draft.allowedModes?.includes(draft.mode)) return;
    const data = { entity_id: draft.id, token: draft.token };
    if (draft.field) data.field = draft.field;
    if (draft.field === 'mode') data.value = draft.mode;
    if (!draft.field) data.mode = draft.mode;
    const inputs = draft.field ? (draft.field === 'mode' ? [] : [draft.field]) :
      (draft.mode === 2 ? ['upper', 'lower'] : draft.mode === 1 ? ['upper'] : []);
    for (const field of inputs) {
      if (!draft[field].trim() || !Number.isFinite(Number(draft[field]))) {
        draft.message = 'Enter all applicable temperatures.';
        this._render();
        return;
      }
      data[draft.field ? 'value' : field] = Number(draft[field]);
    }
    draft.token = null; // No automatic replay; open a new draft to try again.
    draft.busy = true;
    draft.applying = true;
    this._render();
    try {
      const result = await this._service('apply_floor', data);
      draft.message = Object.entries(result.fields).map(([field, state]) =>
        `${field}: ${state.status.replace('_', ' ')}${state.observed == null ? '' : ` (${state.observed})`}`
      ).join(' · ') || 'No changes needed.';
    } catch (error) {
      draft.message = error.message || 'Floor change could not be confirmed.';
    } finally {
      draft.busy = false;
      draft.applying = false;
      if (this._draft === draft) this._render();
    }
  }

  _renderDraft(body) {
    const draft = this._draft;
    body.append(create('h3', draft.name));
    const label = create('label', 'Mode ');
    const select = create('select');
    (draft.allowedModes ?? [-1, 0, 1, 2]).forEach((mode) => {
      const option = create('option', modes[mode] ?? 'Unknown');
      option.value = String(mode);
      option.disabled = mode === -1;
      select.append(option);
    });
    select.value = String(draft.mode);
    select.disabled = draft.busy || (draft.field !== undefined && draft.field !== 'mode');
    select.addEventListener('change', () => { draft.mode = Number(select.value); this._render(); });
    label.append(select);
    body.append(label);
    for (const [field, title, active] of [['upper', 'Upper (°C)', draft.mode > 0],
                                          ['lower', 'Lower (°C)', draft.mode === 2]]) {
      const fieldLabel = create('label', `${title} `);
      const input = create('input');
      input.inputMode = 'decimal';
      input.disabled = !active || draft.busy || (draft.field !== undefined && draft.field !== field);
      input.value = active ? draft[field] : '';
      input.addEventListener('input', () => { draft[field] = input.value; });
      fieldLabel.append(input);
      body.append(fieldLabel);
    }
    const apply = create('button', 'Apply');
    apply.type = 'button';
    apply.disabled = !draft.token || draft.busy || !draft.allowedModes?.includes(draft.mode);
    if (!apply.disabled) apply.addEventListener('click', () => this._apply(draft));
    const cancel = create('button', 'Cancel');
    cancel.type = 'button';
    cancel.disabled = draft.applying === true;
    cancel.addEventListener('click', () => { this._draft = null; this._render(); });
    const status = draft.message || (draft.busy ? 'Waiting for floor readback…' : draft.token ? '' :
      'Apply is unavailable without permission and a verified floor binding.');
    body.append(apply, cancel, create('p', status));
  }
}

if (!customElements.get('roth-floor-overview')) {
  customElements.define('roth-floor-overview', RothFloorOverview);
}
