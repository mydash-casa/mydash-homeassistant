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
// Home Assistant's own components when it has loaded them, so the page looks like the rest of the app;
// it loads some only on demand, so each control falls back to a plain element drawn with its colors.
function haElement(tags, fallback) {
  const tag = tags.find(name => customElements.get(name)) || fallback;
  return document.createElement(tag);
}

function haButton(text) {
  const button = haElement(['ha-button'], 'button');
  button.textContent = text;
  button.setAttribute('appearance', 'plain');
  button.setAttribute('size', 'small');
  return button;
}

function haSwitch(label) {
  const toggle = haElement(['ha-switch'], 'input');
  if (toggle.tagName === 'INPUT') {
    toggle.type = 'checkbox';
    toggle.className = 'switch';
    toggle.setAttribute('role', 'switch');
  }
  toggle.setAttribute('aria-label', label);
  return toggle;
}

// ha-select reports a choice with a "selected" event; a plain select with "change".
function haSelect(label, choices, value, onChange, ariaLabel = label) {
  const select = haElement(['ha-select'], 'select');
  select.setAttribute('aria-label', ariaLabel);
  if (select.tagName === 'SELECT') {
    for (const [choice, text] of choices) {
      const option = document.createElement('option');
      option.textContent = text;
      option.value = choice;
      select.append(option);
    }
    select.value = value;
    select.addEventListener('change', () => onChange(select.value));
    const field = document.createElement('label');
    field.className = 'field';
    field.append(document.createTextNode(label), select);
    return { field, select };
  }
  select.label = label;
  select.options = choices.map(([choice, text]) => ({ value: choice, label: text }));
  select.value = value;
  // ha-select only reports the pick; it shows it once told to.
  select.addEventListener('selected', event => {
    select.value = event.detail.value;
    onChange(event.detail.value);
  });
  return { field: select, select };
}

