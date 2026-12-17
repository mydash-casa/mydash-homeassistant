// Alexa's own words where its category code reads badly; any other code is spelled out.
const TYPE_LABELS = { SMARTPLUG: 'Plug', ACTIVITY_TRIGGER: 'Scene', SCENE_TRIGGER: 'Scene', TV: 'TV', SMARTLOCK: 'Lock' };

function typeLabel(category) {
  if (TYPE_LABELS[category]) return TYPE_LABELS[category];
  const words = category.toLowerCase().replaceAll('_', ' ');
  return words.charAt(0).toUpperCase() + words.slice(1);
}

// Every device sits under its room, so a room's buttons act on exactly what the owner sees under its title.
function deviceSections(devices, sort) {
  const byName = (a, b) => a.name.localeCompare(b.name);
  if (sort !== 'area') return [{ title: 'All devices', devices: [...devices].sort(byName) }];
  const areas = [...new Set(devices.map(device => device.area))].sort((a, b) => (!a) - (!b) || a.localeCompare(b));
  return areas.map(area => ({ title: area || 'No area', devices: devices.filter(device => device.area === area).sort(byName) }));
}

// Long enough to read the confirmation before clicking it again.
const CONFIRM_WINDOW_MS = 10000;

const SHOW_FILTERS = { all: () => true, in: device => device.exposed, out: device => !device.exposed };

function shownDevices(devices, query, show) {
  return devices.filter(device => SHOW_FILTERS[show](device)
    && `${device.name} ${device.area} ${device.entity_id}`.toLowerCase().includes(query));
}

class MyDashPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this.devices = [];
    this.limit = null;
    this.exposedCount = 0;
    this.query = '';
    this.sort = 'area';
    this.show = 'all';
    this.confirming = null;
    this.saving = false;
    this.loads = 0;
    this.entryId = null;
    this.entries = [];
    this.loadError = '';
    this.saveError = '';
    this.shadowRoot.innerHTML = `
      <style>
        :host { display:block; height:100%; overflow:auto; color:var(--primary-text-color); background:var(--primary-background-color); font-family:var(--paper-font-body1_-_font-family, sans-serif); }
        header { display:flex; align-items:center; gap:16px; padding:12px 20px; border-bottom:1px solid var(--divider-color); }
        h1 { font-size:22px; margin:0; } main { max-width:960px; margin:auto; padding:24px; }
        .toolbar { display:flex; flex-wrap:wrap; align-items:center; gap:16px; margin:20px 0; }
        .search { flex:1; min-width:180px; } input[type=search] { width:100%; }
        input, select, button { font:inherit; color:var(--primary-text-color); background:var(--card-background-color); padding:10px; border:1px solid var(--divider-color); border-radius:6px; }
        /* Drawn like Home Assistant's own switches; still a checkbox underneath, so keyboard and screen readers work. */
        input.switch { appearance:none; position:relative; width:36px; height:14px; padding:0; margin:0 4px; border:0; border-radius:7px; cursor:pointer; background:var(--switch-unchecked-track-color, var(--disabled-text-color)); transition:background .15s; }
        input.switch::before { content:''; position:absolute; top:-3px; left:-4px; width:20px; height:20px; border-radius:50%; background:var(--switch-unchecked-button-color, #fafafa); box-shadow:0 1px 3px rgba(0,0,0,.4); transition:transform .15s, background .15s; }
        input.switch:checked { background:var(--switch-checked-track-color, var(--primary-color)); }
        input.switch:checked::before { transform:translateX(24px); background:var(--switch-checked-button-color, var(--primary-color)); }
        input.switch:focus-visible { outline:2px solid var(--primary-color); outline-offset:4px; }
        input.switch:disabled { cursor:default; }
        label { display:flex; align-items:center; gap:8px; } .search { display:grid; gap:6px; }
        article { display:grid; grid-template-columns:minmax(0,1fr) auto 160px; align-items:center; gap:20px; padding:16px; background:var(--card-background-color); border:1px solid var(--divider-color); border-radius:10px; margin:10px 0; }
        .name { font-weight:600; overflow-wrap:anywhere; } .area { opacity:.75; margin-top:4px; } h2 { font-size:18px; margin:24px 0 12px; }
        a { color:var(--primary-color); } #error { color:var(--error-color, #c62828); } [hidden] { display:none!important; }
        .section-head { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:12px; margin:24px 0 12px; } .section-head h2 { margin:0; }
        #all-actions { display:flex; flex-wrap:wrap; align-items:center; gap:12px; } .bulk { display:flex; gap:8px; } .bulk button { padding:6px 12px; }
        #limit { line-height:1.6; } button { cursor:pointer; } :disabled { opacity:.55; }
        @media(max-width:600px) { main { padding:16px; } article { grid-template-columns:1fr; gap:12px; } .toolbar { align-items:stretch; } }
      </style>
      <header><ha-menu-button></ha-menu-button><h1>MyDash</h1></header>
      <main><p>Choose which devices Alexa can use and how they appear.</p>
        <div id="limit" hidden><span id="counter"></span> <span id="reason" hidden>Device limit reached.</span> <a href="https://app.mydash.casa/account/billing/plans" target="_blank" rel="noopener">View plans</a></div>
        <div class="toolbar"><label class="search">Search devices<input id="search" type="search" placeholder="Name or area"></label>
        <label id="account-field" hidden>Account<select id="account"></select></label>
        <label>Show<select id="show"><option value="all">All</option><option value="in">In Alexa</option><option value="out">Not in Alexa</option></select></label>
        <label>Sort by<select id="sort"><option value="area">Area</option><option value="name">Name</option></select></label><button id="refresh">Refresh</button></div>
        <p id="error" role="alert"></p><div id="all-actions"></div><div id="rows" aria-live="polite"></div>
      </main>`;
    this.shadowRoot.querySelector('#search').addEventListener('input', event => {
      this.query = event.target.value.toLowerCase();
      this.renderRows();
    });
    this.shadowRoot.querySelector('#sort').addEventListener('change', event => {
      this.sort = event.target.value;
      this.renderRows();
    });
    this.shadowRoot.querySelector('#show').addEventListener('change', event => {
      this.show = event.target.value;
      this.renderRows();
    });
    this.shadowRoot.querySelector('#refresh').addEventListener('click', () => this.load());
    this.shadowRoot.querySelector('#account').addEventListener('change', event => this.chooseAccount(event.target.value));
  }

  set hass(value) {
    const first = !this._hass || this._hass.connection !== value.connection;
    this._hass = value;
    this.shadowRoot.querySelector('ha-menu-button').hass = value;
    if (first) this.load();
  }

  set narrow(value) { this.shadowRoot.querySelector('ha-menu-button').narrow = value; }
  set panel(value) { this._panel = value; }

  connectedCallback() {
    this.timer = setInterval(() => this.load(), 15000);
    if (this._hass) this.load();
  }

  disconnectedCallback() { clearInterval(this.timer); }

  // Each load is numbered so a slower, older answer never overwrites a newer one (a poll racing a save).
  async load() {
    if (!this._hass) return;
    const load = ++this.loads;
    try {
      const result = await this._hass.connection.sendMessagePromise({ type: 'mydash/devices', ...this.account() });
      if (load !== this.loads) return;
      this.devices = result.devices;
      this.limit = result.limit;
      this.exposedCount = result.exposed_count;
      this.entryId = result.entry_id;
      this.entries = result.entries;
      this.loadError = '';
    } catch (error) {
      this.loadError = error.message || 'Could not load devices. Try Refresh.';
    } finally {
      this.renderAccounts();
      this.renderRows();
    }
  }

  // The previous account's rows go at once, so no click can reach the wrong account while the new list loads.
  chooseAccount(entryId) {
    this.entryId = entryId;
    this.devices = [];
    this.saveError = '';
    this.renderRows();
    this.load();
  }

  account() {
    return this.entryId ? { entry_id: this.entryId } : {};
  }

  update(entityId, change) {
    return this.save({ type: 'mydash/devices/update', ...this.account(), update: { entity_id: entityId, ...change } });
  }

  bulk(entityIds, exposed) {
    return this.save({ type: 'mydash/devices/bulk', ...this.account(), entity_ids: entityIds, exposed });
  }

  async save(message) {
    if (this.saving) return;
    this.saving = true;
    this.confirming = null;
    this.saveError = '';
    this.renderRows();
    try {
      await this._hass.connection.sendMessagePromise(message);
    } catch (error) {
      // Kept apart from load errors so the refresh after a refused save does not wipe the reason.
      this.saveError = error.message || 'Could not save. Try again.';
    } finally {
      this.saving = false;
    }
    await this.load();
  }

  // "Add all" and "Remove all" for a room, or for every device shown; removing asks for a second click,
  // because taking devices out of Alexa breaks the routines and groups that use them.
  bulkButtons(key, devices) {
    const actions = document.createElement('div');
    actions.className = 'bulk';
    const addable = devices.filter(device => device.available && !device.exposed).map(device => device.entity_id);
    const removable = devices.filter(device => device.exposed).map(device => device.entity_id);
    const add = this.textElement('button', 'Add all');
    add.disabled = this.saving || !addable.length;
    add.addEventListener('click', () => this.bulk(addable, true));
    // The pending removal is bound to the account and the exact devices it names, so a new account, search,
    // filter or refreshed list never inherits it.
    const pending = `${this.entryId}|${key}|${removable.join(',')}`;
    const confirming = this.confirming === pending;
    const remove = this.textElement('button', confirming ? `Confirm: remove ${removable.length}` : 'Remove all');
    remove.disabled = this.saving || !removable.length;
    remove.addEventListener('click', () => confirming ? this.bulk(removable, false) : this.askToConfirm(pending));
    actions.append(add, remove);
    return actions;
  }

  askToConfirm(key) {
    this.confirming = key;
    this.renderRows();
    setTimeout(() => {
      if (this.confirming !== key) return;
      this.confirming = null;
      this.renderRows();
    }, CONFIRM_WINDOW_MS);
  }

  renderAccounts() {
    const field = this.shadowRoot.querySelector('#account-field');
    field.hidden = this.entries.length < 2;
    if (field.hidden) return;
    const select = this.shadowRoot.querySelector('#account');
    select.replaceChildren(...this.entries.map(entry => {
      const option = this.textElement('option', entry.title);
      option.value = entry.entry_id;
      return option;
    }));
    select.value = this.entryId;
  }

  renderRows() {
    this.shadowRoot.querySelector('#error').textContent = this.saveError || this.loadError;
    const limited = this.limit !== null;
    const full = limited && this.exposedCount >= this.limit;
    this.shadowRoot.querySelector('#limit').hidden = !limited;
    this.shadowRoot.querySelector('#counter').textContent = `${this.exposedCount} of ${this.limit} devices`;
    this.shadowRoot.querySelector('#reason').hidden = !full;
    const rows = this.shadowRoot.querySelector('#rows');
    rows.replaceChildren();
    const visible = shownDevices(this.devices, this.query, this.show);
    this.shadowRoot.querySelector('#all-actions').replaceChildren(this.textElement('span', 'Every device shown:'), this.bulkButtons('*', visible));
    for (const section of deviceSections(visible, this.sort)) {
      const head = document.createElement('div');
      head.className = 'section-head';
      head.append(this.textElement('h2', section.title), this.bulkButtons(section.title, section.devices));
      rows.append(head);
      for (const device of section.devices) rows.append(this.deviceRow(device, full));
    }
    if (!visible.length) rows.append(this.textElement('p', 'No devices found.'));
  }

  textElement(tag, text) {
    const element = document.createElement(tag);
    element.textContent = text;
    return element;
  }

  deviceRow(device, full) {
    const row = document.createElement('article');
    const info = document.createElement('div');
    const name = this.textElement('div', device.name);
    name.className = 'name';
    const area = this.textElement('div', device.area || 'No area');
    area.className = 'area';
    info.append(name, area);
    const toggleLabel = this.textElement('label', 'Alexa');
    const toggle = document.createElement('input');
    toggle.type = 'checkbox';
    toggle.className = 'switch';
    toggle.setAttribute('role', 'switch');
    toggle.checked = device.exposed;
    toggle.disabled = this.saving || (!device.exposed && full);
    toggle.setAttribute('aria-label', `Alexa: ${device.name}`);
    toggle.title = !device.exposed && full ? 'Device limit reached. View plans to add more.' : '';
    toggle.addEventListener('change', () => this.update(device.entity_id, { exposed: toggle.checked }));
    toggleLabel.append(toggle);
    row.append(info, toggleLabel);
    if (!device.available) {
      row.append(this.textElement('span', 'No longer in Home Assistant'));
      return row;
    }
    if (!device.types.length) {
      row.append(this.textElement('span', typeLabel(device.type)));
      return row;
    }
    const typeField = this.textElement('label', 'Type');
    const select = document.createElement('select');
    for (const type of device.types) {
      const option = this.textElement('option', typeLabel(type));
      option.value = type;
      select.append(option);
    }
    select.value = device.type;
    select.disabled = this.saving;
    select.setAttribute('aria-label', `Type: ${device.name}`);
    select.addEventListener('change', () => this.update(device.entity_id, { type: select.value }));
    typeField.append(select);
    row.append(typeField);
    return row;
  }
}

if (!customElements.get('mydash-panel')) customElements.define('mydash-panel', MyDashPanel);