function haSearch(onInput) {
  const search = haElement(['ha-input-search', 'ha-input'], 'input');
  search.id = 'search';
  search.setAttribute('placeholder', 'Search by name or area');
  search.setAttribute('aria-label', 'Search devices');
  search.setAttribute('appearance', 'outlined');
  if (search.tagName === 'INPUT') search.type = 'search';
  search.addEventListener('input', () => onInput(search.value || ''));
  return search;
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
        /* ha-panel-custom already pads custom pages by the phone's top inset, and the top bar adds it again. */
        :host { display:block; margin-top:calc(-1 * var(--safe-area-inset-top, 0px)); height:calc(100% + var(--safe-area-inset-top, 0px)); color:var(--primary-text-color); background:var(--primary-background-color); font-family:var(--ha-font-family-body, var(--paper-font-body1_-_font-family, sans-serif)); font-size:var(--ha-font-size-m, 14px); }
        main { max-width:1040px; margin:0 auto; padding:16px; box-sizing:border-box; }
        .intro { color:var(--secondary-text-color); margin:0 0 16px; }
        .toolbar { display:flex; flex-wrap:wrap; align-items:center; gap:12px; margin-bottom:16px; }
        #search { flex:1 1 240px; }
        input, select, button { font:inherit; color:var(--primary-text-color); background:var(--card-background-color); padding:8px 12px; border:1px solid var(--divider-color); border-radius:var(--ha-border-radius-md, 8px); }
        button { cursor:pointer; color:var(--primary-color); border-color:transparent; background:none; font-weight:var(--ha-font-weight-medium, 500); }
        .field { display:grid; gap:4px; color:var(--secondary-text-color); font-size:var(--ha-font-size-s, 12px); }
        /* Drawn like Home Assistant's switch when its own is not loaded; still a checkbox, so keyboard and screen readers work. */
        input.switch { appearance:none; position:relative; width:36px; height:14px; padding:0; margin:0 4px; border:0; border-radius:7px; cursor:pointer; background:var(--switch-unchecked-track-color, var(--disabled-text-color)); transition:background .15s; }
        input.switch::before { content:''; position:absolute; top:-3px; left:-4px; width:20px; height:20px; border-radius:50%; background:var(--switch-unchecked-button-color, #fafafa); box-shadow:0 1px 3px rgba(0,0,0,.4); transition:transform .15s, background .15s; }
        input.switch:checked { background:var(--switch-checked-track-color, var(--primary-color)); }
        input.switch:checked::before { transform:translateX(24px); background:var(--switch-checked-button-color, var(--primary-color)); }
        input.switch:focus-visible { outline:2px solid var(--primary-color); outline-offset:4px; }
        ha-card, .card { display:block; margin-bottom:16px; }
        .card { background:var(--ha-card-background, var(--card-background-color)); border-radius:var(--ha-card-border-radius, 12px); border:1px solid var(--divider-color); }
        .card-head { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:8px; padding:12px 16px; }
        .card-head h2 { font-size:var(--ha-font-size-l, 16px); font-weight:var(--ha-font-weight-medium, 500); margin:0; }
        /* Lined up with each card's head, inside the card's border. */
        #all-actions { padding:0 17px 8px; }
        .bulk { display:flex; gap:4px; }
        .row { display:grid; grid-template-columns:minmax(0,1fr) auto auto; align-items:center; gap:16px; padding:8px 16px; border-top:1px solid var(--divider-color); min-height:56px; }
        .toggle { display:flex; align-items:center; gap:8px; color:var(--secondary-text-color); }
        /* One line per device, as tall as a type select, so every row matches; the full name shows on hover. */
        .name, .area { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; } .area, .type { color:var(--secondary-text-color); font-size:var(--ha-font-size-s, 12px); }
        .type ha-select, .type select { min-width:130px; }
        a { color:var(--primary-color); } #error { color:var(--error-color, #db4437); } [hidden] { display:none!important; }
        #limit { line-height:1.6; } :disabled { opacity:.55; }
        .empty { padding:16px; color:var(--secondary-text-color); }
        @media(max-width:600px) { main { padding:8px; } #search { flex:1 1 100%; } .row { gap:8px; } .type ha-select, .type select { min-width:0; width:112px; } }
      </style>
      <ha-top-app-bar-fixed><ha-menu-button slot="navigationIcon"></ha-menu-button><div slot="title">MyDash</div>
      <main><p class="intro">Choose which devices Alexa can use and how they appear.</p>
        <div id="limit" hidden><span id="counter"></span> <span id="reason" hidden>Device limit reached.</span> <a href="https://app.mydash.casa/account/billing/plans" target="_blank" rel="noopener">View plans</a></div>
        <div class="toolbar"></div>
        <p id="error" role="alert"></p><div id="all-actions" class="card-head"></div><div id="rows" aria-live="polite"></div>
      </main></ha-top-app-bar-fixed>`;
    this.buildToolbar();
  }

  buildToolbar() {
    const search = haSearch(text => {
      this.query = text.toLowerCase();
      this.renderRows();
    });
    this.accountField = document.createElement('span');
    this.accountField.hidden = true;
    const show = haSelect('Show', [['all', 'All'], ['in', 'In Alexa'], ['out', 'Not in Alexa']], this.show, value => {
      this.show = value;
      this.renderRows();
    });
    const sort = haSelect('Sort by', [['area', 'Area'], ['name', 'Name']], this.sort, value => {
      this.sort = value;
      this.renderRows();
    });
    const refresh = haButton('Refresh');
    refresh.id = 'refresh';
    refresh.addEventListener('click', () => this.load());
    this.shadowRoot.querySelector('.toolbar').append(search, this.accountField, show.field, sort.field, refresh);
  }

  set hass(value) {
    const first = !this._hass || this._hass.connection !== value.connection;
    this._hass = value;
    this.shadowRoot.querySelector('ha-menu-button').hass = value;
    if (first) this.load();
  }

  set narrow(value) {
    this.shadowRoot.querySelector('ha-menu-button').narrow = value;
    this.shadowRoot.querySelector('ha-top-app-bar-fixed').narrow = value;
  }

  set panel(value) { this._panel = value; }
  connectedCallback() {
    this.timer = setInterval(() => this.load(), 15000);
    if (this._hass) this.load();
  }

  disconnectedCallback() { clearInterval(this.timer); }

  // Each load is numbered so a slower, older answer never overwrites a newer one (a poll racing a save).
  // A poll that brings nothing new leaves the rows alone: redrawing them closes a menu the owner has open.
  async load({ redraw = false } = {}) {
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
      this.drawIfChanged(redraw);
    }
  }

  drawIfChanged(redraw) {
    if (!redraw && this.snapshot() === this.shown) return;
    this.renderAccounts();
    this.renderRows();
  }

  snapshot() {
    return JSON.stringify([this.devices, this.limit, this.exposedCount, this.entryId, this.entries, this.loadError]);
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
    // Always redrawn: the controls were disabled while saving, even if the list comes back the same.
    await this.load({ redraw: true });
  }

  // "Add all" and "Remove all" for a room, or for every device shown; removing asks for a second click,
  // because taking devices out of Alexa breaks the routines and groups that use them.
  bulkButtons(key, devices) {
    const actions = document.createElement('div');
    actions.className = 'bulk';
    const addable = devices.filter(device => device.available && !device.exposed).map(device => device.entity_id);
    const removable = devices.filter(device => device.exposed).map(device => device.entity_id);
    const add = haButton('Add all');
    add.disabled = this.saving || !addable.length;
    add.addEventListener('click', () => this.bulk(addable, true));
    // The pending removal is bound to the account and the exact devices it names, so a new account, search,
    // filter or refreshed list never inherits it.
    const pending = `${this.entryId}|${key}|${removable.join(',')}`;
    const confirming = this.confirming === pending;
    const remove = haButton(confirming ? `Confirm: remove ${removable.length}` : 'Remove all');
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
    this.accountField.hidden = this.entries.length < 2;
    if (this.accountField.hidden) return;
    const choices = this.entries.map(entry => [entry.entry_id, entry.title]);
    const account = haSelect('Account', choices, this.entryId, value => this.chooseAccount(value));
    account.select.id = 'account';
    this.accountField.replaceChildren(account.field);
  }

  // Every draw records what it drew, whichever path called it, so a later load compares against the screen.
  renderRows() {
    this.shown = this.snapshot();
    this.shadowRoot.querySelector('#error').textContent = this.saveError || this.loadError;
    const limited = this.limit !== null;
    const full = limited && this.exposedCount >= this.limit;
    this.shadowRoot.querySelector('#limit').hidden = !limited;
    this.shadowRoot.querySelector('#counter').textContent = `${this.exposedCount} of ${this.limit} devices`;
    this.shadowRoot.querySelector('#reason').hidden = !full;
    const rows = this.shadowRoot.querySelector('#rows');
    rows.replaceChildren();
    const visible = shownDevices(this.devices, this.query, this.show);
    this.shadowRoot.querySelector('#all-actions').replaceChildren(this.textElement('span', 'Every device shown'), this.bulkButtons('*', visible));
    for (const section of deviceSections(visible, this.sort)) rows.append(this.sectionCard(section, full));
    if (!visible.length) rows.append(this.textElement('p', 'No devices found.'));
  }

  // One card per room, as Home Assistant's settings pages group their rows.
  sectionCard(section, full) {
    const card = haElement(['ha-card'], 'div');
    if (card.tagName === 'DIV') card.className = 'card';
    const head = document.createElement('div');
    head.className = 'card-head';
    head.append(this.textElement('h2', section.title), this.bulkButtons(section.title, section.devices));
    card.append(head, ...section.devices.map(device => this.deviceRow(device, full)));
    return card;
  }

  textElement(tag, text) {
    const element = document.createElement(tag);
    element.textContent = text;
    return element;
  }

  deviceRow(device, full) {
    const row = document.createElement('div');
    row.className = 'row';
    const info = document.createElement('div');
    const name = this.textElement('div', device.name);
    name.className = 'name';
    name.title = device.name;
    const area = this.textElement('div', device.area || 'No area');
    area.className = 'area';
    info.append(name, area);
    row.append(info, this.typeCell(device));
    const toggle = haSwitch(`Alexa: ${device.name}`);
    toggle.checked = device.exposed;
    toggle.disabled = this.saving || (!device.exposed && full);
    toggle.title = !device.exposed && full ? 'Device limit reached. View plans to add more.' : '';
    toggle.addEventListener('change', () => this.update(device.entity_id, { exposed: toggle.checked }));
    const toggleCell = document.createElement('label');
    toggleCell.className = 'toggle';
    toggleCell.append(this.textElement('span', 'Alexa'), toggle);
    row.append(toggleCell);
    return row;
  }

  typeCell(device) {
    const cell = document.createElement('div');
    cell.className = 'type';
    if (!device.available) {
      cell.textContent = 'No longer in Home Assistant';
      return cell;
    }
    if (!device.types.length) {
      cell.textContent = typeLabel(device.type);
      return cell;
    }
    const choices = device.types.map(type => [type, typeLabel(type)]);
    const type = haSelect('Type', choices, device.type, value => this.update(device.entity_id, { type: value }), `Type: ${device.name}`);
    type.select.disabled = this.saving;
    cell.append(type.field);
    return cell;
  }
}

if (!customElements.get('mydash-panel')) customElements.define('mydash-panel', MyDashPanel);
